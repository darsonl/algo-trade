"""The paper report and its monthly summary."""
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db
from market_time import sessions_between
from research import paper_pairs
from research.paper_pairs import PairView, PaperPrice, Replay, summarise, summary_lines
from scripts import paper_report

TODAY = date(2027, 9, 1)
SOLD = Replay(return_with=-20.0, return_without=-40.0, fall_with=20.0, fall_without=50.0,
              last_close=60.0, last_date=date(2027, 8, 3), sold_on=date(2027, 8, 20),
              sale_price=80.0)
HELD = Replay(return_with=10.0, return_without=10.0, fall_with=5.0, fall_without=5.0,
              last_close=110.0, last_date=date(2027, 8, 3))


def view(ticker="AAA", r=HELD, ended=True, pct=20.0, problem=None,
         bought=date(2026, 8, 3), last=date(2027, 8, 3)):
    return PairView(ticker=ticker, purchase_date=bought, purchase_price=100.0, stop_pct=pct,
                    ended=ended, price_problem=problem, last_session=last, replay=r)


def text(*views, skipped=()):
    return "\n".join(summary_lines(summarise(list(views), list(skipped), TODAY)))


def test_a_small_case_by_hand():
    out = text(view("AAA", SOLD), view("BBB", HELD),
               skipped=[("2026-09-01", "AAA", paper_pairs.FOLLOWED)])
    assert "Pairs: 0 open, 2 ended. The stop sold 1 of them." in out
    assert "average return: -5.0% with the stop, -15.0% without" in out
    assert "the stop saved $50.00 per $500 purchase on average" in out   # 100 and 0
    assert "average 12.5% with, 27.5% without; worst 20.0% with, 50.0% without" in out
    assert "sold by the stop: 1, of which 0 later closed above" in out
    assert "AAA: $80.00 on 2027-08-20, -25.0% since" in out
    assert "1 already followed" in out


def test_a_stop_that_cost_money_says_cost():
    worse = replace(SOLD, return_without=0.0, later_above=True)
    assert "the stop cost $100.00" in text(view(r=worse))


def test_sales_are_listed_from_two_weeks_before_last_month():
    # A sale after a sudden fall is only saved about a week later, so the last
    # summary may not have known of one at the end of the month before.
    assert "AAA: $80" in text(view(r=replace(SOLD, sold_on=date(2027, 7, 18))))
    assert "AAA: $80" not in text(view(r=replace(SOLD, sold_on=date(2027, 7, 17))))


def test_open_and_ended_pairs_and_different_percentages_are_never_averaged_together():
    s = summarise([view(), view(pct=15.0), view(ended=False), view("B")], [], TODAY)
    assert [(ended, pct, len(r)) for ended, pct, r in s.groups] == [
        (True, 15.0, 1), (True, 20.0, 2), (False, 20.0, 1)]


def test_a_price_problem_keeps_a_pair_out_of_the_averages_but_not_the_report():
    out = text(view("AAA", HELD), view("BAD", SOLD, problem="split?"))
    assert "average return: +10.0% with the stop, +10.0% without" in out
    assert "The stop sold 0" in out
    assert "Price problem (not in the averages): BAD (2026-08-03)" in out


def test_a_stock_that_stopped_trading_is_averaged_and_named():
    out = text(view("GONE", replace(HELD, last_date=date(2027, 2, 1)), last=date(2027, 2, 1)))
    assert "Ended pairs, 20% stop (1)" in out
    assert "Ended without a full year of prices (counted at the last one): GONE" in out


def test_a_pair_whose_final_days_had_no_close_is_named():
    late = replace(HELD, last_date=date(2027, 7, 29))
    assert "counted at the last one): GAP" in text(view("GAP", late))


def test_a_pair_without_prices_is_named_and_not_averaged():
    out = text(view("NONE", None, last=None))
    assert "No saved price (not in the averages): NONE" in out
    assert "No ended pair has a result yet." in out


def test_old_prices_are_named():
    assert "No recent prices: OLD" in text(
        view("OLD", ended=False, last=TODAY - timedelta(days=31)))
    assert "No recent prices" not in text(view(ended=False, last=TODAY - timedelta(days=30)))


# ── From the database ────────────────────────────────────────────────────────

@pytest.fixture
def config(tmp_path):
    db = str(tmp_path / "t.db")
    initialize_db(db)
    return SimpleNamespace(db_path=db, paper_start_date="2026-08-01", trailing_stop_pct=20.0)


def seed(config, ticker="AAPL", day="2026-08-03", price=100.0, pair=True):
    with immediate_transaction(config.db_path) as conn:
        obs = conn.execute(
            "INSERT INTO shadow_observations (session_date, observed_at, ticker, scan_kind,"
            " stage_reached, outcome, reference_price) VALUES (?,?,?,'stock','posted',"
            "'recommended',?)", (day, day + " 14:00:00", ticker, price)).lastrowid
        if pair:
            queries.start_paper_pair(conn, obs, ticker, day, price, 20.0)
            pid = conn.execute("SELECT MAX(id) FROM paper_pairs").fetchone()[0]
            days = sessions_between(date(2026, 8, 3), date(2026, 8, 7))
            queries.save_paper_update(conn, pid, [
                PaperPrice(d, c, c) for d, c in zip(days, (100.0, 79.0, 76.0, 90.0, 95.0))],
                None, ended=False)


def at(*when):
    return datetime(*when, tzinfo=timezone.utc)


def test_one_summary_a_month_by_the_new_york_calendar(config):
    seed(config)
    first = paper_pairs.monthly_summary(config, at(2026, 8, 31, 14))
    assert first.startswith("Paper comparison, 2026-08\nPairs: 1 open, 0 ended")
    with get_cursor(config.db_path) as conn:
        queries.enqueue_ops_alert(conn, first)
    assert paper_pairs.monthly_summary(config, at(2026, 8, 31, 15)) is None
    # 02:00 UTC on 1 September is still August in New York.
    assert paper_pairs.monthly_summary(config, at(2026, 9, 1, 2)) is None
    assert paper_pairs.monthly_summary(config, at(2026, 9, 1, 14)).startswith(
        "Paper comparison, 2026-09")


def test_no_summary_without_a_pair(config):
    seed(config, pair=False)
    assert paper_pairs.monthly_summary(config, at(2026, 8, 31, 14)) is None


def test_every_post_started_a_pair_or_has_a_reason(config):
    seed(config)
    seed(config, day="2026-08-10", pair=False)
    seed(config, "KO", price=None, pair=False)
    seed(config, "PEP", pair=False)
    _, skipped = paper_pairs.load(config.db_path, "2026-08-01")
    assert Counter(why for _, _, why in skipped) == {
        paper_pairs.FOLLOWED: 1, paper_pairs.NO_PRICE: 1, paper_pairs.WAITING: 1}


def test_the_script_prints_every_pair_and_writes_nothing(config, capsys):
    seed(config)
    with get_cursor(config.db_path) as conn:
        before = list(conn.iterdump())
    assert paper_report.main(["--db", config.db_path, "--since", "2026-08-01"]) == 0
    out = capsys.readouterr().out
    assert "AAPL   2026-08-03  $   100.00  open   with   -24.0%  without    -5.0%" in out
    assert "sold 2026-08-05 at $76.00" in out
    with get_cursor(config.db_path) as conn:
        assert list(conn.iterdump()) == before


def test_the_script_explains_an_empty_or_old_database(tmp_path, capsys):
    assert paper_report.main(["--db", str(tmp_path / "none.db")]) == 1
    db = str(tmp_path / "t.db")
    initialize_db(db)
    assert paper_report.main(["--db", db]) == 0
    assert "Paper is off" in capsys.readouterr().out
