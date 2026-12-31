"""The .info archive: what is saved, and that saving can never cost a scan."""
import datetime
import gzip
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import screener.universe as u
from research import info_archive

AT = datetime.datetime(2027, 1, 4, 14, 38, 5, tzinfo=datetime.timezone.utc)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    path = tmp_path / "snapshots"  # does not exist yet, as on the first run
    monkeypatch.setattr(info_archive, "ARCHIVE_DIR", path)
    return path


def _read(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def test_every_field_survives_a_round_trip(archive):
    info = {"forwardPE": 21.5, "longName": "Société", "companyOfficers": [{"age": 60}], "peg": None}
    path = info_archive.save_snapshot([("AAA", AT, info), ("BBB", AT, {"forwardPE": 9})])
    assert path == archive / "2027-01-04T143805Z.jsonl.gz"
    assert _read(path) == [
        {"ticker": "AAA", "fetched_at": AT.isoformat(), "info": info},
        {"ticker": "BBB", "fetched_at": AT.isoformat(), "info": {"forwardPE": 9}},
    ]


def test_one_odd_value_does_not_cost_the_file(archive):
    path = info_archive.save_snapshot([("AAA", AT, {"when": AT}), ("BBB", AT, {"x": 1})])
    assert [row["ticker"] for row in _read(path)] == ["AAA", "BBB"]


def test_nothing_usable_writes_no_file(archive):
    assert info_archive.save_snapshot([]) is None
    assert info_archive.save_snapshot([("AAA", AT, {}), ("BBB", AT, None)]) is None
    assert not archive.exists()


def test_an_existing_file_is_never_overwritten(archive):
    path = info_archive.save_snapshot([("AAA", AT, {"x": 1})])
    assert info_archive.save_snapshot([("ZZZ", AT, {"x": 2})]) is None
    assert _read(path)[0]["ticker"] == "AAA"


def test_another_process_writing_the_same_file_is_left_alone(archive):
    archive.mkdir()
    theirs = archive / "2027-01-04T143805Z.jsonl.gz.partial"
    theirs.write_bytes(b"half written")
    assert info_archive.save_snapshot([("AAA", AT, {"x": 1})]) is None
    assert [p.name for p in archive.iterdir()] == [theirs.name]
    assert theirs.read_bytes() == b"half written"


def test_a_failed_write_is_logged_and_leaves_nothing_behind(archive, monkeypatch, caplog):
    monkeypatch.setattr(info_archive.os, "rename", MagicMock(side_effect=OSError("disk full")))
    assert info_archive.save_snapshot([("AAA", AT, {"x": 1})]) is None
    assert list(archive.iterdir()) == []
    assert "Could not archive" in caplog.text


def _rank(monkeypatch, data):
    """Run the real ranking over `data`; a value that is an exception is raised by .info."""
    def ticker(t):
        if isinstance(data[t], Exception):
            raise data[t]
        return SimpleNamespace(info=data[t])

    monkeypatch.setattr(u, "_top_sp500_cache", {})
    monkeypatch.setattr(u, "_load_top_cache", lambda: None)
    monkeypatch.setattr(u, "_save_top_cache", lambda ranked, deduped: None)
    monkeypatch.setattr(u, "get_sp500_tickers", lambda: list(data))
    monkeypatch.setattr(u, "get_sp500_company_ids", lambda: {t: t for t in data})
    monkeypatch.setattr(u.time, "sleep", lambda *a: None)
    monkeypatch.setattr(u.yf, "Ticker", ticker)
    return u.get_top_sp500_by_fundamentals(SimpleNamespace(top_sp500_count=1))


DATA = {
    "LOW": {"trailingEps": 1.0, "returnOnEquity": 0.1, "forwardPE": 40},
    "TOP": {"trailingEps": 9.0, "returnOnEquity": 0.9, "forwardPE": 12},
    "BAD": RuntimeError("yahoo"),
}


def test_the_ranking_archives_every_sheet_it_fetched_not_just_the_top(archive, monkeypatch):
    assert _rank(monkeypatch, DATA) == ["TOP"]
    (path,) = archive.iterdir()
    assert {row["ticker"]: row["info"] for row in _read(path)} == {
        "LOW": DATA["LOW"], "TOP": DATA["TOP"]}


def test_a_failed_archive_does_not_change_the_ranking(archive, monkeypatch):
    monkeypatch.setattr(info_archive.gzip, "open", MagicMock(side_effect=OSError("disk full")))
    assert _rank(monkeypatch, DATA) == ["TOP"]


def test_a_cached_ranking_archives_nothing(archive, monkeypatch):
    monkeypatch.setattr(u, "_top_sp500_cache",
                        {"ranked": ["TOP"], "fetched_at": datetime.datetime.now()})
    assert u.get_top_sp500_by_fundamentals(SimpleNamespace(top_sp500_count=1)) == ["TOP"]
    assert not archive.exists()
