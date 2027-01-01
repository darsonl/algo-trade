"""Rows written straight into the ledger, for tests that start from one.

Production records positions and trades only through `record_buy_tx`,
`record_sale_tx` and `correct_position_tx`, which also write everything around
them. A test that needs just "a stock is held" uses these.
"""
from database import queries
from database.models import get_cursor
from market_time import market_session_date


def create_position(db_path, ticker, shares, avg_cost_usd, instant=None) -> int:
    """An open position bought in the session of `instant`, with no trade."""
    with get_cursor(db_path) as conn:
        return queries._open_position_tx(
            conn, ticker=ticker, shares=shares, avg_cost=avg_cost_usd,
            purchase_date=market_session_date(instant).isoformat())


def close_position(db_path, ticker) -> None:
    with get_cursor(db_path) as conn:
        queries._close_position_tx(conn, ticker)


def create_trade(db_path, recommendation_id, ticker, shares, price, order_id,
                 side="buy", cost_basis=None) -> int:
    with get_cursor(db_path) as conn:
        return queries._insert_trade_tx(
            conn, recommendation_id=recommendation_id, ticker=ticker, shares=shares,
            price=price, order_id=order_id, side=side, cost_basis=cost_basis)
