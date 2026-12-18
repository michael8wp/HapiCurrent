# Turtle System 1 plugin spec (draft for review)

Status: **draft, not committed, not reviewed.** Written 2026-12-16 for Kryso's review. The plugin
(strategies/turtle_s1.py), its tests (tests/test_turtle_s1.py) and a first timeframe sweep
(baselines/turtle_s1_sweep_2026-12-16.json) exist, uncommitted. Items marked **decided** restate rules
already set. Items marked **proposed** are suggestions. Items marked **open decision** are not settled
and are collected in section 19.

This is the second strategy spec in the spec-to-plugin workflow, after Strategy001. Turtle System 1
represents the **trend-following breakout family**. Kryso's direction (2026-12-16): the strategies
should scale to the 5m files, so the daily candle of the source becomes a timeframe setting, chosen so
the strategy still behaves like a true member of its family.

Labels used on every rule: **source** = in the published Turtle rules; **adapted** = changed from them
for this project; **proposed** = added by us because the source has none.

## Contents

1. Identity and thesis
2. Market and timeframes
3. Entry, filter and max age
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
| strategy_id | turtle-s1-donchian-breakout-long (proposed; no version tag in the ID, as decided for Strategy001) | adapted |
| strategy_version | "1" (proposed) | proposed |
| Name | Turtle System 1 (20-candle breakout, 10-candle exit, 2N stop) | source name |
| Family | Trend following, channel breakout | source |
| Thesis | A close above the highest high of the last 20 candles often starts a trend that runs far enough to pay for many small failed breakouts; ride it until a 10-candle low. | adapted |

Versioning (**decided** 2026-12-16, Kryso, the corrected rule): a tunable parameter only gets a version
number after it has been validated. Changing parameters to function at a different timeframe is a
configuration revision, not a version bump. If a better tuning is found for a configuration revision,
that better tuning is a version bump. Running these rules on 15m, 1h, 4h or 1d candles is therefore one
strategy version with several configuration revisions.

Configuration revision beside the signal ID (**decided** 2026-12-16): every signal carries
configuration_revision = "cfg1-" plus the first 16 hex digits of SHA-256 of the effective parameters as
sorted, compact JSON. The signal ID formula is unchanged and already includes the timeframe, so signals
from different timeframes never share an ID; the configuration revision also separates configurations
that differ in other parameters (for example the skip filter on or off).

## 2. Market and timeframes

| Field | Value | Origin |
| --- | --- | --- |
| Symbols | XRP-USD | adapted (source: a futures portfolio) |
| Market type | spot, long-only entries | adapted (source trades long and short) |
| Source timeframe | 1d | source |
| Primary timeframe | configuration parameter: 15m, 1h, 4h or 1d; default 1d | adapted |
| Lookbacks | counted in candles of the primary timeframe (20 entry, 10 exit, 20 for N) | adapted |
| Candle source | built from closed Coinbase 5m candles, aligned to UTC multiples of the timeframe; a bucket missing any 5m candle is dropped | proposed |
| Alignment | only candles closed by the decision time are visible | decided (closed candles only) |
| Warmup | input_window = 100 closed candles of the primary timeframe; incomplete below that | proposed |

Building candles: the runner's resample helper groups 5m candles into buckets that start at UTC multiples
of the target timeframe (daily buckets start at 00:00 UTC). A bucket is kept only when it has every 5m
candle from its start to its end, so the first and last partial buckets are dropped and no candle is ever
built from data that was not yet closed.

Why lookbacks stay in candles: Kryso's direction is to change the candle size, not the rule. A 20-candle
breakout on 1h candles looks back 20 hours; on 4h candles, 80 hours. The alternative reading (keep 20
days by using 480 one-hour candles) would be the daily system on finer fills, not a new configuration of
the family, and was not tested (open decision 15).

## 3. Entry, filter and max age

Entry rule (**adapted** from the source's intrabar breakout), on the latest closed candle:

~~~text
close > highest_high(previous 20 candles)            # breakout
and previous close <= its own previous-20-candle high   # fresh: the first close above the channel
~~~

Trigger kind: **event** (proposed). Only the first close above the channel counts. While price keeps
closing above the channel, later candles are "no_signal (breakout already under way)". A new signal
needs price to close back inside the channel first.

Skip-after-winner filter (**source**, documented option, parameter skip_after_winner, default on):
skip a breakout if the last breakout would have been a winning trade, whether or not that last breakout
was actually traded. The plugin replays the last breakout inside its input window as a hypothetical
single-unit trade under the same rules the engine uses: entry at the next candle open, the 2N stop and the
10-candle channel exit, both intrabar, the higher level filling first when both are touched.

| Last breakout result | Meaning | Filter on |
| --- | --- | --- |
| winner | the hypothetical exit price is above its entry price (gross) | skip: outcome no_setup |
| loser | the hypothetical exit price is at or below its entry price | take the signal |
| unresolved | the hypothetical trade has not exited yet | take the signal (open decision 3) |
| none | no earlier breakout inside the input window | take the signal (open decision 3) |
| unknown | N was not available at the earlier breakout | take the signal |

Failsafe (**source**, deferred): the Turtles took a skipped System 1 breakout anyway if it reached the
55-day System 2 breakout, so a skipped big trend was not missed. That belongs with System 2 and is not
implemented (open decision 4).

Outcome mapping (proposed):

| Outcome | When |
| --- | --- |
| incomplete | fewer closed candles than input_window, or a gap inside the window |
| stale | the latest expected closed candle is missing (fail closed) |
| no_signal | no close above the channel, or the breakout is already under way |
| no_setup | a fresh breakout skipped by the filter |
| signal | a fresh breakout that passes the filter (or the filter is off) |

Max signal age (**decided rule**, same as Strategy001): max_signal_age_candles = 1, counted in candles of
the signal's own timeframe; 2 is the hard cap; usable only while age < N.

Signal identity (**decided**): "sig1-" plus the first 32 hex digits of SHA-256 of
"sig1|<strategy_id>|<strategy_version>|<symbol>|<timeframe>|<origin candle open epoch s>|<side>". side is
BUY. The signal also carries configuration_revision, breakout_level (the channel high it broke),
n_at_signal and an indicative entry_price (the signal candle close).

## 4. Invalidation (required)

**Decided rule:** a strategy without an invalidation condition is malformed. Invalidation may coincide with
the stop, but it must be explicitly defined.

**Proposed:** invalidation coincides with the 2N stop. The source's own words define a losing breakout as
one where price moved 2N against the position, so 2N below entry is the level at which the thesis "this
breakout starts a trend" is broken. It is checked intrabar by the engine as the stop; evaluate_exit never
raises a separate invalidation. Open decision 12 asks Kryso to confirm.

~~~yaml
invalidation:
  coincides_with: stop_loss
  rule: price <= entry_price - 2N
  checked_on: intrabar
~~~

## 5. Exits

| Exit | Rule | Origin | Runner support |
| --- | --- | --- | --- |
| Stop-loss | 2N below the entry fill price, N = Wilder ATR(20) at the signal close | source | yes, stop_loss {type: atr, multiple: 2, period: 20} |
| Trailing stop | channel exit: price trades at or below the lowest low of the previous 10 candles; fills at that level, or at the open if the candle opens below it | source (10-day low exit) | yes, added: trailing_stop {type: channel, lookback_candles: 10} |
| Target | none | source (trend thesis) | n/a |
| Signal exit | none (the channel exit is the planned way out) | source | n/a |
| Max hold | none | source | n/a |
| Invalidation | coincides with the 2N stop (section 4) | proposed | via the stop |

The channel level follows the channel down as well as up (no ratchet), as in the source, where the exit
is simply the 10-day low (open decision 7). In practice it rises during a trend.

Same candle (**proposed**, runner change): when the 2N stop and the channel exit are both touched in one
candle, the higher level fills, because a falling price reaches it first. If the candle opens below both,
both fill at the open and the runner's priority records it as the stop.

## 6. Risk hints

Risk hints only. The plugin never sizes, places or cancels orders, and every bot order needs a risk
decision.

| Field | Value | Origin |
| --- | --- | --- |
| Sizing method | source: one unit = 1% of equity per N of daily price movement | source |
| Suggested hint | volatility sizing from N under the risk policy (proposed) | proposed |
| Stop distance for sizing | 2N | source |
| Exposure ceilings | stay in risk policy, not in the plugin | decided |

## 7. Parameters table

| Name | Default | Type | Sweep in first run | Origin | Definition |
| --- | --- | --- | --- | --- | --- |
| timeframe | 1d | 15m, 1h, 4h, 1d | all four | adapted | candle size; a configuration revision |
| entry_lookback | 20 | int (candles) | fixed | source | breakout channel length |
| exit_lookback | 10 | int (candles) | fixed | source | channel exit length |
| atr_period | 20 | int (candles) | fixed | source | Wilder ATR period for N |
| stop_atr_multiple | 2 | number | fixed | source | stop distance in N |
| skip_after_winner | true | bool | on and off | source | the System 1 filter |
| input_window | 100 | int (candles) | fixed | proposed | warmup and fixed input window |
| max_signal_age_candles | 1 | int | fixed | decided rule | section 3 |

Indicator definitions:

- **N** (source): N = (19 x previous N + TR) / 20, with TR = max(high - low, |high - previous close|,
  |low - previous close|). The first N is the simple average of the first 20 true ranges in the window
  (the source does not say how to seed; this matches the runner's atr helper). Because the window is fixed
  at 100 candles, N's seed is reproducible.
- **Channel high / low**: highest high / lowest low of the previous N candles, excluding the current one.

## 8. Evaluation and fill timing

| Field | Value | Origin |
| --- | --- | --- |
| evaluate_on | close of the primary timeframe | decided default |
| Entry | close above the channel, filled at the next candle open | adapted (source: intrabar stop order one tick above the 20-day high) |
| Price exits fill | at the level, or at the candle open if it opens beyond it | source behavior, runner model |
| Fees | fraction per side, declared per run | decided practice |

The source's intrabar entry gets in at the breakout level; the close-confirmed entry gets in later and
usually higher, but avoids intrabar breakouts that close back inside the channel. Which one to use is open
decision 1.

## 9. Re-entry and scaling

| Field | Value | Origin |
| --- | --- | --- |
| Positions | one at a time per strategy (runner) | provisional |
| Scaling | declared `scale_in` plan, not executed yet: classic Turtle pyramid, 4 legs, add every 0.5 N favorable move from the previous fill, equal weights; the source also raises all stops to 2N below the latest unit | declared, source |
| Re-entry on the same signal | never | decided |
| New entry after exit | needs a new fresh breakout | adapted |

## 10. Evidence fields

| Field | Value |
| --- | --- |
| Market | XRP-USD, Coinbase, candles built from 5m |
| Period | 5m data 2025-10-07 to 2026-12-05 UTC; first signals possible after the 100-candle warmup |
| Status | first sweep run 2026-12-16 (baselines/turtle_s1_sweep_2026-12-16.json) |
| Costs included | 0, 0.1% and 0.25% per side |
| Out-of-sample | none yet |
| Market context | buy and hold over the period was about -75%; this is a long-only test in a falling market |

First sweep, filter on (skip_after_winner = true). Expectancy is the mean net return per trade.

| Timeframe | Trades | Win rate | Payoff | Exp. 0% | Exp. 0.1% | Exp. 0.25% | Top 10% share of gross profit | Avg hold |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 15m | 669 | 30.6% | 2.37 | +0.02% | -0.18% | -0.48% | 77% | 3.8 h |
| 1h | 150 | 32.0% | 3.18 | +0.38% | +0.18% | -0.12% | 79% | 16.2 h |
| 4h | 39 | 28.2% | 2.27 | -0.23% | -0.43% | -0.73% | 82% | 45.9 h |
| 1d | 4 | 25.0% | 2.96 | -0.07% | -0.27% | -0.57% | 100% | 9.5 days |

Reading: every timeframe keeps the trend family's shape (low win rate, large payoff, profit concentrated
in a few trades). Only 1h is positive after a 0.1% fee per side; at 0.25% per side nothing is positive.
4h has too few trades to judge and is negative even before fees; 1d is anecdotal. Full figures, drawdowns,
both filter settings and the overlap with Strategy001 are in the JSON file.

Checks to report: lookahead check (decisions on a truncated series equal the same decisions on the full
series; covered by a test); count of skipped breakouts (no_setup); exit-kind counts.

Metrics are reported together: trade count, win rate, payoff ratio, expectancy, profit factor, max
drawdown. Never win rate alone.

## 11. Library card

- Description: trend-following channel breakout; enters on a fresh 20-candle high, exits on a 10-candle
  low or a 2N stop.
- Tags: trend-following, breakout, donchian-channel, atr-stop, turtle.
- Glyph: empty (optional; never required).
- The card carries no rules.

## 12. Attribution

| Field | Value |
| --- | --- |
| System | Richard Dennis and William Eckhardt (the Turtle traders, 1983) |
| Published rules | "The Original Turtle Trading Rules", Curtis Faith, 2003 (also described in Faith, "Way of the Turtle", 2007) |
| Code reuse | reimplemented_from_rules; no code copied |
| Retrieved | 2026-12-16 |

## 13. Visibility

private (proposed, same as Strategy001).

## 14. Long-only adaptation record

- source_direction: long and short (System 1 also enters short on a 20-day low).
- Adaptations: long entries only (spot); one market (XRP-USD); timeframe as a setting with lookbacks in
  candles; close-confirmed entry with next-open fill; no unit adds; no 55-day failsafe; invalidation
  declared as coinciding with the 2N stop; our own signal IDs, configuration revision and lifecycle.

## 15. Source rules as written (paraphrased)

The rules are summarized in our own words from the published document, not quoted.

- N is the 20-day exponential moving average of the true range: N = (19 x PDN + TR) / 20.
- Unit size: 1% of account equity per N of daily dollar volatility.
- System 1 entry: a breakout beyond the 20-day high (long) or low (short), entered when price exceeds the
  high or low by a single tick.
- System 1 filter: ignore a breakout if the last breakout would have been a winning trade, whether or not
  it was taken. A last breakout counts as a losing breakout if price moved 2N against it before a
  profitable 10-day exit. A skipped breakout is still entered at the 55-day breakout (failsafe).
- Adding units: one unit at the breakout, then another every 1/2 N in the trade's favor, up to 4 units.
- Stops: 2N from entry; when units are added, all stops move to 2N from the latest unit.
- System 1 exit: a 10-day low for longs (10-day high for shorts); all units exit.

## 16. Plugin contract mapping

| Contract item | Turtle S1 |
| --- | --- |
| manifest dict | section 20; built by manifest_for(params) |
| evaluate_entry(candles, evaluated_at, params) | signal, no_signal, no_setup, stale, incomplete per section 3 |
| evaluate_exit(candles, evaluated_at, params, position) | always ExitDecision(False, False): all exits are engine-owned price levels |
| Only closed candles visible | yes |
| Invalidation required | declared, coincides with the stop |
| Stop | ATR, 2N, N at the signal close |
| Trailing stop | channel, 10 candles, low basis, no ratchet |
| Target / signal exit / max hold | none |
| Entries fill at next open | provisional runner default |
| One position at a time | provisional runner default |
| Open trade at end | closed at the last close as end_of_data |

The core functions are plain data in and out (candle tuples, epoch seconds, a params dict; dicts back),
with no state, globals or I/O, so the same contract can later be written in a language-neutral interface.
The skip filter is computed from the closed candles in the input window on every call, so the plugin
still keeps no memory of earlier breakouts.

## 17. Engine requirements

| Requirement | Turtle S1 needs it? | Today |
| --- | --- | --- |
| Candles of 15m, 1h, 4h, 1d built from closed 5m candles | yes | runner resample helper (UTC buckets, drops incomplete buckets) |
| ATR stop measured at the signal | yes | supported (stop_loss type atr) |
| Channel exit (lowest low of the last N candles) intrabar | yes | **added** to the runner (trailing_stop type channel) |
| Stop and channel exit touched in one candle | yes | **added**: the higher level fills |
| Configuration revision journaled beside the signal ID | yes | the plugin's signal dict carries it; the runner's EntrySignal does not yet |
| Unit adds (pyramiding) | deferred | POSITION_ALREADY_OPEN blocks adding |
| Volatility sizing from N | later | risk policy work |

## 18. Trading mode and paper-only rule

- Real paper trading is the main mode. The strategy never risks meaningful money.
- Real Coinbase connections are allowed.
- While developing live-bot features, live orders may run at tiny sizes to practice full order
  cycles. Coinbase's XRP-USD minimum is $1 per order.
- This spec covers backtest and paper evaluation only. It does not authorize any live order.

## 19. Open decisions

1. Entry timing: close-confirmed breakout with next-open fill (implemented) versus the source's intrabar
   one-tick breakout. The runner evaluates only at closes; an intrabar entry needs a stop-entry model.
2. "Winning last breakout": implemented as the hypothetical exit price above its entry, gross of fees.
   The source's wording ("2N against before a profitable 10-day exit") leaves a 10-day exit at a small
   loss unclassified. Alternatives: count fees; use the literal wording.
3. Filter memory: the last breakout is searched only inside the 100-candle input window. With none found,
   or with the last hypothetical trade still open, the signal is taken. Confirm, or widen the window.
4. The 55-candle failsafe for skipped breakouts: deferred to System 2.
5. Unit adds (1/2 N steps, up to 4 units, stops raised): deferred; strategy_version 1 is single-unit.
6. N measured at the signal close and the stop placed 2N below the fill price (implemented). Close to the
   source, which uses N at entry.
7. Channel exit ratchet: off (source). A ratchet would never let the exit level fall.
8. Short side: omitted (spot, long only).
9. Input window 100 candles: also sets how much history seeds N. Confirm, or set per timeframe.
10. Which timeframe(s) to run on paper. First sweep suggests 1h (section 10). **Pending Kryso.**
11. strategy_id and strategy_version: proposed turtle-s1-donchian-breakout-long, "1".
12. Invalidation coinciding with the 2N stop: confirm.
13. Same-candle rule (higher protective level fills first): confirm as a runner rule for all plugins.
14. Sizing hint: volatility sizing from N, under risk policy; not implemented.
15. Lookbacks in candles (implemented) versus fixed in time (20 days at any candle size): confirm the
    candle reading of "change the candle size".
16. Fee level for judging: 0.25% per side kills every timeframe; whether paper should assume a lower
    maker-fee tier is a separate question.

## 20. Draft machine-readable manifest

Provisional shape, following the runner's plain-dict manifest (shown for the 1h configuration revision;
manifest_for builds it for any timeframe).

~~~yaml
manifest_version: draft-0
contract_version: 1
strategy_id: turtle-s1-donchian-breakout-long
strategy_version: "1"
configuration_revision: cfg1-1150ca1d1ea2ab5e   # 1h, filter on; hash of the effective parameters
identity:
  name: Turtle System 1 (20-candle breakout, 10-candle exit, 2N stop)
  family: trend_following_breakout
  thesis: A close above the highest high of the last 20 candles often starts a trend that runs far enough to pay for many small failed breakouts; ride it until a 10-candle low.
market:
  symbols: [XRP-USD]
  type: spot
  direction: long_only
primary_timeframe: 1h
source_timeframe: 1d
timeframe_mapping: "configuration revision: lookbacks kept in candles"
informative_timeframes: []
warmup: { 1h: 100 }
input_windows: { 1h: 100 }
evaluate_on: close
parameters:
  timeframe: 1h
  entry_lookback: 20
  exit_lookback: 10
  atr_period: 20
  stop_atr_multiple: 2
  skip_after_winner: true
  input_window: 100
  max_signal_age_candles: 1
entry:
  trigger_kind: event
  rule: close > highest_high(previous 20 candles) and previous close <= its own prior 20-candle high
  filter:
    skip_after_winner: true
    rule: skip if the last breakout, traded or not, would have exited above its entry
  origin: "adapted: source enters intrabar on a one-tick break of the 20-day high"
max_signal_age_candles: 1
exits:
  invalidation: { coincides_with: stop_loss, rule: "price <= entry_price - 2N", checked_on: intrabar }
  stop_loss: { type: atr, multiple: 2, period: 20, timeframe: 1h, n_measured: at the signal candle close, origin: source }
  trailing_stop: { type: channel, lookback_candles: 10, basis: low, ratchet: false, origin: source }
  target: { none: true, reason: "trend thesis: no profit target in source" }
  signal_exit: { none: true, reason: the channel exit is the planned way out }
  max_hold: { none: true, reason: no time limit in source }
  priority: [stop, trailing_stop, invalidation, target, signal_exit, timed_out]
risk_hints:
  stop_distance: 2N
  sizing: "undecided (source: 1% of equity per N per unit)"
evaluation:
  fill_assumption: next_open
reentry:
  scaling:        # declared, not executed; classic Turtle pyramid
    mode: scale_in
    max_legs: 4
    trigger: { direction: favorable, reference: previous_fill, unit: atr, value: 0.5 }
    leg_weights: equal
    status: "declared, not executed; classic Turtle pyramid (source)"
  cooldown: none
  requires_new_signal: true
attribution:
  author: Richard Dennis and William Eckhardt (system); Curtis Faith (published rules)
  source: The Original Turtle Trading Rules (Curtis Faith, 2003)
  code_reuse: reimplemented_from_rules
  retrieved: 2026-12-16
visibility: private
~~~

## 21. Conventions applied

Exit types versus thesis (the convention recorded in strategies/strategy001_spec.md, section 21): Turtle
S1 is a trend strategy, so it declares a trailing stop (the 10-candle channel exit) and no target and no
signal exit. Invalidation is declared as coinciding with the 2N stop, the level at which the trend thesis
is broken. The 2N stop is a stop-loss, which is not one of the four exit types the convention names; it
is the source's protective stop.

Versioning: the timeframe runs in the first sweep are configuration revisions of strategy_version "1". A
better tuning found later for one of them would be a version bump.
