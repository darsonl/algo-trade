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


def _entries(path, unreadable: list[str]) -> list[os.DirEntry]:
    """Files and real folders directly inside `path`.

    Links are left out, junctions included: `is_dir(follow_symlinks=False)` is
    True for a junction, which could lead out of the project or back into it.
    `is_junction` needs Python 3.12, which the bot runs on.
    """
    try:
        with os.scandir(path) as found:
            return [e for e in found
                    if not e.is_symlink() and not getattr(e, "is_junction", bool)()]
    except FileNotFoundError:
        return []  # deleted while we were looking
    except OSError:
        unreadable.append(str(path))
        return []


def _entry_size(entry: os.DirEntry, unreadable: list[str]) -> int:
    """Bytes in a file, or in every file below a folder."""
    total = 0
    pending = [entry]
    while pending:
        current = pending.pop()
        try:
            if current.is_dir(follow_symlinks=False):
                pending.extend(_entries(current.path, unreadable))
            else:
                total += current.stat(follow_symlinks=False).st_size
        except FileNotFoundError:
            continue
        except OSError:
            unreadable.append(current.path)
    return total


def _label(entry: os.DirEntry) -> str:
    # The WAL sidecars hold committed rows, so they are the database too.
    if entry.name.endswith((".db", ".db-wal", ".db-shm")):
        return "Database"
    return _LABELS.get(entry.name, _OTHER)


def measure(root: Path, unreadable: list[str] | None = None) -> dict[str, int]:
    """Bytes used per labelled part of the project folder.

    Paths that could not be read are appended to `unreadable`.
    """
    unreadable = [] if unreadable is None else unreadable
    sizes: dict[str, int] = {}
    for entry in _entries(root, unreadable):
        label = _label(entry)
        sizes[label] = sizes.get(label, 0) + _entry_size(entry, unreadable)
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
    unreadable: list[str] = []
    sizes = measure(root, unreadable)
    total = sum(sizes.values())
    headline = f"Project size: **{_human(total)}**"
    if last is not None:
        change = total - last[1]
        headline += f" ({'-' if change < 0 else '+'}{_human(abs(change))} since {last[0]})"
    parts = sorted(sizes.items(), key=lambda item: item[1], reverse=True)
    lines = [headline, *(f"- {label}: {_human(size)}" for label, size in parts)]
    if unreadable:
        items = "1 item" if len(unreadable) == 1 else f"{len(unreadable)} items"
        lines.append(f"{items} could not be read, so the total is too low")
    lines.append(f"Free disk space: {_human(shutil.disk_usage(root).free)}")
    return SizeReport(session, total, "\n".join(lines))


def mark_reported(report: SizeReport, state_path: Path = STATE_PATH) -> None:
    """Remember a report that was delivered, so the session is not reported twice."""
    state_path.write_text(
        json.dumps({"session": report.session.isoformat(), "total": report.total}),
        encoding="utf-8",
    )
