from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from database.models import get_cursor, immediate_transaction
from database.order_accounting import (
    BLOCKING_ORDER_STATUSES,
    UNRESOLVED_ORDER_STATUSES,
    order_commitment,
    remaining_buy_reservation,
)
from market_time import (
    as_utc,
    intended_session_date,
    last_completed_session,
    market_session_bounds_utc,
    market_session_date,
)
from schwab_client.order_payload import (
    SWEEP_TERMINAL_BROKER_STATUSES,
    extract_fills,
    extract_replacement,
    order_terms,
    same_symbol,
    untrustworthy_fill,
)


def create_recommendation(
    db_path: str,
    ticker: str,
    signal: str,
    reasoning: str,
    price: float,
    dividend_yield: float | None,
    pe_ratio: float | None,
    earnings_growth: float | None = None,
    asset_type: str = "stock",
    confidence: str | None = None,
    sell_reason: str | None = None,
) -> int:
    """Insert a new recommendation row and return its auto-assigned id."""
    with get_cursor(db_path) as conn:
        cursor = conn.execute(
            """INSERT INTO recommendations
                   (ticker, signal, reasoning, price, dividend_yield, pe_ratio, earnings_growth, asset_type, confidence, sell_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticker, signal, reasoning, price, dividend_yield, pe_ratio, earnings_growth, asset_type, confidence, sell_reason),
        )
        return cursor.lastrowid


def get_recommendation(db_path: str, rec_id: int) -> sqlite3.Row | None:
    """Return the recommendations row for rec_id, or None if not found."""
    with get_cursor(db_path) as conn:
        return conn.execute(
            "SELECT * FROM recommendations WHERE id = ?", (rec_id,)
        ).fetchone()


def claim_recommendation(db_path: str, rec_id: int, new_status: str) -> bool:
    """Atomically transition a recommendation from 'pending' to new_status.

    Returns True iff this call performed the transition (the row was still
    pending). The Discord buttons use this as an idempotency gate: a double
    click or a click on a stale restored view loses the race and gets False,
    so an order can never be placed twice for the same recommendation.
    """
    with get_cursor(db_path) as conn:
        cursor = conn.execute(
            "UPDATE recommendations SET status = ? WHERE id = ? AND status = 'pending'",
            (new_status, rec_id),
        )
        return cursor.rowcount == 1


def claim_recommendation_tx(
    conn, rec_id: int, new_status: str, instant: datetime | None = None
) -> bool:
    """Claim a recommendation INSIDE a caller's transaction, expiry included.

    Takes a `conn` rather than a db_path for the same reason the order CRUD
    does: the cap check, this claim, and the reservation must be one
    transaction, and a db_path-taking function opens a second connection that
    then blocks on the caller's own write lock.

    Expiry is in the SQL predicate rather than checked beforehand, so the
    liveness test and the claim are one atomic step — a recommendation cannot
    expire between being examined and being taken. `expires_at > now` because
    `now >= expires_at` is expired, matching guard 3.
    """
    stamp = as_utc(instant).strftime("%Y-%m-%d %H:%M:%S")
    cursor = conn.execute(
        """UPDATE recommendations SET status = ?
            WHERE id = ? AND status = 'pending'
              AND (expires_at IS NULL OR expires_at > ?)""",
        (new_status, rec_id, stamp),
    )
    return cursor.rowcount == 1


def update_recommendation_status(db_path: str, rec_id: int, status: str) -> None:
    """Set the status column of recommendation rec_id to status."""
    with get_cursor(db_path) as conn:
        conn.execute(
            "UPDATE recommendations SET status = ? WHERE id = ?", (status, rec_id)
        )


def reopen_recommendation_tx(conn, rec_id: int) -> None:
    """Return an approved recommendation to `pending`: its order was never placed."""
    conn.execute(
        "UPDATE recommendations SET status = 'pending' "
        "WHERE id = ? AND status = 'approved'",
        (rec_id,),
    )


def has_active_recommendation(db_path: str, ticker: str) -> bool:
    """Is there already a live (pending or approved) recommendation for ticker?

    The same predicate as `idx_active_rec_per_ticker`, so the scan can SKIP
    rather than walk into an IntegrityError.

    `ticker_recommended_today` does not answer this. It is SESSION-scoped, so an
    `approved` row left behind by an ambiguous submission on an earlier day is
    invisible to it -- and that is exactly the row the index refuses to sit
    beside. The index is the backstop; this is the polite check in front of it.
    """
    with get_cursor(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM recommendations "
            "WHERE ticker = ? AND status IN ('pending', 'approved') LIMIT 1",
            (ticker,),
        ).fetchone()
    return row is not None


def complete_recommendation(db_path: str, rec_id: int, broker_status: str) -> bool:
    """Retire an APPROVED recommendation whose order reached a terminal state.

    This is the release valve the `approved`-covering partial unique index
    cannot ship without. v2 named a `completed` transition owned by a poller
    that was never built, so under that index the first buy of any ticker would
    have blocked that ticker forever.

    Returns True iff this call performed the transition, so a sweep that runs on
    every scan is idempotent and does not re-report what it already retired.

    Only `approved` rows move. A `pending` row belongs to the Discord buttons
    and to expiry -- completing one would retire a recommendation nobody acted
    on, and would do it by way of an orders row that cannot exist yet.

    `broker_status` is validated, not stored. The terminal status already lives
    on the `orders` row, and the spec withdrew `recommendations.broker_order_id`
    for exactly this reason: two columns recording one fact are a divergence
    waiting to happen. What it buys here is a guard -- a caller sweeping on the
    wrong predicate is refused rather than quietly freeing a live ticker.
    """
    with get_cursor(db_path) as conn:
        return complete_recommendation_tx(conn, rec_id, broker_status)


def complete_recommendation_tx(conn, rec_id: int, broker_status: str) -> bool:
    """`complete_recommendation` inside a caller's transaction."""
    if broker_status not in SWEEP_TERMINAL_BROKER_STATUSES:
        raise ValueError(
            f"refusing to complete recommendation {rec_id}: {broker_status!r} is "
            "not a terminal broker status, so the order may still be live"
        )

    cursor = conn.execute(
        "UPDATE recommendations SET status = 'completed' "
        "WHERE id = ? AND status = 'approved'",
        (rec_id,),
    )
    return cursor.rowcount == 1


def set_discord_message_id(db_path: str, rec_id: int, message_id: str) -> None:
    """Store the Discord message id against recommendation rec_id."""
    with get_cursor(db_path) as conn:
        conn.execute(
            "UPDATE recommendations SET discord_message_id = ? WHERE id = ?",
            (message_id, rec_id),
        )


def _stamp(instant: datetime | None) -> str:
    """UTC text in the format of every stored timestamp, which sorts as text."""
    return as_utc(instant).strftime("%Y-%m-%d %H:%M:%S")


def _insert_trade_tx(
    conn, *, recommendation_id, ticker, shares, price, order_id, side,
    cost_basis=None, limit_price=None, order_type="market", executed_at=None,
) -> int:
    """The one INSERT into trades. `executed_at` defaults to now."""
    cursor = conn.execute(
        """INSERT INTO trades
               (recommendation_id, ticker, shares, price, order_id, side,
                cost_basis, limit_price, order_type, executed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (recommendation_id, ticker, shares, price, order_id, side,
         cost_basis, limit_price, order_type, _stamp(executed_at)),
    )
    return cursor.lastrowid


def get_trade_stats(db_path: str, live_only: bool = False) -> dict | None:
    """Compute win rate, avg gain %, and avg loss % from closed sell trades with cost_basis set.

    Returns dict {total, wins, losses, win_rate, avg_gain_pct, avg_loss_pct}
    or None when no qualifying rows exist (side='sell' AND cost_basis IS NOT NULL).
    Pre-migration rows with cost_basis IS NULL are silently excluded per D-10.
    `live_only` leaves out simulated trades, which have no order id.
    """
    with get_cursor(db_path) as conn:
        rows = conn.execute(
            """SELECT price, cost_basis FROM trades
               WHERE side = 'sell' AND cost_basis IS NOT NULL
                 AND (NOT ? OR order_id IS NOT NULL)""",
            (live_only,),
        ).fetchall()
    if not rows:
        return None
    total = len(rows)
    gains = []
    losses = []
    for row in rows:
        pct = (row["price"] - row["cost_basis"]) / row["cost_basis"]
        if row["price"] >= row["cost_basis"]:  # break-even counts as win
            gains.append(pct)
        else:
            losses.append(pct)
    wins = len(gains)
    loss_count = len(losses)
    win_rate = wins / total
    avg_gain_pct = sum(gains) / wins if wins else None
    avg_loss_pct = sum(losses) / loss_count if loss_count else None
    return {
        "total": total,
        "wins": wins,
        "losses": loss_count,
        "win_rate": win_rate,
        "avg_gain_pct": avg_gain_pct,
        "avg_loss_pct": avg_loss_pct,
    }


def get_closed_trades(
    db_path: str, limit: int = 20, live_only: bool = False
) -> list[dict]:
    """Return up to `limit` closed sell-trades newest-first.

    Filter per D-05/D-06: WHERE side = 'sell' AND cost_basis IS NOT NULL — no JOIN.
    Pre-migration rows with NULL cost_basis are excluded consistent with get_trade_stats.
    `live_only` leaves out simulated trades, which have no order id.

    Returns a list of plain dicts with keys: ticker, price (exit price), cost_basis (entry price),
    executed_at (ISO timestamp string). Empty list when no qualifying rows exist.
    """
    with get_cursor(db_path) as conn:
        rows = conn.execute(
            """SELECT ticker, price, cost_basis, executed_at FROM trades
               WHERE side = 'sell' AND cost_basis IS NOT NULL
                 AND (NOT ? OR order_id IS NOT NULL)
               ORDER BY executed_at DESC
               LIMIT ?""",
            (live_only, limit),
        ).fetchall()
    return [
        {
            "ticker": row["ticker"],
            "price": row["price"],
            "cost_basis": row["cost_basis"],
            "executed_at": row["executed_at"],
        }
        for row in rows
    ]


def get_pending_recommendations(db_path: str) -> list[sqlite3.Row]:
    """Return all pending recommendations ordered newest first."""
    with get_cursor(db_path) as conn:
        return conn.execute(
            "SELECT * FROM recommendations WHERE status = 'pending' ORDER BY created_at DESC"
        ).fetchall()


def ticker_recommended_today(
    db_path: str, ticker: str, instant: datetime | None = None
) -> bool:
    """Return True if ticker has a non-expired, non-rejected recommendation this session.

    "Today" is the US market SESSION date, not a calendar date on this machine.
    Both earlier attempts were wrong here: bare date('now') compares UTC days,
    which roll over mid-afternoon US time; date(..., 'localtime') compares the
    host's days, which on a UTC+8 host splits one US session in two — the
    configured 21:45 and 03:30 scans are 09:45 ET and 15:30 ET of the SAME
    session but land on different local dates, so this guard never matched
    between them and the same ticker could be recommended twice.

    The range predicate also leaves created_at unwrapped, so it can use an index.
    """
    start, end = market_session_bounds_utc(instant)
    with get_cursor(db_path) as conn:
        row = conn.execute(
            """SELECT id FROM recommendations
               WHERE ticker = ? AND created_at >= ? AND created_at < ?
               AND status NOT IN ('expired', 'rejected')""",
            (ticker, start, end),
        ).fetchone()
    return row is not None


def expire_stale_recommendations(db_path: str, instant: datetime | None = None) -> None:
    """Expire every pending recommendation whose expires_at has arrived.

    `<=`, not `<`, and that single character is the point. `claim_recommendation_tx`
    treats a row as live only while `expires_at > now`, so `now == expires_at` is
    already too late to approve. With `<` here, that same instant was also too
    early to expire -- for exactly one second the row was neither claimable nor
    expirable: a button that refuses, on a recommendation that still reads
    `pending`, with nothing in the log to say why. The two predicates are
    complements and must stay so.

    Takes an optional `instant` like every other time-dependent query here, so
    tests can pin the boundary without freezegun. Pinning matters more than
    usual for this one: let the clock move and the second ticks over, `<`
    becomes true on its own, and the test passes while proving nothing.
    """
    stamp = as_utc(instant).strftime("%Y-%m-%d %H:%M:%S")
    with get_cursor(db_path) as conn:
        conn.execute(
            """UPDATE recommendations
               SET status = 'expired'
               WHERE status = 'pending' AND expires_at <= ?""",
            (stamp,),
        )


def get_cached_analysis(db_path: str, ticker: str, headline_hash: str) -> dict | None:
    """Return {signal, reasoning, confidence} if a cached result exists for (ticker, headline_hash), else None."""
    with get_cursor(db_path) as conn:
        row = conn.execute(
            "SELECT signal, reasoning, confidence FROM analyst_cache WHERE ticker = ? AND headline_hash = ?",
            (ticker, headline_hash),
        ).fetchone()
    if row is None:
        return None
    return {"signal": row["signal"], "reasoning": row["reasoning"], "confidence": row["confidence"]}


def set_cached_analysis(
    db_path: str, ticker: str, headline_hash: str, signal: str, reasoning: str,
    confidence: str | None = None,
) -> None:
    """Upsert an analyst result keyed by (ticker, headline_hash)."""
    with get_cursor(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO analyst_cache (ticker, headline_hash, signal, reasoning, confidence)
               VALUES (?, ?, ?, ?, ?)""",
            (ticker, headline_hash, signal, reasoning, confidence),
        )


# --- Position CRUD ---

# Two share counts closer than this are the same count: 0.1 + 0.2 shares sold
# as 0.3 must close the position, not leave dust that blocks the next buy.
SHARE_TOLERANCE = 1e-6


def _open_position_row(conn, ticker: str):
    return conn.execute(
        "SELECT * FROM positions WHERE ticker = ? AND status = 'open'", (ticker,)
    ).fetchone()


def _open_position_tx(
    conn, *, ticker, shares, avg_cost, purchase_date: str,
    asset_type=None, basis_date: str | None = None,
) -> int:
    """Open a position, reusing the row of a stock held before.

    `ticker` is UNIQUE, so a reopened stock inherits its old row. Everything
    that described the previous holding is reset here, or a silence from last
    year would mute the stop on a position opened today.
    """
    cursor = conn.execute(
        """INSERT INTO positions
               (ticker, shares, avg_cost_usd, entry_date, status, asset_type, basis_date)
           VALUES (?, ?, ?, ?, 'open', ?, ?)
           ON CONFLICT(ticker) DO UPDATE SET
               shares=excluded.shares,
               avg_cost_usd=excluded.avg_cost_usd,
               entry_date=excluded.entry_date,
               status='open',
               last_price=NULL,
               last_updated=NULL,
               asset_type=excluded.asset_type,
               basis_date=excluded.basis_date,
               sell_blocked=0,
               stop_silenced=0""",
        (ticker, shares, avg_cost, purchase_date, asset_type, basis_date),
    )
    return cursor.lastrowid


def _add_shares_tx(conn, ticker: str, new_shares: float, buy_price: float) -> None:
    """Add to an open position at a weighted average cost, and touch nothing else."""
    conn.execute(
        """UPDATE positions
           SET shares = shares + ?,
               avg_cost_usd = (shares * avg_cost_usd + ? * ?) / (shares + ?)
           WHERE ticker = ? AND status = 'open'""",
        (new_shares, new_shares, buy_price, new_shares, ticker),
    )


def _close_position_tx(conn, ticker: str) -> None:
    conn.execute(
        "UPDATE positions SET status = 'closed' WHERE ticker = ? AND status = 'open'",
        (ticker,),
    )


def get_open_positions(db_path: str) -> list[sqlite3.Row]:
    """Return all rows from positions where status='open', ordered by entry_date ascending."""
    with get_cursor(db_path) as conn:
        return conn.execute(
            "SELECT * FROM positions WHERE status = 'open' ORDER BY entry_date ASC"
        ).fetchall()


def has_open_position(db_path: str, ticker: str) -> bool:
    """Return True if an open position for ticker exists, False otherwise."""
    with get_cursor(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM positions WHERE ticker = ? AND status = 'open'",
            (ticker,),
        ).fetchone()
    return row is not None


def set_sell_blocked(db_path: str, ticker: str) -> None:
    """Set sell_blocked=True on the open position for ticker (per D-04)."""
    with get_cursor(db_path) as conn:
        conn.execute(
            "UPDATE positions SET sell_blocked = 1 WHERE ticker = ? AND status = 'open'",
            (ticker,),
        )


def reset_sell_blocked(db_path: str, ticker: str) -> None:
    """Reset sell_blocked=False on the open position for ticker (per D-04)."""
    with get_cursor(db_path) as conn:
        conn.execute(
            "UPDATE positions SET sell_blocked = 0 WHERE ticker = ? AND status = 'open'",
            (ticker,),
        )


# ---------------------------------------------------------------------------
# Recording buys and sales. These take a CONNECTION, because a position must
# change in the same transaction as the recommendation behind it: a crash
# between the two leaves a stock blocked, or a holding nobody recorded.
# ---------------------------------------------------------------------------

def record_buy_tx(
    conn, *, recommendation_id, ticker, shares, price, asset_type, order_id,
    limit_price, executed_at, purchase_date: date,
) -> None:
    """Record a buy and open the position, or add to it.

    Adding keeps the first purchase date, the basis date and both silences:
    the operator's rejection was about the holding, not about one lot of it.
    """
    _insert_trade_tx(
        conn, recommendation_id=recommendation_id, ticker=ticker, shares=shares,
        price=price, order_id=order_id, side="buy", limit_price=limit_price,
        order_type="limit", executed_at=executed_at,
    )
    if _open_position_row(conn, ticker) is not None:
        _add_shares_tx(conn, ticker, shares, price)
    else:
        _open_position_tx(
            conn, ticker=ticker, shares=shares, avg_cost=price,
            purchase_date=purchase_date.isoformat(), asset_type=asset_type,
        )


def record_sale_tx(
    conn, *, recommendation_id, ticker, shares, price, order_id, executed_at,
) -> str | None:
    """Record a sale and reduce the position, closing it at zero.

    Returns a message when the sale does not match what was stored, else None.
    The trade is written either way: the shares were sold whatever our book
    said. Without an open position there is no cost to record, and an invented
    one would put a made-up return into /stats.
    """
    position = _open_position_row(conn, ticker)
    _insert_trade_tx(
        conn, recommendation_id=recommendation_id, ticker=ticker, shares=shares,
        price=price, order_id=order_id, side="sell",
        cost_basis=position["avg_cost_usd"] if position is not None else None,
        executed_at=executed_at,
    )
    if position is None:
        return (f"{shares:g} share(s) of {ticker} were sold, but no open position is "
                "stored. The trade has no cost basis, so /stats leaves it out.")

    remaining = position["shares"] - shares
    if remaining > SHARE_TOLERANCE:
        conn.execute(
            "UPDATE positions SET shares = ? WHERE id = ?", (remaining, position["id"])
        )
        return None
    _close_position_tx(conn, ticker)
    if remaining < -SHARE_TOLERANCE:
        return (f"{shares:g} share(s) of {ticker} were sold, but only "
                f"{position['shares']:g} were stored. The position is now closed.")
    return None


def settle_finished_order(
    conn, order_id: int, fill_time: datetime | None, instant: datetime | None = None,
) -> str | None:
    """Record what a finished order bought or sold, in the caller's transaction.

    Only for fills already stored by `observe_fills`, which means trusted ones.
    Returns a message when the operator needs to know something, else None. The
    recommendation is the caller's to complete.
    """
    order = get_order(conn, order_id)
    shares = order["filled_shares"]
    if shares <= 0:
        return None
    ticker, broker_id = order["ticker"], order["broker_order_id"]

    # An order is read once, but one placed by the older code recorded its
    # trade when Schwab accepted it.
    if conn.execute("SELECT 1 FROM trades WHERE order_id = ?", (broker_id,)).fetchone():
        return None

    rec = conn.execute(
        "SELECT asset_type FROM recommendations WHERE id = ?",
        (order["recommendation_id"],),
    ).fetchone()
    if rec is None:
        return (
            f"Order {broker_id} ({order['side']} {shares:g} {ticker}) filled, but it "
            "belongs to no recommendation, so no trade or position was recorded. "
            "Check Schwab and use scripts/correct_position.py."
        )

    price = order["filled_notional"] / shares
    executed_at = fill_time or as_utc(instant)
    if order["side"] == "sell":
        return record_sale_tx(
            conn, recommendation_id=order["recommendation_id"], ticker=ticker,
            shares=shares, price=price, order_id=broker_id, executed_at=executed_at,
        )

    if fill_time is not None:
        purchase_date = market_session_date(fill_time)
    else:
        # A buy can wait for weeks. The entry session alone would let the stop
        # count highs from before the shares were bought.
        purchase_date = max(
            date.fromisoformat(order["intended_session_date"]),
            last_completed_session(instant),
        )
    record_buy_tx(
        conn, recommendation_id=order["recommendation_id"], ticker=ticker,
        shares=shares, price=price, asset_type=rec["asset_type"], order_id=broker_id,
        limit_price=order["limit_price"], executed_at=executed_at,
        purchase_date=purchase_date,
    )
    return None


class SimulatedTradeRefused(Exception):
    """A simulated trade that cannot be recorded. Raised to undo the approval."""


def settle_simulated(
    conn, rec_id: int, *, side, ticker, shares, price, limit_price, instant,
) -> None:
    """Record a dry-run approval and complete it, in the approval's transaction.

    There is no order to wait for, so nothing would ever move the row on from
    `approved`, and it would block every later sell alert for the stock.

    `complete_recommendation` is not used: it demands a finished SCHWAB status,
    and claiming one for an order that never existed would defeat its guard.
    """
    if side == "buy":
        rec = conn.execute(
            "SELECT asset_type FROM recommendations WHERE id = ?", (rec_id,)
        ).fetchone()
        record_buy_tx(
            conn, recommendation_id=rec_id, ticker=ticker, shares=shares, price=price,
            asset_type=rec["asset_type"], order_id=None, limit_price=limit_price,
            executed_at=instant, purchase_date=market_session_date(instant),
        )
    else:
        problem = record_sale_tx(
            conn, recommendation_id=rec_id, ticker=ticker, shares=shares, price=price,
            order_id=None, executed_at=instant,
        )
        if problem:
            # The position changed after the guards read it. A real sale is a
            # fact to record; a simulated one can simply not have happened.
            raise SimulatedTradeRefused(
                f"The simulated position in {ticker} changed while this was being "
                "approved, so nothing was recorded."
            )
    done = conn.execute(
        "UPDATE recommendations SET status = 'completed' "
        "WHERE id = ? AND status = 'approved'",
        (rec_id,),
    )
    if done.rowcount != 1:
        raise SimulatedTradeRefused(f"Recommendation {rec_id} is not approved.")


# ---------------------------------------------------------------------------
# Sell alerts, shared by both sell rules.
# ---------------------------------------------------------------------------

# Which position flag a rejected alert sets, and its rule then obeys.
_SILENCE_FLAG = {"stop": "stop_silenced", "rsi_macd": "sell_blocked"}


@dataclass(frozen=True)
class SellAlertResult:
    """`refused` is None when an alert was created, else why it was not."""

    rec_id: int | None = None
    replaced_message_id: str | None = None
    refused: str | None = None


def _expire_pending_sell_tx(conn, ticker: str, sell_reason: str | None = None):
    """Expire the pending sell alert and return its row, or None if there is none."""
    row = conn.execute(
        """SELECT * FROM recommendations
            WHERE ticker = ? AND signal = 'SELL' AND status = 'pending'
              AND (? IS NULL OR sell_reason = ?)""",
        (ticker, sell_reason, sell_reason),
    ).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE recommendations SET status = 'expired' WHERE id = ?", (row["id"],)
        )
    return row


def position_changed(position, judged) -> bool:
    """Has anything a sell decision rests on changed since `judged` was read?"""
    return any(position[c] != judged[c] for c in
               ("shares", "avg_cost_usd", "entry_date", "basis_date", "asset_type"))


def replace_sell_alert(
    db_path: str, *, ticker, sell_reason, price, reasoning, judged, confidence=None,
    instant: datetime | None = None,
) -> SellAlertResult:
    """Expire any unanswered sell alert for ticker and create a new one.

    One transaction, and it re-checks the position first. The caller judged it
    before a price download or an analyst call, and in that time the operator
    may have rejected or approved the old alert. Their click wins.

    `judged` is the position row the caller decided on. If its shares, cost or
    dates have changed since, the alert would show and offer the wrong numbers,
    so it is refused and the next scan judges the position again.
    """
    if sell_reason not in _SILENCE_FLAG:
        raise ValueError(f"unknown sell reason {sell_reason!r}")

    with immediate_transaction(db_path) as conn:
        position = _open_position_row(conn, ticker)
        if position is None:
            return SellAlertResult(refused="no_position")
        if position[_SILENCE_FLAG[sell_reason]]:
            return SellAlertResult(refused="silenced")
        if position_changed(position, judged):
            return SellAlertResult(refused="changed")
        # Again under the write lock: two overlapping processes can both have
        # passed the early check.
        if _sell_alert_posted_tx(conn, ticker, sell_reason, instant):
            return SellAlertResult(refused="already_posted")
        active = conn.execute(
            """SELECT signal, status FROM recommendations
                WHERE ticker = ? AND status IN ('pending', 'approved')""",
            (ticker,),
        ).fetchall()
        if any(row["status"] == "approved" for row in active):
            return SellAlertResult(refused="approved_exists")
        if any(row["signal"] != "SELL" for row in active):
            return SellAlertResult(refused="pending_buy")

        replaced = _expire_pending_sell_tx(conn, ticker)
        now = as_utc(instant)
        cursor = conn.execute(
            """INSERT INTO recommendations
                   (ticker, signal, reasoning, price, confidence, sell_reason,
                    created_at, expires_at)
               VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?)""",
            (ticker, reasoning, price, confidence, sell_reason,
             _stamp(now), _stamp(now + timedelta(hours=24))),
        )
        return SellAlertResult(
            rec_id=cursor.lastrowid,
            replaced_message_id=replaced["discord_message_id"] if replaced else None,
        )


def withdraw_sell_alert_tx(conn, ticker: str, sell_reason: str | None = None) -> str | None:
    """Expire a pending sell alert, of one reason or any. Returns its message id."""
    row = _expire_pending_sell_tx(conn, ticker, sell_reason)
    return row["discord_message_id"] if row is not None else None


def withdraw_sell_alert(
    db_path: str, ticker: str, sell_reason: str | None = None
) -> str | None:
    """`withdraw_sell_alert_tx` in a transaction of its own."""
    with immediate_transaction(db_path) as conn:
        return withdraw_sell_alert_tx(conn, ticker, sell_reason)


def reject_sell_alert(
    db_path: str, rec_id: int, ticker: str, sell_reason: str | None,
    instant: datetime | None = None,
) -> bool:
    """Reject a sell alert and silence the rule that posted it, together.

    Returns whether this call did it. Saved as one transaction, so a scan
    cannot post a new alert between the rejection and the silence. An alert
    with no recorded reason predates the column, when RSI/MACD was the only
    rule there was.
    """
    flag = _SILENCE_FLAG[sell_reason or "rsi_macd"]
    with immediate_transaction(db_path) as conn:
        if not claim_recommendation_tx(conn, rec_id, "rejected", instant=instant):
            return False
        conn.execute(
            f"UPDATE positions SET {flag} = 1 WHERE ticker = ? AND status = 'open'",
            (ticker,),
        )
        return True


def end_stop_alert(
    db_path: str, ticker: str, *, judged, end_silence: bool
) -> tuple[bool, str | None]:
    """Withdraw ticker's stop alert because its stop is not due.

    `end_silence` also lets the stop watch it again. Returns (done, message id).
    Not done, and nothing written, when the position is no longer the one that
    was judged: against its corrected cost the stop may still be due, and ending
    the silence would override the operator's Reject.
    """
    with immediate_transaction(db_path) as conn:
        position = _open_position_row(conn, ticker)
        if position is None or position_changed(position, judged):
            return False, None
        if end_silence:
            conn.execute(
                "UPDATE positions SET stop_silenced = 0 WHERE ticker = ? AND status = 'open'",
                (ticker,),
            )
        return True, withdraw_sell_alert_tx(conn, ticker, "stop")


def _sell_alert_posted_tx(conn, ticker, sell_reason, instant) -> bool:
    start, end = market_session_bounds_utc(instant)
    return conn.execute(
        """SELECT 1 FROM recommendations
            WHERE ticker = ? AND signal = 'SELL' AND sell_reason = ?
              AND created_at >= ? AND created_at < ?
              AND discord_message_id IS NOT NULL LIMIT 1""",
        (ticker, sell_reason, start, end),
    ).fetchone() is not None


def sell_alert_posted_this_session(
    db_path: str, ticker: str, sell_reason: str, instant: datetime | None = None
) -> bool:
    """Did an alert for this reason reach Discord this session, whatever came of it?

    A row with no message id never reached anyone, so it does not count and the
    next scan can try again.
    """
    with get_cursor(db_path) as conn:
        return _sell_alert_posted_tx(conn, ticker, sell_reason, instant)


def get_active_recommendation(db_path: str, ticker: str) -> sqlite3.Row | None:
    """The pending or approved recommendation for ticker, or None."""
    with get_cursor(db_path) as conn:
        return conn.execute(
            """SELECT * FROM recommendations
                WHERE ticker = ? AND status IN ('pending', 'approved') LIMIT 1""",
            (ticker,),
        ).fetchone()


def _has_blocking_order_tx(conn, ticker: str) -> bool:
    return any(
        row["ticker"] == ticker
        for row in get_orders_by_status(conn, BLOCKING_ORDER_STATUSES)
    )


def has_blocking_order(db_path: str, ticker: str) -> bool:
    """Is an order for ticker still open, or its outcome unknown?"""
    with get_cursor(db_path) as conn:
        return _has_blocking_order_tx(conn, ticker)


# ---------------------------------------------------------------------------
# Correcting a position by hand (scripts/correct_position.py).
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PositionCorrection:
    old: dict | None
    new: dict | None
    alert_withdrawn: bool


# What the operator may state, and the column each value lives in.
_CORRECTABLE = {
    "shares": "shares",
    "avg_cost": "avg_cost_usd",
    "purchase_date": "entry_date",
    "asset_type": "asset_type",
    "basis_date": "basis_date",
}


# The reason travels in one ops alert, and the alert queue stops at the first
# message Discord refuses for being over 2000 characters.
MAX_CORRECTION_REASON = 500


def _correctable_values(row) -> dict | None:
    if row is None:
        return None
    return {name: row[column] for name, column in _CORRECTABLE.items()}


def correct_position_tx(
    conn, action: str, ticker: str, values: dict, reason: str,
    instant: datetime | None = None,
) -> PositionCorrection:
    """Create, correct or close one position as the operator states it.

    `values` holds any of shares, avg_cost, purchase_date, asset_type and
    basis_date; dates are ISO text. Raises ValueError for every refusal, before
    writing anything.

    No trade is recorded: a correction says what is held, not what was sold.
    """
    values = {k: v for k, v in values.items() if v is not None}
    reason = (reason or "").strip()
    today = market_session_date(instant).isoformat()

    if action not in ("create", "correct", "close"):
        raise ValueError(f"unknown action {action!r}")
    if not ticker:
        raise ValueError("a ticker is required")
    if not reason:
        raise ValueError("a reason is required")
    if len(reason) > MAX_CORRECTION_REASON:
        raise ValueError(f"the reason is over {MAX_CORRECTION_REASON} characters")
    unknown = set(values) - set(_CORRECTABLE)
    if unknown:
        raise ValueError(f"unknown value(s): {', '.join(sorted(unknown))}")

    if _has_blocking_order_tx(conn, ticker):
        raise ValueError(
            f"an order for {ticker} is still open, or its outcome is unknown. "
            "Settle it first; it may change this position."
        )
    current = _open_position_row(conn, ticker)
    if action == "create" and current is not None:
        raise ValueError(f"{ticker} is already open; use correct")
    if action != "create" and current is None:
        raise ValueError(f"there is no open position in {ticker}")

    if action == "create":
        missing = {"shares", "avg_cost", "purchase_date", "asset_type"} - set(values)
        if missing:
            raise ValueError(f"create also needs: {', '.join(sorted(missing))}")
    if action == "correct" and not values:
        raise ValueError("give at least one value to change")

    for name in ("shares", "avg_cost"):
        if name in values and not (math.isfinite(values[name]) and values[name] > 0):
            raise ValueError(f"{name} must be a finite positive number")
    if values.get("asset_type", "stock") not in ("stock", "etf"):
        raise ValueError("asset_type must be stock or etf")
    for name in ("purchase_date", "basis_date"):
        if name in values:
            values[name] = date.fromisoformat(values[name]).isoformat()
            if values[name] > today:
                raise ValueError(f"{name} {values[name]} is in the future")

    old = _correctable_values(current)
    if action == "close":
        new = None
    else:
        # New numbers are right as of today. A number that is merely repeated
        # must not move the date: that would hide a split in between.
        rebased = any(
            values.get(name) not in (None, (old or {}).get(name))
            for name in ("shares", "avg_cost")
        )
        if rebased:
            values.setdefault("basis_date", today)
        new = {**(old or {}), **values}
        if new == old:
            raise ValueError("the position already has these values")
        if new["basis_date"] and new["basis_date"] < new["purchase_date"]:
            raise ValueError(
                f"the basis date {new['basis_date']} is before the purchase date "
                f"{new['purchase_date']}"
            )

    if action == "create":
        _open_position_tx(conn, ticker=ticker, **new)
    elif action == "close":
        _close_position_tx(conn, ticker)
    else:
        conn.execute(
            """UPDATE positions SET shares = ?, avg_cost_usd = ?, entry_date = ?,
                                    asset_type = ?, basis_date = ?
                WHERE id = ?""",
            (*(new[name] for name in _CORRECTABLE), current["id"]),
        )
        if rebased:
            # A stored price belongs to the old basis, like the numbers above.
            conn.execute(
                "UPDATE positions SET last_price = NULL, last_updated = NULL WHERE id = ?",
                (current["id"],),
            )

    # Whatever it offered to sell, it was judged on the old numbers.
    withdrawn = _expire_pending_sell_tx(conn, ticker) is not None

    def _describe(state):
        if state is None:
            return "none"
        return ", ".join(f"{k}={v}" for k, v in state.items())

    enqueue_ops_alert(
        conn,
        f"Position {ticker} changed by hand ({action}). Reason: {reason}. "
        f"Before: {_describe(old)}. After: {_describe(new)}."
        + (" Its unanswered sell alert was withdrawn." if withdrawn else ""),
    )
    return PositionCorrection(old=old, new=new, alert_withdrawn=withdrawn)


# --- Analyst quota tracking (D-11) ---


def get_analyst_call_count_today(
    db_path: str, provider: str, model: str, instant: datetime | None = None
) -> int:
    """Analyst API calls made this session for one (provider, MODEL) pair.

    Per MODEL, because that is how Google meters the free tier: on this project
    gemini-3.1-flash-lite allows 500 RPD and gemini-3.7-flash 20, and both are
    provider 'gemini'. Counting per provider made the two share one budget and
    hid the larger one entirely.

    `model` is required rather than defaulted: a default would silently pool
    two models back into one bucket, which is the exact bug this replaced.

    Returns 0 if no row exists for the current session date and that pair.

    Bucketed on the US market session, not date.today(): on a UTC+8 host the
    local day rolls over mid-session, which let ANALYST_DAILY_LIMIT reset partway
    through a single US trading day and silently double the effective quota.
    """
    today = market_session_date(instant).isoformat()
    with get_cursor(db_path) as conn:
        row = conn.execute(
            "SELECT count FROM analyst_calls "
            "WHERE date = ? AND provider = ? AND model = ?",
            (today, provider, model),
        ).fetchone()
    return row["count"] if row else 0


def increment_analyst_call_count(
    db_path: str, provider: str, model: str, instant: datetime | None = None
) -> None:
    """Upsert this session's call count for one (provider, MODEL) pair.

    Uses INSERT ... ON CONFLICT DO UPDATE to atomically increment the counter or
    create a row with count=1 if none exists. Session-bucketed for the same
    reason as get_analyst_call_count_today, and keyed per model for the same
    reason it is.
    """
    today = market_session_date(instant).isoformat()
    with get_cursor(db_path) as conn:
        conn.execute(
            """INSERT INTO analyst_calls (date, provider, model, count)
                   VALUES (?, ?, ?, 1)
               ON CONFLICT(date, provider, model)
                   DO UPDATE SET count = count + 1""",
            (today, provider, model),
        )


# ---------------------------------------------------------------------------
# Order ledger
#
# These functions take a CONNECTION, not a db_path — unlike everything above.
# The daily-notional read and the insert that reserves against it must be one
# transaction (round-5 finding 2). A db_path-taking function opens its own
# second connection, which then blocks on the caller's write lock and raises
# "database is locked" after busy_timeout. Callers use
# `with immediate_transaction(db_path) as conn:` for the guard->reserve
# sequence, or `with get_cursor(db_path) as conn:` for plain reads.
# ---------------------------------------------------------------------------

def create_order(
    conn,
    recommendation_id: int | None,
    ticker: str,
    side: str,
    order_type: str,
    requested_shares: float,
    reference_price: float,
    limit_price: float | None = None,
    instant: datetime | None = None,
) -> int:
    """Insert a 'pending_submit' order and return its id.

    Called BEFORE the broker request. If the process dies between this insert
    and the broker response, the row survives and the order is recoverable; the
    reverse order can leave a real position with no ledger entry at all.

    Stamps intended_session_date at insert time, because it is a fact about the
    submission instant and nothing later can recover it: once the row is written,
    "which session was this heading for" is no longer derivable from a status.
    submitted_at is written from the same instant rather than left to SQLite's
    default, so the two can never describe different moments.
    """
    stamped = as_utc(instant)
    cur = conn.execute(
        """INSERT INTO orders (recommendation_id, ticker, side, order_type,
                               requested_shares, reference_price, limit_price,
                               submitted_at, intended_session_date)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (recommendation_id, ticker, side, order_type,
         requested_shares, reference_price, limit_price,
         stamped.strftime("%Y-%m-%d %H:%M:%S"),
         intended_session_date(stamped).isoformat()),
    )
    return cur.lastrowid


def attach_broker_order_id(conn, order_id: int, broker_order_id: str) -> None:
    """Record the broker's id and move the order to 'submitted'."""
    conn.execute(
        """UPDATE orders
              SET broker_order_id = ?, status = 'submitted',
                  updated_at = datetime('now')
            WHERE id = ?""",
        (broker_order_id, order_id),
    )


def _mark(conn, order_id: int, status: str, reason: str) -> None:
    conn.execute(
        "UPDATE orders SET status = ?, failure_reason = ?, updated_at = datetime('now') "
        "WHERE id = ?",
        (status, reason, order_id),
    )


def record_submission(conn, order_id: int, rec_id: int, outcome) -> None:
    """Record what sending an order turned out to be.

    Only `submit_failed` reopens the recommendation. An ambiguous outcome
    leaves it `approved` on purpose: reopening invites a second human approval
    and a second real order for something that may already exist (spec §3).

    An answer can arrive after the sweep called the order stranded and the
    operator settled it. Their decision stands, and an alert reports the answer.
    """
    order = get_order(conn, order_id)
    untouched = order["broker_order_id"] is None and order["status"] in (
        "pending_submit", "submit_unknown")
    if not untouched:
        enqueue_ops_alert(conn, (
            f"A late answer arrived for order #{order_id} ({order['side']} "
            f"{order['ticker']}), which was already settled as {order['status']!r}: "
            f"{outcome.status}, Schwab id {outcome.broker_order_id or 'none'}. Nothing "
            "was changed. Check Schwab for an order the bot is not tracking."
        ))
    elif outcome.status == "submitted":
        attach_broker_order_id(conn, order_id, outcome.broker_order_id)
    elif outcome.status == "submit_failed":
        mark_order_submit_failed(conn, order_id, outcome.message)
        reopen_recommendation_tx(conn, rec_id)
    else:
        mark_order_submit_unknown(conn, order_id, outcome.message)


def mark_order_submit_unknown(conn, order_id: int, reason: str) -> None:
    """The submission outcome was ambiguous — the order MAY exist at the broker.

    Never terminal. Only an operator resolves it; nothing sweeps it away.
    """
    _mark(conn, order_id, "submit_unknown", reason)


def mark_order_submit_failed(conn, order_id: int, reason: str) -> None:
    """The broker definitively refused. This is the one zero-fill we can trust."""
    _mark(conn, order_id, "submit_failed", reason)


def mark_order_terminal_unobserved(conn, order_id: int, status: str, reason: str) -> None:
    """Record a terminal status WITHOUT claiming anyone verified the fills.

    The counterpart to `observe_fills`, for a payload that names a terminal
    status but does not really carry fills -- FILLED with no `filledQuantity`,
    or a quantity with no execution prices to value it at.

    Leaving `fills_observed` at 0 is the whole point: `order_commitment()`
    charges such a row its FULL requested amount at the limit, because a default
    zero and a verified zero are indistinguishable. Booking the zero would
    release the entire reservation for an order that actually filled.
    """
    _mark(conn, order_id, status, reason)


def observe_fills(conn, order_id: int, filled_shares: float,
                  filled_notional: float, status: str) -> None:
    """Record fill data read from the broker, and flip `fills_observed`.

    The flag is the point: until someone has actually looked, a terminal order
    keeps its full commitment, because a default zero is indistinguishable from
    a verified zero.
    """
    conn.execute(
        """UPDATE orders
              SET filled_shares = ?, filled_notional = ?, fills_observed = 1,
                  status = ?, updated_at = datetime('now')
            WHERE id = ?""",
        (filled_shares, filled_notional, status, order_id),
    )


def get_order(conn, order_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return dict(row) if row else None


def get_orders_by_status(conn, statuses: tuple[str, ...]) -> list[dict]:
    placeholders = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT * FROM orders WHERE status IN ({placeholders}) ORDER BY id",
        tuple(statuses),
    ).fetchall()
    return [dict(r) for r in rows]


def get_day_notional(conn, instant: datetime | None = None) -> float:
    """The committed buy notional of the session `instant` would trade in.

    "Today" is the US market session, never the host calendar date: on a UTC+8
    host the 21:45 and 03:30 scans are one session but two local dates, so a
    localtime bucket resets the ceiling mid-session.

    Buckets on intended_session_date, NOT on a submitted_at range (round-5 #7).
    A submitted_at range answers "entered during Friday", but an order entered
    20:00 ET Friday executes Monday. Bucketing on entry let Friday night and
    Monday each draw a full allowance against Monday's single real ceiling.

    Every buy row in the session is summed through order_commitment rather than
    filtered by status, because status alone cannot answer how much capital an
    order holds — a partially filled then cancelled order is terminal and still
    committed.
    """
    session = intended_session_date(instant).isoformat()
    rows = conn.execute(
        """SELECT * FROM orders
            WHERE side = 'buy' AND intended_session_date = ?""",
        (session,),
    ).fetchall()
    return sum(order_commitment(dict(r)) for r in rows)


def get_open_buy_reservation(conn) -> float:
    """Buy exposure not yet visible as a broker position.

    Deliberately NOT order_commitment: broker position market value already
    includes filled shares, so reserving those again double-charges the
    portfolio ceiling.
    """
    rows = conn.execute(
        "SELECT * FROM orders WHERE side = 'buy' AND status IN ({})".format(
            ",".join("?" for _ in BLOCKING_ORDER_STATUSES)
        ),
        BLOCKING_ORDER_STATUSES,
    ).fetchall()
    return sum(remaining_buy_reservation(dict(r)) for r in rows)


def sweep_stale_pending_submits(conn, older_than_seconds: int = 300) -> list[int]:
    """Make orders stranded by a crash resolvable. Returns the ids swept.

    A row committed before submission whose process then died stays
    'pending_submit' with no broker id — unreachable, because the status sweep
    needs an id and manual resolution only accepts unresolved rows. Moving it to
    'submit_unknown' does NOT resubmit anything; it says "this may exist, a human
    must check", which is the truthful state.

    Recent rows are left alone: they are probably just mid-flight, and sweeping
    them would invent an unknown that never happened.
    """
    rows = conn.execute(
        """SELECT id FROM orders
            WHERE status = 'pending_submit'
              AND broker_order_id IS NULL
              AND submitted_at <= datetime('now', ?)""",
        (f"-{int(older_than_seconds)} seconds",),
    ).fetchall()
    ids = [r["id"] for r in rows]
    for order_id in ids:
        _mark(conn, order_id, "submit_unknown",
              "stranded in pending_submit; process likely died before the broker replied")
    return ids


# --- Operator resolution of orders the system cannot resolve itself ---

# `adopt`            the order exists; attach its broker id so it becomes pollable.
# `confirmed_absent` verified no such order exists; release the capital.
# `keep_blocked`     cannot tell yet; change nothing, stay reserved.
RESOLUTIONS = ("adopt", "confirmed_absent", "keep_blocked")


def resolve_order_manually(
    conn,
    order_id: int,
    resolution: str,
    actor: str,
    evidence: str,
    broker_order_id: str | None = None,
    payload: dict | None = None,
) -> int:
    """Apply an operator's decision about an unresolved order. Returns the event id.

    `/resolve` is report-only: matching fields establish an order's shape, not
    its provenance, and Schwab exposes no client-supplied correlation id. So a
    human owns this call, and every use of it is audited.

    Only orders in UNRESOLVED_ORDER_STATUSES are eligible. A pending_submit row
    stranded by a crash reaches that state through sweep_stale_pending_submits;
    resolving an already-resolved order would let an operator overwrite state the
    broker actually reported.

    `payload` is Schwab's own description of an adopted order. The order may
    have been edited since we sent it, so its size and price are what counts.
    """
    if resolution not in RESOLUTIONS:
        raise ValueError(f"unknown resolution {resolution!r}; expected one of {RESOLUTIONS}")
    if not (actor or "").strip():
        raise ValueError("actor is required: an unattributed override is not an audit trail")
    if not (evidence or "").strip():
        raise ValueError("evidence is required: record what was checked and where")

    order = get_order(conn, order_id)
    if order is None:
        raise ValueError(f"no order with id {order_id}")

    previous_status = order["status"]
    if previous_status not in UNRESOLVED_ORDER_STATUSES:
        raise ValueError(
            f"order {order_id} is {previous_status!r}, not unresolved; "
            "manual resolution would overwrite state the broker reported"
        )

    if resolution == "adopt":
        broker_order_id = (broker_order_id or "").strip()
        if not broker_order_id:
            raise ValueError("adopt requires the broker order id to attach")
        shares, limit_price = order["requested_shares"], order["limit_price"]
        if payload is not None:
            shares, limit_price, problem = order_terms(payload)
            if problem:
                raise ValueError(f"{broker_order_id} cannot be adopted: {problem}")
        # Deliberately does NOT touch fills_observed: adopting says where the
        # order is, not what it filled, so the full commitment stands until
        # someone actually reads fill data.
        new_status = "submitted"
        adopted_id = order_id
        if order["broker_order_id"] not in (None, broker_order_id):
            # This row is an order Schwab replaced, and it may have filled in
            # part. It keeps its own row and full commitment.
            mark_order_terminal_unobserved(
                conn, order_id, "cancelled", "replaced; its fills were never read")
            new_status = "cancelled"
            adopted_id = create_order(
                conn, order["recommendation_id"], order["ticker"], order["side"],
                order["order_type"], shares, order["reference_price"], limit_price)
            conn.execute("UPDATE orders SET predecessor_order_id = ? WHERE id = ?",
                         (order_id, adopted_id))
        else:
            conn.execute(
                "UPDATE orders SET requested_shares = ?, limit_price = ? WHERE id = ?",
                (shares, limit_price, order_id))
        attach_broker_order_id(conn, adopted_id, broker_order_id)
        # The ambiguity is settled: we know WHICH order is ours, so its own
        # economics govern and the worst-case candidate reservation lapses.
        _clear_reservation_override(conn, order_id)
    elif resolution == "confirmed_absent":
        # The one zero-fill a human can vouch for. submit_failed is the existing
        # "definitively never landed" status, so capital releases through the
        # same rule as a broker refusal rather than a second special case.
        #
        # Not for an order that had a Schwab id: that one existed and may have
        # filled in part, so it stays counted against its day's limit.
        new_status = "cancelled" if order["broker_order_id"] else "submit_failed"
        _mark(conn, order_id, new_status,
              f"operator confirmed absent at broker: {evidence}")
        _clear_reservation_override(conn, order_id)
        # Nothing will ever complete it now, and `approved` blocks the stock.
        conn.execute(
            "UPDATE recommendations SET status = 'expired' "
            "WHERE id = ? AND status = 'approved'",
            (order["recommendation_id"],),
        )
    else:  # keep_blocked
        new_status = previous_status

    cur = conn.execute(
        """INSERT INTO order_resolution_events
               (order_id, resolution, actor, evidence, broker_order_id,
                previous_status, new_status)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (order_id, resolution, actor.strip(), evidence.strip(), broker_order_id,
         previous_status, new_status),
    )
    return cur.lastrowid


def get_resolution_events(conn, order_id: int) -> list[dict]:
    """Every operator decision about this order, oldest first."""
    rows = conn.execute(
        "SELECT * FROM order_resolution_events WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# --- Replacement chains ---

def _chain_broker_ids(conn, order_id: int, max_depth: int) -> list[str] | None:
    """Broker ids already in this order's chain, walking back to its root.

    Returns None if the chain is longer than max_depth. Both the visited set and
    the depth bound exist because a chain is broker-controlled data: a loop or a
    pathological length must not be walked forever.
    """
    seen: list[str] = []
    current = get_order(conn, order_id)
    depth = 0
    while current is not None:
        if depth > max_depth:
            return None
        if current["broker_order_id"]:
            seen.append(current["broker_order_id"])
        predecessor_id = current["predecessor_order_id"]
        current = get_order(conn, predecessor_id) if predecessor_id else None
        depth += 1
    return seen


def adopt_replacement(conn, order_id: int, payload: dict, max_depth: int = 10) -> int | None:
    """Follow a REPLACED order to its successor. Returns the successor row id.

    Returns None when the payload reports no replacement.

    On success the predecessor is closed at its ACTUAL fills, or with its full
    commitment kept if those cannot be trusted, and the successor is inserted
    with its OWN quantity and limit. Carrying the predecessor's numbers
    forward is the defect this exists to prevent: 5 shares at $100 replaced by 10
    at $150 would keep $500 reserved while $1,500 is actionable.

    Anything ambiguous — several successors, a missing id, absent economics, a
    changed symbol or side, a loop, an over-long chain — moves the predecessor to
    submit_unknown, which keeps its FULL commitment and asks for a human. We
    cannot say what is live at the broker, so we assume the worst.
    """
    order = get_order(conn, order_id)
    if order is None:
        raise ValueError(f"no order with id {order_id}")

    replacement, reason = extract_replacement(payload)
    if replacement is None and reason is None:
        return None

    def _unresolved(why: str) -> None:
        _mark(conn, order_id, "submit_unknown", f"replacement not adoptable: {why}")

    if replacement is None:
        _unresolved(reason)
        return None

    if not same_symbol(replacement.symbol, order["ticker"]) or replacement.side != order["side"]:
        _unresolved(
            f"successor is {replacement.side} {replacement.symbol}, "
            f"predecessor was {order['side']} {order['ticker']}"
        )
        return None

    chain = _chain_broker_ids(conn, order_id, max_depth)
    if chain is None:
        _unresolved(f"replacement chain deeper than {max_depth}")
        return None
    if replacement.successor_id in chain:
        _unresolved(f"successor {replacement.successor_id} already appears in this chain")
        return None
    held = conn.execute(
        "SELECT id FROM orders WHERE broker_order_id = ?", (replacement.successor_id,)
    ).fetchone()
    if held is not None:
        _unresolved(f"successor {replacement.successor_id} is already order #{held['id']}")
        return None

    # Predecessor first: its fills really happened and must survive the transition.
    unusable = untrustworthy_fill("cancelled", payload)
    if unusable:
        mark_order_terminal_unobserved(
            conn, order_id, "cancelled", f"replaced, fills unusable: {unusable}")
    else:
        filled_shares, filled_notional = extract_fills(payload)
        observe_fills(conn, order_id, filled_shares, filled_notional, "cancelled")

    successor_id = create_order(
        conn,
        recommendation_id=order["recommendation_id"],
        ticker=order["ticker"],
        side=replacement.side,
        order_type="limit" if replacement.limit_price is not None else "market",
        requested_shares=replacement.quantity,
        reference_price=replacement.limit_price or order["reference_price"],
        limit_price=replacement.limit_price,
    )
    conn.execute(
        """UPDATE orders
              SET status = 'submitted', broker_order_id = ?, predecessor_order_id = ?,
                  updated_at = datetime('now')
            WHERE id = ?""",
        (replacement.successor_id, order_id, successor_id),
    )
    return successor_id


# --- Worst-case reservation for ambiguous submissions ---

def record_candidate_observation(conn, order_id: int, candidates: list[dict]) -> float:
    """Persist the broker orders that might be this one, and reserve for all of them.

    Returns the resulting reservation.

    `/resolve` is report-only, so nothing here changes the order's status — but
    the RESERVATION has to be durable. Candidates leave the working-order
    endpoint once they fill or cancel, and a later observation finding none of
    them is not evidence that none were ours. So the override only ever rises
    while the order is unresolved; only a human resolution clears it.

    Floored at the order's own commitment: our order may be precisely the one
    the endpoint did not return.
    """
    order = get_order(conn, order_id)
    if order is None:
        raise ValueError(f"no order with id {order_id}")
    if order["status"] not in UNRESOLVED_ORDER_STATUSES:
        raise ValueError(
            f"order {order_id} is {order['status']!r}, not unresolved; "
            "candidate reservation applies only to an ambiguous submission"
        )

    total = 0.0
    for candidate in candidates:
        quantity = float(candidate.get("quantity") or 0.0)
        price = candidate.get("limit_price")
        notional = quantity * float(price if price is not None else order["reference_price"])
        total += notional
        conn.execute(
            """INSERT INTO order_candidates
                   (order_id, broker_order_id, symbol, side, quantity, limit_price, notional)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (order_id, candidate.get("broker_order_id"), candidate.get("symbol"),
             candidate.get("side"), quantity, price, notional),
        )

    own = order_commitment({**dict(order), "reserved_notional_override": None})
    reservation = max(total, own, float(order["reserved_notional_override"] or 0.0))
    conn.execute(
        "UPDATE orders SET reserved_notional_override = ?, updated_at = datetime('now') "
        "WHERE id = ?",
        (reservation, order_id),
    )
    return reservation


def get_candidate_observations(conn, order_id: int) -> list[dict]:
    """Every candidate ever observed for this order, oldest first."""
    rows = conn.execute(
        "SELECT * FROM order_candidates WHERE order_id = ? ORDER BY id", (order_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def _clear_reservation_override(conn, order_id: int) -> None:
    conn.execute(
        "UPDATE orders SET reserved_notional_override = NULL WHERE id = ?", (order_id,)
    )


# ---------------------------------------------------------------------------
# Ops-alert outbox. Like the order CRUD above, these take a CONNECTION rather
# than a db_path, so an alert can be enqueued inside the same transaction as
# the state change that warranted it.
# ---------------------------------------------------------------------------

def enqueue_ops_alert(conn, message: str) -> int:
    """Persist an ops alert as undelivered and return its id.

    Called BEFORE the delivery attempt. The ordering is the entire safety
    property: a send that fails after this insert leaves a durable row behind,
    whereas the reverse order loses the alert with nothing to show for it.
    """
    cur = conn.execute("INSERT INTO ops_alerts (message) VALUES (?)", (message,))
    return cur.lastrowid


def mark_ops_alert_delivered(conn, alert_id: int) -> None:
    """Record that delivery demonstrably succeeded."""
    conn.execute(
        "UPDATE ops_alerts SET delivered_at = datetime('now') WHERE id = ?",
        (alert_id,),
    )


def record_ops_alert_failure(conn, alert_id: int, error: str) -> None:
    """Count a failed delivery attempt WITHOUT consuming the alert.

    `delivered_at` stays NULL on purpose, so the drain picks the alert up
    again. attempts/last_error exist to make a persistently failing alert
    visible to an operator rather than silently retried forever.
    """
    conn.execute(
        "UPDATE ops_alerts SET attempts = attempts + 1, last_error = ? WHERE id = ?",
        (error, alert_id),
    )


def get_ops_alert(conn, alert_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM ops_alerts WHERE id = ?", (alert_id,)
    ).fetchone()
    return dict(row) if row else None


def get_undelivered_ops_alerts(conn, limit: int = 20) -> list[dict]:
    """Alerts still awaiting delivery, oldest first.

    Oldest-first because ops alerts read as a narrative — replaying a backlog
    out of order misleads whoever is trying to reconstruct what happened. The
    limit bounds a single drain pass so a long outage cannot dump an unbounded
    backlog into one burst of Discord calls.
    """
    rows = conn.execute(
        "SELECT * FROM ops_alerts WHERE delivered_at IS NULL ORDER BY id LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def record_shadow_observation(db_path: str, obs) -> int:
    """Insert one shadow observation and return its id.

    Takes the dataclass rather than 20 positional arguments so a new column is
    one edit here and one in the dataclass, not a signature change rippling
    through every call site.
    """
    with get_cursor(db_path) as conn:
        cursor = conn.execute(
            """INSERT INTO shadow_observations
                   (session_date, observed_at, ticker, scan_kind, stage_reached,
                    outcome, reject_reason, fundamentals_json, technicals_json,
                    headlines_json, macro_json, analyst_provider, analyst_model,
                    analyst_signal, analyst_confidence, analyst_prompt_sha256,
                    analyst_raw_response, cache_hit, recommendation_id,
                    reference_price, reference_price_source, gate_config_json,
                    technical_verdict, analyst_prompt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (obs.session_date, obs.observed_at, obs.ticker, obs.scan_kind,
             obs.stage_reached, obs.outcome, obs.reject_reason,
             obs.fundamentals_json, obs.technicals_json, obs.headlines_json,
             obs.macro_json, obs.analyst_provider, obs.analyst_model,
             obs.analyst_signal, obs.analyst_confidence,
             obs.analyst_prompt_sha256, obs.analyst_raw_response,
             obs.cache_hit, obs.recommendation_id, obs.reference_price,
             obs.reference_price_source, obs.gate_config_json,
             obs.technical_verdict, obs.analyst_prompt),
        )
        return cursor.lastrowid


def set_shadow_human_action(db_path: str, recommendation_id: int,
                            action: str, at: str) -> None:
    """Attach the human's click to the observation that produced it."""
    with get_cursor(db_path) as conn:
        conn.execute(
            """UPDATE shadow_observations
                  SET human_action = ?, human_action_at = ?
                WHERE recommendation_id = ?""",
            (action, at, recommendation_id),
        )


def pending_shadow_marks(db_path: str, horizon: str,
                         cutoff_session_date: str, limit: int | None = None) -> list:
    """Observations whose `horizon` has matured and is not yet recorded.

    The cutoff is passed in rather than computed here so the caller owns the
    clock, matching every other time-dependent query in this module.

    `reference_price > 0` rather than `IS NOT NULL`: a zero or negative entry
    price makes an observation ELIGIBLE while guaranteeing `compute_return`
    returns None, so it would spend a fetch per horizon and leave four
    permanently unusable marks. The predicate is the eligibility invariant, so
    it belongs here rather than only in whatever wrote the price. (SQL
    comparison with NULL is NULL, so this still excludes unpriced rows.)

    ORDER BY + LIMIT exist because the caller runs BEFORE the universe is built
    on a market-timed scan. Ordering is oldest-first so a backlog drains in a
    deterministic, fair order rather than whatever the planner returns, and the
    limit lets the caller bound a catch-up run. Rows not returned stay due, so
    truncation costs a delay, never a mark.
    """
    with get_cursor(db_path) as conn:
        return conn.execute(
            """SELECT o.id, o.ticker, o.session_date, o.reference_price
                 FROM shadow_observations o
                WHERE o.session_date <= ?
                  AND o.reference_price > 0
                  AND NOT EXISTS (SELECT 1 FROM shadow_outcomes s
                                   WHERE s.observation_id = o.id
                                     AND s.horizon = ?)
                ORDER BY o.session_date, o.id
                LIMIT ?""",
            (cutoff_session_date, horizon, -1 if limit is None else limit),
        ).fetchall()


def record_shadow_outcome(db_path: str, observation_id: int, horizon: str,
                          as_of: str, mark, benchmark) -> None:
    """Write one forward mark. Idempotent per (observation, horizon).

    Takes the `research.outcomes.Mark` objects whole rather than loose floats,
    so a `return_pct` cannot be stored beside factors that disagree with it --
    two numbers on different bases is the defect this column set exists to
    close, and passing them separately would leave the door open.

    `benchmark` may be None: a SPY outage costs the benchmark columns, not the
    stock's mark, which is a real observation either way.

    INSERT OR IGNORE rather than UPSERT: a mark is a statement about a close
    that has already happened, so the first write is as good as any later one,
    and re-running a scan must not rewrite history.
    """
    with get_cursor(db_path) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO shadow_outcomes
                   (observation_id, horizon, as_of, price, return_pct,
                    benchmark_price, benchmark_return_pct,
                    adjusted_entry_price, split_factor, dividend_factor)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (observation_id, horizon, as_of, mark.exit_close, mark.return_pct,
             benchmark.exit_close if benchmark else None,
             benchmark.return_pct if benchmark else None,
             mark.adjusted_entry_price, mark.split_factor, mark.dividend_factor),
        )


# ── Paper comparison ─────────────────────────────────────────────────────────
# Each takes a connection, so one pair's changes can share a transaction.

def get_stock_posts(conn, since: str) -> list:
    """Every stock recommendation posted from `since`, in date order."""
    return conn.execute(
        """SELECT id, ticker, session_date, reference_price
             FROM shadow_observations
            WHERE scan_kind = 'stock' AND outcome = 'recommended'
              AND session_date >= ?
            ORDER BY session_date, id""", (since,)).fetchall()


def start_paper_pair(conn, observation_id: int, ticker: str, purchase_date: str,
                     purchase_price: float, stop_pct: float) -> bool:
    """False, and no change, if the post was used or the stock has an open pair."""
    return conn.execute(
        """INSERT OR IGNORE INTO paper_pairs
               (observation_id, ticker, purchase_date, purchase_price, stop_pct)
           VALUES (?,?,?,?,?)""",
        (observation_id, ticker, purchase_date, purchase_price, stop_pct)).rowcount == 1


def get_paper_pairs(conn, status: str | None = None) -> list:
    """Pairs with their last saved session, longest since the last attempt first."""
    return conn.execute(
        """SELECT p.*, (SELECT MAX(session_date) FROM paper_prices
                         WHERE pair_id = p.id) AS last_session
             FROM paper_pairs p
            WHERE ? IS NULL OR p.status = ?
            ORDER BY p.last_attempted_at IS NOT NULL, p.last_attempted_at, p.id""",
        (status, status)).fetchall()


def mark_paper_attempt(conn, pair_id: int, instant: datetime | None = None) -> None:
    conn.execute("UPDATE paper_pairs SET last_attempted_at = ? WHERE id = ?",
                 (_utc_text(instant), pair_id))


def get_paper_prices(conn, pair_id: int) -> list:
    return conn.execute(
        """SELECT session_date, open, close, dividend, split_multiplier
             FROM paper_prices WHERE pair_id = ? ORDER BY session_date""",
        (pair_id,)).fetchall()


def save_paper_update(conn, pair_id: int, rows, price_problem: str | None,
                      ended: bool, instant: datetime | None = None) -> None:
    """Everything one download changes for one pair. A saved price never changes."""
    conn.executemany(
        """INSERT OR IGNORE INTO paper_prices
               (pair_id, session_date, open, close, dividend, split_multiplier, saved_at)
           VALUES (?,?,?,?,?,?,?)""",
        [(pair_id, r.session.isoformat(), r.open, r.close, r.dividend,
          r.split_multiplier, _utc_text(instant)) for r in rows])
    conn.execute(
        """UPDATE paper_pairs SET price_problem = ?,
                  status = CASE WHEN ? THEN 'ended' ELSE status END
            WHERE id = ?""", (price_problem, ended, pair_id))


def _utc_text(instant: datetime | None) -> str:
    return as_utc(instant).strftime("%Y-%m-%d %H:%M:%S")
