"""Sweep the Connors RSI(2) pullback plugin across candle timeframes built from the 5m files.

For each timeframe (15m, 1h, 4h, 1d) and entry threshold (RSI(2) below 5 or 10), the plugin runs
through backend/backtest_runner.py. Exits never depend on the fee (there is no profit-only rule), so
each configuration runs once at fee 0 and the net results at 0.1% and 0.25% per side are computed
from the same trades with the runner's fee formula; one runner run at 0.25% per configuration checks
that. The output is a compact summary per configuration (no per-candle rows): trade statistics,
mean-reversion character measures, drawdowns on a one-unit-stake basis and compounded, exit kinds,
exit and fill variants, overlap with the Strategy001 first run and with Turtle S1 on 1h, and a
compact trade list.

Run rules (from strategies/rsi2_pullback_spec.md):
- candles of the target timeframe are built from closed 5m candles, aligned to UTC multiples of the
  timeframe; buckets missing any 5m candle are dropped (the runner's resample helper);
- decision points are closes of the target timeframe; the plugin sees only the latest input_window
  (210) closed candles; entries fill at the next candle open;
- signal exit (close above SMA 5) and invalidation (close below SMA 200) at the close; max hold 10
  candles; no price stop, no target; one position at a time; fees are a fraction per side.

Data: the same local Coinbase XRP-USD 5m files the earlier runs used, read-only, outside this
repository. Shared helpers (data loading, trade metrics) come from baselines/build_turtle_s1_sweep.py.

Usage (from the repository root):
    .venv/Scripts/python.exe baselines/build_rsi2_sweep.py --data-dir <folder with the CSV files>
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import backtest_runner as br  # noqa: E402
from baselines import build_turtle_s1_sweep as tsweep  # noqa: E402
from strategies import rsi2_pullback as r2  # noqa: E402
from strategies import turtle_s1 as t1  # noqa: E402

NAME = "rsi2_sweep_2026-12-16"
TIMEFRAMES = ("15m", "1h", "4h", "1d")
THRESHOLDS = (5, 10)
FEE_RATES = ("0", "0.001", "0.0025")
CHECK_FEE = "0.0025"
VARIANT_THRESHOLD = 10
VARIANTS = {
    "no_invalidation": {"invalidation_below_trend_sma": False},
    "no_max_hold": {"max_hold_candles": None},
    "source_exits_only": {"invalidation_below_trend_sma": False, "max_hold_candles": None},
}
TURTLE_COMPARISON = {"timeframe": "1h", "skip_after_winner": True}
STRATEGY001_RESULT = ROOT / "baselines" / "strategy001_first_run_2026-12-16.json"
# Reference bands for "still behaves like a mean-reversion pullback system". Rules of thumb from the
# short-term trading literature, not thresholds from the source; judged on the gross (0 fee) run.
MR_BANDS = {"win_rate_min": 0.60, "payoff_ratio_max": 1.0, "top10_share_of_gross_profit_max": 0.40,
            "avg_hold_candles_max": 10, "min_trades_for_judgement": 30}
D0 = Decimal(0)


def with_fee(trades: list[dict], fee: str) -> list[dict]:
    """Same trades with net returns at another fee, using the runner's formula."""
    f = Decimal(fee)
    out = []
    for t in trades:
        entry, exit_ = Decimal(t["entry_price"]), Decimal(t["exit_price"])
        out.append(dict(t, net_return=str((exit_ * (1 - f)) / (entry * (1 + f)) - 1)))
    return out


def metrics(trades: list[dict], tf_seconds: int) -> dict:
    m = tsweep.trade_metrics(trades, tf_seconds)
    if not trades:
        return m
    nets = sorted(Decimal(t["net_return"]) for t in trades)
    losses = [x for x in nets if x <= 0]
    k = max(1, math.ceil(len(nets) / 10))
    gross_loss = -sum(losses, D0)
    m["bottom10_share_of_gross_loss"] = (tsweep.r6(-sum((x for x in nets[:k] if x <= 0), D0) / gross_loss)
                                         if gross_loss else None)
    m["avg_hold_candles"] = round(sum(t["candles_held"] for t in trades) / len(trades), 2)
    return m


def exit_kinds(trades: list[dict]) -> dict:
    out: dict = {}
    for t in trades:
        item = out.setdefault(t["exit_reason"], {"count": 0, "sum": D0})
        item["count"] += 1
        item["sum"] += Decimal(t["gross_return"])
    return {k: {"count": v["count"], "mean_gross_return": tsweep.r6(v["sum"] / v["count"])}
            for k, v in sorted(out.items())}


def mr_checks(m: dict) -> dict:
    enough = m.get("trade_count", 0) >= MR_BANDS["min_trades_for_judgement"]
    win = m.get("win_rate") is not None and m["win_rate"] >= MR_BANDS["win_rate_min"]
    pay = m.get("payoff_ratio") is not None and m["payoff_ratio"] <= MR_BANDS["payoff_ratio_max"]
    spread = (m.get("top10_share_of_gross_profit") is not None
              and m["top10_share_of_gross_profit"] <= MR_BANDS["top10_share_of_gross_profit_max"])
    short = m.get("avg_hold_candles") is not None and m["avg_hold_candles"] <= MR_BANDS["avg_hold_candles_max"]
    return {"enough_trades": enough, "high_win_rate": win, "small_payoff": pay, "profit_spread_out": spread,
            "short_holds": short, "mean_reversion_character": bool(enough and win and pay and spread and short)}


def overlap(ours: list[dict], other: list[dict], first_eval: int, last_eval: int) -> dict:
    """In-market time and daily results over our evaluation range (both sides at 0.25%/side)."""
    count = (last_eval - first_eval) // 300
    other = [t for t in other if int(t["exit_time"]) > first_eval and int(t["entry_time"]) < last_eval]
    a = tsweep.in_market(ours, first_eval, count)
    b = tsweep.in_market(other, first_eval, count)
    sa, sb = sum(a), sum(b)
    sab = sum(1 for x, y in zip(a, b) if x and y)
    denom = math.sqrt(sa * (count - sa) * sb * (count - sb)) if sa and sb and sa < count and sb < count else 0
    days = range(first_eval // 86400, last_eval // 86400 + 1)

    def daily(trades):
        out = {d: 0.0 for d in days}
        for t in trades:
            d = int(t["exit_time"]) // 86400
            if d in out:
                out[d] += float(t["net_return"])
        return [out[d] for d in days]

    entries_inside = sum(1 for t in ours
                         if b[min(count - 1, max(0, (int(t["entry_time"]) - first_eval) // 300))])
    return {
        "rsi2_in_market_share": tsweep.r6(sa / count),
        "other_in_market_share": tsweep.r6(sb / count),
        "other_in_market_share_while_rsi2_in": tsweep.r6(sab / sa) if sa else None,
        "jaccard_in_market": tsweep.r6(sab / (sa + sb - sab)) if sa + sb - sab else None,
        "phi_in_market": tsweep.r6((count * sab - sa * sb) / denom) if denom else None,
        "daily_net_return_correlation": tsweep.r6(tsweep.pearson(daily(ours), daily(other))),
        "rsi2_entries_while_other_in_market": entries_inside,
        "rsi2_trades": len(ours),
        "other_trades_in_range": len(other),
    }


def compact_trades(trades: list[dict]) -> list[list]:
    return [[t["entry_time_utc"], t["exit_time_utc"], t["entry_price"], t["exit_price"], t["exit_reason"],
             t["candles_held"]] for t in trades]


def summary_at_fees(trades: list[dict], secs: int) -> dict:
    return {fee: metrics(with_fee(trades, fee), secs) for fee in FEE_RATES}


def build(data_dir: Path) -> dict:
    five, sources = tsweep.load_5m(data_dir)
    s001 = json.loads(STRATEGY001_RESULT.read_text(encoding="utf-8"))["trades"] if STRATEGY001_RESULT.exists() else []
    series_by_tf = {tf: br.resample(five, "5m", tf) for tf in TIMEFRAMES}
    turtle_tf = TURTLE_COMPARISON["timeframe"]
    turtle = br.run_backtest(t1.TurtleS1Plugin(TURTLE_COMPARISON),
                             {turtle_tf: br.Series(turtle_tf, series_by_tf[turtle_tf])},
                             symbol=t1.SYMBOL, fee_rate="0.0025")["trades"]
    configs = []
    for tf in TIMEFRAMES:
        rows = series_by_tf[tf]
        secs = br.TIMEFRAME_SECONDS[tf]
        series = {tf: br.Series(tf, rows)}
        for threshold in THRESHOLDS:
            params = {"timeframe": tf, "rsi_entry_below": threshold}
            base = br.run_backtest(r2.RSI2PullbackPlugin(params), series, symbol=r2.SYMBOL, fee_rate="0")
            check = br.run_backtest(r2.RSI2PullbackPlugin(params), series, symbol=r2.SYMBOL, fee_rate=CHECK_FEE)
            if check["evaluations"] != base["evaluations"]:
                raise SystemExit(f"evaluations differ at {CHECK_FEE} for {tf}")
            derived = with_fee(base["trades"], CHECK_FEE)
            if [t["net_return"] for t in check["trades"]] != [t["net_return"] for t in derived]:
                raise SystemExit(f"fee formula check failed for {tf} {threshold}")
            evals = base["evaluations"]
            first_eval, last_eval = evals[0][0], evals[-1][0]
            first_signal_possible = next((row[0] for row in evals if row[1] != "incomplete"), None)
            first_close = next(c.close for c in rows if c.time + secs == first_signal_possible)
            by_fee = summary_at_fees(base["trades"], secs)
            item = {
                "timeframe": tf,
                "rsi_entry_below": threshold,
                "configuration_revision": r2.configuration_revision(params),
                "parameters": r2.normalize_params(params),
                "candles": len(rows),
                "evaluation_range_utc": [br.iso(first_eval), br.iso(last_eval)],
                "first_decision_after_warmup_utc": br.iso(first_signal_possible),
                "usable_decision_points": sum(1 for row in evals if row[1] != "incomplete"),
                "outcome_counts": base["metadata"]["outcome_counts"],
                "buy_and_hold_return_after_warmup": tsweep.r6(rows[-1].close / first_close - 1),
                "by_fee": by_fee,
                "fee_check": {"fee": CHECK_FEE, "runner_matches_formula": True},
                "exit_kinds": exit_kinds(base["trades"]),
                "open_at_end": base["pnl"]["open_at_end"],
                "mean_reversion_checks_gross": mr_checks(by_fee["0"]),
                "overlap_at_0.0025": {
                    "strategy001_first_run": overlap(with_fee(base["trades"], "0.0025"), s001, first_signal_possible,
                                                     last_eval) if s001 else None,
                    "turtle_s1_1h_filter_on": overlap(with_fee(base["trades"], "0.0025"), turtle, first_signal_possible,
                                                      last_eval),
                },
                "trades": compact_trades(base["trades"]),
            }
            if threshold == VARIANT_THRESHOLD:
                variants = {}
                for name, change in VARIANTS.items():
                    res = br.run_backtest(r2.RSI2PullbackPlugin(dict(params, **change)), series, symbol=r2.SYMBOL)
                    variants[name] = {"exit_kinds": exit_kinds(res["trades"]), "by_fee": summary_at_fees(res["trades"], secs)}
                res = br.run_backtest(r2.RSI2PullbackPlugin(params), series, symbol=r2.SYMBOL, fill_timing="signal_close")
                variants["fill_at_signal_close"] = {"exit_kinds": exit_kinds(res["trades"]),
                                                    "by_fee": summary_at_fees(res["trades"], secs)}
                item["variants"] = variants
            configs.append(item)
    return {
        "metadata": {
            "baseline": NAME,
            "strategy_id": r2.STRATEGY_ID,
            "strategy_version": r2.STRATEGY_VERSION,
            "strategy_code_commit": tsweep.git_commit_for("strategies/rsi2_pullback.py"),
            "strategy_code_sha256": tsweep.sha256(ROOT / "strategies" / "rsi2_pullback.py"),
            "runner_code_sha256": tsweep.sha256(ROOT / "backend" / "backtest_runner.py"),
            "symbol": r2.SYMBOL,
            "data_source": {"kind": "local CSV files of Coinbase XRP-USD candles, stored outside this repository, "
                                    "read-only", "files": sources},
            "candle_counts": {"5m": len(five), **{tf: len(series_by_tf[tf]) for tf in TIMEFRAMES}},
            "time_range": {"first_5m_open_utc": br.iso(five[0].time), "last_5m_close_utc": br.iso(five[-1].time + 300)},
            "fee_rates_per_side": list(FEE_RATES),
            "mean_reversion_bands": MR_BANDS,
            "variants_note": f"variants run at threshold {VARIANT_THRESHOLD}; proposed exits = signal exit + "
                             "invalidation + max hold 10; fill_at_signal_close uses the proposed exits",
            "comparisons": {"strategy001": STRATEGY001_RESULT.name,
                            "turtle_s1": dict(TURTLE_COMPARISON, configuration_revision=t1.configuration_revision(
                                TURTLE_COMPARISON), trades=len(turtle))},
            "metric_notes": {
                "payoff_ratio": "average winning net return / absolute average losing net return",
                "top10_share_of_gross_profit": "sum of the best 10% of trades (rounded up) that are winners / sum of all winners",
                "bottom10_share_of_gross_loss": "sum of the worst 10% of trades that are losers / sum of all losers",
                "max_drawdown_one_unit": "largest peak-to-trough fall of the running sum of net returns, in units of one stake",
                "max_drawdown_compounded": "largest peak-to-trough fall of equity when each trade compounds the whole stake",
                "overlap": "measured from the first decision after warmup to the last evaluation; daily results by exit UTC day",
                "trades_format": "[entry_time_utc, exit_time_utc, entry_price, exit_price, exit_reason, candles_held]",
            },
        },
        "configs": configs,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Connors RSI(2) pullback timeframe sweep.")
    parser.add_argument("--data-dir", required=True, help="folder holding the local Coinbase CSV files")
    parser.add_argument("--out-dir", default=str(ROOT / "baselines"))
    args = parser.parse_args(argv)
    payload = build(Path(args.data_dir))
    payload["generation"] = {
        "command": ".venv/Scripts/python.exe baselines/build_rsi2_sweep.py --data-dir <folder with the CSV files>",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "generation holds non-comparable facts; everything else is deterministic",
    }
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{NAME}.json").write_text(json.dumps(payload, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps([{k: c[k] for k in ("timeframe", "rsi_entry_below", "outcome_counts",
                                        "mean_reversion_checks_gross")} for c in payload["configs"]], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
