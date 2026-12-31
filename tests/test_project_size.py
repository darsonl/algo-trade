"""The daily project-size report: what it counts, once a session, never fatal."""
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import main
import project_size
from discord_bot.bot import TradingBot

DAY = datetime.date(2027, 1, 4)
NEXT = datetime.date(2027, 1, 5)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    for name, size in {
        "algo.db": 3_000_000, "algo.db-wal": 1_000_000, "main.py": 100_000,
        "snapshots/a.jsonl.gz": 2_000_000, ".venv/lib/deep/x.py": 7_000_000,
        "tests/t.py": 400_000,
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
    return root


@pytest.fixture
def state(tmp_path):
    return tmp_path / "state.json"


def test_measure_groups_every_file(project):
    assert project_size.measure(project) == {
        "Database": 4_000_000, "Stock snapshots": 2_000_000,
        "Python packages": 7_000_000, "Everything else": 500_000,
    }


def test_the_message_lists_the_largest_part_first(project, state):
    lines = project_size.daily_size_report(DAY, project, state).message.splitlines()
    assert lines[:3] == ["Project size: **13.5 MB**", "- Python packages: 7.0 MB", "- Database: 4.0 MB"]
    assert lines[-1].startswith("Free disk space: ")


def test_reported_once_per_session_then_with_the_change(project, state):
    project_size.mark_reported(project_size.daily_size_report(DAY, project, state), state)
    assert project_size.daily_size_report(DAY, project, state) is None

    (project / "snapshots/b.jsonl.gz").write_bytes(b"x" * 1_500_000)
    assert "(+1.5 MB since 2027-01-04)" in project_size.daily_size_report(NEXT, project, state).message
    (project / ".venv/lib/deep/x.py").unlink()
    assert "(-5.5 MB since 2027-01-04)" in project_size.daily_size_report(NEXT, project, state).message


@pytest.mark.parametrize("content", ["", "[]", "{}", '{"session": "x", "total": 1}'])
def test_an_unreadable_state_file_still_reports(project, state, content):
    state.write_text(content)
    assert "since" not in project_size.daily_size_report(DAY, project, state).message


REPORT = project_size.SizeReport(DAY, 1, "Project size: 1 MB")


@pytest.mark.asyncio
async def test_marked_as_reported_only_after_discord_accepts_it():
    bot = AsyncMock()
    with patch("main.daily_size_report", return_value=REPORT), patch("main.mark_reported") as mark:
        bot.send_status.side_effect = RuntimeError("discord down")
        await main.report_project_size(bot)  # must not raise
        mark.assert_not_called()
        bot.send_status.side_effect = None
        await main.report_project_size(bot)
        mark.assert_called_once_with(REPORT)


@pytest.mark.asyncio
async def test_nothing_is_sent_when_already_reported():
    bot = AsyncMock()
    with patch("main.daily_size_report", return_value=None):
        await main.report_project_size(bot)
    bot.send_status.assert_not_awaited()


@pytest.mark.parametrize("scan", [main._run_scan_locked, main._run_scan_etf_locked])
@pytest.mark.asyncio
async def test_both_scans_report_before_anything_else(scan):
    class Stop(BaseException):
        """Ends the scan at the step after the report."""

    bot = AsyncMock()
    with patch("main.daily_size_report", return_value=REPORT), patch("main.mark_reported"), \
         patch("main._drain_ops_outbox", side_effect=Stop):
        with pytest.raises(Stop):
            await scan(bot, SimpleNamespace())
    bot.send_status.assert_awaited_once_with("Project size: 1 MB")


@pytest.mark.asyncio
async def test_a_status_message_is_not_an_ops_alert():
    channel = AsyncMock()
    bot = SimpleNamespace(_resolve_channel=AsyncMock(return_value=channel))
    await TradingBot.send_status(bot, "hello")
    channel.send.assert_awaited_once_with("hello")
