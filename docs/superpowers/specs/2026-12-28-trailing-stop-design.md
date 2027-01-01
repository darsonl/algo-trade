# 20% Trailing Stop

*   **Author:** Trading Bot Dev
*   **Status:** Built: part 1 in #72, part 2 in #75, part 3 in #76 (2027-01-01). Not yet used with real orders.
*   **Date:** 2026-12-28
*   **Related design:** [Paper comparison and history test](2026-12-28-paper-comparison-design.md), split from this document on 2026-12-28

--------------------------------------------------------------------------------

## Overview

The bot screens stocks and posts buy recommendations to Discord, where a human approves them. This design adds a way out of a falling stock: a **20% trailing stop**. A stock is due for sale when its last close is 20% or more below its highest price since purchase. That highest price is the largest of the purchase price and every close since.

When a stock is due, the bot posts a sell alert. Nothing is sold until a human approves it.

The design also repairs the existing buy and sell records, because the stop depends on them. In live mode, positions will follow what was bought and sold, not what was ordered.

The work comes in three parts. Part 1 repairs what the stop needs in any mode. Part 2 adds the stop. Part 3 changes how live orders are recorded, and must be finished before live trading starts.

## Terms

| Term | Meaning |
|---|---|
| Session | One trading day on the New York Stock Exchange. The **last completed session** is the latest one that has closed. |
| Live, dry run | The two modes in use (`EXECUTION_MODE`). In a dry run, an approval passes every check but sends no order, and `positions` holds simulated holdings. The stop works in both modes. |
| Recommendation | A row in `recommendations`, for a buy or a sell. `pending`: waiting for a click. `approved`: accepted, with its order unfinished. `completed`, `rejected`, `expired`: no longer active. A pending row expires after 24 hours. |
| Active recommendation | One that is `pending` or `approved`. The database allows one per stock. |
| Order sweep | The step at the start of each scan that asks Schwab what became of each open order (`sweep_terminal_recommendations`). |
| Fill | Shares bought or sold by an order. An order can fill fully, partly or not at all. |
| `/resolve` | The Discord command that settles an order whose outcome is unknown. |
| Guard table | The checks every approval must pass (`risk/preflight.py`). |
| Share check | The guard that refuses to sell more shares than the account holds. In a dry run it uses the simulated positions. |
| Reconciliation | The existing report that compares live positions with the Schwab account. It changes nothing. |
| Ops alert | An operational message to Discord. It is saved first and sent again later if Discord is down. |
| Silenced | A position whose stop alert was rejected. It gets no new stop alert until it closes back above its stop. |
| Basis date | The day a position's stored share count and cost were last right: its purchase date, or the date of a later correction. |
| Analyst test | The [16-week test](2026-12-26-analyst-no-veto-preregistration.md) of whether the AI analyst's verdicts are useful. It freezes parts of the stock scan. |
| RSI/MACD rule | The existing sell rule. RSI measures how fast a price has risen; MACD measures fading momentum. |

The bot runs only on session days. It starts before the open, runs a stock scan at 09:35 and an ETF scan at 10:00 New York time, and exits about 30 minutes after the last one. Approval buttons work only while it runs.

## The Problem

**The bot almost never says sell.** Its only sell rule needs RSI above 70 and a bearish MACD on the same day, and then a SELL verdict from the analyst. A replay over the 39 stocks posted between 2026-08-22 and 2026-12-24 found the first condition true on 1 of 1,941 stock-days. Fourteen of those stocks fell 15% or more after their first post, and the condition was not met on any of them. One fell 62%.

**The existing buy and sell process has faults that the stop would inherit.** They were found by reading the code. No position has ever existed, so none has shown up in use:

*   A live buy is recorded when Schwab accepts the order, with the full share count at the scan price. An order that never fills leaves a position nobody owns.
*   A position is marked closed when a sell order is accepted. If the order never fills, the shares are still held but no longer watched.
*   In a dry run, a buy recommendation stays `approved`. A later sell alert for that stock is refused, and only a log line records it.
*   An unanswered sell alert is usually still active when the next scan runs, so the new one is refused.
*   Rejecting a sell blocks further sell alerts until RSI is 70 or below. A falling stock usually has a low RSI already, so the block would clear at the next scan.
*   Anyone who can click Reject on a sell alert can reject it. Approve checks who clicked; Reject does not.
*   An order interrupted by a crash stays unfinished in the database for good, and nothing reports it.
*   When Schwab refuses an order, or trading is halted, the bot says to approve again. The buttons no longer respond until the bot restarts.
*   Finishing an order and retiring its recommendation are separate steps. A crash between them blocks the stock for good.

**The stop has a cost.** In the same replay, a 20% trailing stop would have sold 15 of the 39 stocks, and 6 of those 15 were above their sale price on 2026-12-24. Stop sales tend to come together in market falls, so even many of them give few independent cases, and showing whether the stop pays could take years. The operator accepts that cost in exchange for a warning on large falls. The 20% level is a judgment, not a tested optimum.

The replay was a one-off. Its scripts and prices are not in this repository, so its figures explain the decision but cannot be checked from here.

## Goals

*   **Detect**: at each stock scan, judge every open stock position against its stop, using the last completed session's close. The check runs before the buy scan, so a slow or failed buy scan cannot delay it.
*   **Alert**: post one stop alert per stock per session while its stop is due, until it is approved, rejected, or the stock closes back above its stop.
*   **Respect a rejection**: after Reject, send no further stop alerts for that stock until it closes back above its stop. Then watch it again.
*   **Report what was not checked**: while stop alerts are on, each stock scan with open positions names every stock that is due or could not be checked. A missing price is reported as unknown, never as "not due".
*   **Record what happened**: a live position opens, shrinks or closes by the shares that filled. If an order cannot be read, the operator is told.
*   **Give every position a way out**: a position that no longer matches the account can be corrected or closed, with a recorded reason.

## Non-Goals

*   **Limiting a loss to 20%.** The check runs at stock scans, a price can gap overnight, and a sale waits for approval.
*   **Selling without approval.**
*   **Proving that the stop works.** The paper comparison monitors it in a separate design, and does not decide whether it stays.
*   **ETFs.**
*   **Stop orders held at Schwab.** They could sell without approval. Alternative D gives the reasons.
*   **Changing the RSI/MACD rule's conditions.** Faults it shares with the stop are fixed, and its alerts are limited to one per stock per session.
*   **Changing anything frozen for the analyst test**: the stock prompt, buy filters, analyst models, news sources, stock universe and schedule.

## Open Questions

None.

## Critical User Journeys (CUJs)

### CUJ 1: A position reaches its stop and is sold

*   **Given**: an open stock position whose highest close since purchase is $100, with stop alerts switched on.
*   **When**: the stock closes at $79 and the next stock scan runs.
*   **Then**: Discord shows a sell alert with the last close, the highest close, the stop price and the current price. The operator approves it and one sell order is sent. In live mode, the next order sweep after the fill records the sale and closes the position. In a dry run, the approval does both at once.

### CUJ 2: The operator does not answer

*   **Given**: a stop alert from the previous session that nobody has answered.
*   **When**: the next stock scan runs and the last close is still at or below the stop.
*   **Then**: a new alert replaces the old one, whose buttons no longer work. If the stock has closed back above its stop, the old alert is withdrawn and no new one is posted.

### CUJ 3: The operator rejects the alert

*   **Given**: a stop alert for a stock.
*   **When**: an authorized user clicks Reject, and the stock stays below its stop.
*   **Then**: no more stop alerts appear for that stock, but each summary still names it with its fall from the high. After it closes back above its stop, a later fall to the stop produces a new alert. The RSI/MACD rule is not affected.

### CUJ 4: The sale does not fill

*   **Given**: in live mode, an approved stop alert whose sell order ends without selling anything.
*   **When**: the next stock scan runs.
*   **Then**: the order sweep records that nothing sold. The position stays open, and the stop check in the same scan posts a new alert if the stop is still due and no alert was posted that session.

### CUJ 5: A price cannot be read

*   **Given**: an open position whose prices cannot be downloaded.
*   **When**: the stock scan runs.
*   **Then**: no alert is posted for it. The summary names it as unknown, with the reason. Other positions are checked as usual, and the buy scan continues.

### CUJ 6: A stock splits

*   **Given**: 5 shares held, and a 10-for-1 split that takes effect today.
*   **When**: the stock scan runs.
*   **Then**: no sell alert is posted by either rule, because the stored share count is wrong. The summary asks the operator to correct the position. After the correction, normal alerts resume, at the next session if a stop alert was already posted in this one.

## Technical Plan (Architecture)

### How the pieces fit

```text
STOCK SCAN (09:35 New York)
 |
 +- 1. Order sweep (live only; extended in Part 3)
 |      reads finished orders from Schwab
 |      -> finished buy:  open the position from its fills
 |      -> finished sell: record the sale, reduce or close the position
 |
 +- 2. Stop check (new)
 |      each open stock position
 |        -> price loader (new): completed sessions, plus every split
 |        -> stop rule (new): split / due / not due / unknown
 |        -> alert, or a line in the summary
 |
 +- 3. Buy scan (rules unchanged) -> posts
 |
 +- 4. Reconciliation with Schwab (unchanged)
 |
 +- 5. RSI/MACD sell check (skips a stock with an active stop alert,
        or one the stop check found to have split)
```

The ETF scan at 10:00 runs the order sweep too, but not the stop check.

### The stop rule

One function decides. It does no fetching and no writing.

*   **Highest close** = the largest of the purchase price and every close from the purchase date to the last completed session.
*   **Stop price** = highest close × (1 − `TRAILING_STOP_PCT` / 100). At the default of 20, that is highest close × 0.80.
*   **Due** when the last completed close is at or below the stop price. Exactly 20% below counts.

Including the purchase price means the first stop is never lower than 20% below cost.

The answer is the first of these that applies:

*   **Split.** The stock split after its basis date, so the stored share count and cost are wrong. The stop is not judged until they are corrected.
*   **Not due, bought too recently.** The stock was bought after the last completed session, so there is no close to judge yet.
*   **Unknown.** There is no usable close for the last completed session, or for the first session on or after the purchase date.
*   **Due** or **not due**, by the rule above.

If the download fails, the rule is not run and the caller reports the position as unknown.

The highest close is recalculated from price history at every check, not stored. A stored value would need correcting after every split.

### Prices

A new loader returns one named type, `DailyPrices`:

| Field | Content |
|---|---|
| `closes` | One entry per completed session from the purchase date: its date and close. Sessions come from the market calendar, so one that is missing from the download appears with an empty close. A close that is not a finite positive number is also stored as empty. |
| `splits` | The date and ratio of every split in the download, **including one dated today** |
| `through` | The last completed session, from the market calendar, so half days and holidays are handled |

At 09:35 today's session is unfinished, so its price is left out. Its split is not. Yahoo may already have restated the earlier prices for that split, and leaving it out would look like a large fall.

A failed or empty download raises one named error. There is no empty result that could be mistaken for "no fall".

Yahoo restates all earlier closes when a stock splits, but the stored purchase price stays as it was. The two can be compared only when no split lies between the basis date and today, which is why a split stops the rule. The operator's correction restores both the price and the share count.

The stop uses prices without dividends, because an ordinary dividend is not a loss.

### The stop check

The check runs straight after the order sweep and before the buy scan. *Decided by the author on 2026-12-28.* It uses prices only: no analyst, fundamentals or news. An error in it is logged and reported, and the scan continues. Recommendations past their 24 hours are expired first, so an old one cannot block an alert. The existing expiry later in the scan stays, so the buy scan sees the same rows as today.

For each open stock position, **the first row that applies decides**:

| Order | Situation | What happens |
|---|---|---|
| 1 | The stock split after its basis date | An unanswered sell alert of either kind is withdrawn. The summary asks for a correction. The RSI/MACD check skips the stock in this scan. |
| 2 | Unknown | Counted and named, with the reason. An existing alert is left alone. |
| 3 | Not due | An unanswered stop alert is withdrawn. A silenced stock is watched again. |
| 4 | Due, and an order for the stock is open or its outcome is unknown | Counted as waiting and named. |
| 5 | Due, and silenced | Counted and named, with its fall from the high. |
| 6 | Due, and a stop alert already reached Discord this session | Counted and named. |
| 7 | Due, but an approved recommendation or a pending buy exists for the stock | Counted as blocked and named. |
| 8 | Due, but the position is less than one whole share | Counted and named. The summary asks the operator to sell it in Schwab and close it with the correction script. |
| 9 | Due, anything else | A new alert replaces any unanswered sell alert for that stock. |

**Parts of a share.** The bot sells whole shares only. A split can leave 7.5 shares: the alert then offers 7, and 0.5 stays open after the sale. A position below one whole share gets no alert from either sell rule, because its button could never work.

A stock bought after the last completed session falls under row 3, but does not end a silence, because no close was judged.

After the check, a summary goes to Discord whenever stock positions are open. It gives the count for each situation and names every stock that split, is due or is unknown. A summary too long for one Discord message is sent as several, each its own ops alert.

**The alert.** It shows the last close, the highest close, the stop price, the current price, the purchase price, the gain or loss and the number of whole shares it would sell. It also says that its buttons work only while the bot runs, and that it expires after 24 hours. The current price comes from the same source as `/positions` (`fast_info.last_price`). If it cannot be read, the message says so, and the last close is stored as the recommendation's price.

**Replacing an alert** is one database transaction: expire the old unanswered sell alert, then create the new one. The transaction first checks again that the position is open and not silenced, because the operator may have clicked Reject or sold while prices were downloading. If the operator clicks Approve on the old alert first, that approval stands and no new alert is created. If the click comes later, it is refused.

The bot then tries for up to 10 seconds to remove the old message's buttons. Buttons that remain are still refused. If the new message cannot be posted, its record is expired and an ops alert is sent, so the next scan can try again. Both sell rules follow these steps.

**ETFs.** `positions` does not record what kind of asset it holds, so the check could not leave ETFs out. A new column records it, copied from the approved recommendation. A position with no recorded kind is reported as unknown.

**Settings.** `STOP_ALERTS_ENABLED` is off by default. While it is off, the check does not run. The percentage is `TRAILING_STOP_PCT`, default 20. Startup refuses a value that is not above 0 and below 100.

### Reject

Reject on any sell alert now makes the same authorization check as Approve, before anything is written. The reply names who rejected it.

What Reject silences depends on why the alert was posted. A new column on the recommendation records the reason: `stop` or `rsi_macd`. Rejecting a stop alert silences only the stop. Rejecting an RSI/MACD alert sets the existing `sell_blocked` flag, which the stop ignores. Both are cleared when a new position is opened, including for a stock held before. Adding shares to an open position leaves them as they are.

The rejection and the silence are saved in one transaction, so no new alert can slip in between them.

### One active recommendation per stock

*Decided by the author on 2026-12-27.* The database rule stays as it is. Four changes keep finished work from blocking a stop alert:

1.  **Dry run** (Part 1): the approval, the simulated buy or sale and the `completed` mark are saved in one transaction. There is no order to wait for.
2.  **Unanswered sell alerts** (Part 1) are replaced, as above.
3.  **Live orders** (Part 3): finishing an order also completes its recommendation, in one transaction.
4.  **`/resolve` with `confirmed_absent`** (Part 3): the recommendation is retired as `expired`. Today the order is closed but its recommendation stays `approved`, which blocks the stock for good.

**A refused order can be approved again** (Part 1). When Schwab refuses an order or trading is halted, the recommendation returns to `pending` and its buttons keep working. Buys and sells had the same fault.

The stop goes first. If an active alert for a stock has the reason `stop`, the RSI/MACD check skips it before calling the analyst.

**One RSI/MACD alert per session.** *Decided by the author on 2026-12-29.* The RSI/MACD check also skips a stock that already had an RSI/MACD alert this session, before calling the analyst. Repeated manual scans therefore cost no extra analyst calls once an alert is posted. That alert is not refreshed later the same day; the next session can replace it. A HOLD verdict posts no alert, so a later scan can still ask again.

### Recording live buys and sales when they fill

*Part 3. Decided by the author on 2026-12-29: record from order fills, and build this after the stop.*

Today both sides are recorded when Schwab accepts the order. After this change, a live order changes a position only when the order sweep reads its result. One transaction closes the order, records the trade, changes the position, completes the recommendation and saves any ops alert. A crash therefore leaves either all of it or none.

| Result | Buy | Sell |
|---|---|---|
| Accepted, still working | No position yet. The `approved` recommendation stops a second post, and the guard table refuses a second order. | The position stays open, and the open order stops a second alert. |
| Finished, shares filled | Record the trade and open the position with the filled shares at the average price paid. | Record the trade with its cost basis, so `/stats` and `/history` include it. Reduce the position, and close it at zero. |
| Finished, nothing filled | No position. | The position is unchanged. |
| Finished, fills cannot be trusted | No trade and no position. An ops alert names the order. | No trade, and the position is unchanged. An ops alert names the order. |

In every finished case the recommendation is completed. After an untrusted sale, a new alert is possible, but the share check refuses to sell shares the account no longer holds.

Rules for both sides:

*   **Trusted fills.** Fills are not used if the filled quantity is missing, if there are no execution prices, or if the executions differ from the filled quantity by more than 0.000001 shares. The last check is new; without it, an incomplete list would give a wrong average price. An order Schwab rejected outright is trusted as zero. When fills cannot be trusted, the operator checks Schwab and uses the correction script.
*   **Once per order.** An order with a trade already recorded under its Schwab id is not recorded again. This also covers any order placed by the older code.
*   **No recommendation.** A trade cannot be saved without one. Such an order is closed, no position changes, and an ops alert names it. The bot does not create orders like this today.
*   **More shares sold than stored.** The position closes, the trade records the shares sold, and an ops alert reports the difference. If no position is open, the trade is recorded without a cost basis, so `/stats` leaves it out, and an ops alert says so.
*   **Dates.** The trade stores the time of the first execution, and the purchase date is that time's New York date. Without a usable time, the trade stores the time of the sweep. The purchase date is then the later of the session the order was entered for and the last completed session. A buy can wait for weeks, so using the entry session alone could count highs from before the purchase.

**Replaced orders.** Schwab replaces an edited order with a new one. The bot acts once the status is `REPLACED`; while it is `PENDING_REPLACE`, the old order can still fill, so it is left open.

| Replacement | What happens |
|---|---|
| New order identified, old fills trusted | The old order's shares are recorded, then the new order is followed. A second fill on a buy adds to the position at a weighted average cost and keeps the first purchase date. |
| New order identified, old fills not trusted | The new order is followed, and an ops alert names the old one. Both count in full against the daily limit, which errs on the safe side. |
| New order not identified | The outcome becomes unknown, and an ops alert is sent. Nothing is recorded. The alert gives the steps: find the new order in Schwab and `adopt` its id with `/resolve`; if there is none, use `confirmed_absent` once nothing is left working. After that order finishes, use the correction script for shares the old order bought or sold. |

**Orders whose outcome is unknown.** `/resolve` offers three choices. `adopt` gives the order its Schwab id, and the next sweep records it like any other. `confirmed_absent` closes it and frees the stock. `keep_blocked` changes nothing.

**Orders interrupted by a crash.** The order sweep first moves any order left unsent for more than five minutes to "outcome unknown", using the existing `sweep_stale_pending_submits`, and an ops alert names it. `/resolve` can then settle it. Today only tests call that function.

**Orders that cannot be read.** If Schwab does not return an order, the sweep leaves it open and tries again at the next scan. One ops alert per scan names every such order, because a filled buy among them is not yet watched.

**Delay.** A live position appears or closes at the first sweep after the order finishes, which may be the 10:00 ETF scan or the next session. Until then `/positions` shows the earlier state, and `/reconcile` can report a difference that the next sweep removes.

### Correcting a position

Some positions cannot be put right automatically: after a split, after a sale made by hand in Schwab, or when fills could not be read. Reconciliation reports them but changes nothing.

A new script, `scripts/correct_position.py`, handles one position at a time:

| Command | Required | Optional |
|---|---|---|
| `create TICKER` | `--shares`, `--avg-cost`, `--purchase-date`, `--asset-type stock` or `etf`, `--reason` | `--basis-date` |
| `correct TICKER` | `--reason`, and at least one value to change | `--shares`, `--avg-cost`, `--purchase-date`, `--asset-type`, `--basis-date` |
| `close TICKER` | `--reason` | |

It shows the change first; `--apply` writes it. The rules:

*   **Basis date.** Unless given, it becomes today's New York date when a position is created or when its shares or average cost change. The operator is stating numbers that are right today.
*   **Silence.** `create` starts with neither rule silenced. `correct` leaves both as they are.
*   **Refusals.** It refuses while an order for the stock is open or its outcome is unknown; to create a position that is already open; to correct or close one that is not; numbers that are not finite and positive; a correction that changes nothing; a reason over 500 characters, which might not fit one Discord message; a date in the future; and a basis date before the purchase date.
*   **One transaction** changes the position, withdraws any unanswered sell alert for the stock, and saves an ops alert with the old values, the new values and the reason. The script runs outside the bot, so it cannot remove the old alert's buttons. A click on them is refused.

It works in a dry run too, and sets up the dry-run check of the stop. It records no trade, so a sale made by hand, or a bot order it had to correct for, does not appear in `/stats`.

### The analyst test

No prompt, filter, model, news source, universe or schedule changes. Four effects are disclosed:

*   **Buy posts move slightly later**, by about one price download per open stock position. No position is open today. The Risks table gives the worst case.
*   **A stock can be evaluated again after it is sold.** That can add observations to the test. A stock with an approved or pending sell alert from this session is still skipped for the rest of the session.
*   **One skip reason changes in live mode.** A stock with a working buy order is now logged as having an active recommendation instead of an open position. Neither kind of row is scored.
*   **Stop sales are listed.** `scripts/analyst_rule_report.py` lists stop sales recorded in `trades` since the test's first counted session, and marks simulated ones. The scoring method does not change.

### Order of delivery

*Decided by the author on 2026-12-29: the stop comes before the live recording.*

1.  **Part 1: repairs the stop needs in any mode.** Useful alone, since the RSI/MACD rule has the same faults.
2.  **Part 2: stop rule, price loader and alerts**, with the setting off.
3.  **Dry-run check.** Switch alerts on in dry run and complete the dry-run check in the Verification Plan. Approving needs trading enabled and a Schwab login even in a dry run, because it passes the guard table and fetches a quote. Posting alerts needs neither.
4.  **Part 3: record live orders when they fill.**
5.  **Live.** A separate decision by the operator. **Live mode must not be switched on before Part 3 is merged and the live checks in the Verification Plan are done.** Before the switch, close every simulated position with the correction script, because live mode would treat it as a real holding.

**Simulated sales and live figures.** Simulated and live trades share one table. A simulated trade has no Schwab order id. From Part 3, `/stats` and `/history` leave simulated trades out in live mode.

## Risks and Limits

| Risk or limit | Effect | Handling |
|---|---|---|
| Yahoo restates prices for a split but does not list it yet | A false alert that looks like a very large fall | The alert shows both prices, and a human must approve. Yahoo's behaviour on the morning of a split has not been verified. |
| A spin-off or special dividend | Looks like a fall | Not detected; the operator judges the alert |
| A missing close in the middle of the history | A high on that day would be missed | Accepted |
| The approval buttons work only while the bot runs | An alert can be approved until about 30 minutes after the last scan, and again after the next start until it expires at 24 hours | The alert says so, and an unanswered one repeats next session |
| Prices cannot be read for a stock that split, or stop alerts are off | The split is not noticed, and an RSI/MACD alert could offer the old share count | In live mode, reconciliation reports the difference; in a dry run nothing does |
| Live mode is switched on before Part 3 | Positions would still be recorded when an order is accepted | A delivery rule, not a check in the code |
| The scan is skipped or fails before the stop check | No stop is judged that session | The next stock scan judges it; `/scan` runs one by hand |
| A part-filled buy that is still working | Those shares are not watched until the order ends, which can take weeks | Reconciliation reports them. The operator can cancel the rest in Schwab, and the next sweep then records the shares. |
| Every price download times out | Each takes up to 10 seconds, so 40 positions could delay the buy scan by about 7 minutes. A stock scan still running at 10:00 makes the ETF scan skip that session. | Accepted; the check has no overall time limit, because it protects real holdings |
| The sell limit price is missed in a fast fall | The order ends unfilled at the close | The next session alerts again. The existing price, slightly below the bid, suits a stop for the same reason it suits the RSI/MACD rule: missing the sale costs more than a slightly lower price. |
| Buy Reject has no authorization check either | Anyone in the channel can reject a buy post | Outside this design |

## Alternatives Considered

"Decided by the author" marks a choice the author made directly. "Not selected" marks a proposal the author accepted by approving the section containing it.

### Alternative A: No loss exit

*   **Pros**: Nothing to build. It fits a long-term holding strategy and never sells just before a recovery.
*   **Cons**: Nothing tells the operator to sell a falling stock.
*   **Reason for Rejection**: Decided by the author on 2026-12-27, reversing the [decision of 2026-08-14](../plans/2026-08-14-codex-backlog-roadmap.md) (Finding 9). A warning on large falls is worth some lost return.

### Alternative B: Another kind of stop

The replay applied each stop to the same 39 stocks. It shows how often each one sells, not which performs best.

| Stop | Stocks sold | Median trading days to sale |
|---|---|---|
| Fixed, 8% below purchase | 19 | 16 |
| Fixed, 20% below purchase | 10 | 28 |
| **Trailing, 20% below highest close (selected)** | **15** | **26** |
| Trailing, 3 × average daily range | 29 | 23 |
| Close below the 200-day average | 23 | 2 |

*   **Pros**: A fixed stop needs no highest close. A stop based on daily range adapts to how much each stock normally moves.
*   **Cons**: A fixed stop does not protect gains. The daily-range and 200-day stops sold more than half the stocks in four months, and the 8% stop sold about half.
*   **Reason for Rejection**: Not selected. The 20% trailing stop covers both losses and gains with one setting.

### Alternative C: Sell automatically

*   **Pros**: Works when the operator is away, with no delay.
*   **Cons**: A wrong price or a software fault could sell a real holding with nobody checking.
*   **Reason for Rejection**: Decided by the author: real trades need approval.

### Alternative D: Keep a stop order at Schwab

*   **Pros**: Works during market hours when the bot is off, and reacts within the day.
*   **Cons**: A plain stop order becomes a market order when triggered, so the sale price has no lower limit. A stop-limit order sets one, but may then not sell in a fast fall. With either type, the bot would have to keep each order in step with the position and cancel it before any other sale.
*   **Reason for Rejection**: Not selected. Either type would sell without approval at the time of sale, and the project sends no market orders.

### Alternative E: Allow one active buy and one active sell per stock

*   **Pros**: An old or unsettled buy could not block a stop alert.
*   **Cons**: It weakens the database rule that prevents duplicate orders, and every check relying on that rule would need review.
*   **Reason for Rejection**: Decided by the author. The blocked case is rare, and the summary names it.

### Alternative F: Keep stop alerts in their own table

*   **Pros**: Leaves the recommendations table alone.
*   **Cons**: Needs a second approval path. Both sell rules could offer the same shares unless the tables were checked together.
*   **Reason for Rejection**: Decided by the author. A second approval path is more risk than a few small repairs to the existing one.

### Alternative G: Check stops after the buy scan

*   **Pros**: Buy posts keep their exact timing during the analyst test.
*   **Cons**: The buy scan is the slowest part of the bot and once took 33 minutes. The check would wait for it, although the close it uses is final before the scan starts.
*   **Reason for Rejection**: Decided by the author on 2026-12-28, reversing an earlier draft.

### Alternative H: A separate scheduled job for the stop check

*   **Pros**: Not affected by a scan that is skipped or fails early.
*   **Cons**: Needs its own lock and schedule, and must be kept out of the rule that shuts the bot down after its last scan.
*   **Reason for Rejection**: Not selected. Running first in the stock scan gives nearly the same protection.

### Alternative I: Read live positions from the Schwab account

*   **Pros**: Removes most of Part 3. Holdings would always match the account, including sales made by hand.
*   **Cons**: Schwab's holdings give no purchase date, so the highest close since purchase could not be worked out. They give no sale price, so `/stats` could not include the sale. They also mix in shares the bot did not buy.
*   **Reason for Rejection**: Decided by the author on 2026-12-29. The stop needs the purchase date. Reconciliation keeps comparing the two.

### Alternative J: Report only

*   **Pros**: The summary alone would need no alert, no buttons and no replacement step.
*   **Cons**: The operator would make every stop sale by hand in Schwab, then correct the position with the script.
*   **Reason for Rejection**: The author asked to be able to approve real sales from the alert.

### Alternative K: Keep recording positions when an order is accepted

*   **Pros**: Part 3 would not be needed.
*   **Cons**: A buy that never fills would be watched and offered for sale, and a sale that never fills would end the watch on shares still held.
*   **Reason for Rejection**: Not selected. The stop would be wrong in the cases where it matters most.

## Non-Functional Requirements

*   **Safety**: no new path sends an order. Every sale passes through the existing Approve button, its guard table and `_call_place_order`.
*   **Upgrade**: every database change adds a column, so existing rows are kept. Back up with `scripts/backup_db.py` before each merge.
*   **Rollback**: set `STOP_ALERTS_ENABLED=false`. Rolling back Part 3 while a live order is open needs a manual check, because the older code expects that order's position to be recorded already.

## Future Improvements

*   Show a warning on a buy post when the stop recently sold that stock.
*   Warn when holdings move closely together.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Each part is one pull request, in this order. Tests are written before the code they cover.

### Database changes

All four columns arrive in Part 1.

| Table | New column | Meaning |
|---|---|---|
| `recommendations` | `sell_reason TEXT` | `stop` or `rsi_macd`. Empty for buys and for older rows. |
| `positions` | `stop_silenced INTEGER NOT NULL DEFAULT 0` | 1 after a stop alert is rejected |
| `positions` | `asset_type TEXT` | `stock` or `etf`. Empty means not recorded, and the stop check reports the position as unknown. |
| `positions` | `basis_date TEXT` | The basis date. Empty means the purchase date (`entry_date`). |

Functions ending in `_tx` take an open connection and never open their own. Calling a function that opens its own connection from inside a write transaction would block.

### Part 1: Repairs the stop needs in any mode

#### 1. `database/models.py` (Modify)

*   **Proposed Changes**: Add the four columns to the table definitions and to the migrations, using the existing `ALTER TABLE` pattern.
*   **Why**: New and existing databases both need them.

#### 2. `database/queries.py` (Modify)

*   **Proposed Changes**:
    *   `create_recommendation` accepts `sell_reason`, default none.
    *   `record_buy_tx(conn, *, recommendation_id, ticker, shares, price, asset_type, order_id, limit_price, executed_at, purchase_date)` records the trade and opens or adds to the position. Creating an open position, including for a stock held before, clears `sell_blocked`, `stop_silenced` and `basis_date`. Adding shares keeps all three and the purchase date, and averages the cost.
    *   `record_sale_tx(conn, *, recommendation_id, ticker, shares, price, order_id, executed_at)` records the trade with `cost_basis` from the position's `avg_cost_usd`, and reduces the position, closing it at zero. It returns a message if more was sold than stored. With no open position it records the trade with an empty `cost_basis`, as today, and returns a message saying so.
    *   Both store `executed_at` as `YYYY-MM-DD HH:MM:SS` in UTC, like existing rows, because `/history` sorts it as text.
    *   `settle_simulated(conn, rec_id, *, side, ticker, shares, price, limit_price, instant)` calls one of the two with `order_id` empty, `executed_at` from `instant` and today's session as the purchase date. If a sale returns a message, it raises, so the approval is undone: the position changed after the guards read it. It takes `asset_type` from the recommendation, then moves the recommendation from `approved` to `completed`. It does not use `complete_recommendation`, which requires a finished Schwab status.
    *   `replace_sell_alert(db_path, *, ticker, sell_reason, price, reasoning, judged, confidence, instant)` runs in one immediate transaction and returns `SellAlertResult(rec_id, replaced_message_id, refused)`. It first refuses, changing nothing, with one of: `no_position`; `silenced` (`stop_silenced` for `stop`, `sell_blocked` for `rsi_macd`); `changed`, when the shares, cost or dates differ from `judged`, the position row the caller decided on; `already_posted` this session; `approved_exists`; `pending_buy`. Otherwise it expires any pending `SELL` row for the stock and inserts the new one, with `created_at` and `expires_at` set from `instant`.
    *   `withdraw_sell_alert_tx(conn, ticker, sell_reason=None)` expires a pending sell alert, of one reason or of any, and returns its message id. `withdraw_sell_alert(db_path, ...)` wraps it.
    *   `reject_sell_alert(db_path, rec_id, ticker, sell_reason, instant)` claims the recommendation as `rejected` and sets `stop_silenced` for `stop`, or `sell_blocked` for `rsi_macd` or an empty reason, in one transaction. It returns whether the claim succeeded.
    *   `clear_stop_silenced(db_path, ticker)`.
    *   `sell_alert_posted_this_session(db_path, ticker, sell_reason, instant)` uses `market_session_bounds_utc`. It ignores rows without a Discord message id, so an alert that failed to post can be retried.
    *   `get_active_recommendation(db_path, ticker)` returns the pending or approved row, or none.
    *   `has_blocking_order(db_path, ticker)` reports whether an order in `BLOCKING_ORDER_STATUSES` exists.
    *   `correct_position_tx(conn, action, ticker, values, reason, instant)` applies the rules under "Correcting a position", using `withdraw_sell_alert_tx` and `enqueue_ops_alert`. It returns the old values, the new values and whether an alert was withdrawn, and raises `ValueError` for each refusal.
    *   `create_position`, `update_position`, `upsert_position`, `close_position` and `create_trade` keep their signatures and share their SQL with the new functions. Part 3 leaves them without a production caller; it deletes those that only tests still use, and moves the tests to the new functions.
*   **Why**: A position must change in the same transaction as the recommendation behind it, so a crash cannot leave one updated without the other. The remaining functions let both sell rules repeat an alert once per session.

#### 3. `discord_bot/bot.py` (Modify)

*   **Proposed Changes**:
    *   In a dry run, both `_reserve` methods call `settle_simulated` inside their existing transaction, after the claim. A buy uses the approved share count and the post's price, with the limit stored separately. A sale uses the approved share count and the alert's price. These are today's prices. The separate dry-run calls to `_record_position` and `_settle_position` are removed.
    *   Both `_settle` methods return a refused recommendation to `pending` on the connection that marks the order `submit_failed`.
    *   Both `approve` methods call `self.stop()` only when the outcome is not `submit_failed`.
    *   `SellApproveRejectView.reject` calls `check_authorization` first and answers a refused click privately, as Approve does. It then calls `reject_sell_alert`. The reply names who rejected the alert, which rule is silenced and until when.
    *   `SellApproveRejectView` takes `sell_reason`, default none, and `build_view_for_recommendation` passes the stored one, so buttons still work after a restart. `send_sell_recommendation` passes it too.
    *   `retire_sell_message(message_id)` removes the buttons from an old alert. It gives up after 10 seconds, logs a failure and never raises.
*   **Why**: Simulated positions must not half-finish, a refused order must be repeatable, Reject must be protected and know which rule it silences, and a replaced alert should not keep buttons that no longer work.

#### 4. `main.py` (Modify)

*   **Proposed Changes**: After the existing `sell_blocked` branch, so that its reset still runs, and before calling the analyst, the RSI/MACD check skips a position below one whole share, and a stock with a blocking order, an active recommendation whose reason is `stop`, or an RSI/MACD alert already posted this session. It posts through `replace_sell_alert` with reason `rsi_macd` and passes any replaced message id to `retire_sell_message`. If the new message cannot be posted, it expires the new recommendation with `claim_recommendation(db_path, rec_id, 'expired')`, which changes only a pending row, and sends an ops alert.
*   **Why**: An unanswered sell alert must not block the next one, and repeated scans must not spend analyst calls on a stock already alerted.

#### 5. `scripts/correct_position.py` (Create)

*   **Proposed Changes**: The commands under "Correcting a position", as a thin layer over `correct_position_tx`. Without `--apply`, it runs the same function inside `immediate_transaction`, prints the returned values and calls `conn.rollback()` before leaving the block. Like `scripts/backfill_screen_price.py`, it accepts `--db` and stops with a clear message if the new columns are missing. The preview takes the write lock briefly, so it can fail while the bot is writing; it then says to try again.
*   **Why**: No command corrects a position today, although reconciliation asks the operator to. Running the real change and undoing it keeps the preview and the result the same.

#### 6. Tests for Part 1

*   `tests/test_sell_path_repairs.py` (Create): a dry-run buy followed by a sell alert for the same stock; a failure while recording a simulated trade that also undoes the approval; an unanswered RSI/MACD alert replaced at the next session; a second scan in one session that posts no RSI/MACD alert and makes no analyst call; an alert that failed to post and is retried; a click on a replaced alert refused; each refusal of `replace_sell_alert`, including a Reject just before it; a buy and a sale approved again after a refused order, with `view.is_finished()` false after `submit_failed` and true after `submitted` and `submit_unknown`, because calling the button's function directly works even on a stopped view; 7.5 shares sold as 7, leaving 0.5; 0.5 shares getting no RSI/MACD alert; a simulated sale undone when its position was closed meanwhile; a reopened position with its flags cleared, and one with added shares keeping them; an unauthorized Reject that changes nothing.
*   `tests/test_correct_position.py` (Create): preview writes nothing and shows what `--apply` then does; a database without the new columns; create, correct and close; each refusal; the default basis date; both flags after each command; the old alert withdrawn; the correction stored as an ops alert.
*   `tests/test_db_migrations.py`, `tests/test_positions.py`, `tests/test_sell_scan.py` (Modify): the new columns on an older database, the cleared flags and the sell reason.
*   These existing assertions change, because a dry-run approval now ends as `completed`:

| Test | Today | After |
|---|---|---|
| `tests/test_approval_ledger.py:330` | `approved` | `completed` |
| `tests/test_sell_approval_ledger.py:330` | `approved` | `completed` |
| `tests/test_sell_buttons.py:121` | `approved` | `completed` |
| `tests/test_persistent_views.py:142` and `166` | `approved` | `completed` |

The dry-run `cost_basis` test (`tests/test_sell_buttons.py:229`) stays, and now covers `settle_simulated`. `tests/test_discord_buttons.py` and `tests/test_kill_switch_wiring.py` should pass unchanged, because the view's new argument has a default.

### Part 2: Stop rule and alerts

#### 7. `market_time.py` (Modify)

*   **Proposed Changes**: Add `last_completed_session(instant=None) -> date`, the most recent session whose close is at or before the instant, and `sessions_between(start, end) -> list[date]`, inclusive at both ends and empty when `start` is after `end`.
*   **Why**: The check must ignore today's unfinished price, including on half days, and must notice a session missing from the download. Part 3 also uses the first function when an order has no execution time.

#### 8. `screener/daily_prices.py` (Create)

*   **Proposed Changes**:
    *   `DailyPrices(closes, splits, through)`, frozen. `closes` is a tuple of `(date, float or None)`, `splits` a tuple of `(date, float)` and `through` a date, in date order.
    *   `fetch_daily_prices(ticker, purchase_date, instant=None)` downloads through `_fetch_window` in `research/outcomes.py`. The download starts at the earlier of the purchase date and `through`, so it is not empty for a stock bought today. It ends at the day after the current New York date, because `_fetch_window` excludes its end date and today's split must be included.
    *   It raises `PricesUnavailable` for a failed or empty download, or for a split ratio that is not a finite positive number. Yahoo's 0 in the split column means no split and is skipped.
*   **Why**: One loader serves this design and the paper comparison. A named error keeps a failed download from being read as "no fall".

#### 9. `risk/trailing_stop.py` (Create)

*   **Proposed Changes**: `evaluate_stop(*, purchase_price, purchase_date, basis_date, prices, stop_pct)` applies "The stop rule" in its stated order. `stop_pct` is a percentage, as in the setting: 20.0, not 0.20. It returns a frozen `StopResult`:

| Field | Content |
|---|---|
| `state` | `split`, `unknown`, `not_due` or `due` |
| `reason` | A short sentence for the summary |
| `judged` | True when a completed close was compared with the stop |
| `highest_close`, `highest_date` | Empty unless judged. The date is the purchase date when the purchase price is the highest. |
| `stop_price`, `last_close`, `last_date` | Empty unless judged |
| `split_factor` | The product of the splits after the basis date, up to and including today; 1.0 if none |

*   **Why**: With no network, database or clock, the rule can be tested without mocks.

#### 10. `screener/positions.py` (Modify)

*   **Proposed Changes**: Move the existing `fast_info.last_price` read into `fetch_last_price(ticker)`, which returns nothing if the price cannot be read. `get_position_summary` calls it and keeps its fallback to the stored price.
*   **Why**: The alert and `/positions` should use one price source.

#### 11. `risk/stop_check.py` (Create)

*   **Proposed Changes**: `run_stop_check(bot, config, instant=None)` returns the set of stocks it found to have split.
    *   It skips positions whose `asset_type` is `etf`. It reports a position as unknown, with the reason, when `asset_type` is empty, when `PricesUnavailable` is raised, or when any other error occurs while checking it. The remaining positions are still checked.
    *   It applies the situation table in its stated order. Row 1 withdraws either kind of alert; row 3 withdraws only `stop`, and calls `clear_stop_silenced` only when `judged` is true. `has_blocking_order` decides row 4, `stop_silenced` row 5, `sell_alert_posted_this_session` row 6 and `get_active_recommendation` row 7.
    *   Row 9 calls `replace_sell_alert`. If that refuses, `silenced` is counted under row 5, `already_posted` under row 6, `approved_exists` and `pending_buy` under row 7, `changed` under row 2 with the reason "the position changed during the check", and `no_position` is left out.
    *   The stored reasoning reads, for example: "Last close $79.00 on 2027-01-08 is 21.0% below the highest close, $100.00 on 2026-12-30. Stop price $80.00."
    *   After replacing or withdrawing an alert, it passes the returned message id to `retire_sell_message`. If the new message cannot be posted, it expires the new recommendation with `claim_recommendation(db_path, rec_id, 'expired')`, which changes only a pending row, and sends an ops alert.
    *   It splits the summary with `_chunk_message` from `discord_bot/bot.py` and sends each piece through `send_ops_alert`. Downloads use `asyncio.to_thread`.
*   **Why**: In its own module, the check can be tested without running a scan.

#### 12. `main.py` (Modify)

*   **Proposed Changes**: In `_run_scan_locked`, when `STOP_ALERTS_ENABLED` is on, call `expire_stale_recommendations` and then `run_stop_check`, straight after the order sweep and before the research marks, inside their own `try`, like the steps beside them. Keep the existing expiry call where it is: moving it would let a post that expires during the research marks block its stock for the frozen stock scan. An error is logged and sent as an ops alert. The RSI/MACD check skips the stocks it returned; if the check is off or failed, that set is empty.
*   **Why**: The check needs the sweep's results but should not wait for the research marks or the buy scan. An error in it must not stop the scan.

#### 13. `discord_bot/bot.py` and `discord_bot/embeds.py` (Modify)

*   **Proposed Changes**: Add `send_stop_alert(*, rec_id, ticker, result, current_price, entry_price, shares)`, which returns the message id, and `build_stop_embed`, showing the fields listed under "The alert". The title is "Trailing stop reached", because a stop can also sell at a gain. The view gets `sell_reason='stop'`, and the last close as its price when `current_price` is empty.
*   **Why**: The existing sell message requires an RSI value and does not explain a stop.

#### 14. `config.py` and `.env.example` (Modify)

*   **Proposed Changes**: Add `STOP_ALERTS_ENABLED` (default false) and `TRAILING_STOP_PCT` (default 20.0). `validate()` refuses a percentage that is not above 0 and below 100.
*   **Why**: The feature must start switched off, and an impossible percentage must not run.

#### 15. `scripts/analyst_rule_report.py` (Modify)

*   **Proposed Changes**: List sell rows in `trades` whose recommendation has `sell_reason = 'stop'` and whose `executed_at`, as a New York date, is on or after the test's first counted session. Mark a row as simulated when its `order_id` is empty. The query runs inside the script's existing `try`, so an older database still gets the clear message. Before the first counted session, the report prints what it prints today. `research/analyst_rule.py` does not change.
*   **Why**: A `completed` recommendation may belong to an order that sold nothing. Only `trades` shows that a sale happened.

#### 16. Tests for Part 2

*   `tests/test_trailing_stop.py` (Create): closes just above, exactly at and just below 80% of the high; the purchase price as the high; a high more than three months old; a stock bought today; a split after the basis date, on it, before it and dated today; a split together with a missing last close; a missing first or last close; an ordinary dividend.
*   `tests/test_daily_prices.py` (Create): today's price left out and today's split kept; a half day; a session missing from the download; a price that is not finite; a stock bought today; the New York date used when the host's date differs; an empty and a failed download. No network.
*   `tests/test_stop_check.py` (Create): every row of the situation table, and pairs of rows that apply together; each refusal of `replace_sell_alert`; alerts on two consecutive sessions; a second scan in one session; Reject, recovery and a new alert; a Reject while prices are downloading; a failed post retried; no current price; an ETF ignored; a position with no recorded asset type; a position made by the correction script and then judged; a long summary sent in several messages with every stock named; a split stock skipped by the RSI/MACD check; an old pending buy that no longer blocks; an error in the check that leaves the buy scan running; the check running before the buy scan.
*   `tests/conftest.py` (Modify): keep `STOP_ALERTS_ENABLED` off unless a test turns it on. `Config()` reads the developer's `.env`, so scan tests would otherwise change once the setting is on there.
*   `tests/test_market_time.py`, `tests/test_config.py`, `tests/test_embeds.py`, `tests/test_persistent_views.py`, `tests/test_sell_scan.py`, `tests/test_positions.py`, `tests/test_analyst_rule.py` (Modify): the calendar functions, settings, message, restored buttons, the stop taking priority, the shared price read, and the report lines, including a simulated sale and no counted session.

### Part 3: Record live orders when they fill

#### 17. `schwab_client/order_payload.py` (Modify)

*   **Proposed Changes**:
    *   Receive `_untrustworthy_fill` from `main.py` as `untrustworthy_fill`, and add the check that execution quantities add up to the filled quantity within 0.000001 shares.
    *   Add `extract_fill_time(payload)`, which returns the earliest `orderActivityCollection[].executionLegs[].time` as a UTC time, or nothing if it is missing or unreadable. The field name is an assumption until the live check in the Verification Plan.
    *   Remove `PENDING_REPLACE` from `_REPLACEMENT_STATUSES`, so an order in that status reads as still open.
*   **Why**: These rules read broker data, and this module holds the others.

#### 18. `database/queries.py` (Modify)

*   **Proposed Changes**:
    *   `settle_finished_order(conn, order_id, fill_time, instant)` applies the "shares filled" and "nothing filled" rows of the recording table and the rules below it. It uses `record_buy_tx` and `record_sale_tx` at the average price paid, with `asset_type` from the order's recommendation. When `fill_time` is empty it applies the fallback dates, from `orders.intended_session_date` and `last_completed_session(instant)`. It returns a message when the operator needs to know something. It is called only for trusted fills, and it does not touch the recommendation.
    *   `complete_recommendation_tx(conn, rec_id, broker_status)` holds the present checks and update. `complete_recommendation` wraps it.
    *   `adopt_replacement` calls `untrustworthy_fill` for the old order with the status `cancelled`, which it already writes. If the fills are not trusted, it closes the old order with `mark_order_terminal_unobserved` instead of `observe_fills`. It still follows the new order.
    *   `resolve_order_manually` with `confirmed_absent` also moves the order's `approved` recommendation to `expired`.
    *   `get_trade_stats` and `get_closed_trades` accept `live_only`, default false, which leaves out trades without an `order_id`.
*   **Why**: One place decides what a finished order does to a position, and every write can join the sweep's transaction.

#### 19. `main.py` (Modify)

*   **Proposed Changes**:
    *   `_apply_broker_status` does all its work in one `immediate_transaction`, not `get_cursor`, and returns whether it completed a recommendation. The write lock comes before the reads, so the bot and the correction script, or two overlapping bots, cannot both act on the same old values. It reads the order row again first, and stops if its status is no longer open.
    *   For a finished order it stores the fills, calls `settle_finished_order` if they are trusted, and calls `complete_recommendation_tx` either way. It passes `payload["status"]` (Schwab's word, such as `FILLED`), not `update.status` (ours, such as `filled`), which the check refuses.
    *   When `map_broker_status` itself answers `submit_unknown`, because the reply names no usable new order, it marks the order as today and saves an ops alert.
    *   After `adopt_replacement` it reads the old order again: if its fills were stored, it calls `settle_finished_order`; if it is `submit_unknown` or its fills were not trusted, it saves an ops alert. It saves every message with `enqueue_ops_alert` on the same connection.
    *   After its dry-run check and before reading the open orders, the sweep calls `sweep_stale_pending_submits` and saves an ops alert naming any orders it moved.
    *   The sweep saves one ops alert naming the orders it could not read or could not apply.
    *   Both scans call `_drain_ops_outbox` straight after the sweep, even if the sweep failed. The sweep's arguments do not change.
*   **Why**: A closed order is never read again, so its position, recommendation and alert must be saved with it. Saved alerts are sent at once, and retried if Discord is down.

#### 20. `discord_bot/bot.py` (Modify)

*   **Proposed Changes**: An accepted live buy no longer calls `_record_position`, and the reply says the position appears after the order fills. An accepted live sale no longer calls `_settle_position`, and the reply says the position closes after the sale is confirmed. Both methods then have no caller and are deleted. `/stats` and `/history` pass `live_only` in live mode.
*   **Why**: The buttons are where live positions are recorded too early.

#### 21. `scripts/check_fill_payload.py` (Create)

*   **Proposed Changes**: Given a Schwab order id, read the order with `fetch_order` and print the status, filled shares, average price, fill time and whether the fills would be trusted. It sends and stores nothing, and does not print the account number or the raw reply.
*   **Why**: The fill rules must be checked against real Schwab data before live mode depends on them.

#### 22. Tests for Part 3

*   `tests/test_order_settlement.py` (Create): for each side, a full, partial, empty and untrusted fill; executions that do not add up; a rejected order; a replaced order with trusted and untrusted fills, the second counting twice against the daily limit; a replacement that cannot be identified, both when the reply names none and when `adopt_replacement` refuses it, each with an alert; an order already settled by another process; a sale with no open position; `PENDING_REPLACE` left open; a repeated sweep; an order whose trade the older code already recorded; an order with no recommendation; more shares sold than stored; a sale visible in `/stats`, and a simulated one left out in live mode; a missing execution time; a failure at each step that undoes the whole transaction; an alert saved although Discord is down; one alert for several unreadable orders; an order interrupted by a crash that `/resolve` can then settle; `adopt` followed by a sweep; `confirmed_absent` freeing the stock.
*   `tests/test_check_fill_payload.py` (Create): the printed values, and no account number in the output.
*   `tests/test_approval_ledger.py:383-391` (Modify): an accepted live buy records no position and no trade.
*   `tests/test_sell_approval_ledger.py:194-203` (Modify): an accepted live sale leaves the position open. Its `cost_basis` check moves to `tests/test_order_settlement.py`.
*   `tests/test_order_status_sweep.py` (Modify): the payload in `test_a_replaced_order_follows_the_chain_and_does_not_complete` has no `filledQuantity`, so it now counts as untrusted. Give it one, and cover the untrusted case separately.
*   `tests/test_resolve_command.py` (Modify): the retired recommendation.
*   `tests/test_order_replacement.py`, `tests/test_order_status_mapping.py`, `tests/test_database.py`: run as checks. Change them only where they expect `PENDING_REPLACE` to be followed.

### Documentation

Each file is updated in the part that changes the behaviour it describes.

| File | Change | Why |
|---|---|---|
| `CLAUDE.md` | Scan flow, module table, sell rules, recording on fill, new columns, settings, scripts and test list. Its note that sell pricing "becomes wrong if the sell trigger stops being a momentum exit" gains the reason it also suits a stop. | It is the maintained description of the system |
| `README.md` | Stop alerts, settings, the correction script and the steps before live mode | Operator guide |
| `docs/superpowers/plans/2026-08-14-codex-backlog-roadmap.md` | Mark Finding 9 as reversed on 2026-12-27, linking to this design (Part 2) | It still says no stop will be added |

### Verification Plan

*   **Unit tests**: `.venv/Scripts/python.exe -m pytest -q` passes for each part, locally and in CI on Python 3.11 and 3.12.
*   **Tests that can fail**: for each repair and each edge of the stop rule, break the code on purpose and confirm that a test fails.
*   **Frozen settings**: `test_the_stock_prompt_is_the_registered_one` passes without being edited.
*   **Database copy**: on a copy made with `scripts/backup_db.py`, run the migration (Part 1). For Part 2, add a simulated position to the copy and run one stop check with a stand-in bot, so that nothing is posted to Discord.
*   **Review**: Codex reviews each part before merge, and reviews its fixes again.
*   **Dry-run check, after Part 2**: with `STOP_ALERTS_ENABLED=true`, `EXECUTION_MODE=dry_run`, trading enabled and a current Schwab login, create two simulated stock positions with `scripts/correct_position.py`. Give each an average cost more than 25% above the stock's last close, so that both are due, and a purchase date before the last completed session. Reject one alert and confirm that no stop alert is posted for it at the next session. Approve the other and confirm that the position closes. Then close the first with the script.
*   **Live checks, after Part 3 and before live mode**: the operator buys and then sells one low-priced share by hand in Schwab. Run `scripts/check_fill_payload.py` on both orders and confirm the shares, price and fill time against the Schwab app. If the time is missing, correct the field name or accept the fallback dates. Then close every simulated position.
*   **First live orders**: after the first live buy and the first live sale, confirm that the position and trade match the account.

--------------------------------------------------------------------------------

*Drafted with EGM*
