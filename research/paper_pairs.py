"""Follow stock posts on paper, with and without the trailing stop.

Each followed post is a pair of imaginary $500 purchases. Converted daily prices
are saved once per pair and never changed; results are replayed from them. This
decides nothing: see docs/superpowers/specs/2026-12-28-paper-comparison-design.md.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import weakref
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import fmean

import pandas as pd

from database import queries
from database.models import get_cursor, immediate_transaction
from market_time import last_completed_session, market_session_date, sessions_between
from research.outcomes import adjusted_entry, compute_return, dividend_factor
from risk.trailing_stop import evaluate_stop
from screener.daily_prices import DailyPrices, PricesUnavailable, fetch_daily_prices

logger = logging.getLogger(__name__)

AMOUNT_USD = 500
PAIR_DAYS = 365
# Days after the end date before a pair ends with whatever was saved.
END_WAIT_DAYS = 30
# Days without a new price before the report says so.
NO_RECENT_DAYS = 30
# A missing close is given up on once this many later sessions have one.
LATER_CLOSES_NEEDED = 5
# A saved close and the same one downloaded again differ by more than this only
# if a split is missing from one of them. A judgment, not a measurement.
MAX_CLOSE_CHANGE = 0.05
# A close this far from the one before waits for the same later closes, because it
# may be a split Yahoo has not listed yet. A real move is only saved later.
MAX_DAILY_MOVE = 0.15
TIME_BUDGET_S = 120.0
# A sale can wait this long for the later closes that settle a doubtful one, so
# each summary lists sales from this many days before the start of last month.
LATE_SALE_DAYS = 14
ALERT_PREFIX = "Paper comparison, "

NO_PRICE = "no usable price"
FOLLOWED = "already followed"
WAITING = "not started yet"


@dataclass(frozen=True)
class PaperPrice:
    """One session, on the share basis of the purchase date."""

    session: date
    open: float | None
    close: float | None
    dividend: float = 0.0
    split_multiplier: float = 1.0


@dataclass(frozen=True)
class Replay:
    """What the two sides of one pair did. Returns and falls are percentages."""

    return_with: float
    return_without: float
    fall_with: float
    fall_without: float
    last_close: float
    last_date: date
    sold_on: date | None = None
    sale_price: float | None = None
    later_above: bool = False

    @property
    def saved_usd(self) -> float:
        """Positive when the stop saved money."""
        return (self.return_with - self.return_without) / 100 * AMOUNT_USD


def end_date(purchase_date: date) -> date:
    return purchase_date + timedelta(days=PAIR_DAYS)


# ── The calculation ──────────────────────────────────────────────────────────

def _largest_fall(purchase_price: float, values) -> float:
    high, worst = purchase_price, 0.0
    for value in values:
        worst = max(worst, (1 - value / high) * 100)
        high = max(high, value)
    return worst


def replay_pair(purchase_price: float, purchase_date: date, stop_pct: float,
                rows) -> Replay | None:
    """Replay both sides over `rows`, or None when nothing can be calculated."""
    usable = [(r.session, r.close) for r in rows if r.close is not None]
    if not usable:
        return None

    closes, last = [], purchase_price
    for row in rows:
        last = row.close if row.close is not None else last
        closes.append(last)

    due_at, high = None, (purchase_date, purchase_price)
    for i, row in enumerate(rows):
        if closes[i] > high[1]:
            high = (row.session, closes[i])
        # The rule looks only at the highest close and the last one.
        result = evaluate_stop(
            purchase_price=purchase_price, purchase_date=purchase_date,
            basis_date=purchase_date, stop_pct=stop_pct,
            prices=DailyPrices(closes=(high, (row.session, closes[i])), splits=(),
                               through=row.session))
        if result.state == "due":
            due_at = i
            break
    sale = None if due_at is None else next(
        (i for i in range(due_at + 1, len(rows)) if rows[i].open is not None), None)

    # The purchase comes first, so a dividend always has a price before it.
    hist = pd.DataFrame(
        {"Close": [purchase_price, *closes], "Dividends": [0.0, *(r.dividend for r in rows)]},
        index=pd.DatetimeIndex([purchase_date - timedelta(days=1), *(r.session for r in rows)]))

    def total_return(exit_price: float, through: date) -> float | None:
        factor = dividend_factor(hist, purchase_date.isoformat(), through.isoformat())
        return compute_return(adjusted_entry(purchase_price, 1.0, factor), exit_price)

    without = total_return(closes[-1], rows[-1].session)
    fall_without = _largest_fall(purchase_price, closes)
    with_stop, fall_with, sold = without, fall_without, {}
    if sale is not None:
        price, day = rows[sale].open, rows[sale].session
        with_stop = total_return(price, day)
        fall_with = _largest_fall(purchase_price, [*closes[:sale], price])
        sold = dict(sold_on=day, sale_price=price, later_above=any(
            r.close is not None and r.close > price for r in rows[sale:]))
    if with_stop is None or without is None:
        return None
    return Replay(return_with=with_stop, return_without=without, fall_with=fall_with,
                  fall_without=fall_without, last_close=usable[-1][1],
                  last_date=usable[-1][0], **sold)


# ── Saving prices ────────────────────────────────────────────────────────────

def _compare(saved, closes: dict, problem: str | None) -> str | None:
    """The price problem after comparing saved closes with a new download."""
    with_close = [r for r in saved if r.close is not None]
    for row in reversed(with_close):
        new = closes.get(row.session)
        if new is None:
            continue
        if abs(new / row.close - 1) > MAX_CLOSE_CHANGE:
            return (f"the close on {row.session} was saved as ${row.close:.2f} and is now "
                    f"${new:.2f}, so a split may be missing")
        # Only the latest saved close can show that an earlier problem is over.
        return None if row is with_close[-1] else problem
    return problem


def unsaved_rows(purchase_price: float, purchase_date: date, problem: str | None,
                 saved, prices: DailyPrices, today: date) -> tuple[list[PaperPrice], str | None]:
    """The rows to save and the pair's price problem. Pure.

    `prices` must have its opens and dividends.
    """
    splits = [(day, ratio) for day, ratio in prices.splits if day > purchase_date]
    if any(day == today for day, _ in splits):
        return [], problem   # Yahoo may or may not have restated its prices yet.
    # Yahoo restates every close for every split it lists, so one multiplier
    # puts the whole download back on the purchase date's basis.
    multiplier = math.prod(ratio for _, ratio in splits)
    closes = {day: None if c is None else c * multiplier for day, c in prices.closes}

    problem = _compare(saved, closes, problem)
    if problem:
        return [], problem

    opens, dividends = dict(prices.opens), dict(prices.dividends)
    last_saved = saved[-1].session if saved else None
    before = next((r.close for r in reversed(saved) if r.close is not None), purchase_price)
    days = [day for day, _ in prices.closes]
    rows = []
    for i, day in enumerate(days):
        if last_saved is not None and day <= last_saved:
            continue
        if day > end_date(purchase_date):
            break
        close = closes[day]
        doubtful = close is None or abs(close / before - 1) > MAX_DAILY_MOVE
        if doubtful and sum(
                closes[d] is not None for d in days[i + 1:]) < LATER_CLOSES_NEEDED:
            break
        before = before if close is None else close
        rows.append(PaperPrice(
            session=day, close=close, dividend=dividends[day] * multiplier,
            open=None if opens[day] is None else opens[day] * multiplier,
            split_multiplier=float(multiplier)))
    return rows, None


def _has_full_year(purchase_date: date, last_session: date | None) -> bool:
    """Has the last session on or before the end date been saved?"""
    end = end_date(purchase_date)
    # The calendar reaches about a year ahead, so do not ask it about a far end.
    if last_session is None or end - last_session > timedelta(days=10):
        return False
    return not sessions_between(last_session + timedelta(days=1), end)


# ── The step a stock scan runs ───────────────────────────────────────────────

_locks: "weakref.WeakKeyDictionary[object, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _step_lock() -> asyncio.Lock:
    """One per running loop, as in `risk/scan_lock.py`."""
    return _locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


def _why_not_followed(post, used: set, ends: dict) -> str | None:
    """None when the post started a pair."""
    if post["id"] in used:
        return None
    if not (post["reference_price"] or 0) > 0:
        return NO_PRICE
    last_end = ends.get(post["ticker"])
    if last_end is not None and date.fromisoformat(post["session_date"]) <= last_end:
        return FOLLOWED
    return WAITING


def _used_and_ends(pairs) -> tuple[set, dict]:
    """Posts already used, and the latest end date for each stock."""
    ends: dict = {}
    for p in pairs:
        end = end_date(date.fromisoformat(p["purchase_date"]))
        ends[p["ticker"]] = max(end, ends.get(p["ticker"], end))
    return {p["observation_id"] for p in pairs}, ends


def _start_pairs(config) -> None:
    with immediate_transaction(config.db_path) as conn:
        used, ends = _used_and_ends(queries.get_paper_pairs(conn))
        for post in queries.get_stock_posts(conn, config.paper_start_date):
            if _why_not_followed(post, used, ends) != WAITING:
                continue
            if queries.start_paper_pair(conn, post["id"], post["ticker"],
                                        post["session_date"], post["reference_price"],
                                        config.trailing_stop_pct):
                ends[post["ticker"]] = end_date(date.fromisoformat(post["session_date"]))


def _read_rows(conn, pair_id: int) -> list[PaperPrice]:
    return [PaperPrice(session=date.fromisoformat(r["session_date"]), open=r["open"],
                       close=r["close"], dividend=r["dividend"],
                       split_multiplier=r["split_multiplier"])
            for r in queries.get_paper_prices(conn, pair_id)]


def _optional_date(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def _pairs_to_update(config, instant) -> list:
    """Open pairs with a completed session that is not saved."""
    through = last_completed_session(instant).isoformat()
    with get_cursor(config.db_path) as conn:
        return [p for p in queries.get_paper_pairs(conn, "open")
                if p["purchase_date"] <= through and (p["last_session"] or "") < through]


def _update_pair(config, pair, instant) -> None:
    purchase_date = date.fromisoformat(pair["purchase_date"])
    today = market_session_date(instant)
    with immediate_transaction(config.db_path) as conn:
        queries.mark_paper_attempt(conn, pair["id"], instant)
        saved = _read_rows(conn, pair["id"])

    rows, problem = [], pair["price_problem"]
    try:
        prices = fetch_daily_prices(pair["ticker"], purchase_date, instant)
        if prices.opens is None or prices.dividends is None:
            raise PricesUnavailable("the opening prices or dividends were unusable")
        rows, problem = unsaved_rows(
            pair["purchase_price"], purchase_date, problem, saved, prices, today)
    except PricesUnavailable as exc:
        logger.warning("No paper prices for %s: %s", pair["ticker"], exc)

    last_session = (rows or saved or [None])[-1]
    last_session = last_session and last_session.session
    # Tried before, since the end date: one failure after a long absence must not
    # end a pair whose prices are still there to be read.
    tried = pair["last_attempted_at"]
    tried_since_end = tried is not None and market_session_date(
        datetime.fromisoformat(tried).replace(tzinfo=timezone.utc)) > end_date(purchase_date)
    overdue = (today > end_date(purchase_date) + timedelta(days=END_WAIT_DAYS)
               and tried_since_end)
    with immediate_transaction(config.db_path) as conn:
        now = next((p for p in queries.get_paper_pairs(conn, "open")
                    if p["id"] == pair["id"]), None)
        if now is None or any(now[k] != pair[k] for k in ("last_session", "price_problem")):
            logger.info("Another process updated %s meanwhile; nothing saved", pair["ticker"])
            return
        queries.save_paper_update(
            conn, pair["id"], rows, problem,
            ended=_has_full_year(purchase_date, last_session) or overdue, instant=instant)


async def run_paper_step(config, instant: datetime | None = None) -> str | None:
    """Start, update and end pairs. Returns the monthly summary when it is due."""
    if not config.paper_start_date:
        return None
    lock = _step_lock()
    if lock.locked():
        logger.info("Paper step skipped: the last one is still running")
        return None
    async with lock:
        started = time.monotonic()
        await asyncio.to_thread(_start_pairs, config)
        pairs = await asyncio.to_thread(_pairs_to_update, config, instant)
        for done, pair in enumerate(pairs):
            if time.monotonic() - started >= TIME_BUDGET_S:
                logger.warning("Paper step ran out of time; %d pairs wait for the next scan",
                               len(pairs) - done)
                break
            try:
                await asyncio.to_thread(_update_pair, config, pair, instant)
            except Exception:
                logger.exception("Paper update failed for %s", pair["ticker"])
        # Again, for a post whose stock had a pair that has just ended.
        await asyncio.to_thread(_start_pairs, config)
        return await asyncio.to_thread(monthly_summary, config, instant)


# ── Reports ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PairView:
    ticker: str
    purchase_date: date
    purchase_price: float
    stop_pct: float
    ended: bool
    price_problem: str | None
    last_session: date | None
    replay: Replay | None

    @property
    def label(self) -> str:
        return f"{self.ticker} ({self.purchase_date})"

    @property
    def counted(self) -> bool:
        """In the averages?"""
        return self.replay is not None and self.price_problem is None


@dataclass(frozen=True)
class Summary:
    open: int
    ended: int
    stopped: int
    not_followed: Counter
    sales_since: date
    groups: list = field(default_factory=list)       # (ended, stop_pct, [Replay])
    recent_sales: list = field(default_factory=list)
    short: list = field(default_factory=list)        # ended before a full year
    no_recent: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    no_result: list = field(default_factory=list)    # nothing to calculate from


def load(db_path: str, since: str) -> tuple[list[PairView], list]:
    """Every pair, and each post since `since` with why it was not followed."""
    with get_cursor(db_path) as conn:
        conn.execute("BEGIN")   # One snapshot, or a scan could change it between reads.
        pairs = sorted(queries.get_paper_pairs(conn),
                       key=lambda p: (p["purchase_date"], p["id"]))
        rows = {p["id"]: _read_rows(conn, p["id"]) for p in pairs}
        posts = queries.get_stock_posts(conn, since)
    used, ends = _used_and_ends(pairs)
    views = [PairView(
        ticker=p["ticker"], purchase_date=date.fromisoformat(p["purchase_date"]),
        purchase_price=p["purchase_price"], stop_pct=p["stop_pct"],
        ended=p["status"] == "ended", price_problem=p["price_problem"],
        last_session=_optional_date(p["last_session"]),
        replay=replay_pair(p["purchase_price"], date.fromisoformat(p["purchase_date"]),
                           p["stop_pct"], rows[p["id"]])) for p in pairs]
    skipped = [(post["session_date"], post["ticker"], why) for post in posts
               if (why := _why_not_followed(post, used, ends))]
    return views, skipped


def summarise(pairs: list[PairView], skipped: list, today: date) -> Summary:
    groups: dict = {}
    for p in pairs:
        if p.counted:
            groups.setdefault((not p.ended, p.stop_pct), []).append(p.replay)
    counted = [p for p in pairs if p.counted]
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    sales_since = last_month - timedelta(days=LATE_SALE_DAYS)
    return Summary(
        open=sum(not p.ended for p in pairs), ended=sum(p.ended for p in pairs),
        stopped=sum(p.replay.sold_on is not None for p in counted),
        not_followed=Counter(why for _, _, why in skipped),
        sales_since=sales_since,
        groups=[(not unfinished, pct, replays)
                for (unfinished, pct), replays in sorted(groups.items())],
        recent_sales=[p for p in counted if p.replay.sold_on
                      and p.replay.sold_on >= sales_since],
        # By the last close, not the last row: the final days may have had none.
        short=[p for p in counted if p.ended
               and not _has_full_year(p.purchase_date, p.replay.last_date)],
        no_recent=[p for p in pairs if not p.ended
                   and (p.last_session or p.purchase_date)
                   < today - timedelta(days=NO_RECENT_DAYS)],
        problems=[p for p in pairs if p.price_problem],
        no_result=[p for p in pairs if p.replay is None and not p.price_problem])


def _group_lines(ended: bool, pct: float, replays: list[Replay]) -> list[str]:
    saved = fmean(r.saved_usd for r in replays)
    sold = [r for r in replays if r.sold_on]
    return [
        f"{'Ended' if ended else 'Unfinished'} pairs, {pct:g}% stop ({len(replays)}):",
        f"  average return: {fmean(r.return_with for r in replays):+.1f}% with the stop, "
        f"{fmean(r.return_without for r in replays):+.1f}% without",
        f"  the stop {'saved' if saved >= 0 else 'cost'} ${abs(saved):.2f} per "
        f"${AMOUNT_USD} purchase on average",
        f"  largest fall: average {fmean(r.fall_with for r in replays):.1f}% with, "
        f"{fmean(r.fall_without for r in replays):.1f}% without; "
        f"worst {max(r.fall_with for r in replays):.1f}% with, "
        f"{max(r.fall_without for r in replays):.1f}% without",
        f"  sold by the stop: {len(sold)}, of which {sum(r.later_above for r in sold)} "
        "later closed above the sale price",
    ]


def summary_lines(s: Summary) -> list[str]:
    out = [f"Pairs: {s.open} open, {s.ended} ended. The stop sold {s.stopped} of them."]
    if s.not_followed:
        out.append("Posts not followed: " + ", ".join(
            f"{n} {why}" for why, n in sorted(s.not_followed.items())))
    if not any(ended for ended, _, _ in s.groups):
        out.append("No ended pair has a result yet.")
    for group in s.groups:
        out += _group_lines(*group)
    if s.recent_sales:
        out.append(f"Sold by the stop since {s.sales_since}:")
        for p in s.recent_sales:
            r = p.replay
            out.append(f"  {p.ticker}: ${r.sale_price:.2f} on {r.sold_on}, "
                       f"{(r.last_close / r.sale_price - 1) * 100:+.1f}% since")
    for title, pairs in (
            ("Ended without a full year of prices (counted at the last one)",
             s.short),
            ("No recent prices", s.no_recent),
            ("Price problem (not in the averages)", s.problems),
            ("No saved price (not in the averages)", s.no_result)):
        if pairs:
            out.append(f"{title}: " + ", ".join(p.label for p in pairs))
    out.append("Paper sells at the next opening price. A real sale needs your approval, "
               "and can be later or not happen.")
    return out


def monthly_summary(config, instant: datetime | None = None) -> str | None:
    """The alert text, or None if this month's was saved or there is nothing to say."""
    today = market_session_date(instant)
    title = f"{ALERT_PREFIX}{today:%Y-%m}"
    with get_cursor(config.db_path) as conn:
        if conn.execute("SELECT 1 FROM ops_alerts WHERE message LIKE ? LIMIT 1",
                        (title + "%",)).fetchone():
            return None
    pairs, skipped = load(config.db_path, config.paper_start_date)
    if not pairs:
        return None
    return "\n".join([title, *summary_lines(summarise(pairs, skipped, today))])
