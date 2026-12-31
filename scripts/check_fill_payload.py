"""Show how the bot would read one real Schwab order. Sends and stores nothing.

The rules that record a position from an order's fills were written from
Schwab's documentation. Run this on a finished buy and a finished sale, compare
every line with the Schwab app, and only then switch to live mode.

    .venv/Scripts/python.exe scripts/check_fill_payload.py <schwab order id>

It does not print the account number or Schwab's raw reply.
"""
import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from config import Config  # noqa: E402
from market_time import market_session_date  # noqa: E402
from schwab_client.auth import SchwabLoginRequired  # noqa: E402
from schwab_client.order_payload import (  # noqa: E402
    extract_fill_time,
    extract_fills,
    has_status,
    map_broker_status,
    untrustworthy_fill,
)
from schwab_client.orders import fetch_order  # noqa: E402


def describe(payload: dict) -> str:
    """The lines to compare with the Schwab app."""
    update = map_broker_status(payload)
    replaced = payload.get("status") == "REPLACED"
    finished = update.terminal or replaced
    problem = untrustworthy_fill(update.status if update.terminal else "cancelled", payload)
    try:
        shares, notional = extract_fills(payload)
        filled = f"{shares:g}"
        average = f"${notional / shares:.4f}" if shares > 0 and notional > 0 else "none"
    except (TypeError, ValueError, OverflowError):
        filled = average = "unreadable"
    filled_at = extract_fill_time(payload)

    lines = [
        f"Status:         {payload.get('status')}",
        f"Filled shares:  {filled}",
        f"Average price:  {average}",
    ]
    if filled_at is not None:
        lines.append(f"First fill:     {filled_at:%Y-%m-%d %H:%M:%S} UTC "
                     f"(purchase date {market_session_date(filled_at)})")
    else:
        lines.append("First fill:     not found; the bot would use its fallback dates")

    if not finished:
        lines.append("Trusted:        not judged, because the order is still open")
        return "\n".join(lines)
    lines.append(f"Trusted:        {'no: ' + problem + '. The bot would record nothing and alert you' if problem else 'yes'}")
    if replaced:
        lines.append(f"Replaced by:    {update.successor_id or 'not identified: ' + update.reason}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Show how the bot reads one Schwab order.")
    parser.add_argument("order_id", help="the order id shown by Schwab")
    order_id = parser.parse_args(argv).order_id

    try:
        payload = fetch_order(Config(), order_id)
    except SchwabLoginRequired as exc:
        print(f"Not logged in to Schwab: {exc}")
        return 1
    except Exception as exc:
        # Not the message: an HTTP error quotes the URL, which names the account.
        print(f"Could not read order {order_id} ({type(exc).__name__}).")
        return 1
    if not has_status(payload):
        print("Schwab's reply has no status. The bot would leave this order open and report it.")
        return 1
    print(describe(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
