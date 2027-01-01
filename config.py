import os
from datetime import date
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")


def _parse_scan_times() -> list[str]:
    """Parse SCAN_TIMES env var (comma-separated HH:MM). Falls back to SCAN_HOUR:SCAN_MINUTE."""
    raw = os.getenv("SCAN_TIMES", "").strip()
    if raw:
        return [t.strip() for t in raw.split(",") if t.strip()]
    hour = int(os.getenv("SCAN_HOUR", "9"))
    minute = int(os.getenv("SCAN_MINUTE", "0"))
    return [f"{hour:02d}:{minute:02d}"]


def _parse_etf_scan_times() -> list[str]:
    """Parse ETF scan schedule from ETF_SCAN_HOUR:ETF_SCAN_MINUTE.

    Mirrors _parse_scan_times but does not support a multi-time env var yet
    (per Phase 12 D-02). Defaults to 09:30 (30-minute offset from stock scan).
    """
    hour = int(os.getenv("ETF_SCAN_HOUR", "9"))
    minute = int(os.getenv("ETF_SCAN_MINUTE", "30"))
    return [f"{hour:02d}:{minute:02d}"]


# Field helpers: each returns a dataclass field whose default is read from the
# environment at Config() CONSTRUCTION time, not at module import. Plain
# `= os.getenv(...)` defaults froze the values when config.py was first
# imported, so monkeypatch.setenv in tests (and any runtime env change) had no
# effect without an importlib.reload — that bit us twice; don't reintroduce it.

def _env_str(name: str, default: str = "", *, secret: bool = False):
    # secret=True keeps the value out of repr(). pytest prints the repr of any
    # object in a failing assertion, which would put real credentials on screen.
    return field(default_factory=lambda: os.getenv(name, default), repr=not secret)


def _env_int(name: str, default: str):
    return field(default_factory=lambda: int(os.getenv(name, default)))


def _env_float(name: str, default: str):
    return field(default_factory=lambda: float(os.getenv(name, default)))


def _env_bool(name: str, default: str):
    return field(default_factory=lambda: os.getenv(name, default).lower() == "true")


_DEFAULT_DB_PATH = str(Path(__file__).parent / "algo_trade.db")


NEWLINE = chr(10)  # keeps literal escapes out of the message below
_EXECUTION_MODES = frozenset({"dry_run", "live", "simulated"})


@dataclass
class Config:
    schwab_app_key: str = _env_str("SCHWAB_APP_KEY", secret=True)
    schwab_app_secret: str = _env_str("SCHWAB_APP_SECRET", secret=True)
    schwab_callback_url: str = _env_str("SCHWAB_CALLBACK_URL", "https://127.0.0.1")
    schwab_account_hash: str = _env_str("SCHWAB_ACCOUNT_HASH", secret=True)
    # The single env surface that decides what happens to an order.
    #   dry_run    buttons log; nothing is sent            (default)
    #   live       real orders against the real account    (opt-in)
    #   simulated  reserved for the broker adapter         (fails startup)
    execution_mode: str = _env_str("EXECUTION_MODE", "dry_run")
    # DERIVED from execution_mode in __post_init__, and deliberately left a
    # normal assignable field rather than a read-only property: 55 test sites
    # set it to True specifically to stay off live Schwab, and CLAUDE.md
    # documents that as the required convention. A property would silently
    # strip that protection from any site that was missed.
    dry_run: bool = True

    discord_token: str = _env_str("DISCORD_TOKEN", secret=True)
    discord_channel_id: int = _env_int("DISCORD_CHANNEL_ID", "0")
    # Comma-separated Discord user IDs permitted to run /halt and /resume.
    # Empty means nobody, on purpose: the opposite default would hand the kill
    # switch to every channel member the moment this went unconfigured.
    ops_user_ids: str = _env_str("OPS_USER_IDS", "")
    # Seeds the kill switch ONLY on a database that has never been written.
    # After that the persisted state wins, so this cannot silently undo an
    # operator's halt at the next restart. Defaults to false so a brand-new
    # deployment must be armed deliberately with /resume.
    trading_enabled: bool = _env_bool("TRADING_ENABLED", "false")
    # How far THROUGH the bid a marketable sell is priced. It bounds how bad
    # the fill may be, not whether it happens.
    approval_slippage_buffer_pct: float = _env_float("APPROVAL_SLIPPAGE_BUFFER_PCT", "0.5")
    # A quote older than this is refused rather than priced against. A stale
    # quote is more dangerous than a missing one because it looks usable.
    # Applies during regular hours only — after hours the last close is the only
    # quote there is, and the limit price becomes the binding control.
    quote_max_age_s: int = _env_int("QUOTE_MAX_AGE_S", "30")

    # --- approval preflight guard table (risk/preflight.py) ---
    # Who may approve a trade. Separate from ops_user_ids: halting is a safety
    # action anyone trusted should be able to take, spending money is not.
    # Empty means nobody, never everybody.
    allowed_discord_user_ids: str = _env_str("ALLOWED_DISCORD_USER_IDS", "")
    # 0 disables the guild check, for a bot that lives in exactly one server.
    discord_guild_id: int = _env_int("DISCORD_GUILD_ID", "0")
    # How far the market may have moved since the scan before approval is
    # refused. The analyst reasoned about the scan price; past this the
    # recommendation is about a different security than the one being bought.
    approval_price_tolerance_pct: float = _env_float("APPROVAL_PRICE_TOLERANCE_PCT", "2.0")
    # Ceiling on committed buy notional per TRADING SESSION — bucketed by
    # orders.intended_session_date, not by submission time. See market_time.
    max_daily_notional_usd: float = _env_float("MAX_DAILY_NOTIONAL_USD", "2000.0")

    # --- ambiguous submissions (/resolve, spec v4 step 12 / §11) ---
    # How long an unresolved order may sit before every scan starts nagging.
    # Guard 11 blocks new orders for its ticker the whole time, so the alert is
    # the only thing standing between an ambiguous submission and a symbol that
    # is blocked silently and indefinitely.
    stuck_approval_alert_h: int = _env_int("STUCK_APPROVAL_ALERT_H", "24")
    # How far back before our submission to search for candidate broker orders.
    # Erring wide is the safe direction: an extra candidate over-reserves, which
    # rejects a legitimate trade; a missed one under-reserves, which does not.
    resolve_lookback_min: int = _env_int("RESOLVE_LOOKBACK_MIN", "30")

    anthropic_api_key: str = _env_str("ANTHROPIC_API_KEY", secret=True)

    analyst_provider: str = _env_str("ANALYST_PROVIDER", "claude")
    analyst_api_key: str = _env_str("ANALYST_API_KEY", secret=True)
    analyst_model: str = _env_str("ANALYST_MODEL")
    analyst_fallback_provider: str = _env_str("ANALYST_FALLBACK_PROVIDER")
    analyst_fallback_api_key: str = _env_str("ANALYST_FALLBACK_API_KEY", secret=True)
    analyst_fallback_model: str = _env_str("ANALYST_FALLBACK_MODEL")
    analyst_fallback2_provider: str = _env_str("ANALYST_FALLBACK2_PROVIDER")
    analyst_fallback2_api_key: str = _env_str("ANALYST_FALLBACK2_API_KEY", secret=True)
    analyst_fallback2_model: str = _env_str("ANALYST_FALLBACK2_MODEL")

    # Off by default (2026-09-13). With a floor, a token payer was rejected while
    # a non-payer skipped the check and passed. Set one only for an income strategy.
    min_dividend_yield: float = _env_float("MIN_DIVIDEND_YIELD", "0.0")
    max_forward_pe: float = _env_float("MAX_FORWARD_PE", "35.0")
    min_earnings_growth: float = _env_float("MIN_EARNINGS_GROWTH", "0.05")
    max_rsi: float = _env_float("MAX_RSI", "70.0")
    sell_rsi_threshold: float = _env_float("SELL_RSI_THRESHOLD", "70.0")
    # Sell alerts for falling stocks. A percentage: 20.0, not 0.20.
    stop_alerts_enabled: bool = _env_bool("STOP_ALERTS_ENABLED", "false")
    trailing_stop_pct: float = _env_float("TRAILING_STOP_PCT", "20.0")
    # Follow stock posts from this date (YYYY-MM-DD) on paper, with and without
    # the stop. Empty = off. See specs/2026-12-28-paper-comparison-design.md.
    paper_start_date: str = _env_str("PAPER_START_DATE", "")
    # One limit PER TIER, because the free tier meters per MODEL and the models
    # on this chain differ by 25x: gemini-3.1-flash-lite is 500 RPD, while every
    # gemini-*-flash is 20. A single shared limit had to be set to the smaller
    # one, which threw away the larger budget.
    analyst_daily_limit: int = _env_int("ANALYST_DAILY_LIMIT", "450")
    analyst_fallback_daily_limit: int = _env_int("ANALYST_FALLBACK_DAILY_LIMIT", "18")
    analyst_fallback2_daily_limit: int = _env_int("ANALYST_FALLBACK2_DAILY_LIMIT", "18")
    # Skip a model for the rest of a scan after it fails this many tickers in a
    # row (0 = never). 3 was replayed against 09-24..09-30: it trips early in
    # the 09-24 outage and never skips a model that would have answered; 2
    # would have sent 7 answerable tickers to the paid tier. See
    # analyst/model_breaker.py.
    analyst_breaker_threshold: int = _env_int("ANALYST_BREAKER_THRESHOLD", "3")
    # Whether an analyst HOLD/SKIP stops a STOCK post. Off since 2026-12: the
    # preregistered rule fired (docs/superpowers/reviews/2026-12-26-...). ETFs
    # always keep the veto -- the analyst is their only filter.
    analyst_stock_veto: bool = _env_bool("ANALYST_STOCK_VETO", "false")
    # Deadline per analyst REQUEST. Unset, both SDKs wait 600 s: on 2026-10-12
    # Gemini answered 200 OK in 60-124 s per call, the stock scan overran the
    # 22:00 ETF slot and the ETF scan was skipped. A timed-out request is not
    # retried (see _should_retry); it falls through to the next tier.
    analyst_request_timeout_s: float = _env_float("ANALYST_REQUEST_TIMEOUT_S", "60.0")
    etf_max_expense_ratio: float = _env_float("ETF_MAX_EXPENSE_RATIO", "0.005")

    max_position_size_usd: float = _env_float("MAX_POSITION_SIZE_USD", "500.0")
    max_portfolio_usd: float = _env_float("MAX_PORTFOLIO_USD", "20000.0")

    scan_hour: int = _env_int("SCAN_HOUR", "9")
    scan_minute: int = _env_int("SCAN_MINUTE", "0")
    # IANA timezone for the scan schedule (e.g. "America/New_York" to stay
    # market-aligned across DST). Empty = machine-local time (legacy behavior).
    scan_timezone: str = _env_str("SCAN_TIMEZONE")
    scan_times: list = field(default_factory=_parse_scan_times)
    etf_scan_hour: int = _env_int("ETF_SCAN_HOUR", "9")
    etf_scan_minute: int = _env_int("ETF_SCAN_MINUTE", "30")
    etf_scan_times: list = field(default_factory=_parse_etf_scan_times)
    # Minutes the bot stays up after the session's LAST scheduled scan finishes,
    # so its recommendations can be approved while the process that answers the
    # buttons is still alive. Then it exits; see main.make_post_scan_listener.
    post_scan_window_min: int = _env_int("POST_SCAN_WINDOW_MIN", "30")
    # Slack on top of the close + approval window before the watchdog ends a
    # process that should already be gone. It absorbs a slow bot.close() and one
    # watchdog tick, so a healthy shutdown in progress is never cut short.
    watchdog_grace_min: int = _env_int("WATCHDOG_GRACE_MIN", "15")
    top_sp500_count: int = _env_int("TOP_SP500_COUNT", "50")
    analyst_call_delay_s: float = _env_float("ANALYST_CALL_DELAY_S", "4.0")

    alpha_vantage_api_key: str = _env_str("ALPHA_VANTAGE_API_KEY", secret=True)
    finnhub_api_key: str = _env_str("FINNHUB_API_KEY", secret=True)

    db_path: str = _env_str("DB_PATH", _DEFAULT_DB_PATH)
    log_level: str = _env_str("LOG_LEVEL", "INFO")

    def _validate_execution_mode(self):
        """Refuse to start on a legacy or unrecognised execution mode.

        The migration is LOUD on purpose. Silently deriving execution_mode from
        a leftover DRY_RUN would reintroduce exactly the unopted-into safety
        this replaces -- an operator who set PAPER_TRADING=true and believed
        themselves protected by a flag that gated nothing.
        """
        legacy = [name for name in ("DRY_RUN", "PAPER_TRADING") if name in os.environ]
        if legacy:
            maps_to = "dry_run" if os.getenv("DRY_RUN", "true").strip().lower() in (
                "true", "1", "yes", "on", ""
            ) else "live"
            raise ValueError(
                NEWLINE.join([
                    f"{' and '.join(legacy)} "
                    f"{'have' if len(legacy) > 1 else 'has'} been replaced by EXECUTION_MODE.",
                    f"Your current settings map to: EXECUTION_MODE={maps_to}",
                    f"Remove {'both' if len(legacy) > 1 else 'it'} from .env.",
                ])
            )

        if self.execution_mode == "simulated":
            raise NotImplementedError(
                "EXECUTION_MODE=simulated is reserved for the Workstream A broker "
                "adapter, which does not exist yet. Use dry_run or live."
            )

        if self.execution_mode not in _EXECUTION_MODES:
            raise ValueError(
                f"EXECUTION_MODE={self.execution_mode!r} is not recognised; "
                f"expected one of {', '.join(sorted(_EXECUTION_MODES))}. "
                "Refusing to guess at the one variable that decides whether "
                "real money moves."
            )

    def __post_init__(self):
        # Anything that is not exactly "live" is a dry run, so a typo fails
        # closed rather than being read as permission to trade. validate()
        # then refuses to start on that typo rather than running silently.
        self.dry_run = self.execution_mode != "live"

    def _validate_renamed_thresholds(self):
        """Refuse to start on MAX_PE_RATIO, which became MAX_FORWARD_PE.

        The gate now reads forward P/E. A ceiling chosen for trailing P/E is not
        automatically right for forward, so carrying it across silently would
        change what the gate lets through without anyone deciding to.
        """
        if "MAX_PE_RATIO" in os.environ:
            raise ValueError(
                "MAX_PE_RATIO has been replaced by MAX_FORWARD_PE: the fundamental "
                "gate now values stocks on forward P/E, not trailing. "
                f"Your current value was MAX_PE_RATIO={os.environ['MAX_PE_RATIO']}; "
                "rename it in .env after checking it still suits forward P/E."
            )
        # Not renamed but REMOVED: the technical gate has no volume criterion. Left
        # in .env it would read as a selection rule still in force.
        if "MIN_VOLUME_RATIO" in os.environ:
            raise ValueError(
                "MIN_VOLUME_RATIO has been removed: the technical gate no longer has a "
                "volume criterion (it read today's still-forming bar, so the opening "
                f"scan rejected every stock). Your value was MIN_VOLUME_RATIO="
                f"{os.environ['MIN_VOLUME_RATIO']}; delete the line from .env."
            )

    def _validate_analyst_timeout(self):
        # 0 cannot mean "off": the SDKs read a falsy timeout as NO deadline,
        # strictly worse than the 600 s default this setting replaces.
        if not self.analyst_request_timeout_s > 0:
            raise ValueError(
                "ANALYST_REQUEST_TIMEOUT_S must be a positive number of seconds, "
                f"got {self.analyst_request_timeout_s!r}")

    def _validate_trailing_stop(self):
        # Checked even while alerts are off, so switching them on cannot fail.
        if not 0 < self.trailing_stop_pct < 100:
            raise ValueError(
                "TRAILING_STOP_PCT must be above 0 and below 100, "
                f"got {self.trailing_stop_pct!r}")

    def _validate_paper_start_date(self):
        # Compared as text with session_date, so only the exact form is safe.
        # fromisoformat alone also accepts 20270104 and 2027-W01-1.
        value = self.paper_start_date
        if not value:
            return
        try:
            exact = date.fromisoformat(value).isoformat() == value
        except ValueError:
            exact = False
        if not exact:
            raise ValueError(
                f"PAPER_START_DATE must be empty or a date like 2027-01-04, got {value!r}")

    def validate(self):
        """Call this at startup (in main.py) to fail fast if credentials are missing."""
        self._validate_execution_mode()
        self._validate_renamed_thresholds()
        self._validate_analyst_timeout()
        self._validate_trailing_stop()
        self._validate_paper_start_date()
        if not self.schwab_app_key:
            raise ValueError("SCHWAB_APP_KEY is required in .env")
        if not self.schwab_app_secret:
            raise ValueError("SCHWAB_APP_SECRET is required in .env")
        if not self.discord_token:
            raise ValueError("DISCORD_TOKEN is required in .env")
        if self.analyst_provider == "claude":
            if not (self.analyst_api_key or self.anthropic_api_key):
                raise ValueError("ANTHROPIC_API_KEY (or ANALYST_API_KEY) is required when ANALYST_PROVIDER=claude")
        else:
            if not self.analyst_api_key:
                raise ValueError(f"ANALYST_API_KEY is required when ANALYST_PROVIDER={self.analyst_provider}")
        if not self.discord_channel_id:
            raise ValueError("DISCORD_CHANNEL_ID is required in .env")
        if not self.schwab_account_hash:
            raise ValueError("SCHWAB_ACCOUNT_HASH is required in .env")
