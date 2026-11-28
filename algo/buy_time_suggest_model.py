"""
Multi-Ticker Daily OHLC Entry Model (--train and --suggest)
-----------------------------------------------------------
Designed for `~/Downloads/matched_ticker_prices.csv` with columns:
  Date, Close, High, Low, Open, Volume, Ticker, nse_symbol, year

Usage:
  # Train for a specific ticker (e.g. TRENT) and save JSON
  python matched_entry_model.py --train --ticker TRENT

  # Train across all tickers in the CSV and save a combined JSON
  python matched_entry_model.py --train --all-tickers

  # Suggest morning action from a learned JSON file
  python matched_entry_model.py --suggest 7559.11 7620.00 7655.00 7670.00 --ticker TRENT

  Data preparation : COPY ( SELECT t.* FROM ticker_prices t where Ticker = 'INFY.NS' and Date >= '2024-01-01' )  TO '~/Downloads/matched_ticker_prices.csv' (HEADER, DELIMITER ',');
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd


DEFAULT_CSV_PATH = str(Path.home() / "Downloads" / "matched_ticker_prices.csv")
DEFAULT_LEARNED_FILE = "learned_matched_entry_model.json"

STOP_LOSS_PCT = -2.0
STOP_MULT = 1.0 + (STOP_LOSS_PCT / 100.0)


@dataclass(frozen=True)
class DailyModelConfig:
    gap_low: float = -0.5
    gap_mid: float = 0.5
    gap_high: float = 1.0
    clv_weak: float = 0.35
    clv_strong: float = 0.65
    dip_recovery_pct: float = 0.35
    stop_loss_mult: float = STOP_MULT
    min_samples: int = 8
    max_chase_from_open_pct: float = 1.5


def resolve_learned_file(learned_file: str | None, ticker: str | None) -> str:
    if learned_file:
        return learned_file
    if ticker:
        clean = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in ticker.upper())
        return f"learned_matched_entry_model_{clean}.json"
    return DEFAULT_LEARNED_FILE


def compute_action_weights(
    avg_buy_all: float,
    avg_dip_rec: float,
    avg_stagger: float,
    recommended_action: str,
    days: int,
    min_reliable_days: int = 12,
    temperature: float = 0.25,
) -> dict[str, float]:
    """Compute smooth normalized weights (summing to 1.0) without underflowing to 0.0."""
    keys = ["BUY_ALL", "DIP_REC", "STAGGER", "SKIP"]
    raw_scores = {
        "BUY_ALL": float(avg_buy_all) if np.isfinite(avg_buy_all) else -0.5,
        "DIP_REC": float(avg_dip_rec) if np.isfinite(avg_dip_rec) else -0.5,
        "STAGGER": float(avg_stagger) if np.isfinite(avg_stagger) else -0.5,
        "SKIP": 0.05 if days < min_reliable_days else 0.02,
    }
    vals = np.array([max(raw_scores[k], -1.0) for k in keys], dtype=float)
    if recommended_action in keys:
        vals[keys.index(recommended_action)] += 0.05

    scaled = (vals - np.max(vals)) / max(temperature, 1e-6)
    exp_vals = np.exp(np.clip(scaled, -20.0, 20.0))
    probs = exp_vals / np.sum(exp_vals)

    return {
        "w_BUY_ALL": round(float(probs[0]), 4),
        "w_DIP_REC": round(float(probs[1]), 4),
        "w_STAGGER": round(float(probs[2]), 4),
        "w_SKIP": round(float(probs[3]), 4),
    }


def load_ticker_daily_rows(
    csv_path: str = DEFAULT_CSV_PATH,
    ticker: str | None = None,
) -> pd.DataFrame:
    """Load daily OHLCV rows from matched_ticker_prices.csv scoped to a ticker if provided."""
    expanded = str(Path(csv_path).expanduser())
    if not Path(expanded).exists():
        raise FileNotFoundError(f"CSV file not found: '{expanded}'")

    where_clause = ""
    if ticker:
        t_clean = ticker.strip().upper().replace("'", "''")
        no_ns = t_clean.removesuffix(".NS").removesuffix(".BO")
        where_clause = (
            f"WHERE UPPER(TRIM(nse_symbol)) = '{no_ns}' "
            f"OR UPPER(TRIM(Ticker)) IN ('{t_clean}', '{no_ns}.NS', '{no_ns}.BO')"
        )

    query = f"""
    WITH raw AS (
        SELECT
            CAST("Date" AS DATE) AS trade_date,
            CAST("Open" AS DOUBLE) AS day_open,
            CAST("High" AS DOUBLE) AS day_max,
            CAST("Low" AS DOUBLE) AS day_low,
            CAST("Close" AS DOUBLE) AS day_close,
            CAST("Volume" AS BIGINT) AS volume,
            UPPER(TRIM("Ticker")) AS ticker,
            UPPER(TRIM("nse_symbol")) AS nse_symbol,
            CAST("year" AS INTEGER) AS yr
        FROM read_csv_auto('{expanded}', header=TRUE)
        {where_clause}
    ),
    deduped AS (
        SELECT
            COALESCE(NULLIF(nse_symbol, ''), ticker) AS sym,
            ticker,
            nse_symbol,
            trade_date,
            yr,
            ARG_MAX(day_open, trade_date) AS day_open,
            ARG_MAX(day_max, trade_date) AS day_max,
            ARG_MAX(day_low, trade_date) AS day_low,
            ARG_MAX(day_close, trade_date) AS day_close,
            ARG_MAX(volume, trade_date) AS volume
        FROM raw
        GROUP BY COALESCE(NULLIF(nse_symbol, ''), ticker), ticker, nse_symbol, trade_date, yr
    )
    SELECT
        sym,
        ticker,
        nse_symbol,
        trade_date,
        yr,
        LAG(day_close) OVER (PARTITION BY sym ORDER BY trade_date) AS prev_close,
        day_open,
        day_max,
        day_low,
        day_close,
        volume
    FROM deduped
    ORDER BY sym, trade_date
    """
    con = duckdb.connect(":memory:")
    try:
        df = con.execute(query).df()
    finally:
        con.close()

    return df.dropna(subset=["prev_close", "day_open", "day_max", "day_low", "day_close"]).copy()


def simulate_daily_modes(df: pd.DataFrame, cfg: DailyModelConfig) -> pd.DataFrame:
    """Simulate daily BUY_ALL, DIP_REC, STAGGER, and SKIP returns from daily OHLC + prev_close."""
    out = df.copy().reset_index(drop=True)
    prev_c = out["prev_close"].to_numpy(dtype=float)
    d_open = out["day_open"].to_numpy(dtype=float)
    d_max = out["day_max"].to_numpy(dtype=float)
    d_low = out["day_low"].to_numpy(dtype=float)
    d_close = out["day_close"].to_numpy(dtype=float)

    out["gap_pct"] = np.where(prev_c > 0, ((d_open - prev_c) / prev_c) * 100.0, 0.0)
    rng = d_max - d_low
    out["clv"] = np.where(rng > 0, (d_close - d_low) / rng, 0.5)

    # 1. BUY_ALL: enter at day_open, exit at stop_loss_mult if day_low hits stop, else day_close
    stop_px = d_open * cfg.stop_loss_mult
    exit_ba = np.where(d_low <= stop_px, stop_px, d_close)
    out["ret_BUY_ALL"] = np.where(d_open > 0, ((exit_ba - d_open) / d_open) * 100.0, 0.0)

    # 2. DIP_REC: only when day dips below open (d_low < d_open) and recovers to trigger before day_max
    trig = d_low + cfg.dip_recovery_pct * (d_open - d_low)
    triggered = (d_low < d_open) & (d_max >= trig) & (trig > 0)
    stop_dip = trig * cfg.stop_loss_mult
    exit_dip = np.where(d_low <= stop_dip, stop_dip, d_close)
    out["ret_DIP_REC"] = np.where(triggered, ((exit_dip - trig) / trig) * 100.0, np.nan)

    # 3. STAGGER: 50% open-to-close + 50% capped upside extension above open
    up_ext_pct = np.where(d_open > 0, np.maximum(0.0, ((d_max - d_open) / d_open) * 100.0), 0.0)
    out["ret_STAGGER"] = 0.5 * out["ret_BUY_ALL"] + 0.5 * np.minimum(up_ext_pct, 1.5)

    # 4. SKIP: flat 0.0% baseline
    out["ret_SKIP"] = 0.0

    gap_b = np.select(
        [
            out["gap_pct"] < cfg.gap_low,
            out["gap_pct"] <= cfg.gap_mid,
            out["gap_pct"] <= cfg.gap_high,
        ],
        ["GAP_DOWN", "GAP_FLAT", "GAP_MOD_UP"],
        default="GAP_WIDE_UP",
    )
    clv_b = np.select(
        [
            out["clv"] < cfg.clv_weak,
            out["clv"] < cfg.clv_strong,
        ],
        ["CLV_WEAK", "CLV_MID"],
        default="CLV_STRONG",
    )
    sig_b = np.select(
        [
            d_close > d_open * 1.002,
            d_close < d_open * 0.998,
        ],
        ["BO_UP", "BD_DOWN"],
        default="INSIDE_OR",
    )
    out["state"] = pd.Series(gap_b) + "|" + pd.Series(clv_b) + "|" + pd.Series(sig_b)
    return out


def build_states_table(sim_df: pd.DataFrame, cfg: DailyModelConfig) -> dict[str, dict]:
    """Compute per-state recommended action and normalized weights."""
    states_payload: dict[str, dict] = {}
    for state, grp in sim_df.groupby("state"):
        days = int(len(grp))
        avg_ba = float(grp["ret_BUY_ALL"].mean()) if days else 0.0
        avg_dr = float(grp["ret_DIP_REC"].dropna().mean()) if grp["ret_DIP_REC"].notna().any() else -0.5
        avg_st = float(grp["ret_STAGGER"].mean()) if days else 0.0

        if days < cfg.min_samples:
            action = "SKIP"
        else:
            scores = {"BUY_ALL": avg_ba, "DIP_REC": avg_dr, "STAGGER": avg_st}
            best_mode = max(scores, key=scores.get)
            action = best_mode if scores[best_mode] > 0.01 else "SKIP"

        w = compute_action_weights(avg_ba, avg_dr, avg_st, action, days, min_reliable_days=cfg.min_samples)
        states_payload[state] = {
            "days": days,
            "recommended_action": action,
            "active_weight": w[f"w_{action}"],
            "weights": {
                "BUY_ALL": w["w_BUY_ALL"],
                "DIP_REC": w["w_DIP_REC"],
                "STAGGER": w["w_STAGGER"],
                "SKIP": w["w_SKIP"],
            },
            "avg_BUY_ALL_%": round(avg_ba, 4),
            "avg_DIP_REC_%": round(avg_dr, 4),
            "avg_STAGGER_%": round(avg_st, 4),
        }
    return states_payload


def train_model(
    csv_path: str = DEFAULT_CSV_PATH,
    learned_file: str | None = None,
    ticker: str | None = None,
    all_tickers: bool = False,
    cfg: DailyModelConfig = DailyModelConfig(),
) -> dict:
    """Train state weights from matched_ticker_prices.csv and write JSON artifact."""
    out_path = resolve_learned_file(learned_file, None if all_tickers else ticker)

    if all_tickers:
        full_df = load_ticker_daily_rows(csv_path=csv_path, ticker=None)
        if full_df.empty:
            raise ValueError(f"No valid daily rows found in '{csv_path}'")

        tickers_map: dict[str, dict] = {}
        for sym, grp in full_df.groupby("sym"):
            sim = simulate_daily_modes(grp, cfg)
            tickers_map[str(sym)] = {
                "rows": int(len(sim)),
                "avg_BUY_ALL_%": round(float(sim["ret_BUY_ALL"].mean()), 4),
                "avg_STAGGER_%": round(float(sim["ret_STAGGER"].mean()), 4),
                "states": build_states_table(sim, cfg),
            }

        combined_sim = simulate_daily_modes(full_df, cfg)
        payload = {
            "source_csv": str(Path(csv_path).expanduser()),
            "mode": "all_tickers",
            "ticker_count": len(tickers_map),
            "config": asdict(cfg),
            "default_states": build_states_table(combined_sim, cfg),
            "tickers": tickers_map,
        }
    else:
        if not ticker:
            raise ValueError("Specify `--ticker SYMBOL` or `--all-tickers` when running `--train`.")
        t_df = load_ticker_daily_rows(csv_path=csv_path, ticker=ticker)
        if t_df.empty:
            raise ValueError(f"No rows found for ticker '{ticker}' in '{csv_path}'")

        sim = simulate_daily_modes(t_df, cfg)
        canonical_sym = str(sim["sym"].iloc[0])
        payload = {
            "source_csv": str(Path(csv_path).expanduser()),
            "mode": "single_ticker",
            "ticker": canonical_sym,
            "rows": int(len(sim)),
            "avg_BUY_ALL_%": round(float(sim["ret_BUY_ALL"].mean()), 4),
            "avg_STAGGER_%": round(float(sim["ret_STAGGER"].mean()), 4),
            "config": asdict(cfg),
            "states": build_states_table(sim, cfg),
        }

    Path(out_path).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def load_model(learned_file: str | None, ticker: str | None) -> dict:
    path = Path(resolve_learned_file(learned_file, ticker))
    if not path.exists():
        raise FileNotFoundError(f"Learned JSON not found at '{path}'. Run `--train` first.")
    return json.loads(path.read_text(encoding="utf-8"))


def suggest_action(
    model_data: dict,
    prev_close: float,
    day_open: float,
    px_0930: float,
    px_0933: float,
    ticker: str | None = None,
    or_high: float | None = None,
    or_low: float | None = None,
) -> dict:
    """Suggest action, normalized weights, and price levels for a snapshot."""
    cfg = model_data.get("config", {})
    gap_low = float(cfg.get("gap_low", -0.5))
    gap_mid = float(cfg.get("gap_mid", 0.5))
    gap_high = float(cfg.get("gap_high", 1.0))
    clv_weak = float(cfg.get("clv_weak", 0.35))
    clv_strong = float(cfg.get("clv_strong", 0.65))
    dip_rec_pct = float(cfg.get("dip_recovery_pct", 0.35))
    stop_mult = float(cfg.get("stop_loss_mult", STOP_MULT))
    max_chase_pct = float(cfg.get("max_chase_from_open_pct", 1.5))

    # Select ticker-specific state map if multi-ticker JSON, else top-level states
    resolved_ticker = None
    if "tickers" in model_data:
        t_map = model_data["tickers"]
        candidates = []
        if ticker:
            u = ticker.strip().upper()
            base = u.removesuffix(".NS").removesuffix(".BO")
            candidates = [u, f"{base}.NS", f"{base}.BO", base]
        matched_key = next((c for c in candidates if c in t_map), None)
        if matched_key is not None:
            states_map = t_map[matched_key].get("states", {})
            resolved_ticker = matched_key
        else:
            states_map = model_data.get("default_states", {})
            resolved_ticker = f"DEFAULT (fallback from '{ticker}')"
    else:
        states_map = model_data.get("states", {})
        resolved_ticker = model_data.get("ticker", ticker)

    gap_pct = ((day_open - prev_close) / prev_close) * 100.0 if prev_close else 0.0
    gap_b = (
        "GAP_DOWN" if gap_pct < gap_low
        else "GAP_FLAT" if gap_pct <= gap_mid
        else "GAP_MOD_UP" if gap_pct <= gap_high
        else "GAP_WIDE_UP"
    )

    eff_or_high = or_high if or_high is not None else max(day_open, px_0930)
    eff_or_low = or_low if or_low is not None else min(day_open, px_0930)
    span = eff_or_high - eff_or_low
    clv = ((px_0930 - eff_or_low) / span) if span > 0 else 0.5
    clv_b = "CLV_WEAK" if clv < clv_weak else ("CLV_MID" if clv < clv_strong else "CLV_STRONG")

    bo_b = (
        "BO_UP" if px_0933 > eff_or_high
        else "BD_DOWN" if px_0933 < eff_or_low
        else "INSIDE_OR"
    )
    state = f"{gap_b}|{clv_b}|{bo_b}"

    s_info = states_map.get(state, {})
    learned_action = s_info.get("recommended_action", "SKIP")
    weights = s_info.get("weights", {"BUY_ALL": 0.0, "DIP_REC": 0.0, "STAGGER": 0.0, "SKIP": 1.0})

    move_from_open_pct = ((px_0933 - day_open) / day_open) * 100.0 if day_open else 0.0
    overextended = move_from_open_pct > max_chase_pct

    if overextended and learned_action in ("BUY_ALL", "STAGGER"):
        effective_action = "SKIP"
        note = f"Overextended (+{move_from_open_pct:.2f}% > {max_chase_pct:.2f}%): avoid chasing spike."
    elif learned_action == "SKIP":
        effective_action = "SKIP"
        note = "SKIP mode: wait for strength reclaim >= early_high before -2% drop, else late-day low."
    else:
        effective_action = learned_action
        note = "Within normal extension bounds."

    early_low = min(eff_or_low, px_0933)
    early_high = max(eff_or_high, px_0933)
    dip_trigger_px = (
        early_low + dip_rec_pct * (day_open - early_low)
        if (early_low < day_open and bo_b != "BO_UP")
        else None
    )

    return {
        "ticker": resolved_ticker,
        "state": state,
        "learned_action": learned_action,
        "effective_action": effective_action,
        "active_weight": weights.get(effective_action, s_info.get("active_weight", 0.0)),
        "weights": weights,
        "gap_pct": round(gap_pct, 3),
        "clv": round(clv, 3),
        "move_from_open_pct": round(move_from_open_pct, 3),
        "overextended": overextended,
        "or_low": round(eff_or_low, 2),
        "or_high": round(eff_or_high, 2),
        "early_high_strength_px": round(early_high, 2),
        "dip_recovery_trigger_px": round(dip_trigger_px, 2) if dip_trigger_px is not None else None,
        "stop_from_0933_px": round(px_0933 * stop_mult, 2),
        "stop_from_or_low_px": round(eff_or_low * 0.995, 2),
        "abort_from_open_px": round(day_open * stop_mult, 2),
        "note": note,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Train and suggest on matched_ticker_prices.csv")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--train", action="store_true", help="Train model from CSV and save JSON")
    mode.add_argument(
        "--suggest",
        nargs=4,
        type=float,
        metavar=("PREV_CLOSE", "DAY_OPEN", "PX_0930", "PX_0933"),
        help="Suggest action from: PREV_CLOSE DAY_OPEN PX_0930 PX_0933",
    )

    parser.add_argument("--csv", default=DEFAULT_CSV_PATH, help="Path to matched_ticker_prices.csv")
    parser.add_argument("--ticker", default=None, help="Ticker / nse_symbol (e.g. TRENT, TRIDENT)")
    parser.add_argument("--all-tickers", action="store_true", help="Train across all tickers in CSV")
    parser.add_argument("--learned-file", default=None, help="Optional output/input JSON path")
    parser.add_argument("--or-high", type=float, default=None, help="Optional opening range high")
    parser.add_argument("--or-low", type=float, default=None, help="Optional opening range low")
    args = parser.parse_args()

    if args.train:
        payload = train_model(
            csv_path=args.csv,
            learned_file=args.learned_file,
            ticker=args.ticker,
            all_tickers=args.all_tickers,
        )
        out_file = resolve_learned_file(args.learned_file, None if args.all_tickers else args.ticker)
        print(f"Saved learned model to: {out_file}")
        if args.all_tickers:
            print(f"Tickers trained: {payload.get('ticker_count')}")
        else:
            print(f"Ticker: {payload.get('ticker')} | Rows: {payload.get('rows')}")
            df_states = pd.DataFrame([
                {
                    "state": s,
                    "days": info["days"],
                    "action": info["recommended_action"],
                    "w_BUY_ALL": info["weights"]["BUY_ALL"],
                    "w_DIP_REC": info["weights"]["DIP_REC"],
                    "w_STAGGER": info["weights"]["STAGGER"],
                    "w_SKIP": info["weights"]["SKIP"],
                }
                for s, info in sorted(payload.get("states", {}).items())
            ])
            if not df_states.empty:
                print(df_states.to_string(index=False))
    else:
        model_data = load_model(learned_file=args.learned_file, ticker=args.ticker)
        prev_c, d_open, p_0930, p_0933 = args.suggest
        rec = suggest_action(
            model_data=model_data,
            prev_close=prev_c,
            day_open=d_open,
            px_0930=p_0930,
            px_0933=p_0933,
            ticker=args.ticker,
            or_high=args.or_high,
            or_low=args.or_low,
        )
        print("\n=== MATCHED TICKER ACTION SUGGESTION ===")
        for k, v in rec.items():
            print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
