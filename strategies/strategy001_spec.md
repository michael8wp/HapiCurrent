# Strategy001 plugin spec (draft for review)

Status: **draft, not committed, not reviewed.** Written 2026-12-15 for Kryso's review. Nothing in this
file is implemented. Items marked **decided** restate rules already set. Items marked **proposed**
are suggestions. Items marked **open decision** are not settled and are collected in section 19.

This is the first strategy spec in the spec-to-plugin workflow. The four researched strategies
(Turtle System 1, Faber 10-month SMA, RSI(2) pullback, Freqtrade Strategy001) are the agreed
direction instead of porting strategies, and Strategy001 goes through the workflow first.

Labels used on every rule: **source** = in the original Strategy001 file; **adapted** = changed from
it for this project; **proposed** = added by us because the source has none.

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
15. Source rules as written
16. Plugin contract mapping
17. Engine requirements
18. Trading mode and paper-only rule
19. Open decisions
20. Draft machine-readable manifest
21. Conventions

## 1. Identity and thesis

| Field | Value | Origin |
| --- | --- | --- |
| strategy_id | freqtrade-strategy001-ema-cross-ha-long (decided; open decision 1) | adapted |
| strategy_version | "1" (proposed; open decision 1) | proposed |
| Name | Freqtrade Strategy001 (EMA20/50 cross with Heikin-Ashi confirmation) | source name |
| Family | Momentum, moving-average cross | adapted |
| Thesis | A fast average crossing above a medium one, confirmed by a green smoothed candle above the fast average, starts a short-term up-move. | adapted |

Any change to logic or the manifest's rules bumps strategy_version. For tunable parameters
(**corrected** 2026-12-16, Kryso; open decision 2, section 21): a tunable parameter for a strategy
only gets a version number after it has been validated. Changing parameters to function at different
timeframes is a configuration revision, not a version bump. If a better tuning of the parameters is
found for a configuration revision, that better tuning constitutes a version bump. Both strategy_id
and strategy_version are part of every signal ID.

## 2. Market and timeframes

| Field | Value | Origin |
| --- | --- | --- |
| Symbols | XRP-USD (the source is a sample for any pair; this project runs XRP-USD) | adapted |
| Market type | spot, long-only entries | adapted |
| Primary timeframe | 5m | source (timeframe = '5m') |
| Informative timeframes | none | source (informative_pairs returns []) |
| Derived series | Heikin-Ashi 5m candles, built from the closed 5m candles (definitions in section 7) | source |
| Alignment | only candles closed by the decision time are visible | decided (closed candles only) |
| Warmup | 300 closed 5m candles (decided 2026-12-16; open decision 3) | proposed |

The source sets no startup_candle_count (framework default 0). The EMA values depend on where the
history starts, because each EMA is seeded from earlier candles, so the input window changes results
slightly. The window therefore has to be declared and kept fixed for replay.

## 3. Entry and max age

Entry rule (**source**), on the latest closed 5m candle:

~~~text
crossed_above(ema20, ema50) and ha_close > ema20 and ha_open < ha_close   # green bar
~~~

- crossed_above(a, b) is true when a > b on this candle and a <= b on the previous candle.
- ha_open < ha_close means the Heikin-Ashi candle is green.

Trigger kind: **event** (proposed). The cross condition is true only on the candle where EMA20 moves
above EMA50, so the entry cannot stay true across consecutive candles unless EMA20 crosses again.

Outcome mapping (proposed):

| Outcome | When |
| --- | --- |
| incomplete | fewer closed 5m candles than the declared warmup |
| stale | the latest expected closed 5m candle is missing (fail closed) |
| no_signal | the cross did not happen on this candle |
| no_setup | the cross happened, but the Heikin-Ashi close is not above EMA20 or the Heikin-Ashi candle is not green |
| signal | all three conditions are true |

Max signal age (**decided rule**, value accepted as proposed, **provisional**): max_signal_age_candles = 1. Signal age is counted
in candles of the signal's own timeframe (here 5m). The default is 1 candle, a plugin may declare 2,
and 2 is the hard cap. The limit is strict: max N means the signal is usable only while age < N.

Signal identity (**decided**): the signal ID is "sig1-" plus the first 32 hex digits of SHA-256 of
"sig1|<strategy_id>|<strategy_version>|<symbol>|<timeframe>|<origin candle open epoch s>|<side>".
It is anchored to the origin candle, so a re-evaluation of the same setup keeps the same ID. side is
BUY. entry_price, if carried, is the signal candle close and is indicative only.

Configuration revision beside the signal ID (**accepted 2026-12-16 (Kryso)**, journal/record addition): the
configuration revision is recorded beside the signal ID, so two configurations of the same strategy
version cannot be confused. The signal ID formula itself is unchanged.

## 4. Invalidation (required)

**Decided:** a strategy without an invalidation condition is malformed and is refused at load.
Invalidation may coincide with the stop, but it must be explicitly defined. Invalidation means the
thesis is broken; a signal exit is a planned way out while the thesis may still hold. The two are
listed separately even if they use the same condition.

The source defines no invalidation. The candidates below were derived from the spec's own entry,
confirmation and stop. **Decided 2026-12-16 (Kryso): candidate A is the chosen invalidation rule.**
B, C, D and E are **rejected alternatives**, kept below for historical reference only. They are not
active options.

| ID | Candidate rule | Checked on | Derived from | Status |
| --- | --- | --- | --- | --- |
| A | EMA20 crosses back below EMA50 (crossed_below(ema20, ema50)) | 5m close | the entry cross, reversed | **decided: chosen** |
| B | Heikin-Ashi close below EMA20 | 5m close | the entry's confirmation (ha_close > ema20), lost | rejected alternative, historical reference |
| C | Heikin-Ashi candle red (ha_close < ha_open) | 5m close | the entry's green-bar confirmation, lost | rejected alternative, historical reference |
| D | 5m close below EMA50 | 5m close | the slower average of the entry cross | rejected alternative, historical reference |
| E | Coincides with the stop: price trades at or below 10% under the entry price | intrabar, same level as the stop | the source stop (stoploss = -0.10) | rejected alternative, historical reference |

Notes on the candidates:

- A is the candidate the four-strategy research proposed for Strategy001.
- C may fire often, because Heikin-Ashi candles turn red on ordinary pullbacks. It was listed for
  completeness.
- E is allowed by the rule that invalidation may coincide with the stop. It was not chosen.

Earlier proposed ranking for a backtest comparison, from the survey: prefer candidates tied to the
entry's premise, then simpler rules, then ones that fire neither too early nor only after the stop.
The choice was made by Kryso on 2026-12-16 instead.

~~~yaml
invalidation:
  chosen: A   # decided 2026-12-16 (Kryso)
  rule: crossed_below(ema20, ema50)
  checked_on: 5m_close
  rejected_alternatives: [B, C, D, E]   # historical reference only, not active
~~~

## 5. Exits

| Exit | Rule | Origin | Runner support today |
| --- | --- | --- | --- |
| Stop-loss | 10% below entry price (stoploss = -0.10) | source | yes, stop_loss {type: percent, pct: 10} |
| Target | time-relaxing profit target (minimal_roi): 5% from the open, 4% after 20 minutes, 3% after 30 minutes, 1% after 60 minutes | source | yes, target schedule by after_candles (see mapping below) |
| Signal exit | crossed_above(ema50, ema100) and ha_close < ema20 and ha_open > ha_close (red bar); use_exit_signal = True; acts only when the trade is in profit (exit_profit_only = True) | source | partly: evaluate_exit can return signal_exit, but the profit-only condition is not supported (open decision 6, decided 2026-12-16: runner-owned, latest closed 5m close, net after fees strictly above 0) |
| Trailing stop | off (trailing_stop = False; trailing_stop_positive = 0.01 and trailing_stop_positive_offset = 0.02 are defined but disabled) | source | not used |
| Max hold | none | source (no time limit in the file) | n/a |
| Invalidation | A: EMA20 crosses back below EMA50, on the 5m close (see section 4) | decided 2026-12-16 | yes, through evaluate_exit |

Target schedule mapped to the runner's primary candles (5m), **adapted**:

| Source key (minutes since open) | Source ratio | after_candles (5m) | pct |
| --- | --- | --- | --- |
| "0" | 0.05 | 0 | 5 |
| "20" | 0.04 | 4 | 4 |
| "30" | 0.03 | 6 | 3 |
| "60" | 0.01 | 12 | 1 |

The runner counts candles_held from the entry candle, so candles_held = 1 at the close of the candle
the entry filled on. The mapping assumes the trade's age in candles lines up with freqtrade's trade
duration in minutes that way. Differences to record: freqtrade takes the ROI step whose minute key is
the largest key not above the trade duration, and exits when current profit is strictly greater than
that ratio; the runner exits when the candle high reaches the level. Whether the source ROI counts
fees is not stated in the strategy file (open decision 7, decided 2026-12-16: keep the level gross and judge net results with fees afterward).

Exit reasons (**decided**): the journal keeps both external_signal and interference, and adds
signal_exit and unfilled. The full set is invalidation, signal_exit, stop, target, timed_out, manual,
external_signal, interference, unfilled. The runner also records end_of_data for a trade still open at
the end of the data; that is a backtest label, not a journal reason.

Same-candle exit priority (**provisional**, runner default): stop, trailing_stop, invalidation,
target, signal_exit, timed_out. The source framework checks in its own order (exit signal, stoploss,
ROI, trailing stoploss) and returns every exit that fired. Strategy001 keeps the runner
default (decided 2026-12-16; open decision 9).

External exit signals: Strategy001 declares no external exit it accepts. Whether another strategy or
overlay may close its position is a suite question and not decided here.

## 6. Risk hints

Risk hints only. The plugin never sizes, places or cancels orders, and every bot order needs a risk
decision.

| Field | Value | Origin |
| --- | --- | --- |
| Sizing method | none in the source; stake size is a bot setting | source |
| Suggested hint | fixed fraction under the risk policy (proposed) | proposed |
| Stop distance for sizing | 10% below entry, from the source stop | adapted |
| Exposure ceilings | per-product and total ceilings stay in risk policy, not in the plugin | decided |

Ceiling breaches are rejected, never resized (**agreed direction**). Today risk.py instead shrinks the
quantity to the tightest cap and reports the binding cap, so this is an engine change (section 17).

risk.py requires a stop price for a BUY (MISSING_STOP_PRICE). Strategy001 has a 10% stop, so it can
supply one. The conflict between that check and a declared "stop_loss: none" does not arise for
Strategy001 as sourced, but it would arise if a later variant dropped the stop.

## 7. Parameters table

| Name | Default | Type | Range / sweep | Origin | Definition | Warmup contribution |
| --- | --- | --- | --- | --- | --- | --- |
| ema_fast | 20 | int | fixed in source | source | EMA of close, timeperiod 20 | 20 candles, plus seed history |
| ema_mid | 50 | int | fixed in source | source | EMA of close, timeperiod 50 | 50 candles, plus seed history |
| ema_slow | 100 | int | fixed in source | source | EMA of close, timeperiod 100 (signal exit only) | 100 candles, plus seed history |
| stoploss | -0.10 | ratio | fixed in source | source | stop at entry x (1 - 0.10) | none |
| minimal_roi | {"0": 0.05, "20": 0.04, "30": 0.03, "60": 0.01} | minutes to ratio | fixed in source | source | see section 5 | none |
| trailing_stop | False | bool | fixed in source | source | trailing disabled | none |
| exit_profit_only | True | bool | fixed in source | source | signal exit only when in profit | none |
| max_signal_age_candles | 1 | int | 1 or 2 | accepted as proposed, provisional | section 3 | none |

Indicator definitions the plugin must match or declare:

- **EMA**: the source uses TA-Lib EMA (ta.EMA). TA-Lib seeds EMA with the simple average of the first
  period closes and then applies smoothing factor 2 / (period + 1). The existing strategy code seeds
  EMA with the first close instead. The two differ early in the series and converge with history.
  The plugin uses the TA-Lib-style seeding (decided 2026-12-16; open decision 3).
- **Heikin-Ashi**: the source uses qtpylib.heikinashi, which calls TA-Lib HA. ha_close = (open + high +
  low + close) / 4. ha_open of the first bar = (open + close) / 2; each later ha_open = (previous
  ha_open + previous ha_close) / 2. TA-Lib skips an unstable period at the start of the series (about
  15 bars by default), so the first Heikin-Ashi values depend on where the history starts.
- **crossed_above**: a > b now and a <= b on the previous candle (qtpylib definition).

## 8. Evaluation and fill timing

| Field | Value | Origin |
| --- | --- | --- |
| evaluate_on | close | decided default; source processes only new candles |
| Entry fill assumption | next primary candle open (runner default, provisional) | provisional |
| Source order types | entry limit, exit limit, stoploss market, stoploss_on_exchange False | source |
| Close-based exits fill | at the close of the candle where they fire (runner) | provisional |
| Price exits fill | at the level, or at the candle open if it opens beyond the level (runner) | provisional |

The source's limit entry and limit exit orders are not modeled by the runner, which fills at the next
open and has no unfilled-entry state. How to model them, and when an entry order counts as unfilled,
is decided 2026-12-16 (open decision 8): keep next-open fills for backtests.

## 9. Re-entry and scaling

| Field | Value | Origin |
| --- | --- | --- |
| Positions | one at a time per strategy (runner, provisional) | provisional |
| Scaling | none | proposed; risk.py rejects adding with POSITION_ALREADY_OPEN |
| Cooldown | none in the source | source |
| Re-entry on the same signal | never; a closed signal does not re-enter | decided |
| New entry after exit | needs a new event signal (a new cross) | adapted |

Signal lifecycle (**decided**): active (valid, unused), then in use (order open or filled, position
open), then closed (retired, no re-entry on the same signal); or active to expired (aged out unused).
One order per signal. Every exit order references the entry signal's ID.

Open: an entry order cancelled or expired before any fill. One option already recorded is to close the
signal with exit reason unfilled (open decision 10, decided 2026-12-16).

## 10. Evidence fields

| Field | Value |
| --- | --- |
| Market | XRP-USD, Coinbase, 5m |
| Period | not yet run |
| Status | to_be_measured |
| Published figures | none in the source repository |
| Costs included | not yet run; fee rate to be declared per run |
| Out-of-sample | not yet run |
| Checks to report | lookahead check (truncate at each decision time, earlier signals unchanged); per-candidate invalidation results; count of how often the signal exit fires |

Metrics are reported together: trade count, win rate, expectancy, profit factor, max drawdown. Never
win rate alone.

Observation from the four-strategy research, not a claim by the source author: a 10% stop against
targets of 1% to 5% needs a high win rate to break even, and the signal exit depends on EMA50
crossing above EMA100, which is usually a bullish event, so it may rarely coincide with a red
Heikin-Ashi candle below EMA20.

## 11. Library card

- Description: short-term 5-minute trend start from an EMA20/50 cross with smoothed-candle
  confirmation.
- Tags: momentum, moving-average-cross, heikin-ashi, 5m, crypto-framework.
- Glyph: empty (optional; never required).
- The card carries no rules.

## 12. Attribution

| Field | Value |
| --- | --- |
| Author | Gerald Lonlas (file header); freqtrade contributors |
| License | GPL-3.0 (repository LICENSE) |
| Source | https://github.com/freqtrade/freqtrade-strategies/blob/main/user_data/strategies/Strategy001.py |
| Last change to the file | commit 6fce5f382beb, 2023-07-15 |
| Retrieved | 2026-12-15 |
| Code reuse | reimplemented_from_rules (copying the file would bring GPL-3.0 share-alike duties) |
| Source quality | framework sample; the repository presents these strategies as educational starting points |

## 13. Visibility

private (decided 2026-12-16; open decision 11). Visibility public would publish the card only,
never the full rules, unless the owner chooses otherwise.

## 14. Long-only adaptation record

- source_direction: long (the file defines only enter_long and exit_long).
- Adaptations: run on XRP-USD only; ROI minutes mapped to 5m candles; max signal age, invalidation
  candidates and risk hints added by us; our own signal IDs and lifecycle.

## 15. Source rules as written

From FreqTrade https://raw.githubusercontent.com/freqtrade/freqtrade-strategies/main/user_data/strategies/Strategy001.py
(retrieved 2026-12-15):

~~~python
minimal_roi = {
    "60":  0.01,
    "30":  0.03,
    "20":  0.04,
    "0":  0.05
}
stoploss = -0.10
timeframe = '5m'
trailing_stop = False
trailing_stop_positive = 0.01
trailing_stop_positive_offset = 0.02
process_only_new_candles = True
use_exit_signal = True
exit_profit_only = True
ignore_roi_if_entry_signal = False
order_types = {
    'entry': 'limit',
    'exit': 'limit',
    'stoploss': 'market',
    'stoploss_on_exchange': False
}

# populate_indicators
dataframe['ema20'] = ta.EMA(dataframe, timeperiod=20)
dataframe['ema50'] = ta.EMA(dataframe, timeperiod=50)
dataframe['ema100'] = ta.EMA(dataframe, timeperiod=100)
heikinashi = qtpylib.heikinashi(dataframe)
dataframe['ha_open'] = heikinashi['open']
dataframe['ha_close'] = heikinashi['close']

# populate_entry_trend
qtpylib.crossed_above(dataframe['ema20'], dataframe['ema50']) &
(dataframe['ha_close'] > dataframe['ema20']) &
(dataframe['ha_open'] < dataframe['ha_close'])  # green bar
-> 'enter_long' = 1

# populate_exit_trend
qtpylib.crossed_above(dataframe['ema50'], dataframe['ema100']) &
(dataframe['ha_close'] < dataframe['ema20']) &
(dataframe['ha_open'] > dataframe['ha_close'])  # red bar
-> 'exit_long' = 1
~~~

informative_pairs returns an empty list. The file sets no startup_candle_count and no max open trade
duration.

## 16. Plugin contract mapping

The backtest runner's provisional plugin contract:

| Contract item | Strategy001 |
| --- | --- |
| manifest dict | section 20 |
| evaluate_entry(candles, evaluated_at, params) | returns one of signal, no_signal, no_setup, stale, incomplete, using section 3 |
| evaluate_exit(candles, evaluated_at, params, position) | returns ExitDecision(invalidation, signal_exit); invalidation per candidate A (decided); signal_exit per section 5 |
| Only closed candles visible | yes; Heikin-Ashi and EMAs computed from closed 5m candles only |
| Invalidation required | declared; candidate A is chosen, so this requirement is met |
| Stop percent or ATR | percent, 10 |
| Trailing stop | none |
| Single or time-relaxing target | time-relaxing schedule, section 5 |
| Signal exit | yes, source exit condition |
| Max hold | none |
| Entries fill at next open | provisional runner default |
| One position at a time | provisional runner default |
| Open trade at end | closed at last close as end_of_data |

The plugin holds no state between calls. Any state an exit needs (for example whether the trade is in
profit) must be derivable from the journaled entry and the closed candles since entry. The runner's
PositionView carries entry_price, candles_held, highest_high and highest_close, but not the current
close as a named field; the plugin can read the latest closed primary candle from its inputs.

## 17. Engine requirements

From the survey's engine-change findings and the agreed direction (engines change to fit the plugin
contract; risk and execution rules stay with the engine):

| Requirement | Strategy001 needs it? | Today |
| --- | --- | --- |
| Plugin loader and manifest validator: ID and version match, invalidation required, max age 1 or 2, futures fields rejected on spot | yes | runner validates a subset; no app loader |
| Derived series (Heikin-Ashi) assembled from closed candles | yes | not supported |
| Warmup per series, return incomplete until met | yes | hardcoded lengths in the existing strategy |
| Event vs state signals | event | runner supports trigger_kind |
| Separate exit evaluation call | yes | runner has evaluate_exit |
| Invalidation candidates run and compared in backtest, selection recorded | yes | runner runs one manifest at a time; no candidate comparison |
| Stop as protective level checked intrabar | yes (10%) | runner checks intrabar on candle high/low; orders have only limit and market |
| Targets with time-relaxing schedule | yes | runner supports schedule |
| Signal exit recorded apart from invalidation | yes | runner supports it |
| Profit-only signal exit | yes (exit_profit_only = True) | not supported |
| Risk decision for every bot order | yes | risk evaluation exists |
| Ceiling breaches rejected, never resized | yes | risk.py shrinks quantity to the tightest cap |
| Signal journal: lifecycle, one order per signal, exits linked to entry signal | yes | strategy_signal stored as an opaque reference |
| Exit reason set including signal_exit and unfilled, keeping external_signal and interference | yes | runner produces its subset |
| Scaling | no (none) | POSITION_ALREADY_OPEN blocks adding |
| Stop none with reason | no (stop declared) | MISSING_STOP_PRICE for a BUY without a stop |

## 18. Trading mode and paper-only rule

- Real paper trading is the main mode. The strategy never risks meaningful money.
- Real Coinbase connections are allowed.
- While developing live-bot features, live orders may run at tiny sizes to practice full order
  cycles. Coinbase's XRP-USD minimum is $1 per order.
- This spec covers backtest and paper evaluation only. It does not authorize any live order.

## 19. Open decisions

1. strategy_id and strategy_version naming. **Resolved 2026-12-16 (Kryso):** keep the format used in the strategy ID field, but remove the version number that was tagged into the strategy ID, because that version was a carryover from the source material that inspired the readable manifest and did not need to be brought over. The strategy ID is `freqtrade-strategy001-ema-cross-ha-long`. The separate strategy_version stays "1".
2. Whether a change to a tunable parameter value bumps strategy_version or only the configuration revision. **Resolved 2026-12-16 (Kryso), corrected the same day:** A tunable parameter for a strategy only gets a version number after it has been validated. Changing parameters to function at different timeframes is a configuration revision, not a version bump. If a better tuning of the parameters is found for a configuration revision, that better tuning constitutes a version bump.
3. Indicator definitions and warmup: TA-Lib-style EMA seeding versus the existing first-close seeding; Heikin-Ashi unstable period; declared input window and warmup (proposed 300 closed 5m candles). **Decided 2026-12-16 (Kryso):** use TA-Lib-style EMA seeding (the simple average of the first period, then smoothing) to match the source. Fix the input window at 300 closed 5m candles, as the draft manifest proposes, and return `incomplete` below that. If matching the source exactly matters, compare cross signals against a TA-Lib or freqtrade run on the same candles.
4. Which invalidation candidate is chosen. **Decided 2026-12-16 (Kryso):** candidate A, EMA20 crosses back below EMA50. B, C, D and E are rejected alternatives kept for historical reference.
5. Max signal age: proposed 1 candle; 2 is allowed up to the hard cap. **Accepted as proposed 2026-12-16 (Kryso), provisional:** 1 candle.
6. Profit-only signal exit: how "in profit" is measured (close versus entry, with or without fees), and whether the runner gains that condition or the plugin applies it inside evaluate_exit. **Leaning 2026-12-16 (Kryso), not resolved:** the runner owns the in-profit condition check, and fees are included in the in-profit determination. **Decided 2026-12-16 (Kryso):** measure "in profit" at the latest closed 5m close, where a signal exit fills, and require the fee-inclusive net return to be strictly above 0. With the leaning above, decision 6 is decided. The comparison with freqtrade's exit_profit_only was not verified.
7. Target schedule: confirm the minutes-to-candles mapping and candles_held counting; whether ROI is compared with fees; strict versus inclusive level touch. **Decided 2026-12-16 (Kryso):** confirm the mapping 0/4/6/12, and record that the runner checks the target against the candle high, so a step applies from the start of the candle it is mapped to (step 4 applies during the candle from minute 15 to 20). Keep the target level itself gross, and judge net results with fees afterward; freqtrade's ROI fee handling was not verified. Keep the inclusive touch (high >= level). Whether round-trip fees exceed the 1% step after 60 minutes needs a backtest with a declared fee rate.
8. Fill model: next-open fills versus the source's limit entry and exit orders; when an entry counts as unfilled. **Decided 2026-12-16 (Kryso):** keep next-open fills for backtests and record them as an assumption. Define "unfilled" only in paper execution, where orders already have cancelled and expired states. The runner has no unfilled state and no limit-order model.
9. Same-candle exit priority for Strategy001: keep the runner default or adopt another order; how candidate E (invalidation coinciding with the stop) is recorded. **Decided 2026-12-16 (Kryso):** keep the runner default (stop, trailing_stop, invalidation, target, signal_exit, timed_out), which assumes the worse case when the intrabar path is unknown. The candidate E part is moot because E is rejected under decision 4. Whether freqtrade's order would change results needs a backtest.
10. Entry order cancelled or expired unfilled: terminal signal state and reason (unfilled is one recorded option). **Decided 2026-12-16 (Kryso):** the signal ends closed with exit reason unfilled.
11. Visibility of this spec and its card. **Decided 2026-12-16 (Kryso):** private, as proposed. It can change later without affecting runs.
12. Manifest format (plain dict in the runner today; format not decided). **Decided 2026-12-16 (Kryso):** keep the runner's plain dict for lab runs. Settle the format together with the strategy authoring model: reviewed Python templates plus declarative specs.
13. Location: this file starts a new strategies/ folder because the repo had no strategies or plugins folder. **Decided 2026-12-16 (Kryso):** keep strategies/.
14. Exit types versus thesis (conventions rule, section 21): Strategy001 declares both a time-relaxing target and a profit-only signal exit. Which of those its thesis makes appropriate, and whether both stay, is not decided here. **Decided 2026-12-16 (Kryso), pending backtest confirmation:** keep both for the first faithful run, since both are source rules. Then compare exit-reason counts and expectancy with and without each.

## 20. Draft machine-readable manifest

Provisional shape, following the runner's plain-dict manifest. Invalidation is now chosen
(candidate A, decided 2026-12-16).

~~~yaml
manifest_version: draft-0
contract_version: 1
strategy_id: freqtrade-strategy001-ema-cross-ha-long
strategy_version: "1"
identity:
  name: Freqtrade Strategy001 (EMA20/50 cross with Heikin-Ashi confirmation)
  family: momentum_ma_cross
  thesis: A fast average crossing above a medium one, confirmed by a green smoothed candle above the fast average, starts a short-term up-move.
market:
  symbols: [XRP-USD]
  type: spot
  direction: long_only
primary_timeframe: 5m
informative_timeframes: []
derived_series:
  - { name: heikin_ashi, source: 5m, origin: source }
warmup: { 5m: 300 }            # decided 2026-12-16
input_windows: { 5m: 300 }     # decided 2026-12-16
evaluate_on: close
entry:
  trigger_kind: event
  rule: crossed_above(ema20, ema50) and ha_close > ema20 and ha_open < ha_close
  origin: source
max_signal_age_candles: 1      # accepted as proposed, provisional; default 1, hard cap 2
invalidation:
  chosen: A                     # decided 2026-12-16 (Kryso)
  rule: crossed_below(ema20, ema50)
  checked_on: 5m_close
  rejected_alternatives:        # historical reference only, not active
    - { id: B, rule: ha_close < ema20, checked_on: 5m_close }
    - { id: C, rule: ha_close < ha_open, checked_on: 5m_close }
    - { id: D, rule: close < ema50, checked_on: 5m_close }
    - { id: E, rule: price <= entry_price * 0.90, checked_on: intrabar, coincides_with: stop_loss }
exits:
  stop_loss: { type: percent, pct: 10, origin: source }
  target:
    schedule:
      - { after_candles: 0, pct: 5 }
      - { after_candles: 4, pct: 4 }
      - { after_candles: 6, pct: 3 }
      - { after_candles: 12, pct: 1 }
    origin: source
    mapping: adapted   # minutes 0/20/30/60 to 5m candles
  signal_exit:
    rule: crossed_above(ema50, ema100) and ha_close < ema20 and ha_open > ha_close
    profit_only: true
    origin: source
  trailing_stop: { none: true, reason: "trailing_stop = False in source", origin: source }
  max_hold: { none: true, reason: "no time limit in source", origin: source }
  priority: [stop, trailing_stop, invalidation, target, signal_exit, timed_out]   # provisional runner default
risk_hints:
  stop_distance_pct: 10
  sizing: undecided
evaluation:
  fill_assumption: next_open   # provisional
reentry:
  scaling: none
  cooldown: none
  requires_new_signal: true
evidence:
  status: to_be_measured
library_card:
  description: Short-term 5-minute trend start from an EMA20/50 cross with smoothed-candle confirmation.
  tags: [momentum, moving-average-cross, heikin-ashi, 5m, crypto-framework]
  glyph: []
attribution:
  author: Gerald Lonlas; freqtrade contributors
  license: GPL-3.0
  source: https://github.com/freqtrade/freqtrade-strategies/blob/main/user_data/strategies/Strategy001.py
  code_reuse: reimplemented_from_rules
  retrieved: 2026-12-15
visibility: private
long_only_adaptation:
  source_direction: long
  adaptations: [XRP-USD only, ROI minutes mapped to 5m candles, max signal age added, invalidation candidates added]
~~~

## 21. Conventions

Standing rule for the strategy spec workflow (**proposed** 2026-12-16, from the call; recorded here because the workflow document has not been written yet):

Each strategy must declare which exit types are appropriate to its thesis and use only those. The four exit types from the plugin contract are:

| Exit type | Fits a thesis where |
| --- | --- |
| `target` | Fixed or time-relaxing profit target, for non-trending theses. |
| Trailing stop | Trend strategies. |
| `signal_exit` | The edge is spent. |
| `invalidation` | The thesis is broken. |

A strategy should not include exits that contradict its thesis type.

Applied to this draft: Strategy001 currently declares a time-relaxing target and a profit-only signal exit, plus the required invalidation (candidate A, decided 2026-12-16) and a 10% stop-loss from the source. The stop-loss is not one of the four exit types named in this rule. Whether the target, the signal exit, or both fit Strategy001's thesis is open decision 14, decided 2026-12-16 pending backtest confirmation: keep both for the first faithful run. No exit was removed.

Versioning convention (**corrected** 2026-12-16, Kryso; open decision 2):

A tunable parameter for a strategy only gets a version number after it has been validated. Changing parameters to function at different timeframes is a configuration revision, not a version bump. If a better tuning of the parameters is found for a configuration revision, that better tuning constitutes a version bump.
