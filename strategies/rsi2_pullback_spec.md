# Connors RSI(2) pullback plugin spec (draft for review)

Status: **draft, not committed, not reviewed.** Written 2026-12-16 for Kryso's review. The plugin
(strategies/rsi2_pullback.py), its tests (tests/test_rsi2_pullback.py) and a first timeframe sweep
(baselines/rsi2_sweep_2026-12-16.json) exist, uncommitted. Items marked **decided** restate rules
already set. Items marked **proposed** are suggestions. Items marked **open decision** are not settled
and are collected in section 19.

This is the third strategy spec in the spec-to-plugin workflow, after Strategy001 (short-term
moving-average cross) and Turtle System 1 (trend-following breakout). Connors RSI(2) represents the
**mean-reversion / pullback family**: buy a short dip inside a long uptrend, sell the bounce. As with
Turtle, the daily candle of the source becomes a timeframe setting (Kryso's direction, 2026-12-16).

Labels used on every rule: **source** = in the published Connors rules; **adapted** = changed from
them for this project; **proposed** = added by us because the source has none.

## Contents

1. Identity and thesis
2. Market and timeframes
3. Entry and max age
4. Invalidation (required)
5. Exits
6. Risk hints
7. Parameters table
8. Evaluation and fill timing
9. Re-entry and scaling
10. Evidence fields
11. Library card
12. Attribution
13. Visibility
14. Long-only adaptation record
15. Source rules as written (paraphrased)
16. Plugin contract mapping
17. Engine requirements
18. Trading mode and paper-only rule
19. Open decisions
20. Draft machine-readable manifest
21. Conventions applied

## 1. Identity and thesis

| Field | Value | Origin |
| --- | --- | --- |
| strategy_id | connors-rsi2-pullback-long (proposed; no version tag in the ID) | adapted |
| strategy_version | "1" (proposed) | proposed |
| Name | Connors RSI(2) pullback (close above SMA 200, RSI(2) dip, exit above SMA 5) | source name |
| Family | Mean reversion, pullback in an uptrend | source |
| Thesis | In a long uptrend, a sharp short-term dip tends to snap back within a few candles; buy the dip and sell the bounce. | adapted |

Versioning (**decided** 2026-12-16, Kryso, the corrected rule): a tunable parameter only gets a version
number after it has been validated. Changing parameters to function at a different timeframe is a
configuration revision, not a version bump. If a better tuning is found for a configuration revision,
that better tuning is a version bump. The entry thresholds 5 and 10 are both source variants, so they are
configuration revisions of strategy_version "1" too.

Configuration revision beside the signal ID (**decided** 2026-12-16): every signal carries
configuration_revision = "cfg1-" plus the first 16 hex digits of SHA-256 of the effective parameters as
sorted, compact JSON (the same scheme as Turtle S1). The signal ID formula is unchanged.

## 2. Market and timeframes

| Field | Value | Origin |
| --- | --- | --- |
| Symbols | XRP-USD | adapted (source: stocks and stock indexes) |
| Market type | spot, long-only entries | adapted (source also has a short mirror) |
| Source timeframe | 1d | source |
| Primary timeframe | configuration parameter: 15m, 1h, 4h or 1d; default 1d | adapted |
| Lookbacks | counted in candles of the primary timeframe (SMA 200, SMA 5, RSI 2) | adapted |
| Candle source | built from closed Coinbase 5m candles by the runner's resample helper: UTC-aligned buckets, a bucket missing any 5m candle is dropped | proposed (same as Turtle S1) |
| Alignment | only candles closed by the decision time are visible | decided (closed candles only) |
| Warmup | input_window = 210 closed candles; incomplete below that | proposed |

SMA 200 needs 200 candles, and the RSI seed gets 10 more candles to settle, so the window is 210. On
daily candles the data holds 423 complete days, which leaves 214 decision points (from 2026-05-06 UTC).
On 1d the sweep can only be anecdotal.

## 3. Entry and max age

Entry rule (**source**), on the latest closed candle:

~~~text
close > sma(close, 200) and rsi_wilder(close, 2) < threshold     # threshold 10 (default) or 5
~~~

Trigger kind: **state** (proposed). The condition can stay true for several candles while price keeps
falling. The runner enters on the first candle of a run of signals, and does not re-enter on the same
run after an exit. Some Connors variants add to the position on further dips (section 9).

Outcome mapping (proposed):

| Outcome | When |
| --- | --- |
| incomplete | fewer closed candles than input_window, or a gap inside the window |
| stale | the latest expected closed candle is missing (fail closed) |
| no_signal | RSI(2) is not below the threshold |
| no_setup | RSI(2) dipped below the threshold, but the close is not above SMA 200 (no uptrend) |
| signal | both conditions are true |

Max signal age (**decided rule**, same as the other plugins): max_signal_age_candles = 1, counted in
candles of the signal's own timeframe; 2 is the hard cap.

Signal identity (**decided**): "sig1-" plus the first 32 hex digits of SHA-256 of
"sig1|<strategy_id>|<strategy_version>|<symbol>|<timeframe>|<origin candle open epoch s>|<side>". side is
BUY. The signal also carries configuration_revision, rsi_at_signal, trend_sma_at_signal and an indicative
entry_price (the signal candle close).

## 4. Invalidation (required)

**Decided rule:** a strategy without an invalidation condition is malformed. The source defines none.

**Proposed:** invalidation = close below SMA 200, checked at the close. The thesis is "a dip inside an
uptrend"; a close under the long average means the uptrend the thesis relies on is gone. It fills at that
close. Open decision 3 asks Kryso to confirm; the sweep also ran a variant without it (section 10).

~~~yaml
invalidation:
  rule: close < sma(200)
  checked_on: <timeframe>_close
~~~

## 5. Exits

| Exit | Rule | Origin | Runner support |
| --- | --- | --- | --- |
| Signal exit | close > SMA 5: the bounce happened, the edge is spent; fills at that close; not profit-only | source | yes, through evaluate_exit |
| Invalidation | close < SMA 200, at the close | proposed | yes, through evaluate_exit |
| Max hold (time stop) | 10 candles, at the close of the 10th candle held | proposed | yes, max_hold {candles: 10} |
| Stop-loss | none | source (Connors reports that price stops hurt this setup) | n/a |
| Target | none (the signal exit is the profit-taking rule) | source | n/a |
| Trailing stop | none (not a trend thesis) | source | n/a |

Same-candle priority: the runner default (stop, trailing_stop, invalidation, target, signal_exit,
timed_out). Invalidation and the signal exit both fill at the close, so priority only changes the
recorded reason.

## 6. Risk hints

| Field | Value | Origin |
| --- | --- | --- |
| Sizing method | none in the source | source |
| Stop distance for sizing | none: there is no price stop | source |
| Exposure ceilings | stay in risk policy, not in the plugin | decided |

risk.py requires a stop price for a BUY (MISSING_STOP_PRICE). This strategy declares "stop_loss: none",
so it is the first plugin that runs into that check (open decision 9).

## 7. Parameters table

| Name | Default | Type | Sweep in first run | Origin | Definition |
| --- | --- | --- | --- | --- | --- |
| timeframe | 1d | 15m, 1h, 4h, 1d | all four | adapted | candle size; a configuration revision |
| rsi_period | 2 | int (candles) | fixed | source | Wilder RSI period |
| rsi_entry_below | 10 | number | 5 and 10 | source | entry threshold |
| trend_sma | 200 | int (candles) | fixed | source | long trend filter |
| exit_sma | 5 | int (candles) | fixed | source | signal exit average |
| invalidation_below_trend_sma | true | bool | on; off as a variant | proposed | section 4 |
| max_hold_candles | 10 | int or none | 10; none as a variant | proposed | time stop |
| input_window | 210 | int (candles) | fixed | proposed | warmup and fixed input window |
| max_signal_age_candles | 1 | int | fixed | decided rule | section 3 |

Indicator definitions:

- **SMA(n)**: plain average of the last n closes, the current candle included.
- **RSI (Wilder)** (source): average gain and loss of close-to-close changes, seeded with the simple
  average of the first 2 changes in the window, then avg = (previous avg x (period - 1) + current) /
  period. RSI = 100 - 100 / (1 + avg gain / avg loss). When the average loss is 0, RSI is 100; when both
  are 0 (flat prices), 50. With a 210-candle window the seed has 208 candles to wash out, so it no
  longer matters for RSI(2).

## 8. Evaluation and fill timing

| Field | Value | Origin |
| --- | --- | --- |
| evaluate_on | close of the primary timeframe | decided default |
| Entry fill | next candle open (runner default) | adapted (source: buy at the signal close) |
| Close-based exits fill | at the close where they fire | source |
| Fees | fraction per side, declared per run | decided practice |

The sweep also ran the source fill (signal_close) as a variant at threshold 10. It changed expectancy by
less than 0.01% per trade on 15m, 1h and 4h (section 10).

## 9. Re-entry and scaling

| Field | Value | Origin |
| --- | --- | --- |
| Positions | one at a time per strategy (runner) | provisional |
| Scaling | declared `scale_in` plan, not executed yet: 3 legs, add after a 2% adverse move from the previous fill, equal weights (placeholder values pending backtest); some Connors variants add on a lower close | declared, pending backtest |
| Re-entry on the same signal | never | decided |
| New entry after exit | needs a new run of signals (state trigger) | adapted |

## 10. Evidence fields

| Field | Value |
| --- | --- |
| Market | XRP-USD, Coinbase, candles built from 5m |
| Period | 5m data 2025-10-07 to 2026-12-05 UTC; decisions start after the 210-candle warmup |
| Status | first sweep run 2026-12-16 (baselines/rsi2_sweep_2026-12-16.json) |
| Costs included | 0, 0.1% and 0.25% per side |
| Out-of-sample | none yet |
| Market context | buy and hold after warmup was about -70% (15m to 4h) and -48% (1d); the SMA 200 filter leaves few uptrend periods |

First sweep. Expectancy is the mean net return per trade.

| Timeframe | RSI below | Trades | Win rate | Payoff | Exp. 0% | Exp. 0.1% | Exp. 0.25% | Top 10% share of gross profit | Avg hold |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 15m | 5 | 378 | 56.6% | 0.71 | -0.02% | -0.22% | -0.52% | 45% | 3.7 candles (0.9 h) |
| 15m | 10 | 699 | 58.7% | 0.59 | -0.04% | -0.24% | -0.54% | 45% | 3.7 candles (0.9 h) |
| 1h | 5 | 79 | 57.0% | 0.70 | -0.03% | -0.23% | -0.53% | 36% | 3.5 candles |
| 1h | 10 | 144 | 57.6% | 0.66 | -0.05% | -0.25% | -0.55% | 40% | 3.6 candles |
| 4h | 5 | 17 | 64.7% | 0.74 | +0.19% | -0.01% | -0.31% | 36% | 3.9 candles (16 h) |
| 4h | 10 | 31 | 58.1% | 0.64 | -0.07% | -0.27% | -0.57% | 44% | 4.1 candles (17 h) |
| 1d | 5 | 1 | 0% | n/a | -0.82% | -1.02% | -1.32% | n/a | 4 days |
| 1d | 10 | 3 | 33% | 10.7 | +1.81% | +1.60% | +1.30% | 100% | 5.3 days |

Reading: the shape is mean reversion on 15m, 1h and 4h (payoff below 1, holds of about 4 candles, losses
concentrated: the worst 10% of trades carry 50 to 65% of all losses), but win rates sit at 57 to 59%,
just under the 60% reference, and there is no gross edge: expectancy before fees is about zero
everywhere except 4h at threshold 5 (17 trades, too few to judge). No configuration survives 0.1% per
side with enough trades. 1d is anecdotal.

Exit variants (threshold 10): dropping the invalidation raises the win rate to about 60 to 62%, but the
expectancy does not improve (the losses move into the time stop and later signal exits). The 10-candle
time stop fires rarely (2 to 18 times) and dropping it barely changes results.

Checks to report: lookahead check (decisions on a truncated series equal the same decisions on the full
series; covered by a test); counts of no_setup (dips outside an uptrend); exit-reason counts.

## 11. Library card

- Description: buys a sharp two-candle dip (RSI(2) below 10) while price is above its 200-candle average;
  sells when price closes back above its 5-candle average.
- Tags: mean-reversion, pullback, rsi, short-term, connors.
- Glyph: empty (optional; never required).
- The card carries no rules.

## 12. Attribution

| Field | Value |
| --- | --- |
| Authors | Larry Connors and Cesar Alvarez |
| Published rules | "Short Term Trading Strategies That Work" (2008); summarized by StockCharts ChartSchool, "RSI(2)" |
| Code reuse | reimplemented_from_rules; no code copied |
| Retrieved | 2026-12-16 |

## 13. Visibility

private (proposed, same as the other plugins).

## 14. Long-only adaptation record

- source_direction: long and short (the short mirror: close below SMA 200 and RSI(2) above 90/95, cover
  on a close below SMA 5).
- Adaptations: long entries only (spot); one market (XRP-USD); timeframe as a setting with lookbacks in
  candles; next-open fill; invalidation and a time stop added by us; our own signal IDs, configuration
  revision and lifecycle.

## 15. Source rules as written (paraphrased)

Summarized in our own words, not quoted.

- Trend filter: trade long only when the close is above the 200-day simple moving average.
- Entry: buy when the 2-period RSI falls below 10 (more aggressive traders use 5); buy at the close.
- Exit: sell when the close moves above the 5-day simple moving average.
- Stops: Connors argues that price stops reduce the performance of this setup and does not use one.
- Short mirror: below the 200-day average, short when RSI(2) rises above 90 and cover on a close below the
  5-day average.

## 16. Plugin contract mapping

| Contract item | RSI(2) pullback |
| --- | --- |
| manifest dict | section 20; built by manifest_for(params) |
| evaluate_entry(candles, evaluated_at, params) | signal, no_signal, no_setup, stale, incomplete per section 3 |
| evaluate_exit(candles, evaluated_at, params, position) | ExitDecision(invalidation, signal_exit): close < SMA 200, close > SMA 5 |
| Only closed candles visible | yes |
| Invalidation required | declared (proposed rule) |
| Stop / trailing stop / target | none |
| Max hold | 10 candles (runner) |
| Entries fill at next open | provisional runner default |
| One position at a time | provisional runner default |
| Open trade at end | closed at the last close as end_of_data |

The core functions are plain data in and out (candle tuples, epoch seconds, a params dict; dicts back),
with no state, globals or I/O, so the same contract can later be written in a language-neutral interface.

## 17. Engine requirements

| Requirement | Needed? | Today |
| --- | --- | --- |
| Candles of 15m, 1h, 4h, 1d built from closed 5m candles | yes | runner resample helper |
| Close-based invalidation and signal exit | yes | supported |
| Max hold in candles | yes | supported |
| Stop none with reason for a BUY | yes | MISSING_STOP_PRICE in risk.py (open decision 9) |
| Configuration revision journaled beside the signal ID | yes | the plugin's signal dict carries it; the runner's EntrySignal does not yet |
| Adding on a lower close | deferred | POSITION_ALREADY_OPEN blocks adding |

No runner change was needed for this plugin.

## 18. Trading mode and paper-only rule

- Real paper trading is the main mode. The strategy never risks meaningful money.
- Real Coinbase connections are allowed.
- While developing live-bot features, live orders may run at tiny sizes to practice full order
  cycles. Coinbase's XRP-USD minimum is $1 per order.
- This spec covers backtest and paper evaluation only. It does not authorize any live order.

## 19. Open decisions

1. strategy_id and strategy_version: proposed connors-rsi2-pullback-long, "1".
2. Entry threshold: 10 (default) or 5. Both are source variants and configuration revisions.
3. Invalidation = close below SMA 200 (proposed). The source has none. In the sweep, invalidation exits
   averaged about -0.7 to -1.6% gross; the variant without it had a higher win rate and no better
   expectancy.
4. Max hold = 10 candles (proposed time stop). The source has none; it fired rarely.
5. Fill: next-open (runner default) versus the source's buy at the signal close. Tested as a variant;
   the difference was small.
6. Trigger kind: state (enter on the first candle of a run of signals) versus event.
7. Lookbacks in candles (implemented) versus fixed in time. SMA 200 on 15m candles covers only about two
   days, so the "long uptrend" filter means something very different on each timeframe.
8. Adding on a lower close (some Connors variants): deferred.
9. No price stop: risk.py requires a stop price for every BUY. Options: the risk policy accepts a declared
   "stop none" with a reason, or the plugin supplies a protective stop that is not part of the source.
10. Which timeframe and threshold to run on paper (section 10 and the recommendation in the report).
    **Pending Kryso.**
11. RSI when prices are flat (both averages 0): 50 here. TA-Lib-style libraries may differ.
12. Short mirror: omitted (spot, long only).

## 20. Draft machine-readable manifest

Provisional shape, following the runner's plain-dict manifest (shown for 1h with threshold 5;
manifest_for builds it for any configuration).

~~~yaml
manifest_version: draft-0
contract_version: 1
strategy_id: connors-rsi2-pullback-long
strategy_version: "1"
configuration_revision: cfg1-720c68467d241035   # 1h, RSI below 5
identity:
  name: Connors RSI(2) pullback (close above SMA 200, RSI(2) dip, exit above SMA 5)
  family: mean_reversion_pullback
  thesis: In a long uptrend, a sharp short-term dip tends to snap back within a few candles; buy the dip and sell the bounce.
market:
  symbols: [XRP-USD]
  type: spot
  direction: long_only
primary_timeframe: 1h
source_timeframe: 1d
timeframe_mapping: "configuration revision: lookbacks kept in candles"
informative_timeframes: []
warmup: { 1h: 210 }
input_windows: { 1h: 210 }
evaluate_on: close
parameters:
  timeframe: 1h
  rsi_period: 2
  rsi_entry_below: 5.0
  trend_sma: 200
  exit_sma: 5
  invalidation_below_trend_sma: true
  max_hold_candles: 10
  input_window: 210
  max_signal_age_candles: 1
entry:
  trigger_kind: state
  rule: close > sma(200) and rsi_wilder(2) < 5
  origin: source
max_signal_age_candles: 1
exits:
  invalidation: { rule: close < sma(200), checked_on: 1h_close, origin: proposed }
  signal_exit: { rule: close > sma(5), profit_only: false, origin: source }
  max_hold: { candles: 10, origin: proposed time stop }
  stop_loss: { none: true, reason: the source tests found price stops hurt this setup }
  trailing_stop: { none: true, reason: not a trend thesis }
  target: { none: true, reason: the signal exit is the profit-taking rule }
  priority: [stop, trailing_stop, invalidation, target, signal_exit, timed_out]
risk_hints:
  stop_distance: none in source
  sizing: undecided
evaluation:
  fill_assumption: "next_open (source: at the signal close)"
reentry:
  scaling:        # declared, not executed; placeholder values pending backtest
    mode: scale_in
    max_legs: 3
    trigger: { direction: adverse, reference: previous_fill, unit: percent, value: 2.0 }
    leg_weights: equal
    status: "declared, not executed; placeholder values pending backtest"
  cooldown: none
  requires_new_signal: true
attribution:
  author: Larry Connors and Cesar Alvarez
  source: Short Term Trading Strategies That Work (2008); StockCharts ChartSchool, RSI(2)
  code_reuse: reimplemented_from_rules
  retrieved: 2026-12-16
visibility: private
~~~

## 21. Conventions applied

Exit types versus thesis (the convention recorded in strategies/strategy001_spec.md, section 21): this is
a non-trending thesis, so it uses a signal exit (close above SMA 5, the edge is spent) and an
invalidation (close below SMA 200, the thesis is broken). It declares no trailing stop and no profit
target: the signal exit already takes the bounce. The proposed time stop (max hold) is not one of the four
exit types the convention names; it caps how long a dip may take to bounce.

Versioning: the timeframe and threshold runs in the first sweep are configuration revisions of
strategy_version "1". A better tuning found later for one of them would be a version bump.
