# Paper Comparison and History Test for the Trailing Stop

*   **Author:** Trading Bot Dev
*   **Status:** Reviewed 2027-01-01 and revised after that review. Ready to build.
*   **Date:** 2026-12-28
*   **Depends on:** [20% Trailing Stop](2026-12-28-trailing-stop-design.md), built in [#72](https://github.com/darsonl/algo-trade/pull/72), [#75](https://github.com/darsonl/algo-trade/pull/75) and [#76](https://github.com/darsonl/algo-trade/pull/76). Its Terms section applies here.

--------------------------------------------------------------------------------

## Overview

The bot scans stocks each trading day at 09:35 New York time. It posts those that pass its price and company filters to Discord as buy recommendations. For a stock the operator holds, it also posts a sell alert when the trailing stop is due: **when the last close is 20% or more below the highest close since purchase, counting the purchase price as the first high.**

This design estimates what that stop would save or cost if every alert became a sale at the next session's opening price. It does so in two ways:

*   **Paper comparison**: each stock post the bot follows becomes two imaginary $500 purchases, one with the stop and one without, called a **pair**. The stop side sells automatically. The difference between the two is the effect of the stop.
*   **History test**: a script applies the same stop to purchases since 2007.

Neither result changes the bot's behaviour. The operator chose the stop as protection, so these results monitor it.

Since 2026-12-28 the bot is also running a [16-week test](2026-12-26-analyst-no-veto-preregistration.md) of whether the AI analyst's verdicts are useful. That test freezes which stocks are scanned and how. Nothing here may affect it.

## The Problem

The stop will sell some stocks that later recover. In the trailing stop design's replay, 6 of the 15 stocks it sold were later above their sale price. Without a record of both outcomes, the operator cannot say what the stop cost overall.

Real positions cannot answer this, because each shows only one of the two outcomes.

Paper alone answers slowly. Stop sales tend to come together in market falls, so a year of them may describe only one market. The history test covers the falls of 2008, 2020 and 2022, which paper cannot.

## Goals

*   **Compare on paper**: follow each eligible stock post for 12 months, with and without the stop, with no human action.
*   **Report**: show what the stop saved or cost, with the number of stop sales and of pairs with missing prices beside it.
*   **Test on past prices**: replay the 20% stop over prices since 2007, with the bias from using today's list of stocks stated first.
*   **Leave the analyst test alone**: paper records never affect which stocks the scan evaluates or posts.

## Non-Goals

*   **Proving that the stop works, or that 20% is the best level.** There is no pass rule.
*   **Simulating a full account.** There is no cash limit and no reinvestment.
*   **ETFs.**

## Open Questions

None.

## Critical User Journeys (CUJs)

### CUJ 1: A posted stock is followed on paper

*   **Given**: an eligible stock post, and no open pair for that stock.
*   **When**: the stock scan ends.
*   **Then**: a pair opens. If the stop is due, the stop side sells at the next session's opening price. The pair ends 365 days after purchase, whether or not the stop side was sold.

### CUJ 2: A stock is posted again while its pair is open

*   **Given**: an open pair, and more posts for the same stock.
*   **When**: the pair ends.
*   **Then**: none of those posts opens a pair. The next post dated after the pair's end date does, in the same step if the pair ends then. The report counts the posts that were not followed.

### CUJ 3: The bot misses several sessions

*   **Given**: the bot did not run for three trading days.
*   **When**: the next stock scan ends.
*   **Then**: open pairs are worked through day by day. The result is the same as if no session had been missed, unless Yahoo changed or filled in a price meanwhile.

### CUJ 4: The operator asks what the stop has done

*   **Given**: pairs on paper, or a wish to test on past prices.
*   **When**: the operator runs `scripts/paper_report.py` or `scripts/stop_history_test.py`.
*   **Then**: it prints the results, with what is missing from them stated beside the averages.

## Technical Plan (Architecture)

### Where paper runs

```text
STOCK SCAN
 |  (scan lock held: order sweep, stop check, buy scan, sell checks)
 |  -> shadow_observations records each stock post
 v
scan lock released
 |
 v
PAPER STEP: start new pairs -> save new prices -> end finished pairs
                                     |
                                     v
                    paper_pairs, paper_prices
                                     |
                                     v
                    REPORTS: replay each pair from its saved prices
```

The paper step runs after the scan lock is released, because the ETF scan is skipped if it finds the lock held. If an earlier paper step is still running, the new one is skipped. If the scan itself fails, paper waits for the next scan.

The step stops starting new downloads after 120 seconds. Pairs that were tried longest ago go first, whether that attempt worked or not, so stocks that always fail cannot hold up the others. A pair that is already up to date is not downloaded. An error on one pair is logged and does not stop the others.

### Starting a pair

`PAPER_START_DATE` is empty by default, which means that paper does nothing: no pair starts, open pairs are not updated, and no summary is sent. When it is set again, pairs catch up, and earlier posts dated on or after it can start pairs.

A **stock post** is a row in `shadow_observations` with `scan_kind = 'stock'` and `outcome = 'recommended'`, dated on or after `PAPER_START_DATE`. The bot writes that row after Discord accepts the post. It starts a pair only if:

*   its `reference_price` is above zero;
*   the stock has no open pair;
*   its session date is after the end date of every earlier pair for that stock.

Without the last rule, a post skipped a year ago could start a backdated pair as soon as the earlier one ended.

Posts are considered in date order. The purchase price is the post's `reference_price`. Both sides represent $500 and may hold part of a share. Each pair keeps the stop percentage it started with, and the report never averages different percentages together.

### Saving prices

Prices come from `fetch_daily_prices`, which downloads from the purchase date each time. The stop needs only closes, so this design adds the opening price and dividend of each session. A problem with either must never affect the real stop check: the loader then marks them as not readable, and paper saves nothing for that stock that day.

**Each price is saved once per pair, already converted to the share basis of the purchase date, and never changed.** *Decided by the author on 2026-12-29.* Yahoo restates earlier prices for every split in the download. Each price and dividend is therefore multiplied by the ratios of all splits after the purchase date. After a 10-for-1 split, a $12 close is saved as $120. The multiplier is saved beside it.

**Sessions are saved in date order, without gaps.** At a session with no close, saving stops and later scans try again. Once five later sessions have closes, the missing one is saved with an empty close, keeping any opening price and dividend. Its row then exists, so a later download cannot fill it in and change the past.

**A close more than 15% from the one before waits in the same way.** *Added 2027-01-01 after the code review.* It may be a split that Yahoo has not listed, and a wrong price could never be corrected. The first close is compared with the purchase price. A real fall gives the same result, about a week later. The 15% is a judgment: below the 20% drop of a 5-for-4 split, and rarely reached by an ordinary day.

**Nothing is saved for a pair on the day of a split.** Whether Yahoo has already restated its prices that morning is not certain.

**A split that Yahoo lists late is caught by comparison.** Before saving, the latest saved close is compared with the same session in the new download. If they differ by more than 5%, nothing is saved and the pair is marked with a price problem. It stays out of the averages and is named in the report. Each scan checks again, and the mark is removed when the two agree. The 5% is a judgment, not a measurement.

### Ending a pair

The **end date** is 365 days after the purchase date. A pair ends when its last session on or before the end date has been saved. Later prices are never saved, although their closes count towards the five that settle a missing one.

If that has not happened 30 days after the end date, and the pair has been tried since that date, it ends with what was saved. The second condition stops one failed download from ending a pair after the bot has been off for a long time. This is how a stock that was bought out or delisted ends: **at its last saved close, counted in the averages and named beside them.** A pair with no saved close at all is counted and left out of the averages.

An open pair with no new price for 30 days is listed in the report as having no recent prices. This is a label, not a state, and the step keeps trying.

### Calculating results

Results are not stored. `replay_pair` calculates them from the saved prices whenever a report is printed. Saved prices never change, so results change only if the calculation does. A mistake in it can be corrected for old pairs too.

The replay goes through the sessions from the purchase day on:

*   **The stop rule** is `evaluate_stop` in `risk/trailing_stop.py`, the one the real check uses. It is called once per session, with no splits, because prices are already converted. Results can still differ from the real check, which downloads fresh prices and waits for a correction after a split.
*   **An empty close** takes the last usable close before it, or the purchase price if there is none. It cannot cause a sale, because that close was already judged.
*   **When the stop is due**, the stop side sells at the opening price of the next session that has one, and then holds cash, which earns nothing. If no such session comes on or before the end date, nothing is sold and both sides have the same return.
*   **Otherwise** a side is valued at the last close.

### Measures

| Measure | Definition |
|---|---|
| Return | Total return from the purchase price to the sale price or last close, including dividends dated after the purchase date, up to and including the sale or last session |
| Saved or cost | Return with the stop minus return without it, times $500, as an average per pair. Positive means the stop saved money |
| Largest fall | The largest percentage drop from the highest close so far, starting from the purchase price, to a later close. For the stop side, the sale price is the last value counted |
| Later closed above | Any close from the day of the sale to the end date was above the sale price |

Returns use `dividend_factor`, `adjusted_entry` and `compute_return` from `research/outcomes.py`, the functions behind the bot's other results. The split factor passed to them is 1.

### Report

`scripts/paper_report.py` prints the full report at any time: the summary below, every pair with both returns, and the posts not followed, by reason (no usable price, already followed, not started yet). The first paper step of each New York month posts the summary as an ops alert:

*   pairs open and ended, and how many of them the stop sold;
*   posts not followed;
*   for ended pairs: the average return with and without the stop, and what the stop saved or cost;
*   the same for open pairs, labelled as unfinished;
*   the average and the worst of the largest falls on each side, over the same pairs;
*   each stock the stop sold since two weeks before the start of last month (a sale after a sudden fall is saved late): its sale price and the change since;
*   pairs that ended without a full year of prices, pairs with no recent prices, and pairs with a price problem, by name.

Until a pair has ended, it says so instead of printing an average.

The alert begins with "Paper comparison, 2027-02". Before sending, the step looks for that text among the saved ops alerts, so a second scan does not repeat it. A saved alert counts as sent, because the bot retries it. The first summary is sent once a pair exists.

### Test on past prices

A script, run by hand, applies the same stop to many more purchases than paper can collect.

*   **Stocks**: today's S&P 500 list. The script stops if it cannot get one.
*   **Purchases**: on the first session of each month since January 2007, buy each stock that passes the bot's technical filter on the previous closes and has no open pair. RSI must be at or below the bot's limit, and the last close at or above its 50-day average. The purchase price is that day's opening price.
*   **Filter prices**: three calendar months of dividend-adjusted closes, at least 51 of them, as the live filter uses.
*   **Pairs**: the same replay as paper. All of a stock's prices come from one download, so they already share one basis and need no conversion. Pairs that have not finished are counted but left out of the averages.
*   **Results**: the average and median difference in return, the largest fall on each side, the share of stopped stocks that later closed above their sale price, and each year of purchase separately. The report also prints the number of purchases in each month and of different months in which stops happened, because both show how much the results depend on a few dates.

It cannot copy the bot's real choices. Past forward P/E figures and past analyst verdicts are not available, so it tests the stop on stocks passing the technical filter, not on the bot's posts.

**The bias is printed first.** Today's list leaves out companies that failed, were acquired or left the index. Returns on both sides are probably too high. The effect on the difference between them is unknown.

The script tests only the configured percentage. Comparing several levels would invite picking whichever looked best on past data.

### Risks and limits

| Risk or limit | Effect | Handling |
|---|---|---|
| Real sales are not automatic | A real sale needs approval after the 09:35 scan. It can be later than the opening price, rejected or unfilled | Stated in the report. Paper measures an ideal stop, not the alert process |
| A split listed late | Looks like a large fall | A move over 15% waits for five later sessions. If the split is listed later still, the 5% comparison keeps the pair out of the averages |
| A spin-off or special dividend | Looks like a fall, and can cause a paper sale | Not detected. Every stop sale is listed by name |
| A stock stops trading | Its later value is unknown. One that became worthless is valued too high, which understates what the stop saved | Ends at its last saved close, and is named beside the averages |
| Yahoo is down | No new prices | Later scans catch up |
| More pairs than 120 seconds allows | Some pairs are updated later | Longest-waiting first. The number not reached is logged |
| One open pair per stock | Purchases gather around the start date, and posts made meanwhile add no data | Posts not followed are counted |
| Stocks held for real are not posted | They start no new pairs | None needed |
| Effect on trading or the analyst test | None | The step writes only to its two tables and `ops_alerts`. It never touches `positions`, `recommendations`, `trades` or `orders`, sends no orders, and uses no new credentials |

Trading costs are ignored.

## Alternatives Considered

### Alternative A: Two paper portfolios with cash limits

*   **Pros**: Closer to a real account. Shows the effect of running out of cash and of reusing money from sales.
*   **Cons**: The two would soon hold different stocks, so the result would mix the stop with cash limits, posting order and replacement stocks.
*   **Reason for Rejection**: Pairs compare the same purchase with and without the stop, which is the question.

### Alternative B: Let the paper results decide whether the stop stays

*   **Pros**: A clear way to remove a stop that costs money.
*   **Cons**: Stop sales come together in market falls, so a year of data may be too little to detect the effect, and luck could decide a close result.
*   **Reason for Rejection**: The stop is wanted as protection, and a year of paper could not show that it fails at that.

### Alternative C: Use only the forward results already stored

*   **Pros**: No new table. `shadow_outcomes` already holds returns at 1 week, 1 month, 3 months and 6 months.
*   **Cons**: It has no daily prices, stop dates or largest falls.
*   **Reason for Rejection**: It cannot show when a stop would have sold.

### Alternative D: Save the results as well as the prices, or instead of them

*   **Pros**: A result never changes once saved. Without prices, one table would be enough.
*   **Cons**: Without prices, no result could be checked later, because Yahoo revises its history and delisted stocks can disappear. With both, a mistake in the calculation would be permanent, and the two could disagree.
*   **Reason for Rejection**: Prices alone are enough to calculate every result. The cost is that a later code change can change old results.

### Alternative E: Save prices as downloaded, per stock

*   **Pros**: Keeps Yahoo's figures exactly as received.
*   **Cons**: Prices saved before and after a split are on different scales. Each row would need the last session its download covered, and every read would need a conversion.
*   **Reason for Rejection**: Converting once, on saving, needs fewer rules.

### Alternative F: Paper only, without the history test

*   **Pros**: Less to build, and no bias from today's list of stocks.
*   **Cons**: Paper may see no large market fall for years.
*   **Reason for Rejection**: The history test covers three large falls now, at the cost of a known bias.

### Alternative G: Let a stock have several overlapping pairs

*   **Pros**: Purchases spread more evenly over time.
*   **Cons**: Several times the prices to save. Overlapping pairs share most of their days, so they add little independent evidence.
*   **Reason for Rejection**: More rows would look like more evidence. Revisit if purchases prove to be badly bunched.

## Non-Functional Requirements

*   **History test**: runs outside the bot, never opens its database, and saves the downloaded prices, the stock list and its date in a file so a second run does not download them again.
*   **Storage**: about 250 rows a year for each followed stock.
*   **Rollback**: clear `PAPER_START_DATE`. The older code ignores the new tables.

## Future Improvements

*   Compare the paper pairs with SPY.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Each part is one pull request, and updates `CLAUDE.md`, `README.md` and `.env.example` for what it adds.

### Database changes

Both tables are new. Dates are text (`YYYY-MM-DD`), timestamps are UTC text (`YYYY-MM-DD HH:MM:SS`) and prices are `REAL`, on the share basis of the purchase date.

**`paper_pairs`**, one row per pair:

| Columns | Rules | Purpose |
|---|---|---|
| `id` | Primary key | |
| `observation_id` | Unique, required, refers to `shadow_observations` | The post that started the pair |
| `ticker`, `purchase_date`, `purchase_price`, `stop_pct` | Required | The purchase, and `TRAILING_STOP_PCT` when the pair started |
| `status` | `open` or `ended`, default `open` | |
| `price_problem` | Empty unless there is one | Why the pair is held out of the averages |
| `last_attempted_at` | Empty until tried | Written before each download. Sets the order |

A partial unique index allows one `open` pair per stock. The end date is not stored: it is `purchase_date` plus 365 days.

**`paper_prices`**, one row per pair and session:

| Columns | Rules | Purpose |
|---|---|---|
| `pair_id`, `session_date` | Primary key together | |
| `open`, `close` | Empty if missing from the download | Converted prices |
| `dividend` | Required, default 0 | Converted dividend |
| `split_multiplier` | Required | The conversion applied |
| `saved_at` | Required | When the row was saved, for checking later |

### Part 1: Paper comparison

Build in this order, with the tests passing after each step: tables and queries, price fields, replay, the scan step, reports.

| File | Change |
|---|---|
| `database/models.py` (Modify) | Create the two tables and the index. |
| `database/queries.py` (Modify) | The functions listed below. |
| `screener/daily_prices.py` (Modify) | `DailyPrices` gains `opens` and `dividends`, last, with the default `None` meaning "not readable". Each otherwise has one entry per session, like `closes`. |
| `research/paper_pairs.py` (Create) | The functions listed below. |
| `main.py` (Modify) | `run_scan` awaits the paper step and then sends the summary, after the scan lock is released. One `try` covers both, so neither can fail the scan. |
| `config.py` (Modify) | `paper_start_date` from `PAPER_START_DATE`. `validate()` refuses anything but empty or exactly `YYYY-MM-DD`. |
| `scripts/paper_report.py` (Create) | The full report. Reads the database only. `--since` replaces the setting, and `--db` the database. |
| `tests/conftest.py` (Modify) | Clears `PAPER_START_DATE`, so scan tests do not read it from the developer's `.env` and download prices. |

**`database/queries.py`**

*   `get_stock_posts(conn, since)`: every stock post, in date order, including those without a usable price.
*   `start_paper_pair(conn, observation_id, ticker, purchase_date, purchase_price, stop_pct)`: inserts, or does nothing if the post was already used or the stock has an open pair.
*   `get_paper_pairs(conn, status=None)`: with the date of the last saved session, longest since the last attempt first.
*   `mark_paper_attempt(conn, pair_id)`.
*   `get_paper_prices(conn, pair_id)`.
*   `save_paper_update(conn, pair_id, rows, price_problem, ended)`: everything one download changes for one pair. The caller runs it in one `immediate_transaction`.

**`research/paper_pairs.py`**

*   `unsaved_rows(purchase_price, purchase_date, problem, saved, prices, today)`: pure. Returns the rows to save, or the price problem. Applies the conversion, the split-day rule, the comparison and the five-session rule.
*   `replay_pair(purchase_price, purchase_date, stop_pct, rows)`: pure. Returns a `Replay` with the sale, both returns and largest falls, and the last close used. For an open pair these are the figures so far. Also used by Part 2.
*   `run_paper_step(config, instant=None)`: async, with downloads and database work in `asyncio.to_thread`. Returns the monthly summary when one is due.
*   `summarise(pairs, posts, today)` and `summary_lines(...)`: one calculation for the script and the alert.
*   `monthly_summary(config, instant=None)`: the alert text, or `None`.

**Tests**

*   `tests/test_paper_pairs.py` (Create):
    *   sales: at the next opening price; a gap below the stop, which counts in the largest fall; no opening price the next day; a stop due on the final day; a pair never sold;
    *   ends: after 365 days; a stock that stops trading; no price at all;
    *   missing prices: a missing first close; the five-session rule, also for several in a row; a close that arrives after being skipped; a dividend on a skipped session;
    *   splits: before and after saving; one dated today, before and after the close; one listed late, in both orders;
    *   dividends: a split and a dividend together, checked against a hand calculation; a sale on the day a dividend is paid out of the price;
    *   starting: rejected stocks and ETFs; several skipped posts followed by an ended pair;
    *   running: missed sessions giving the same result; failing stocks not holding up a healthy one; the 120 seconds; one pair's error.
*   `tests/test_paper_report.py` (Create): a small case worked out by hand; held-out pairs; different stop percentages; one summary a month, across a month boundary in New York; nothing sent when paper is off.
*   `tests/test_paper_isolation.py` (Create): the step changes no row outside `paper_pairs`, `paper_prices` and `ops_alerts`, holds no scan lock, skips when one is running, and an error in it does not fail `run_scan`.
*   `tests/test_daily_prices.py`, `tests/test_db_migrations.py`, `tests/test_config.py` (Modify): the new fields, tables and setting. The real stop still judges a download without the two new columns.

### Part 2: Test on past prices

| File | Change |
|---|---|
| `research/stop_history.py` (Create) | `choose_purchases(...)` with `compute_rsi` and `evaluate_technicals`, one stock at a time; `replay_stock(...)` through `replay_pair`; `summarise(...)`. No network or database access. |
| `scripts/stop_history_test.py` (Create) | Gets the list from Wikipedia with `_fetch_sp500_from_wikipedia`, and not `get_sp500_tickers`, which writes the bot's own cache and hides a failed download. Changes `.` to `-` in tickers, as Yahoo writes them (`BRK-B`). Downloads in batches of 50 from 2006-09-01 with `auto_adjust=False`, `actions=True` and `group_by="ticker"`. Drops the blank rows a batch contains for dates before a stock was trading. Uses `Adj Close` for the filter only. Prints the bias statement and then the results, and lists stocks whose prices could not be read, or stop before the last session. A refresh that reads under 90% of the list keeps the old file. These are not saved, so the next run tries them again. `--refresh` downloads everything again. |
| `.gitignore` (Modify) | Ignore the saved price file, `stop_history_prices.pkl`, in the project root. |
| `tests/test_stop_history.py` (Create) | Purchases use only earlier prices; one open pair per stock; a stock not yet trading, and one with fewer than 51 closes, is skipped; a batch with different start dates; the bias statement always appears; an empty list stops the script; a second run does not download; results match a small example worked out by hand. |

**The calendar.** The bot's exchange calendar starts 20 years before today, which is already too late. The script builds its own with `exchange_calendars.get_calendar("XNYS", start="2006-09-01")` and passes the sessions in. `market_time.py` stays as it is, because orders depend on it. A test asks for January 2007 with the default start that 2028 would give.

Do not change tickers in `screener/universe.py`. That would change the stocks scanned during the analyst test.

### Verification Plan

*   **Unit tests** pass locally and in CI. Each of these deliberate faults makes one fail: selling at the close that triggered the stop; ignoring the end date; leaving out the split multiplier; filling in a skipped close; leaving the sale price out of the largest fall.
*   **Database copy**: run the migration and one paper step on a copy made with `scripts/backup_db.py`. Both tables exist, and no row changes in any other.
*   **Code review**: Codex reviews each part before merge.
*   **First session after `PAPER_START_DATE` is set**: every stock post since that date either started a pair or is counted as not followed.
