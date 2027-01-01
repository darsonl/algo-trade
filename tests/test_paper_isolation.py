"""Paper touches nothing that trades, and cannot hold up or fail a scan."""
import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main
from database.models import get_cursor, initialize_db
from research import paper_pairs
from risk.scan_lock import scan_in_progress
from tests.test_paper_pairs import DAYS, Market, morning, post


def _tables(db):
    with get_cursor(db) as conn:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: [tuple(r) for r in conn.execute(f"SELECT * FROM {n}")] for n in names}


def test_the_step_changes_only_its_own_tables(tmp_path):
    db = str(tmp_path / "t.db")
    initialize_db(db)
    config = SimpleNamespace(db_path=db, paper_start_date="2026-08-01", trailing_stop_pct=20.0)
    post(config)
    with get_cursor(db) as conn:
        conn.execute("INSERT INTO positions (ticker, shares, avg_cost_usd, entry_date, status)"
                     " VALUES ('AAPL', 2, 100.0, '2026-08-03', 'open')")
        rec = conn.execute(
            "INSERT INTO recommendations (ticker, signal, reasoning, price, status, expires_at)"
            " VALUES ('AAPL', 'BUY', 'r', 100.0, 'pending', '2026-08-04 14:00:00')").lastrowid
        conn.execute("INSERT INTO trades (recommendation_id, ticker, shares, price)"
                     " VALUES (?, 'AAPL', 2, 100.0)", (rec,))
    before = _tables(db)
    market = Market()
    market.closes = {("AAPL", d): 50.0 for d in DAYS[1:]}   # the stop is due
    with patch.object(paper_pairs, "fetch_daily_prices", market):
        asyncio.run(paper_pairs.run_paper_step(config, morning(DAYS[9])))
    after = _tables(db)
    assert paper_pairs.load(db, "2026-08-01")[0][0].replay.sold_on == DAYS[2]
    assert {n for n in after if after[n] != before[n]} == {"paper_pairs", "paper_prices"}


def _scan(step, scan=None):
    bot, seen = AsyncMock(), []

    async def fake_step(config):
        seen.append(scan_in_progress())
        return await step()
    with patch("main._run_scan_locked", scan or AsyncMock()), \
         patch("main.paper_pairs.run_paper_step", fake_step):
        asyncio.run(main.run_scan(bot, SimpleNamespace()))
    return bot, seen


def test_the_step_runs_after_the_scan_lock_is_released():
    bot, seen = _scan(AsyncMock(return_value=None))
    assert seen == [False]
    bot.send_ops_alert.assert_not_awaited()


def test_a_due_summary_is_sent():
    bot, _ = _scan(AsyncMock(return_value="Paper comparison, 2027-02"))
    bot.send_ops_alert.assert_awaited_once_with("Paper comparison, 2027-02")


def test_an_error_in_the_step_does_not_fail_the_scan():
    _scan(AsyncMock(side_effect=RuntimeError("bug")))


def test_a_failed_scan_leaves_paper_for_the_next_one():
    step = AsyncMock()
    try:
        _scan(step, scan=AsyncMock(side_effect=ValueError("scan")))
    except ValueError:
        pass
    step.assert_not_awaited()
