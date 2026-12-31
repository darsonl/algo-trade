"""Daily closes and splits for one stock, on the market's calendar.

A failed or empty download raises. There is no empty result, because a caller
could mistake one for "the price did not fall".
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from market_time import last_completed_session, market_session_date, sessions_between
from research.outcomes import _fetch_window


class PricesUnavailable(Exception):
    """Prices could not be read, or could not be trusted."""


@dataclass(frozen=True)
class DailyPrices:
    """`closes` has one entry per completed session since the purchase date.

    The sessions come from the calendar, not the download, so one that Yahoo
    left out is there with a None close. `splits` includes one dated today:
    Yahoo may already have restated earlier closes for it.
    """

    closes: tuple[tuple[date, float | None], ...]
    splits: tuple[tuple[date, float], ...]
    through: date


def _usable(value) -> float | None:
    price = float(value)
    return price if math.isfinite(price) and price > 0 else None


def fetch_daily_prices(
    ticker: str, purchase_date: date, instant: datetime | None = None
) -> DailyPrices:
    """Download prices from purchase_date. Raises PricesUnavailable."""
    through = last_completed_session(instant)
    # `through` when the stock was bought after it, or the window could be empty.
    start = min(purchase_date, through)
    # The end is exclusive, and today's split has to be inside it.
    end = market_session_date(instant) + timedelta(days=1)
    try:
        hist = _fetch_window(ticker, start.isoformat(), end.isoformat())
    except Exception as exc:
        raise PricesUnavailable(f"the download failed ({type(exc).__name__})") from exc
    if hist is None or hist.empty:
        raise PricesUnavailable("the download was empty")

    try:
        by_date = {ts.date(): _usable(v) for ts, v in hist["Close"].items()}
        ratios = [(ts.date(), float(v)) for ts, v in hist["Stock Splits"].items()]
    except (KeyError, TypeError, ValueError) as exc:
        raise PricesUnavailable(f"the download was malformed ({type(exc).__name__})") from exc

    splits = []
    for day, ratio in ratios:
        if ratio == 0:  # Yahoo's "no split"
            continue
        if not math.isfinite(ratio) or ratio < 0:
            raise PricesUnavailable(f"the split ratio on {day} is unusable")
        splits.append((day, ratio))

    return DailyPrices(
        closes=tuple((day, by_date.get(day))
                     for day in sessions_between(purchase_date, through)),
        splits=tuple(sorted(splits)),
        through=through,
    )
