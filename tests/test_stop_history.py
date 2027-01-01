"""The stop on past prices: who is bought when, the report, and the download."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from research import stop_history
from research.paper_pairs import Replay
from research.stop_history import Purchase, choose_purchases, month_starts, replay_stock, summarise
from scripts import stop_history_test as script

CONFIG = SimpleNamespace(trailing_stop_pct=20.0, max_rsi=70.0)
SESSIONS = script.calendar_sessions(date(2009, 6, 30))
JAN, FEB = date(2007, 1, 3), date(2007, 2, 1)   # the first sessions of 2007's months


def prices(change=None, first=None, last=None):
    """Closes that alternate 100, 101, which passes the filter. Opens are 100.5."""
    days = [d for d in SESSIONS if (first or SESSIONS[0]) <= d <= (last or SESSIONS[-1])]
    close = [100.0 + i % 2 for i, _ in enumerate(days)]
    frame = pd.DataFrame({"Open": 100.5, "Close": close, "Adj Close": close,
                          "Dividends": 0.0}, index=days)
    for day, column, value in change or ():
        frame.loc[day, column] = value
    return frame


def before(day, n=1):
    return SESSIONS[SESSIONS.index(day) - n]


def rising_into(day):
    """The last close before `day` is high enough to be above its average."""
    return (before(day), "Adj Close", 102.0)


# ── The calendar ─────────────────────────────────────────────────────────────

def test_the_calendar_reaches_2006_which_the_bots_own_does_not():
    assert SESSIONS[0] == date(2006, 9, 1)
    assert month_starts(SESSIONS)[:2] == [JAN, FEB]


def test_2007_is_still_there_in_2028():
    import exchange_calendars
    with patch.object(exchange_calendars.exchange_calendar, "GLOBAL_DEFAULT_START",
                      pd.Timestamp("2008-06-01")):
        assert date(2007, 1, 3) in script.calendar_sessions(date(2009, 6, 30))


# ── Purchases ────────────────────────────────────────────────────────────────

def test_a_purchase_uses_only_earlier_closes():
    base = [rising_into(JAN)]
    assert choose_purchases(prices(base), SESSIONS, CONFIG)[0] == JAN
    crash = [(d, "Adj Close", 1.0) for d in SESSIONS if d >= JAN]
    assert choose_purchases(prices(base + crash), SESSIONS, CONFIG)[0] == JAN


def test_a_stock_below_its_average_or_above_the_rsi_limit_is_not_bought():
    assert JAN not in choose_purchases(prices([(before(JAN), "Adj Close", 99.0)]), SESSIONS, CONFIG)
    strict = SimpleNamespace(trailing_stop_pct=20.0, max_rsi=10.0)
    assert choose_purchases(prices([rising_into(JAN)]), SESSIONS, strict) == []


def test_the_filter_reads_dividend_adjusted_closes():
    assert JAN not in choose_purchases(
        prices([(before(JAN), "Adj Close", 99.0), (before(JAN), "Close", 102.0)]),
        SESSIONS, CONFIG)


def test_one_open_pair_per_stock():
    rising = [rising_into(d) for d in month_starts(SESSIONS)]
    # The first pair ends on 2008-01-03, after January's first session. The second
    # ends on 2009-01-31, because 2008 was a leap year.
    assert choose_purchases(prices(rising), SESSIONS, CONFIG) == [
        JAN, date(2008, 2, 1), date(2009, 2, 2)]


def test_a_stock_needs_51_closes_before_it_is_bought():
    rising = [rising_into(d) for d in month_starts(SESSIONS)]
    exactly = before(JAN, 51)
    assert choose_purchases(prices(rising, first=exactly), SESSIONS, CONFIG)[0] == JAN
    later = before(JAN, 50)
    assert choose_purchases(prices(rising, first=later), SESSIONS, CONFIG)[0] == FEB


def test_no_opening_price_or_no_close_the_day_before_means_no_purchase():
    nan = float("nan")
    assert JAN not in choose_purchases(
        prices([rising_into(JAN), (JAN, "Open", nan)]), SESSIONS, CONFIG)
    assert JAN not in choose_purchases(
        prices([(before(JAN, 2), "Adj Close", 102.0), (before(JAN), "Adj Close", nan)]),
        SESSIONS, CONFIG)


def test_a_replay_by_hand():
    sold = SESSIONS[SESSIONS.index(JAN) + 10]
    end = date(2008, 1, 3)
    frame = prices([rising_into(JAN), (JAN, "Open", 100.0), (before(sold), "Close", 75.0),
                    (sold, "Open", 70.0), (end, "Close", 130.0)], last=date(2008, 1, 31))
    first = replay_stock("AAA", frame, SESSIONS, CONFIG)[0]
    assert (first.day, first.finished, first.replay.sold_on) == (JAN, True, sold)
    assert first.replay.return_with == pytest.approx(-30.0)
    assert first.replay.return_without == pytest.approx(30.0)


def test_an_unfinished_purchase_has_no_result():
    short = [d for d in SESSIONS if d <= date(2008, 1, 2)]
    (only,) = replay_stock("AAA", prices([rising_into(JAN)]), short, CONFIG)
    assert not only.finished and only.replay is None


# ── The report ───────────────────────────────────────────────────────────────

def bought(day, with_, without, sold=None, later=False):
    return Purchase("AAA", day, True, Replay(
        return_with=with_, return_without=without, fall_with=10.0, fall_without=30.0,
        last_close=1.0, last_date=day, sold_on=sold, sale_price=sold and 1.0, later_above=later))


def test_the_report_by_hand():
    out = summarise([
        bought(JAN, -20.0, 10.0, sold=date(2007, 3, 1), later=True),
        bought(JAN, -20.0, -40.0, sold=date(2007, 3, 9)),
        bought(date(2008, 2, 1), 9.0, 9.0),
        Purchase("BBB", date(2009, 3, 2), False, None)], ["ZZZ"], CONFIG)
    text = "\n".join(out)
    assert "3 finished, 1 unfinished" in text and "No readable prices for 1: ZZZ" in text
    row = {line.split()[0]: line.split()[1:] for line in out if line[:4] in ("2007", "2008", "all ")}
    assert row["2007"] == ["2", "-20.0", "-15.0", "-5.0", "-5.0", "10.0", "30.0", "100%", "50%"]
    assert row["2008"] == ["1", "+9.0", "+9.0", "+0.0", "+0.0", "10.0", "30.0", "0%", "-"]
    assert row["all"][:5] == ["3", "-10.3", "-7.0", "-3.3", "+0.0"]
    assert "sold in 1 different months. The busiest: 2007-03 (2)" in text
    assert "  2007     2    0" in text


@pytest.mark.parametrize("purchases", [[], [bought(JAN, 1.0, 1.0)]])
def test_the_bias_always_comes_first(purchases):
    assert tuple(summarise(purchases, [], CONFIG)[:5]) == stop_history.BIAS


# ── The download ─────────────────────────────────────────────────────────────

def batch(**frames):
    return pd.concat({t: f.set_axis(pd.DatetimeIndex(f.index)) for t, f in frames.items()}, axis=1)


def test_a_later_listing_in_a_batch_loses_its_blank_rows():
    both = batch(OLD=prices(), NEW=prices(first=FEB))
    assert both["NEW"].isna().any().any()
    new = script.readable(both, "NEW", SESSIONS[-1])
    assert new.index[0] == FEB and not new.isna().any().any()
    assert script.readable(both, "OLD", SESSIONS[-1]).index[0] == SESSIONS[0]


def test_a_stock_without_prices_is_unreadable():
    empty = prices()
    empty[:] = float("nan")
    assert script.readable(batch(BAD=empty, OLD=prices()), "BAD", SESSIONS[-1]) is None
    assert script.readable(batch(OLD=prices()), "GONE", SESSIONS[-1]) is None


def test_prices_that_stop_early_are_unreadable():
    part = batch(CUT=prices(last=date(2008, 5, 1)), OLD=prices())
    assert script.readable(part, "CUT", SESSIONS[-1]) is None


@pytest.fixture
def market(tmp_path):
    """A list of two stocks. BAD cannot be read until `ok` holds it."""
    state = SimpleNamespace(path=tmp_path / "p.pkl", asked=[], ok={"AAA"})

    def fake(tickers, **kw):
        state.asked.append(list(tickers))
        state.kw = kw
        return batch(**{t: prices([rising_into(JAN)]) for t in tickers if t in state.ok}) \
            if state.ok & set(tickers) else None
    with patch.object(script.yf, "download", fake), \
         patch.object(script, "last_completed_session", return_value=SESSIONS[-1]), \
         patch.object(script, "PRICE_FILE", state.path), \
         patch.object(script, "_fetch_sp500_from_wikipedia",
                      return_value=(["BAD.B", "AAA"], {})) as state.wiki:
        yield state


def test_a_second_run_downloads_only_what_could_not_be_read(market):
    script.load_prices(market.path, False)
    assert market.asked == [["AAA", "BAD-B"]]   # as Yahoo spells it
    assert market.kw["auto_adjust"] is False and market.kw["end"] == "2009-07-01"
    market.ok.add("BAD-B")
    data = script.load_prices(market.path, False)
    assert market.asked[1:] == [["BAD-B"]] and set(data["prices"]) == {"AAA", "BAD-B"}
    script.load_prices(market.path, False)
    assert len(market.asked) == 2 and market.wiki.call_count == 1
    script.load_prices(market.path, True)
    assert len(market.asked) == 3


def test_a_poor_refresh_keeps_the_saved_file(market, capsys):
    market.ok.add("BAD-B")
    script.load_prices(market.path, False)
    before = market.path.read_bytes()
    market.ok.remove("BAD-B")
    assert script.main(["--refresh"]) == 1
    assert "only 1 of 2" in capsys.readouterr().out and market.path.read_bytes() == before


def test_a_stop_the_bot_would_refuse_is_refused(market, monkeypatch):
    monkeypatch.setenv("TRAILING_STOP_PCT", "0")
    with pytest.raises(ValueError, match="TRAILING_STOP_PCT"):
        script.main([])


def test_the_script_runs_end_to_end(market, capsys):
    assert script.main([]) == 0
    out = capsys.readouterr().out
    assert "No readable prices for 1: BAD-B" in out and "Prices to 2009-06-30" in out
    assert "\nall " in out


@pytest.mark.parametrize("wiki", [{"return_value": ([], {})}, {"side_effect": OSError("down")}])
def test_it_stops_without_a_stock_list(market, capsys, wiki):
    market.wiki.configure_mock(**wiki)
    assert script.main([]) == 1
    assert "could not get the stock list" in capsys.readouterr().out
    assert market.asked == [] and not market.path.exists()


def test_it_stops_when_nothing_could_be_downloaded(market, capsys):
    market.ok.clear()
    assert script.main([]) == 1
    assert "no prices" in capsys.readouterr().out and not market.path.exists()


def test_nothing_here_opens_the_database():
    with patch("database.models.get_connection", side_effect=AssertionError("opened")):
        replay_stock("AAA", prices([rising_into(JAN)]), SESSIONS, CONFIG)
