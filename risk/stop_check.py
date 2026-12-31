"""Judge every open stock position against its trailing stop, and alert.

Runs in the stock scan, after the order sweep and before the buy scan. It never
sends an order: every sale goes through the alert's Approve button.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime

from database import queries
from discord_bot.bot import _chunk_message
from risk.sell_alerts import post_sell_alert
from risk.trailing_stop import StopResult, evaluate_stop
from screener.daily_prices import PricesUnavailable, fetch_daily_prices
from screener.positions import fetch_last_price

logger = logging.getLogger(__name__)

_CHANGED = ("unknown", "the position changed during the check")

# In the order the summary lists them. `not_due` is counted but not named.
_LABELS = {
    "split": "split, needs a correction",
    "unknown": "could not be checked",
    "alerted": "due, alert posted",
    "failed": "due, but the alert could not be posted",
    "waiting": "due, waiting for an order to finish",
    "silenced": "due, but you rejected the alert",
    "already_posted": "due, already alerted this session",
    "blocked": "due, but blocked by another recommendation",
    "fraction": "due, but under one whole share",
    "not_due": "not due",
}

# What a refusal from replace_sell_alert means for the summary. It re-reads the
# position under the write lock, so it can know better than the rows above it.
_REFUSED = {
    "silenced": "silenced",
    "already_posted": "already_posted",
    "approved_exists": "blocked",
    "pending_buy": "blocked",
}


async def run_stop_check(bot, config, instant: datetime | None = None) -> set[str]:
    """Check every open stock position. Returns the stocks that have split.

    One position's failure is reported as unknown; the rest are still checked.
    """
    split: set[str] = set()
    found: list[tuple[str, str, str]] = []  # (situation, ticker, detail)
    for pos in queries.get_open_positions(config.db_path):
        if pos["asset_type"] == "etf":
            continue
        ticker = pos["ticker"]
        try:
            outcome = await _check_position(bot, config, pos, instant, split)
        except PricesUnavailable as exc:
            outcome = ("unknown", str(exc))
        except Exception as exc:
            logger.exception("Stop check failed for %s; continuing", ticker)
            outcome = ("unknown", f"the check failed ({type(exc).__name__})")
            if ticker in split:
                # Not "unknown": an old alert may still be open, offering a
                # share count that is wrong.
                outcome = ("split", "it split, but the check then failed "
                                    f"({type(exc).__name__}). DO NOT approve an older sell "
                                    f"alert for it. {_correct_with(ticker)}")
        if outcome is not None:
            found.append((outcome[0], ticker, outcome[1]))

    if found:
        logger.info("Stop check: %s", ", ".join(f"{t} {s}" for s, t, _ in found))
        try:
            for chunk in _chunk_message(_summary(found)):
                await bot.send_ops_alert(chunk)
        except Exception:
            # The caller still needs the split stocks.
            logger.exception("Could not send the stop-check summary")
    return split


async def _check_position(bot, config, pos, instant, split) -> tuple[str, str] | None:
    """(situation, detail) for one position; None if it closed meanwhile.

    The first situation that applies decides, so the order of these branches is
    the design's situation table.
    """
    db_path, ticker = config.db_path, pos["ticker"]
    if pos["asset_type"] != "stock":
        return "unknown", "not recorded as a stock or an ETF"

    purchase_date = date.fromisoformat(pos["entry_date"])
    prices = await asyncio.to_thread(fetch_daily_prices, ticker, purchase_date, instant)
    result = evaluate_stop(
        purchase_price=pos["avg_cost_usd"], purchase_date=purchase_date,
        basis_date=date.fromisoformat(pos["basis_date"] or pos["entry_date"]),
        prices=prices, stop_pct=config.trailing_stop_pct,
    )

    if result.state == "split":
        # Recorded first: whatever fails next, the RSI/MACD check must still
        # skip a stock whose share count is wrong.
        split.add(ticker)

    # The operator may have clicked, or corrected the position, during the download.
    judged = pos
    pos = next((p for p in queries.get_open_positions(db_path) if p["ticker"] == ticker), None)
    if pos is None:
        return None
    if queries.position_changed(pos, judged):
        return _CHANGED

    if result.state == "split":
        message_id = queries.withdraw_sell_alert(db_path, ticker)
        if message_id:
            await bot.retire_sell_message(message_id)
        return "split", f"{result.reason}. {_correct_with(ticker)}"
    if result.state == "unknown":
        return "unknown", result.reason
    if result.state == "not_due":
        done, message_id = queries.end_stop_alert(
            db_path, ticker, judged=pos, end_silence=result.judged)
        if not done:
            return _CHANGED
        if message_id:
            await bot.retire_sell_message(message_id)
        return "not_due", result.reason

    if queries.has_blocking_order(db_path, ticker):
        return "waiting", result.reason
    if pos["stop_silenced"]:
        return "silenced", result.reason
    if queries.sell_alert_posted_this_session(db_path, ticker, "stop", instant):
        return "already_posted", result.reason
    active = queries.get_active_recommendation(db_path, ticker)
    if active is not None and (active["status"] == "approved" or active["signal"] != "SELL"):
        return "blocked", result.reason
    if pos["shares"] < 1:
        return "fraction", (f"{result.reason} Sell it in Schwab, then run "
                            f"`scripts/correct_position.py close {ticker}`")
    return await _alert(bot, config, pos, result, instant)


async def _alert(bot, config, pos, result: StopResult, instant) -> tuple[str, str] | None:
    db_path, ticker = config.db_path, pos["ticker"]
    current_price = await asyncio.to_thread(fetch_last_price, ticker)
    alert = queries.replace_sell_alert(
        db_path, ticker=ticker, sell_reason="stop",
        price=current_price or result.last_close, reasoning=result.reason,
        judged=pos, instant=instant,
    )
    if alert.refused == "no_position":
        return None
    if alert.refused == "changed":
        return _CHANGED
    if alert.refused:
        return _REFUSED[alert.refused], result.reason
    if alert.replaced_message_id:
        await bot.retire_sell_message(alert.replaced_message_id)

    outcome = await post_sell_alert(
        bot, db_path, rec_id=alert.rec_id, ticker=ticker,
        send=lambda: bot.send_stop_alert(
            rec_id=alert.rec_id, ticker=ticker, result=result,
            current_price=current_price, entry_price=pos["avg_cost_usd"],
            shares=int(pos["shares"]),  # whole shares: what the button sells
        ),
    )
    return ("failed" if outcome == "failed" else "alerted"), result.reason


def _correct_with(ticker: str) -> str:
    return f"Correct it with `scripts/correct_position.py correct {ticker}`"


def _summary(found: list[tuple[str, str, str]]) -> str:
    noun = "position" if len(found) == 1 else "positions"
    lines = [f"Stop check: {len(found)} open stock {noun}."]
    for situation, label in _LABELS.items():
        rows = [(ticker, detail) for s, ticker, detail in found if s == situation]
        if not rows:
            continue
        lines.append(f"{len(rows)} {label}")
        if situation != "not_due":
            lines += [f"- {ticker}: {detail}" for ticker, detail in rows]
    return "\n".join(lines)
