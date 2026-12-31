"""The analyst rule's scorer: what counts, when the one look is due, what fires."""
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest

from database.models import initialize_db
from research import analyst_rule as rule
from scripts import analyst_rule_report

MONDAY = date(2027, 1, 4)
LATE = date(2028, 1, 1)


def _row(day, signal, excess, **kw):
    # One name per arm: a stock counts once per session.
    return {"session_date": day.isoformat(), "ticker": f"T-{signal}", "has_prompt": 1, "analyst_signal": signal,
            "analyst_provider": "gemini", "analyst_model": "gemini-3.1-flash-lite",
            "cache_hit": 0, "gate_config_json": json.dumps(rule.FROZEN_GATES), "marked": 1,
            "return_pct": excess + 1.0, "benchmark_return_pct": 1.0, **kw}


def _weeks(spreads, sessions=3):
    """One row per arm per session, so a week's spread is exactly as given."""
    return [_row(MONDAY + timedelta(weeks=w, days=d), sig, ex)
            for w, s in enumerate(spreads) for d in range(sessions)
            for sig, ex in (("BUY", s), ("HOLD", 0.0))]


def _eval(rows, today=LATE):
    return rule.evaluate(rows, today, MONDAY.isoformat())


STRONG = [1.5, 2.5] * 8


def test_buys_beating_the_stopped_fires():
    r = _eval(_weeks(STRONG))
    assert r.fires is True
    assert r.mean == pytest.approx(2.0)
    half = 1.753 * 0.5163978 / 4     # t(15) * sd / sqrt(16), worked by hand
    assert r.interval == pytest.approx((2.0 - half, 2.0 + half))


@pytest.mark.parametrize("spreads", [
    [-s for s in STRONG],            # the wrong direction
    [0.8, 1.0] * 8,                  # certain but under 1pp
    [9.0, -5.0] * 8,                 # 2pp on average, but noise
])
def test_what_must_not_fire(spreads):
    assert _eval(_weeks(spreads)).fires is False


def test_fifteen_weeks_is_not_due_and_the_spread_is_withheld():
    r = _eval(_weeks(STRONG[:15]))
    assert (r.due, r.mean, len(r.weeks)) == (False, None, 15)
    text = "\n".join(analyst_rule_report.render(r))
    assert "15 of 16" in text and "pp" not in text


def test_later_weeks_never_change_the_look():
    assert _eval(_weeks(STRONG + [-50.0] * 5)).mean == pytest.approx(2.0)


def test_an_unfinished_week_blocks_the_look_until_patience_runs_out():
    rows = _weeks(STRONG)
    rows[0] = {**rows[0], "marked": 0, "return_pct": None, "benchmark_return_pct": None}
    week_one_ends = MONDAY + timedelta(days=6)
    assert _eval(rows, week_one_ends + timedelta(days=21)).weeks == []
    # Afterwards the missing mark is excluded; that session has no BUY left, so
    # week one falls below three sessions.
    r = _eval(rows)
    assert (len(r.weeks), r.excluded["no usable mark"], r.excluded["weeks with too few sessions"]) == (15, 1, 1)


def test_a_week_still_trading_is_not_counted():
    assert _eval(_weeks([2.0]), MONDAY + timedelta(days=6)).weeks == []
    assert len(_eval(_weeks([2.0]), MONDAY + timedelta(days=7)).weeks) == 1


def test_two_sessions_do_not_make_a_week():
    assert _eval(_weeks([2.0], sessions=2)).weeks == []


@pytest.mark.parametrize("change,reason", [
    ({"analyst_signal": None}, "no analyst verdict"),
    ({"analyst_signal": "SELL"}, "signal outside BUY/HOLD/SKIP"),
    ({"cache_hit": 1}, "cache hit"),
    ({"analyst_provider": None}, "cache hit"),
    ({"analyst_model": "gemini-9"}, "model outside the registered chain"),
    ({"gate_config_json": '{"max_rsi": 80.0}'}, "gate settings differ"),
    ({"gate_config_json": None}, "gate settings differ"),
    ({"has_prompt": 0}, "no stored prompt"),
    ({}, "repeat of a stock that session"),
])
def test_rows_that_are_left_out_are_counted(change, reason):
    odd = _row(MONDAY, "BUY", 999.0, **change)
    r = _eval(_weeks([2.0]) + [odd])
    assert r.weeks[0][1] == pytest.approx(2.0)
    assert r.excluded[reason] == 1


def test_a_repeat_keeps_the_first_verdict_even_in_the_other_arm():
    flip = _row(MONDAY, "HOLD", 999.0, ticker="T-BUY")
    assert _eval(_weeks([2.0]) + [flip]).weeks[0][1] == pytest.approx(2.0)


def test_arm_statistics_cover_only_the_sessions_in_the_spread():
    lone = _row(MONDAY + timedelta(days=4), "BUY", 999.0)   # no stopped stock that day
    r = _eval(_weeks(STRONG) + [lone])
    assert r.arms["A"]["n"] == 48
    assert [row[2] for row in r.by_name] == [48, 48]


def _db(tmp_path):
    db = str(tmp_path / "r.db")
    initialize_db(db)
    return db


def _store(db, rows, prompt="p"):
    with closing(sqlite3.connect(db)) as conn:
        for r in rows:
            cur = conn.execute(
                "INSERT INTO shadow_observations (session_date, observed_at, ticker, scan_kind,"
                " stage_reached, outcome, analyst_provider, analyst_model, analyst_signal,"
                " gate_config_json, technical_verdict, reference_price, analyst_prompt)"
                " VALUES (?,'x',?,'stock','recommended','recommended',?,?,?,?,'passed',1.0,?)",
                (r["session_date"], r["ticker"], r["analyst_provider"], r["analyst_model"],
                 r["analyst_signal"], r["gate_config_json"], prompt))
            conn.execute(
                "INSERT INTO shadow_outcomes (observation_id, horizon, as_of, return_pct,"
                " benchmark_return_pct) VALUES (?,'1w','x',?,?)",
                (cur.lastrowid, r["return_pct"], r["benchmark_return_pct"]))
        conn.commit()


def test_the_sample_starts_at_the_first_stored_prompt(tmp_path):
    db = _db(tmp_path)
    assert rule.load(db) == (None, [])
    _store(db, [_row(MONDAY - timedelta(days=7), "BUY", 9.0)], prompt=None)
    _store(db, _weeks([2.0]))
    start, rows = rule.load(db)
    assert start == MONDAY.isoformat()
    assert len(rows) == 6


def test_the_alert_is_posted_when_due_and_not_every_day(tmp_path):
    db = _db(tmp_path)
    _store(db, _weeks(STRONG[:15]))
    assert rule.due_alert(db, LATE) is None
    db = _db(tmp_path / "b") if (tmp_path / "b").mkdir() is None else None
    _store(db, _weeks(STRONG))
    message = rule.due_alert(db, LATE)
    assert message.startswith(rule.ALERT_PREFIX) and "FIRES" in message
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO ops_alerts (message) VALUES (?)", (message,))
        conn.commit()
        assert rule.due_alert(db, LATE) is None
        conn.execute("UPDATE ops_alerts SET created_at = datetime('now', '-7 days')")
        conn.commit()
    assert rule.due_alert(db, LATE) == message


def test_a_mark_recovered_later_cannot_change_the_announced_verdict(tmp_path):
    db = _db(tmp_path)
    _store(db, _weeks(STRONG))
    first = rule.due_alert(db, LATE)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO ops_alerts (message, created_at) VALUES (?, datetime('now', '-7 days'))", (first,))
        conn.execute("UPDATE shadow_outcomes SET return_pct = -50 WHERE id % 2 = 1")
        conn.commit()
    start, rows = rule.load(db)
    now = rule.evaluate(rows, LATE, start)
    assert now.fires is False
    assert rule.due_alert(db, LATE) == first
    text = "\n".join(analyst_rule_report.render(now, rule.announced(db)))
    assert "as announced" in text and first in text


# --- stop sales are disclosed ---

def _sale(db, reason, executed_at, order_id=None, side="sell"):
    with closing(sqlite3.connect(db)) as conn:
        cur = conn.execute(
            "INSERT INTO recommendations (ticker, signal, reasoning, price, status, sell_reason,"
            " expires_at) VALUES ('AAPL', 'SELL', 'r', 1, 'completed', ?, 'x')", (reason,))
        conn.execute(
            "INSERT INTO trades (recommendation_id, ticker, shares, price, order_id, side,"
            " executed_at) VALUES (?, 'AAPL', 7, 80, ?, ?, ?)",
            (cur.lastrowid, order_id, side, executed_at))
        conn.commit()


def test_stop_sales_since_the_first_session_are_listed(tmp_path):
    db = _db(tmp_path)
    _sale(db, "stop", "2027-01-05 02:00:00")              # still 01-04 in New York
    _sale(db, "stop", "2027-01-05 15:00:00")
    _sale(db, "stop", "2027-01-06 15:00:00", order_id="99")
    _sale(db, "rsi_macd", "2027-01-06 15:00:00")
    _sale(db, "stop", "2027-01-06 15:00:00", side="buy")
    assert analyst_rule_report.stop_sales(db, "2027-01-05") == [
        "", "stop sales since then:  2",
        "  2027-01-05  AAPL   7 shares  (simulated)",
        "  2027-01-06  AAPL   7 shares"]


def test_the_report_prints_stop_sales_only_once_the_test_has_begun(tmp_path, capsys):
    db = _db(tmp_path)
    _sale(db, "stop", "2027-01-05 15:00:00")
    assert analyst_rule_report.main(["--db", db]) == 0
    assert "stop sales" not in capsys.readouterr().out
    _store(db, [_row(date(2026, 12, 28), "BUY", 1.0)])
    assert analyst_rule_report.main(["--db", db]) == 0
    assert "stop sales since then:  1" in capsys.readouterr().out
