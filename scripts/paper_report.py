"""What the trailing stop would have saved or cost, on paper. Read-only.

    .venv/Scripts/python.exe scripts/paper_report.py [--since YYYY-MM-DD] [--db PATH]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config  # noqa: E402
from market_time import market_session_date  # noqa: E402
from research.paper_pairs import (  # noqa: E402
    PairView, load, summarise, summary_lines)


def pair_line(p: PairView) -> str:
    line = f"{p.ticker:6} {p.purchase_date}  ${p.purchase_price:9.2f}  "
    line += "ended " if p.ended else "open  "
    if p.replay is None:
        return line + " no saved price"
    r = p.replay
    line += f" with {r.return_with:+7.1f}%  without {r.return_without:+7.1f}%"
    if r.sold_on:
        line += f"  sold {r.sold_on} at ${r.sale_price:.2f}"
    return line + (f"  PRICE PROBLEM: {p.price_problem}" if p.price_problem else "")


def render(pairs, skipped, today: date) -> list[str]:
    out = summary_lines(summarise(pairs, skipped, today))
    out += ["", "Every pair:", *("  " + pair_line(p) for p in pairs)]
    if skipped:
        out += ["", "Posts not followed:",
                *(f"  {day} {ticker:6} {why}" for day, ticker, why in skipped)]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Report the paper comparison.")
    ap.add_argument("--since", type=lambda s: date.fromisoformat(s).isoformat(),
                    help="count posts from this date (default: PAPER_START_DATE)")
    ap.add_argument("--db", default=None)
    args = ap.parse_args(argv)
    config = Config()
    db = args.db or config.db_path
    if not Path(db).exists():
        print(f"No database at {db}.")
        return 1
    since = args.since or config.paper_start_date
    try:
        # With paper off and no --since, pairs are shown and posts are not counted.
        pairs, skipped = load(db, since or "9999-12-31")
    except sqlite3.OperationalError as exc:
        print(f"This database has no paper tables yet ({exc}). The next bot start adds them.")
        return 1
    if not pairs and not skipped:
        print("No stock post to report."
              + ("" if since else " Paper is off: PAPER_START_DATE is empty."))
        return 0
    print("\n".join(render(pairs, skipped, market_session_date())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
