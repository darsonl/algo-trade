"""Repairs to the existing buy and sell records (trailing-stop design, Part 1).

Three faults share one shape: something finished kept blocking something new.
A dry-run buy stayed `approved` for good, an unanswered sell alert outlived the
session that posted it, and a refused order said "approve again" on buttons
that no longer answered.
"""
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import Config
from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db
from discord_bot.bot import (
    ApproveRejectView,
    SellApproveRejectView,
    TradingBot,
    build_view_for_recommendation,
)
from main import run_scan
from risk import kill_switch
from risk.preflight import BrokerSnapshot
from schwab_client.quotes import Quote

NOW = datetime(2026, 8, 17, 15, 0, tzinfo=timezone.utc)       # 11:00 ET Monday
NEXT_SESSION = NOW + timedelta(days=1)
APPROVER = 1001


@pytest.fixture
def db_path():
    path = os.path.join(tempfile.mkdtemp(), "repairs.db")
    initialize_db(path)
    kill_switch.init(path, env_default=True)
    return path


@pytest.fixture
def config(db_path):
    c = Config()
    c.db_path = db_path
    c.dry_run = True
    c.allowed_discord_user_ids = str(APPROVER)
    c.discord_guild_id = 0
    c.discord_channel_id = 0
    c.max_position_size_usd = 500.0
    c.max_portfolio_usd = 20000.0
    c.max_daily_notional_usd = 20000.0
    c.approval_price_tolerance_pct = 2.0
    c.approval_slippage_buffer_pct = 0.5
    c.sell_rsi_threshold = 70.0
    c.analyst_call_delay_s = 0
    return c


def _rows(db_path, sql, *args):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args)]


def _rec(db_path, rec_id):
    return dict(queries.get_recommendation(db_path, rec_id))


def _position(db_path, ticker="AAPL"):
    return _rows(db_path, "SELECT * FROM positions WHERE ticker = ?", ticker)[0]


def _recommend(db_path, signal, *, price=100.0, sell_reason=None, asset_type="stock",
               message_id=None, ticker="AAPL"):
    rec_id = queries.create_recommendation(
        db_path, ticker, signal, "because", price, None, None,
        asset_type=asset_type, sell_reason=sell_reason,
    )
    with get_cursor(db_path) as conn:
        conn.execute(
            "UPDATE recommendations SET created_at = ?, expires_at = ? WHERE id = ?",
            (NOW.strftime("%Y-%m-%d %H:%M:%S"),
             (NOW + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"), rec_id),
        )
    if message_id:
        queries.set_discord_message_id(db_path, rec_id, message_id)
    return rec_id


def _alert(db_path, reason="stop", instant=NOW, message_id=None, judged=None, **kw):
    if judged is None:
        judged = next(iter(queries.get_open_positions(db_path)), None)
    result = queries.replace_sell_alert(
        db_path, ticker="AAPL", sell_reason=reason, price=kw.get("price", 79.0),
        reasoning="fell", confidence=None, instant=instant, judged=judged,
    )
    if message_id and result.rec_id:
        queries.set_discord_message_id(db_path, result.rec_id, message_id)
    return result


def _interaction(user_id=APPROVER):
    it = MagicMock()
    it.user.id = user_id
    it.guild_id = 0
    it.channel_id = 0
    it.response.send_message = AsyncMock()
    it.response.defer = AsyncMock()
    it.followup.send = AsyncMock()
    return it


async def _click(view, button="approve", *, price=100.0, interaction=None,
                 snapshot=None, place=None, now=NOW):
    interaction = interaction or _interaction()
    quote = Quote(symbol="AAPL", bid=price - 0.1, ask=price, last=price,
                  quote_time=now - timedelta(seconds=1))
    snapshot = snapshot or BrokerSnapshot([], [])
    with patch("discord_bot.bot.fetch_quote", return_value=quote), \
         patch("discord_bot.bot.collect_broker_snapshot", return_value=snapshot), \
         patch("discord_bot.bot._utcnow", return_value=now), \
         patch("discord_bot.bot._call_place_order", side_effect=place), \
         patch("schwab_client.auth.get_client", return_value=MagicMock()):
        await getattr(view, button).callback.callback(view, interaction, MagicMock())
    return interaction


# --- a simulated approval finishes, or did not happen ---

@pytest.mark.asyncio
async def test_a_dry_run_buy_no_longer_blocks_a_sell_alert(config, db_path):
    rec_id = _recommend(db_path, "BUY")
    await _click(ApproveRejectView(rec_id, "AAPL", 100.0, config))

    assert _rec(db_path, rec_id)["status"] == "completed"
    assert _alert(db_path).refused is None


@pytest.mark.asyncio
async def test_a_dry_run_buy_records_todays_facts(config, db_path):
    rec_id = _recommend(db_path, "BUY", asset_type="etf")
    await _click(ApproveRejectView(rec_id, "AAPL", 100.0, config))

    trade = _rows(db_path, "SELECT * FROM trades")[0]
    assert (trade["side"], trade["price"], trade["order_type"]) == ("buy", 100.0, "limit")
    assert trade["limit_price"] == pytest.approx(100.5)
    assert trade["order_id"] is None
    assert trade["executed_at"] == "2026-08-17 15:00:00"
    position = _position(db_path)
    assert position["shares"] == trade["shares"]
    assert position["asset_type"] == "etf"
    assert position["entry_date"] == "2026-08-17"
    assert position["basis_date"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_failure_while_recording_undoes_the_approval(config, db_path, side):
    if side == "buy":
        rec_id = _recommend(db_path, "BUY")
        view = ApproveRejectView(rec_id, "AAPL", 100.0, config)
    else:
        queries.create_position(db_path, "AAPL", 5, 90.0)
        rec_id = _recommend(db_path, "SELL")
        view = SellApproveRejectView(rec_id, "AAPL", 5, 100.0, config)
    # Fails AFTER the claim and after the trade row, on the position write.
    with get_cursor(db_path) as conn:
        conn.execute("""CREATE TRIGGER boom BEFORE %s ON positions
                        BEGIN SELECT RAISE(ABORT, 'disk trouble'); END"""
                     % ("INSERT" if side == "buy" else "UPDATE"))

    with pytest.raises(sqlite3.Error):
        await _click(view)

    assert _rec(db_path, rec_id)["status"] == "pending"
    assert _rows(db_path, "SELECT * FROM trades") == []


@pytest.mark.asyncio
async def test_a_simulated_sale_is_undone_when_its_position_closed_meanwhile(config, db_path):
    """The guards read the book, then the position changes, then we record."""
    queries.create_position(db_path, "AAPL", 5, 90.0)
    rec_id = _recommend(db_path, "SELL")
    view = SellApproveRejectView(rec_id, "AAPL", 5, 100.0, config)
    stale = BrokerSnapshot(
        [{"symbol": "AAPL", "quantity": 5.0, "market_value": 500.0, "avg_price": 90.0}], [])
    queries.close_position(db_path, "AAPL")

    with patch("discord_bot.bot.guard_snapshot", return_value=stale):
        interaction = await _click(view)

    assert _rec(db_path, rec_id)["status"] == "pending"
    assert _rows(db_path, "SELECT * FROM trades") == []
    assert "not sold" in interaction.followup.send.call_args[0][0]


@pytest.mark.asyncio
async def test_seven_and_a_half_shares_sell_as_seven(config, db_path):
    queries.create_position(db_path, "AAPL", 7.5, 90.0)
    rec_id = _recommend(db_path, "SELL")
    await _click(SellApproveRejectView(rec_id, "AAPL", 7.5, 100.0, config))

    assert _rows(db_path, "SELECT shares FROM trades")[0]["shares"] == 7
    position = _position(db_path)
    assert (position["status"], position["shares"]) == ("open", 0.5)


# --- the two recording functions ---

def _sell_tx(db_path, rec_id, shares):
    with immediate_transaction(db_path) as conn:
        return queries.record_sale_tx(
            conn, recommendation_id=rec_id, ticker="AAPL", shares=shares, price=100.0,
            order_id="B-1", executed_at=NOW)


def test_selling_more_than_stored_closes_and_says_so(db_path):
    queries.create_position(db_path, "AAPL", 5, 90.0)
    message = _sell_tx(db_path, _recommend(db_path, "SELL"), 8)

    assert "AAPL" in message
    assert _position(db_path)["status"] == "closed"
    trade = _rows(db_path, "SELECT * FROM trades")[0]
    assert (trade["shares"], trade["cost_basis"], trade["order_id"]) == (8, 90.0, "B-1")


def test_a_sale_with_no_open_position_has_no_cost_basis(db_path):
    message = _sell_tx(db_path, _recommend(db_path, "SELL"), 5)
    assert "AAPL" in message
    assert _rows(db_path, "SELECT * FROM trades")[0]["cost_basis"] is None
    assert queries.get_trade_stats(db_path) is None


def test_an_exact_sale_closes_without_a_message(db_path):
    queries.create_position(db_path, "AAPL", 5, 90.0)
    assert _sell_tx(db_path, _recommend(db_path, "SELL"), 5) is None
    assert _position(db_path)["status"] == "closed"


def test_float_dust_does_not_keep_a_position_open(db_path):
    queries.create_position(db_path, "AAPL", 0.1 + 0.2, 90.0)
    assert _sell_tx(db_path, _recommend(db_path, "SELL"), 0.3) is None
    assert _position(db_path)["status"] == "closed"


def _set_flags(db_path):
    with get_cursor(db_path) as conn:
        conn.execute("""UPDATE positions SET sell_blocked = 1, stop_silenced = 1,
                        basis_date = '2026-08-10', entry_date = '2026-08-01'""")


def _buy_tx(db_path, rec_id, shares=5, price=120.0):
    with immediate_transaction(db_path) as conn:
        queries.record_buy_tx(
            conn, recommendation_id=rec_id, ticker="AAPL", shares=shares, price=price,
            asset_type="stock", order_id=None, limit_price=None, executed_at=NOW,
            purchase_date=NOW.date())


def test_reopening_a_position_clears_what_the_last_one_left(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    _set_flags(db_path)
    queries.close_position(db_path, "AAPL")
    _buy_tx(db_path, _recommend(db_path, "BUY"))

    p = _position(db_path)
    assert (p["sell_blocked"], p["stop_silenced"], p["basis_date"]) == (0, 0, None)
    assert (p["entry_date"], p["shares"], p["avg_cost_usd"]) == ("2026-08-17", 5, 120.0)


def test_adding_shares_keeps_flags_and_dates_and_averages_cost(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    _set_flags(db_path)
    _buy_tx(db_path, _recommend(db_path, "BUY"))

    p = _position(db_path)
    assert (p["sell_blocked"], p["stop_silenced"], p["basis_date"]) == (1, 1, "2026-08-10")
    assert (p["entry_date"], p["shares"], p["avg_cost_usd"]) == ("2026-08-01", 10, 110.0)


# --- a refused order can be approved again ---

def _refusal():
    error = RuntimeError("HTTP 400")
    error.response = MagicMock(status_code=400)
    return error


def _accepted(*_):
    return MagicMock(status_code=201, headers={"Location": "https://x/orders/B-9"})


HELD = BrokerSnapshot(
    [{"symbol": "AAPL", "quantity": 5.0, "market_value": 500.0, "avg_price": 90.0}], [])


def _live_view(config, db_path, side):
    config.dry_run = False
    if side == "buy":
        rec_id = _recommend(db_path, "BUY")
        return rec_id, ApproveRejectView(rec_id, "AAPL", 100.0, config), BrokerSnapshot([], [])
    queries.create_position(db_path, "AAPL", 5, 90.0)
    rec_id = _recommend(db_path, "SELL")
    return rec_id, SellApproveRejectView(rec_id, "AAPL", 5, 100.0, config), HELD


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_refused_order_keeps_its_buttons_and_can_be_approved_again(config, db_path, side):
    """is_finished() is the real assertion: calling a callback directly works
    even on a stopped view, so a second click here proves nothing by itself."""
    rec_id, view, book = _live_view(config, db_path, side)
    await _click(view, snapshot=book, place=_refusal())
    assert _rec(db_path, rec_id)["status"] == "pending"
    assert not view.is_finished()

    await _click(view, snapshot=book, place=_accepted)
    assert _rec(db_path, rec_id)["status"] == "approved"
    assert view.is_finished()
    assert [r["status"] for r in _rows(db_path, "SELECT status FROM orders ORDER BY id")] \
        == ["submit_failed", "submitted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_an_unknown_outcome_ends_the_buttons(config, db_path, side):
    rec_id, view, book = _live_view(config, db_path, side)
    await _click(view, snapshot=book, place=TimeoutError("read timed out"))
    assert _rec(db_path, rec_id)["status"] == "approved"
    assert view.is_finished()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_refusal_and_its_reopening_are_saved_together(config, db_path, side):
    rec_id, view, _ = _live_view(config, db_path, side)
    with get_cursor(db_path) as conn:
        order_id = queries.create_order(
            conn, recommendation_id=rec_id, ticker="AAPL", side=side, order_type="limit",
            requested_shares=5, reference_price=100.0, limit_price=100.0, instant=NOW)
        conn.execute("UPDATE recommendations SET status = 'approved' WHERE id = ?", (rec_id,))
        conn.execute("""CREATE TRIGGER boom BEFORE UPDATE ON recommendations
                        BEGIN SELECT RAISE(ABORT, 'disk trouble'); END""")

    with pytest.raises(sqlite3.Error):
        view._settle(order_id, MagicMock(status="submit_failed", message="no"))
    assert _rows(db_path, "SELECT status FROM orders")[0]["status"] == "pending_submit"


# --- replace_sell_alert ---

def test_a_new_alert_replaces_an_unanswered_one(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    old = _alert(db_path, "rsi_macd", message_id="111")
    new = _alert(db_path, "stop", instant=NEXT_SESSION)

    assert new.replaced_message_id == "111"
    assert _rec(db_path, old.rec_id)["status"] == "expired"
    row = _rec(db_path, new.rec_id)
    assert (row["status"], row["signal"], row["sell_reason"]) == ("pending", "SELL", "stop")
    assert (row["created_at"], row["expires_at"]) == ("2026-08-18 15:00:00", "2026-08-19 15:00:00")


@pytest.mark.parametrize("reason,flag", [("stop", "stop_silenced"), ("rsi_macd", "sell_blocked")])
def test_a_reject_that_lands_first_refuses_the_replacement(db_path, reason, flag):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    old = _alert(db_path, reason)
    assert queries.reject_sell_alert(db_path, old.rec_id, "AAPL", reason, NOW)
    assert _position(db_path)[flag] == 1

    assert _alert(db_path, reason).refused == "silenced"
    other = "rsi_macd" if reason == "stop" else "stop"
    assert _alert(db_path, other).refused is None


@pytest.mark.parametrize("case", ["no_position", "approved_exists", "pending_buy"])
def test_each_refusal_changes_nothing(db_path, case):
    if case != "no_position":
        queries.create_position(db_path, "AAPL", 5, 100.0)
        rec_id = _recommend(db_path, "BUY" if case == "pending_buy" else "SELL")
        if case == "approved_exists":
            queries.claim_recommendation(db_path, rec_id, "approved")
    before = _rows(db_path, "SELECT * FROM recommendations")

    result = _alert(db_path)
    assert (result.rec_id, result.replaced_message_id, result.refused) == (None, None, case)
    assert _rows(db_path, "SELECT * FROM recommendations") == before


def test_an_unknown_reason_is_refused(db_path):
    with pytest.raises(ValueError):
        _alert(db_path, "hunch")


@pytest.mark.asyncio
async def test_a_click_on_a_replaced_alert_is_refused(config, db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    old = _alert(db_path, price=100.0)
    view = SellApproveRejectView(old.rec_id, "AAPL", 5, 100.0, config, sell_reason="stop")
    _alert(db_path, instant=NOW)
    await _click(view)

    assert _rows(db_path, "SELECT * FROM trades") == []
    assert _position(db_path)["status"] == "open"


# --- the small reads and writes both sell rules use ---

def test_withdrawing_an_alert_can_be_limited_to_one_reason(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    alert = _alert(db_path, "rsi_macd", message_id="222")
    assert queries.withdraw_sell_alert(db_path, "AAPL", "stop") is None
    assert _rec(db_path, alert.rec_id)["status"] == "pending"
    assert queries.withdraw_sell_alert(db_path, "AAPL") == "222"
    assert _rec(db_path, alert.rec_id)["status"] == "expired"


def test_withdrawing_never_touches_a_buy_or_an_approved_sale(db_path):
    buy = _recommend(db_path, "BUY")
    sale = _recommend(db_path, "SELL", ticker="MSFT")
    queries.claim_recommendation(db_path, sale, "approved")
    queries.withdraw_sell_alert(db_path, "AAPL")
    queries.withdraw_sell_alert(db_path, "MSFT")
    assert _rec(db_path, buy)["status"] == "pending"
    assert _rec(db_path, sale)["status"] == "approved"


def test_posted_this_session_ignores_failed_posts_other_reasons_and_other_sessions(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)

    def posted(reason="stop", instant=NOW):
        return queries.sell_alert_posted_this_session(db_path, "AAPL", reason, instant)

    alert = _alert(db_path)
    assert not posted()                         # never reached Discord
    queries.set_discord_message_id(db_path, alert.rec_id, "333")
    assert posted()
    assert not posted("rsi_macd")
    assert not posted(instant=NEXT_SESSION)
    queries.withdraw_sell_alert(db_path, "AAPL")
    assert posted()                             # withdrawn, but it was posted


def test_active_recommendation_blocking_order_and_unsilencing(db_path):
    assert queries.get_active_recommendation(db_path, "AAPL") is None
    rec_id = _recommend(db_path, "SELL", sell_reason="stop")
    assert queries.get_active_recommendation(db_path, "AAPL")["id"] == rec_id
    queries.claim_recommendation(db_path, rec_id, "approved")
    assert queries.get_active_recommendation(db_path, "AAPL")["id"] == rec_id
    queries.update_recommendation_status(db_path, rec_id, "completed")
    assert queries.get_active_recommendation(db_path, "AAPL") is None

    assert not queries.has_blocking_order(db_path, "AAPL")
    with get_cursor(db_path) as conn:
        order_id = queries.create_order(
            conn, recommendation_id=rec_id, ticker="AAPL", side="sell", order_type="limit",
            requested_shares=5, reference_price=100.0, limit_price=99.0, instant=NOW)
    assert queries.has_blocking_order(db_path, "AAPL")
    assert not queries.has_blocking_order(db_path, "MSFT")
    with get_cursor(db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "timeout")
    assert queries.has_blocking_order(db_path, "AAPL")
    with get_cursor(db_path) as conn:
        queries.mark_order_submit_failed(conn, order_id, "refused")
    assert not queries.has_blocking_order(db_path, "AAPL")

    queries.create_position(db_path, "AAPL", 5, 100.0)
    _set_flags(db_path)
    held = queries.get_open_positions(db_path)[0]
    queries.end_stop_alert(db_path, "AAPL", judged=held, end_silence=True)
    p = _position(db_path)
    assert (p["stop_silenced"], p["sell_blocked"]) == (0, 1)


# --- Reject ---

@pytest.mark.asyncio
async def test_an_unauthorized_reject_changes_nothing(config, db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    rec_id = _alert(db_path).rec_id
    view = SellApproveRejectView(rec_id, "AAPL", 5, 79.0, config, sell_reason="stop")
    interaction = await _click(view, "reject", interaction=_interaction(user_id=999))

    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    assert _rec(db_path, rec_id)["status"] == "pending"
    p = _position(db_path)
    assert (p["stop_silenced"], p["sell_blocked"]) == (0, 0)
    assert not view.is_finished()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,flags,until", [
    ("stop", (1, 0), "stop"), ("rsi_macd", (0, 1), "RSI"), (None, (0, 1), "RSI"),
])
async def test_reject_silences_only_the_rule_that_posted(config, db_path, reason, flags, until):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    rec_id = _recommend(db_path, "SELL", sell_reason=reason)
    view = build_view_for_recommendation(queries.get_recommendation(db_path, rec_id), config)
    interaction = await _click(view, "reject")

    p = _position(db_path)
    assert (p["stop_silenced"], p["sell_blocked"]) == flags
    message = interaction.response.send_message.call_args[0][0]
    assert f"<@{APPROVER}>" in message and until in message
    assert view.is_finished()


def test_the_rejection_and_the_silence_are_saved_together(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    rec_id = _alert(db_path).rec_id
    with get_cursor(db_path) as conn:
        conn.execute("""CREATE TRIGGER boom BEFORE UPDATE ON positions
                        BEGIN SELECT RAISE(ABORT, 'disk trouble'); END""")
    with pytest.raises(sqlite3.Error):
        queries.reject_sell_alert(db_path, rec_id, "AAPL", "stop", NOW)
    assert _rec(db_path, rec_id)["status"] == "pending"


def test_a_lost_reject_silences_nothing(db_path):
    queries.create_position(db_path, "AAPL", 5, 100.0)
    rec_id = _alert(db_path).rec_id
    queries.claim_recommendation(db_path, rec_id, "approved")
    assert not queries.reject_sell_alert(db_path, rec_id, "AAPL", "stop", NOW)
    assert _position(db_path)["stop_silenced"] == 0


# --- removing the old buttons ---

@pytest.mark.asyncio
async def test_retiring_a_message_removes_its_buttons(config):
    bot = TradingBot(config)
    channel = MagicMock()
    channel.get_partial_message.return_value.edit = AsyncMock()
    bot._cached_channel = channel
    await bot.retire_sell_message("444")
    channel.get_partial_message.assert_called_once_with(444)
    channel.get_partial_message.return_value.edit.assert_awaited_once_with(view=None)


@pytest.mark.asyncio
async def test_retiring_a_message_never_raises_and_gives_up(config):
    import asyncio
    bot = TradingBot(config)
    channel = MagicMock()
    bot._cached_channel = channel
    channel.get_partial_message.return_value.edit = AsyncMock(side_effect=RuntimeError("404"))
    await bot.retire_sell_message("444")
    await bot.retire_sell_message("not a number")

    async def _hang(**_):
        await asyncio.Event().wait()

    channel.get_partial_message.return_value.edit = _hang
    with patch("discord_bot.bot.RETIRE_MESSAGE_TIMEOUT_S", 0.01):
        await asyncio.wait_for(bot.retire_sell_message("444"), timeout=5)


# --- the RSI/MACD check in the scan ---

OVERBOUGHT = {"rsi": 75.0, "price": 170.0, "ma50": 160.0, "volume": 1, "avg_volume": 1,
              "macd_line": -0.5, "signal_line": 0.2, "macd_histogram": -0.7}


@pytest.fixture
def bot():
    b = AsyncMock()
    b.send_sell_recommendation = AsyncMock(side_effect=["m1", "m2", "m3"])
    return b


async def _scan(bot, config):
    """One stock scan with no buy candidates. Returns the analyst mock."""
    verdict = {"signal": "SELL", "reasoning": "Overbought", "provider_used": "gemini"}
    with patch("main.get_universe", return_value=[]), \
         patch("main.get_top_sp500_by_fundamentals", return_value=[]), \
         patch("main.fetch_macro_context", return_value={}), \
         patch("main.fetch_fundamental_info", return_value={}), \
         patch("main.fetch_news_headlines", return_value=[]), \
         patch("main.fetch_technical_data", return_value=OVERBOUGHT), \
         patch("main.analyze_sell_ticker", return_value=verdict) as analyst:
        await run_scan(bot, config)
    return analyst


def _age_alerts(db_path):
    """Move every recommendation back a session, still unexpired."""
    with get_cursor(db_path) as conn:
        conn.execute("UPDATE recommendations SET created_at = datetime(created_at, '-2 days')")


@pytest.mark.asyncio
async def test_an_unanswered_alert_is_replaced_at_the_next_session(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)
    await _scan(bot, config)
    _age_alerts(db_path)
    await _scan(bot, config)

    recs = _rows(db_path, "SELECT * FROM recommendations ORDER BY id")
    assert [(r["status"], r["sell_reason"], r["discord_message_id"]) for r in recs] \
        == [("expired", "rsi_macd", "m1"), ("pending", "rsi_macd", "m2")]
    bot.retire_sell_message.assert_awaited_once_with("m1")


@pytest.mark.asyncio
async def test_a_second_scan_in_a_session_asks_the_analyst_nothing(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)
    assert (await _scan(bot, config)).call_count == 1
    assert (await _scan(bot, config)).call_count == 0
    assert bot.send_sell_recommendation.await_count == 1


@pytest.mark.asyncio
async def test_an_alert_that_failed_to_post_is_retried(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)
    bot.send_sell_recommendation.side_effect = [RuntimeError("Discord down"), "m2"]
    await _scan(bot, config)
    assert [r["status"] for r in _rows(db_path, "SELECT * FROM recommendations")] == ["expired"]
    assert any("AAPL" in c.args[0] for c in bot.send_ops_alert.await_args_list)

    await _scan(bot, config)
    assert queries.get_active_recommendation(db_path, "AAPL")["discord_message_id"] == "m2"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["half_share", "stop_alert", "open_order"])
async def test_the_analyst_is_not_asked_when_no_alert_could_follow(bot, config, db_path, case):
    queries.create_position(db_path, "AAPL", 0.5 if case == "half_share" else 10, 150.0)
    if case == "stop_alert":
        # Dated now, or the scan's own expiry step would retire it first.
        _alert(db_path, "stop", instant=datetime.now(timezone.utc), message_id="s1")
    if case == "open_order":
        with get_cursor(db_path) as conn:
            queries.create_order(
                conn, recommendation_id=None, ticker="AAPL", side="sell", order_type="limit",
                requested_shares=10, reference_price=170.0, limit_price=169.0)

    assert (await _scan(bot, config)).call_count == 0
    bot.send_sell_recommendation.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_alert_offers_whole_shares(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 7.5, 150.0)
    await _scan(bot, config)
    kwargs = bot.send_sell_recommendation.await_args.kwargs
    assert (kwargs["shares"], kwargs["sell_reason"]) == (7, "rsi_macd")


@pytest.mark.asyncio
async def test_a_position_sold_while_the_analyst_thought_gets_no_alert(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)

    def _sold_meanwhile(*_, **__):
        queries.close_position(db_path, "AAPL")
        return []

    verdict = {"signal": "SELL", "reasoning": "x", "provider_used": "gemini"}
    with patch("main.get_universe", return_value=[]), \
         patch("main.get_top_sp500_by_fundamentals", return_value=[]), \
         patch("main.fetch_macro_context", return_value={}), \
         patch("main.fetch_fundamental_info", return_value={}), \
         patch("main.fetch_news_headlines", side_effect=_sold_meanwhile), \
         patch("main.fetch_technical_data", return_value=OVERBOUGHT), \
         patch("main.analyze_sell_ticker", return_value=verdict):
        await run_scan(bot, config)
    bot.send_sell_recommendation.assert_not_awaited()
    assert _rows(db_path, "SELECT * FROM recommendations") == []


# --- found in review: the position or the session moved under the scan ---

@pytest.mark.parametrize("column,value", [
    ("shares", 0.5), ("avg_cost_usd", 20.0), ("entry_date", "2026-08-01"),
    ("basis_date", "2026-08-16"),
])
def test_a_position_changed_since_it_was_judged_gets_no_alert(db_path, column, value):
    """Approving yesterday's alert mid-scan leaves 0.5 of 7.5 shares open: an
    open, unsilenced position with nothing active, and the wrong share count."""
    queries.create_position(db_path, "AAPL", 7.5, 100.0)
    judged = queries.get_open_positions(db_path)[0]
    with get_cursor(db_path) as conn:
        conn.execute(f"UPDATE positions SET {column} = ?", (value,))
    assert _alert(db_path, judged=judged).refused == "changed"
    assert _rows(db_path, "SELECT * FROM recommendations") == []


def test_a_second_process_cannot_replace_an_alert_just_posted(db_path):
    """Both scans passed the early check; the write lock decides."""
    queries.create_position(db_path, "AAPL", 5, 100.0)
    first = _alert(db_path, message_id="m1")
    assert _alert(db_path).refused == "already_posted"
    assert _rec(db_path, first.rec_id)["status"] == "pending"
    assert _alert(db_path, instant=NEXT_SESSION).refused is None


@pytest.mark.asyncio
async def test_an_alert_whose_message_id_was_not_saved_loses_its_buttons(bot, config, db_path):
    """It is posted again next scan, so the first copy must not stay clickable."""
    queries.create_position(db_path, "AAPL", 10, 150.0)
    with patch("main.queries.set_discord_message_id", side_effect=sqlite3.OperationalError("locked")):
        await _scan(bot, config)
    bot.retire_sell_message.assert_awaited_once_with("m1")
    assert _rows(db_path, "SELECT status FROM recommendations")[0]["status"] == "expired"
    assert any("AAPL" in c.args[0] for c in bot.send_ops_alert.await_args_list)


@pytest.mark.asyncio
async def test_the_alert_is_dead_before_its_buttons_are_removed(bot, config, db_path):
    """Removing buttons waits on Discord; a click must not succeed meanwhile."""
    queries.create_position(db_path, "AAPL", 10, 150.0)
    seen = []
    bot.retire_sell_message.side_effect = lambda _id: seen.append(
        _rows(db_path, "SELECT status FROM recommendations")[0]["status"])
    with patch("main.queries.set_discord_message_id", side_effect=sqlite3.OperationalError("locked")):
        await _scan(bot, config)
    assert seen == ["expired"]


@pytest.mark.asyncio
async def test_an_approval_that_beat_the_failed_save_stands(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)

    def _approved_first(path, rec_id, _message_id):
        queries.claim_recommendation(path, rec_id, "approved")
        raise sqlite3.OperationalError("locked")

    with patch("main.queries.set_discord_message_id", side_effect=_approved_first):
        await _scan(bot, config)
    assert _rows(db_path, "SELECT status FROM recommendations")[0]["status"] == "approved"
    bot.retire_sell_message.assert_not_awaited()
    assert not any("could not be posted" in c.args[0] for c in bot.send_ops_alert.await_args_list)


@pytest.mark.asyncio
async def test_an_alert_that_could_not_even_be_expired_is_replaced_next_scan(bot, config, db_path):
    queries.create_position(db_path, "AAPL", 10, 150.0)
    locked = sqlite3.OperationalError("locked")
    with patch("main.queries.set_discord_message_id", side_effect=locked), \
         patch("main.queries.claim_recommendation", side_effect=locked):
        await _scan(bot, config)
    bot.retire_sell_message.assert_awaited_once_with("m1")
    assert any("AAPL" in c.args[0] for c in bot.send_ops_alert.await_args_list)

    await _scan(bot, config)
    recs = _rows(db_path, "SELECT status, discord_message_id FROM recommendations ORDER BY id")
    assert [tuple(r.values()) for r in recs] == [("expired", None), ("pending", "m2")]
