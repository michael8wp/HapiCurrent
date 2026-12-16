"""Regenerate the pre-removal baseline of the hardcoded Donchian XRP long strategy.

The strategy in backend/strategy.py is signal-only: it defines no exits, and its STOP_PCT,
TARGET_PCT and MAX_HOLD_MINUTES constants are unused. This baseline therefore records every
evaluation outcome and every signal, and no trades or PnL.

Replay rules (matching the app's strategy preview in run.py):
- decision points are 5m candle closes; evaluated_at is exactly the close time;
- the inputs are the latest 300 5m, 200 1h and 100 4h candles that start before evaluated_at,
  the same limits the preview fetches; the strategy itself drops candles not yet closed;
- COR-02 freshness is applied as run.py applies it: stale or incomplete freshness clears the signal;
- the evaluation itself is backend.strategy.evaluate_xrp_long_breakout_outcome, imported, not copied.

Data: local Coinbase XRP-USD files kept outside this repository (read-only). 5m candles come from
three consecutive files; 1h candles come from the stored hourly file; 4h candles are built from
four complete stored 1h candles (UTC-aligned). Hours after the hourly file ends are built from
twelve complete 5m candles, and this is recorded in the metadata.

Usage (from the repository root):
    .venv/Scripts/python.exe baselines/build_donchian_control_baseline.py --data-dir <folder with the CSV files>
"""

from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contracts import MarketCandle  # noqa: E402
from backend import strategy  # noqa: E402

FILES_5M = ("xrp_usd_5m_coinbase_old180d.csv", "xrp_usd_5m_coinbase_hist_180d.csv", "xrp_usd_5m_coinbase_60d.csv")
FILE_1H = "xrp_usd_hourly_coinbase_restored.csv"
LIMITS = {"5m": 300, "1h": 200, "4h": 100}
DEFAULT_MAX_DATA_AGE_SECONDS = 300
OUTCOMES = ("signal", "no_signal", "no_setup", "stale", "incomplete")


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_csv(path: Path, time_col: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as handle:
        return [{"time": int(row[time_col]), "open": float(row["open"]), "high": float(row["high"]),
                 "low": float(row["low"]), "close": float(row["close"]), "volume": float(row["volume"])}
                for row in csv.DictReader(handle)]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_data(data_dir: Path):
    sources = []
    five: dict[int, dict] = {}
    for name in FILES_5M:
        rows = read_csv(data_dir / name, "time_utc")
        for row in rows:
            if row["time"] in five and five[row["time"]] != row:
                raise SystemExit(f"conflicting 5m rows at {row['time']}")
            five[row["time"]] = row
        sources.append({"file": name, "timeframe": "5m", "rows": len(rows), "sha256": sha256(data_dir / name)})
    rows = read_csv(data_dir / FILE_1H, "time")
    hourly = {row["time"]: row for row in rows}
    sources.append({"file": FILE_1H, "timeframe": "1h", "rows": len(rows), "sha256": sha256(data_dir / FILE_1H)})
    five_rows = [five[t] for t in sorted(five)]
    for left, right in zip(five_rows, five_rows[1:]):
        if right["time"] - left["time"] != 300:
            raise SystemExit(f"5m gap between {left['time']} and {right['time']}")

    derived_hours = []
    last_five_end = five_rows[-1]["time"] + 300
    hour = max(hourly) + 3600
    while hour + 3600 <= last_five_end:
        parts = [five.get(hour + 300 * i) for i in range(12)]
        if all(p is not None for p in parts):
            hourly[hour] = {"time": hour, "open": parts[0]["open"], "high": max(p["high"] for p in parts),
                            "low": min(p["low"] for p in parts), "close": parts[-1]["close"],
                            "volume": sum(p["volume"] for p in parts)}
            derived_hours.append(hour)
        hour += 3600

    four: dict[int, dict] = {}
    for t in sorted(hourly):
        start = t - t % 14400
        if start in four:
            continue
        parts = [hourly.get(start + 3600 * i) for i in range(4)]
        if all(p is not None for p in parts):
            four[start] = {"time": start, "open": parts[0]["open"], "high": max(p["high"] for p in parts),
                           "low": min(p["low"] for p in parts), "close": parts[-1]["close"],
                           "volume": sum(p["volume"] for p in parts)}
    return five_rows, [hourly[t] for t in sorted(hourly)], [four[t] for t in sorted(four)], sources, derived_hours


def window(rows: list[dict], times: list[int], evaluated_at: int, limit: int) -> list[MarketCandle]:
    """Latest 'limit' candles whose start is before evaluated_at (the strategy drops unclosed ones)."""
    end = bisect.bisect_left(times, evaluated_at)
    return [MarketCandle(**row) for row in rows[max(0, end - limit):end]]


def app_freshness(c5, c1h, c4h, evaluated_at: datetime, max_age: int) -> str:
    """The freshness classification run.py computes before it trusts the strategy result."""
    ts = evaluated_at.timestamp()
    closed_5m = [c.time + 300 for c in c5 if c.time + 300 <= ts]
    closed_1h = [c.time + 3600 for c in c1h if c.time + 3600 <= ts]
    closed_4h = [c.time + 14400 for c in c4h if c.time + 14400 <= ts]
    stale = strategy.stale_timeframes(candles_5m=c5, candles_1h=c1h, candles_4h=c4h, evaluated_at=evaluated_at,
                                      max_data_age_seconds=max_age)
    if not closed_5m:
        return "incomplete"
    if ts - max(closed_5m) > max_age:
        return "stale"
    if stale:
        return "stale"
    if len(closed_5m) < 61 or len(closed_1h) < 25 or len(closed_4h) < 61:
        return "incomplete"
    return "current"


def git_commit_for(path: str) -> str | None:
    try:
        out = subprocess.run(["git", "log", "-1", "--format=%H", "--", path], cwd=ROOT, capture_output=True,
                             text=True, check=True)
        return out.stdout.strip() or None
    except Exception:
        return None


def build(data_dir: Path, max_age: int) -> tuple[dict, list[dict]]:
    five, hourly, four, sources, derived_hours = load_data(data_dir)
    t5 = [r["time"] for r in five]
    t1 = [r["time"] for r in hourly]
    t4 = [r["time"] for r in four]
    evaluations = []
    signals = []
    counts = {name: 0 for name in OUTCOMES}
    errors = 0
    for row in five:
        close = row["time"] + 300
        evaluated_at = datetime.fromtimestamp(close, timezone.utc)
        c5 = window(five, t5, close, LIMITS["5m"])
        c1 = window(hourly, t1, close, LIMITS["1h"])
        c4 = window(four, t4, close, LIMITS["4h"])
        record = {"evaluated_at": close, "origin_candle_open": row["time"]}
        try:
            signal, outcome = strategy.evaluate_xrp_long_breakout_outcome(
                symbol="XRP-USD", candles_5m=c5, candles_1h=c1, candles_4h=c4,
                evaluated_at=evaluated_at, max_data_age_seconds=max_age)
        except ValueError as error:
            errors += 1
            record.update({"outcome": "error", "error": str(error)})
            evaluations.append(record)
            continue
        freshness = app_freshness(c5, c1, c4, evaluated_at, max_age)
        if freshness in ("stale", "incomplete"):
            signal, outcome = None, freshness
        counts[outcome] = counts.get(outcome, 0) + 1
        record["outcome"] = outcome
        if signal is not None:
            item = {
                "signal_id": signal.signal_id,
                "strategy_id": signal.strategy_id,
                "symbol": signal.symbol,
                "timeframe": signal.timeframe,
                "side": signal.side,
                "origin_candle_open": row["time"],
                "origin_candle_open_utc": iso(row["time"]),
                "signal_time": close,
                "signal_time_utc": iso(close),
                "entry_price": signal.entry_price,
            }
            signals.append(item)
            record["signal_id"] = signal.signal_id
        evaluations.append(record)

    unique_ids = sorted({s["signal_id"] for s in signals})
    metadata = {
        "baseline": "donchian_control_baseline_2026-12-15",
        "strategy_id": strategy.STRATEGY_ID,
        "strategy_version": strategy.STRATEGY_VERSION,
        "strategy_code_commit": git_commit_for("backend/strategy.py"),
        "strategy_code_sha256": sha256(ROOT / "backend" / "strategy.py"),
        "symbol": "XRP-USD",
        "primary_timeframe": "5m",
        "decision_points": "every 5m candle close in the data; evaluated_at equals the close time",
        "input_windows": LIMITS,
        "max_data_age_seconds": max_age,
        "data_source": {
            "kind": "local CSV files of Coinbase XRP-USD candles, stored outside this repository, read-only",
            "files": sources,
            "one_hour": "stored hourly file; hours after its end built from twelve complete 5m candles",
            "four_hour": "built from four complete stored or built 1h candles, aligned to UTC 00/04/08/12/16/20",
            "derived_1h_range_utc": ([iso(derived_hours[0]), iso(derived_hours[-1] + 3600)] if derived_hours else []),
            "derived_1h_count": len(derived_hours),
        },
        "candle_counts": {"5m": len(five), "1h": len(hourly), "4h": len(four)},
        "time_range": {
            "first_5m_open_utc": iso(five[0]["time"]),
            "last_5m_close_utc": iso(five[-1]["time"] + 300),
            "first_evaluation_utc": iso(evaluations[0]["evaluated_at"]),
            "last_evaluation_utc": iso(evaluations[-1]["evaluated_at"]),
        },
        "evaluation_count": len(evaluations),
        "outcome_counts": counts,
        "evaluation_errors": errors,
        "signal_count": len(signals),
        "unique_signal_ids": len(unique_ids),
        "trades_and_pnl": "not computed: the hardcoded strategy is signal-only and defines no exits; "
                          "STOP_PCT, TARGET_PCT and MAX_HOLD_MINUTES are unused",
    }
    metadata["evaluations_format"] = ("evaluations rows are [evaluated_at epoch seconds, outcome] or "
                                      "[evaluated_at epoch seconds, 'signal', signal_id], in time order")
    compact = [[e["evaluated_at"], e["outcome"]] + ([e["signal_id"]] if "signal_id" in e else [])
               + ([e["error"]] if "error" in e else []) for e in evaluations]
    return {"metadata": metadata, "signals": signals, "evaluations": compact}, signals


def write_outputs(result: dict, signals: list[dict], out_json: Path, out_csv: Path, generation: dict) -> None:
    payload = dict(result)
    payload["generation"] = generation  # separate from comparable content
    out_json.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8", newline="\n")
    fields = ["signal_id", "strategy_id", "symbol", "timeframe", "side", "origin_candle_open",
              "origin_candle_open_utc", "signal_time", "signal_time_utc", "entry_price"]
    with open(out_csv, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for item in signals:
            writer.writerow(item)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate the Donchian control baseline.")
    parser.add_argument("--data-dir", required=True, help="folder holding the local Coinbase CSV files")
    parser.add_argument("--out-dir", default=str(ROOT / "baselines"))
    parser.add_argument("--max-data-age-seconds", type=int, default=DEFAULT_MAX_DATA_AGE_SECONDS)
    args = parser.parse_args(argv)
    result, signals = build(Path(args.data_dir), args.max_data_age_seconds)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    generation = {
        "command": ".venv/Scripts/python.exe baselines/build_donchian_control_baseline.py --data-dir <folder with the CSV files>",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "generation holds non-comparable facts; metadata, signals and evaluations are deterministic",
    }
    write_outputs(result, signals, out / "donchian_control_baseline_2026-12-15.json",
                  out / "donchian_control_baseline_2026-12-15_signals.csv", generation)
    print(json.dumps({k: result["metadata"][k] for k in ("evaluation_count", "outcome_counts", "signal_count",
                                                        "unique_signal_ids", "candle_counts", "time_range",
                                                        "evaluation_errors")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
