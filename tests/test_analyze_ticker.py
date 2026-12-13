import pytest
from unittest.mock import MagicMock, patch
from analyst import claude_analyst
from analyst.claude_analyst import analyze_ticker
from config import Config


def _make_config(delay=0.0, model="test-model", provider="claude"):
    c = Config()
    c.analyst_call_delay_s = delay
    c.analyst_model = model
    c.analyst_provider = provider
    c.analyst_api_key = "fake-key"
    c.anthropic_api_key = "fake-key"
    return c


def _make_anthropic_client(response_text: str) -> MagicMock:
    """Return a MagicMock mimicking the Anthropic client (.messages.create path)."""
    client = MagicMock()
    client.messages.create.return_value.content = [
        MagicMock(type="text", text=response_text)]
    client.messages.create.return_value.stop_reason = "end_turn"
    return client


def test_analyze_ticker_returns_buy_signal():
    client = _make_anthropic_client("SIGNAL: BUY\nREASONING: Strong earnings growth.")
    result = analyze_ticker("AAPL", {}, [], _make_config(), client=client)
    assert result["signal"] == "BUY"
    assert "Strong earnings growth" in result["reasoning"]


def test_analyze_ticker_returns_hold_signal():
    client = _make_anthropic_client("SIGNAL: HOLD\nREASONING: Neutral outlook.")
    result = analyze_ticker("MSFT", {}, [], _make_config(), client=client)
    assert result["signal"] == "HOLD"


def test_analyze_ticker_returns_skip_signal():
    client = _make_anthropic_client("SIGNAL: SKIP\nREASONING: Poor sentiment.")
    result = analyze_ticker("T", {}, [], _make_config(), client=client)
    assert result["signal"] == "SKIP"


def test_analyze_ticker_propagates_parse_error():
    """Malformed API response raises ValueError from parse_claude_response."""
    client = _make_anthropic_client("This is not the right format at all.")
    with pytest.raises(ValueError):
        analyze_ticker("AAPL", {}, [], _make_config(), client=client)


def test_analyze_ticker_sleeps_for_configured_delay():
    client = _make_anthropic_client("SIGNAL: BUY\nREASONING: Solid fundamentals.")
    with patch("analyst.claude_analyst.time.sleep") as mock_sleep:
        analyze_ticker("AAPL", {}, [], _make_config(delay=7.0), client=client)
    mock_sleep.assert_called_once_with(7.0)


def test_analyze_ticker_no_sleep_when_delay_is_zero():
    client = _make_anthropic_client("SIGNAL: BUY\nREASONING: Solid fundamentals.")
    with patch("analyst.claude_analyst.time.sleep") as mock_sleep:
        analyze_ticker("AAPL", {}, [], _make_config(delay=0.0), client=client)
    mock_sleep.assert_not_called()


def test_analyze_ticker_creates_client_when_none_provided():
    """analyze_ticker must call create_analyst_client when client=None."""
    mock_client = _make_anthropic_client("SIGNAL: BUY\nREASONING: ok.")
    with patch("analyst.claude_analyst.create_analyst_client", return_value=mock_client) as mock_create:
        result = analyze_ticker("AAPL", {}, [], _make_config(), client=None)
    mock_create.assert_called_once()
    assert result["signal"] == "BUY"


def test_analyze_ticker_uses_configured_model():
    """Model from config is passed through to the API call."""
    client = _make_anthropic_client("SIGNAL: HOLD\nREASONING: Neutral.")
    analyze_ticker("AAPL", {}, [], _make_config(model="claude-custom-model"), client=client)
    call_kwargs = client.messages.create.call_args[1]
    assert call_kwargs["model"] == "claude-custom-model"


# --- on_attempt quota callback (counts attempts, not successes) ---

def test_on_attempt_called_once_for_successful_primary():
    client = _make_anthropic_client("SIGNAL: BUY\nREASONING: ok.")
    attempts = []
    analyze_ticker("AAPL", {}, [], _make_config(), client=client, on_attempt=lambda provider, model: attempts.append(provider))
    assert attempts == ["claude"]


def _failing_client(exc_message="quota exhausted"):
    """A client whose every request fails, so tenacity exhausts its attempts."""
    client = MagicMock()
    client.messages.create.side_effect = RuntimeError(exc_message)
    return client


def test_on_attempt_counts_failed_primary_and_fallback():
    """A primary call that reaches the provider and fails still burned quota.

    These drive real CLIENTS rather than patching `_call_api`, because the
    counter now lives inside it -- a patched `_call_api` counts nothing, which
    is exactly the blind spot that let the old undercount go unnoticed. Each
    REQUEST counts, so a primary tenacity retries three times is three units of
    quota. See tests/test_quota_counts_requests.py.
    """
    c = _make_config()
    c.analyst_fallback_provider = "github"
    attempts = []
    with patch.object(claude_analyst._call_api.retry, "sleep"):
        result = analyze_ticker(
            "AAPL", {}, [], c,
            client=_failing_client(),
            fallback_client=_make_anthropic_client("SIGNAL: BUY\nREASONING: ok."),
            on_attempt=lambda provider, model: attempts.append(provider),
        )
    assert attempts == ["claude"] * 3 + ["github"]
    assert result["provider_used"] == "github"


def test_on_attempt_counts_all_three_providers_in_chain():
    c = _make_config()
    c.analyst_fallback_provider = "github"
    c.analyst_fallback2_provider = "deepseek"
    attempts = []
    with patch.object(claude_analyst._call_api.retry, "sleep"):
        result = analyze_ticker(
            "AAPL", {}, [], c,
            client=_failing_client("boom"),
            fallback_client=_failing_client("boom"),
            fallback2_client=_make_anthropic_client("SIGNAL: BUY\nREASONING: ok."),
            on_attempt=lambda provider, model: attempts.append(provider),
        )
    assert attempts == ["claude"] * 3 + ["github"] * 3 + ["deepseek"]
    assert result["provider_used"] == "deepseek"


def test_on_attempt_failure_does_not_break_analysis():
    """A failing quota write (e.g. locked DB) must never abort the analysis itself."""
    client = _make_anthropic_client("SIGNAL: BUY\nREASONING: ok.")

    def boom(provider, model):
        # Must accept the model arg: with the old one-arg signature this raised
        # TypeError instead of the RuntimeError under test, and passed anyway
        # because _note_attempt swallows everything.
        raise RuntimeError("database is locked")

    result = analyze_ticker("AAPL", {}, [], _make_config(), client=client, on_attempt=boom)
    assert result["signal"] == "BUY"
