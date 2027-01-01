"""The paper comparison: the replay, what is saved, and the step a scan runs."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from database import queries
from database.models import get_cursor, immediate_transaction, initialize_db
from market_time import sessions_between
from research import paper_pairs
from research.paper_pairs import PaperPrice, replay_pair, unsaved_rows
from screener.daily_prices import DailyPrices, PricesUnavailable

BOUGHT = date(2026, 8, 3)   # a Monday
DAYS = sessions_between(BOUGHT, date(2026, 9, 30))
FAR = date(2026, 12, 1)


def rows(*closes, opens=None, dividends=None):
    opens, dividends = opens or {}, dividends or {}
    return [PaperPrice(session=DAYS[i], open=opens.get(i, c), close=c,
                       dividend=dividends.get(i, 0.0)) for i, c in enumerate(closes)]


def replay(*closes, pct=20.0, price=100.0, **kw):
    return replay_pair(price, BOUGHT, pct, rows(*closes, **kw))


# ── Sales ────────────────────────────────────────────────────────────────────

def test_it_sells_at_the_next_opening_price_not_the_close_that_was_due():
    r = replay(100.0, 79.0, 90.0, 120.0, opens={2: 76.0})
    assert (r.sold_on, r.sale_price) == (DAYS[2], 76.0)
    assert r.return_with == pytest.approx(-24.0)
    assert r.return_without == pytest.approx(20.0)
    assert r.saved_usd == pytest.approx(-220.0)
    assert r.later_above


def test_a_gap_below_the_stop_counts_in_the_largest_fall():
    r = replay(100.0, 125.0, 99.0, 98.0, opens={3: 50.0})
    assert r.fall_with == pytest.approx(60.0)      # 125 to the sale at 50
    assert r.fall_without == pytest.approx(21.6)   # 125 to 98
    assert r.saved_usd < 0


def test_it_waits_for_a_session_that_has_an_opening_price():
    r = replay(100.0, 70.0, 71.0, 72.0, opens={2: None, 3: 73.0})
    assert (r.sold_on, r.sale_price) == (DAYS[3], 73.0)


def test_a_stop_due_on_the_last_day_sells_nothing():
    r = replay(100.0, 70.0)
    assert r.sold_on is None and r.return_with == r.return_without == pytest.approx(-30.0)


def test_a_pair_that_never_falls_far_enough_has_equal_sides():
    r = replay(100.0, 110.0, 88.01)
    assert r.sold_on is None and r.return_with == r.return_without
    assert r.saved_usd == 0


def test_the_sale_day_close_counts_as_later():
    assert replay(100.0, 79.0, 80.0, opens={2: 76.0}).later_above
    assert not replay(100.0, 79.0, 75.0, opens={2: 76.0}).later_above


def test_its_own_stop_percentage_applies():
    assert replay(100.0, 89.0, 89.0, pct=10.0).sold_on == DAYS[2]
    assert replay(100.0, 89.0, 89.0, pct=20.0).sold_on is None


# ── Missing prices and dividends ─────────────────────────────────────────────

def test_a_missing_first_close_does_not_stop_the_judging():
    r = replay(None, 79.0, 78.0)
    assert r.sold_on == DAYS[2]


def test_a_missing_close_takes_the_last_one_and_cannot_cause_a_sale():
    r = replay(100.0, 85.0, None, 86.0)
    assert r.sold_on is None and r.last_close == 86.0


def test_nothing_usable_gives_no_result():
    assert replay() is None
    assert replay(None, None) is None


def test_returns_include_dividends_by_hand():
    # Day 2 pays 2 on a prior close of 110; day 4 pays 3 on a prior close of 75.
    r = replay(100.0, 110.0, 85.0, 75.0, 90.0, dividends={2: 2.0, 4: 3.0},
               opens={3: 84.0})
    factor = 1 - 2 / 110
    # 85 is more than 20% below 110, so it sells at the open of day 3.
    assert r.sale_price == 84.0
    assert r.return_with == pytest.approx((84 / (100 * factor) - 1) * 100)
    assert r.return_without == pytest.approx((90 / (100 * factor * (1 - 3 / 75)) - 1) * 100)


def test_a_dividend_on_the_purchase_day_is_not_received():
    assert replay(100.0, 100.0, dividends={0: 5.0}).return_without == pytest.approx(0.0)


def test_a_dividend_on_the_sale_day_is_received():
    r = replay(100.0, 79.0, 77.0, dividends={2: 1.0}, opens={2: 76.0})
    assert r.return_with == pytest.approx((76 / (100 * (1 - 1 / 79)) - 1) * 100)


def test_a_dividend_on_a_missing_session_is_kept():
    r = replay(100.0, None, 100.0, dividends={1: 4.0})
    assert r.return_without == pytest.approx((1 / 0.96 - 1) * 100)


# ── What is saved ────────────────────────────────────────────────────────────

def prices(closes: dict, splits=(), opens=None, dividends=None, through=None):
    """`closes` maps an index into DAYS to a close."""
    days = [DAYS[i] for i in closes]
    opens, dividends = opens or {}, dividends or {}
    return DailyPrices(
        closes=tuple(zip(days, closes.values())), splits=tuple(splits),
        through=through or days[-1],
        opens=tuple((DAYS[i], opens.get(i, c)) for i, c in closes.items()),
        dividends=tuple((DAYS[i], dividends.get(i, 0.0)) for i in closes))


def unsaved(problem, saved, download, today, price=None):
    """`price` defaults to one the first close agrees with."""
    price = price or (saved[0].close if saved else download.closes[0][1])
    return unsaved_rows(price, BOUGHT, problem, saved, download, today)


def test_the_first_download_saves_every_session():
    got, problem = unsaved(None, [], prices({0: 10.0, 1: 11.0}), FAR)
    assert [(r.session, r.close) for r in got] == [(DAYS[0], 10.0), (DAYS[1], 11.0)]
    assert problem is None


def test_prices_are_saved_on_the_basis_of_the_purchase_date():
    # 100 a share at purchase; 10-for-1 on day 2; Yahoo serves everything /10.
    got, _ = unsaved(
        None, rows(100.0, 110.0),
        prices({0: 10.0, 1: 11.0, 2: 12.0}, splits=[(DAYS[2], 10.0)],
               opens={2: 11.5}, dividends={2: 0.2}), FAR)
    assert [(r.session, r.open, r.close, r.dividend, r.split_multiplier) for r in got] == [
        (DAYS[2], pytest.approx(115.0), pytest.approx(120.0), pytest.approx(2.0), 10.0)]


def test_a_split_on_or_before_the_purchase_date_is_not_applied():
    got, _ = unsaved(None, [], prices({0: 10.0}, splits=[(BOUGHT, 2.0)]), FAR)
    assert got[0].close == 10.0


def test_nothing_is_saved_on_the_day_of_a_split():
    got, problem = unsaved(
        "earlier", rows(100.0),
        prices({0: 10.0, 1: 11.0}, splits=[(DAYS[2], 10.0)]), DAYS[2])
    assert (got, problem) == ([], "earlier")


def test_closes_restated_before_the_split_is_listed_are_held_back_then_saved():
    saved = rows(100.0, 110.0)
    early = prices({0: 10.0, 1: 11.0, 2: 12.0})
    got, problem = unsaved(None, saved, early, FAR)
    assert got == [] and "split" in problem
    listed = prices({0: 10.0, 1: 11.0, 2: 12.0}, splits=[(DAYS[2], 10.0)])
    got, problem = unsaved(problem, saved, listed, FAR)
    assert problem is None and got[0].close == pytest.approx(120.0)


def test_a_split_listed_after_its_prices_were_saved_is_reported():
    saved = rows(100.0, 110.0, 12.0)   # day 2 was saved before the split was known
    listed = prices({0: 10.0, 1: 11.0, 2: 12.0, 3: 12.1}, splits=[(DAYS[2], 10.0)])
    got, problem = unsaved(None, saved, listed, FAR)
    assert got == [] and "split" in problem


def test_only_the_latest_saved_close_can_clear_a_problem():
    saved = rows(100.0, 110.0, 12.0)
    gap = prices({0: 10.0, 1: 11.0, 2: None, 3: 12.1}, splits=[(DAYS[2], 10.0)])
    assert unsaved("earlier", saved, gap, FAR) == ([], "earlier")


def test_an_ordinary_revision_is_not_a_problem():
    got, problem = unsaved(None, rows(100.0), prices({0: 104.0, 1: 90.0}), FAR)
    assert problem is None and got[0].close == 90.0


def test_saving_stops_at_a_missing_close_until_five_later_sessions_have_one():
    four = {0: 10.0, 1: None, **{i: 11.0 for i in range(2, 6)}}
    got, _ = unsaved(None, [], prices(four), FAR)
    assert [r.session for r in got] == [DAYS[0]]
    got, _ = unsaved(None, [], prices(
        {**four, 6: 11.0}, opens={1: 10.5}, dividends={1: 0.3}), FAR)
    assert len(got) == 7
    assert (got[1].close, got[1].open, got[1].dividend) == (None, 10.5, 0.3)


def test_several_missing_closes_in_a_row_need_the_same_five():
    closes = {0: 10.0, 1: None, 2: None, **{i: 11.0 for i in range(3, 8)}}
    got, _ = unsaved(None, [], prices(closes), FAR)
    assert [r.close for r in got] == [10.0, None, None] + [11.0] * 5


def test_a_close_that_arrives_after_being_skipped_changes_nothing():
    saved = rows(10.0, None, *[11.0] * 5)
    late = prices({0: 10.0, 1: 3.0, **{i: 11.0 for i in range(2, 8)}})
    got, _ = unsaved(None, saved, late, FAR)
    assert [r.session for r in got] == [DAYS[7]]


@pytest.mark.parametrize("first, second", [(10.0, 11.0), (1000.0, 1100.0)])
def test_a_first_download_on_the_wrong_basis_is_not_saved(first, second):
    # Restated but not listed, and listed but not restated.
    assert unsaved(None, [], prices({0: first, 1: second}), FAR, price=100.0) == ([], None)


def test_a_possible_split_waits_until_it_is_listed():
    got, _ = unsaved(None, rows(100.0), prices({0: 100.0, 1: 80.0}), FAR)
    assert got == []                                   # a 5-for-4 split, unlisted
    listed = prices({0: 80.0, 1: 80.0}, splits=[(DAYS[1], 1.25)])
    got, _ = unsaved(None, rows(100.0), listed, FAR)
    assert [r.close for r in got] == [100.0]


def test_a_real_crash_is_saved_after_five_later_sessions():
    closes = {0: 100.0, **{i: 50.0 for i in range(1, 6)}}
    assert len(unsaved(None, [], prices(closes), FAR)[0]) == 1
    assert len(unsaved(None, [], prices({**closes, 6: 50.0}), FAR)[0]) == 7


def test_nothing_after_the_end_date_is_saved():
    with patch.object(paper_pairs, "PAIR_DAYS", 2):   # ends on DAYS[2]
        got, _ = unsaved(None, [], prices({i: 10.0 for i in range(6)}), FAR)
        assert [r.session for r in got] == DAYS[:3]
        # Later closes still count towards settling a missing one.
        closes = {0: 10.0, 1: 10.0, 2: None, **{i: 10.0 for i in range(3, 8)}}
        got, _ = unsaved(None, [], prices(closes), FAR)
        assert [r.session for r in got] == DAYS[:3] and got[2].close is None


# ── The step ─────────────────────────────────────────────────────────────────

@pytest.fixture
def config(tmp_path):
    db = str(tmp_path / "t.db")
    initialize_db(db)
    return SimpleNamespace(db_path=db, paper_start_date="2026-08-01", trailing_stop_pct=20.0)


def post(config, ticker="AAPL", day=BOUGHT, price=100.0, kind="stock", outcome="recommended"):
    with get_cursor(config.db_path) as conn:
        return conn.execute(
            "INSERT INTO shadow_observations (session_date, observed_at, ticker, scan_kind,"
            " stage_reached, outcome, reference_price) VALUES (?,?,?,?,?,?,?)",
            (day.isoformat(), f"{day} 14:00:00", ticker, kind, "posted", outcome, price)
        ).lastrowid


class Market:
    """A stand-in for the download. Every close is 100 unless set."""

    def __init__(self):
        self.closes, self.broken, self.calls = {}, set(), []
        self.unreadable = False

    def __call__(self, ticker, bought, instant):
        from market_time import last_completed_session
        self.calls.append(ticker)
        if ticker in self.broken:
            raise PricesUnavailable("down")
        through = last_completed_session(instant)
        days = sessions_between(bought, through)
        closes = tuple((d, self.closes.get((ticker, d), 100.0)) for d in days)
        return DailyPrices(closes=closes, splits=(), through=through,
                           opens=None if self.unreadable else closes,
                           dividends=tuple((d, 0.0) for d in days))


@pytest.fixture
def market():
    fake = Market()
    with patch.object(paper_pairs, "fetch_daily_prices", fake):
        yield fake


def morning(day):
    return datetime(day.year, day.month, day.day, 14, 0, tzinfo=timezone.utc)


def step(config, day):
    return asyncio.run(paper_pairs.run_paper_step(config, morning(day)))


def pairs(config):
    with get_cursor(config.db_path) as conn:
        return [dict(p) for p in sorted(queries.get_paper_pairs(conn), key=lambda p: p["id"])]


def saved(config, pair_id):
    with get_cursor(config.db_path) as conn:
        return [tuple(r) for r in queries.get_paper_prices(conn, pair_id)]


def test_only_stock_posts_start_pairs(config, market):
    used = post(config)
    post(config, "SPY", kind="etf")
    post(config, "KO", outcome="rejected_technical")
    post(config, "PEP", price=None)
    post(config, "OLD", day=date(2026, 7, 31))
    step(config, BOUGHT)
    (pair,) = pairs(config)
    assert (pair["observation_id"], pair["ticker"], pair["purchase_date"],
            pair["purchase_price"], pair["stop_pct"], pair["status"]) == (
        used, "AAPL", "2026-08-03", 100.0, 20.0, "open")
    assert market.calls == []   # no completed session to save yet


def test_an_empty_start_date_does_nothing_at_all(config, market):
    post(config)
    step(config, BOUGHT)
    config.paper_start_date = ""
    assert step(config, DAYS[3]) is None
    assert market.calls == [] and saved(config, 1) == []


def test_missed_sessions_give_the_same_prices(config, market, tmp_path):
    other = SimpleNamespace(**{**vars(config), "db_path": str(tmp_path / "o.db")})
    initialize_db(other.db_path)
    for c in (config, other):
        post(c)
    for day in DAYS[:8]:
        step(config, day)
    step(other, DAYS[0]); step(other, DAYS[7])
    assert saved(config, 1) == saved(other, 1) and len(saved(other, 1)) == 7


def test_an_up_to_date_pair_is_not_downloaded_again(config, market):
    post(config)
    step(config, DAYS[3]); step(config, DAYS[3])
    assert market.calls == ["AAPL"]


def test_skipped_posts_do_not_start_backdated_pairs(config, market):
    with patch.object(paper_pairs, "PAIR_DAYS", 7):   # ends 2026-08-10, DAYS[5]
        for i in (0, 1, 3, 5):
            post(config, day=DAYS[i])
        step(config, DAYS[5])
        step(config, DAYS[7])
        assert [p["status"] for p in pairs(config)] == ["ended"]
        step(config, DAYS[8])
        assert len(pairs(config)) == 1
        post(config, day=DAYS[9])
        step(config, DAYS[9])
        assert [p["purchase_date"] for p in pairs(config)] == ["2026-08-03", DAYS[9].isoformat()]


def test_a_post_on_the_scan_that_ends_the_last_pair_starts_the_next(config, market):
    with patch.object(paper_pairs, "PAIR_DAYS", 4):   # ends Friday
        post(config)
        post(config, day=DAYS[5])
        step(config, DAYS[5])
    assert [(p["purchase_date"], p["status"]) for p in pairs(config)] == [
        ("2026-08-03", "ended"), (DAYS[5].isoformat(), "open")]


def test_a_pair_lasts_365_days():
    bought, last = date(2025, 8, 4), date(2026, 8, 4)
    assert paper_pairs.end_date(bought) == last
    assert paper_pairs._has_full_year(bought, last)
    assert not paper_pairs._has_full_year(bought, last - timedelta(days=1))


def test_a_stock_with_no_price_at_all_still_ends(config, market):
    post(config)
    market.broken.add("AAPL")
    with patch.object(paper_pairs, "PAIR_DAYS", 10), patch.object(paper_pairs, "END_WAIT_DAYS", 5):
        step(config, date(2026, 8, 17))
        step(config, date(2026, 8, 19))
    assert pairs(config)[0]["status"] == "ended" and saved(config, 1) == []


def test_an_update_is_dropped_if_another_process_saved_meanwhile(config, market):
    post(config)
    step(config, BOUGHT)
    real = paper_pairs.unsaved_rows

    def slow(*args):
        with immediate_transaction(config.db_path) as conn:
            queries.save_paper_update(conn, 1, rows(99.0), "split?", ended=False)
        return real(*args)
    with patch.object(paper_pairs, "unsaved_rows", slow):
        step(config, DAYS[4])
    assert [r[2] for r in saved(config, 1)] == [99.0]
    assert pairs(config)[0]["price_problem"] == "split?"


def test_a_pair_ends_once_its_last_session_is_saved(config, market):
    post(config)
    with patch.object(paper_pairs, "PAIR_DAYS", 5):   # Saturday; Friday is the last session
        step(config, DAYS[4])
        assert pairs(config)[0]["status"] == "open"
        step(config, DAYS[5])
        assert pairs(config)[0]["status"] == "ended"
        assert len(saved(config, 1)) == 5


def test_a_stock_that_stops_trading_ends_at_its_last_close(config, market):
    post(config)
    with patch.object(paper_pairs, "PAIR_DAYS", 10), patch.object(paper_pairs, "END_WAIT_DAYS", 5):
        step(config, DAYS[3])
        market.broken.add("AAPL")
        step(config, date(2026, 8, 17))    # after the end date, still waiting
        assert pairs(config)[0]["status"] == "open"
        step(config, date(2026, 8, 19))    # five days and a day after it
        assert pairs(config)[0]["status"] == "ended"
    assert len(saved(config, 1)) == 3


def test_one_failure_after_a_long_absence_does_not_end_a_pair(config, market):
    post(config)
    with patch.object(paper_pairs, "PAIR_DAYS", 10), patch.object(paper_pairs, "END_WAIT_DAYS", 5):
        step(config, DAYS[3])
        market.broken.add("AAPL")
        step(config, date(2026, 9, 21))
        assert pairs(config)[0]["status"] == "open"
        market.broken.clear()
        step(config, date(2026, 9, 22))
        assert pairs(config)[0]["status"] == "ended" and len(saved(config, 1)) == 9


def test_unreadable_opening_prices_save_nothing(config, market):
    post(config)
    market.unreadable = True
    step(config, DAYS[3])
    assert saved(config, 1) == []


def test_failing_stocks_do_not_hold_up_a_healthy_one(config, market):
    for t in ("AAA", "BBB", "ZZZ"):
        post(config, t)
    market.broken |= {"AAA", "BBB"}
    # Each download takes 60 s, so two fit. The event loop keeps the real clock.
    clock = SimpleNamespace(monotonic=lambda: 60.0 * len(market.calls))
    with patch.object(paper_pairs, "time", clock):
        step(config, DAYS[3])
        assert market.calls == ["AAA", "BBB"]
        step(config, DAYS[4])
    assert market.calls[2] == "ZZZ"
    assert len(saved(config, 3)) == 4


def test_one_pairs_error_does_not_stop_the_next(config, market):
    post(config, "AAA"); post(config, "BBB")
    real = paper_pairs.unsaved_rows
    good = real(100.0, BOUGHT, None, [], market("BBB", BOUGHT, morning(DAYS[3])), DAYS[3])
    with patch.object(paper_pairs, "unsaved_rows", side_effect=[RuntimeError("bug"), good]):
        step(config, DAYS[3])
    assert saved(config, 1) == [] and len(saved(config, 2)) == 3


def test_a_failed_save_leaves_neither_prices_nor_an_end(config, market):
    post(config)
    step(config, BOUGHT)
    with pytest.raises(RuntimeError, match="stop"):
        with immediate_transaction(config.db_path) as conn:
            queries.save_paper_update(conn, 1, rows(100.0), None, ended=True)
            raise RuntimeError("stop")
    assert saved(config, 1) == [] and pairs(config)[0]["status"] == "open"


def test_a_step_is_skipped_while_another_runs(config, market):
    post(config)

    async def both():
        return await asyncio.gather(*(
            paper_pairs.run_paper_step(config, morning(DAYS[3])) for _ in range(2)))
    first, second = asyncio.run(both())
    assert market.calls == ["AAPL"]
    assert first and second is None
