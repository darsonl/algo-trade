"""The stop check: the design's situation table, and its place in the scan.

Rows are numbered as in specs/2026-12-28-trailing-stop-design.md.
"""
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import Config
from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db
from discord_bot.bot import SellApproveRejectView, _chunk_message
from main import run_scan
from risk.stop_check import run_stop_check
from screener.daily_prices import DailyPrices, PricesUnavailable

NOW = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)      # 09:35 ET Monday
NEXT_SESSION = NOW + timedelta(days=1)
BOUGHT, FRI, MON = date(2026, 8, 12), date(2026, 8, 14), date(2026, 8, 17)
DUE = DailyPrices(((BOUGHT, 100.0), (date(2026, 8, 13), 90.0), (FRI, 79.0)), (), FRI)
FINE = DailyPrices(((BOUGHT, 100.0), (date(2026, 8, 13), 90.0), (FRI, 95.0)), (), FRI)
SPLIT = DailyPrices(((BOUGHT, 10.0), (date(2026, 8, 13), 9.0), (FRI, 9.5)), ((MON, 10.0),), FRI)
MISSING = DailyPrices(((BOUGHT, 100.0), (date(2026, 8, 13), 90.0), (FRI, None)), (), FRI)
TOO_RECENT = DailyPrices((), (), date(2026, 8, 11))


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "stop.db")
    initialize_db(path)
    return path


@pytest.fixture
def config(db_path):
    c = Config()
    c.db_path = db_path
    c.dry_run = True
    c.stop_alerts_enabled = True
    c.trailing_stop_pct = 20.0
    c.sell_rsi_threshold = 70.0
    c.analyst_call_delay_s = 0
    return c


@pytest.fixture
def bot():
    b = AsyncMock()
    b.send_stop_alert = AsyncMock(side_effect=[f"m{i}" for i in range(1, 99)])
    return b


def _hold(db_path, ticker="AAPL", shares=5.0, cost=90.0, asset_type="stock"):
    with immediate_transaction(db_path) as conn:
        queries.correct_position_tx(
            conn, "create", ticker,
            {"shares": shares, "avg_cost": cost, "purchase_date": BOUGHT.isoformat(),
             "asset_type": asset_type or "stock", "basis_date": BOUGHT.isoformat()},
            "test", NOW)
    if asset_type is None:
        _sql(db_path, "UPDATE positions SET asset_type = NULL WHERE ticker = ?", ticker)


def _sql(db_path, sql, *args):
    with get_cursor(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _recs(db_path):
    return _sql(db_path, "SELECT * FROM recommendations ORDER BY id")


def _silenced(db_path):
    return _sql(db_path, "SELECT stop_silenced FROM positions")[0]["stop_silenced"]


def _pending(db_path, signal="SELL", reason="stop", status="pending", instant=NOW, msg="old"):
    rec_id = queries.create_recommendation(
        db_path, "AAPL", signal, "r", 90.0, None, None,
        sell_reason=reason if signal == "SELL" else None)
    _sql(db_path, "UPDATE recommendations SET status=?, created_at=?, expires_at=?,"
                  " discord_message_id=? WHERE id=?", status,
         instant.strftime("%Y-%m-%d %H:%M:%S"),
         (instant + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"), msg, rec_id)
    return rec_id


def _order(db_path, status="submit_unknown"):
    rec_id = _pending(db_path, "BUY", status="completed")
    with immediate_transaction(db_path) as conn:
        order_id = queries.create_order(
            conn, recommendation_id=rec_id, ticker="AAPL", side="sell", order_type="limit",
            requested_shares=5, reference_price=90.0, limit_price=89.0, instant=NOW)
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


async def _check(bot, config, prices=DUE, *, instant=NOW, price=78.0):
    by_ticker = prices if callable(prices) else (lambda *_a: prices)
    with patch("risk.stop_check.fetch_daily_prices", side_effect=by_ticker), \
         patch("risk.stop_check.fetch_last_price", return_value=price):
        return await run_stop_check(bot, config, instant)


def _summary(bot):
    return "\n".join(c.args[0] for c in bot.send_ops_alert.await_args_list)


# --- row 9: due ---

@pytest.mark.asyncio
async def test_a_due_stock_gets_an_alert(bot, config, db_path):
    _hold(db_path, shares=7.5)
    assert await _check(bot, config) == set()

    rec, = _recs(db_path)
    assert (rec["signal"], rec["status"], rec["sell_reason"]) == ("SELL", "pending", "stop")
    assert (rec["price"], rec["discord_message_id"]) == (78.0, "m1")
    assert rec["reasoning"].startswith("Last close $79.00 on 2026-08-14 is 21.0% below")
    sent = bot.send_stop_alert.await_args.kwargs
    assert (sent["shares"], sent["entry_price"], sent["current_price"]) == (7, 90.0, 78.0)
    assert "1 due, alert posted\n- AAPL: Last close" in _summary(bot)


@pytest.mark.asyncio
async def test_without_a_current_price_the_last_close_is_stored(bot, config, db_path):
    _hold(db_path)
    await _check(bot, config, price=None)
    assert _recs(db_path)[0]["price"] == 79.0
    assert bot.send_stop_alert.await_args.kwargs["current_price"] is None


@pytest.mark.asyncio
async def test_the_percentage_comes_from_the_setting(bot, config, db_path):
    config.trailing_stop_pct = 30.0
    _hold(db_path)
    await _check(bot, config)
    bot.send_stop_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_next_session_replaces_an_unanswered_alert(bot, config, db_path):
    _hold(db_path)
    await _check(bot, config)
    await _check(bot, config, instant=NEXT_SESSION)
    assert [r["status"] for r in _recs(db_path)] == ["expired", "pending"]
    bot.retire_sell_message.assert_awaited_once_with("m1")


@pytest.mark.asyncio
async def test_a_stop_alert_replaces_an_unanswered_rsi_alert(bot, config, db_path):
    _hold(db_path)
    _pending(db_path, reason="rsi_macd")
    await _check(bot, config)
    assert [(r["sell_reason"], r["status"]) for r in _recs(db_path)] == [
        ("rsi_macd", "expired"), ("stop", "pending")]


@pytest.mark.asyncio
async def test_an_alert_that_failed_to_post_is_retried_the_same_session(bot, config, db_path):
    _hold(db_path)
    bot.send_stop_alert.side_effect = [RuntimeError("Discord down"), "m2"]
    await _check(bot, config)
    assert _recs(db_path)[0]["status"] == "expired"
    assert "could not be posted (RuntimeError)" in _summary(bot)
    assert "1 due, but the alert could not be posted" in _summary(bot)
    await _check(bot, config)
    assert _recs(db_path)[1]["discord_message_id"] == "m2"


# --- row 1: split ---

@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stop", "rsi_macd"])
async def test_a_split_withdraws_either_alert_and_asks_for_a_correction(
        bot, config, db_path, reason):
    _hold(db_path)
    _pending(db_path, reason=reason)
    assert await _check(bot, config, SPLIT) == {"AAPL"}
    assert _recs(db_path)[0]["status"] == "expired"
    bot.retire_sell_message.assert_awaited_once_with("old")
    bot.send_stop_alert.assert_not_awaited()
    assert "correct_position.py correct AAPL" in _summary(bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["withdraw_sell_alert", "position_changed"])
async def test_a_split_is_reported_whatever_fails_next(bot, config, db_path, step):
    _hold(db_path)
    _pending(db_path)
    with patch(f"risk.stop_check.queries.{step}",
               side_effect=sqlite3.OperationalError("locked")):
        assert await _check(bot, config, SPLIT) == {"AAPL"}
    assert "1 split, needs a correction" in _summary(bot)
    assert "correct_position.py correct AAPL" in _summary(bot)
    assert "DO NOT approve an older sell alert" in _summary(bot)


@pytest.mark.asyncio
async def test_a_failed_summary_still_returns_the_split_stocks(bot, config, db_path):
    _hold(db_path)
    bot.send_ops_alert.side_effect = sqlite3.OperationalError("locked")
    assert await _check(bot, config, SPLIT) == {"AAPL"}


# --- row 2: unknown ---

@pytest.mark.asyncio
@pytest.mark.parametrize("prices, why", [
    (MISSING, "no close for 2026-08-14"),
    (MagicMock(side_effect=PricesUnavailable("the download was empty")), "download was empty"),
    (MagicMock(side_effect=KeyError("x")), "the check failed (KeyError)"),
])
async def test_an_unreadable_price_is_unknown_and_leaves_the_alert_alone(
        bot, config, db_path, prices, why):
    _hold(db_path)
    _pending(db_path)
    await _check(bot, config, prices)
    assert _recs(db_path)[0]["status"] == "pending"
    assert "1 could not be checked" in _summary(bot) and why in _summary(bot)


@pytest.mark.asyncio
async def test_one_failure_does_not_stop_the_others(bot, config, db_path):
    _hold(db_path, "AAPL")
    _hold(db_path, "MSFT")

    def prices(ticker, *_):
        if ticker == "AAPL":
            raise PricesUnavailable("the download was empty")
        return DUE

    await _check(bot, config, prices)
    assert [r["ticker"] for r in _recs(db_path)] == ["MSFT"]


@pytest.mark.asyncio
async def test_a_position_with_no_recorded_kind_is_unknown(bot, config, db_path):
    _hold(db_path, asset_type=None)
    await _check(bot, config)
    assert "not recorded as a stock or an ETF" in _summary(bot)
    assert _recs(db_path) == []


# --- row 3: not due ---

@pytest.mark.asyncio
async def test_recovering_withdraws_the_alert_and_ends_the_silence(bot, config, db_path):
    _hold(db_path)
    _pending(db_path)
    _sql(db_path, "UPDATE positions SET stop_silenced = 1")
    await _check(bot, config, FINE)
    assert _recs(db_path)[0]["status"] == "expired" and _silenced(db_path) == 0
    assert "1 not due" in _summary(bot) and "AAPL" not in _summary(bot)


@pytest.mark.asyncio
async def test_recovering_leaves_an_rsi_alert_alone(bot, config, db_path):
    _hold(db_path)
    _pending(db_path, reason="rsi_macd")
    await _check(bot, config, FINE)
    assert _recs(db_path)[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_a_stock_not_judged_keeps_its_silence(bot, config, db_path):
    _hold(db_path)
    _sql(db_path, "UPDATE positions SET stop_silenced = 1")
    await _check(bot, config, TOO_RECENT)
    assert _silenced(db_path) == 1


# --- rows 4 to 8, each set up so that the later rows apply too ---

def _setup_waiting(db):
    _order(db)
    _setup_silenced(db)


def _setup_silenced(db):
    _sql(db, "UPDATE positions SET stop_silenced = 1")
    _setup_posted(db)


def _setup_posted(db):
    _pending(db, status="expired")
    _setup_blocked(db)


def _setup_blocked(db):
    _pending(db, "BUY")
    _setup_fraction(db)


def _setup_fraction(db):
    _sql(db, "UPDATE positions SET shares = 0.5")


@pytest.mark.asyncio
@pytest.mark.parametrize("setup, line", [
    (_setup_waiting, "1 due, waiting for an order to finish"),
    (_setup_silenced, "1 due, but you rejected the alert"),
    (_setup_posted, "1 due, already alerted this session"),
    (_setup_blocked, "1 due, but blocked by another recommendation"),
    (_setup_fraction, "1 due, but under one whole share"),
])
async def test_the_first_situation_that_applies_decides(bot, config, db_path, setup, line):
    _hold(db_path)
    setup(db_path)
    before = _recs(db_path)
    await _check(bot, config)
    assert line in _summary(bot) and "- AAPL: Last close $79.00" in _summary(bot)
    bot.send_stop_alert.assert_not_awaited()
    assert _recs(db_path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["SELL", "BUY"])
async def test_an_approved_recommendation_blocks_an_alert(bot, config, db_path, signal):
    _hold(db_path)
    _pending(db_path, signal, "rsi_macd", status="approved")
    await _check(bot, config)
    assert "blocked by another recommendation" in _summary(bot)


@pytest.mark.asyncio
async def test_a_second_scan_in_one_session_posts_nothing_new(bot, config, db_path):
    _hold(db_path)
    await _check(bot, config)
    await _check(bot, config, instant=NOW + timedelta(hours=1))
    assert len(_recs(db_path)) == 1 and bot.send_stop_alert.await_count == 1


# --- the operator acts while prices are downloading ---

@pytest.mark.asyncio
@pytest.mark.parametrize("sql, expected", [
    ("UPDATE positions SET stop_silenced = 1", "you rejected the alert"),
    ("UPDATE positions SET shares = 3", "the position changed during the check"),
    ("UPDATE positions SET status = 'closed'", None),
])
async def test_a_change_during_the_download_wins(bot, config, db_path, sql, expected):
    _hold(db_path)

    def prices(*_):
        _sql(db_path, sql)
        return DUE

    await _check(bot, config, prices)
    assert _recs(db_path) == []
    if expected:
        assert expected in _summary(bot)
    else:
        bot.send_ops_alert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [DUE, FINE, SPLIT])
async def test_a_position_closed_during_the_download_is_left_out(bot, config, db_path, found):
    _hold(db_path)

    def prices(*_):
        _sql(db_path, "UPDATE positions SET status = 'closed'")
        return found

    await _check(bot, config, prices)
    bot.send_ops_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_correction_during_the_download_does_not_end_a_silence(bot, config, db_path):
    """Not due on the old cost, still due on the new one: the Reject must stand."""
    _hold(db_path)
    _sql(db_path, "UPDATE positions SET stop_silenced = 1")

    def prices(*_):
        _sql(db_path, "UPDATE positions SET avg_cost_usd = 125")
        return FINE

    await _check(bot, config, prices)
    assert _silenced(db_path) == 1
    assert "the position changed during the check" in _summary(bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("change, done", [
    ("UPDATE positions SET avg_cost_usd = 125", False),
    ("UPDATE positions SET status = 'closed'", False),
    ("UPDATE positions SET stop_silenced = 1", True),
])
async def test_ending_an_alert_rechecks_the_position_under_the_lock(db_path, change, done):
    _hold(db_path)
    rec_id = _pending(db_path)
    judged = queries.get_open_positions(db_path)[0]
    _sql(db_path, change)
    result = queries.end_stop_alert(db_path, "AAPL", judged=judged, end_silence=True)
    assert result == ((True, "old") if done else (False, None))
    assert queries.get_recommendation(db_path, rec_id)["status"] == (
        "expired" if done else "pending")


@pytest.mark.asyncio
async def test_a_stock_corrected_to_an_etf_gets_no_alert(bot, config, db_path):
    _hold(db_path)

    def last_price(_):          # after the re-read, so only the transaction can see it
        _sql(db_path, "UPDATE positions SET asset_type = 'etf'")
        return 78.0

    with patch("risk.stop_check.fetch_daily_prices", return_value=DUE), \
         patch("risk.stop_check.fetch_last_price", side_effect=last_price):
        await run_stop_check(bot, config, NOW)
    assert _recs(db_path) == []
    assert "the position changed during the check" in _summary(bot)


@pytest.mark.asyncio
async def test_a_reject_during_a_repeat_scan_is_named_as_a_reject(bot, config, db_path):
    _hold(db_path)
    await _check(bot, config)
    bot.send_ops_alert.reset_mock()

    def prices(*_):
        _sql(db_path, "UPDATE positions SET stop_silenced = 1")
        return DUE

    await _check(bot, config, prices)
    assert "you rejected the alert" in _summary(bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused, label", [
    ("already_posted", "already alerted this session"),
    ("approved_exists", "blocked by another recommendation"),
    ("pending_buy", "blocked by another recommendation"),
])
async def test_every_other_refusal_has_a_place_in_the_summary(
        bot, config, db_path, refused, label):
    _hold(db_path)
    with patch("risk.stop_check.queries.replace_sell_alert",
               return_value=queries.SellAlertResult(refused=refused)):
        await _check(bot, config)
    assert label in _summary(bot)


@pytest.mark.asyncio
async def test_reject_then_recover_then_fall_again(bot, config, db_path):
    _hold(db_path)
    await _check(bot, config)
    rec = _recs(db_path)[0]
    config.allowed_discord_user_ids, config.discord_guild_id = "1", 0
    config.discord_channel_id = 0
    click = MagicMock(guild_id=0, channel_id=0)
    click.user.id = 1
    click.response.send_message = AsyncMock()
    view = SellApproveRejectView(rec["id"], "AAPL", 5, 78.0, config, sell_reason="stop")
    with patch("discord_bot.bot._utcnow", return_value=NOW):
        await view.reject.callback.callback(view, click, MagicMock())

    await _check(bot, config, instant=NEXT_SESSION)
    assert bot.send_stop_alert.await_count == 1            # still silent
    await _check(bot, config, FINE, instant=NEXT_SESSION)
    await _check(bot, config, instant=NEXT_SESSION)
    assert bot.send_stop_alert.await_count == 2


# --- who is checked, and the summary ---

@pytest.mark.asyncio
async def test_an_etf_is_ignored_and_no_stocks_means_no_summary(bot, config, db_path):
    _hold(db_path, "VTI", asset_type="etf")
    await _check(bot, config)
    assert _recs(db_path) == []
    bot.send_ops_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_long_summary_is_split_and_names_every_stock(bot, config, db_path):
    names = [f"T{i:02d}" for i in range(40)]
    for name in names:
        _hold(db_path, name)
    await _check(bot, config)
    chunks = [c.args[0] for c in bot.send_ops_alert.await_args_list]
    assert len(chunks) > 1 and all(len(c) < 1950 for c in chunks)
    assert all(f"- {n}:" in "\n".join(chunks) for n in names)
    assert chunks == _chunk_message("\n".join(chunks))


# --- its place in the scan ---

RSI_SELL = {"rsi": 75.0, "price": 170.0, "ma50": 160.0, "volume": 1, "avg_volume": 1,
            "macd_line": -0.5, "signal_line": 0.2, "macd_histogram": -0.7}


async def _scan(bot, config, prices=DUE, **patches):
    bot.send_sell_recommendation = AsyncMock(return_value="rsi")
    with patch("risk.stop_check.fetch_daily_prices", side_effect=lambda *_: prices), \
         patch("risk.stop_check.fetch_last_price", return_value=78.0), \
         patch("main.get_top_sp500_by_fundamentals", return_value=[]) as buy_scan, \
         patch("main.get_universe", return_value=[]), \
         patch("main.fetch_macro_context", return_value={}), \
         patch("main.fetch_news_headlines", return_value=["h"]), \
         patch("main.fetch_technical_data", return_value=RSI_SELL), \
         patch("main.fetch_fundamental_info", return_value={}), \
         patch("main.analyze_sell_ticker",
               return_value={"signal": "SELL", "reasoning": "r"}) as analyst:
        await run_scan(bot, config)
    return buy_scan, analyst


@pytest.mark.asyncio
async def test_the_check_is_off_by_default(bot, config, db_path):
    config.stop_alerts_enabled = Config().stop_alerts_enabled
    _hold(db_path)
    await _scan(bot, config)
    bot.send_stop_alert.assert_not_awaited()
    bot.send_sell_recommendation.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stop_alert_goes_before_the_rsi_rule(bot, config, db_path):
    _hold(db_path)
    _, analyst = await _scan(bot, config)
    bot.send_stop_alert.assert_awaited_once()
    analyst.assert_not_called()


@pytest.mark.asyncio
async def test_the_rsi_rule_skips_a_stock_that_split(bot, config, db_path):
    _hold(db_path)
    _, analyst = await _scan(bot, config, SPLIT)
    analyst.assert_not_called()
    bot.send_sell_recommendation.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_check_runs_after_the_sweep_and_before_marks_and_the_buy_scan(
        bot, config, db_path):
    order = []

    def note(name, result=None):
        async def _f(*_a, **_k):
            order.append(name)
            return result
        return _f

    with patch("main.sweep_terminal_recommendations", note("sweep")), \
         patch("main.run_stop_check", note("stop", set())), \
         patch("main.outcomes.mark_due_outcomes", note("marks")), \
         patch("main.get_universe", side_effect=lambda *_a, **_k: order.append("buy") or []), \
         patch("main.get_top_sp500_by_fundamentals", return_value=[]), \
         patch("main.fetch_macro_context", return_value={}):
        await run_scan(bot, config)
    assert order == ["sweep", "stop", "marks", "buy"]


@pytest.mark.asyncio
async def test_an_error_in_the_check_is_reported_and_the_scan_goes_on(bot, config, db_path):
    with patch("main.run_stop_check", side_effect=RuntimeError("boom")):
        buy_scan, _ = await _scan(bot, config)
    buy_scan.assert_called_once()
    assert "The stop check failed (RuntimeError)" in _summary(bot)


@pytest.mark.asyncio
async def test_a_buy_post_past_its_24_hours_does_not_block_an_alert(bot, config, db_path):
    _hold(db_path)
    _pending(db_path, "BUY", instant=datetime.now(timezone.utc) - timedelta(hours=25))
    await _scan(bot, config)
    assert [r["status"] for r in _recs(db_path)] == ["expired", "pending"]
    bot.send_stop_alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_downloads_do_not_block_the_event_loop(bot, config, db_path):
    _hold(db_path)
    here, seen = threading.get_ident(), []

    def prices(*_):
        seen.append(threading.get_ident())
        return DUE

    await _check(bot, config, prices)
    assert seen and here not in seen
