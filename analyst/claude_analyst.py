from __future__ import annotations
import hashlib
import logging
import time
from datetime import date
from urllib.parse import urlparse
import anthropic
import openai
from config import Config
from tenacity import retry, retry_if_exception, stop_after_attempt
from screener.macro import compute_52w_position
from screener.fundamentals import normalize_dividend_yield
from analyst.model_breaker import ModelSkipped

logger = logging.getLogger(__name__)


def _parse_retry_delay(exc) -> float | None:
    """Parse retryDelay seconds from a 429 response body, or return None."""
    if not (exc and hasattr(exc, "response")):
        return None
    try:
        data = exc.response.json()
        if isinstance(data, list):  # Gemini wraps body in a list; Anthropic does not
            data = data[0]
        details = data["error"]["details"]
        detail = next((d for d in details if "retryDelay" in d), None)
        if detail is None:
            return None
        raw = detail["retryDelay"]
        if isinstance(raw, str) and raw.endswith("s"):
            return float(raw[:-1])
        return float(raw)
    except Exception:
        return None


class UnusableReply(ValueError):
    """Claude answered, but not with a complete text reply.

    A ValueError so `_run_with_fallbacks` treats it like a parse error: the
    model is available, and the next tier is asked.
    """


def _should_retry(exc) -> bool:
    """Return False when daily quota is exhausted or retryDelay > 60s — don't retry.

    Nor after a timeout: the deadline (ANALYST_REQUEST_TIMEOUT_S) has already
    been paid in full, and retrying triples it for a model that has just shown
    it is slow. The next tier is a different model. See
    tests/test_analyst_request_timeout.py.
    """
    if isinstance(exc, (openai.APITimeoutError, anthropic.APITimeoutError)):
        return False
    if isinstance(exc, UnusableReply):
        return False  # the same request would be cut or declined again
    if exc and hasattr(exc, "response"):
        try:
            data = exc.response.json()
            if isinstance(data, list):
                data = data[0]
            for detail in data["error"]["details"]:
                if "QuotaFailure" in detail.get("@type", ""):
                    for v in detail.get("violations", []):
                        if "PerDay" in v.get("quotaId", ""):
                            return False  # daily quota gone — skip retries, go to fallback
        except Exception:
            pass
    delay = _parse_retry_delay(exc)
    if delay is not None and delay > 60:
        return False
    return True


def _wait_for_retry(retry_state) -> float:
    """Wait based on retryDelay in 429 response body, fallback to exponential."""
    delay = _parse_retry_delay(retry_state.outcome.exception())
    if delay is not None:
        return delay + 1
    return min(2 ** retry_state.attempt_number, 60)


_retry = retry(
    wait=_wait_for_retry,
    retry=retry_if_exception(_should_retry),
    stop=stop_after_attempt(3),
    reraise=True,
)

# TENACITY IS THE ONLY RETRY AUTHORITY ON THIS PATH.
#
# Both SDKs retry on their own -- openai and anthropic each default to
# max_retries=2, i.e. up to 3 requests -- and no constructor here passed the
# argument. Stacked under `_retry`'s own 3 attempts, one logical call was worth
# up to 9 requests to the provider, all of them billed against a per-model quota
# and none of them visible to `analyst_calls`.
#
# `_should_retry` cannot bound the SDK layer: it governs tenacity only, and
# short-circuits solely on a `QuotaFailure`/`PerDay` detail, which the 503
# "high demand" body this tier actually returns does not carry.
#
# Measured 2026-09-23 against the AI Studio dashboard: 50 counted attempts,
# ~205 real requests. `gemini-3.7-flash` -- which nothing else calls, so it
# isolates the effect -- showed 23/20 RPD and 7/5 RPM against 7 counted.
_SDK_MAX_RETRIES = 0

# claude-opus-5-5 always thinks, and thinking counts toward max_tokens even
# though its text is not returned: the 256 the other providers get would be
# spent before the answer. A backstop, not a target -- the reply is ~100 tokens.
# Effort is left unset (the model's default is medium) because ANALYST_MODEL may
# name an older Claude model that rejects the field.
_CLAUDE_MAX_TOKENS = 16000

_VALID_SIGNALS = {"BUY", "HOLD", "SKIP", "SELL"}
_VALID_CONFIDENCE = {"high", "medium", "low"}

_OPENAI_BASE_URLS: dict[str, str] = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "github": "https://models.inference.ai.azure.com",
    "deepseek": "https://api.deepseek.com",
}

_DEFAULT_MODELS: dict[str, str] = {
    "claude": "claude-opus-5-5",
    "openai": "gpt-4o-mini",
    # gemini-3.1-flash-lite: 15 RPM / 500 RPD on the free tier, against 5 RPM /
    # 20 RPD for EVERY gemini-*-flash (AI Studio dashboard, 2026-08-21). It is
    # the only model on this list whose budget supports a real scan universe --
    # a *-flash primary caps the entire day at ~20 analyst calls.
    "gemini": "gemini-3.1-flash-lite",
    "github": "gpt-4o-mini",
    # deepseek-chat was a legacy alias slated for retirement 2026-07-24; the
    # API's /models listed only deepseek-flash and deepseek-v4-pro on 2026-09-13.
    "deepseek": "deepseek-flash",
}


def degenerate_fallback_reason(provider: str, model: str,
                               fallback_provider: str, fallback_model: str) -> str | None:
    """Why this fallback tier cannot help, or None if it can.

    `_run_with_fallbacks` resolves each tier as `config.<tier>_model or
    _DEFAULT_MODELS[provider]`. So a fallback provider set without an explicit
    fallback model resolves to the SAME model as the primary, and the tier then
    retries that model against the same per-model quota that just refused it.

    Gemini enforces quota per project and per model, so a second API key buys
    nothing -- the tier's entire value is being a different MODEL. Same provider
    AND same model means it costs a call and its latency to return the same
    failure. Different providers are always fine, even under an identical model
    name, because those are two services with two quotas.

    Returns a reason rather than raising: a misconfigured fallback degrades the
    chain, it does not make trading unsafe, and refusing to start over it would
    be out of proportion.
    """
    if not fallback_provider or not fallback_model:
        return None
    if provider == fallback_provider and model == fallback_model:
        return (
            f"fallback is the same model as the primary ({model!r} on "
            f"{provider!r}), so it retries the quota that just refused it -- "
            "set a different ANALYST_FALLBACK_MODEL"
        )
    return None


def create_analyst_client(config: Config):
    """Return an SDK client for the configured analyst provider."""
    provider = config.analyst_provider
    api_key = config.analyst_api_key

    if provider == "claude":
        return anthropic.Anthropic(api_key=api_key or config.anthropic_api_key,
                                   max_retries=_SDK_MAX_RETRIES,
                                   timeout=config.analyst_request_timeout_s)

    base_url = _OPENAI_BASE_URLS.get(provider)  # None → default OpenAI endpoint
    return openai.OpenAI(api_key=api_key, base_url=base_url,
                         max_retries=_SDK_MAX_RETRIES,
                         timeout=config.analyst_request_timeout_s)


def create_fallback_client(config: Config):
    """Return an SDK client for the fallback provider, or None if not configured."""
    provider = config.analyst_fallback_provider
    if not provider or not config.analyst_fallback_api_key:
        return None
    if provider == "claude":
        return anthropic.Anthropic(api_key=config.analyst_fallback_api_key,
                                   max_retries=_SDK_MAX_RETRIES,
                                   timeout=config.analyst_request_timeout_s)
    base_url = _OPENAI_BASE_URLS.get(provider)
    reason = degenerate_fallback_reason(
        config.analyst_provider,
        config.analyst_model or _DEFAULT_MODELS.get(config.analyst_provider, ""),
        provider,
        config.analyst_fallback_model or _DEFAULT_MODELS.get(provider, ""),
    )
    if reason:
        # Once per scan, where the client is built -- not once per ticker.
        logger.warning("Analyst fallback will not help: %s", reason)
    return openai.OpenAI(api_key=config.analyst_fallback_api_key, base_url=base_url,
                         max_retries=_SDK_MAX_RETRIES,
                         timeout=config.analyst_request_timeout_s)


def create_fallback2_client(config: Config):
    """Return an SDK client for the second fallback provider, or None if not configured."""
    provider = config.analyst_fallback2_provider
    if not provider or not config.analyst_fallback2_api_key:
        return None
    if provider == "claude":
        return anthropic.Anthropic(api_key=config.analyst_fallback2_api_key,
                                   max_retries=_SDK_MAX_RETRIES,
                                   timeout=config.analyst_request_timeout_s)
    base_url = _OPENAI_BASE_URLS.get(provider)
    return openai.OpenAI(api_key=config.analyst_fallback2_api_key, base_url=base_url,
                         max_retries=_SDK_MAX_RETRIES,
                         timeout=config.analyst_request_timeout_s)


def build_prompt(
    ticker: str,
    info: dict,
    headlines: list[str],
    macro_context: dict | None = None,
    fundamental_trend: dict | None = None,  # NEW — Phase 15 SIG-07, SIG-08
    earnings_date: str | None = None,        # NEW — Phase 16 SIG-06
    today: date | None = None,
) -> str:
    """Build the analysis prompt for a single ticker.

    The wording is FROZEN while the analyst rule is collecting its sample
    (specs/2026-12-26-analyst-no-veto-preregistration.md): a change is a new
    registration, and `test_the_stock_prompt_is_the_registered_one` says so.
    """
    pe = info.get("trailingPE", "N/A")
    raw_yield = info.get("dividendYield")
    div_yield = f"{normalize_dividend_yield(raw_yield):.2%}" if raw_yield is not None else "N/A"
    earnings_growth = info.get("earningsGrowth", "N/A")

    headlines_block = (
        "\n".join(f"- {h}" for h in headlines) if headlines else "- No recent headlines available."
    )

    # Build fundamentals block with optional P/E direction and EPS trend (D-04, D-05, D-06)
    fundamentals_lines = [
        f"- Trailing P/E: {pe}",
        f"- Forward P/E: {info.get('forwardPE', 'N/A')}",
        f"- PEG: {info.get('pegRatio', 'N/A')}",
    ]
    if fundamental_trend is not None:
        pe_direction = fundamental_trend.get("pe_direction", "N/A")
        fundamentals_lines.append(f"- P/E Direction: {pe_direction}")
        eps_trend = fundamental_trend.get("eps_trend")
        if eps_trend:  # truthy: non-None AND non-empty list
            eps_str = ", ".join(
                f"{e['quarter']}: ${e['eps']:.2f}" for e in eps_trend
            )
            fundamentals_lines.append(f"- EPS trend (last 4Q): {eps_str}")
    fundamentals_lines += [
        f"- Dividend Yield: {div_yield}",
        f"- Earnings Growth: {earnings_growth}",
    ]
    fundamentals_block = "Fundamentals:\n" + "\n".join(fundamentals_lines)

    # Market Context block: Sector and 52w always present, SPY/VIX only when macro available
    sector = info.get("sector") or "N/A"
    price_for_52w = info.get("regularMarketPrice") or info.get("currentPrice") or info.get("previousClose")
    pos_52w = compute_52w_position(price_for_52w, info.get("fiftyTwoWeekLow"), info.get("fiftyTwoWeekHigh"))

    market_lines = [f"- Sector: {sector}"]
    if macro_context is not None:
        if macro_context.get("spy_trend_1m"):
            market_lines.append(f"- SPY trend (1m): {macro_context['spy_trend_1m']}")
        if macro_context.get("spy_trend_1y"):
            market_lines.append(f"- SPY trend (1y): {macro_context['spy_trend_1y']}")
        if macro_context.get("vix_level"):
            market_lines.append(f"- VIX: {macro_context['vix_level']}")
    market_lines.append(f"- 52-week range: {pos_52w}")
    if earnings_date is not None:
        market_lines.append(f"- Next Earnings: {earnings_date}")

    market_block = "Market Context:\n" + "\n".join(market_lines)

    today_line = f"Today: {today:%b %d, %Y}\n" if today is not None else ""

    # The horizon is the one the verdict is scored on (1 week vs SPY).
    return f"""You are a stock analyst. Judge the following stock over the next five trading days and return exactly three lines.

{today_line}Ticker: {ticker}

{fundamentals_block}

{market_block}

Recent news headlines:
{headlines_block}

Respond with exactly this format (no extra text):
SIGNAL: <BUY|HOLD|SKIP>
REASONING: <2-3 sentences explaining your decision>
CONFIDENCE: <high|medium|low>"""


def stock_prompt_version() -> str:
    """Identifies the stock prompt's wording: a hash of one fixed rendering.

    Part of the analyst cache key, so a verdict given to an older wording is
    never served as an answer to this one.
    """
    sample = build_prompt(
        "TICKER",
        {"trailingPE": 20.0, "forwardPE": 15.0, "pegRatio": 1.0,
         "dividendYield": 0.01, "earningsGrowth": 0.1, "sector": "Sector",
         "regularMarketPrice": 100.0, "fiftyTwoWeekLow": 80.0,
         "fiftyTwoWeekHigh": 120.0},
        ["headline"],
        macro_context={"spy_trend_1m": "1m", "spy_trend_1y": "1y", "vix_level": "vix"},
        fundamental_trend={"pe_direction": "contracting",
                           "eps_trend": [{"quarter": "Q1-2026", "eps": 1.0}]},
        earnings_date="Jan 20, 2026 (in 15 days)",
        today=date(2026, 1, 5),
    )
    return hashlib.sha256(sample.encode("utf-8")).hexdigest()


def build_etf_prompt(
    ticker: str,
    headlines: list[str],
    rsi: float | None = None,
    macd_line: float | None = None,
    signal_line: float | None = None,
    macd_histogram: float | None = None,
    expense_ratio: float | None = None,
    price: float | None = None,
    ma50: float | None = None,
    macro_context: dict | None = None,
) -> str:
    """Build the analysis prompt for an ETF ticker (per D-01, D-02, D-07)."""
    if expense_ratio is None:
        logger.debug("Expense ratio unavailable for %s", ticker)

    price_str = f"${price:.2f}" if price is not None else "N/A"
    ma50_str = f"${ma50:.2f}" if ma50 is not None else "N/A"
    rsi_str = f"{rsi:.1f}" if rsi is not None else "N/A"
    macd_line_str = f"{macd_line:.4f}" if macd_line is not None else "N/A"
    signal_line_str = f"{signal_line:.4f}" if signal_line is not None else "N/A"
    macd_histogram_str = f"{macd_histogram:.4f}" if macd_histogram is not None else "N/A"
    expense_ratio_str = f"{expense_ratio:.4f}" if expense_ratio is not None else "N/A"

    headlines_block = (
        "\n".join(f"- {h}" for h in headlines) if headlines else "- No recent headlines available."
    )

    # Market Context block for ETF: SPY trend and VIX only (no Sector, no 52w range per D-10)
    etf_market_block = ""
    if macro_context is not None:
        etf_market_lines = []
        if macro_context.get("spy_trend_1m"):
            etf_market_lines.append(f"- SPY trend (1m): {macro_context['spy_trend_1m']}")
        if macro_context.get("spy_trend_1y"):
            etf_market_lines.append(f"- SPY trend (1y): {macro_context['spy_trend_1y']}")
        if macro_context.get("vix_level"):
            etf_market_lines.append(f"- VIX: {macro_context['vix_level']}")
        if etf_market_lines:
            etf_market_block = "\nMarket Context:\n" + "\n".join(etf_market_lines) + "\n"

    return f"""You are an ETF analyst. Analyze the following ETF and return exactly three lines.

Ticker: {ticker}

Technical Indicators:
- Price: {price_str}
- 50-Day MA: {ma50_str}
- RSI (14): {rsi_str}
- MACD Line: {macd_line_str}
- Signal Line: {signal_line_str}
- Histogram: {macd_histogram_str}
- Expense Ratio: {expense_ratio_str}
{etf_market_block}
Recent news headlines:
{headlines_block}

Respond with exactly this format (no extra text):
SIGNAL: <BUY|HOLD|SKIP>
REASONING: <2-3 sentences explaining your decision>
CONFIDENCE: <high|medium|low>"""


def parse_claude_response(text: str) -> dict:
    """
    Parse the analyst response into {signal, reasoning}.
    Raises ValueError if the format is invalid or signal is not BUY/HOLD/SKIP.
    """
    lines = text.strip().splitlines()

    signal_line = next((l for l in lines if l.strip().startswith("SIGNAL:")), None)
    if signal_line is None:
        raise ValueError("Response missing SIGNAL: line")

    reasoning_start = next(
        (i for i, l in enumerate(lines) if l.strip().startswith("REASONING:")), None
    )
    if reasoning_start is None:
        raise ValueError("Response missing REASONING: line")

    signal = signal_line.split(":", 1)[1].strip()
    if signal not in _VALID_SIGNALS:
        raise ValueError(f"Invalid signal '{signal}': must be one of {_VALID_SIGNALS}")

    confidence_idx = next(
        (i for i, l in enumerate(lines) if l.strip().startswith("CONFIDENCE:")), None
    )
    end_idx = confidence_idx if confidence_idx is not None else len(lines)

    first_reasoning_line = lines[reasoning_start].split(":", 1)[1].strip()
    extra_lines = [l.strip() for l in lines[reasoning_start + 1:end_idx] if l.strip()]
    reasoning = " ".join([first_reasoning_line] + extra_lines).strip()

    confidence = None
    if confidence_idx is not None:
        raw_confidence = lines[confidence_idx].split(":", 1)[1].strip().lower()
        if raw_confidence in _VALID_CONFIDENCE:
            confidence = raw_confidence

    return {"signal": signal, "reasoning": reasoning, "confidence": confidence}


@_retry
def _call_api(client, model: str, prompt: str, on_attempt=None, provider: str = "") -> str:
    """Make the LLM API call. Only this function is retried, not prompt building or response parsing.

    The quota increment lives HERE, inside the retried body, because a provider
    meters REQUESTS and this is the only place a request is made. Counting one
    tier higher counted retries as one call: measured 2026-09-23, 50 counted
    against 205 real requests to Google, with the fallback tier's 20 RPD gone
    while the counter read 7. See `tests/test_quota_counts_requests.py`.
    """
    _note_attempt(on_attempt, provider, model)
    if hasattr(client, "messages"):
        response = client.messages.create(
            model=model,
            max_tokens=_CLAUDE_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
        _log_claude_usage(model, response)
        # By type, not position: content can be empty on a refusal, and starts with
        # a thinking block on any model that thinks by default. `end_turn` is the
        # only complete ending here (no tools, no stop sequences), so this is an
        # allowlist: a stop reason added later is refused, not posted.
        text = "".join(b.text for b in response.content if b.type == "text")
        if response.stop_reason != "end_turn" or not text.strip():
            raise UnusableReply(
                f"no complete reply (stop_reason={response.stop_reason})")
        return text
    response = client.chat.completions.create(
        model=model,
        max_tokens=256,
        messages=[{"role": "user", "content": prompt}],
        **openai_request_extras(client),
    )
    return response.choices[0].message.content


def _log_claude_usage(model: str, response) -> None:
    """One line per Claude request, by billing class, plus how it ended.

    Never raises: it runs inside the retried body, after the reply is paid for,
    so an exception here would buy the same reply again.
    """
    try:
        usage = response.usage
        logger.info(
            "Claude usage model=%s input=%s cache_write=%s cache_read=%s output=%s stop=%s",
            model, usage.input_tokens,
            getattr(usage, "cache_creation_input_tokens", None) or 0,
            getattr(usage, "cache_read_input_tokens", None) or 0,
            usage.output_tokens, response.stop_reason,
        )
    except Exception as exc:
        logger.warning("Could not log Claude usage for '%s': %s", model, exc)


def openai_request_extras(client) -> dict:
    """Provider-specific body fields for an OpenAI-compatible chat call.

    DeepSeek-V4.1-Flash (2026-09-10) THINKS BY DEFAULT, and its reasoning spends
    the whole 256-token budget before any answer: finish_reason='length',
    content ''. That reads as a parse error, not an API error, so nothing named
    the cause. The retired `deepseek-v4-flash` id routes to the same model, so
    the paid tier broke with no config change. Measured through the probe:
    7/18 parsed thinking on, 18/18 off (59-94 completion tokens).

    Keyed on the client's HOST rather than a provider argument: the host is what
    decides where the request goes, and `thinking` is a DeepSeek extension no
    other endpoint is promised to ignore. Shared with the probe script so it
    measures the request the app actually sends.
    """
    host = urlparse(str(getattr(client, "base_url", "") or "")).hostname
    if host == urlparse(_OPENAI_BASE_URLS["deepseek"]).hostname:
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    return {}


def _note_attempt(on_attempt, provider: str, model: str) -> None:
    """Record a quota-consuming attempt for one (provider, MODEL) pair.

    The model is passed because the free tier meters per model, not per
    provider: two tiers of this chain are both 'gemini' with wildly different
    daily budgets, and counting them together hid the larger one.

    Recording failures (e.g. a locked DB) must never block the analysis itself,
    so any exception is logged and swallowed.
    """
    if on_attempt is None:
        return
    try:
        on_attempt(provider, model)
    except Exception as exc:
        logger.warning(
            "Failed to record analyst call attempt for '%s'/'%s': %s", provider, model, exc
        )


def _ask(breaker, client, model: str, prompt: str, on_attempt, provider: str) -> str:
    """One tier of the chain, behind the scan's per-model breaker.

    An open breaker raises `ModelSkipped` BEFORE any request, so a skipped
    model spends no quota and `_note_attempt` never fires for it. Only an
    exception out of `_call_api` -- a request that failed after its retries --
    counts toward the streak; the parse happens later, in the caller.
    """
    if breaker is not None and breaker.is_open(provider, model):
        raise ModelSkipped(
            f"'{provider}'/'{model}' skipped: it failed "
            f"{breaker.threshold} tickers in a row this scan")
    try:
        text = _call_api(client, model, prompt,
                         on_attempt=on_attempt, provider=provider)
    except UnusableReply:
        # The model answered, so it is available -- same rule as a parse error.
        if breaker is not None:
            breaker.record_success(provider, model)
        raise
    except Exception:
        if breaker is not None:
            breaker.record_failure(provider, model)
        raise
    if breaker is not None:
        breaker.record_success(provider, model)
    return text


def _attribute(result: dict, provider: str, model: str, prompt: str, text: str) -> dict:
    """Stamp a parsed result with what produced it.

    `provider_used` alone is not attribution: both gemini tiers are provider
    'gemini', so it cannot distinguish the 500-RPD primary from the 20-RPD
    fallback. The prompt is kept in full beside its hash: the EPS trend is stored
    nowhere else, so the text cannot be rebuilt from the row's other inputs.
    """
    result["provider_used"] = provider
    result["model_used"] = model
    result["raw_response"] = text
    result["prompt"] = prompt
    result["prompt_sha256"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    return result


def _run_with_fallbacks(
    prompt: str,
    config: Config,
    client,
    fallback_client,
    fallback2_client,
    ticker: str,
    log_context: str = "",
    on_attempt=None,
    breaker=None,
) -> dict:
    """Run a built prompt through the primary → fallback → fallback2 analyst chain.

    Tries each configured client in turn. Both API-level failures (any Exception,
    e.g. quota/rate-limit/network) and parse errors (ValueError from
    parse_claude_response, e.g. a template-echo response) advance to the next
    client. The failure only propagates once no further fallback client is
    configured.

    Returns {"signal", "reasoning", "confidence", "provider_used",
    "model_used", "raw_response", "prompt_sha256"}. The last three are what let
    a shadow observation say WHICH MODEL answered: `analyst_cache` records
    neither provider nor model, so a cache hit can never be attributed after
    the fact, and quota is metered per model. `prompt_sha256` pins the exact
    prompt text a signal came from, since the prompt builders change over time.

    `log_context` is an optional phrase (e.g. "ETF analysis", "sell analysis")
    inserted into the warning logs to distinguish the call site.

    `on_attempt(provider, model)` is invoked before EACH request, tenacity's
    retries included, so quota tracking matches what the provider meters. Failed
    requests burn quota just like successes. See `_call_api`.

    `breaker` is the scan's `ModelBreaker` (None = every tier always asked). A
    tier whose model has failed K tickers in a row raises `ModelSkipped`
    without a request and falls through like any other failure; see
    `analyst/model_breaker.py`.
    """
    suffix = f" {log_context}" if log_context else ""
    # Either fallback may be the one left unconfigured; an empty slot is skipped,
    # never treated as the end of the chain.
    tiers = [
        (label, tier_client, provider, model or _DEFAULT_MODELS.get(provider, ""))
        for label, tier_client, provider, model in (
            ("Primary", client, config.analyst_provider, config.analyst_model),
            ("Fallback", fallback_client, config.analyst_fallback_provider,
             config.analyst_fallback_model),
            ("Second fallback", fallback2_client, config.analyst_fallback2_provider,
             config.analyst_fallback2_model),
        )
        if tier_client is not None
    ]

    for i, (label, tier_client, provider, model) in enumerate(tiers):
        try:
            text = _ask(breaker, tier_client, model, prompt, on_attempt, provider)
            result = parse_claude_response(text)
            return _attribute(result, provider, model, prompt, text)
        except Exception as exc:
            if i == len(tiers) - 1:
                raise
            logger.warning(
                "%s %s for %s%s (%s), trying fallback provider '%s'",
                label, "parse error" if isinstance(exc, ValueError) else "analyst failed",
                ticker, suffix, exc, tiers[i + 1][2],
            )
    raise RuntimeError("no analyst client is configured")


def analyze_ticker(
    ticker: str,
    info: dict,
    headlines: list[str],
    config: Config,
    client=None,
    fallback_client=None,
    macro_context: dict | None = None,
    fundamental_trend: dict | None = None,  # NEW — Phase 15 SIG-07, SIG-08
    earnings_date: str | None = None,        # NEW — Phase 16 SIG-06
    today: date | None = None,
    fallback2_client=None,
    on_attempt=None,
    breaker=None,
) -> dict:
    """
    Call the configured analyst provider to get a BUY/HOLD/SKIP signal.
    Returns {"signal": str, "reasoning": str, "provider_used": str}.
    Falls back through fallback_client → fallback2_client on either API errors or parse errors.
    on_attempt(provider, model) is called before each request, retries included (quota tracking).
    """
    if client is None:
        client = create_analyst_client(config)

    # NOTE: fundamental_trend intentionally NOT in cache key — cache path short-circuits
    # before analyze_ticker in main.py (cache hits skip analyze_ticker entirely).
    prompt = build_prompt(ticker, info, headlines, macro_context=macro_context, fundamental_trend=fundamental_trend, earnings_date=earnings_date, today=today)

    if config.analyst_call_delay_s > 0:
        time.sleep(config.analyst_call_delay_s)

    return _run_with_fallbacks(
        prompt, config, client, fallback_client, fallback2_client, ticker,
        on_attempt=on_attempt,
        breaker=breaker,
    )


def analyze_etf_ticker(
    ticker: str,
    headlines: list[str],
    tech_data: dict,
    expense_ratio: float | None,
    config: Config,
    client=None,
    fallback_client=None,
    macro_context: dict | None = None,
    fallback2_client=None,
    on_attempt=None,
    breaker=None,
) -> dict:
    """Call the analyst for an ETF BUY/HOLD/SKIP signal (per D-01, D-03).
    Returns {"signal": str, "reasoning": str, "provider_used": str}.
    Falls back through fallback_client → fallback2_client on either API errors or parse errors.
    on_attempt(provider, model) is called before each request, retries included (quota tracking).
    """
    if client is None:
        client = create_analyst_client(config)

    prompt = build_etf_prompt(
        ticker,
        headlines,
        rsi=tech_data.get("rsi"),
        macd_line=tech_data.get("macd_line"),
        signal_line=tech_data.get("signal_line"),
        macd_histogram=tech_data.get("macd_histogram"),
        expense_ratio=expense_ratio,
        price=tech_data.get("price"),
        ma50=tech_data.get("ma50"),
        macro_context=macro_context,
    )

    if config.analyst_call_delay_s > 0:
        time.sleep(config.analyst_call_delay_s)

    return _run_with_fallbacks(
        prompt, config, client, fallback_client, fallback2_client, ticker,
        log_context="ETF analysis",
        on_attempt=on_attempt,
        breaker=breaker,
    )


def build_sell_prompt(
    ticker: str,
    entry_price: float,
    current_price: float,
    pnl_pct: float,
    hold_days: int,
    rsi: float,
    headlines: list[str],
    macd_line: float | None = None,
    signal_line: float | None = None,
    macro_context: dict | None = None,
    info: dict | None = None,
) -> str:
    """Build the sell analysis prompt for an open position (per D-07/D-10)."""
    headlines_block = (
        "\n".join(f"- {h}" for h in headlines) if headlines else "- No recent headlines available."
    )

    if macd_line is not None and signal_line is not None:
        histogram = macd_line - signal_line
        macd_direction = "Bearish" if macd_line < signal_line else "Bullish"
        macd_block = f"- MACD Line: {macd_line:.4f}\n- Signal Line: {signal_line:.4f}\n- Histogram: {histogram:.4f} ({macd_direction})"
    else:
        macd_block = "- MACD: N/A (insufficient data)"

    # Market Context block for sell prompt
    sell_market_block = ""
    if info is not None or macro_context is not None:
        _info = info or {}
        sector = _info.get("sector") or "N/A"
        pos_52w = compute_52w_position(current_price, _info.get("fiftyTwoWeekLow"), _info.get("fiftyTwoWeekHigh"))

        market_lines = [f"- Sector: {sector}"]
        if macro_context is not None:
            if macro_context.get("spy_trend_1m"):
                market_lines.append(f"- SPY trend (1m): {macro_context['spy_trend_1m']}")
            if macro_context.get("spy_trend_1y"):
                market_lines.append(f"- SPY trend (1y): {macro_context['spy_trend_1y']}")
            if macro_context.get("vix_level"):
                market_lines.append(f"- VIX: {macro_context['vix_level']}")
        market_lines.append(f"- 52-week range: {pos_52w}")

        sell_market_block = "\nMarket Context:\n" + "\n".join(market_lines) + "\n"

    return f"""You are a stock analyst. Evaluate whether to SELL or HOLD the following position. Return exactly three lines.

Ticker: {ticker}

Position:
- Entry Price: ${entry_price:.2f}
- Current Price: ${current_price:.2f}
- P&L: {pnl_pct:+.1%}
- Hold Duration: {hold_days} days
- RSI: {rsi:.1f}
- MACD Trend:
{macd_block}
{sell_market_block}
Recent news headlines:
{headlines_block}

Respond with exactly this format (no extra text):
SIGNAL: <SELL|HOLD>
REASONING: <2-3 sentences explaining your decision>
CONFIDENCE: <high|medium|low>"""


def analyze_sell_ticker(
    ticker: str,
    entry_price: float,
    current_price: float,
    pnl_pct: float,
    hold_days: int,
    rsi: float,
    headlines: list[str],
    config: Config,
    client=None,
    fallback_client=None,
    macd_line: float | None = None,
    signal_line: float | None = None,
    macro_context: dict | None = None,
    info: dict | None = None,
    fallback2_client=None,
    on_attempt=None,
    breaker=None,
) -> dict:
    """Call the analyst to get a SELL/HOLD signal for an open position.

    Reuses the same _call_api + fallback pipeline as analyze_ticker (per D-03).
    Falls back through fallback_client → fallback2_client on either API errors or parse errors.
    Returns {"signal": str, "reasoning": str, "provider_used": str}.
    on_attempt(provider, model) is called before each request, retries included (quota tracking).
    """
    if client is None:
        client = create_analyst_client(config)

    prompt = build_sell_prompt(
        ticker, entry_price, current_price, pnl_pct, hold_days, rsi, headlines,
        macd_line=macd_line, signal_line=signal_line,
        macro_context=macro_context, info=info,
    )

    if config.analyst_call_delay_s > 0:
        time.sleep(config.analyst_call_delay_s)

    return _run_with_fallbacks(
        prompt, config, client, fallback_client, fallback2_client, ticker,
        log_context="sell analysis",
        on_attempt=on_attempt,
        breaker=breaker,
    )
