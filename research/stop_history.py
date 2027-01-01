"""Replay the trailing stop over past prices. No network or database access.

Part 2 of docs/superpowers/specs/2026-12-28-paper-comparison-design.md. It tests
the stop on stocks that passed the technical filter, not on the bot's posts:
past forward P/E figures and analyst verdicts are not available.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date
from statistics import fmean, median

import pandas as pd

from research.paper_pairs import PaperPrice, Replay, end_date, replay_pair
from screener.technicals import MIN_HISTORY_BARS, compute_rsi, evaluate_technicals

# Three months of prices are needed before the first purchase.
FIRST_PRICE = date(2006, 9, 1)
FIRST_PURCHASE = date(2007, 1, 1)
FILTER_MONTHS = 3   # what the live filter downloads

BIAS = (
    "READ THIS FIRST: these are the S&P 500 stocks of one recent list. Companies that failed,",
    "were acquired or left the index are missing, so the returns on both sides are probably",
    "too high. The effect on the difference between them is unknown. The stocks passed",
    "only the technical filter, so this is not a test of the bot's own posts.",
    "A spin-off or special dividend looks like a fall, and can cause a false sale.",
)


@dataclass(frozen=True)
class Purchase:
    ticker: str
    day: date
    finished: bool
    replay: Replay | None   # None when nothing could be calculated


def _price(value) -> float | None:
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def month_starts(sessions: list[date]) -> list[date]:
    """The first session of each month from FIRST_PURCHASE on."""
    return [day for before, day in zip(sessions, sessions[1:])
            if day >= FIRST_PURCHASE and day.month != before.month]


def choose_purchases(prices: pd.DataFrame, sessions: list[date], config) -> list[date]:
    """The days one stock is bought, each judged only on earlier closes.

    `prices` is indexed by date, with Open, Close, Adj Close and Dividends.
    """
    previous = dict(zip(sessions[1:], sessions))
    adjusted = prices["Adj Close"]
    adjusted = adjusted[[_price(v) is not None for v in adjusted]]
    have, opens = set(adjusted.index), prices["Open"]
    bought, free_after = [], date.min
    for day in month_starts(sessions):
        if day <= free_after or previous[day] not in have:
            continue
        if day not in opens.index or _price(opens[day]) is None:
            continue
        start = (pd.Timestamp(day) - pd.DateOffset(months=FILTER_MONTHS)).date()
        closes = adjusted[(adjusted.index >= start) & (adjusted.index < day)]
        if len(closes) < MIN_HISTORY_BARS:
            continue
        verdict = evaluate_technicals(
            {"rsi": compute_rsi(closes), "price": closes.iloc[-1],
             "ma50": closes.tail(50).mean()}, config)
        if verdict.passed:
            bought.append(day)
            free_after = end_date(day)
    return bought


def replay_stock(ticker: str, prices: pd.DataFrame, sessions: list[date],
                 config) -> list[Purchase]:
    """Every purchase of one stock. One download shares one basis: no conversion."""
    opens, closes = prices["Open"].to_dict(), prices["Close"].to_dict()
    dividends = prices["Dividends"].to_dict()
    nan = float("nan")
    out = []
    for day in choose_purchases(prices, sessions, config):
        rows = [PaperPrice(session=s, open=_price(opens.get(s, nan)),
                           close=_price(closes.get(s, nan)),
                           dividend=dividends.get(s, 0.0))
                for s in sessions if day <= s <= end_date(day)]
        finished = sessions[-1] >= end_date(day)
        out.append(Purchase(ticker, day, finished, replay_pair(
            _price(opens[day]), day, config.trailing_stop_pct, rows) if finished else None))
    return out


def _stats(replays: list[Replay]) -> str:
    gaps = [r.return_with - r.return_without for r in replays]
    sold = [r for r in replays if r.sold_on]
    later = (f"{sum(r.later_above for r in sold) / len(sold):4.0%}" if sold else "   -")
    return (f"{len(replays):6} {fmean(r.return_with for r in replays):+8.1f} "
            f"{fmean(r.return_without for r in replays):+8.1f} {fmean(gaps):+9.1f} "
            f"{median(gaps):+8.1f} {fmean(r.fall_with for r in replays):7.1f} "
            f"{fmean(r.fall_without for r in replays):7.1f} {len(sold) / len(replays):6.0%} "
            f"{later:>6}")


def summarise(purchases: list[Purchase], unreadable: list[str], config) -> list[str]:
    """The whole report. The bias always comes first."""
    out = [*BIAS, "", f"Stop: {config.trailing_stop_pct:g}% below the highest close. "
           f"Filter: RSI at most {config.max_rsi:g}, price at or above its 50-day average."]
    done = [p for p in purchases if p.replay is not None]
    unfinished = sum(not p.finished for p in purchases)
    no_result = len(purchases) - len(done) - unfinished
    out.append(f"Purchases: {len(done)} finished, {unfinished} unfinished (left out)"
               + (f", {no_result} without a result (left out)" if no_result else ""))
    if unreadable:
        out.append(f"No readable prices for {len(unreadable)}: {', '.join(unreadable)}")
    if not done:
        return out + ["No finished purchase to report."]

    out += ["", "Returns over 365 days, in %. Gap = with the stop minus without, in points.",
            "Fall = average largest fall. Later = of those sold, closed above the sale price.",
            "", "year   count     with  without  gap avg  gap mid    fall    fall   sold  later",
            "                                                  with without"]
    by_year: dict[int, list[Replay]] = {}
    for p in done:
        by_year.setdefault(p.day.year, []).append(p.replay)
    out += [f"{year} {_stats(replays)}" for year, replays in sorted(by_year.items())]
    out.append(f"all  {_stats([p.replay for p in done])}")

    sales = Counter(f"{p.replay.sold_on:%Y-%m}" for p in done if p.replay.sold_on)
    if sales:
        busiest = sales.most_common(5)
        out += ["", f"The stop sold in {len(sales)} different months. The busiest: "
                + ", ".join(f"{month} ({n})" for month, n in busiest)
                + f", together {sum(n for _, n in busiest) / sales.total():.0%} of all sales."]
    bought = Counter(f"{p.day:%Y-%m}" for p in done)
    out += ["", "Finished purchases by month. Those in one month share one market, so they "
            "are not independent:"]
    for year in sorted(by_year):
        out.append(f"  {year} " + "".join(
            f"{bought.get(f'{year}-{month:02}', 0):5}" for month in range(1, 13)))
    return out
