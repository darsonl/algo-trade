# Paper Comparison and History Test for the Trailing Stop

*   **Author:** Trading Bot Dev
*   **Status:** Draft. Split from the trailing stop design on 2026-12-28. One open question. Not yet reviewed in this form.
*   **Date:** 2026-12-28
*   **Depends on:** [20% Trailing Stop](2026-12-28-trailing-stop-design.md), Part 2, for the price loader and stop rule. Its Terms section applies here.

--------------------------------------------------------------------------------

## Overview

The trailing stop design adds sell alerts for falling stocks. This design measures what that stop saves or costs, in two ways:

*   **Paper comparison**: each stock post the bot follows becomes two imaginary $500 purchases, one with the stop and one without. The stop side sells automatically. The difference between them is the effect of the stop.
*   **History test**: a script applies the same stop to purchases since 2007.

Neither result changes the bot's behaviour. The operator chose the stop as protection, so these results monitor it.

## The Problem

The stop will sell some stocks that later recover. Without a record of both outcomes, the operator would remember the sales that hurt and could not say what the stop cost overall.

Real positions cannot answer this. There are none today, and each would show only one of the two outcomes.

Paper alone answers slowly. It starts with the next posts, and stop sales tend to come together in market falls, so a year of them may describe only one market. The history test covers the falls of 2008, 2020 and 2022, which paper cannot. The author chose to include it on 2026-12-28.

## Goals

*   **Compare on paper**: follow each eligible stock post for 12 months, with and without the stop, with no human action.
*   **Report**: show what the stop saved or cost, with the number of stop sales and of unreadable pairs beside it.
*   **Test on past prices**: replay the 20% stop over prices since 2007, with the bias stated beside the result.
*   **Leave the analyst test alone**: paper records never affect which stocks the scan evaluates or posts.

## Non-Goals

*   **Proving that the stop works, or that 20% is the best level.** There is no pass rule.
*   **Simulating a full account.** There is no cash limit and no reinvestment.
*   **ETFs.**

## Open Questions

1.  **Which definitions and history-test choices should be used?** The review found several left open. This draft proposes an answer for each, marked *Proposed*.

## Critical User Journeys (CUJs)

### CUJ 1: A posted stock is followed on paper

*   **Given**: an eligible stock post, and no open pair for that stock.
*   **When**: the stock scan ends.
*   **Then**: a pair opens. If the stop is hit, the stop side sells at the next session's opening price, and the other side is held until 12 months after purchase.

### CUJ 2: A stock is posted again while its pair is open

*   **Given**: an open pair, and more posts for the same stock.
*   **When**: the pair ends.
*   **Then**: none of those posts opens a pair. The next post dated after the pair ended does. The report counts the posts that were not followed.

### CUJ 3: The bot misses several sessions

*   **Given**: the bot did not run for three trading days.
*   **When**: the next stock scan ends.
*   **Then**: open pairs are worked through day by day, with the same result as if no session had been missed, provided the prices can still be downloaded.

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
PAPER STEP: open pairs -> save new prices -> replay -> save results
                                                 |
                                                 v
                              paper_prices, paper_pairs -> reports
```

The paper step runs after the scan lock is released. The ETF scan is skipped if it finds the lock held, so paper must not hold it. The step stops after 120 seconds and handles the least recently updated pairs first, so the same pairs are not left out every time. An error on one pair is logged and does not stop the others.

### Opening a pair

`PAPER_START_DATE` is empty by default, which means paper is off. A post opens a pair only if all of these hold:

*   it is a stock post in `shadow_observations`, with a usable `reference_price`;
*   its session date is on or after `PAPER_START_DATE`;
*   the stock has no open pair;
*   its session date is after the end date of every earlier pair for that stock.

The last rule matters because saved results are never changed. Without it, a post skipped a year ago could open a backdated pair as soon as the earlier one ended.

Posts are considered in date order. The purchase price is the post's `reference_price`. Both sides represent $500 and may hold part of a share. Posts that were not followed are counted in the report, by reason.

### Working through days

The step replays completed sessions since purchase through the rule in `risk/trailing_stop.py`, so paper and real alerts use one calculation of the highest close. Their prices can still differ slightly, because paper reads saved prices and the real check downloads fresh ones.

*   **The stop is hit**: the stop side sells at the next session's opening price and then holds cash, which earns nothing. The sale is saved once. A sale counts only if its session is on or before the pair's end date, 365 days after purchase.
*   **The next opening price is missing**: use the first later session with an opening price. *Proposed.*
*   **12 months pass**: any side still held is valued at the last close on or before the end date. The pair ends and its results are saved. If the stop never fired, both sides have the same return.
*   **A close is missing**: the pair waits at that session, and later scans try again. Once five later sessions have prices, the missing one is skipped, including when several in a row are missing.
*   **30 days without progress**: the pair is listed as unreadable for a manual check. It is never valued at zero and never dropped from the counts.

### Prices and returns

Prices come from `fetch_daily_prices`. The stop needs only closes, so this design adds the opening price and dividend of each session. **Each price is saved once per pair, already converted to the share basis of the purchase date.** *Decided by the author on 2026-12-29.* A saved row can then be read without further calculation, whenever it was saved.

*   **Conversion**: Yahoo restates earlier prices for every split in the download. Each price and dividend is multiplied by the ratios of all splits after the purchase date and up to the download. After a 10-for-1 split, a $12 close is saved as $120.
*   **Checking later**: the multiplier is saved beside the price, so Yahoo's figure can be recovered.
*   **A split dated today**: nothing is saved for that pair until the next scan. Whether Yahoo has already restated its prices that morning is not certain, and a wrong price would be permanent.

Returns include dividends on both sides, for the days each side is held. They use the functions in `research/outcomes.py`, with one difference: those functions also correct the purchase price for splits. Here the prices are already converted, so the split factor passed to them is 1.

A saved price or result is never changed. Past results therefore stay the same if Yahoo revises its history or a stock is delisted.

### Measures

*Proposed*, to be confirmed before building:

| Measure | Definition |
|---|---|
| Return | Total return from the purchase price to the sale or end price, including dividends |
| Saved or cost | Return with the stop minus return without it, times $500 |
| Largest fall | The largest percentage drop from the highest close so far, starting from the purchase price, to a later close, over the days the side is held |
| Later traded above | Any close after the sale, up to the pair's end date, above the sale price |

### Report

A script prints the full report at any time. The first stock scan of each month posts a short version:

*   pairs open, ended, sold by the stop and unreadable, and posts not followed;
*   average return with and without the stop, and the difference in dollars, for ended pairs only;
*   the same figures for open pairs, labelled as unfinished;
*   average and worst largest fall on each side;
*   for each stock the stop sold: the sale price and what the stock has done since.

The short version is cut to 1,900 characters and points to the script for the rest. Discord refuses messages over 2,000, and one refused message would hold up later ops alerts.

### Test on past prices

A script, run by hand, applies the same stop to many more purchases than paper can collect.

*   **Stocks**: today's S&P 500 list.
*   **Purchases**: on the first session of each month since 2007, buy each stock that passes the bot's technical filter (RSI and 50-day average) on the previous close and has no open pair. The purchase price is that day's opening price.
*   **Filter prices**: three calendar months of dividend-adjusted closes, as the live filter uses. Returns use the same price basis as paper. *Proposed.*
*   **Pairs**: the same calculation as paper, for up to 12 months. Pairs that have not finished are counted but left out of the averages. *Proposed.*
*   **Results**: the average and median difference in return, the largest fall on each side, the share of stopped stocks that later traded above their sale price, and each year of purchase separately (*Proposed*). The report also counts the different months in which stops happened.

It cannot copy the bot's real choices. Past forward P/E figures and past analyst verdicts are not available, so it tests the stop on stocks passing the technical filter, not on the bot's posts.

**The bias is printed first.** Today's list leaves out companies that failed, were acquired or left the index. Both sides' returns therefore look better than they were. A stop might have helped with the failures, which would make this test understate it, but the size and direction of the effect on the difference are not known.

The script tests only the configured percentage. Comparing several levels would invite picking whichever looked best on past data.

### The analyst test

Paper reads `shadow_observations` and writes only to `paper_pairs` and `paper_prices`. It never touches `positions`, `recommendations`, `trades` or `orders`.

### Limits

*   A stock can have one open pair, so frequent posts add nothing.
*   Purchases use the price at the scan, and sales use the next opening price. Trading costs are ignored.
*   Only stocks the scan could post are included. A stock held for real is not posted.
*   A split that Yahoo lists late, a spin-off or a special dividend can look like a fall. On paper the resulting sale is automatic and permanent.

## Alternatives Considered

### Alternative A: Two paper portfolios with cash limits

*   **Pros**: Closer to a real account. Shows the effect of running out of cash and of reusing money from sales.
*   **Cons**: The two would soon hold different stocks, so the result would mix the stop with cash limits, posting order and replacement stocks.
*   **Reason for Rejection**: Not selected. Pairs compare the same purchase with and without the stop.

### Alternative B: Let the paper results decide whether the stop stays

*   **Pros**: A clear way to remove a stop that costs money.
*   **Cons**: Stop sales come together in market falls, so a year of data could detect only a large effect, and luck could decide a close result.
*   **Reason for Rejection**: Decided by the author: the stop is wanted as protection.

### Alternative C: Use only the forward results already stored

*   **Pros**: No new table. `shadow_outcomes` already holds returns at 1 week, 1 month, 3 months and 6 months.
*   **Cons**: It has no daily prices, stop dates or largest falls.
*   **Reason for Rejection**: Not selected, because it cannot show when a stop would have sold.

### Alternative D: Save results but not daily prices

*   **Pros**: One table, and no rules for storing prices.
*   **Cons**: Yahoo revises its history and delisted stocks can disappear, so an open pair could change between scans and no result could be checked later.
*   **Reason for Rejection**: Decided by the author on 2026-12-28, who chose to save the prices.

### Alternative E: Save prices as downloaded, per stock

*   **Pros**: Keeps Yahoo's figures exactly as received.
*   **Cons**: Prices saved before and after a split are on different scales. Each row would need the last session its download covered, and every read would need a conversion.
*   **Reason for Rejection**: Decided by the author on 2026-12-29. Converting once, on saving, needs fewer rules.

### Alternative F: Paper only, without the history test

*   **Pros**: Less to build, and no survivorship bias.
*   **Cons**: Paper may see no large market fall for years.
*   **Reason for Rejection**: Decided by the author on 2026-12-28.

## Non-Functional Requirements

*   **History test**: runs outside the bot, never opens its database, and saves downloaded prices in a file so a second run does not download them again.
*   **Storage**: about 250 small rows a year for each followed stock.
*   **Rollback**: clear `PAPER_START_DATE`. The older code ignores the new tables.

## Future Improvements

*   Compare the paper pairs with SPY.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Each part is one pull request. The proposed definitions must be confirmed before it is built.

### Database changes

Both tables are new. Dates are text (`YYYY-MM-DD`) and prices are `REAL`. All prices are on the share basis of the purchase date.

**`paper_pairs`**, one row per pair:

| Columns | Rules | Purpose |
|---|---|---|
| `id` | Primary key | |
| `observation_id` | Unique, required | The post that opened the pair |
| `ticker`, `purchase_date`, `purchase_price`, `stop_pct` | Required | The purchase, and the stop percentage in force |
| `status` | `open` or `ended`, default `open` | |
| `last_replayed_date`, `waiting_since` | Empty until used | Progress, and when the pair last stopped making progress |
| `stop_trigger_date`, `stop_highest_close`, `stop_trigger_close`, `stop_sale_date`, `stop_sale_price` | Empty if the stop never fired; written once | The stop sale |
| `end_date`, `end_price`, `stop_return_pct`, `hold_return_pct`, `stop_max_fall_pct`, `hold_max_fall_pct` | Written once, when the pair ends | Final results |
| `dividend_factor_stop`, `dividend_factor_hold` | Written once, when the pair ends | Corrections behind the results |

A partial unique index allows one `open` pair per stock.

**`paper_prices`**, one row per pair and session:

| Columns | Rules | Purpose |
|---|---|---|
| `pair_id`, `session_date` | Primary key together | |
| `open`, `close` | Empty if missing from the download | Converted prices |
| `dividend` | Default 0 | Converted dividend |
| `split_multiplier` | Required, default 1 | The conversion applied |
| `saved_at` | Required | |

A row is saved only when its close is usable, so a missing close can be filled by a later scan.

### Part 1: Paper comparison

| File | Change |
|---|---|
| `database/models.py` (Modify) | Create the two tables and the index above. |
| `database/queries.py` (Modify) | List eligible posts; open a pair; add missing prices without changing saved ones; save a stop sale only if none is saved; save an end result only if the pair is open; read pairs and prices. |
| `research/paper_pairs.py` (Create) | `convert_prices(prices, purchase_date)` applies the conversion, or returns nothing if a split is dated today. `replay_pair(pair, prices, sessions)`, with no network or database access, returns the stop sale, end result, largest falls and any session it is waiting for. `run_paper_step(config, instant=None)` performs the scan step and never raises. `monthly_summary(...)` returns the short report, or nothing if one was sent this calendar month (New York time). |
| `screener/daily_prices.py` (Modify) | `DailyPrices` gains `opens` and `dividends`, one entry per completed session like `closes`. |
| `main.py` (Modify) | `run_scan` calls the paper step after the scan lock is released, then sends the monthly summary as an ops alert. |
| `config.py`, `.env.example` (Modify) | `PAPER_START_DATE`, default empty. Startup refuses a value that is not a date. |
| `scripts/paper_report.py` (Create) | The full report. Reads the database only. |
| `tests/test_paper_pairs.py` (Create) | Next-open sale; a gap below the stop; a pair never stopped; the 12-month end; a trigger on the final day; missed sessions giving the same result; saved results unchanged after Yahoo revises its history; a split before and after saving, and one dated today; a split and a dividend together, checked against a hand calculation; missing prices; an unreadable stock; **several skipped posts followed by an ended pair**; the least recent pairs first; the summary cut to length. |
| `tests/test_paper_isolation.py` (Create) | The paper step changes no row outside its own tables, holds no scan lock, and an error in it does not stop the scan. |
| `tests/test_daily_prices.py`, `tests/test_db_migrations.py`, `tests/test_config.py` (Modify) | The new price fields, tables and setting. |

### Part 2: Test on past prices

| File | Change |
|---|---|
| `research/stop_history.py` (Create) | Choose purchases with `compute_rsi` and `evaluate_technicals`, replay them with `replay_pair` and summarise. No network or database access. |
| `scripts/stop_history_test.py` (Create) | Take the list from `get_sp500_tickers`, download prices from late 2006 in batches of 50 (*Proposed*), print the bias statement and then the results, and list stocks whose prices could not be read. `--refresh` downloads again. |
| `.gitignore` (Modify) | Ignore the saved price file, `stop_history_prices.pkl`, in the project root. |
| `tests/test_stop_history.py` (Create) | Purchases use only earlier prices; one open pair per stock; a stock not yet trading is skipped; the bias statement always appears; results match a small example worked out by hand. |

### Documentation

`CLAUDE.md` and `README.md` gain the paper step, its tables, setting, scripts and tests.

### Verification Plan

*   **Unit tests** pass locally and in CI, and deliberate breaks in the replay make a test fail.
*   **Database copy**: run the migration and one paper step on a copy made with `scripts/backup_db.py`.
*   **Review**: run the EGM review on this document once the proposed definitions are confirmed. Codex reviews each part before merge.
*   **First session**: confirm that every stock post that day either opened a pair or is counted as not followed.

--------------------------------------------------------------------------------

*Drafted with EGM*
