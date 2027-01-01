"""Test the trailing stop on prices since 2007. Run by hand; never opens the database.

    .venv/Scripts/python.exe scripts/stop_history_test.py [--refresh]

The first run downloads about 500 stocks and saves them in stop_history_prices.pkl.
Later runs reuse that file, and retry only stocks that could not be read.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config  # noqa: E402
from market_time import last_completed_session, market_session_date  # noqa: E402
from research import stop_history  # noqa: E402
from screener.universe import _fetch_sp500_from_wikipedia  # noqa: E402

PRICE_FILE = Path(__file__).resolve().parent.parent / "stop_history_prices.pkl"
BATCH = 50
# A refresh that reads less than this share of the list keeps the old file.
ENOUGH = 0.9
COLUMNS = ["Open", "Close", "Adj Close", "Dividends"]


def fetch_tickers() -> list[str]:
    """Today's list, spelled as Yahoo does (BRK-B).

    Not through `get_sp500_tickers`: that one refreshes the bot's own cache, and
    quietly returns an old list when the download fails.
    """
    return sorted({t.replace(".", "-") for t in _fetch_sp500_from_wikipedia()[0]})


def calendar_sessions(through: date) -> list[date]:
    """Sessions from 2006. The bot's own calendar starts 20 years before today."""
    import exchange_calendars
    calendar = exchange_calendars.get_calendar(
        "XNYS", start=stop_history.FIRST_PRICE.isoformat())
    return [s.date() for s in calendar.sessions_in_range(
        calendar.first_session, pd.Timestamp(through))]


def readable(batch: pd.DataFrame, ticker: str, through: date) -> pd.DataFrame | None:
    """One stock from a batch, or None. Blank rows are days it was not trading.

    Prices that stop before `through` are refused: a purchase would be reported
    as held for a year with its last known price.
    """
    try:
        prices = batch[ticker][COLUMNS].dropna(how="all")
    except KeyError:
        return None
    last = prices["Close"].last_valid_index()
    if last is None or last.date() < through:
        return None
    prices = prices.fillna({"Dividends": 0.0})
    prices.index = [ts.date() for ts in prices.index]
    return prices


def download(tickers: list[str], through: date) -> dict[str, pd.DataFrame]:
    out = {}
    for i in range(0, len(tickers), BATCH):
        part = tickers[i:i + BATCH]
        print(f"Downloading {i + len(part)} of {len(tickers)}...", file=sys.stderr)
        try:
            batch = yf.download(
                part, start=stop_history.FIRST_PRICE.isoformat(),
                end=(through + timedelta(days=1)).isoformat(),
                auto_adjust=False, actions=True, group_by="ticker", progress=False)
        except Exception as exc:
            print(f"  failed: {type(exc).__name__}", file=sys.stderr)
            continue
        for ticker in part:
            prices = None if batch is None else readable(batch, ticker, through)
            if prices is not None:
                out[ticker] = prices
    return out


def load_prices(path: Path, refresh: bool) -> dict:
    """{"through", "tickers", "prices"}, downloading only what is not saved."""
    data = None
    if path.exists() and not refresh:
        data = pd.read_pickle(path, compression="gzip")
    if data is None:
        tickers = fetch_tickers()
        if not tickers:
            raise RuntimeError("the S&P 500 list is empty")
        data = {"through": last_completed_session(), "listed": market_session_date(),
                "tickers": tickers, "prices": {}}
    missing = [t for t in data["tickers"] if t not in data["prices"]]
    if missing:
        found = download(missing, data["through"])
        if refresh and path.exists() and len(found) < ENOUGH * len(missing):
            raise RuntimeError(f"only {len(found)} of {len(missing)} stocks could be read, "
                               "so the saved file was kept")
        if found:
            data["prices"].update(found)
            # Replaced in one go: an interrupted write must not leave half a file.
            part = path.with_suffix(".part")
            pd.to_pickle(data, part, compression="gzip")
            os.replace(part, path)
    return data


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Test the trailing stop on past prices.")
    ap.add_argument("--refresh", action="store_true", help="download everything again")
    args = ap.parse_args(argv)
    config = Config()
    config._validate_trailing_stop()
    try:
        data = load_prices(PRICE_FILE, args.refresh)
    except Exception as exc:
        print(f"Stopped: could not get the stock list or prices ({exc}).")
        return 1
    if not data["prices"]:
        print("Stopped: no prices could be downloaded.")
        return 1
    sessions = calendar_sessions(data["through"])
    purchases = []
    for ticker, prices in sorted(data["prices"].items()):
        purchases += stop_history.replay_stock(ticker, prices, sessions, config)
    unreadable = [t for t in data["tickers"] if t not in data["prices"]]
    print(f"Prices to {data['through']}. S&P 500 list of {data['listed']}.\n")
    print("\n".join(stop_history.summarise(purchases, unreadable, config)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
