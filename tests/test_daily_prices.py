"""The price loader: calendar sessions, today's split, and no silent emptiness."""
from datetime import date, datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from screener.daily_prices import PricesUnavailable, fetch_daily_prices

MONDAY = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)      # 09:35 ET
WED, THU, FRI, MON = (date(2026, 8, d) for d in (12, 13, 14, 17))


def _hist(closes: dict, splits: dict | None = None):
    index = pd.DatetimeIndex([pd.Timestamp(d, tz="America/New_York") for d in closes])
    return pd.DataFrame(
        {"Close": list(closes.values()),
         "Stock Splits": [(splits or {}).get(d, 0.0) for d in closes]}, index=index)


def _load(hist, bought=WED, instant=MONDAY):
    with patch("screener.daily_prices._fetch_window", return_value=hist) as fetch:
        return fetch_daily_prices("AAPL", bought, instant), fetch


def test_todays_price_is_left_out_and_todays_split_is_kept():
    prices, fetch = _load(_hist({WED: 10.0, THU: 11.0, FRI: 12.0, MON: 1.2}, {MON: 10.0}))
    assert prices.closes == ((WED, 10.0), (THU, 11.0), (FRI, 12.0))
    assert prices.splits == ((MON, 10.0),)
    assert prices.through == FRI
    # The end is exclusive, so it must be tomorrow for today to be inside.
    fetch.assert_called_once_with("AAPL", "2026-08-12", "2026-08-18")


def test_a_session_missing_from_the_download_is_there_with_no_close():
    prices, _ = _load(_hist({WED: 10.0, FRI: 12.0}))
    assert prices.closes == ((WED, 10.0), (THU, None), (FRI, 12.0))


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -1.0])
def test_an_unusable_close_is_stored_as_missing(bad):
    prices, _ = _load(_hist({WED: 10.0, THU: 11.0, FRI: bad}))
    assert prices.closes[-1] == (FRI, None)


def test_a_half_day_counts_once_it_has_closed():
    friday = date(2026, 11, 27)
    hist = _hist({date(2026, 11, 25): 10.0, friday: 9.0})
    after = datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc)   # 13:30 ET
    before = datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc)  # 12:30 ET
    assert _load(hist, date(2026, 11, 25), after)[0].through == friday
    assert _load(hist, date(2026, 11, 25), before)[0].through == date(2026, 11, 25)


def test_a_stock_bought_today_still_downloads_something():
    prices, fetch = _load(_hist({FRI: 12.0, MON: 11.0}), bought=MON)
    assert prices.closes == () and prices.through == FRI
    assert fetch.call_args.args[1] == "2026-08-14"


def test_the_window_ends_on_the_new_york_date_not_the_hosts():
    # 21:00 ET Monday is already Tuesday in UTC and in Taipei.
    evening = datetime(2026, 8, 18, 1, 0, tzinfo=timezone.utc)
    prices, fetch = _load(_hist({WED: 1.0, THU: 1.0, FRI: 1.0, MON: 1.0}), instant=evening)
    assert prices.through == MON
    assert fetch.call_args.args[2] == "2026-08-18"


def test_an_empty_download_raises():
    with pytest.raises(PricesUnavailable, match="empty"):
        _load(pd.DataFrame())


def test_a_failed_download_raises_the_same_error():
    with patch("screener.daily_prices._fetch_window", side_effect=ConnectionError("x")), \
         pytest.raises(PricesUnavailable, match="ConnectionError"):
        fetch_daily_prices("AAPL", WED, MONDAY)


def test_a_download_without_a_split_column_raises():
    with pytest.raises(PricesUnavailable, match="malformed"):
        _load(_hist({WED: 10.0}).drop(columns="Stock Splits"))


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -2.0])
def test_an_unusable_split_ratio_raises(bad):
    with pytest.raises(PricesUnavailable, match="split ratio"):
        _load(_hist({WED: 10.0, THU: 11.0, FRI: 12.0}, {THU: bad}))


# ── Opening prices and dividends, which only paper uses ──────────────────────

def _full(opens=None, dividends=None, closes=(10.0, 11.0, 12.0)):
    hist = _hist(dict(zip((WED, THU, FRI), closes)))
    if opens is not None:
        hist["Open"] = opens
    if dividends is not None:
        hist["Dividends"] = dividends
    return _load(hist)[0]


def test_opens_and_dividends_have_one_entry_per_session():
    prices = _full([9.5, float("nan"), 11.5], [0.0, 0.25, 0.0])
    assert prices.opens == ((WED, 9.5), (THU, None), (FRI, 11.5))
    assert prices.dividends == ((WED, 0.0), (THU, 0.25), (FRI, 0.0))


@pytest.mark.parametrize("opens, dividends", [
    (None, None), (["x", 1.0, 1.0], [None, 0.0, 0.0]),
    ([1.0, 1.0, 1.0], [float("nan"), 0.0, 0.0]), ([1.0, 1.0, 1.0], [-1.0, 0.0, 0.0]),
    ([1.0, 1.0, 1.0], [float("inf"), 0.0, 0.0])])
def test_a_fault_in_either_leaves_the_closes_usable(opens, dividends):
    prices = _full(opens, dividends)
    assert prices.closes == ((WED, 10.0), (THU, 11.0), (FRI, 12.0))
    assert prices.dividends is None


def test_a_duplicated_column_leaves_the_closes_usable():
    hist = _hist({WED: 10.0, THU: 11.0, FRI: 12.0})
    hist["Dividends"] = 0.0
    extra = pd.DataFrame({"Open": [1.0, 1.0, 1.0]}, index=hist.index)
    prices, _ = _load(pd.concat([hist, extra, extra], axis=1))
    assert prices.opens is None and prices.closes[-1] == (FRI, 12.0)


def test_a_blank_row_has_no_dividend_rather_than_an_unreadable_one():
    nan = float("nan")
    prices = _full([9.5, nan, 11.5], [0.0, nan, 0.0], closes=(10.0, nan, 12.0))
    assert prices.dividends == ((WED, 0.0), (THU, 0.0), (FRI, 0.0))
