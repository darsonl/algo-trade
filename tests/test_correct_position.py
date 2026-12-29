"""scripts/correct_position.py -- the only way to put a position right by hand."""
import importlib.util
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db

NOW = datetime(2026, 8, 17, 15, 0, tzinfo=timezone.utc)

_spec = importlib.util.spec_from_file_location(
    "correct_position", Path(__file__).parent.parent / "scripts" / "correct_position.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

CREATE = ["create", "AAPL", "--shares", "10", "--avg-cost", "100",
          "--purchase-date", "2026-08-10", "--asset-type", "stock", "--reason", "by hand"]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "c.db")
    initialize_db(path)
    return path


def _run(db, *args):
    with patch.object(script, "_now", return_value=NOW):
        return script.main([*args, "--db", db])


def _all(db, table):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


def _position(db):
    return _all(db, "positions")[0]


def _dump(db):
    with sqlite3.connect(db) as conn:
        return list(conn.iterdump())


# --- preview and apply ---

@pytest.mark.parametrize("command", [
    CREATE,
    ["correct", "AAPL", "--shares", "50", "--avg-cost", "20", "--reason", "10-for-1"],
    ["close", "AAPL", "--reason", "sold in the app"],
])
def test_the_preview_writes_nothing_and_shows_what_apply_does(db, capsys, command):
    if command[0] != "create":
        assert _run(db, *CREATE, "--apply") == 0
        capsys.readouterr()
    before = _dump(db)

    assert _run(db, *command) == 0
    preview = capsys.readouterr().out
    assert "PREVIEW" in preview
    assert _dump(db) == before

    assert _run(db, *command, "--apply") == 0
    applied = capsys.readouterr().out
    assert _dump(db) != before
    changes = [line for line in preview.splitlines() if "->" in line]
    assert changes and changes == [line for line in applied.splitlines() if "->" in line]


def test_create_correct_and_close(db):
    assert _run(db, *CREATE, "--apply") == 0
    p = _position(db)
    assert (p["shares"], p["avg_cost_usd"], p["entry_date"], p["asset_type"], p["status"]) \
        == (10, 100, "2026-08-10", "stock", "open")
    assert p["basis_date"] == "2026-08-17"              # stated as right today
    assert (p["sell_blocked"], p["stop_silenced"]) == (0, 0)

    assert _run(db, "correct", "aapl", "--asset-type", "etf", "--reason", "kind", "--apply") == 0
    assert _position(db)["asset_type"] == "etf"
    assert _run(db, "close", "AAPL", "--reason", "sold", "--apply") == 0
    assert _position(db)["status"] == "closed"
    assert _all(db, "trades") == []


def test_create_reopens_a_closed_stock_unsilenced(db):
    _run(db, *CREATE, "--apply")
    with get_cursor(db) as conn:
        conn.execute("UPDATE positions SET status='closed', sell_blocked=1, stop_silenced=1")
    assert _run(db, *CREATE, "--basis-date", "2026-08-11", "--apply") == 0
    p = _position(db)
    assert (p["status"], p["sell_blocked"], p["stop_silenced"]) == ("open", 0, 0)
    assert p["basis_date"] == "2026-08-11"


def test_the_default_basis_date_follows_shares_and_cost_only(db):
    _run(db, *CREATE, "--basis-date", "2026-08-11", "--apply")
    with get_cursor(db) as conn:
        conn.execute("UPDATE positions SET sell_blocked=1, stop_silenced=1, last_price=99")

    _run(db, "correct", "AAPL", "--purchase-date", "2026-08-05", "--reason", "r", "--apply")
    p = _position(db)
    assert (p["entry_date"], p["basis_date"], p["last_price"]) == ("2026-08-05", "2026-08-11", 99)

    _run(db, "correct", "AAPL", "--avg-cost", "50", "--reason", "r", "--apply")
    p = _position(db)
    assert p["basis_date"] == "2026-08-17"
    assert p["last_price"] is None                      # it was on the old basis
    assert (p["sell_blocked"], p["stop_silenced"]) == (1, 1)

    _run(db, "correct", "AAPL", "--shares", "5", "--basis-date", "2026-08-12",
         "--reason", "r", "--apply")
    assert _position(db)["basis_date"] == "2026-08-12"


# --- side effects ---

def test_the_old_alert_is_withdrawn_and_the_correction_reported(db, capsys):
    _run(db, *CREATE, "--apply")
    alert = queries.replace_sell_alert(
        db, ticker="AAPL", sell_reason="stop", price=79.0, reasoning="x",
        confidence=None, instant=NOW, judged=queries.get_open_positions(db)[0])
    capsys.readouterr()
    assert _run(db, "correct", "AAPL", "--shares", "50", "--avg-cost", "20",
                "--reason", "5-for-1 split", "--apply") == 0

    assert "withdrawn" in capsys.readouterr().out
    assert queries.get_recommendation(db, alert.rec_id)["status"] == "expired"
    message = _all(db, "ops_alerts")[-1]
    assert message["delivered_at"] is None
    for part in ("AAPL", "10", "50", "100", "20", "5-for-1 split"):
        assert part in message["message"]


# --- refusals ---

@pytest.mark.parametrize("args,why", [
    (["create", "AAPL", *CREATE[2:]], "already open"),
    (["correct", "MSFT", "--shares", "5", "--reason", "r"], "no open position"),
    (["close", "MSFT", "--reason", "r"], "no open position"),
    (["correct", "AAPL", "--reason", "r"], "at least one"),
    (["correct", "AAPL", "--shares", "0", "--reason", "r"], "positive"),
    (["correct", "AAPL", "--shares", "nan", "--reason", "r"], "positive"),
    (["correct", "AAPL", "--avg-cost", "inf", "--reason", "r"], "positive"),
    (["correct", "AAPL", "--avg-cost=-5", "--reason", "r"], "positive"),
    (["correct", "AAPL", "--purchase-date", "2026-08-18", "--reason", "r"], "future"),
    (["correct", "AAPL", "--basis-date", "2026-08-18", "--reason", "r"], "future"),
    (["correct", "AAPL", "--basis-date", "2026-08-09", "--reason", "r"], "before the purchase"),
    (["correct", "AAPL", "--shares", "5", "--reason", "  "], "reason"),
    (["correct", "AAPL", "--shares", "5", "--reason", "x" * 501], "500"),
    (["correct", "AAPL", "--shares", "10", "--avg-cost", "100", "--reason", "r"], "already"),
])
def test_refusals_change_nothing(db, capsys, args, why):
    _run(db, *CREATE, "--apply")
    before = _dump(db)
    capsys.readouterr()
    assert _run(db, *args, "--apply") == 1
    assert why in capsys.readouterr().out
    assert _dump(db) == before


def test_a_purchase_date_after_the_kept_basis_date_is_refused(db, capsys):
    _run(db, *CREATE, "--basis-date", "2026-08-11", "--apply")
    assert _run(db, "correct", "AAPL", "--purchase-date", "2026-08-13",
                "--reason", "r", "--apply") == 1
    assert "before the purchase" in capsys.readouterr().out


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("action", ["create", "correct", "close"])
def test_an_unfinished_order_refuses_every_command(db, capsys, action, unknown):
    if action != "create":
        _run(db, *CREATE, "--apply")
    with get_cursor(db) as conn:
        order_id = queries.create_order(
            conn, recommendation_id=None, ticker="AAPL", side="sell", order_type="limit",
            requested_shares=5, reference_price=100.0, limit_price=99.0, instant=NOW)
        if unknown:
            queries.mark_order_submit_unknown(conn, order_id, "timeout")
    args = {"create": CREATE, "close": ["close", "AAPL", "--reason", "r"],
            "correct": ["correct", "AAPL", "--shares", "5", "--reason", "r"]}[action]
    before = _dump(db)
    assert _run(db, *args, "--apply") == 1
    assert "order" in capsys.readouterr().out
    assert _dump(db) == before


def test_the_future_is_judged_in_new_york(db):
    """01:00 UTC on the 18th is still the 17th in New York."""
    late = datetime(2026, 8, 18, 1, 0, tzinfo=timezone.utc)
    values = {"shares": 1.0, "avg_cost": 1.0, "purchase_date": "2026-08-18",
              "asset_type": "stock"}
    with pytest.raises(ValueError, match="future"):
        with immediate_transaction(db) as conn:
            queries.correct_position_tx(conn, "create", "AAPL", values, "r", late)


@pytest.mark.parametrize("args", [
    CREATE[:-2], ["create", "AAPL", "--shares", "5", "--reason", "r"],
    ["correct", "AAPL", "--asset-type", "bond", "--reason", "r"],
    ["correct", "AAPL", "--purchase-date", "soon", "--reason", "r"],
    [*CREATE, "--appl"], ["close", "AAPL", "--reason", "r", "--a"],
])
def test_an_incomplete_command_is_a_usage_error(db, args):
    with pytest.raises(SystemExit):
        _run(db, *args)


# --- databases it cannot use ---

def test_a_database_without_the_new_columns(tmp_path, capsys):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, ticker TEXT)")
    assert _run(path, *CREATE) == 1
    assert "Start the bot once" in capsys.readouterr().out


def test_a_missing_database_is_not_created(tmp_path, capsys):
    path = tmp_path / "absent.db"
    assert _run(str(path), *CREATE) == 1
    assert not path.exists()


def test_a_busy_database_says_try_again(db, capsys):
    with patch.object(script, "immediate_transaction",
                      side_effect=sqlite3.OperationalError("database is locked")):
        assert _run(db, *CREATE) == 1
    assert "try again" in capsys.readouterr().out.lower()


def test_restating_an_unchanged_number_does_not_move_the_basis_date(db):
    """Moving it would hide a split that happened in between."""
    _run(db, *CREATE, "--basis-date", "2026-08-11", "--apply")
    _run(db, "correct", "AAPL", "--shares", "10", "--asset-type", "etf", "--reason", "r", "--apply")
    p = _position(db)
    assert (p["asset_type"], p["basis_date"]) == ("etf", "2026-08-11")


def test_the_longest_reason_still_fits_one_discord_message(db):
    """The alert queue stops at the first message Discord refuses."""
    assert _run(db, *CREATE[:-1], "x" * 500, "--apply") == 0
    assert _run(db, "correct", "AAPL", "--shares", "50", "--reason", "x" * 500, "--apply") == 0
    assert all(len("[OPS ALERT] " + a["message"]) <= 2000 for a in _all(db, "ops_alerts"))
