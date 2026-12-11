#!/usr/bin/env python3
"""Compare buy-at-open with a causal 15-minute pullback/recovery entry.

Input format (Kite-style):
  {"status":"success","data":{"candles":[[timestamp, open, high, low, close, volume, oi], ...]}}

The algo is deliberately deterministic and has no fitted parameters:
  1. Wait for price to pull back at least --pullback-pct from the session open.
  2. After that pullback, wait for a completed bullish candle whose close is
     above the previous candle's high.
  3. Enter at the NEXT candle's open (never at the signal candle's close).
  4. If a completed candle before entry trades at or below open * (1 - skip-pct),
     skip the day's purchase.
  5. If no signal occurs, enter at the final candle's close (zero remaining
     intraday move). This keeps the algo from silently skipping non-breach days.

No stop-loss or transaction costs are applied. The 2% rule is an entry filter,
not an exit rule. The baseline always buys the first candle's open.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, pstdev


def load_candles(path: Path):
    raw = json.loads(path.read_text())
    candles = raw.get("data", {}).get("candles")
    if not isinstance(candles, list) or not candles:
        raise ValueError("JSON must contain a non-empty data.candles array")

    by_day = defaultdict(list)
    for n, row in enumerate(candles):
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            raise ValueError(f"Candle #{n} must have at least 6 fields")
        ts = datetime.strptime(str(row[0]), "%Y-%m-%dT%H:%M:%S%z")
        o, h, l, c, v = map(float, row[1:6])
        if not all(math.isfinite(x) for x in (o, h, l, c, v)):
            continue
        if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c, h):
            raise ValueError(f"Invalid OHLC values in candle #{n}: {row}")
        by_day[ts.date().isoformat()].append({
            "ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": v
        })

    for day in by_day:
        by_day[day].sort(key=lambda x: x["ts"])
    return dict(sorted(by_day.items()))


def run_day(day, bars, pullback_pct, skip_pct):
    day_open = bars[0]["open"]
    day_close = bars[-1]["close"]
    threshold = day_open * (1.0 - skip_pct / 100.0)

    baseline_ret = (day_close / day_open - 1.0) * 100.0
    entry_idx = None
    entry_price = None
    entry_reason = None
    skipped = False
    pullback_seen = False

    # Signal bar i is known only after it closes; execution is at bar i+1 open.
    for i in range(len(bars) - 1):
        bar = bars[i]

        # A completed bar at/below the threshold disqualifies any later entry.
        if bar["low"] <= threshold:
            skipped = True
            entry_reason = f"skip: low <= {skip_pct:.2f}% threshold before entry"
            break

        if bar["low"] <= day_open * (1.0 - pullback_pct / 100.0):
            pullback_seen = True

        if pullback_seen and i > 0:
            prev = bars[i - 1]
            bullish_recovery = (
                bar["close"] > bar["open"] and
                bar["close"] > prev["high"]
            )
            if bullish_recovery:
                entry_idx = i + 1
                # If the next bar gaps through the threshold, the threshold was
                # already breached by the time the entry could be executed.
                if bars[entry_idx]["open"] <= threshold:
                    skipped = True
                    entry_reason = f"skip: next-bar open <= {skip_pct:.2f}% threshold"
                    break
                entry_price = bars[entry_idx]["open"]
                entry_reason = "pullback + bullish close above prior high; next-bar open"
                break

    # If no signal was generated, the only causal non-skipped fallback is the
    # final close. It is also the day's exit, so return is exactly zero.
    if not skipped and entry_price is None:
        if bars[-1]["low"] <= threshold:
            skipped = True
            entry_reason = f"skip: final candle low <= {skip_pct:.2f}% threshold"
        else:
            entry_idx = len(bars) - 1
            entry_price = day_close
            entry_reason = "no recovery signal; fallback entry at final close"

    if skipped:
        algo_ret = 0.0
        entry_time = ""
        entry_price_out = ""
    else:
        algo_ret = (day_close / entry_price - 1.0) * 100.0
        entry_time = bars[entry_idx]["ts"].isoformat()
        entry_price_out = entry_price

    return {
        "date": day,
        "day_open": day_open,
        "day_close": day_close,
        "baseline_return_pct": baseline_ret,
        "algo_entry_time": entry_time,
        "algo_entry_price": entry_price_out,
        "algo_return_pct": algo_ret,
        "edge_vs_baseline_pct_points": algo_ret - baseline_ret,
        "algo_skipped": skipped,
        "algo_reason": entry_reason or "no entry",
        "bars": len(bars),
    }


def summarize(rows):
    if not rows:
        return {}
    base = [r["baseline_return_pct"] for r in rows]
    algo = [r["algo_return_pct"] for r in rows]
    edge = [r["edge_vs_baseline_pct_points"] for r in rows]

    def compound(values):
        total = 1.0
        for x in values:
            total *= 1.0 + x / 100.0
        return (total - 1.0) * 100.0

    return {
        "days": len(rows),
        "algo_entries": sum(not r["algo_skipped"] for r in rows),
        "algo_skipped_days": sum(r["algo_skipped"] for r in rows),
        "baseline_avg_daily_pct": mean(base),
        "algo_avg_daily_pct": mean(algo),
        "avg_daily_edge_pct_points": mean(edge),
        "baseline_compounded_pct": compound(base),
        "algo_compounded_pct": compound(algo),
        "compounded_edge_pct_points": compound(algo) - compound(base),
        "baseline_positive_days_pct": 100.0 * sum(x > 0 for x in base) / len(base),
        "algo_positive_days_pct": 100.0 * sum(x > 0 for x in algo) / len(algo),
        "algo_beats_baseline_days_pct": 100.0 * sum(x > 0 for x in edge) / len(edge),
        "baseline_worst_day_pct": min(base),
        "algo_worst_day_pct": min(algo),
        "edge_stddev_pct_points": pstdev(edge) if len(edge) > 1 else 0.0,
    }


def write_csv(path, rows):
    if not rows:
        return
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", default="input/titan_candles.json", help="15-minute candle JSON")
    ap.add_argument("--output-dir", default="output/intraday_entry_timing")
    ap.add_argument("--pullback-pct", type=float, default=0.25,
                    help="minimum decline from session open before recovery can trigger (default: 0.25)")
    ap.add_argument("--skip-pct", type=float, default=2.0,
                    help="skip if a completed pre-entry candle low reaches this %% below open (default: 2.0)")
    args = ap.parse_args()
    if args.pullback_pct <= 0 or args.skip_pct <= 0 or args.skip_pct >= 100:
        ap.error("pullback-pct and skip-pct must be positive; skip-pct must be below 100")

    days = load_candles(Path(args.input))
    rows = [run_day(day, bars, args.pullback_pct, args.skip_pct) for day, bars in days.items()]

    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "daily_comparison.csv", rows)

    monthly_map = defaultdict(list)
    for row in rows:
        monthly_map[row["date"][:7]].append(row)
    monthly = []
    for month, month_rows in sorted(monthly_map.items()):
        s = summarize(month_rows)
        monthly.append({"month": month, **s})
    write_csv(out / "monthly_comparison.csv", monthly)

    summary = {
        "input": str(Path(args.input)),
        "strategy": "pullback >= threshold, then bullish close > prior high; enter next bar open",
        "pullback_pct": args.pullback_pct,
        "skip_pct": args.skip_pct,
        "execution_assumptions": "signals use completed bars; next-bar-open fills; no costs/slippage; no stop-loss; skipped algo days count as 0% cash return",
        "overall": summarize(rows),
        "monthly": monthly,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))

    s = summary["overall"]
    print(f"Days: {s['days']} | algo entries: {s['algo_entries']} | skipped: {s['algo_skipped_days']}")
    print(f"Average daily P&L: baseline {s['baseline_avg_daily_pct']:+.4f}% | algo {s['algo_avg_daily_pct']:+.4f}% | edge {s['avg_daily_edge_pct_points']:+.4f} pp")
    print(f"Compounded P&L:     baseline {s['baseline_compounded_pct']:+.2f}% | algo {s['algo_compounded_pct']:+.2f}% | edge {s['compounded_edge_pct_points']:+.2f} pp")
    print(f"Algo beat baseline on {s['algo_beats_baseline_days_pct']:.1f}% of days")
    print(f"Wrote: {out / 'daily_comparison.csv'}")
    print(f"       {out / 'monthly_comparison.csv'}")
    print(f"       {out / 'summary.json'}")


if __name__ == "__main__":
    main()

