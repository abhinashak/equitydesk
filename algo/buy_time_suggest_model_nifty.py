"""
Entry Model Pipeline (--train and --suggest)
--------------------------------------------
1. `--train`  : Runs walk-forward parameter/threshold discovery on 3-min OHLC parquet data,
                computes normalized action weights per state, saves `learned_entry_model.json`,
                prints the weights/matrix from the saved file, and compares Adaptive routing
                vs. Buy All at Day Open (09:15).
2. `--suggest`: Loads the saved learned model file and suggests an action + execution levels
                from `PREV_CLOSE DAY_OPEN PX_0930 PX_0933` (with optional `--or-high` / `--or-low`).
"""

from __future__ import annotations

import argparse
import itertools
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd


DEFAULT_PARQUET_PATH = "nifty50-historical-data/parquet/NIFTY50_03min.parquet"
DEFAULT_LEARNED_FILE = "learned_entry_model.json"

LATE_WINDOW_START_HM = "14:45"
LATE_WINDOW_END_HM = "15:15"
STOP_LOSS_PCT = -2.0
STOP_MULT = 1.0 + (STOP_LOSS_PCT / 100.0)


@dataclass(frozen=True)
class CandidateConfig:
    or_end_hm: str
    confirm_hm: str
    gap_low: float
    gap_mid: float
    gap_high: float
    clv_weak: float
    clv_strong: float
    dip_recovery_pct: float
    stop_loss_mult: float


def compute_action_weights(
    avg_buy_all: float,
    avg_dip_rec: float,
    avg_stagger: float,
    recommended_action: str,
    days: int,
    min_reliable_days: int = 15,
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


def load_session_features(
    con: duckdb.DuckDBPyConnection,
    parquet_path: str,
    or_end_hm: str,
    confirm_hm: str,
) -> pd.DataFrame:
    query = f"""
    WITH bars AS (
        SELECT
            ts,
            CAST(ts AS DATE) AS trade_date,
            STRFTIME(ts, '%H:%M') AS hm,
            open, high, low, close
        FROM read_parquet('{parquet_path}')
        WHERE STRFTIME(ts, '%H:%M') BETWEEN '09:15' AND '15:30'
    ),
    daily_ohlc AS (
        SELECT
            trade_date,
            ARG_MIN(open, ts) AS day_open,
            ARG_MAX(close, ts) AS day_close,
            LAG(ARG_MAX(close, ts)) OVER (ORDER BY trade_date) AS prev_close
        FROM bars
        GROUP BY trade_date
    ),
    or_win AS (
        SELECT
            trade_date,
            MAX(high) AS or_high,
            MIN(low) AS or_low,
            ARG_MAX(close, ts) AS or_close
        FROM bars
        WHERE hm BETWEEN '09:15' AND '{or_end_hm}'
        GROUP BY trade_date
    ),
    confirm_bar AS (
        SELECT
            trade_date,
            open AS conf_open,
            high AS conf_high,
            low AS conf_low,
            close AS conf_close
        FROM bars
        WHERE hm = '{confirm_hm}'
    )
    SELECT
        d.trade_date,
        EXTRACT(YEAR FROM d.trade_date) AS yr,
        d.prev_close,
        d.day_open,
        d.day_close,
        ((d.day_open - d.prev_close) / NULLIF(d.prev_close, 0)) * 100.0 AS gap_pct,
        o.or_high,
        o.or_low,
        o.or_close,
        (o.or_close - o.or_low) / NULLIF(o.or_high - o.or_low, 0) AS clv,
        LEAST(o.or_low, c.conf_low) AS low_to_conf,
        GREATEST(o.or_high, c.conf_high) AS high_to_conf,
        c.conf_close
    FROM daily_ohlc d
    JOIN or_win o ON o.trade_date = d.trade_date
    JOIN confirm_bar c ON c.trade_date = d.trade_date
    WHERE d.prev_close IS NOT NULL
    ORDER BY d.trade_date
    """
    return con.execute(query).df()


def load_post_confirm_bars(
    con: duckdb.DuckDBPyConnection,
    parquet_path: str,
    confirm_hm: str,
) -> dict[object, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    query = f"""
    SELECT
        CAST(ts AS DATE) AS trade_date,
        open, high, low, close
    FROM read_parquet('{parquet_path}')
    WHERE STRFTIME(ts, '%H:%M') > '{confirm_hm}'
      AND STRFTIME(ts, '%H:%M') <= '15:30'
    ORDER BY trade_date, ts
    """
    df = con.execute(query).df()
    bar_map: dict[object, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for dt, grp in df.groupby("trade_date", sort=False):
        bar_map[dt] = (
            grp["open"].to_numpy(dtype=float),
            grp["high"].to_numpy(dtype=float),
            grp["low"].to_numpy(dtype=float),
        )
    return bar_map


def simulate_day_modes(
    sessions: pd.DataFrame,
    post_bars: dict[object, tuple[np.ndarray, np.ndarray, np.ndarray]],
    dip_recovery_pct: float,
    stop_loss_mult: float,
) -> pd.DataFrame:
    n = len(sessions)
    ret_buy_all = np.zeros(n, dtype=float)
    ret_dip_rec = np.full(n, np.nan, dtype=float)
    ret_stagger = np.zeros(n, dtype=float)

    dates = sessions["trade_date"].tolist()
    day_opens = sessions["day_open"].to_numpy(dtype=float)
    day_closes = sessions["day_close"].to_numpy(dtype=float)
    conf_closes = sessions["conf_close"].to_numpy(dtype=float)
    low_to_confs = sessions["low_to_conf"].to_numpy(dtype=float)
    high_to_confs = sessions["high_to_conf"].to_numpy(dtype=float)

    for i in range(n):
        bars = post_bars.get(dates[i])
        if bars is None or len(bars[0]) == 0:
            continue
        opens, highs, lows = bars
        d_open = day_opens[i]
        d_close = day_closes[i]
        c_close = conf_closes[i]
        low_early = low_to_confs[i]
        high_early = high_to_confs[i]

        stop_1 = c_close * stop_loss_mult
        hit_1 = np.where(lows <= stop_1)[0]
        if len(hit_1) > 0:
            idx = int(hit_1[0])
            exit_1 = opens[idx] if opens[idx] <= stop_1 else stop_1
        else:
            exit_1 = d_close
        r1 = ((exit_1 - c_close) / c_close) * 100.0
        ret_buy_all[i] = r1

        if low_early < d_open:
            trig = low_early + dip_recovery_pct * (d_open - low_early)
            fill_idxs = np.where(highs >= trig)[0]
            if len(fill_idxs) > 0:
                f_idx = int(fill_idxs[0])
                fill_px = max(trig, opens[f_idx]) if opens[f_idx] > trig else trig
                stop_2 = fill_px * stop_loss_mult
                sub_opens = opens[f_idx:]
                sub_lows = lows[f_idx:]
                hit_2 = np.where(sub_lows <= stop_2)[0]
                if len(hit_2) > 0:
                    h_idx = int(hit_2[0])
                    exit_2 = sub_opens[h_idx] if (h_idx > 0 and sub_opens[h_idx] <= stop_2) else stop_2
                else:
                    exit_2 = d_close
                ret_dip_rec[i] = ((exit_2 - fill_px) / fill_px) * 100.0

        r3_leg2 = 0.0
        bo_idxs = np.where(highs > high_early)[0]
        if len(bo_idxs) > 0:
            b_idx = int(bo_idxs[0])
            bo_px = max(high_early, opens[b_idx]) if opens[b_idx] > high_early else high_early
            stop_3 = bo_px * stop_loss_mult
            sub_opens = opens[b_idx:]
            sub_lows = lows[b_idx:]
            hit_3 = np.where(sub_lows <= stop_3)[0]
            if len(hit_3) > 0:
                h_idx = int(hit_3[0])
                exit_3 = sub_opens[h_idx] if (h_idx > 0 and sub_opens[h_idx] <= stop_3) else stop_3
            else:
                exit_3 = d_close
            r3_leg2 = ((exit_3 - bo_px) / bo_px) * 100.0
        ret_stagger[i] = 0.5 * r1 + 0.5 * r3_leg2

    out = sessions.copy()
    out["ret_BUY_ALL"] = ret_buy_all
    out["ret_DIP_REC"] = ret_dip_rec
    out["ret_STAGGER"] = ret_stagger
    out["ret_SKIP"] = 0.0
    return out


def assign_states(df: pd.DataFrame, cfg: CandidateConfig) -> pd.Series:
    gap_b = np.select(
        [
            df["gap_pct"] < cfg.gap_low,
            df["gap_pct"] <= cfg.gap_mid,
            df["gap_pct"] <= cfg.gap_high,
        ],
        ["GAP_DOWN", "GAP_FLAT", "GAP_MOD_UP"],
        default="GAP_WIDE_UP",
    )
    clv_b = np.select(
        [
            df["clv"] < cfg.clv_weak,
            df["clv"] < cfg.clv_strong,
        ],
        ["CLV_WEAK", "CLV_MID"],
        default="CLV_STRONG",
    )
    bo_b = np.select(
        [
            df["conf_close"] > df["or_high"],
            df["conf_close"] < df["or_low"],
        ],
        ["BO_UP", "BD_DOWN"],
        default="INSIDE_OR",
    )
    return pd.Series(gap_b) + "|" + pd.Series(clv_b) + "|" + pd.Series(bo_b)


def fit_state_policy(train_df: pd.DataFrame, min_samples: int = 12) -> dict[str, str]:
    policy: dict[str, str] = {}
    modes = {
        "BUY_ALL": "ret_BUY_ALL",
        "DIP_REC": "ret_DIP_REC",
        "STAGGER": "ret_STAGGER",
        "SKIP": "ret_SKIP",
    }
    for state, grp in train_df.groupby("state"):
        if len(grp) < min_samples:
            policy[state] = "SKIP"
            continue
        best_mode = "SKIP"
        best_score = 0.0
        for mode_name, col in modes.items():
            if mode_name == "SKIP":
                continue
            vals = grp[col].fillna(0.0).to_numpy(dtype=float)
            mean_r = float(np.mean(vals))
            std_r = float(np.std(vals, ddof=1)) if len(vals) > 1 else 1.0
            score = mean_r / max(std_r, 1e-6)
            if mean_r > 0.01 and score > best_score:
                best_score = score
                best_mode = mode_name
        policy[state] = best_mode
    return policy


def evaluate_policy(test_df: pd.DataFrame, policy: dict[str, str]) -> pd.Series:
    col_map = {
        "BUY_ALL": "ret_BUY_ALL",
        "DIP_REC": "ret_DIP_REC",
        "STAGGER": "ret_STAGGER",
        "SKIP": "ret_SKIP",
    }
    chosen_modes = test_df["state"].map(policy).fillna("SKIP")
    rets = np.zeros(len(test_df), dtype=float)
    for mode, col in col_map.items():
        mask = (chosen_modes == mode).to_numpy()
        if np.any(mask):
            rets[mask] = test_df.loc[mask, col].fillna(0.0).to_numpy(dtype=float)
    return pd.Series(rets, index=test_df.index)


def train_and_save_model(
    parquet_path: str = DEFAULT_PARQUET_PATH,
    learned_file_path: str = DEFAULT_LEARNED_FILE,
) -> dict:
    """Run walk-forward discovery from parquet data and write learned model + weights to JSON."""
    if not Path(parquet_path).exists():
        raise FileNotFoundError(f"Cannot train: parquet file not found at '{parquet_path}'")

    con = duckdb.connect(":memory:")
    window_pairs = [("09:27", "09:30"), ("09:30", "09:33")]
    gap_grids = [(-0.5, 0.5, 1.0), (-0.75, 0.5, 1.25)]
    clv_grids = [(0.35, 0.65), (0.40, 0.60)]
    dip_pcts = [0.25, 0.35, 0.50]
    stop_mult = STOP_MULT

    candidates = []
    for or_end, conf_hm in window_pairs:
        base_sessions = load_session_features(con, parquet_path, or_end, conf_hm)
        post_bars = load_post_confirm_bars(con, parquet_path, conf_hm)
        years = sorted(base_sessions["yr"].unique())
        if len(years) < 3:
            raise ValueError("Need at least 3 years of data for walk-forward validation.")

        for dip_pct in dip_pcts:
            sim_df = simulate_day_modes(base_sessions, post_bars, dip_pct, stop_mult)
            for (g_low, g_mid, g_high), (c_weak, c_strong) in itertools.product(gap_grids, clv_grids):
                cfg = CandidateConfig(
                    or_end_hm=or_end,
                    confirm_hm=conf_hm,
                    gap_low=g_low,
                    gap_mid=g_mid,
                    gap_high=g_high,
                    clv_weak=c_weak,
                    clv_strong=c_strong,
                    dip_recovery_pct=dip_pct,
                    stop_loss_mult=stop_mult,
                )
                sim_df["state"] = assign_states(sim_df, cfg)

                oos_returns = []
                for split_idx in range(1, len(years) - 1):
                    train_yrs = years[: split_idx + 1]
                    test_yr = years[split_idx + 1]
                    train_part = sim_df[sim_df["yr"].isin(train_yrs)]
                    test_part = sim_df[sim_df["yr"] == test_yr]
                    if test_part.empty:
                        continue
                    policy = fit_state_policy(train_part, min_samples=12)
                    oos_returns.append(evaluate_policy(test_part, policy))

                all_oos = pd.concat(oos_returns)
                sharpe = float(all_oos.mean() / max(all_oos.std(ddof=1), 1e-6) * np.sqrt(252))
                cum_ret = float(all_oos.sum())
                candidates.append((sharpe, cum_ret, cfg))

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best_sharpe, best_cum, best_cfg = candidates[0]

    best_sessions = load_session_features(con, parquet_path, best_cfg.or_end_hm, best_cfg.confirm_hm)
    best_bars = load_post_confirm_bars(con, parquet_path, best_cfg.confirm_hm)
    best_sim = simulate_day_modes(best_sessions, best_bars, best_cfg.dip_recovery_pct, best_cfg.stop_loss_mult)
    best_sim["state"] = assign_states(best_sim, best_cfg)
    learned_actions = fit_state_policy(best_sim, min_samples=12)

    states_payload: dict[str, dict] = {}
    for state, act in sorted(learned_actions.items()):
        sub = best_sim[best_sim["state"] == state]
        avg_ba = float(sub["ret_BUY_ALL"].mean()) if len(sub) else 0.0
        avg_dr = float(sub["ret_DIP_REC"].dropna().mean()) if sub["ret_DIP_REC"].notna().any() else 0.0
        avg_st = float(sub["ret_STAGGER"].mean()) if len(sub) else 0.0
        weights = compute_action_weights(avg_ba, avg_dr, avg_st, act, int(len(sub)))
        active_w = weights.get(f"w_{act}", weights["w_SKIP"])

        states_payload[state] = {
            "days": int(len(sub)),
            "recommended_action": act,
            "active_weight": active_w,
            "weights": {
                "BUY_ALL": weights["w_BUY_ALL"],
                "DIP_REC": weights["w_DIP_REC"],
                "STAGGER": weights["w_STAGGER"],
                "SKIP": weights["w_SKIP"],
            },
            "avg_BUY_ALL_%": round(avg_ba, 4),
            "avg_DIP_REC_%": round(avg_dr, 4),
            "avg_STAGGER_%": round(avg_st, 4),
        }

    payload = {
        "source_parquet": parquet_path,
        "oos_sharpe": round(best_sharpe, 2),
        "oos_cum_pct": round(best_cum, 2),
        "config": asdict(best_cfg),
        "states": states_payload,
    }

    Path(learned_file_path).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def load_learned_model(learned_file_path: str = DEFAULT_LEARNED_FILE) -> dict:
    path = Path(learned_file_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Learned model file '{learned_file_path}' not found. Run with `--train` first."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def print_weights_from_file(learned_file_path: str = DEFAULT_LEARNED_FILE, model_data: dict | None = None) -> None:
    data = model_data if model_data is not None else load_learned_model(learned_file_path)
    cfg = data.get("config", {})
    print(f"\n=== LEARNED MODEL FROM FILE: {learned_file_path} ===")
    print(f"Config: {cfg} | OOS Sharpe: {data.get('oos_sharpe')} | OOS Cum %: {data.get('oos_cum_pct')}")

    rows = []
    for state, info in sorted(data.get("states", {}).items()):
        w = info.get("weights", {})
        parts = state.split("|")
        rows.append({
            "state": state,
            "gap": parts[0] if len(parts) > 0 else "",
            "clv": parts[1] if len(parts) > 1 else "",
            "signal": parts[2] if len(parts) > 2 else "",
            "days": info.get("days", 0),
            "action": info.get("recommended_action", "SKIP"),
            "active_w": info.get("active_weight", 0.0),
            "w_BUY_ALL": w.get("BUY_ALL", 0.0),
            "w_DIP_REC": w.get("DIP_REC", 0.0),
            "w_STAGGER": w.get("STAGGER", 0.0),
            "w_SKIP": w.get("SKIP", 0.0),
        })

    df = pd.DataFrame(rows)
    print("\n--- State Actions & Weights (From Learned File) ---")
    print(df.to_string(index=False))

    piv = df.assign(cell=df["action"] + " (" + df["active_w"].map(lambda x: f"{x:.2f}") + ")").pivot_table(
        index="gap",
        columns=["clv", "signal"],
        values="cell",
        aggfunc=lambda s: ", ".join(s),
        fill_value="—",
    )
    print("\n--- Pivot Matrix: Action (Active Weight) ---")
    print(piv.to_string())


def _exit_with_stop(
    entry_px: float,
    exit_close_px: float,
    opens: np.ndarray,
    lows: np.ndarray,
    start_idx: int,
    stop_mult: float,
    gap_aware: bool = True,
) -> float:
    if not np.isfinite(entry_px) or entry_px <= 0 or start_idx >= len(lows):
        return 0.0
    stop_px = entry_px * stop_mult
    sub_o = opens[start_idx:]
    sub_l = lows[start_idx:]
    hits = np.where(sub_l <= stop_px)[0]
    if len(hits) > 0:
        h = int(hits[0])
        if gap_aware and h > 0 and np.isfinite(sub_o[h]) and sub_o[h] <= stop_px:
            fill_px = float(sub_o[h])
        else:
            fill_px = float(stop_px)
        return ((fill_px - entry_px) / entry_px) * 100.0
    return ((float(exit_close_px) - entry_px) / entry_px) * 100.0


def _sim_skip_custom(
    day_open: float,
    day_close: float,
    conf_close: float,
    high_early: float,
    hms: list[str],
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    conf_idx: int,
    stop_mult: float,
) -> float:
    post_start = conf_idx + 1
    if post_start >= len(lows):
        return 0.0

    ref_px = conf_close if (np.isfinite(conf_close) and conf_close > 0) else day_open
    abort_px = ref_px * stop_mult

    for idx in range(post_start, len(lows)):
        if np.isfinite(lows[idx]) and lows[idx] <= abort_px:
            return 0.0
        if np.isfinite(high_early) and np.isfinite(highs[idx]) and highs[idx] >= high_early:
            entry_px = (
                max(float(high_early), float(opens[idx]))
                if (np.isfinite(opens[idx]) and opens[idx] > high_early)
                else float(high_early)
            )
            return _exit_with_stop(entry_px, day_close, opens, lows, idx, stop_mult=stop_mult)

    late_indices = [
        k for k in range(post_start, len(hms))
        if LATE_WINDOW_START_HM <= hms[k] <= LATE_WINDOW_END_HM
    ]
    if not late_indices:
        return 0.0

    late_lows = lows[late_indices]
    if not np.any(np.isfinite(late_lows)):
        return 0.0

    rel_min = int(np.nanargmin(late_lows))
    late_entry_idx = late_indices[rel_min]
    late_entry_px = float(late_lows[rel_min])
    if late_entry_px <= 0 or late_entry_px <= abort_px:
        return 0.0

    return _exit_with_stop(late_entry_px, day_close, opens, lows, late_entry_idx, stop_mult=stop_mult)


def run_comparison(model_data: dict, parquet_path: str) -> None:
    cfg = model_data["config"]
    states_map = model_data["states"]

    or_end_hm = cfg["or_end_hm"]
    confirm_hm = cfg["confirm_hm"]
    gap_low = float(cfg["gap_low"])
    gap_mid = float(cfg["gap_mid"])
    gap_high = float(cfg["gap_high"])
    clv_weak = float(cfg["clv_weak"])
    clv_strong = float(cfg["clv_strong"])
    dip_recovery_pct = float(cfg["dip_recovery_pct"])
    stop_mult = float(cfg.get("stop_loss_mult", STOP_MULT))

    con = duckdb.connect(":memory:")
    sessions = con.execute(f"""
        WITH bars AS (
            SELECT
                ts,
                CAST(ts AS DATE) AS trade_date,
                STRFTIME(ts, '%H:%M') AS hm,
                open, high, low, close
            FROM read_parquet('{parquet_path}')
            WHERE STRFTIME(ts, '%H:%M') BETWEEN '09:15' AND '15:30'
        ),
        daily_ohlc AS (
            SELECT
                trade_date,
                ARG_MIN(open, ts) AS day_open,
                ARG_MAX(close, ts) AS day_close,
                LAG(ARG_MAX(close, ts)) OVER (ORDER BY trade_date) AS prev_close
            FROM bars
            GROUP BY trade_date
        ),
        or_win AS (
            SELECT
                trade_date,
                MAX(high) AS or_high,
                MIN(low) AS or_low,
                ARG_MAX(close, ts) AS or_close
            FROM bars
            WHERE hm BETWEEN '09:15' AND '{or_end_hm}'
            GROUP BY trade_date
        ),
        conf_win AS (
            SELECT
                trade_date,
                MAX(high) AS conf_high,
                MIN(low) AS conf_low,
                ARG_MAX(close, ts) AS conf_close
            FROM bars
            WHERE hm BETWEEN '09:15' AND '{confirm_hm}'
            GROUP BY trade_date
        )
        SELECT
            d.trade_date,
            d.prev_close,
            d.day_open,
            d.day_close,
            ((d.day_open - d.prev_close) / NULLIF(d.prev_close, 0)) * 100.0 AS gap_pct,
            o.or_high,
            o.or_low,
            (o.or_close - o.or_low) / NULLIF(o.or_high - o.or_low, 0) AS clv,
            c.conf_close,
            LEAST(o.or_low, c.conf_low) AS low_early,
            GREATEST(o.or_high, c.conf_high) AS high_early
        FROM daily_ohlc d
        JOIN or_win o ON o.trade_date = d.trade_date
        JOIN conf_win c ON c.trade_date = d.trade_date
        WHERE d.prev_close IS NOT NULL
        ORDER BY d.trade_date
    """).df()

    intraday = con.execute(f"""
        SELECT
            CAST(ts AS DATE) AS trade_date,
            STRFTIME(ts, '%H:%M') AS hm,
            open, high, low, close
        FROM read_parquet('{parquet_path}')
        WHERE STRFTIME(ts, '%H:%M') BETWEEN '09:15' AND '15:30'
        ORDER BY trade_date, ts
    """).df()

    bars_by_day: dict[object, dict[str, object]] = {}
    for dt, grp in intraday.groupby("trade_date", sort=False):
        hms_list = grp["hm"].tolist()
        conf_idx = next((i for i, h in enumerate(hms_list) if h >= confirm_hm), 0)
        bars_by_day[dt] = {
            "hms": hms_list,
            "opens": grp["open"].to_numpy(dtype=float),
            "highs": grp["high"].to_numpy(dtype=float),
            "lows": grp["low"].to_numpy(dtype=float),
            "conf_idx": conf_idx,
        }

    ret_open_all = []
    ret_adaptive = []
    actions_used = []
    weights_used = []

    for row in sessions.itertuples(index=False):
        b = bars_by_day.get(row.trade_date)
        if b is None or len(b["opens"]) == 0:
            ret_open_all.append(0.0)
            ret_adaptive.append(0.0)
            actions_used.append("NONE")
            weights_used.append(0.0)
            continue

        hms = b["hms"]
        opens = b["opens"]
        highs = b["highs"]
        lows = b["lows"]
        conf_idx = b["conf_idx"]

        r_open = _exit_with_stop(float(row.day_open), float(row.day_close), opens, lows, 0, stop_mult=stop_mult)
        ret_open_all.append(r_open)

        gap_b = (
            "GAP_DOWN" if row.gap_pct < gap_low
            else "GAP_FLAT" if row.gap_pct <= gap_mid
            else "GAP_MOD_UP" if row.gap_pct <= gap_high
            else "GAP_WIDE_UP"
        )
        clv_val = float(row.clv) if np.isfinite(row.clv) else 0.5
        clv_b = "CLV_WEAK" if clv_val < clv_weak else ("CLV_MID" if clv_val < clv_strong else "CLV_STRONG")
        bo_b = "BO_UP" if row.conf_close > row.or_high else ("BD_DOWN" if row.conf_close < row.or_low else "INSIDE_OR")
        state = f"{gap_b}|{clv_b}|{bo_b}"

        s_info = states_map.get(state, {})
        action = s_info.get("recommended_action", "SKIP")
        w_active = float(s_info.get("active_weight", 1.0))
        actions_used.append(action)
        weights_used.append(w_active)

        post_start = conf_idx + 1
        if action == "BUY_ALL":
            r_act = _exit_with_stop(float(row.conf_close), float(row.day_close), opens, lows, post_start, stop_mult=stop_mult)
        elif action == "DIP_REC":
            d_open = float(row.day_open)
            l_early = float(row.low_early)
            if l_early < d_open and post_start < len(highs):
                trig = l_early + dip_recovery_pct * (d_open - l_early)
                fills = np.where(highs[post_start:] >= trig)[0]
                if len(fills) > 0:
                    f_idx = post_start + int(fills[0])
                    fill_px = max(trig, float(opens[f_idx])) if (np.isfinite(opens[f_idx]) and opens[f_idx] > trig) else trig
                    r_act = _exit_with_stop(fill_px, float(row.day_close), opens, lows, f_idx, stop_mult=stop_mult)
                else:
                    r_act = 0.0
            else:
                r_act = 0.0
        elif action == "STAGGER":
            leg1 = _exit_with_stop(float(row.conf_close), float(row.day_close), opens, lows, post_start, stop_mult=stop_mult)
            h_early = float(row.high_early)
            leg2 = 0.0
            if post_start < len(highs):
                bo_hits = np.where(highs[post_start:] > h_early)[0]
                if len(bo_hits) > 0:
                    b_idx = post_start + int(bo_hits[0])
                    bo_px = max(h_early, float(opens[b_idx])) if (np.isfinite(opens[b_idx]) and opens[b_idx] > h_early) else h_early
                    leg2 = _exit_with_stop(bo_px, float(row.day_close), opens, lows, b_idx, stop_mult=stop_mult)
            r_act = 0.5 * leg1 + 0.5 * leg2
        else:
            r_act = _sim_skip_custom(
                float(row.day_open), float(row.day_close), float(row.conf_close),
                float(row.high_early), hms, opens, highs, lows, conf_idx, stop_mult=stop_mult,
            )

        ret_adaptive.append(r_act)

    sessions["action"] = actions_used
    sessions["weight"] = weights_used
    sessions["ret_open_all"] = ret_open_all
    sessions["ret_adaptive"] = ret_adaptive
    sessions["diff_pct"] = sessions["ret_adaptive"] - sessions["ret_open_all"]

    print("\n=== OVERALL COMPARISON (CUMULATIVE % SUM ACROSS DAYS) ===")
    comp = pd.DataFrame({
        "BUY_ALL_AT_OPEN (09:15)": {
            "cum_%": round(float(sessions["ret_open_all"].sum()), 2),
            "avg_day_%": round(float(sessions["ret_open_all"].mean()), 4),
            "max_dd_%": round(float((sessions["ret_open_all"].cumsum() - sessions["ret_open_all"].cumsum().cummax()).min()), 2),
        },
        "ADAPTIVE_POLICY": {
            "cum_%": round(float(sessions["ret_adaptive"].sum()), 2),
            "avg_day_%": round(float(sessions["ret_adaptive"].mean()), 4),
            "max_dd_%": round(float((sessions["ret_adaptive"].cumsum() - sessions["ret_adaptive"].cumsum().cummax()).min()), 2),
        },
    }).T
    print(comp.to_string())

    print("\n=== BREAKDOWN BY ACTION BUCKET ===")
    by_act = sessions.groupby("action").agg(
        days=("trade_date", "count"),
        avg_weight=("weight", "mean"),
        open_cum_pct=("ret_open_all", "sum"),
        adap_cum_pct=("ret_adaptive", "sum"),
        diff_cum_pct=("diff_pct", "sum"),
        adap_avg_pct=("ret_adaptive", "mean"),
    ).round(3)
    print(by_act.to_string())


def suggest_action_from_snapshot(
    model_data: dict,
    prev_close: float,
    day_open: float,
    px_0930: float,
    px_0933: float,
    or_high: float | None = None,
    or_low: float | None = None,
) -> dict:
    """Classify (prev_close, day_open, 09:30, 09:33) using the learned model and return action + levels."""
    cfg = model_data.get("config", {})
    states_map = model_data.get("states", {})

    gap_low = float(cfg.get("gap_low", -0.5))
    gap_mid = float(cfg.get("gap_mid", 0.5))
    gap_high = float(cfg.get("gap_high", 1.0))
    clv_weak = float(cfg.get("clv_weak", 0.35))
    clv_strong = float(cfg.get("clv_strong", 0.65))
    dip_rec_pct = float(cfg.get("dip_recovery_pct", 0.35))
    stop_mult = float(cfg.get("stop_loss_mult", STOP_MULT))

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
    action = s_info.get("recommended_action", "SKIP")
    weights = s_info.get("weights", {"BUY_ALL": 0.0, "DIP_REC": 0.0, "STAGGER": 0.0, "SKIP": 1.0})
    active_w = s_info.get("active_weight", weights.get(action, 0.0))

    early_low = min(eff_or_low, px_0933)
    early_high = max(eff_or_high, px_0933)
    dip_trigger_px = (
        early_low + dip_rec_pct * (day_open - early_low)
        if early_low < day_open
        else None
    )

    return {
        "state": state,
        "gap_pct": round(gap_pct, 3),
        "clv": round(clv, 3),
        "or_low": round(eff_or_low, 2),
        "or_high": round(eff_or_high, 2),
        "recommended_action": action,
        "active_weight": active_w,
        "weights": weights,
        "early_high_strength_px": round(early_high, 2),
        "dip_recovery_trigger_px": round(dip_trigger_px, 2) if dip_trigger_px is not None else None,
        "stop_from_0933_px": round(px_0933 * stop_mult, 2),
        "abort_from_open_px": round(day_open * stop_mult, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Entry model pipeline with --train and --suggest modes.")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--train",
        action="store_true",
        help="Run walk-forward training, save learned file, print weights, and run comparison.",
    )
    mode_group.add_argument(
        "--suggest",
        nargs=4,
        type=float,
        metavar=("PREV_CLOSE", "DAY_OPEN", "PX_0930", "PX_0933"),
        help="Suggest action from learned file using: PREV_CLOSE DAY_OPEN PX_0930 PX_0933",
    )

    parser.add_argument("--parquet", default=DEFAULT_PARQUET_PATH, help="Path to 3-min OHLC parquet file")
    parser.add_argument("--learned-file", default=DEFAULT_LEARNED_FILE, help="Path to learned JSON model file")
    parser.add_argument("--or-high", type=float, default=None, help="Optional opening range high for --suggest")
    parser.add_argument("--or-low", type=float, default=None, help="Optional opening range low for --suggest")
    args = parser.parse_args()

    if args.train:
        model_data = train_and_save_model(
            parquet_path=args.parquet,
            learned_file_path=args.learned_file,
        )
        print_weights_from_file(learned_file_path=args.learned_file, model_data=model_data)
        run_comparison(model_data=model_data, parquet_path=args.parquet)
    else:
        model_data = load_learned_model(learned_file_path=args.learned_file)
        prev_c, d_open, p_0930, p_0933 = args.suggest
        rec = suggest_action_from_snapshot(
            model_data=model_data,
            prev_close=prev_c,
            day_open=d_open,
            px_0930=p_0930,
            px_0933=p_0933,
            or_high=args.or_high,
            or_low=args.or_low,
        )
        print("\n=== MORNING ACTION SUGGESTION (FROM LEARNED FILE) ===")
        for k, v in rec.items():
            print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
