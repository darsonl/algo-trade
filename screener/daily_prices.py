"""Daily closes, splits, opening prices and dividends for one stock, on the market's calendar.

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

    `opens` and `dividends` have the same sessions as `closes`. None means they
    could not be read. Only the paper comparison uses them, so a fault in either
    must not stop the real stop check from judging the closes.
    """

    closes: tuple[tuple[date, float | None], ...]
    splits: tuple[tuple[date, float], ...]
    through: date
    opens: tuple[tuple[date, float | None], ...] | None = None
    dividends: tuple[tuple[date, float], ...] | None = None


def _usable(value) -> float | None:
    price = float(value)
    return price if math.isfinite(price) and price > 0 else None


def _read_opens(hist, sessions) -> tuple[tuple[date, float | None], ...] | None:
    try:
        by_date = {ts.date(): _usable(v) for ts, v in hist["Open"].items()}
    except Exception:  # Whatever is wrong here must not reach the real stop check.
        return None
    return tuple((day, by_date.get(day)) for day in sessions)


def _read_dividends(hist, sessions, closes) -> tuple[tuple[date, float], ...] | None:
    """None if any is unusable. A blank row, with no close either, counts as 0."""
    try:
        by_date = {ts.date(): float(v) for ts, v in hist["Dividends"].items()}
    except Exception:  # Whatever is wrong here must not reach the real stop check.
        return None
    out = []
    for day in sessions:
        amount = by_date.get(day, 0.0)
        if math.isnan(amount) and closes.get(day) is None:
            amount = 0.0
        if not math.isfinite(amount) or amount < 0:
            return None
        out.append((day, amount))
    return tuple(out)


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

    sessions = sessions_between(purchase_date, through)
    return DailyPrices(
        closes=tuple((day, by_date.get(day)) for day in sessions),
        splits=tuple(sorted(splits)),
        through=through,
        opens=_read_opens(hist, sessions),
        dividends=_read_dividends(hist, sessions, by_date),
    )
