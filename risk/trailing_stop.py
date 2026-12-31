"""The trailing-stop rule. Pure: no network, database or clock.

A stock is due for sale when its last completed close is `stop_pct` percent or
more below its highest close, where the purchase price counts as a close. See
docs/superpowers/specs/2026-12-28-trailing-stop-design.md.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Literal

from screener.daily_prices import DailyPrices

# Yahoo's closes are 32-bit floats: 341.54 arrives as 341.5400085. Compared raw,
# a close exactly on the stop could land on either side of it. The error grows
# with the price, so the allowance is a share of it: at most 2**-24 in the close
# and as much again in the high. No larger, or a close a cent above would count.
_FLOAT32_TOLERANCE = 1.2e-7


@dataclass(frozen=True)
class StopResult:
    """`judged` is True only when a completed close was compared with the stop.

    The price fields are None unless it is.
    """

    state: Literal["split", "unknown", "not_due", "due"]
    reason: str
    judged: bool = False
    highest_close: float | None = None
    highest_date: date | None = None
    stop_price: float | None = None
    last_close: float | None = None
    last_date: date | None = None
    split_factor: float = 1.0


def evaluate_stop(
    *, purchase_price: float, purchase_date: date, basis_date: date,
    prices: DailyPrices, stop_pct: float,
) -> StopResult:
    """Judge one position. The first answer that applies wins; order matters.

    `stop_pct` is a percentage, as in the setting: 20.0, not 0.20.
    """
    splits = [(day, ratio) for day, ratio in prices.splits if day > basis_date]
    if splits:
        factor = math.prod(ratio for _, ratio in splits)
        return StopResult(
            state="split", split_factor=factor,
            reason=f"split {factor:g}-for-1 on {splits[-1][0]}, so the stored shares "
                   "and cost are out of date",
        )
    if purchase_date > prices.through:
        return StopResult(
            state="not_due", reason="bought after the last completed session")
    if not (math.isfinite(purchase_price) and purchase_price > 0):
        return StopResult(state="unknown", reason="the stored purchase price is unusable")
    if not prices.closes or prices.closes[-1][1] is None:
        return StopResult(state="unknown", reason=f"no close for {prices.through}")
    if prices.closes[0][1] is None:
        return StopResult(
            state="unknown",
            reason=f"no close for {prices.closes[0][0]}, the first session held")

    highest_close, highest_date = purchase_price, purchase_date
    for day, close in prices.closes:
        if close is not None and close > highest_close:
            highest_close, highest_date = close, day
    last_date, last_close = prices.closes[-1]
    stop_price = highest_close * (1 - stop_pct / 100)
    due = last_close <= stop_price * (1 + _FLOAT32_TOLERANCE)
    fall = (1 - last_close / highest_close) * 100
    return StopResult(
        state="due" if due else "not_due", judged=True,
        reason=(f"Last close ${last_close:.2f} on {last_date} is {fall:.1f}% below the "
                f"highest close, ${highest_close:.2f} on {highest_date}. "
                f"Stop price ${stop_price:.2f}."),
        highest_close=highest_close, highest_date=highest_date,
        stop_price=stop_price, last_close=last_close, last_date=last_date,
    )
