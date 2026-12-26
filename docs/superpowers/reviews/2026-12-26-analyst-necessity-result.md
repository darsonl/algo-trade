# Result: the analyst-necessity rule fired at its first checkpoint

Scored 2026-12-26 against `specs/2026-09-16-analyst-necessity-preregistration.md`.

> **Measures** the analyst's BUY/not-BUY decision among candidates that passed both
> gates, at one week, versus SPY; NOT the profitability of the deployed strategy.

## Verdict

**The rule in §3 fired at 8 weekly observations.** The registered action (§3.2) is
that the analyst stops vetoing. `ANALYST_STOCK_VETO=false` does that, under a new
registration (`specs/2026-12-26-analyst-no-veto-preregistration.md`).

| Checkpoint | Mean weekly spread (B - A) | Bootstrap 90% | >= +2.0pp | Excludes 0 | Fires |
|---|---|---|---|---|---|
| **8 weeks** | **+2.13pp** | +0.66 to +3.75 | yes | yes | **yes** |
| 12 weeks | +1.24pp | +0.11 to +2.47 | no | yes | no |
| 16 weeks | not reached | | | | |

All 14 weeks available: +0.77pp (-0.32 to +1.95). 14 is not a checkpoint and decides
nothing.

**It was scored late.** The 8-week checkpoint was passed in November and nobody
looked, so this verdict was read with weeks 9-14 already visible. The table applies
the rule as written; it does not use the later weeks to overturn it.

## Weekly spread, pp

| ISO week | 38 | 39 | 40 | 41 | 42 | 43 | 44 | 45 | 46 | 47 | 48 | 49 | 50 | 51 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Spread | -2.16 | +2.08 | +0.01 | +7.62 | +1.69 | +3.54 | +1.92 | +2.38 | -0.19 | -1.22 | -0.29 | -0.55 | -2.24 | -1.82 |
| Sessions | 3 | 5 | 5 | 5 | 4 | 5 | 5 | 5 | 4 | 3 | 4 | 5 | 4 | 3 |

## The arms, per observation (1w excess, pp)

| Through | Arm | n | Names | Median | IQR |
|---|---|---|---|---|---|
| 8 weeks | A, BUY | 144 | 30 | -0.99 | -5.06 to +3.31 |
| 8 weeks | B, stopped | 296 | 35 | +1.60 | -0.96 to +4.85 |
| 12 weeks | A, BUY | 195 | 33 | +0.16 | -3.12 to +3.89 |
| 12 weeks | B, stopped | 510 | 38 | +1.53 | -0.82 to +4.23 |

**Excluded:** cache hits, 24 rows through week 8 and 46 through week 12. `cache_hit` was
never set by the scan, so they are identified by having a signal but no provider; 189
of the 190 such rows match an earlier verdict on the same headlines. Including them
gives +2.10pp at 8 weeks, and the same verdict. No other row was excluded: every passer
was marked, under one gate configuration equal to §4.1. Sessions dropped for an empty
BUY arm: 2026-10-13 and 2026-11-10.

The models that answered were the three in the §4.1 chain. The rest of §4.1 (news
chain, universe, schedule) was compared with current settings, not session by session.

## How strong is it?

Weak, and enough to fire. All of these are true:

- **One week carries it.** Without week 41 the first-8 mean is +1.35pp, below the
  threshold. No split or pricing error was found there: the BUYs were heavy in SNDK,
  STX and MU, which fell.
- **A t-interval is wider** than the registered bootstrap: +0.25 to +4.02 at 8 weeks,
  and at 12 weeks (-0.12 to +2.59) it no longer excludes zero.
- **It reversed.** Weeks 9-14 average -1.05pp.
- **Few names.** The same ~50 stocks are screened daily, so weeks share their members
  and are less independent than §2 assumed.

It does not show that the analyst's reasoning is bad, nor that the harm persists.

## Defects found in the registration

1. **§3.2's follow-up cannot work.** It says to reconsider if "the spread does not
   close" after removal. The spread compares verdicts with later returns; removing
   the veto does not change either.
2. **The 2.0pp floor halves the power.** With a true effect of exactly 2pp the
   observed mean falls below 2.0 half the time.
3. **A BUY hides the stock from the next session.** The post is still live at 09:35 ET
   the next day, so 177 of 243 recommended stocks (73%) were recorded as
   `skipped_active_recommendation`. Stopped stocks are never skipped, so the arms are
   sampled at different rates.
4. **§3.2 expected ~17 posts a session.** The same blocking makes it about 8 (max 18),
   simulated from the recorded passers; today it is 3.6.
5. **Nothing announces a checkpoint.** That is why this one was missed.
6. **Cache hits were never labelled**, so §5's exclusion could not be applied as written.
