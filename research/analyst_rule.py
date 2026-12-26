"""The analyst rule: does the analyst's BUY beat what it would have stopped?

Scores `docs/superpowers/specs/2026-12-26-analyst-no-veto-preregistration.md`.
Stocks are posted whatever the analyst says; its veto comes back only if this
fires. ONE look, at `WEEKS_NEEDED` weekly observations: until then `evaluate`
reports progress and withholds the spread, because looking early and often is
what the registration rules out.

Pure, apart from the two functions at the foot that read the database.
"""
from __future__ import annotations

import json
import logging
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

logger = logging.getLogger(__name__)

# --- Frozen by the registration. Changing any of these is a NEW registration. ---
WEEKS_NEEDED = 16
MIN_SESSIONS_PER_WEEK = 3
MIN_SPREAD_PP = 1.0
T_CRIT_90_DF15 = 1.753          # two-sided 90%, 16 weeks
FROZEN_GATES = {"max_forward_pe": 35.0, "max_rsi": 70.0,
                "min_dividend_yield": 0.0, "min_earnings_growth": 0.05}
FROZEN_MODELS = frozenset({
    ("gemini", "gemini-3.1-flash-lite"),
    ("gemini", "gemini-3.7-flash"),
    ("deepseek", "deepseek-flash"),
})

# A mark is due 7 days after its session. One still missing this long after the
# week ended will not come (its price cannot be read), and must not hold up the
# look for ever.
_MARK_PATIENCE = timedelta(days=21)

ALERT_PREFIX = "Analyst rule:"


@dataclass
class Result:
    start: str | None                       # first counted session
    weeks: list = field(default_factory=list)       # [(iso week, spread, sessions)]
    excluded: Counter = field(default_factory=Counter)
    # Everything below is None until the look is due.
    mean: float | None = None
    interval: tuple | None = None
    fires: bool | None = None
    arms: dict | None = None                # "A"/"B" -> n, names, median, q1, q3
    without_largest_week: float | None = None
    by_name: list | None = None             # [(ticker, arm, n, mean excess)]

    @property
    def due(self) -> bool:
        return self.fires is not None


def _exclusion(row) -> str | None:
    """Why this row belongs to neither arm, or None if it counts."""
    if row["analyst_signal"] is None:
        return "no analyst verdict"
    if row["analyst_signal"] not in ("BUY", "HOLD", "SKIP"):
        return "signal outside BUY/HOLD/SKIP"
    # A hit was not always labelled: rows before 2026-12-28 carry cache_hit=0
    # and are recognisable only by having no provider.
    if row["cache_hit"] or row["analyst_provider"] is None:
        return "cache hit"
    if (row["analyst_provider"], row["analyst_model"]) not in FROZEN_MODELS:
        return "model outside the registered chain"
    try:
        gates = json.loads(row["gate_config_json"] or "null")
    except ValueError:
        gates = None
    if gates != FROZEN_GATES:
        return "gate settings differ"
    if not row["has_prompt"]:
        return "no stored prompt"
    return None


def _week(session: str) -> tuple:
    return tuple(date.fromisoformat(session).isocalendar()[:2])


def _week_end(week: tuple) -> date:
    return date.fromisocalendar(week[0], week[1], 7)


def evaluate(rows, today: date, start: str | None) -> Result:
    """Apply the rule to stock candidates that passed the technical gate.

    `rows` need: session_date, ticker, analyst_signal, analyst_provider,
    analyst_model, cache_hit, gate_config_json, has_prompt, marked (an outcome row exists or
    never can), return_pct, benchmark_return_pct.

    Weeks are taken in order and the walk STOPS at the first unfinished one, so
    which weeks make up the sixteen never depends on when this runs.
    """
    result = Result(start=start)
    by_week: dict = defaultdict(list)
    for row in rows:
        by_week[_week(row["session_date"])].append(row)

    counted = []
    for week in sorted(by_week):
        if len(result.weeks) == WEEKS_NEEDED:
            break
        end = _week_end(week)
        candidates, excluded, seen = [], Counter(), set()
        for row in by_week[week]:
            reason = _exclusion(row)
            key = (row["session_date"], row["ticker"])
            if reason is None and key in seen:
                # A second scan that day. One stock, one vote: the first verdict.
                reason = "repeat of a stock that session"
            if reason:
                excluded[reason] += 1
            else:
                candidates.append(row)
                seen.add(key)
        waiting = any(not r["marked"] for r in candidates)
        if today <= end or (waiting and today <= end + _MARK_PATIENCE):
            break

        sessions: dict = defaultdict(lambda: {"A": [], "B": []})
        week_rows = []
        for row in candidates:
            if row["return_pct"] is None or row["benchmark_return_pct"] is None:
                excluded["no usable mark"] += 1
                continue
            arm = "A" if row["analyst_signal"] == "BUY" else "B"
            excess = row["return_pct"] - row["benchmark_return_pct"]
            sessions[row["session_date"]][arm].append(excess)
            week_rows.append((row["session_date"], row["ticker"], arm, excess))
        spreads = [statistics.fmean(s["A"]) - statistics.fmean(s["B"])
                   for s in sessions.values() if s["A"] and s["B"]]
        excluded["sessions with an empty arm"] += len(sessions) - len(spreads)
        result.excluded += excluded
        if len(spreads) < MIN_SESSIONS_PER_WEEK:
            result.excluded["weeks with too few sessions"] += 1
            continue
        result.weeks.append((week, statistics.fmean(spreads), len(spreads)))
        # Only what the spread was computed from.
        counted += [(t, a, e) for d, t, a, e in week_rows
                    if sessions[d]["A"] and sessions[d]["B"]]

    if len(result.weeks) < WEEKS_NEEDED:
        return result

    values = [w[1] for w in result.weeks]
    result.mean = statistics.fmean(values)
    half = T_CRIT_90_DF15 * statistics.stdev(values) / WEEKS_NEEDED ** 0.5
    result.interval = (result.mean - half, result.mean + half)
    result.fires = result.mean >= MIN_SPREAD_PP and result.interval[0] > 0
    largest = max(values, key=abs)
    result.without_largest_week = (sum(values) - largest) / (len(values) - 1)
    result.arms = {}
    names: dict = defaultdict(list)
    for arm in ("A", "B"):
        got = [(t, e) for t, a, e in counted if a == arm]
        q1, median, q3 = statistics.quantiles([e for _, e in got], n=4)
        result.arms[arm] = {"n": len(got), "names": len({t for t, _ in got}),
                            "median": median, "q1": q1, "q3": q3}
    for ticker, arm, excess in counted:
        names[(ticker, arm)].append(excess)
    result.by_name = sorted(
        ((t, a, len(v), statistics.fmean(v)) for (t, a), v in names.items()),
        key=lambda r: (-r[2], r[0], r[1]))
    return result


def verdict_line(result: Result) -> str:
    """One line for the operator. Only meaningful once `result.due`."""
    low, high = result.interval
    action = ("FIRES: the analyst's veto should come back (ANALYST_STOCK_VETO=true)"
              if result.fires else "does not fire: the veto stays off")
    return (f"{ALERT_PREFIX} {WEEKS_NEEDED} weeks are complete. BUY minus stopped "
            f"{result.mean:+.2f}pp, 90% {low:+.2f} to {high:+.2f} -- {action}. "
            "Full report: scripts/analyst_rule_report.py")


# --- database ---

def load(db_path: str) -> tuple:
    """(first counted session, rows). The start is ASKED OF THE ROWS: the first
    stock session whose prompt text was stored, which is the first one run by
    the code this registration describes. (None, []) before that."""
    from database.models import get_cursor
    with get_cursor(db_path) as conn:
        start = conn.execute(
            "SELECT MIN(session_date) FROM shadow_observations"
            " WHERE scan_kind = 'stock' AND analyst_prompt IS NOT NULL"
        ).fetchone()[0]
        if start is None:
            return None, []
        rows = conn.execute(
            """SELECT o.session_date, o.ticker, o.analyst_signal, o.analyst_provider,
                      o.analyst_model, o.cache_hit, o.gate_config_json,
                      o.analyst_prompt IS NOT NULL AS has_prompt,
                      (m.id IS NOT NULL OR o.reference_price IS NULL
                       OR o.reference_price <= 0) AS marked,
                      m.return_pct, m.benchmark_return_pct
                 FROM shadow_observations o
                 LEFT JOIN shadow_outcomes m
                        ON m.observation_id = o.id AND m.horizon = '1w'
                WHERE o.scan_kind = 'stock' AND o.technical_verdict = 'passed'
                  AND o.session_date >= ?
                ORDER BY o.id""",
            (start,),
        ).fetchall()
    return start, rows


def announced(db_path: str) -> str | None:
    """The verdict as first announced. THAT is the one look.

    Missing marks go on being retried for ever, so one recovered after the
    deadline could change a later calculation. It must not change the verdict.
    """
    from database.models import get_cursor
    with get_cursor(db_path) as conn:
        row = conn.execute(
            "SELECT message FROM ops_alerts WHERE message LIKE ? ORDER BY id LIMIT 1",
            (ALERT_PREFIX + "%",),
        ).fetchone()
    return row[0] if row else None


def due_alert(db_path: str, today: date) -> str | None:
    """The alert to post, or None. Repeats weekly: the first rule's checkpoint
    passed unnoticed for weeks because nothing announced it."""
    from database.models import get_cursor
    message = announced(db_path)
    if message is None:
        start, rows = load(db_path)
        result = evaluate(rows, today, start)
        return verdict_line(result) if result.due else None
    with get_cursor(db_path) as conn:
        recent = conn.execute(
            "SELECT 1 FROM ops_alerts WHERE message LIKE ?"
            " AND created_at >= datetime('now', '-6 days') LIMIT 1",
            (ALERT_PREFIX + "%",),
        ).fetchone()
    return None if recent else message
