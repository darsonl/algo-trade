"""Create, correct or close one stored position by hand.

For what the bot cannot put right itself: a stock split, a sale made in the
Schwab app, or an order whose fills could not be read. Reconciliation reports
such differences and changes nothing. This is the tool it asks you to use.

Shows the change by default; --apply writes it:

    .venv/Scripts/python.exe scripts/correct_position.py correct AAPL \\
        --shares 50 --avg-cost 20 --reason "5-for-1 split" --apply

    .venv/Scripts/python.exe scripts/correct_position.py create AAPL \\
        --shares 10 --avg-cost 100 --purchase-date 2027-01-04 \\
        --asset-type stock --reason "bought in the Schwab app"

    .venv/Scripts/python.exe scripts/correct_position.py close AAPL \\
        --reason "sold in the Schwab app"

It sends no order and records no trade, so a sale it corrects for does not
appear in /stats. The preview runs the real change and undoes it, so what it
shows is what --apply does.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config  # noqa: E402
from database.models import immediate_transaction  # noqa: E402
from database.queries import correct_position_tx  # noqa: E402

VALUES = ("shares", "avg_cost", "purchase_date", "asset_type", "basis_date")
NEEDED_COLUMNS = {"stop_silenced", "asset_type", "basis_date"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_date(text: str) -> str:
    return date.fromisoformat(text).isoformat()


def _parser() -> argparse.ArgumentParser:
    # No abbreviations: argparse would accept `--a` as --apply, and writing has
    # to be asked for in full.
    ap = argparse.ArgumentParser(
        description="Create, correct or close one stored position.", allow_abbrev=False)
    commands = ap.add_subparsers(dest="action", required=True)
    for action in ("create", "correct", "close"):
        cmd = commands.add_parser(action, allow_abbrev=False)
        cmd.add_argument("ticker")
        cmd.add_argument("--reason", required=True, help="kept in the ops alert")
        cmd.add_argument("--db", default=None, help="database (default: the configured one)")
        cmd.add_argument("--apply", action="store_true",
                         help="write the change (default: preview only)")
        if action == "close":
            continue
        required = action == "create"
        cmd.add_argument("--shares", type=float, required=required)
        cmd.add_argument("--avg-cost", type=float, required=required, help="USD per share")
        cmd.add_argument("--purchase-date", type=_iso_date, required=required, help="YYYY-MM-DD")
        cmd.add_argument("--asset-type", choices=("stock", "etf"), required=required)
        cmd.add_argument("--basis-date", type=_iso_date,
                         help="the day shares and cost were last right (default: today)")
    return ap


def _has_new_columns(db_path: str) -> bool:
    """Checked, not created: altering the schema is `initialize_db`'s job."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return NEEDED_COLUMNS <= {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    finally:
        conn.close()


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    ticker = args.ticker.strip().upper()
    db_path = args.db or Config().db_path

    if not Path(db_path).exists():
        print(f"No database at {db_path}.")
        return 1
    if not _has_new_columns(db_path):
        print(f"The database at {db_path} is older than this tool. Start the bot once")
        print("so that it adds the new columns, then run this again.")
        return 1

    values = {name: getattr(args, name, None) for name in VALUES}
    try:
        with immediate_transaction(db_path) as conn:
            result = correct_position_tx(
                conn, args.action, ticker, values, args.reason, _now())
            if not args.apply:
                conn.rollback()
    except ValueError as exc:
        print(f"Refused: {exc}.")
        return 1
    except sqlite3.OperationalError as exc:
        print(f"The database is busy or cannot be written ({exc}). Nothing changed; try again.")
        return 1

    print(f"{args.action} {ticker}")
    if result.new is None:
        print(f"  {'status':14} open -> closed")
    else:
        old = result.old or {}
        for name in VALUES:
            before, after = old.get(name), result.new[name]
            if before != after:
                print(f"  {name:14} {'-' if before is None else before} -> {after}")
    if result.alert_withdrawn:
        print("  Its unanswered sell alert is withdrawn. The old buttons stay visible")
        print("  in Discord, but a click on them is refused.")
    print("\nWritten." if args.apply else "\nPREVIEW ONLY. Nothing changed; add --apply to write it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
