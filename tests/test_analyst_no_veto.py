"""Stocks are posted whatever the analyst says; ETFs still need its BUY.

specs/2026-12-26-analyst-no-veto-preregistration.md
"""
import sqlite3
from contextlib import closing
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from analyst.claude_analyst import build_prompt, stock_prompt_version
from config import Config
from database.models import initialize_db
from discord_bot.embeds import build_recommendation_embed
from screener.fundamentals import Verdict, pe_direction

REGISTERED_STOCK_PROMPT = "e7647574d89941b5601f55da07b271465055995a0e448ad2e2dcea3eb6777a9b"
CLEAN = {"price": 110.0, "rsi": 55.0, "ma50": 100.0}
HOT = {"price": 110.0, "rsi": 85.0, "ma50": 100.0}


def _config(tmp_path, veto=False):
    c = Config()
    c.db_path = str(tmp_path / "s.db")
    c.dry_run = True
    c.max_rsi = 70.0
    c.analyst_call_delay_s = 0
    c.analyst_stock_veto = veto
    initialize_db(c.db_path)
    return c


async def _scan(cfg, analyze, tech=CLEAN, info=None, news=None):
    """One stock through the real loop and database; `analyze` replaces the model."""
    bot = MagicMock()
    bot.send_ops_alert = AsyncMock()
    bot.send_recommendation = AsyncMock(return_value="1")
    with patch.object(main, "get_top_sp500_by_fundamentals", return_value=[]), \
         patch.object(main, "get_universe", return_value=["AAPL"]), \
         patch.object(main, "partition_watchlist", side_effect=lambda t, i=None: (["AAPL"], [])), \
         patch.object(main, "fetch_macro_context", return_value={}), \
         patch.object(main, "_drain_ops_outbox", new=AsyncMock()), \
         patch.object(main.outcomes, "mark_due_outcomes", new=AsyncMock(return_value=0)), \
         patch.object(main.yf, "Ticker"), \
         patch.object(main, "fetch_eps_data", return_value=None), \
         patch.object(main, "fetch_fundamental_info",
                      return_value=info or {"trailingPE": 20.0, "forwardPE": 15.0, "currentPrice": 110.0}), \
         patch.object(main, "evaluate_fundamentals", return_value=Verdict(True, None, {})), \
         patch.object(main, "fetch_news_headlines", news or MagicMock(return_value=["h"])), \
         patch.object(main, "fetch_technical_data", return_value=dict(tech)), \
         patch.object(main, "analyze_ticker", analyze):
        await main.run_scan(bot, cfg)
    return bot


def _says(signal):
    return MagicMock(return_value={"signal": signal, "reasoning": "why", "confidence": "high",
                                   "provider_used": "gemini", "model_used": "m", "prompt": "THE PROMPT"})


def _rows(cfg, table="shadow_observations"):
    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


def test_the_veto_is_off_by_default(monkeypatch):
    monkeypatch.delenv("ANALYST_STOCK_VETO", raising=False)
    assert Config().analyst_stock_veto is False


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["HOLD", "SKIP"])
async def test_a_stock_the_analyst_dislikes_is_posted_with_its_verdict(tmp_path, signal):
    cfg = _config(tmp_path)
    bot = await _scan(cfg, _says(signal))
    sent = bot.send_recommendation.call_args.kwargs
    assert (sent["signal"], sent["analyst_verdict"]) == ("BUY", signal)
    row = _rows(cfg)[0]
    assert (row["outcome"], row["analyst_signal"]) == ("recommended", signal)
    assert row["analyst_prompt"] == "THE PROMPT"
    assert _rows(cfg, "recommendations")[0]["signal"] == "BUY"


@pytest.mark.asyncio
async def test_the_technical_gate_still_stops_a_stock_and_is_named(tmp_path):
    cfg = _config(tmp_path)
    bot = await _scan(cfg, _says("HOLD"), tech=HOT)
    bot.send_recommendation.assert_not_awaited()
    row = _rows(cfg)[0]
    assert (row["outcome"], row["reject_reason"]) == ("rejected_technical", "rsi_above_max")


@pytest.mark.asyncio
async def test_an_analyst_outage_does_not_stop_a_post(tmp_path):
    cfg = _config(tmp_path)
    bot = await _scan(cfg, MagicMock(side_effect=RuntimeError("503")))
    assert bot.send_recommendation.call_args.kwargs["analyst_verdict"] == "none"
    row = _rows(cfg)[0]
    assert (row["outcome"], row["analyst_signal"]) == ("recommended", None)
    assert any("no verdict on 1 stock" in c.args[0] for c in bot.send_ops_alert.await_args_list)


@pytest.mark.asyncio
async def test_a_spent_quota_does_not_stop_a_post(tmp_path):
    cfg = _config(tmp_path)
    analyze = _says("BUY")
    with patch.object(main, "all_providers_exhausted", return_value=True):
        bot = await _scan(cfg, analyze)
    analyze.assert_not_called()
    bot.send_recommendation.assert_awaited_once()


@pytest.mark.asyncio
async def test_with_the_veto_on_an_outage_is_an_error_again(tmp_path):
    cfg = _config(tmp_path, veto=True)
    bot = await _scan(cfg, MagicMock(side_effect=RuntimeError("503")))
    bot.send_recommendation.assert_not_awaited()
    assert _rows(cfg)[0]["outcome"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("signal,posts", [("HOLD", 0), ("BUY", 1)])
async def test_an_etf_still_needs_the_analysts_buy(tmp_path, signal, posts):
    """The analyst is an ETF's only filter: without the veto every one is posted."""
    cfg = _config(tmp_path)
    bot = MagicMock()
    bot.send_ops_alert = AsyncMock()
    bot.send_etf_recommendation = AsyncMock(return_value="1")
    with patch.object(main, "partition_watchlist", side_effect=lambda t, i=None: ([], ["SPY"])), \
         patch.object(main, "fetch_macro_context", return_value={}), \
         patch.object(main, "_drain_ops_outbox", new=AsyncMock()), \
         patch.object(main.outcomes, "mark_due_outcomes", new=AsyncMock(return_value=0)), \
         patch.object(main.yf, "Ticker"), \
         patch.object(main, "fetch_technical_data", return_value=dict(CLEAN)), \
         patch.object(main, "fetch_fundamental_info", return_value={}), \
         patch.object(main, "fetch_news_headlines", return_value=[]), \
         patch.object(main, "analyze_etf_ticker", _says(signal)):
        await main.run_scan_etf(bot, cfg)
    assert bot.send_etf_recommendation.await_count == posts


# --- cache ---

@pytest.mark.asyncio
async def test_a_cache_hit_is_labelled_and_an_older_wording_is_not_reused(tmp_path):
    cfg = _config(tmp_path)
    fresh = AsyncMock(return_value={"signal": "BUY", "reasoning": "r"})
    first = await main.analyze_with_cache(cfg, "AAPL", ["h"], fresh, prompt_version="v1")
    again = await main.analyze_with_cache(cfg, "AAPL", ["h"], fresh, prompt_version="v1")
    assert (first.get("cache_hit"), again["cache_hit"], fresh.await_count) == (None, True, 1)
    await main.analyze_with_cache(cfg, "AAPL", ["h"], fresh, prompt_version="v2")
    assert fresh.await_count == 2


@pytest.mark.asyncio
async def test_a_verdict_without_news_is_still_only_kept_for_a_day(tmp_path):
    """The version must not make an empty headline list look like a full one."""
    cfg = _config(tmp_path)
    fresh = AsyncMock(return_value={"signal": "BUY", "reasoning": "r"})
    for day in (date(2026, 12, 28), date(2026, 12, 29)):
        with patch.object(main, "date") as clock:
            clock.today.return_value = day
            await main.analyze_with_cache(cfg, "AAPL", [], fresh, prompt_version="v1")
    assert fresh.await_count == 2


@pytest.mark.asyncio
async def test_a_failed_news_fetch_does_not_stop_a_post(tmp_path):
    cfg = _config(tmp_path)
    analyze = _says("HOLD")
    bot = await _scan(cfg, analyze, news=MagicMock(side_effect=RuntimeError("down")))
    bot.send_recommendation.assert_awaited_once()
    assert analyze.call_args.args[2] == []


@pytest.mark.asyncio
async def test_the_scan_records_a_cache_hit(tmp_path):
    cfg = _config(tmp_path)
    analyze = _says("HOLD")
    await _scan(cfg, analyze, tech=HOT)
    await _scan(cfg, analyze, tech=HOT)
    assert analyze.call_count == 1
    assert [r["cache_hit"] for r in _rows(cfg)] == [0, 1]


# --- the prompt ---

def test_the_stock_prompt_is_the_registered_one():
    """A wording change ends the registration (specs/2026-12-26-..., section 6).
    If that is intended, register the new hash there first, then here."""
    assert stock_prompt_version() == REGISTERED_STOCK_PROMPT


def test_the_prompt_states_today_and_the_horizon():
    text = build_prompt("AAPL", {}, [], today=date(2026, 12, 28))
    assert "Today: Dec 28, 2026" in text
    assert "over the next five trading days" in text


@pytest.mark.parametrize("trailing,forward,expected", [
    (61.4, 15.4, "contracting"),   # earnings recovering: the multiple shrinks
    (8.3, 21.6, "expanding"),
    (20.0, 20.5, "stable"),
    (None, 15.0, "N/A"), (20.0, None, "N/A"), (-5.0, 15.0, "N/A"),
])
def test_pe_direction_names_what_the_multiple_does(trailing, forward, expected):
    assert pe_direction(trailing, forward) == expected


@pytest.mark.asyncio
async def test_the_scan_passes_direction_today_and_days_to_earnings(tmp_path):
    from datetime import datetime, timedelta, timezone
    session = main.market_session_date()
    when = datetime.combine(session + timedelta(days=30), datetime.min.time(), timezone.utc)
    analyze = _says("BUY")
    await _scan(_config(tmp_path), analyze,
                info={"trailingPE": 61.4, "forwardPE": 15.4, "currentPrice": 110.0,
                      "earningsTimestamp": when.timestamp()})
    sent = analyze.call_args.kwargs
    assert sent["fundamental_trend"]["pe_direction"] == "contracting"
    assert sent["today"] == session
    assert sent["earnings_date"].endswith("(in 30 days)")


# --- the post ---

def test_the_embed_says_when_the_analyst_disagrees():
    def embed(verdict):
        return build_recommendation_embed("AAPL", "BUY", "why", 1.0, None, None, analyst_verdict=verdict)
    field = {v: next(f.value for f in embed(v).fields if f.name == "Analyst") for v in ("BUY", "HOLD", "none")}
    assert field["BUY"] == "BUY"
    assert "HOLD" in field["HOLD"] and "not agree" in field["HOLD"]
    assert field["none"] == "No verdict"
    assert embed("HOLD").color != embed("BUY").color
