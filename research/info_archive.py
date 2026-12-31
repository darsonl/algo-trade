"""Archive of every `.info` sheet the S&P 500 ranking downloads.

The ranking fetches ~500 sheets and uses three fields of each. Yahoo serves no
history for `.info`, so a sheet not saved the day it was fetched cannot be
recovered later -- unlike prices, which can be downloaded again at any time.

One compressed file per ranking refresh, one JSON object per line:
`{"ticker", "fetched_at", "info"}`. Files, not the database, so that backups of
the database stay small. `scripts/backup_db.py` does NOT cover this folder.

Write-only on purpose: nothing in a scan may read these files, because the
registered analyst test requires that the scanned universe does not change.
"""
import datetime
import gzip
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

ARCHIVE_DIR = Path(__file__).parent.parent / "snapshots"


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def save_snapshot(sheets: list[tuple[str, datetime.datetime, dict]]) -> Path | None:
    """Write (ticker, fetched_at, info) sheets to one new file. Returns its path.

    Never raises: this is research data, and it is called from inside a scan.
    Returns None when there is nothing to save or the write failed.
    """
    partial = None
    try:
        rows = [(t, at, info) for t, at, info in sheets if isinstance(info, dict) and info]
        if not rows:
            return None
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        # Named by the first fetch, in UTC. Colons are not legal in a Windows filename.
        dest = ARCHIVE_DIR / f"{rows[0][1]:%Y-%m-%dT%H%M%SZ}.jsonl.gz"
        if dest.exists():
            raise FileExistsError(f"{dest.name} already exists")
        # Renamed into place once complete, so a crash cannot leave a truncated
        # file under a name that looks finished.
        # "x" refuses a file another process is writing; `partial` is set only
        # once it is ours, so the cleanup below cannot delete theirs.
        name = dest.with_name(dest.name + ".partial")
        with gzip.open(name, "xt", encoding="utf-8") as out:
            partial = name
            for ticker, fetched_at, info in rows:
                # default=str: one unexpected value must not cost all 500 sheets.
                out.write(json.dumps(
                    {"ticker": ticker, "fetched_at": fetched_at.isoformat(), "info": info},
                    default=str,
                ) + "\n")
        os.rename(partial, dest)  # not replace: on Windows, rename refuses to overwrite
        logger.info("Archived %d of %d .info sheets to %s", len(rows), len(sheets), dest.name)
        return dest
    except Exception:
        logger.warning("Could not archive the .info sheets; continuing", exc_info=True)
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
        return None
