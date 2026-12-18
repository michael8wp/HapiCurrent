"""Sweep the Turtle System 1 plugin across candle timeframes built from the 5m files.

For each timeframe (15m, 1h, 4h, 1d), with the skip-after-winner filter on and off, and at fees of
0, 0.1% and 0.25% per side, the plugin runs through backend/backtest_runner.py. The output is a
compact summary per configuration (no per-candle rows): trade statistics, trend-character
measures, drawdowns on a one-unit-stake basis and compounded, exit kinds, overlap with the
Strategy001 first run, and a compact trade list.

Run rules (from strategies/turtle_s1_spec.md):
- candles of the target timeframe are built from closed 5m candles, aligned to UTC multiples of the
  timeframe; buckets missing any 5m candle are dropped;
- decision points are closes of the target timeframe; the plugin sees only the latest input_window
  closed candles; entries fill at the next candle open;
- 2N stop (N = Wilder ATR 20 at the signal close) and 10-candle channel exit, both intrabar;
- one position at a time, one unit, no pyramiding; fees are a fraction per side, declared per run.

Data: the same local Coinbase XRP-USD 5m files the Strategy001 first run used, read-only, outside
this repository.

Usage (from the repository root):
    .venv/Scripts/python.exe baselines/build_turtle_s1_sweep.py --data-dir <folder with the CSV files>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import backtest_runner as br  # noqa: E402
from strategies import turtle_s1 as t1  # noqa: E402

NAME = "turtle_s1_sweep_2026-12-16"
FILES_5M = ("xrp_usd_5m_coinbase_old180d.csv", "xrp_usd_5m_coinbase_hist_180d.csv", "xrp_usd_5m_coinbase_60d.csv")
TIMEFRAMES = ("15m", "1h", "4h", "1d")
FILTERS = (True, False)
# Fee per side. 0 shows the gross result; the others are declared assumptions, not quotes.
FEE_RATES = ("0", "0.001", "0.0025")
STRATEGY001_RESULT = ROOT / "baselines" / "strategy001_first_run_2026-12-16.json"
# Reference bands for "still behaves like a trend-following breakout system". Rules of thumb from the
# trend-following literature, not thresholds from the source; judged on the gross (0 fee) run.
TREND_BANDS = {"win_rate_max": 0.45, "payoff_ratio_min": 2.0, "top10_share_of_gross_profit_min": 0.40,
               "min_trades_for_judgement": 30}
D0 = Decimal(0)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_commit_for(path: str) -> str | None:
    try:
        out = subprocess.run(["git", "log", "-1", "--format=%H", "--", path], cwd=ROOT, capture_output=True,
                             text=True, check=True)
        return out.stdout.strip() or None
    except Exception:
        return None


def load_5m(data_dir: Path) -> tuple[list[br.Candle], list[dict]]:
    five: dict[int, br.Candle] = {}
    sources = []
    for name in FILES_5M:
        rows = br.read_candles_csv(data_dir / name, "time_utc")
        for c in rows:
            if c.time in five and five[c.time] != c:
                raise SystemExit(f"conflicting 5m rows at {c.time}")
            five[c.time] = c
        sources.append({"file": name, "timeframe": "5m", "rows": len(rows), "sha256": sha256(data_dir / name)})
    candles = [five[t] for t in sorted(five)]
    for left, right in zip(candles, candles[1:]):
        if right.time - left.time != 300:
            raise SystemExit(f"5m gap between {left.time} and {right.time}")
    return candles, sources


def r6(x) -> float | None:
    return None if x is None else round(float(x), 6)


def exit_kind(trade: dict) -> str:
    if trade["exit_reason"] == "stop":
        return "channel_exit" if trade["exit_detail"].startswith("trailing_stop") else "stop_2n"
    return trade["exit_reason"]


def trade_metrics(trades: list[dict], tf_seconds: int) -> dict:
    nets = [Decimal(t["net_return"]) for t in trades]
    n = len(nets)
    if not n:
        return {"trade_count": 0}
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    avg_win = sum(wins, D0) / len(wins) if wins else None
    avg_loss = sum(losses, D0) / len(losses) if losses else None
    payoff = avg_win / -avg_loss if wins and losses and avg_loss != 0 else None
    gross_profit, gross_loss = sum(wins, D0), -sum(losses, D0)
    k = max(1, math.ceil(n / 10))
    top = sorted(nets, reverse=True)[:k]
    total = sum(nets, D0)
    cum = peak = dd_unit = D0
    equity = peak_c = Decimal(1)
    dd_comp = D0
    for x in nets:  # trades are in time order
        cum += x
        peak = max(peak, cum)
        dd_unit = max(dd_unit, peak - cum)
        equity *= 1 + x
        peak_c = max(peak_c, equity)
        dd_comp = max(dd_comp, (peak_c - equity) / peak_c)
    holds = sorted(t["candles_held"] * tf_seconds / 3600 for t in trades)
    return {
        "trade_count": n,
        "win_rate": r6(Decimal(len(wins)) / n),
        "avg_win": r6(avg_win),
        "avg_loss": r6(avg_loss),
        "payoff_ratio": r6(payoff),
        "expectancy_net": r6(total / n),
        "profit_factor": r6(gross_profit / gross_loss) if gross_loss else None,
        "sum_net_return_one_unit": r6(total),
        "total_return_compounded": r6(equity - 1),
        "max_drawdown_one_unit": r6(dd_unit),
        "max_drawdown_compounded": r6(dd_comp),
        "top10pct_trade_count": k,
        "top10_share_of_gross_profit": r6(sum((x for x in top if x > 0), D0) / gross_profit) if gross_profit else None,
        "top10_share_of_net": r6(sum(top, D0) / total) if total > 0 else None,
        "best_trade": r6(max(nets)),
        "worst_trade": r6(min(nets)),
        "avg_hold_hours": round(sum(holds) / n, 2),
        "median_hold_hours": round(holds[n // 2] if n % 2 else (holds[n // 2 - 1] + holds[n // 2]) / 2, 2),
    }


def exit_kinds(trades: list[dict]) -> dict:
    out: dict = {}
    for t in trades:
        k = exit_kind(t)
        item = out.setdefault(k, {"count": 0, "sum_gross_return": D0})
        item["count"] += 1
        item["sum_gross_return"] += Decimal(t["gross_return"])
    return {k: {"count": v["count"], "mean_gross_return": r6(v["sum_gross_return"] / v["count"])}
            for k, v in sorted(out.items())}


def in_market(trades: list[dict], start: int, count: int) -> bytearray:
    """One byte per 5m slot from start: 1 while a position is open (entry time to exit time)."""
    flags = bytearray(count)
    for t in trades:
        a = max(0, (int(t["entry_time"]) - start) // 300)
        b = min(count, (int(t["exit_time"]) - start) // 300)
        for i in range(a, b):
            flags[i] = 1
    return flags


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if not sxx or not syy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def overlap_with_strategy001(turtle: list[dict], s001: list[dict], first_eval: int, last_eval: int) -> dict:
    """Compare in-market time and daily results over the Turtle run's evaluation range (both at 0.25%/side)."""
    count = (last_eval - first_eval) // 300
    a = in_market(turtle, first_eval, count)
    b = in_market([t for t in s001 if int(t["exit_time"]) > first_eval and int(t["entry_time"]) < last_eval],
                  first_eval, count)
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

    s001_in_range = [t for t in s001 if first_eval <= int(t["exit_time"]) <= last_eval]
    entries_inside = sum(1 for s in s001_in_range if a[min(count - 1, max(0, (int(s["entry_time"]) - first_eval) // 300))])
    return {
        "turtle_in_market_share": r6(sa / count),
        "strategy001_in_market_share": r6(sb / count),
        "both_in_market_share": r6(sab / count),
        "strategy001_in_market_share_while_turtle_in": r6(sab / sa) if sa else None,
        "jaccard_in_market": r6(sab / (sa + sb - sab)) if sa + sb - sab else None,
        "phi_in_market": r6((count * sab - sa * sb) / denom) if denom else None,
        "daily_net_return_correlation": r6(pearson(daily(turtle), daily(s001_in_range))),
        "strategy001_trades_in_range": len(s001_in_range),
        "strategy001_entries_while_turtle_in_market": entries_inside,
        "note": "daily results are attributed to the UTC day of each trade's exit",
    }


def trend_checks(m: dict) -> dict:
    enough = m.get("trade_count", 0) >= TREND_BANDS["min_trades_for_judgement"]
    win = m.get("win_rate") is not None and m["win_rate"] <= TREND_BANDS["win_rate_max"]
    pay = m.get("payoff_ratio") is not None and m["payoff_ratio"] >= TREND_BANDS["payoff_ratio_min"]
    tail = (m.get("top10_share_of_gross_profit") is not None
            and m["top10_share_of_gross_profit"] >= TREND_BANDS["top10_share_of_gross_profit_min"])
    return {"enough_trades": enough, "low_win_rate": win, "large_payoff": pay, "fat_right_tail": tail,
            "trend_character": bool(enough and win and pay and tail)}


def compact_trades(trades: list[dict]) -> list[list]:
    return [[t["entry_time_utc"], t["exit_time_utc"], t["entry_price"], t["exit_price"], exit_kind(t),
             t["candles_held"]] for t in trades]


def build(data_dir: Path) -> dict:
    five, sources = load_5m(data_dir)
    s001_trades = json.loads(STRATEGY001_RESULT.read_text(encoding="utf-8"))["trades"] if STRATEGY001_RESULT.exists() else []
    series_by_tf = {tf: br.resample(five, "5m", tf) for tf in TIMEFRAMES}
    configs = []
    for tf in TIMEFRAMES:
        rows = series_by_tf[tf]
        secs = br.TIMEFRAME_SECONDS[tf]
        for flag in FILTERS:
            params = {"timeframe": tf, "skip_after_winner": flag}
            plugin = t1.TurtleS1Plugin(params)
            by_fee = {fee: br.run_backtest(plugin, {tf: br.Series(tf, rows)}, symbol=t1.SYMBOL, fee_rate=fee)
                      for fee in FEE_RATES}
            base = by_fee["0"]
            for fee, res in by_fee.items():  # entries and exits never depend on the fee
                if res["evaluations"] != base["evaluations"]:
                    raise SystemExit(f"evaluations differ at fee {fee} for {tf}")
                if [(t["entry_time"], t["exit_time"]) for t in res["trades"]] != \
                        [(t["entry_time"], t["exit_time"]) for t in base["trades"]]:
                    raise SystemExit(f"trades differ at fee {fee} for {tf}")
            evals = base["evaluations"]
            first_eval, last_eval = evals[0][0], evals[-1][0]
            first_close = next(c.close for c in rows if c.time + secs == first_eval)
            metrics = {fee: trade_metrics(res["trades"], secs) for fee, res in by_fee.items()}
            for fee, res in by_fee.items():  # cross-check against the runner's own PnL block
                pnl = res["pnl"]
                if pnl["trade_count"] and abs(float(pnl["expectancy_net"]) - metrics[fee]["expectancy_net"]) > 1e-6:
                    raise SystemExit(f"expectancy mismatch at {tf} {fee}")
            configs.append({
                "timeframe": tf,
                "skip_after_winner": flag,
                "configuration_revision": t1.configuration_revision(params),
                "parameters": t1.normalize_params(params),
                "candles": len(rows),
                "evaluation_range_utc": [br.iso(first_eval), br.iso(last_eval)],
                "evaluation_count": base["metadata"]["evaluation_count"],
                "outcome_counts": base["metadata"]["outcome_counts"],
                "buy_and_hold_return": r6(rows[-1].close / first_close - 1),
                "by_fee": metrics,
                "exit_kinds": exit_kinds(base["trades"]),
                "open_at_end": base["pnl"]["open_at_end"],
                "trend_checks_gross": trend_checks(metrics["0"]),
                "overlap_with_strategy001_at_0.0025": overlap_with_strategy001(
                    by_fee["0.0025"]["trades"], s001_trades, first_eval, last_eval) if s001_trades else None,
                "trades": compact_trades(base["trades"]),
            })
    return {
        "metadata": {
            "baseline": NAME,
            "strategy_id": t1.STRATEGY_ID,
            "strategy_version": t1.STRATEGY_VERSION,
            "strategy_code_commit": git_commit_for("strategies/turtle_s1.py"),
            "strategy_code_sha256": sha256(ROOT / "strategies" / "turtle_s1.py"),
            "runner_code_sha256": sha256(ROOT / "backend" / "backtest_runner.py"),
            "symbol": t1.SYMBOL,
            "data_source": {"kind": "local CSV files of Coinbase XRP-USD candles, stored outside this repository, "
                                    "read-only", "files": sources},
            "candle_counts": {"5m": len(five), **{tf: len(series_by_tf[tf]) for tf in TIMEFRAMES}},
            "time_range": {"first_5m_open_utc": br.iso(five[0].time), "last_5m_close_utc": br.iso(five[-1].time + 300)},
            "fee_rates_per_side": list(FEE_RATES),
            "trend_bands": TREND_BANDS,
            "strategy001_comparison_source": STRATEGY001_RESULT.name,
            "metric_notes": {
                "payoff_ratio": "average winning net return / absolute average losing net return",
                "top10_share_of_gross_profit": "sum of the best 10% of trades (rounded up) that are winners / sum of all winners",
                "max_drawdown_one_unit": "largest peak-to-trough fall of the running sum of net returns, in units of one stake",
                "max_drawdown_compounded": "largest peak-to-trough fall of equity when each trade compounds the whole stake",
                "hold": "candles held times the timeframe, from the entry candle open to the exit candle close",
                "trades_format": "[entry_time_utc, exit_time_utc, entry_price, exit_price, exit_kind, candles_held]",
            },
        },
        "configs": configs,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Turtle System 1 timeframe sweep.")
    parser.add_argument("--data-dir", required=True, help="folder holding the local Coinbase CSV files")
    parser.add_argument("--out-dir", default=str(ROOT / "baselines"))
    args = parser.parse_args(argv)
    payload = build(Path(args.data_dir))
    payload["generation"] = {
        "command": ".venv/Scripts/python.exe baselines/build_turtle_s1_sweep.py --data-dir <folder with the CSV files>",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "generation holds non-comparable facts; everything else is deterministic",
    }
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{NAME}.json").write_text(json.dumps(payload, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")
    brief = [{k: c[k] for k in ("timeframe", "skip_after_winner", "outcome_counts", "trend_checks_gross")}
             for c in payload["configs"]]
    print(json.dumps(brief, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
