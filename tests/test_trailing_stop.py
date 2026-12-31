"""The trailing-stop rule: pure, so every edge is a plain value in and out."""
from datetime import date, timedelta

import pytest

from risk.trailing_stop import evaluate_stop
from screener.daily_prices import DailyPrices

BOUGHT = date(2026, 8, 3)


def _judge(closes, *, cost=90.0, bought=BOUGHT, basis=None, splits=(), pct=20.0, through=None):
    days = [bought + timedelta(days=i) for i in range(len(closes))]
    prices = DailyPrices(tuple(zip(days, closes)), tuple(splits),
                         through or (days[-1] if days else bought))
    return evaluate_stop(purchase_price=cost, purchase_date=bought,
                         basis_date=basis or bought, prices=prices, stop_pct=pct)


@pytest.mark.parametrize("last, state", [
    (80.01, "not_due"), (80.0, "due"), (79.99, "due"),
    (80.00000381, "due"),        # 80.00 as a 32-bit float can sit just above
])
def test_exactly_the_percentage_below_the_high_is_due(last, state):
    r = _judge([95.0, 100.0, last])
    assert (r.state, r.judged) == (state, True)
    assert r.highest_close == 100.0 and r.highest_date == BOUGHT + timedelta(days=1)
    assert r.stop_price == pytest.approx(80.0)
    assert r.last_close == last and r.last_date == BOUGHT + timedelta(days=2)


def test_rounding_noise_on_an_expensive_stock_does_not_hide_a_due_stop():
    # $1,280.70 and $1,024.56, exactly 20% apart, as Yahoo's 32-bit floats.
    assert _judge([1280.699951171875, 1024.56005859375]).state == "due"
    assert _judge([1280.699951171875, 1024.57]).state == "not_due"


def test_a_close_just_above_an_expensive_stop_is_not_due():
    # $10,000.01 and $8,000.01: the stop is $8,000.008, a fifth of a cent below.
    assert _judge([10000.009765625, 8000.009765625]).state == "not_due"


def test_the_percentage_is_the_setting_not_a_constant():
    assert _judge([100.0, 85.0], pct=10.0).state == "due"
    assert _judge([100.0, 85.0], pct=20.0).state == "not_due"


def test_the_purchase_price_counts_as_a_close():
    r = _judge([95.0, 80.0], cost=100.0)
    assert r.state == "due"
    assert (r.highest_close, r.highest_date) == (100.0, BOUGHT)


def test_a_high_from_months_ago_still_counts():
    assert _judge([150.0] + [130.0] * 120 + [120.0]).state == "due"


def test_the_reason_reads_as_a_sentence():
    assert _judge([100.0, 79.0]).reason == (
        "Last close $79.00 on 2026-08-04 is 21.0% below the highest close, "
        "$100.00 on 2026-08-03. Stop price $80.00.")


def test_a_stock_bought_after_the_last_close_is_not_judged():
    r = _judge([], through=BOUGHT - timedelta(days=3))
    assert (r.state, r.judged, r.stop_price) == ("not_due", False, None)


def test_a_split_after_the_basis_date_stops_the_rule():
    r = _judge([100.0, 10.0], splits=[(BOUGHT + timedelta(days=1), 10.0)])
    assert (r.state, r.judged, r.split_factor) == ("split", False, 10.0)


def test_several_splits_multiply():
    r = _judge([100.0, 10.0], splits=[(BOUGHT + timedelta(days=1), 2.0),
                                      (BOUGHT + timedelta(days=2), 3.0)])
    assert r.split_factor == 6.0


@pytest.mark.parametrize("offset", [0, 1])
def test_a_split_on_or_before_the_basis_date_is_already_in_the_numbers(offset):
    basis = BOUGHT + timedelta(days=1)
    r = _judge([95.0, 100.0, 90.0], basis=basis, splits=[(BOUGHT + timedelta(days=offset), 2.0)])
    assert r.state == "not_due" and r.split_factor == 1.0


def test_a_split_dated_after_the_last_close_counts():
    r = _judge([100.0, 10.0], splits=[(BOUGHT + timedelta(days=5), 10.0)])
    assert r.state == "split"


def test_a_split_on_the_day_after_buying_beats_too_recent():
    r = _judge([], splits=[(BOUGHT + timedelta(days=1), 2.0)],
               through=BOUGHT - timedelta(days=3))
    assert r.state == "split"


def test_a_split_beats_a_missing_close():
    assert _judge([100.0, None], splits=[(BOUGHT + timedelta(days=1), 2.0)]).state == "split"


@pytest.mark.parametrize("closes", [[100.0, None], [None, 50.0], []])
def test_a_missing_first_or_last_close_is_unknown_never_not_due(closes):
    r = _judge(closes)
    assert (r.state, r.judged) == ("unknown", False)


def test_a_gap_in_the_middle_is_accepted():
    assert _judge([100.0, None, 79.0]).state == "due"


def test_an_unusable_purchase_price_is_unknown():
    assert _judge([100.0, 50.0], cost=float("nan")).state == "unknown"
