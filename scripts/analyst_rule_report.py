"""Score the analyst rule, or say how far along it is. Read-only.

    .venv/Scripts/python.exe scripts/analyst_rule_report.py [--db PATH]

Before the 16th week it prints progress only. The spread is withheld on purpose:
specs/2026-12-26-analyst-no-veto-preregistration.md allows one look.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config  # noqa: E402
from market_time import market_session_date  # noqa: E402
from research import analyst_rule  # noqa: E402


def render(result, announced=None) -> list[str]:
    if result.start is None:
        return ["No counted session yet: no stock row carries a stored prompt."]
    out = ["Measures the analyst's BUY/not-BUY decision among stocks that passed both",
           "gates, at one week, versus SPY; NOT the profitability of the strategy.", "",
           f"first counted session: {result.start}",
           f"weekly observations:   {len(result.weeks)} of {analyst_rule.WEEKS_NEEDED}"]
    out += [f"  excluded, {why}: {n}" for why, n in sorted(result.excluded.items())]
    if not result.due:
        return out + ["", "Not due yet; the spread is withheld until it is."]
    out += [""]
    if announced and announced != analyst_rule.verdict_line(result):
        out += ["THE VERDICT, as announced:", f"  {announced}",
                "Marks recovered since then give the figures below; they do not change it.", ""]
    out += [analyst_rule.verdict_line(result), "", "weekly spread, BUY minus stopped (pp):"]
    out += [f"  {y}-W{w:02d}  {spread:+6.2f}  ({n} sessions)"
            for (y, w), spread, n in result.weeks]
    out += [f"without the largest week: {result.without_largest_week:+.2f}pp", ""]
    for arm, label in (("A", "BUY"), ("B", "stopped")):
        a = result.arms[arm]
        out.append(f"{label:8} n={a['n']} names={a['names']} median {a['median']:+.2f}"
                   f"  IQR {a['q1']:+.2f} to {a['q3']:+.2f}")
    out += ["", "by name (cannot change the verdict):"]
    out += [f"  {t:6} {'BUY' if a == 'A' else 'stopped':8} n={n:3}  {mean:+6.2f}"
            for t, a, n, mean in result.by_name]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Score the analyst rule.")
    ap.add_argument("--db", default=None)
    db = ap.parse_args(argv).db or Config().db_path
    if not Path(db).exists():
        print(f"No database at {db}.")
        return 1
    try:
        start, rows = analyst_rule.load(db)
        announced = analyst_rule.announced(db)
    except sqlite3.OperationalError as exc:
        print(f"This database predates the rule ({exc}). It is migrated at the next bot start.")
        return 1
    print("\n".join(render(analyst_rule.evaluate(rows, market_session_date(), start), announced)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
