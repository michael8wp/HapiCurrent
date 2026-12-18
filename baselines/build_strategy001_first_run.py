"""Run the first faithful backtest of the Strategy001 plugin through backend/backtest_runner.py.

Output follows the Donchian control baseline format (metadata, signals, evaluations, generation, plus a
signals CSV), with trades, PnL, a fee sensitivity table, exit variants and a comparison with the
Donchian control baseline added, so the two artifacts can be diffed.

Run rules (from strategies/strategy001_spec.md):
- decision points are 5m candle closes; the plugin sees only the latest 300 closed 5m candles;
- entries fill at the next 5m open; stop 10%; time-relaxing gross target 5/4/3/1% after 0/4/6/12
  candles, touched when high >= level; invalidation A and the profit-only signal exit at the close;
- same-candle priority is the runner default (stop, trailing_stop, invalidation, target, signal_exit,
  timed_out); one position at a time; fees are a fraction per side, declared per run.

Data: the same local Coinbase XRP-USD 5m files the Donchian baseline used, read-only, outside this
repository.

Usage (from the repository root):
    .venv/Scripts/python.exe baselines/build_strategy001_first_run.py --data-dir <folder with the CSV files>
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import backtest_runner as br  # noqa: E402
from strategies import strategy001 as s001  # noqa: E402

NAME = "strategy001_first_run_2026-12-16"
FILES_5M = ("xrp_usd_5m_coinbase_old180d.csv", "xrp_usd_5m_coinbase_hist_180d.csv", "xrp_usd_5m_coinbase_60d.csv")
# Fee per side. 0 shows the gross result; the others are declared assumptions, not quotes.
FEE_RATES = ("0", "0.001", "0.0025", "0.006")
PRIMARY_FEE = "0.0025"
DONCHIAN_BASELINE = ROOT / "baselines" / "donchian_control_baseline_2026-12-15.json"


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


def run(candles: list[br.Candle], fee: str, manifest: dict | None = None) -> dict:
    plugin = s001.Strategy001Plugin(manifest)
    return br.run_backtest(plugin, {"5m": br.Series("5m", candles)}, symbol=s001.SYMBOL, fee_rate=fee)


def exit_breakdown(result: dict, manifest: dict) -> dict:
    """Count and net return per exit reason; targets split by the ROI step in effect at exit."""
    schedule = manifest["exits"].get("target")
    groups: dict[str, list[Decimal]] = {}
    for tr in result["trades"]:
        reason = tr["exit_reason"]
        if reason == "target":
            reason = f"target_{br.target_pct_at(schedule, tr['candles_held'])}pct"
        groups.setdefault(reason, []).append(Decimal(tr["net_return"]))
    return {k: {"count": len(v), "sum_net_return": str(sum(v, Decimal(0))),
                "mean_net_return": str(sum(v, Decimal(0)) / len(v))} for k, v in sorted(groups.items())}


def summary(result: dict, manifest: dict) -> dict:
    pnl = result["pnl"]
    keys = ("trade_count", "win_rate", "expectancy_net", "profit_factor", "total_return_compounded", "max_drawdown",
            "exit_reason_counts", "signals_skipped_while_in_position", "signal_exit_raised",
            "signal_exit_suppressed_not_in_profit")
    out = {k: pnl.get(k) for k in keys}
    out["fee_rate_per_side"] = pnl["assumptions"]["fee_rate_per_side"]
    out["exit_breakdown"] = exit_breakdown(result, manifest)
    out["sum_net_return"] = str(sum((Decimal(t["net_return"]) for t in result["trades"]), Decimal(0)))
    return out


def compare_with_donchian(result: dict, baseline: dict) -> dict:
    ours = {s["signal_time"] for s in result["signals"]}
    theirs = {s["signal_time"] for s in baseline["signals"]}
    last = result["evaluations"][-1][0]
    first = result["evaluations"][0][0]
    return {
        "baseline": baseline["metadata"]["baseline"],
        "same_data_files": [f["sha256"] for f in baseline["metadata"]["data_source"]["files"] if f["timeframe"] == "5m"]
                           == [f["sha256"] for f in result["metadata"]["data_source"]["files"]],
        "evaluation_count": {"strategy001": result["metadata"]["evaluation_count"],
                             "donchian": baseline["metadata"]["evaluation_count"]},
        "outcome_counts": {"strategy001": result["metadata"]["outcome_counts"],
                           "donchian": baseline["metadata"]["outcome_counts"]},
        "signal_count": {"strategy001": len(ours), "donchian": len(theirs)},
        "signals_on_the_same_5m_close": len(ours & theirs),
        "evaluation_range_matches": [first, last] == [baseline["evaluations"][0][0], baseline["evaluations"][-1][0]],
        "donchian_pnl": "not available: the Donchian control is signal-only and defines no exits",
    }


def build(data_dir: Path) -> tuple[dict, list[dict]]:
    candles, sources = load_5m(data_dir)
    manifest = s001.MANIFEST
    by_fee = {fee: run(candles, fee) for fee in FEE_RATES}
    primary = by_fee[PRIMARY_FEE]
    for fee, res in by_fee.items():  # entries never depend on the fee
        if res["evaluations"] != primary["evaluations"]:
            raise SystemExit(f"evaluations differ at fee {fee}")

    variants = {}
    for name, drop in (("without_signal_exit", "signal_exit"), ("without_target", "target")):
        m = copy.deepcopy(manifest)
        m["exits"].pop(drop)
        variants[name] = summary(run(candles, PRIMARY_FEE, m), m)
    variants["faithful"] = summary(primary, manifest)

    meta = primary["metadata"]
    evaluations = primary["evaluations"]
    metadata = {
        "baseline": NAME,
        "strategy_id": s001.STRATEGY_ID,
        "strategy_version": s001.STRATEGY_VERSION,
        "strategy_code_commit": git_commit_for("strategies/strategy001.py"),
        "strategy_code_sha256": sha256(ROOT / "strategies" / "strategy001.py"),
        "runner_code_sha256": sha256(ROOT / "backend" / "backtest_runner.py"),
        "symbol": s001.SYMBOL,
        "primary_timeframe": "5m",
        "decision_points": "every 5m candle close in the data; evaluated_at equals the close time",
        "input_windows": dict(manifest["input_windows"]),
        "max_signal_age_candles": manifest["max_signal_age_candles"],
        "data_source": {
            "kind": "local CSV files of Coinbase XRP-USD candles, stored outside this repository, read-only",
            "files": sources,
        },
        "candle_counts": {"5m": len(candles)},
        "time_range": {
            "first_5m_open_utc": br.iso(candles[0].time),
            "last_5m_close_utc": br.iso(candles[-1].time + 300),
            "first_evaluation_utc": br.iso(evaluations[0][0]),
            "last_evaluation_utc": br.iso(evaluations[-1][0]),
        },
        "evaluation_count": meta["evaluation_count"],
        "outcome_counts": meta["outcome_counts"],
        "evaluation_errors": 0,
        "signal_count": meta["signal_count"],
        "unique_signal_ids": meta["unique_signal_ids"],
        "trades_and_pnl": f"computed by the runner at fee {PRIMARY_FEE} per side (declared assumption); "
                          "see pnl, fee_sensitivity and exit_variants",
        "evaluations_format": ("evaluations rows are [evaluated_at epoch seconds, outcome] or "
                               "[evaluated_at epoch seconds, 'signal', signal_id], in time order"),
    }
    signals = [{k: s[k] for k in ("signal_id", "strategy_id", "symbol", "timeframe", "side", "origin_candle_open",
                                  "origin_candle_open_utc", "signal_time", "signal_time_utc", "entry_price")}
               for s in primary["signals"]]
    payload = {
        "metadata": metadata,
        "signals": signals,
        "evaluations": evaluations,
        "trades": primary["trades"],
        "pnl": primary["pnl"],
        "summary": summary(primary, manifest),
        "fee_sensitivity": {fee: summary(res, manifest) for fee, res in by_fee.items()},
        "exit_variants": variants,
    }
    if DONCHIAN_BASELINE.exists():
        payload["comparison_with_donchian_control"] = compare_with_donchian(
            payload, json.loads(DONCHIAN_BASELINE.read_text(encoding="utf-8")))
    return payload, signals


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="First faithful Strategy001 backtest.")
    parser.add_argument("--data-dir", required=True, help="folder holding the local Coinbase CSV files")
    parser.add_argument("--out-dir", default=str(ROOT / "baselines"))
    args = parser.parse_args(argv)
    payload, signals = build(Path(args.data_dir))
    payload["generation"] = {
        "command": ".venv/Scripts/python.exe baselines/build_strategy001_first_run.py --data-dir <folder with the CSV files>",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "generation holds non-comparable facts; everything else is deterministic",
    }
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{NAME}.json").write_text(json.dumps(payload, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")
    fields = ["signal_id", "strategy_id", "symbol", "timeframe", "side", "origin_candle_open",
              "origin_candle_open_utc", "signal_time", "signal_time_utc", "entry_price"]
    with open(out / f"{NAME}_signals.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for item in signals:
            writer.writerow(item)
    brief = {k: payload["metadata"][k] for k in ("evaluation_count", "outcome_counts", "signal_count",
                                                 "candle_counts", "time_range")}
    brief.update({"summary": payload["summary"], "fee_sensitivity": payload["fee_sensitivity"],
                  "exit_variants": payload["exit_variants"],
                  "comparison_with_donchian_control": payload.get("comparison_with_donchian_control")})
    print(json.dumps(brief, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
