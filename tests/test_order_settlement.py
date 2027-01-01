"""Recording live trades from what Schwab says was filled (trailing-stop Part 3).

Every test drives the real sweep against a real database. Only the broker read
is faked, because the rules under test are about what ends up stored.
"""
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from config import Config
from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db
from database.order_accounting import order_commitment
from schwab_client.order_payload import extract_fill_time, untrustworthy_fill
from tests.ledger_helpers import create_position, create_trade

FILL_TIME = "2026-08-18T13:45:00+0000"   # 09:45 ET, Tuesday
ENTERED = datetime(2026, 8, 17, 15, 0, tzinfo=timezone.utc)
MISSING = object()


@pytest.fixture
def config():
    c = Config()
    c.db_path = os.path.join(tempfile.mkdtemp(), "settle.db")
    initialize_db(c.db_path)
    c.dry_run = False
    return c


# --- building a book and a broker ---

def _order(config, side="buy", shares=10, broker_id="B1", ticker="AAPL",
           asset_type="stock", with_rec=True):
    rec_id = None
    if with_rec:
        rec_id = queries.create_recommendation(
            config.db_path, ticker, "BUY" if side == "buy" else "SELL", "r", 100.0,
            None, None, asset_type=asset_type)
        queries.update_recommendation_status(config.db_path, rec_id, "approved")
    with get_cursor(config.db_path) as conn:
        order_id = queries.create_order(
            conn, rec_id, ticker, side, "limit", shares, 100.0, 101.0, instant=ENTERED)
        if broker_id:
            queries.attach_broker_order_id(conn, order_id, broker_id)
    return order_id, rec_id


def _payload(status="FILLED", filled=10, legs=((10, 100.0),), time=FILL_TIME, **extra):
    executions = [{"quantity": q, "price": p} for q, p in legs]
    if time:
        for leg in executions:
            leg["time"] = time
    payload = {"status": status, "orderActivityCollection": [{"executionLegs": executions}]}
    if filled is not MISSING:
        payload["filledQuantity"] = filled
    return {**payload, **extra}


def _successor(broker_id="B2", quantity=5, price=105.0, symbol="AAPL", instruction="BUY"):
    return {"orderId": broker_id, "quantity": quantity, "price": price,
            "orderLegCollection": [{"instruction": instruction,
                                    "instrument": {"symbol": symbol}}]}


async def _sweep(config, *payloads, **by_id):
    """`payloads[0]` answers for B1; any id not named is still working."""
    if payloads:
        by_id.setdefault("B1", payloads[0])

    def fetch(cfg, broker_id):
        answer = by_id.get(broker_id, {"status": "WORKING"})
        if isinstance(answer, Exception):
            raise answer
        return answer
    with patch.object(main, "fetch_order", side_effect=fetch):
        return await main.sweep_terminal_recommendations(config)


def _rows(config, sql, *args):
    with get_cursor(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def _trades(config):
    return _rows(config, "SELECT * FROM trades ORDER BY id")


def _position(config):
    rows = _rows(config, "SELECT * FROM positions")
    return rows[0] if rows else None


def _get(config, order_id):
    return _rows(config, "SELECT * FROM orders WHERE id = ?", order_id)[0]


def _rec_status(config, rec_id):
    return queries.get_recommendation(config.db_path, rec_id)["status"]


def _alerts(config):
    return [r["message"] for r in _rows(config, "SELECT message FROM ops_alerts ORDER BY id")]


# --- a finished buy ---

@pytest.mark.asyncio
@pytest.mark.parametrize("asset_type", ["stock", "etf"])
async def test_a_filled_buy_opens_the_position_at_the_price_paid(config, asset_type):
    order_id, rec_id = _order(config, asset_type=asset_type)
    assert await _sweep(config, _payload(legs=((4, 99.0), (6, 100.5)))) == 1

    trade, = _trades(config)
    assert (trade["shares"], trade["price"], trade["order_id"]) == (10, 99.9, "B1")
    assert (trade["side"], trade["limit_price"]) == ("buy", 101.0)
    assert trade["executed_at"] == "2026-08-18 13:45:00"
    p = _position(config)
    assert (p["shares"], p["avg_cost_usd"], p["status"]) == (10, 99.9, "open")
    assert (p["entry_date"], p["asset_type"]) == ("2026-08-18", asset_type)
    assert _rec_status(config, rec_id) == "completed"
    assert _alerts(config) == []


@pytest.mark.asyncio
async def test_a_partly_filled_buy_records_only_what_filled(config):
    _, rec_id = _order(config)
    await _sweep(config, _payload("CANCELED", 4, ((4, 100.0),)))
    assert _position(config)["shares"] == 4
    assert _trades(config)[0]["shares"] == 4
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("payload", [
    _payload("CANCELED", 0, ()), _payload("EXPIRED", 0, ()), {"status": "REJECTED"},
], ids=["cancelled", "expired", "rejected"])
async def test_nothing_filled_changes_nothing(config, side, payload):
    if side == "sell":
        create_position(config.db_path, "AAPL", 10, 90.0)
    before = _position(config)
    order_id, rec_id = _order(config, side)
    await _sweep(config, payload)

    assert _trades(config) == []
    assert _position(config) == before
    assert _get(config, order_id)["fills_observed"] == 1
    assert _rec_status(config, rec_id) == "completed"
    assert _alerts(config) == []


# --- a finished sale ---

@pytest.mark.asyncio
async def test_a_filled_sale_closes_the_position_and_reaches_stats(config):
    create_position(config.db_path, "AAPL", 10, 80.0)
    _, rec_id = _order(config, "sell")
    await _sweep(config, _payload())

    assert _position(config)["status"] == "closed"
    trade, = _trades(config)
    assert (trade["side"], trade["cost_basis"], trade["price"]) == ("sell", 80.0, 100.0)
    stats = queries.get_trade_stats(config.db_path, live_only=True)
    assert (stats["total"], stats["avg_gain_pct"]) == (1, 0.25)
    assert len(queries.get_closed_trades(config.db_path, live_only=True)) == 1
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
async def test_a_partly_filled_sale_leaves_the_rest_open(config):
    create_position(config.db_path, "AAPL", 10, 80.0)
    _order(config, "sell")
    await _sweep(config, _payload("EXPIRED", 4, ((4, 100.0),)))
    p = _position(config)
    assert (p["status"], p["shares"], p["avg_cost_usd"]) == ("open", 6, 80.0)


@pytest.mark.asyncio
async def test_selling_more_than_stored_closes_and_alerts(config):
    create_position(config.db_path, "AAPL", 7, 80.0)
    _order(config, "sell")
    await _sweep(config, _payload())
    assert _position(config)["status"] == "closed"
    assert _trades(config)[0]["shares"] == 10
    assert "only 7 were stored" in _alerts(config)[0]


@pytest.mark.asyncio
async def test_a_sale_with_no_open_position_is_recorded_without_a_cost(config):
    _order(config, "sell")
    await _sweep(config, _payload())
    assert _trades(config)[0]["cost_basis"] is None
    assert "no open position" in _alerts(config)[0]


def test_live_figures_leave_out_simulated_trades(config):
    for order_id, price in ((None, 50.0), ("B1", 110.0)):
        create_trade(config.db_path, 1, "AAPL", 1, price, order_id, "sell", 100.0)
    assert queries.get_trade_stats(config.db_path)["total"] == 2
    assert queries.get_trade_stats(config.db_path, live_only=True)["losses"] == 0
    assert len(queries.get_closed_trades(config.db_path)) == 2
    assert [t["price"] for t in
            queries.get_closed_trades(config.db_path, live_only=True)] == [110.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run, shown", [(True, 2), (False, 1)])
async def test_the_commands_leave_out_simulated_trades_only_in_live(config, dry_run, shown):
    from discord_bot.bot import TradingBot
    for order_id in (None, "B1"):
        create_trade(config.db_path, 1, "AAPL", 1, 110.0, order_id, "sell", 100.0)
    config.dry_run = dry_run
    bot = TradingBot.__new__(TradingBot)
    bot.config = config
    interaction = MagicMock()
    interaction.response.send_message = AsyncMock()

    with patch("discord_bot.bot.build_stats_embed") as stats, \
         patch("discord_bot.bot.build_history_embed") as history:
        await bot._stats_command(interaction)
        await bot._history_command(interaction)
    assert stats.call_args[0][0]["total"] == shown
    assert len(history.call_args[0][0]) == shown


# --- fills that cannot be trusted ---

NAN = float("nan")
UNTRUSTED = {
    "no quantity": _payload(filled=MISSING),
    "null quantity": _payload(filled=None),
    "cancelled, null quantity": _payload("CANCELED", None, ()),
    "no executions": _payload(legs=()),
    "an execution missing": _payload(legs=((4, 100.0),)),
    "too many executed": _payload(legs=((10, 100.0), (1, 100.0))),
    "one price missing": _payload(legs=((4, 100.0), (6, None))),
    "filled but zero": _payload(filled=0, legs=()),
    "executions without a filled quantity": _payload("CANCELED", 0, ((4, 100.0),)),
    "nan executed": _payload(legs=((NAN, 100.0),)),
    "nan executed, nothing filled": _payload("CANCELED", 0, ((NAN, 100.0),)),
    "nan filled": _payload(filled=NAN),
    "nan price": _payload(legs=((10, NAN),)),
    "rejected yet filled": _payload("REJECTED", 10, ()),
    "rejected yet executed": _payload("REJECTED", MISSING, ((10, 100.0),)),
    "text for a quantity": _payload(filled="lots"),
    "text for a price": _payload(legs=((10, "cheap"),)),
    "a list for a quantity": _payload("CANCELED", [], ()),
    "false for a quantity": _payload("CANCELED", False, ()),
    "true for a quantity": _payload(filled=True, legs=((True, 100.0),)),
    "a negative execution": _payload(legs=((11, 100.0), (-1, 200.0))),
    "an infinite total": _payload(legs=((10, 1e308),)),
    "a total that overflows": _payload(filled=2, legs=((1, 1e308), (1, 1e308))),
    "a number too large": _payload(filled=10**400),
    "rejected, false quantity": _payload("REJECTED", False, ()),
    "rejected, a list": _payload("REJECTED", [], ()),
    "filled, but only in part": _payload(filled=2, legs=((2, 100.0),), quantity=10),
    "more than was ordered": _payload("CANCELED", 11, ((11, 100.0),), quantity=10),
    "an unusable order size": _payload(quantity="x"),
    "a very long quantity": _payload(filled="9x" * 1500),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("payload", UNTRUSTED.values(), ids=UNTRUSTED.keys())
async def test_untrusted_fills_record_nothing_and_alert(config, side, payload):
    if side == "sell":
        create_position(config.db_path, "AAPL", 10, 90.0)
    before = _position(config)
    order_id, rec_id = _order(config, side)
    await _sweep(config, payload)

    assert _trades(config) == []
    assert _position(config) == before
    assert _get(config, order_id)["fills_observed"] == 0
    assert order_commitment(_get(config, order_id)) == 10 * 101.0
    assert _rec_status(config, rec_id) == "completed"
    alert, = _alerts(config)
    assert "B1" in alert and "AAPL" in alert
    assert len(alert) < 1900


@pytest.mark.parametrize("legs, trusted", [
    (((0.1, 5.0), (0.2, 5.0)), True),
    (((0.3000009, 5.0),), True),
    (((0.3000011, 5.0),), False),
])
def test_executions_must_match_within_a_millionth_of_a_share(legs, trusted):
    assert (untrustworthy_fill("filled", _payload(filled=0.3, legs=legs)) is None) is trusted


# --- dates ---

def test_the_fill_time_is_the_earliest_and_in_utc():
    legs = [{"time": "2026-08-18T10:00:00-0400"}, {"time": "2026-08-18T13:45:00Z"},
            {"time": "nonsense"}, {}, {"time": "2026-08-18"}, {"time": "2026-08-18T09:00:00"}]
    payload = {"orderActivityCollection": [{"executionLegs": legs}, {"executionLegs": None}]}
    assert extract_fill_time(payload) == datetime(2026, 8, 18, 13, 45, tzinfo=timezone.utc)
    assert extract_fill_time({}) is None


@pytest.mark.parametrize("fill_time, instant, expected", [
    # 01:00 UTC is still the evening before in New York.
    (datetime(2026, 8, 19, 1, 0, tzinfo=timezone.utc), None, "2026-08-18"),
    # No time: entered for Monday 08-17, swept on Friday morning.
    (None, datetime(2026, 8, 21, 13, 35, tzinfo=timezone.utc), "2026-08-20"),
    # No time, swept the same morning: the last completed session is Friday,
    # which is before the order existed.
    (None, datetime(2026, 8, 17, 16, 0, tzinfo=timezone.utc), "2026-08-17"),
])
def test_the_purchase_date(config, fill_time, instant, expected):
    order_id, _ = _order(config)
    with immediate_transaction(config.db_path) as conn:
        queries.observe_fills(conn, order_id, 10, 1000.0, "filled")
        queries.settle_finished_order(conn, order_id, fill_time, instant)
    assert _position(config)["entry_date"] == expected
    stored = datetime.strptime(_trades(config)[0]["executed_at"], "%Y-%m-%d %H:%M:%S")
    assert stored == (fill_time or instant).replace(tzinfo=None)


# --- once per order ---

@pytest.mark.asyncio
async def test_a_second_sweep_records_nothing_more(config):
    _order(config)
    await _sweep(config, _payload())
    assert await _sweep(config, _payload()) == 0
    assert len(_trades(config)) == 1
    assert _position(config)["shares"] == 10


@pytest.mark.asyncio
async def test_a_trade_the_older_code_recorded_is_not_recorded_again(config):
    _, rec_id = _order(config)
    create_trade(config.db_path, rec_id, "AAPL", 10, 100.0, "B1")
    create_position(config.db_path, "AAPL", 10, 100.0)
    await _sweep(config, _payload())
    assert len(_trades(config)) == 1
    assert _position(config)["shares"] == 10
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
async def test_an_order_settled_while_schwab_was_asked_is_left_alone(config):
    order_id, _ = _order(config)

    def fetch(cfg, broker_id):
        with patch.object(main, "fetch_order", return_value=_payload()):
            order = _get(config, order_id)
            main._apply_broker_status(config, order, _payload())
        return _payload()

    with patch.object(main, "fetch_order", side_effect=fetch):
        assert await main.sweep_terminal_recommendations(config) == 0
    assert len(_trades(config)) == 1
    assert _position(config)["shares"] == 10


def test_a_verdict_does_not_overrule_what_was_decided_meanwhile(config):
    order_id, rec_id = _order(config)
    read_earlier = _get(config, order_id)
    with get_cursor(config.db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "another process asked for a human")
    assert main._apply_broker_status(config, read_earlier, _payload()) is False
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert _trades(config) == []


def test_a_verdict_about_an_id_the_order_no_longer_has_is_ignored(config):
    order_id, _ = _order(config)
    read_earlier = _get(config, order_id)
    with get_cursor(config.db_path) as conn:
        queries.attach_broker_order_id(conn, order_id, "B9")
    assert main._apply_broker_status(config, read_earlier, _payload()) is False
    assert _trades(config) == []


@pytest.mark.asyncio
async def test_an_order_with_no_recommendation_is_closed_and_named(config):
    order_id, _ = _order(config, with_rec=False)
    assert await _sweep(config, _payload()) == 0
    assert _get(config, order_id)["status"] == "filled"
    assert _trades(config) == [] and _position(config) is None
    assert "no recommendation" in _alerts(config)[0]


# --- one transaction ---

@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", [
    "BEFORE INSERT ON trades", "BEFORE UPDATE ON positions",
    "BEFORE UPDATE OF status ON recommendations", "BEFORE INSERT ON ops_alerts",
])
async def test_a_failure_at_any_step_undoes_every_step(config, trigger):
    # Sells more than is stored, so that all four tables are written.
    create_position(config.db_path, "AAPL", 7, 80.0)
    order_id, rec_id = _order(config, "sell")
    with get_cursor(config.db_path) as conn:
        conn.execute(f"CREATE TRIGGER boom {trigger} "
                     "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END")
    assert await _sweep(config, _payload()) == 0

    assert _get(config, order_id)["status"] == "submitted"
    assert _trades(config) == []
    assert _position(config)["shares"] == 7 and _position(config)["status"] == "open"
    assert _rec_status(config, rec_id) == "approved"

    with get_cursor(config.db_path) as conn:
        conn.execute("DROP TRIGGER boom")
    assert await _sweep(config, _payload()) == 1
    assert len(_trades(config)) == 1


# --- replaced orders ---

@pytest.mark.asyncio
async def test_a_replaced_buy_records_both_fills_as_one_position(config):
    order_id, rec_id = _order(config)
    await _sweep(config, _payload(
        "REPLACED", 4, ((4, 100.0),), replacingOrderCollection=[_successor(quantity=6)]))
    assert _position(config)["shares"] == 4
    assert _rec_status(config, rec_id) == "approved"
    assert _alerts(config) == []

    await _sweep(config, B2=_payload(
        filled=6, legs=((6, 110.0),), time="2026-08-20T14:00:00+0000"))
    p = _position(config)
    assert (p["shares"], p["avg_cost_usd"], p["entry_date"]) == (10, 106.0, "2026-08-18")
    assert [t["order_id"] for t in _trades(config)] == ["B1", "B2"]
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
async def test_a_replaced_order_with_untrusted_fills_is_followed_and_counts_twice(config):
    order_id, rec_id = _order(config)
    await _sweep(config, _payload(
        "REPLACED", 4, (), replacingOrderCollection=[_successor(quantity=5, price=105.0)]))

    assert _trades(config) == [] and _position(config) is None
    old, new = _rows(config, "SELECT * FROM orders ORDER BY id")
    assert (old["status"], old["fills_observed"]) == ("cancelled", 0)
    assert (new["status"], new["broker_order_id"]) == ("submitted", "B2")
    assert order_commitment(old) + order_commitment(new) == 10 * 101.0 + 5 * 105.0
    assert _rec_status(config, rec_id) == "approved"
    assert "B1" in _alerts(config)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("successors", [
    [], [_successor("B2"), _successor("B3")], [_successor(symbol="MSFT")], [_successor("B1")],
], ids=["none", "two", "another stock", "a loop"])
async def test_a_replacement_that_cannot_be_identified_records_nothing(config, successors):
    order_id, rec_id = _order(config)
    await _sweep(config, _payload(
        "REPLACED", 4, ((4, 100.0),), replacingOrderCollection=successors))
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert _trades(config) == [] and _position(config) is None
    assert _rec_status(config, rec_id) == "approved"
    alert, = _alerts(config)
    assert "adopt" in alert and "confirmed_absent" in alert


@pytest.mark.asyncio
async def test_an_order_waiting_to_be_replaced_is_left_open(config):
    order_id, rec_id = _order(config)
    await _sweep(config, _payload(
        "PENDING_REPLACE", 4, ((4, 100.0),), replacingOrderCollection=[_successor()]))
    assert _get(config, order_id)["status"] == "submitted"
    assert len(_rows(config, "SELECT * FROM orders")) == 1
    assert _trades(config) == [] and _alerts(config) == []


# --- alerts ---

@pytest.mark.asyncio
async def test_one_alert_names_every_order_that_could_not_be_settled(config):
    for broker_id, ticker in (("B1", "AAPL"), ("B2", "MSFT"), ("B3", "NVDA")):
        _order(config, broker_id=broker_id, ticker=ticker)
    done = await _sweep(config, B1=RuntimeError("503"), B2={"orderId": "B2"},
                        B3=_payload())
    assert done == 1
    alert, = _alerts(config)
    assert "AAPL" in alert and "MSFT" in alert and "NVDA" not in alert


@pytest.mark.asyncio
@pytest.mark.parametrize("scan", ["run_scan", "run_scan_etf"])
@pytest.mark.parametrize("sweep_fails", [False, True])
async def test_the_scan_sends_what_the_sweep_saved(config, scan, sweep_fails):
    class Stop(Exception):
        pass

    sent = []

    async def sweep(cfg):
        with get_cursor(cfg.db_path) as conn:
            queries.enqueue_ops_alert(conn, "from the sweep")
        if sweep_fails:
            raise RuntimeError("boom")

    async def drain(bot):
        sent.append(_alerts(config))
        if len(sent) == 2:
            raise Stop

    with patch.object(main, "sweep_terminal_recommendations", side_effect=sweep), \
         patch.object(main, "alert_stuck_orders", new=AsyncMock()), \
         patch.object(main, "report_project_size", new=AsyncMock()), \
         patch.object(main, "_drain_ops_outbox", side_effect=drain), pytest.raises(Stop):
        await getattr(main, scan)(MagicMock(), config)
    assert sent == [[], ["from the sweep"]]


@pytest.mark.asyncio
async def test_an_alert_is_kept_while_discord_is_down(config):
    from discord_bot.bot import TradingBot
    _order(config, "sell")
    await _sweep(config, _payload())
    bot = TradingBot.__new__(TradingBot)
    bot.config = config
    bot._resolve_channel = AsyncMock(side_effect=RuntimeError("discord is down"))
    await main._drain_ops_outbox(bot)
    row, = _rows(config, "SELECT * FROM ops_alerts")
    assert row["delivered_at"] is None and row["attempts"] == 1


# --- /resolve ---

def _resolve(config, order_id, resolution, broker_id=None):
    with immediate_transaction(config.db_path) as conn:
        queries.resolve_order_manually(
            conn, order_id, resolution, "op", "checked", broker_order_id=broker_id)


@pytest.mark.asyncio
async def test_an_order_stranded_by_a_crash_is_named_and_can_be_adopted(config):
    order_id, rec_id = _order(config, broker_id=None)   # entered in 2026, never sent
    await _sweep(config)
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert "AAPL" in _alerts(config)[0]

    _resolve(config, order_id, "adopt", "B7")
    await _sweep(config, B7=_payload())
    assert _position(config)["shares"] == 10
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
async def test_an_order_being_sent_right_now_is_not_called_stranded(config):
    order_id, _ = _order(config, broker_id=None)
    with get_cursor(config.db_path) as conn:
        conn.execute("UPDATE orders SET submitted_at = datetime('now')")
    await _sweep(config)
    assert _get(config, order_id)["status"] == "pending_submit"
    assert _alerts(config) == []


@pytest.mark.asyncio
async def test_a_failed_crash_check_does_not_stop_the_sweep(config):
    _order(config)
    with patch.object(queries, "sweep_stale_pending_submits",
                      side_effect=sqlite3.OperationalError("locked")):
        assert await _sweep(config, _payload()) == 1


def test_confirmed_absent_frees_the_stock(config):
    order_id, rec_id = _order(config)
    with get_cursor(config.db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "timeout")
    assert queries.has_active_recommendation(config.db_path, "AAPL")
    _resolve(config, order_id, "confirmed_absent")
    assert _rec_status(config, rec_id) == "expired"
    assert not queries.has_active_recommendation(config.db_path, "AAPL")


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol, instruction", [("MSFT", "BUY"), ("AAPL", "SELL")])
async def test_an_adopted_id_of_another_order_changes_no_position(config, symbol, instruction):
    order_id, rec_id = _order(config)
    leg = [{"instruction": instruction, "instrument": {"symbol": symbol}}]
    await _sweep(config, _payload(orderLegCollection=leg))
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert _trades(config) == [] and _position(config) is None
    assert _rec_status(config, rec_id) == "approved"
    assert "/resolve" in _alerts(config)[0]


@pytest.mark.asyncio
async def test_a_share_class_written_differently_is_the_same_stock(config):
    _order(config, ticker="BRK-B")
    leg = [{"instruction": "BUY", "instrument": {"symbol": "BRK/B"}}]
    await _sweep(config, _payload(orderLegCollection=leg))
    assert _position(config)["ticker"] == "BRK-B"


# --- from the click to the position ---

@pytest.mark.asyncio
async def test_a_chain_that_finished_is_recorded_in_one_scan(config):
    _, rec_id = _order(config)
    def replaced(by):
        return _payload("REPLACED", 0, (), replacingOrderCollection=[_successor(by)])
    assert await _sweep(config, B1=replaced("B2"), B2=replaced("B3"),
                        B3=_payload(filled=5, legs=((5, 104.0),))) == 1
    assert _position(config)["shares"] == 5
    assert _rec_status(config, rec_id) == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("terms", [
    {"price": 0}, {"price": -1}, {"price": "x"}, {"price": None},
    {"price": None, "orderType": "LIMIT"}, {"quantity": "x"}, {"quantity": 0}])
async def test_a_replacement_with_unusable_terms_asks_for_a_human(config, terms):
    order_id, _ = _order(config)
    await _sweep(config, _payload("REPLACED", 0, (), replacingOrderCollection=[
        {**_successor(), **terms}]))
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert len(_rows(config, "SELECT * FROM orders")) == 1


@pytest.mark.asyncio
async def test_a_market_replacement_needs_no_price(config):
    _order(config)
    await _sweep(config, _payload("REPLACED", 0, (), replacingOrderCollection=[
        {**_successor(), "price": None, "orderType": "MARKET"}]))
    new = _rows(config, "SELECT * FROM orders ORDER BY id")[1]
    assert (new["order_type"], new["limit_price"]) == ("market", None)


@pytest.mark.asyncio
async def test_a_replacement_another_order_already_holds_asks_for_a_human(config):
    order_id, _ = _order(config)
    _order(config, ticker="MSFT", broker_id="B2")
    await _sweep(config, _payload("REPLACED", 0, (), replacingOrderCollection=[_successor("B2")]))
    assert _get(config, order_id)["status"] == "submit_unknown"
    assert "already order" in _alerts(config)[0]


def _replaced_by_unknown(config):
    order_id, rec_id = _order(config)
    with get_cursor(config.db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "replaced by something")
    return order_id, rec_id


@pytest.mark.asyncio
async def test_adopting_a_replacement_keeps_the_old_order_counted(config):
    order_id, rec_id = _replaced_by_unknown(config)
    with immediate_transaction(config.db_path) as conn:
        queries.resolve_order_manually(
            conn, order_id, "adopt", "op", "seen", "B2",
            payload={"orderId": "B2", "quantity": 20, "price": 150.0})
    old, new = _rows(config, "SELECT * FROM orders ORDER BY id")
    assert (old["broker_order_id"], old["status"]) == ("B1", "cancelled")
    assert (new["broker_order_id"], new["predecessor_order_id"]) == ("B2", order_id)
    assert order_commitment(old) == 1010.0 and order_commitment(new) == 3000.0

    await _sweep(config, B2=_payload(filled=20, legs=((20, 149.0),)))
    assert _position(config)["shares"] == 20
    assert _rec_status(config, rec_id) == "completed"


def test_no_replacement_found_still_counts_what_the_old_order_may_have_filled(config):
    order_id, rec_id = _replaced_by_unknown(config)
    _resolve(config, order_id, "confirmed_absent")
    assert order_commitment(_get(config, order_id)) == 1010.0
    assert _rec_status(config, rec_id) == "expired"


# --- an answer to a submission that comes late ---

def _outcome(status, broker_id=None):
    return MagicMock(status=status, broker_order_id=broker_id, message="m")


@pytest.mark.parametrize("resolution, broker_id, settled", [
    ("adopt", "B5", "submitted"), ("confirmed_absent", None, "submit_failed")])
@pytest.mark.parametrize("late", [
    _outcome("submitted", "B6"), _outcome("submit_failed"), _outcome("submit_unknown")])
def test_a_late_answer_does_not_overrule_the_operator(
        config, resolution, broker_id, settled, late):
    order_id, rec_id = _order(config, broker_id=None)
    with get_cursor(config.db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "stranded")
    _resolve(config, order_id, resolution, broker_id)
    before = _rec_status(config, rec_id)
    with immediate_transaction(config.db_path) as conn:
        queries.record_submission(conn, order_id, rec_id, late)
    row = _get(config, order_id)
    assert (row["status"], row["broker_order_id"]) == (settled, broker_id)
    assert _rec_status(config, rec_id) == before
    assert "late answer" in _alerts(config)[0]


def test_a_late_answer_settles_an_order_nobody_touched(config):
    order_id, rec_id = _order(config, broker_id=None)
    with get_cursor(config.db_path) as conn:
        queries.mark_order_submit_unknown(conn, order_id, "stranded")
        queries.record_submission(conn, order_id, rec_id, _outcome("submitted", "B6"))
    assert _get(config, order_id)["status"] == "submitted"
    assert _alerts(config) == []


# --- what could silence the alerts, or slip past the ceilings ---

@pytest.mark.asyncio
async def test_an_outage_with_many_orders_stays_within_discords_limit(config):
    for n in range(80):
        _order(config, ticker=f"T{n:02d}", broker_id=f"{n:013d}")
    with patch.object(main, "fetch_order", side_effect=RuntimeError("503")):
        await main.sweep_terminal_recommendations(config)
    alert, = _alerts(config)
    assert len(alert) > 2000
    sent = await _deliver_all(config)
    assert all(len(m) <= 2000 for m in sent)
    assert all(f"T{n:02d}" in " ".join(sent) for n in range(80))


@pytest.mark.asyncio
async def test_an_oversized_alert_does_not_hold_back_the_next(config):
    with get_cursor(config.db_path) as conn:
        queries.enqueue_ops_alert(conn, "x" * 5000)
        queries.enqueue_ops_alert(conn, "the next one")
    assert (await _deliver_all(config))[-1] == "[OPS ALERT] the next one"


async def _deliver_all(config):
    """What Discord receives, from a channel that enforces its size limit."""
    from discord_bot.bot import TradingBot
    sent = []

    async def send(text):
        assert len(text) <= 2000
        sent.append(text)

    bot = MagicMock(config=config)
    bot._resolve_channel = AsyncMock(return_value=MagicMock(send=send))
    bot._deliver_ops_alert = lambda *args: TradingBot._deliver_ops_alert(bot, *args)
    await TradingBot.drain_ops_alerts(bot)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [[], False, " ", 0, None])
async def test_a_replacement_with_an_unusable_id_asks_for_a_human(config, bad_id):
    order_id, _ = _order(config)
    await _sweep(config, _payload("REPLACED", 0, (), replacingOrderCollection=[
        _successor(bad_id)]))
    assert _get(config, order_id)["status"] == "submit_unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("dry_run, allowed", [(True, True), (True, False), (False, False)])
async def test_the_approval_gate_is_free_before_discord_is_answered(
        config, side, dry_run, allowed):
    """A scan waits for the gate, so a slow reply must not hold it."""
    from discord_bot import bot as module
    config.dry_run = dry_run
    view = (module.ApproveRejectView(1, "AAPL", 100.0, config) if side == "buy"
            else module.SellApproveRejectView(1, "AAPL", 5, 100.0, config))
    held = []

    async def send(*args, **kwargs):
        held.append(module.approval_gate().locked())

    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = send
    decision = MagicMock(allowed=allowed, shares=5, limit_price=100.0)
    with patch.object(module, "check_authorization", return_value=None), \
         patch.object(module, "fetch_quote"), \
         patch.object(module, "collect_broker_snapshot"), \
         patch.object(module, "guard_snapshot"), \
         patch.object(view, "_trade_request"), \
         patch.object(view, "_reserve", return_value=(decision, None)):
        await view.approve.callback.callback(view, interaction, MagicMock())
    assert held == [False]


@pytest.mark.asyncio
async def test_an_order_is_not_settled_in_the_middle_of_an_approval(config):
    import asyncio
    import threading
    from discord_bot.bot import approval_gate
    order_id, _ = _order(config)
    asked, answer = threading.Event(), threading.Event()

    def fetch(cfg, broker_id):
        asked.set()
        assert answer.wait(5)
        return _payload()

    with patch.object(main, "fetch_order", side_effect=fetch):
        sweep = asyncio.create_task(main.sweep_terminal_recommendations(config))
        assert await asyncio.to_thread(asked.wait, 5)
        async with approval_gate():
            answer.set()
            await asyncio.sleep(0.2)
            assert _get(config, order_id)["status"] == "submitted"
        assert await sweep == 1
