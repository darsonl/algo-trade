# Preregistration: the analyst without a veto

**In force from the first stock session run by this code.** No date is written here: the
start is read from the rows, as the first session with a stored prompt. Scored by
`research/analyst_rule.py`; report: `scripts/analyst_rule_report.py`. Replaces
`2026-09-16-analyst-necessity-preregistration.md`, which fired;
see `reviews/2026-12-26-analyst-necessity-result.md`.

## 1. The change

**Stocks:** a candidate that passes both gates is posted, whatever the analyst says.
The analyst is still called, and its verdict is recorded and shown on the post.
The setting is `ANALYST_STOCK_VETO`, false by default.

**ETFs keep the veto.** They have no technical gate, so the analyst is their only
filter; without it every ETF would be posted. The old result says nothing about ETFs.

## 2. The question

> **Null: the veto stays off.** It comes back only on evidence that the analyst's BUYs
> beat what it would have stopped.

Same arms and measure as before: among stocks with `technical_verdict = 'passed'`, the
1-week excess return versus SPY.

| Arm | Definition |
|---|---|
| **A** | `analyst_signal = 'BUY'` |
| **B** | `analyst_signal IN ('HOLD', 'SKIP')` |

The spread is now **A minus B**: positive means the analyst helps.

## 3. The rule

One look, at **16 weekly observations**. The veto returns if both hold:

1. mean weekly spread **>= +1.0pp**;
2. a two-sided 90% **t-interval** over the weeks excludes zero.

Otherwise it stays off and the question is closed until a new registration.

- A weekly observation is the mean of that ISO week's session spreads. A session needs
  both arms; a week needs **at least 3** such sessions.
- One look, because three looks raise the false-positive rate.
- A t-interval, because a bootstrap over few weeks is too narrow.
- Simulated chance of firing, at the observed weekly sd of 2.72pp:

| True effect | 0 | 1pp | 2pp | 3pp |
|---|---|---|---|---|
| Fires | 4% | 39% | 87% | 99% |

Weeks share most of their stocks, so the real error rates are somewhat worse.

## 4. What changes with it

All of it lands before the first counted session, because each part changes what the
analyst sees or how rows are sampled:

- **P/E direction label corrected**, and **days to earnings always stated** (patches in
  `HANDOFF-2026-12-13.md` §3).
- **Today's date** in the stock prompt.
- **A horizon** in the stock prompt: "over the next five trading days". The verdict is
  scored at one week but the prompt never says so.
- **The prompt's wording is part of the analyst cache key**, so a verdict given to the
  old prompt is never reused, and cache hits are now labelled.
- **Full prompt text stored** with each fresh verdict. The hash alone cannot be replayed,
  and the EPS trend is stored nowhere.
- **An analyst failure, spent quota or failed news fetch no longer stops a post.** The row is recorded with
  no signal, belongs to neither arm, and is counted in the report.

With every passer posted, both arms are hidden from the next session alike, which
removes the sampling bias in the old design.

## 5. Commitments

- Only 1w stock results decide. 1m, 3m, 6m, ETFs and subgroups are reported only.
- Rows with a missing mark and cache hits are excluded and counted, never imputed. So
  are rows from a model or gate setting outside §6.
- A mark still missing 21 days after its week ends is treated as missing for good, and the
  verdict is the one first announced: a mark recovered later cannot change it.
- A stock counts once per session, by its first fresh verdict.
- The report withholds the spread until the 16th week.
- Nothing before the first counted session counts.
- The report also shows the mean excess by stock name and arm, and the spread with the largest week removed.
  Neither can change the verdict.
- A change to anything in §6 ends this registration.
- The scan posts an ops alert when the 16th week is complete, and repeats it weekly, so
  the look is not missed.

## 6. Frozen parameters

```
stock prompt           stock_prompt_version() =
                       e7647574d89941b5601f55da07b271465055995a0e448ad2e2dcea3eb6777a9b
gate_config_json       {"max_forward_pe": 35.0, "max_rsi": 70.0,
                        "min_dividend_yield": 0.0, "min_earnings_growth": 0.05}
analyst chain          gemini-3.1-flash-lite -> gemini-3.7-flash -> deepseek-flash
                       daily limits 450 / 18 / 18
news chain             finnhub -> alpha_vantage -> yfinance
universe               TOP_SP500_COUNT=50, dedupe cik-v1
schedule               stocks 09:35, ETFs 10:00, America/New_York
```

## 7. Choices made by the operator, 2026-12-26

- **Horizon wording:** "over the next five trading days", matching how it is scored. The
  prompt is mostly valuation data, which says little about one week; accepted.
- **Universe stays at 50.** Weeks therefore share most of their stocks (§3).
