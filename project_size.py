"""Daily report of how much disk space the project folder uses.

Posted to Discord by the first scan of each session. No network and no database:
the last report is remembered in a small JSON file, which supplies both the
once-a-session rule and the change since last time.
"""
import datetime
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).parent
STATE_PATH = ROOT / "project_size.json"

_LABELS = {
    ".venv": "Python packages",
    "backups": "Database backups",
    "snapshots": "Stock snapshots",
    ".git": "Git history",
    ".worktrees": "Git worktrees",
    "logs": "Logs",
}
_OTHER = "Everything else"


@dataclass(frozen=True)
class SizeReport:
    session: datetime.date
    total: int
    message: str


def _tree_size(path) -> int:
    """Total file bytes under `path`. Links are not followed; unreadable entries are skipped."""
    total = 0
    pending = [path]
    while pending:
        try:
            entries = os.scandir(pending.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue  # deleted or locked while we were looking
    return total


def measure(root: Path) -> dict[str, int]:
    """Bytes used per labelled part of the project folder."""
    sizes: dict[str, int] = {}
    with os.scandir(root) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    label, size = _LABELS.get(entry.name, _OTHER), _tree_size(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    # The WAL sidecars hold committed rows, so they are the database too.
                    is_db = entry.name.endswith((".db", ".db-wal", ".db-shm"))
                    label = "Database" if is_db else _OTHER
                    size = entry.stat(follow_symlinks=False).st_size
                else:
                    continue
            except OSError:
                continue
            sizes[label] = sizes.get(label, 0) + size
    return sizes


def _human(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"


def _last_report(state_path: Path) -> tuple[datetime.date, int] | None:
    """(session, total) of the last report, or None if there is none we can read."""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return datetime.date.fromisoformat(data["session"]), int(data["total"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def daily_size_report(session: datetime.date, root: Path = ROOT,
                      state_path: Path = STATE_PATH) -> SizeReport | None:
    """The report for `session`, or None if it was already posted."""
    last = _last_report(state_path)
    if last is not None and last[0] == session:
        return None
    sizes = measure(root)
    total = sum(sizes.values())
    headline = f"Project size: **{_human(total)}**"
    if last is not None:
        change = total - last[1]
        headline += f" ({'-' if change < 0 else '+'}{_human(abs(change))} since {last[0]})"
    parts = sorted(sizes.items(), key=lambda item: item[1], reverse=True)
    lines = [headline, *(f"- {label}: {_human(size)}" for label, size in parts)]
    lines.append(f"Free disk space: {_human(shutil.disk_usage(root).free)}")
    return SizeReport(session, total, "\n".join(lines))


def mark_reported(report: SizeReport, state_path: Path = STATE_PATH) -> None:
    """Remember a report that was delivered, so the session is not reported twice."""
    state_path.write_text(
        json.dumps({"session": report.session.isoformat(), "total": report.total}),
        encoding="utf-8",
    )
