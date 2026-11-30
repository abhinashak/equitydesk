"""Morning entry model trained only on information available by 09:33.

Daily stock data is used for stock opening-gap features and for simulating the
eventual outcomes of the four entry actions. Historical NIFTY 3-minute data
supplies the 09:15-09:33 market feature. Sector context is built from daily peer
OHLC in the project's DuckDB database when available.

Training only touches the tickers you ask for: they are picked out of the trades
CSV (and, if that file has no daily OHLC columns, out of the DuckDB
`ticker_prices` table). The result is one model file, model/morning_entry.pt.

Actions (internal name -> section shown to the trader):
    BUY_ALL -> BUY_NOW          DIP_REC -> WAIT_FOR_DIPBUY
    STAGGER -> STAGGER          SKIP    -> SKIP_FORDAY

Examples:
    python algo/morning_entry_model.py --train --tickers TITAN,ETERNAL,APOLLOTYRE \
      --csv input/fasta_all_trades_science_2024.csv \
      --nifty-3m data/candle/nifty50-historical-data/parquet/NIFTY50_03min.parquet

    # SYMBOL,PREV_CLOSE,OPEN,PX_0930,PX_0933[,SECTOR_GAP_PCT,SECTOR_PREV_PCT[,OR_HIGH,OR_LOW]]
    python algo/morning_entry_model.py --suggest --nifty-early-pct 0.24 \
      --ticker TITAN,3400,3412,3425,3431,0.35,0.18 \
      --ticker ETERNAL,250,251,252.5,253,NA,NA

    # train, then suggest, in one go (tickers to train on are taken from --ticker)
    python algo/morning_entry_model.py --train --suggest --ticker TITAN,3400,3412,3425,3431

Important limitation: stock-specific 09:30/09:33 historical prices are not
available. Therefore stock intraday CLV / breakout are deliberately NOT model
features. They remain usable as live execution safeguards only.
"""
from __future__ import annotations

import argparse
import json
import pickle
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

import duckdb
import numpy as np
import pandas as pd

DEFAULT_TRADES_CSV = "input/fasta_all_trades_science_2024.csv"
DEFAULT_MODEL_PATH = "model/morning_entry.pt"
DEFAULT_NIFTY_3M = "data/candle/nifty50-historical-data/parquet/NIFTY50_03min.parquet"
STOP_LOSS_PCT = -2.0
STOP_MULT = 1.0 + STOP_LOSS_PCT / 100.0
FEATURE_VERSION = 3
ACTIONS = ("BUY_ALL", "DIP_REC", "STAGGER", "SKIP")
SECTIONS = ("BUY_NOW", "STAGGER", "WAIT_FOR_DIPBUY", "SKIP_FORDAY")
SECTION_BY_ACTION = {
    "BUY_ALL": "BUY_NOW",
    "STAGGER": "STAGGER",
    "DIP_REC": "WAIT_FOR_DIPBUY",
    "SKIP": "SKIP_FORDAY",
}
MAX_GAP_DAYS = 5  # a bigger calendar gap between daily rows means prev_close is not the prior session

# Column-name aliases (case-insensitive) accepted in the trades CSV.
_ALIASES = {
    "date": ("date", "trade_date", "day", "datetime", "timestamp"),
    "open": ("open", "day_open"),
    "high": ("high", "day_max", "day_high", "max"),
    "low": ("low", "day_low", "day_min", "min"),
    "close": ("close", "day_close"),
    "ticker": ("ticker", "symbol", "yahoo symbol", "yahoo_symbol"),
    "nse_symbol": ("nse_symbol", "nse symbol"),
}


@dataclass(frozen=True)
class DailyModelConfig:
    gap_low: float = -0.5
    gap_mid: float = 0.5
    gap_high: float = 1.0
    dip_recovery_pct: float = 0.35
    stop_loss_mult: float = STOP_MULT
    min_samples: int = 8
    max_chase_from_open_pct: float = 1.5
    nifty_flat_band_pct: float = 0.15
    sector_flat_band_pct: float = 0.15
    min_sector_peers: int = 3


# --------------------------------------------------------------------------- helpers
def bare_symbol(value: str) -> str:
    s = str(value).strip().upper()
    return s.removesuffix(".NS").removesuffix(".BO")


def parse_tickers(text: str | Iterable[str]) -> list[str]:
    """'TITAN, eternal.NS;APOLLOTYRE' -> ['TITAN', 'ETERNAL', 'APOLLOTYRE'] (ordered, de-duplicated)."""
    if not isinstance(text, str):
        text = ",".join(text)
    raw = text.replace("\n", ",").replace(";", ",").replace(" ", ",")
    return list(dict.fromkeys(bare_symbol(t) for t in raw.split(",") if t.strip()))


def _lit(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _q(col: str) -> str:
    return '"' + col.replace('"', '""') + '"'


def _bare_sql(col: str) -> str:
    return rf"regexp_replace(UPPER(TRIM(CAST({_q(col)} AS VARCHAR))), '\.(NS|BO)$', '')"


# --------------------------------------------------------------------------- data loading
def _resolve_columns(cols: Iterable[str]) -> dict[str, str]:
    lower = {c.lower().strip(): c for c in cols}
    found = {}
    for key, names in _ALIASES.items():
        hit = next((lower[n] for n in names if n in lower), None)
        if hit:
            found[key] = hit
    return found


def _finalize_daily(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (sym, day), prev_close from the prior row; drop rows with no real prior session."""
    if df.empty:
        return df.assign(prev_close=pd.Series(dtype=float))
    d = df.copy()
    d["trade_date"] = pd.to_datetime(d["trade_date"], errors="coerce").dt.normalize()
    d = d.dropna(subset=["trade_date"])
    d = (d.sort_values(["sym", "trade_date"])
         .drop_duplicates(["sym", "trade_date"], keep="last")
         .reset_index(drop=True))
    d["prev_close"] = d.groupby("sym")["day_close"].shift(1)
    gap = (d["trade_date"] - d.groupby("sym")["trade_date"].shift(1)).dt.days
    stale = gap > MAX_GAP_DAYS
    if stale.any():
        print(f"warning: dropped {int(stale.sum())} rows whose previous daily row is more than "
              f"{MAX_GAP_DAYS} days earlier (sparse data makes the opening gap unreliable)")
    d = d[~stale.fillna(False)]
    return d.dropna(subset=["prev_close", "day_open", "day_max", "day_low", "day_close"]).copy()


def _load_daily_from_csv(path: Path, syms: list[str]) -> pd.DataFrame | None:
    """Daily OHLC rows for `syms` from the trades CSV, or None if the file has no OHLC columns."""
    con = duckdb.connect(":memory:")
    try:
        src = f"read_csv_auto({_lit(str(path))}, header=TRUE)"
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()]
        m = _resolve_columns(cols)
        if not all(k in m for k in ("date", "open", "high", "low", "close")):
            return None
        sym_parts = [f"NULLIF({_bare_sql(m[k])},'')" for k in ("nse_symbol", "ticker") if k in m]
        if not sym_parts:
            raise ValueError("Trades CSV needs a ticker / symbol / nse_symbol column.")
        in_list = ",".join(_lit(s) for s in syms)
        sql = f"""
          SELECT * FROM (
            SELECT COALESCE({",".join(sym_parts)}) AS sym,
                   CAST(TRY_CAST({_q(m['date'])} AS TIMESTAMP) AS DATE) AS trade_date,
                   CAST({_q(m['open'])} AS DOUBLE)  AS day_open,
                   CAST({_q(m['high'])} AS DOUBLE)  AS day_max,
                   CAST({_q(m['low'])} AS DOUBLE)   AS day_low,
                   CAST({_q(m['close'])} AS DOUBLE) AS day_close
            FROM {src}
          ) WHERE sym IN ({in_list})
        """
        return con.execute(sql).df()
    finally:
        con.close()


def _load_daily_from_db(syms: list[str], db_path: str | None = None) -> pd.DataFrame:
    """Daily OHLC from the `ticker_prices` table: the DuckDB file at db_path if given
    (e.g. trade_utils.DB_PATH), otherwise the project's utils.db_utils connection."""
    q = r"""
      SELECT * FROM (
        SELECT regexp_replace(UPPER(TRIM(COALESCE(NULLIF(nse_symbol,''), Ticker))), '\.(NS|BO)$', '') AS sym,
               CAST(Date AS DATE) AS trade_date,
               CAST(Open AS DOUBLE) AS day_open, CAST(High AS DOUBLE) AS day_max,
               CAST(Low AS DOUBLE) AS day_low,   CAST(Close AS DOUBLE) AS day_close
        FROM ticker_prices WHERE Open > 0 AND Close > 0
      ) WHERE list_contains(?, sym)
    """
    if db_path:
        con = duckdb.connect(str(Path(db_path).expanduser()))
        try:
            return con.execute(q, [syms]).df()
        finally:
            con.close()
    try:
        from utils.db_utils import db_cursor
    except Exception as exc:
        raise RuntimeError(
            "Trades CSV has no daily Date/Open/High/Low/Close columns and no database is available "
            f"(pass db_path / --db, or provide utils.db_utils): {exc}") from exc
    with db_cursor() as cur:
        return cur.execute(q, [syms]).fetchdf()


def load_daily_rows(csv_path: str, tickers: Iterable[str], prices: str = "auto",
                    db_path: str | None = None) -> pd.DataFrame:
    """Daily OHLC + prev_close for only the requested tickers.

    prices: 'csv' (OHLC columns of the trades file), 'db' (ticker_prices table),
            'auto' (csv if it has OHLC columns, otherwise db).
    """
    path = Path(csv_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Trades CSV not found: '{path}'")
    syms = parse_tickers(list(tickers))
    if not syms:
        raise ValueError("No tickers given.")
    df = None
    if prices in ("auto", "csv"):
        df = _load_daily_from_csv(path, syms)
        if df is None and prices == "csv":
            raise ValueError("Trades CSV has no Date/Open/High/Low/Close columns; use --prices db.")
    if df is None:
        print("note: trades CSV has no daily OHLC columns; reading daily prices from the database")
        df = _load_daily_from_db(syms, db_path)
    return _finalize_daily(df)


def load_nifty_0933(path: str | None) -> pd.DataFrame:
    """Return date-indexed NIFTY open-to-09:33 percentage move from 3-minute bars."""
    if not path:
        return pd.DataFrame(columns=["trade_date", "nifty_early_pct"])
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"NIFTY 3-minute Parquet not found: '{p}'")
    pq = str(p).replace("'", "''")
    con = duckdb.connect(":memory:")
    try:
        cols = {r[0].lower() for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{pq}')").fetchall()}
        if "ts" in cols:
            ts_expr = "TRY_CAST(ts AS TIMESTAMP)"
        elif "epoch" in cols:
            # The dataset's epoch is expected to be Unix seconds. Prefer ts when present.
            ts_expr = "TO_TIMESTAMP(CAST(epoch AS BIGINT))"
        else:
            raise ValueError("NIFTY 3-minute Parquet needs a 'ts' or 'epoch' column.")
        df = con.execute(f"""
          SELECT {ts_expr} AS bar_ts,
                 CAST(open AS DOUBLE) AS bar_open,
                 CAST(close AS DOUBLE) AS bar_close
          FROM read_parquet('{pq}')
          WHERE open IS NOT NULL AND close IS NOT NULL
        """).df()
    finally:
        con.close()
    df["bar_ts"] = pd.to_datetime(df["bar_ts"], errors="coerce")
    df = df.dropna(subset=["bar_ts"]).copy()
    # Keep Indian market session bars and use the first bar's open and latest
    # bar timestamped no later than 09:33. For 09:15/09:18/... files this uses
    # the 09:30 bar close as the latest completed observation by 09:33.
    df["trade_date"] = df["bar_ts"].dt.normalize()
    mins = df["bar_ts"].dt.hour * 60 + df["bar_ts"].dt.minute
    df = df[(mins >= 9 * 60 + 15) & (mins <= 9 * 60 + 33)].copy()
    if df.empty:
        return pd.DataFrame(columns=["trade_date", "nifty_early_pct"])
    rows = []
    for dt, grp in df.sort_values("bar_ts").groupby("trade_date"):
        first, last = grp.iloc[0], grp.iloc[-1]
        if first.bar_open > 0:
            rows.append({"trade_date": dt, "nifty_early_pct": (last.bar_close / first.bar_open - 1) * 100})
    return pd.DataFrame(rows)


_EMPTY_SECTOR = pd.DataFrame(columns=["trade_date", "sector_gap_pct", "sector_prev_pct", "sector_n"])


def _load_sector_daily(ticker: str, cfg: DailyModelConfig) -> pd.DataFrame:
    """Load equal-weighted sector peer gap and previous-day return from project DuckDB."""
    empty = pd.DataFrame(columns=["trade_date", "sector_gap_pct", "sector_prev_pct", "sector_n"])
    try:
        from utils.db_utils import db_cursor
    except Exception:
        return empty
    base = bare_symbol(ticker)
    variants = [base, f"{base}.NS", f"{base}.BO"]
    try:
        with db_cursor() as cur:
            meta = cur.execute(
                'SELECT industry, sector_group, macro_sector FROM tickers '
                'WHERE UPPER(TRIM(nse_symbol)) IN (?, ?, ?) '
                'OR UPPER(TRIM("Yahoo Symbol")) IN (?, ?, ?) LIMIT 1',
                [*variants, *variants],
            ).fetchone()
            if not meta:
                return empty
            # Narrowest available taxonomy level: industry -> sector_group -> macro_sector.
            chosen = next(((col, val) for col, val in zip(("industry", "sector_group", "macro_sector"), meta)
                           if val is not None and str(val).strip()), None)
            if not chosen:
                return empty
            col, value = chosen  # column name comes from the fixed tuple above, never from user input
            q = f"""
              WITH peers AS (
                SELECT UPPER(TRIM(\"Yahoo Symbol\")) ys,
                       UPPER(TRIM(nse_symbol)) ns
                FROM tickers WHERE TRIM({col}) = ?
              ), px AS (
                SELECT UPPER(TRIM(COALESCE(p.nse_symbol,p.Ticker))) sym,
                       CAST(p.Date AS DATE) dt,
                       CAST(p.Open AS DOUBLE) o, CAST(p.Close AS DOUBLE) c
                FROM ticker_prices p
                WHERE (UPPER(TRIM(p.Ticker)) IN (SELECT ys FROM peers)
                       OR UPPER(TRIM(COALESCE(p.nse_symbol,''))) IN (SELECT ns FROM peers))
                  AND p.Open > 0 AND p.Close > 0
                QUALIFY ROW_NUMBER() OVER (
                  PARTITION BY UPPER(TRIM(COALESCE(p.nse_symbol,p.Ticker))), CAST(p.Date AS DATE)
                  ORDER BY p.Date) = 1
              ), mv AS (
                SELECT sym, dt, o, c, LAG(c) OVER (PARTITION BY sym ORDER BY dt) pc,
                       LAG(c,2) OVER (PARTITION BY sym ORDER BY dt) ppc
                FROM px
              ), r AS (
                SELECT dt,
                  LEAST(GREATEST((o/pc-1)*100,-20),20) gap,
                  LEAST(GREATEST((pc/ppc-1)*100,-20),20) prev
                FROM mv WHERE pc > 0 AND ppc > 0
                  AND sym NOT IN (?, ?, ?)
              )
              SELECT dt AS trade_date, AVG(gap) sector_gap_pct,
                     AVG(prev) sector_prev_pct, COUNT(*) sector_n
              FROM r GROUP BY dt ORDER BY dt
            """
            out = cur.execute(q, [value, *variants]).fetchdf()
        out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.normalize()
        out.loc[out["sector_n"] < cfg.min_sector_peers, ["sector_gap_pct", "sector_prev_pct"]] = np.nan
        return out
    except Exception as exc:
        print(f"warning: sector context unavailable for {ticker}: {exc}")
        return empty


# --------------------------------------------------------------------------- features / simulation
def _bucket_gap(x: float, cfg: DailyModelConfig) -> str:
    if not np.isfinite(x): return "NA"
    if x < cfg.gap_low: return "DOWN"
    if x <= cfg.gap_mid: return "FLAT"
    if x <= cfg.gap_high: return "MOD_UP"
    return "WIDE_UP"


def _bucket_signed(x: float, band: float) -> str:
    if not np.isfinite(x): return "NA"
    if x < -band: return "DOWN"
    if x > band: return "UP"
    return "FLAT"


def _state_key(gap_pct, nifty, sector_gap, sector_prev, cfg: DailyModelConfig) -> str:
    def sg(v, band):
        return _bucket_signed(float(v), band) if v is not None else "NA"
    return (f"{_bucket_gap(float(gap_pct), cfg)}|N{sg(nifty, cfg.nifty_flat_band_pct)}"
            f"|SG{sg(sector_gap, cfg.sector_flat_band_pct)}|SP{sg(sector_prev, cfg.sector_flat_band_pct)}")


def build_training_features(stock_df: pd.DataFrame, nifty_df: pd.DataFrame,
                            sector_df: pd.DataFrame, cfg: DailyModelConfig) -> pd.DataFrame:
    d = stock_df.copy()
    d["trade_date"] = pd.to_datetime(d["trade_date"]).dt.normalize()
    d["stock_gap_pct"] = (d["day_open"] / d["prev_close"] - 1) * 100
    if not nifty_df.empty:
        d = d.merge(nifty_df, on="trade_date", how="left")
    else:
        d["nifty_early_pct"] = np.nan
    if not sector_df.empty:
        d = d.merge(sector_df, on="trade_date", how="left")
    else:
        d["sector_gap_pct"] = np.nan
        d["sector_prev_pct"] = np.nan
    d["state"] = (
            d["stock_gap_pct"].map(lambda x: _bucket_gap(float(x), cfg)) + "|N" +
            d["nifty_early_pct"].map(lambda x: _bucket_signed(float(x), cfg.nifty_flat_band_pct)) + "|SG" +
            d["sector_gap_pct"].map(lambda x: _bucket_signed(float(x), cfg.sector_flat_band_pct)) + "|SP" +
            d["sector_prev_pct"].map(lambda x: _bucket_signed(float(x), cfg.sector_flat_band_pct))
    )
    return d


def simulate_daily_modes(df: pd.DataFrame, cfg: DailyModelConfig) -> pd.DataFrame:
    """Daily OHLC is used for outcome labels only, never for morning state features."""
    out = df.copy().reset_index(drop=True)
    o, h, l, c = (out[k].to_numpy(dtype=float) for k in ("day_open", "day_max", "day_low", "day_close"))
    stop = o * cfg.stop_loss_mult
    exit_ba = np.where(l <= stop, stop, c)
    out["ret_BUY_ALL"] = np.where(o > 0, (exit_ba / o - 1) * 100, 0.0)
    trig = l + cfg.dip_recovery_pct * (o - l)
    triggered = (l < o) & (h >= trig) & (trig > 0)
    stop_dip = trig * cfg.stop_loss_mult
    exit_dip = np.where(l <= stop_dip, stop_dip, c)
    out["ret_DIP_REC"] = np.where(triggered, (exit_dip / trig - 1) * 100, np.nan)
    up_ext = np.where(o > 0, np.maximum(0, (h / o - 1) * 100), 0)
    out["ret_STAGGER"] = 0.5 * out["ret_BUY_ALL"] + 0.5 * np.minimum(up_ext, 1.5)
    out["ret_SKIP"] = 0.0
    return out


def compute_action_weights(avg_ba: float, avg_dr: float, avg_st: float,
                           action: str, days: int, temperature: float = 0.25) -> dict[str, float]:
    raw = [avg_ba if np.isfinite(avg_ba) else -0.5,
           avg_dr if np.isfinite(avg_dr) else -0.5,
           avg_st if np.isfinite(avg_st) else -0.5,
           0.05 if days < 12 else 0.02]
    raw[ACTIONS.index(action)] += 0.05
    a = np.asarray(raw, dtype=float)
    e = np.exp(np.clip((a - a.max()) / max(temperature, 1e-6), -20, 20))
    p = e / e.sum()
    return dict(zip(ACTIONS, np.round(p, 4).tolist()))


def build_states_table(sim: pd.DataFrame, cfg: DailyModelConfig) -> dict[str, dict[str, Any]]:
    states = {}
    for state, grp in sim.groupby("state", dropna=False):
        n = len(grp)
        ba = float(grp.ret_BUY_ALL.mean())
        dr = float(grp.ret_DIP_REC.mean()) if grp.ret_DIP_REC.notna().any() else -0.5
        st = float(grp.ret_STAGGER.mean())
        if n < cfg.min_samples:
            action = "SKIP"
        else:
            scores = {"BUY_ALL": ba, "DIP_REC": dr, "STAGGER": st}
            best = max(scores, key=scores.get)
            action = best if scores[best] > 0.01 else "SKIP"
        weights = compute_action_weights(ba, dr, st, action, n)
        states[str(state)] = {
            "days": int(n), "recommended_action": action,
            "active_weight": weights[action], "weights": weights,
            "avg_BUY_ALL_%": round(ba, 4), "avg_DIP_REC_%": round(dr, 4),
            "avg_STAGGER_%": round(st, 4),
        }
    return states


# --------------------------------------------------------------------------- model file (.pt)
def save_model(payload: dict, path: str) -> None:
    """Write the model as a .pt file (torch format; plain pickle if torch is not installed)."""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        import torch
    except ImportError:
        with open(p, "wb") as f:
            pickle.dump(payload, f)
        return
    torch.save(payload, p)


def _read_model_file(p: Path) -> dict:
    try:
        import torch
        try:
            return torch.load(p, map_location="cpu", weights_only=True)
        except TypeError:  # torch < 1.13 has no weights_only
            return torch.load(p, map_location="cpu")
        except Exception:  # not a torch archive (written by the pickle fallback)
            pass
    except ImportError:
        pass
    with open(p, "rb") as f:
        return pickle.load(f)


def load_model(model_path: str = DEFAULT_MODEL_PATH) -> dict:
    p = Path(model_path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"Model not found at '{p}'. Run --train first.")
    model = _read_model_file(p)
    if model.get("feature_version") != FEATURE_VERSION:
        raise ValueError("This is an older model artifact. Retrain with morning_entry_model.py before suggesting.")
    return model


# --------------------------------------------------------------------------- train
def train_model(tickers: Iterable[str], csv_path: str = DEFAULT_TRADES_CSV,
                model_path: str = DEFAULT_MODEL_PATH,
                cfg: DailyModelConfig = DailyModelConfig(),
                nifty_3m_path: str | None = DEFAULT_NIFTY_3M,
                prices: str = "auto", use_sector: bool = True,
                db_path: str | None = None) -> dict:
    """Train on just `tickers` and save to model_path. Returns the payload.

    use_sector=False drops the sector peer features (their buckets are always "NA").
    """
    syms = parse_tickers(list(tickers))
    full = load_daily_rows(csv_path, syms, prices, db_path)
    if full.empty:
        raise ValueError(f"No valid daily OHLC rows found for: {', '.join(syms)}")
    nifty = load_nifty_0933(nifty_3m_path) if nifty_3m_path else pd.DataFrame()
    per_ticker: dict[str, dict] = {}
    pooled = []
    for sym, raw in full.groupby("sym"):
        sector = _load_sector_daily(str(sym), cfg) if use_sector else _EMPTY_SECTOR.copy()
        sim = simulate_daily_modes(build_training_features(raw, nifty, sector, cfg), cfg)
        pooled.append(sim)
        per_ticker[str(sym)] = {
            "rows": int(len(sim)),
            "states": build_states_table(sim, cfg),
            "avg_BUY_ALL_%": round(float(sim.ret_BUY_ALL.mean()), 4),
            "avg_STAGGER_%": round(float(sim.ret_STAGGER.mean()), 4),
        }
    payload = {
        "feature_version": FEATURE_VERSION,
        "source_csv": str(Path(csv_path).expanduser()),
        "nifty_3m_path": str(Path(nifty_3m_path).expanduser()) if nifty_3m_path else None,
        "nifty_days": int(len(nifty)),
        "use_sector": bool(use_sector),
        "config": asdict(cfg),
        "feature_policy": "stock gap + NIFTY 09:15-09:33 + daily sector peer gap/previous return; "
                          "no stock intraday features",
        "trained_tickers": sorted(per_ticker),
        "missing_tickers": [s for s in syms if s not in per_ticker],
        # Fallback for tickers not in `tickers`, pooled from the trained ones.
        "default_states": build_states_table(pd.concat(pooled, ignore_index=True), cfg),
        "tickers": per_ticker,
    }
    save_model(payload, model_path)
    return payload


# --------------------------------------------------------------------------- suggest
def suggest_action(model_data: dict, prev_close: float, day_open: float,
                   px_0930: float, px_0933: float, ticker: str,
                   or_high: float | None = None, or_low: float | None = None,
                   nifty_early_pct: float | None = None,
                   sector_gap_pct: float | None = None,
                   sector_prev_pct: float | None = None) -> dict:
    cfg = model_data.get("config", {})
    conf = DailyModelConfig(**{k: v for k, v in cfg.items() if k in DailyModelConfig.__dataclass_fields__})
    key = bare_symbol(ticker)
    known = key in model_data.get("tickers", {})
    if known:
        states, resolved = model_data["tickers"][key]["states"], key
    else:
        states, resolved = model_data.get("default_states", {}), f"DEFAULT (no history for '{key}')"
    gap_pct = ((day_open / prev_close) - 1) * 100 if prev_close > 0 else np.nan
    # If training never had NIFTY / sector data for this ticker, those buckets are always "NA" in the
    # learned states; feeding a live value would match nothing and force SKIP, so ignore it.
    if not any("|NNA" not in k for k in states):
        nifty_early_pct = None
    if not any("|SGNA" not in k for k in states):
        sector_gap_pct = None
    if not any("|SPNA" not in k for k in states):
        sector_prev_pct = None
    state = _state_key(gap_pct, nifty_early_pct, sector_gap_pct, sector_prev_pct, conf)
    info = states.get(state, {})
    learned = info.get("recommended_action", "SKIP")
    weights = info.get("weights", {"BUY_ALL": 0.0, "DIP_REC": 0.0, "STAGGER": 0.0, "SKIP": 1.0})
    max_chase = conf.max_chase_from_open_pct
    move = ((px_0933 / day_open) - 1) * 100 if day_open > 0 else 0.0
    overextended = move > max_chase
    if overextended and learned in ("BUY_ALL", "STAGGER"):
        effective, note = "SKIP", f"Overextended (+{move:.2f}% > {max_chase:.2f}%): avoid chasing spike."
    elif learned == "SKIP":
        effective = "SKIP"
        note = ("Never seen this market/sector state in training; skip this entry." if not info
                else "Insufficient / unattractive historical state; skip this entry.")
    else:
        effective, note = learned, "Within normal extension bounds."
    eff_hi = or_high if or_high is not None else max(day_open, px_0930)
    eff_lo = or_low if or_low is not None else min(day_open, px_0930)
    early_low, early_high = min(eff_lo, px_0933), max(eff_hi, px_0933)
    dip_trigger = (early_low + conf.dip_recovery_pct * (day_open - early_low)
                   if early_low < day_open and px_0933 <= eff_hi else None)
    if effective == "DIP_REC":
        note = ("No dip below the open yet: wait for a pullback, then buy on the recovery."
                if dip_trigger is None else
                f"Wait for the dip to recover up to {dip_trigger:.2f}, then buy.")
    return {
        "ticker": key, "model": resolved, "state": state, "samples": info.get("days", 0),
        "learned_action": learned, "effective_action": effective,
        "section": SECTION_BY_ACTION[effective],
        "active_weight": weights.get(effective, info.get("active_weight", 0.0)),
        "weights": weights, "stock_gap_pct": round(float(gap_pct), 3) if np.isfinite(gap_pct) else None,
        "nifty_early_pct": nifty_early_pct, "sector_gap_pct": sector_gap_pct,
        "sector_prev_pct": sector_prev_pct, "move_from_open_pct": round(move, 3),
        "overextended": overextended, "or_low": round(eff_lo, 2), "or_high": round(eff_hi, 2),
        "early_high_strength_px": round(early_high, 2),
        "dip_recovery_trigger_px": round(dip_trigger, 2) if dip_trigger is not None else None,
        "stop_from_0933_px": round(px_0933 * conf.stop_loss_mult, 2),
        "stop_from_or_low_px": round(eff_lo * 0.995, 2),
        "abort_from_open_px": round(day_open * conf.stop_loss_mult, 2), "note": note,
    }


def _opt(token: str | None) -> float | None:
    if token is None or str(token).strip().upper() in ("", "NA", "NAN", "NONE", "-"):
        return None
    return float(token)


def parse_quote_spec(spec: str) -> dict:
    """'SYM,PREV,OPEN,P0930,P0933[,SECTOR_GAP,SECTOR_PREV[,OR_HIGH,OR_LOW]]' -> kwargs for suggest_action."""
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) < 5 or len(parts) > 9:
        raise ValueError(f"--ticker needs SYM,PREV_CLOSE,OPEN,PX_0930,PX_0933[,SECTOR_GAP,SECTOR_PREV[,OR_HIGH,OR_LOW]]; got '{spec}'")
    parts += [None] * (9 - len(parts))
    sym, prev, opn, p930, p933, sg, sp, orh, orl = parts
    return dict(ticker=sym, prev_close=float(prev), day_open=float(opn), px_0930=float(p930),
                px_0933=float(p933), sector_gap_pct=_opt(sg), sector_prev_pct=_opt(sp),
                or_high=_opt(orh), or_low=_opt(orl))


def suggest_many(model: dict, quotes: list[dict], nifty_early_pct: float | None = None) -> list[dict]:
    return [suggest_action(model, nifty_early_pct=nifty_early_pct, **q) for q in quotes]


# --------------------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description="Train / suggest with the 09:33 morning entry model")
    ap.add_argument("--train", action="store_true", help="train on --tickers (or the tickers given via --ticker)")
    ap.add_argument("--suggest", action="store_true", help="suggest an action for every --ticker quote")
    ap.add_argument("--tickers", default=None, help="comma-separated symbols to train on")
    ap.add_argument("--ticker", action="append", default=[], metavar="SPEC",
                    help="repeatable: SYM,PREV_CLOSE,OPEN,PX_0930,PX_0933[,SECTOR_GAP_PCT,SECTOR_PREV_PCT[,OR_HIGH,OR_LOW]]; "
                         "use NA for a missing value")
    ap.add_argument("--csv", default=DEFAULT_TRADES_CSV, help="trades CSV the tickers are picked from")
    ap.add_argument("--model", default=DEFAULT_MODEL_PATH)
    ap.add_argument("--prices", choices=("auto", "csv", "db"), default="auto",
                    help="where daily OHLC comes from (auto = CSV if it has OHLC columns, else database)")
    ap.add_argument("--db", default=None, help="DuckDB file with a ticker_prices table (used when the CSV has no OHLC)")
    ap.add_argument("--no-sector", action="store_true", help="train without sector peer features")
    ap.add_argument("--nifty-3m", default=DEFAULT_NIFTY_3M,
                    help="NIFTY 3-minute Parquet; use empty string to disable NIFTY context")
    ap.add_argument("--nifty-early-pct", type=float, default=None,
                    help="Live NIFTY move from 09:15 open to latest completed bar by 09:33, in percent")
    ap.add_argument("--json", action="store_true", help="print full JSON instead of the 4-section summary")
    args = ap.parse_args()
    if not (args.train or args.suggest):
        ap.error("choose --train and/or --suggest")
    try:
        quotes = [parse_quote_spec(s) for s in args.ticker]
    except ValueError as exc:
        ap.error(str(exc))
    if args.suggest and not quotes:
        ap.error("--suggest needs at least one --ticker SYM,PREV_CLOSE,OPEN,PX_0930,PX_0933[,...]")

    if args.train:
        train_syms = parse_tickers(args.tickers) if args.tickers else parse_tickers([q["ticker"] for q in quotes])
        if not train_syms:
            ap.error("--train needs --tickers SYM1,SYM2,... (or --ticker quotes)")
        result = train_model(train_syms, args.csv, args.model, nifty_3m_path=args.nifty_3m or None,
                             prices=args.prices, use_sector=not args.no_sector, db_path=args.db)
        print(f"Saved: {args.model}")
        print(f"Trained: {', '.join(result['trained_tickers'])} | NIFTY 3m days: {result['nifty_days']}")
        if result["missing_tickers"]:
            print(f"warning: no daily rows for {', '.join(result['missing_tickers'])}")

    if args.suggest:
        model = load_model(args.model)
        results = suggest_many(model, quotes, args.nifty_early_pct)
        if args.json:
            print(json.dumps(results, indent=2))
            return
        for section in SECTIONS:
            rows = [r for r in results if r["section"] == section]
            print(f"\n== {section} ({len(rows)}) ==")
            for r in rows:
                extra = ""
                if section == "WAIT_FOR_DIPBUY":
                    extra = f" | buy near {r['dip_recovery_trigger_px'] or 'n/a (no dip yet)'}"
                elif section == "BUY_NOW":
                    extra = f" | stop {r['stop_from_0933_px']}"
                elif section == "STAGGER":
                    extra = f" | add above {r['early_high_strength_px']} | stop {r['stop_from_0933_px']}"
                print(f"  {r['ticker']:<12} n={r['samples']:<4} conviction={r['active_weight']:.2f}{extra} | {r['note']}")


if __name__ == "__main__":
    main()