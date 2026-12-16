"""
Swing Trading — portfolio management panel (Streamlit component).

Mirrors the "PORTFOLIO MANAGEMENT" sheet of Swing_Trading.xlsx:

    TARGET PORTFOLIO            weights per sleeve (editable)
    PAST PERFORMANCE            year x sleeve table, PUT, CALL, COMBO, BENCHMARK
    RECOMMENDED PORTFOLIO       locked recommendation snapshot (date, initial vs current value) + manual REBALANCE NOW
    RECOMMENDED PORTFOLIO HOLDINGS  recommended qty per symbol and the difference vs. Kite holdings
    HOLDINGS vs TARGET          filled qty / value per sleeve from st.session_state.all_holdings (Kite),
                                plus manually entered PUT and CALL positions
    ORDERS SUMMARY / DETAIL     from algo/fastai/momentum.py (portfolio_rebalances / portfolio_orders)
    PUT  -10%                   display slot only (NIFTY spot x 65 qty); not backtested
    CALL +3.5%                  per-trade planner; signal dates from momentum.py's portfolio_orders.csv are passed to the
                                call_trades('d1,d2,...') DuckDB macro (call_trades.sql)

Integrate in app.py:

    from ui.components.swing_trading import render as render_swing_trading
    render_swing_trading()

Where the numbers come from (same commands as you run by hand, PYTHONPATH=<project root>):

    METALIETF / NIFTYBEES / SILVERBEES / GOLDBEES / MODEFENCE
        python algo/fastai/benchmark.py <SYMBOL>           -> yearly_performance.csv  (Strategy_pct)
    BENCHMARK
        the NIFTY_pct column of the NIFTYBEES run above (NIFTYBEES buy & hold)
    MOMENTUM 40
        python algo/fastai/momentum.py "^NSEI" --p_caps smallcap250 midcap150 nifty50 --p_top_n 40
               --p_sel_mode ensemble --p_ens_turnover 0.60 --p_mom_days 50 --p_mom_wt value
                                                         -> portfolio_yearly.csv, portfolio_orders.csv,
                                                            portfolio_rebalances.csv
Results are cached in <project root>/.swing_cache so the page opens instantly;
use "Run backtests" to refresh them.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st

# st.dataframe / data_editor / button: `use_container_width` was replaced by width="stretch" in new Streamlit
try:
    _STRETCH = ({"width": "stretch"} if tuple(int(x) for x in st.__version__.split(".")[:2]) >= (1, 50)
                else {"use_container_width": True})
except Exception:
    _STRETCH = {"use_container_width": True}

# ----------------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[2]       # ui/components/<this file> -> project root
CACHE = ROOT / ".swing_cache"
STATE_FILE = CACHE / "state.json"
SNAPSHOT_FILE = CACHE / "recommended_snapshot.json"

START_YEAR = 2019            # first year shown in PAST PERFORMANCE
HIDE_BEFORE = 2024           # years before this are collapsed by default (rows 5-9 are hidden in the xlsx)
PUT_RETURN = -100.0          # put is bought as insurance: premium is assumed lost every year
NIFTY_SYMBOL = "^NSEI"       # nse_symbol of the index in benchmark_prices
CALL_HOLD_DAYS = 22          # trading days a call trade is held (hard-coded in the SQL view as well)


@dataclass(frozen=True)
class Sleeve:
    key: str
    label: str
    script: str                    # benchmark.py | momentum.py
    args: tuple
    weight: float                  # default target weight %
    proxy: str | None = None       # sleeve whose return is used for years before this one has data


MOMENTUM_ARGS = ("^NSEI", "--p_caps", "smallcap250", "midcap150", "nifty50",
                 "--p_top_n", "40", "--p_sel_mode", "ensemble", "--p_ens_turnover", "0.60",
                 "--p_mom_days", "50", "--p_mom_wt", "value")

SLEEVES = [
    Sleeve("METALIETF", "METALIETF",   "benchmark.py", ("METALIETF",), 5.0, proxy="NIFTYBEES"),
    Sleeve("NIFTYBEES", "NIFTYBEES",   "benchmark.py", ("NIFTYBEES",), 20.0),
    Sleeve("MOMENTUM",  "MOMENTUM 40", "momentum.py",  MOMENTUM_ARGS, 33.0),
    Sleeve("SILVERBEES", "SILVERBEES", "benchmark.py", ("SILVERBEES",), 12.0, proxy="GOLDBEES"),
    Sleeve("GOLDBEES",  "GOLDBEES",    "benchmark.py", ("GOLDBEES",), 17.0),
    Sleeve("MODEFENCE", "MODEFENCE",   "benchmark.py", ("MODEFENCE",), 13.0, proxy="NIFTYBEES"),
]
SLEEVE_BY_KEY = {s.key: s for s in SLEEVES}

DEFAULT_STATE = {
    "sw_capital": 4_000_000.0,
    "sw_put_w": 1.0,
    "sw_call_w": 2.0,
    "sw_lot": 65,
    "sw_otm": 3.5,
    "sw_prem": 0.4,
    "sw_call_notional": 0.0,          # 0 -> use portfolio value
    "sw_put_otm": 10.0,
    "sw_t1": True,                    # count T+1 (just bought, not yet settled) quantity as filled
    # Zerodha tradingsymbols that make up each sleeve.  MOMENTUM 40 = every other holding.
    "sw_sym_METALIETF": "METALIETF",
    "sw_sym_NIFTYBEES": "NIFTYBEES",
    "sw_sym_SILVERBEES": "SILVERBEES",
    "sw_sym_GOLDBEES": "GOLDBEES, SBIGOLD, SGBSEP28VI-GB",
    "sw_sym_MODEFENCE": "MODEFENCE",
    **{f"sw_w_{s.key}": s.weight for s in SLEEVES},
    # option positions typed in by hand (HOLDINGS vs TARGET)
    "sw_put_pos": [],
    "sw_call_pos": [],
}

# DuckDB table macro  call_trades(dates_csv)  (same text as call_trades.sql).  The EXIT signal dates are read in
# Python from the file written by algo/fastai/momentum.py and passed in as a comma-separated string, so the
# database never touches a CSV (no cwd problem).  Created automatically; you can also run call_trades.sql by hand.
CALL_TRADES_MACRO_SQL = """
CREATE OR REPLACE MACRO call_trades(dates_csv) AS TABLE
    WITH n AS (
        SELECT
            "date" AS entry_date,
            close  AS entry_close,
            LEAD("date", 22) OVER (PARTITION BY nse_symbol ORDER BY "date") AS exit_date,
            LEAD(close, 22)  OVER (PARTITION BY nse_symbol ORDER BY "date") AS exit_close
        FROM benchmark_prices
        WHERE nse_symbol = 'NIFTYBEES'
    ),
    ix AS (
        SELECT "date" AS d, close AS nifty_close
        FROM benchmark_prices
        WHERE nse_symbol = '^NSEI'
    ),
    e AS (
        SELECT DISTINCT CAST(TRIM(x) AS DATE) AS signal_date
        FROM (SELECT UNNEST(STRING_SPLIT(dates_csv, ',')) AS x)
        WHERE TRIM(x) <> ''
    )
    SELECT n.entry_date, n.entry_close, ix.nifty_close, n.exit_date, n.exit_close
    FROM n
    INNER JOIN e  ON n.entry_date = e.signal_date
    LEFT  JOIN ix ON ix.d = n.entry_date
    ORDER BY n.entry_date;
"""
SIGNALS_FROM = "2018-01-01"


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def inr(x, d: int = 0, sign: bool = False) -> str:
    """Rs with Indian digit grouping (12,34,567)."""
    if x is None or pd.isna(x):
        return "—"
    s = f"{abs(float(x)):.{d}f}"
    ip, _, fp = s.partition(".")
    if len(ip) > 3:
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", ip[:-3])
        ip = head + "," + ip[-3:]
    pre = "-" if x < 0 else ("+" if sign and x > 0 else "")
    return f"{pre}₹{ip}" + (f".{fp}" if fp else "")


def pct(x, d: int = 2) -> str:
    return "" if x is None or pd.isna(x) else f"{x:,.{d}f}"


def sign_cls(x) -> str:
    if x is None or pd.isna(x):
        return ""
    return "sw-pos" if x > 0 else "sw-neg" if x < 0 else ""


def _style_map(styler, fn, subset):
    """Styler.map (pandas >= 2.1) with fallback to applymap."""
    return (styler.map if hasattr(styler, "map") else styler.applymap)(fn, subset=subset)


def calc(expr) -> float:
    """Evaluate a plain arithmetic cell such as '102360+368121+223526' (Excel-style). Bad input -> 0."""
    t = str(expr if expr is not None else "").replace(",", "").replace("₹", "").strip().lstrip("=")
    if not t:
        return 0.0
    if not re.fullmatch(r"[\d\s.+\-*/()]+", t) or "**" in t or "//" in t:
        return 0.0
    try:
        return float(eval(t, {"__builtins__": {}}, {}))      # whitelisted characters only
    except Exception:
        return 0.0


# ----------------------------------------------------------------------------
# state & snapshot persistence (kept in .swing_cache/)
# ----------------------------------------------------------------------------
def _init_state():
    saved = {}
    if STATE_FILE.exists():
        try:
            saved = json.loads(STATE_FILE.read_text())
        except Exception:
            saved = {}
    for k, v in DEFAULT_STATE.items():
        st.session_state.setdefault(k, saved.get(k, v))


def _save_state():
    try:
        CACHE.mkdir(exist_ok=True)
        data = {k: st.session_state[k] for k in DEFAULT_STATE if k in st.session_state}
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def _load_snapshot() -> dict | None:
    if not SNAPSHOT_FILE.exists():
        return None
    try:
        return json.loads(SNAPSHOT_FILE.read_text())
    except Exception:
        return None


def _save_snapshot(snap: dict) -> None:
    CACHE.mkdir(exist_ok=True)
    tmp = SNAPSHOT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, indent=2))
    os.replace(tmp, SNAPSHOT_FILE)


# ----------------------------------------------------------------------------
# database
# ----------------------------------------------------------------------------
def _query(sql: str) -> pd.DataFrame:
    from utils.db_utils import get_connection
    con = get_connection()
    try:
        cur = con.cursor()
        try:
            cur.execute(sql)
            rows, cols = cur.fetchall(), [d[0] for d in cur.description]
        finally:
            cur.close()
    finally:
        con.close()
    return pd.DataFrame(rows, columns=cols)


def _exec(sql: str) -> None:
    from utils.db_utils import get_connection
    con = get_connection()
    try:
        cur = con.cursor()
        try:
            cur.execute(sql)
        finally:
            cur.close()
    finally:
        con.close()


def _orders_file() -> Path | None:
    """portfolio_orders.csv written by algo/fastai/momentum.py (project root), else the cached copy."""
    for f in (ROOT / "outputs/portfolio_orders.csv", CACHE / "momentum_orders.csv"):
        if f.exists():
            return f
    return None


def signal_dates(orders: pd.DataFrame) -> pd.DatetimeIndex:
    """Dates of momentum EXIT / SELL orders (a call is bought on each of them)."""
    o = orders.copy()
    o.columns = [str(c).lower() for c in o.columns]
    o["date"] = pd.to_datetime(o["date"]).dt.normalize()
    m = (o.event.astype(str).str.upper() == "EXIT") & (o.side.astype(str).str.upper() == "SELL") \
        & (o["date"] >= pd.Timestamp(SIGNALS_FROM))
    return pd.DatetimeIndex(o.loc[m, "date"].unique()).sort_values()


@st.cache_data(ttl=300, show_spinner=False)
def _load_call_trades(path: str, mtime: float) -> pd.DataFrame:
    """mtime is only part of the cache key, so a fresh momentum run is picked up at once."""
    sig = signal_dates(pd.read_csv(path))
    if len(sig) == 0:
        return pd.DataFrame(columns=["entry_date", "entry_close", "nifty_close", "exit_date", "exit_close"])
    try:
        _exec(CALL_TRADES_MACRO_SQL)                     # CREATE OR REPLACE MACRO (cheap, keeps it current)
    except Exception:
        pass                                             # read-only DB: use the macro that is already there
    dates_csv = ",".join(sig.strftime("%Y-%m-%d"))
    out = _query(f"SELECT * FROM call_trades('{dates_csv}')")
    out["entry_date"] = pd.to_datetime(out.entry_date).dt.normalize()
    return out


def _call_trades_raw() -> pd.DataFrame:
    f = _orders_file()
    if f is None:
        raise FileNotFoundError("portfolio_orders.csv not found — run the MOMENTUM 40 backtest")
    return _load_call_trades(str(f), f.stat().st_mtime)


@st.cache_data(ttl=300, show_spinner=False)
def _nifty_spot():
    d = _query(f"""SELECT "date" AS d, close AS c FROM benchmark_prices
                   WHERE nse_symbol = '{NIFTY_SYMBOL}' ORDER BY "date" DESC LIMIT 1""")
    return (pd.Timestamp(d.d.iloc[0]), float(d.c.iloc[0])) if len(d) else (None, None)


@st.cache_data(ttl=300, show_spinner=False)
def _last_close(symbol: str):
    """Latest close in benchmark_prices (price for an ETF that is not held yet), else None."""
    if not re.fullmatch(r"[A-Z0-9&\-^]+", symbol):
        return None
    d = _query(f"""SELECT close AS c FROM benchmark_prices
                   WHERE nse_symbol = '{symbol}' ORDER BY "date" DESC LIMIT 1""")
    return float(d.c.iloc[0]) if len(d) else None


def _strike(spot: float, otm: float) -> float:
    """NIFTY strike `otm` % away from spot (negative = below), rounded to 50."""
    return round(spot * (1 + otm / 100) / 50) * 50


# ----------------------------------------------------------------------------
# backtest runners (same commands you run by hand)
# ----------------------------------------------------------------------------
def _run_script(script: str, args: tuple, cwd) -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.run([sys.executable, str(ROOT / "algo/fastai/" / script), *args],
                       cwd=str(cwd), env=env, capture_output=True, text=True, timeout=3 * 3600)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout)[-1500:])


def run_sleeve(s: Sleeve) -> None:
    """Run the script exactly like by hand (cwd = project root: utils/db_utils.py resolves sqls/all.sql
    relative to the working directory) and cache the yearly table."""
    CACHE.mkdir(exist_ok=True)
    out = ROOT / ("outputs/yearly_performance.csv" if s.script == "benchmark.py" else "portfolio_yearly.csv")
    out.unlink(missing_ok=True)                  # never pick up a stale file from an earlier run
    _run_script(s.script, s.args, ROOT)
    if not out.exists():
        raise RuntimeError(f"{s.script} finished but did not write {out.name}")
    yr = pd.read_csv(out)
    if s.script == "momentum.py":
        for src, dst in (("outputs/portfolio_orders.csv", "outputs/momentum_orders.csv"),
                         ("outputs/portfolio_rebalances.csv", "outputs/momentum_rebalances.csv")):
            shutil.copy(ROOT / src, CACHE / dst)     # also kept in the root, where momentum.py wrote them
    yr.to_csv(CACHE / f"{s.key}.csv", index=False)
    if s.key == "NIFTYBEES":                         # BENCHMARK = NIFTYBEES buy & hold
        yr[["Year", "NIFTY_pct"]].to_csv(CACHE / "BENCHMARK.csv", index=False)


def _yearly(key: str, col: str) -> pd.Series:
    f = CACHE / f"{key}.csv"
    if not f.exists():
        return pd.Series(dtype=float)
    d = pd.read_csv(f)
    return d.set_index("Year")[col].astype(float)


def _last_run() -> datetime | None:
    fs = [CACHE / f"{s.key}.csv" for s in SLEEVES]
    if not all(f.exists() for f in fs):
        return None
    return datetime.fromtimestamp(min(f.stat().st_mtime for f in fs))


# ----------------------------------------------------------------------------
# calculations
# ----------------------------------------------------------------------------
def plan_calls(raw: pd.DataFrame, notional: float, lot: int, otm: float, prem: float) -> pd.DataFrame:
    """One row per call trade: what to buy (strike / lots / premium) and, once closed, how it ended."""
    df = raw.copy()
    for c in ("entry_date", "exit_date"):
        df[c] = pd.to_datetime(df[c])
    for c in ("entry_close", "nifty_close", "exit_close"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["status"] = np.where(df.exit_close.isna(), "OPEN", "CLOSED")

    df["strike"] = (df.nifty_close * (1 + otm / 100) / 50).round() * 50
    df["lots"] = (notional / (df.nifty_close * lot)).round().clip(lower=1)
    df["qty"] = df.lots * lot
    df["prem_unit"] = df.nifty_close * prem / 100               # model premium = prem % of the underlying
    df["prem_rs"] = df.qty * df.prem_unit

    df["chg_pct"] = (df.exit_close / df.entry_close - 1) * 100
    df["gross_pct"] = np.where(df.chg_pct < otm, 0.0, df.chg_pct - otm)
    df["net_pct"] = np.where(df.chg_pct < otm, -prem, df.chg_pct - otm - prem)
    df.loc[df.chg_pct.isna(), ["gross_pct", "net_pct"]] = np.nan
    df["net_rs"] = df.net_pct / 100 * notional

    est = np.busday_offset(df.entry_date.values.astype("datetime64[D]"), CALL_HOLD_DAYS, roll="forward")
    df["expiry_est"] = df.exit_date.isna()
    df["expiry"] = df.exit_date.fillna(pd.Series(pd.to_datetime(est), index=df.index))
    return df


def call_yearly(df: pd.DataFrame, otm: float) -> pd.DataFrame:
    """Same output as the `call_entries` view."""
    c = df[df.status == "CLOSED"]
    if c.empty:
        return pd.DataFrame()
    c = c.assign(trade_year=c.entry_date.dt.year, itm=c.chg_pct >= otm)
    g = c.groupby("trade_year").agg(total_signals=("net_pct", "size"), itm_trades=("itm", "sum"),
                                    avg_gross_profit_pct=("gross_pct", "mean"),
                                    total_net_pnl_pct=("net_pct", "sum"),
                                    avg_net_pnl_pct=("net_pct", "mean")).round(2)
    return g


def _norm_sym(x) -> str:
    """Zerodha symbols: ignore case and series suffixes (SGBSEP28VI-GB == SGBSEP28VI)."""
    t = re.sub(r"^(NSE|BSE):|\.(NS|BO)$", "", str(x).strip().upper())
    return re.sub(r"-(GB|BE|BL|N\d+)$", "", t)


def sleeve_symbol_map() -> dict:
    """normalised symbol -> sleeve key, from the (editable) symbol lists."""
    m = {}
    for sl in SLEEVES:
        if sl.key == "MOMENTUM":
            continue
        for x in str(st.session_state.get(f"sw_sym_{sl.key}", "")).replace(";", ",").split(","):
            if x.strip():
                m[_norm_sym(x)] = sl.key
    return m


def holdings_by_sleeve(all_holdings: dict, include_t1: bool, excluded: set) -> pd.DataFrame:
    """Flatten session `all_holdings` ({account: [kite holding, ...]}) and tag each symbol with its sleeve.
    Anything not listed under another sleeve belongs to MOMENTUM 40."""
    sym_map = sleeve_symbol_map()
    rows = []
    for acc, hs in all_holdings.items():
        for h in hs:
            sym = str(h.get("tradingsymbol", "")).strip()
            if not sym or sym.upper() in excluded:
                continue
            qty = (h.get("quantity", 0) or 0) + ((h.get("t1_quantity", 0) or 0) if include_t1 else 0)
            if qty <= 0:
                continue
            rows.append(dict(sleeve=sym_map.get(_norm_sym(sym), "MOMENTUM"), symbol=sym, account=acc, qty=qty,
                             price=h.get("last_price") or h.get("close_price") or 0.0,
                             avg_cost=h.get("average_price", 0.0) or 0.0))
    if not rows:
        return pd.DataFrame(columns=["sleeve", "symbol", "qty", "price", "value", "avg_cost"])
    d = pd.DataFrame(rows)
    d["cost"] = d.qty * d.avg_cost
    accs = list(all_holdings.keys())
    g = d.groupby(["sleeve", "symbol"], sort=False).agg(qty=("qty", "sum"), price=("price", "max"),
                                                        cost=("cost", "sum")).reset_index()
    per_acc = d.pivot_table(index=["sleeve", "symbol"], columns="account", values="qty", aggfunc="sum",
                            fill_value=0).reset_index()
    g = g.merge(per_acc, on=["sleeve", "symbol"], how="left")
    g["value"] = g.qty * g.price
    g["avg_cost"] = np.where(g.qty > 0, g.cost / g.qty, 0.0)
    cols = ["sleeve", "symbol"] + [a for a in accs if a in g.columns] + ["qty", "price", "value", "avg_cost"]
    return g[cols]


def build_perf(weights: dict, put_w: float, call_series: pd.Series):
    """-> (DataFrame indexed by year, set of (year, key) cells filled from a proxy sleeve)."""
    raw = {s.key: _yearly(s.key, "Strategy_pct") for s in SLEEVES}
    bench = _yearly("BENCHMARK", "NIFTY_pct")
    years = set(bench.index) | set(call_series.index)
    for v in raw.values():
        years |= set(v.index)
    years = sorted(y for y in years if y >= START_YEAR)

    rows, proxied = [], set()
    for y in years:
        r = {}
        for s in SLEEVES:
            v = raw[s.key].get(y, np.nan)
            if pd.isna(v) and s.proxy:
                v = raw[s.proxy].get(y, np.nan)
                if not pd.isna(v):
                    proxied.add((y, s.key))
            r[s.key] = v
        r["PUT"] = PUT_RETURN
        r["CALL"] = call_series.get(y, np.nan)
        # COMBO exactly as in the sheet: sum(weight_i * return_i / 100) + CALL (added as portfolio %)
        r["COMBO"] = (sum(weights[s.key] * (0 if pd.isna(r[s.key]) else r[s.key]) / 100 for s in SLEEVES)
                      + put_w * PUT_RETURN / 100
                      + (0 if pd.isna(r["CALL"]) else r["CALL"]))
        r["BENCHMARK"] = bench.get(y, np.nan)
        rows.append(r)
    return pd.DataFrame(rows, index=years), proxied


def model_portfolio(orders: pd.DataFrame):
    """Open positions of the momentum model = all BUY qty - all SELL qty in the orders log.
    -> (DataFrame[qty, price] indexed by symbol, model cash, date of the last order)."""
    o = orders.copy()
    o.columns = [str(c).lower() for c in o.columns]
    col = next((c for c in ("symbol", "nse_symbol", "tradingsymbol", "ticker") if c in o.columns), None)
    if col is None:
        raise ValueError(f"no symbol column in the orders file (columns: {', '.join(o.columns)})")
    o["date"] = pd.to_datetime(o["date"])
    o = o.sort_values("date", kind="stable")
    side = o.side.astype(str).str.upper()
    o["signed"] = o.qty * np.where(side == "BUY", 1, np.where(side == "SELL", -1, 0))
    o["sym"] = o[col].map(_norm_sym)
    g = o.groupby("sym").agg(qty=("signed", "sum"), price=("price", "last"))
    cash = float(o.cash_after.iloc[-1]) if "cash_after" in o.columns and len(o) else 0.0
    return g[g.qty > 1e-6], max(cash, 0.0), o["date"].max()


def _action(diff: float) -> str:
    return "BUY" if diff > 0 else "SELL" if diff < 0 else "HOLD"


def recommended_holdings(det: pd.DataFrame, model, cash: float, weights: dict, capital: float,
                         etf_close) -> pd.DataFrame:
    """One row per symbol: recommended qty / value / % vs. what Kite holds.
    model = None (no orders file) leaves MOMENTUM 40 out, so its stocks are not shown as SELL."""
    det = det.assign(key=det.symbol.map(_norm_sym))
    rows = []

    def add(sleeve, symbol, price, kite_qty, kite_val, rec_qty, rec_val):
        diff_qty = rec_qty - kite_qty
        diff_val = rec_val - kite_val
        kite_pct = (kite_val / capital * 100.0) if capital > 0 else 0.0
        rec_pct = (rec_val / capital * 100.0) if capital > 0 else 0.0
        rows.append({
            "Sleeve": sleeve,
            "Symbol": symbol,
            "Price": price,
            "Kite qty": kite_qty,
            "Recommended qty": rec_qty,
            "Diff qty": diff_qty,
            "Action": _action(diff_val if pd.isna(diff_qty) else diff_qty),
            "Kite ₹": kite_val,
            "Recommended ₹": rec_val,
            "Diff ₹": diff_val,
            "Kite %": kite_pct,
            "Recommended %": rec_pct,
        })

    for sl in SLEEVES:
        d = det[det.sleeve == sl.key]
        target = capital * weights[sl.key] / 100
        if sl.key != "MOMENTUM":
            names = [x.strip().upper() for x in
                     str(st.session_state.get(f"sw_sym_{sl.key}", "")).replace(";", ",").split(",") if x.strip()]
            prim = names[0] if names else sl.key
            mine = d[d.key == _norm_sym(prim)]
            qty, value = float(mine.qty.sum()), float(d.value.sum())    # value includes the other symbols
            price = float(mine.price.max()) if len(mine) else etf_close(_norm_sym(prim))
            if price and price > 0:
                # never sell more of the first symbol than is actually held
                rec_qty = qty + max(float(np.trunc((target - value) / price)), -qty)
            else:
                price, rec_qty = np.nan, np.nan
            others = sorted(set(d.symbol[d.key != _norm_sym(prim)]))
            label = prim + (f" (+ {', '.join(others)})" if others else "")
            add(sl.label, label, price, qty, value, rec_qty, target)
            continue
        if model is None:
            continue
        held = d.groupby("key").agg(qty=("qty", "sum"), value=("value", "sum"), price=("price", "max"))
        price = model.price.astype(float).copy()
        live = held.price[held.price > 0]
        price.update(live)                                              # Kite price wins over the log price
        model_val = model.qty * price
        total = model_val.sum() + cash                                  # keeps the model's cash share in cash
        for sym in sorted(set(model.index) | set(held.index)):
            px = float(price[sym]) if sym in price.index else float(held.price[sym])
            rec_val = target * model_val.get(sym, 0.0) / total if total > 0 else 0.0
            add(sl.label, sym, px,
                float(held.qty.get(sym, 0)), float(held.value.get(sym, 0.0)),
                float(np.floor(rec_val / px)) if px > 0 else 0.0, rec_val)
    return pd.DataFrame(rows)


def _recommended(weights):
    _section("RECOMMENDED PORTFOLIO HOLDINGS  (vs existing Kite holdings)")
    capital = float(st.session_state.sw_capital)
    det = _kite_holdings()
    loaded = det is not None
    if not loaded:
        st.info("Kite holdings not loaded, so only the recommendation is shown. "
                "Go to Setup and click 'Fetch Holdings' to see the difference.")
        det = pd.DataFrame(columns=["sleeve", "symbol", "qty", "price", "value", "avg_cost"])

    model, cash, as_of = None, 0.0, None
    f = _orders_file()
    if f is None:
        st.warning("MOMENTUM 40 is left out: portfolio_orders.csv not found. Run its backtest.")
    else:
        try:
            model, cash, as_of = model_portfolio(pd.read_csv(f))
        except Exception as e:
            st.warning(f"MOMENTUM 40 is left out: could not read {f.name} ({e})")

    def etf_close(sym):
        try:
            return _last_close(sym)
        except Exception:
            return None

    reco = recommended_holdings(det, model, cash, weights, capital, etf_close)

    if model is not None:
        st.caption(f"Momentum basket: {len(model)} stocks, rebuilt from orders up to {as_of:%d %b %Y}.")
        f_sum = CACHE / "momentum_rebalances.csv"
        if f_sum.exists():
            r = pd.read_csv(f_sum, parse_dates=["date"]).sort_values("date", kind="stable")
            if "n_positions" in r.columns and len(r) and int(r.n_positions.iloc[-1]) != len(model):
                st.warning(f"The rebalance log says {int(r.n_positions.iloc[-1])} positions but the orders add up "
                           f"to {len(model)}. Check the momentum list before trading on it.")

    if loaded:
        m = st.columns(3)
        m[0].metric("To buy", inr(reco["Diff ₹"].clip(lower=0).sum()))
        m[1].metric("To sell", inr(-reco["Diff ₹"].clip(upper=0).sum()))
        m[2].metric("Symbols to change", int((reco.Action != "HOLD").sum()))
        view = reco
    else:
        view = reco[["Sleeve", "Symbol", "Price", "Recommended qty", "Recommended ₹", "Recommended %"]]

    sty = view.style
    if loaded:
        sty = _style_map(sty, lambda v: "color:#16a34a;font-weight:600" if v == "BUY"
        else "color:#ef4444;font-weight:600" if v == "SELL" else "", ["Action"])
    num = st.column_config.NumberColumn
    st.dataframe(sty, hide_index=True, **_STRETCH, column_config={
        "Price": num(format="%.2f"),
        **{c: num(format="%d") for c in ("Kite qty", "Recommended qty", "Diff qty")},
        **{c: num(format="%.0f") for c in ("Kite ₹", "Recommended ₹", "Diff ₹")},
        **{c: num(format="%.2f%%") for c in ("Kite %", "Recommended %")},
    })
    st.caption("Diff = recommended − Kite. Momentum stocks you hold that are not in the basket show as SELL. "
               "Stocks you do not hold are priced at their last price in the orders log, so check the live price.")


def _build_snapshot(weights: dict, capital: float, det: pd.DataFrame | None) -> dict:
    """Compute and freeze a recommended portfolio snapshot at the current timestamp."""
    if det is None:
        det = pd.DataFrame(columns=["sleeve", "symbol", "qty", "price", "value", "avg_cost"])

    model, cash, as_of = None, 0.0, None
    f = _orders_file()
    if f is not None:
        try:
            model, cash, as_of = model_portfolio(pd.read_csv(f))
        except Exception:
            pass

    def etf_close(sym):
        try:
            return _last_close(sym)
        except Exception:
            return None

    reco = recommended_holdings(det, model, cash, weights, capital, etf_close)

    # Calculate unallocated momentum cash component if model is present
    mom_cash_alloc = 0.0
    if model is not None:
        held = det[det.sleeve == "MOMENTUM"].assign(key=lambda x: x.symbol.map(_norm_sym)).groupby("key").agg(price=("price", "max"))
        px_series = model.price.astype(float).copy()
        px_series.update(held.price[held.price > 0])
        total_model = float((model.qty * px_series).sum() + cash)
        if total_model > 0:
            mom_cash_alloc = (capital * weights["MOMENTUM"] / 100.0) * (cash / total_model)

    items = []
    for r in reco.itertuples():
        qty = float(r._5) if pd.notna(r._5) else 0.0       # Recommended qty
        px = float(r.Price) if pd.notna(r.Price) else 0.0
        if qty <= 0:
            continue
        # Extract base symbol (strip " (+ ...)" suffix if present)
        raw_sym = str(r.Symbol).split(" (")[0].strip()
        items.append({
            "sleeve": r.Sleeve,
            "symbol": r.Symbol,
            "norm_sym": _norm_sym(raw_sym),
            "rec_qty": qty,
            "rec_price": px,
            "init_value": qty * px,
        })

    return {
        "rebalanced_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "signal_as_of": f"{as_of:%Y-%m-%d}" if as_of is not None else None,
        "capital": capital,
        "weights": weights,
        "cash_value": round(mom_cash_alloc, 2),
        "items": items,
    }


def _live_price_map(det: pd.DataFrame | None) -> dict[str, float]:
    """Map normalised symbol -> latest price from Kite holdings."""
    if det is None or det.empty:
        return {}
    g = det.assign(key=det.symbol.map(_norm_sym)).groupby("key")["price"].max()
    return {k: float(v) for k, v in g.items() if pd.notna(v) and v > 0}


# ----------------------------------------------------------------------------
# rendering helpers
# ----------------------------------------------------------------------------
_CSS = """
<style>
.eet-sub {color:#6b7280; font-size:0.9rem; margin:-0.4rem 0 0.8rem 0;}
.eet-card {border:1px solid rgba(128,128,128,.25); border-radius:10px; padding:.6rem .9rem; margin-bottom:.6rem;}
.sw-sec {color:#2563eb; font-weight:700; font-size:1.02rem; letter-spacing:.02em; margin:1.3rem 0 .35rem 0;
         border-bottom:1px solid rgba(128,128,128,.25); padding-bottom:.2rem;}
.sw-wrap {overflow-x:auto;}
.sw-tbl {border-collapse:collapse; width:100%; font-size:.86rem; font-variant-numeric:tabular-nums;}
.sw-tbl th, .sw-tbl td {border:1px solid rgba(128,128,128,.35); padding:.26rem .55rem; text-align:right; white-space:nowrap;}
.sw-tbl th:first-child, .sw-tbl td:first-child {text-align:left; font-weight:600;}
.sw-h {background:#93c47d; color:#111; font-weight:700;}
.sw-w {background:#ffff00; color:#111; font-weight:600;}
.sw-put {background:#f4cccc; color:#111;}
.sw-call {background:#d9ead3; color:#111;}
.sw-combo {background:#ffff00; color:#111; font-weight:700;}
.sw-proxy {background:rgba(128,128,128,.30);}
.sw-pos {color:#16a34a;}
.sw-neg {color:#ef4444;}
.sw-put .sw-pos, .sw-call .sw-pos, .sw-combo .sw-pos, td.sw-put.sw-pos, td.sw-call.sw-pos, td.sw-combo.sw-pos {color:#15803d;}
td.sw-put.sw-neg, td.sw-call.sw-neg, td.sw-combo.sw-neg {color:#b91c1c;}
.sw-avg td {font-weight:700; border-top:2px solid rgba(128,128,128,.6);}
.sw-buy {border-left:4px solid #16a34a;}
.sw-big {font-size:1.05rem; font-weight:700;}
.sw-muted {color:#6b7280; font-size:.85rem;}
</style>
"""


def _section(title: str):
    st.markdown(f'<div class="sw-sec">{title}</div>', unsafe_allow_html=True)


def _html_table(header: list[tuple[str, str]], rows: list[list[tuple[str, str]]],
                extra_row_cls: dict | None = None) -> str:
    h = "".join(f'<th class="{c}">{t}</th>' for t, c in header)
    body = ""
    for i, r in enumerate(rows):
        cls = (extra_row_cls or {}).get(i, "")
        body += f'<tr class="{cls}">' + "".join(f'<td class="{c}">{t}</td>' for t, c in r) + "</tr>"
    return f'<div class="sw-wrap"><table class="sw-tbl"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table></div>'


def _perf_html(perf: pd.DataFrame, proxied: set, weights: dict, put_w: float, call_w: float,
               show_all: bool) -> str:
    cols = [s.key for s in SLEEVES] + ["PUT", "CALL", "COMBO", "BENCHMARK"]
    head_cls = {**{s.key: "sw-h" for s in SLEEVES}, "PUT": "sw-put", "CALL": "sw-call", "COMBO": "sw-combo",
                "BENCHMARK": ""}
    labels = {**{s.key: s.label for s in SLEEVES}, "PUT": "PUT -10%", "CALL": "CALL +3.5%",
              "COMBO": "COMBO", "BENCHMARK": "BENCHMARK"}
    header = [("YEAR", "")] + [(labels[c], head_cls[c]) for c in cols]

    rows = []
    # weight row (yellow in the sheet)
    wrow = [("WEIGHT %", "sw-w")]
    for c in cols:
        if c in weights:
            wrow.append((f"{weights[c]:g}", "sw-w"))
        elif c == "PUT":
            wrow.append((f"{put_w:g}", "sw-w"))
        elif c == "CALL":
            wrow.append((f"{call_w:g}", "sw-w"))
        elif c == "COMBO":
            wrow.append((f"{sum(weights.values()):g}", "sw-w"))
        else:
            wrow.append(("", "sw-w"))
    rows.append(wrow)

    this_year = date.today().year
    shown = perf if show_all else perf[perf.index >= HIDE_BEFORE]
    for y, r in shown.iterrows():
        line = [(f"{y} YTD" if y == this_year else str(y), "")]
        for c in cols:
            v = r[c]
            cls = [{"PUT": "sw-put", "CALL": "sw-call", "COMBO": "sw-combo"}.get(c, ""), sign_cls(v)]
            if (y, c) in proxied:
                cls.append("sw-proxy")
            line.append((pct(v), " ".join(x for x in cls if x)))
        rows.append(line)

    avg = perf.mean(numeric_only=True)
    rows.append([("AVG (all yrs)", "")] + [
        (pct(avg[c]), " ".join(x for x in [{"PUT": "sw-put", "CALL": "sw-call", "COMBO": "sw-combo"}.get(c, ""),
                                           sign_cls(avg[c])] if x)) for c in cols])
    return _html_table(header, rows, {len(rows) - 1: "sw-avg"})


# ----------------------------------------------------------------------------
# page sections
# ----------------------------------------------------------------------------
def _controls():
    c1, _ = st.columns([2, 6])
    c1.number_input("Portfolio value (₹)", min_value=0.0, step=100_000.0, format="%.0f", key="sw_capital")


def _performance_header():
    """PAST PERFORMANCE title with the backtest controls on its right.  Runs before the CALL series and the
    table are computed, so both already see the fresh results."""
    title, right = st.columns([5, 3])
    with title:
        _section("PAST PERFORMANCE")
    with right:
        st.write("")
        pick_col, btn_col = st.columns(2)
        with pick_col:
            with getattr(st, "popover", st.expander)("Backtests to run"):
                picked = st.multiselect("Sleeves", [s.label for s in SLEEVES],
                                        default=[s.label for s in SLEEVES], key="sw_run_pick")
        go = btn_col.button("⟳ Run backtests", **_STRETCH,
                            help="Runs algo/fastai/benchmark.py / momentum.py and caches the yearly results. "
                                 "Momentum can take a while.")
        last = st.empty()
    if go:
        todo = [s for s in SLEEVES if s.label in picked]
        errs = []
        with st.status("Running backtests…", expanded=True) as stt:
            for s in todo:
                stt.write(f"▶ {s.label}  ({s.script} {' '.join(s.args[:1])} …)")
                try:
                    run_sleeve(s)
                    stt.write(f"✓ {s.label}")
                except Exception as e:                       # keep going; show what failed
                    errs.append(s.label)
                    stt.write(f"✗ {s.label}: {e}")
            stt.update(label="Done" if not errs else f"Finished with errors: {', '.join(errs)}",
                       state="complete" if not errs else "error")
        st.cache_data.clear()
    lr = _last_run()
    last.caption(f"Last full run: {lr:%Y-%m-%d %H:%M}" if lr else "No backtest results cached yet.")


def _target_portfolio() -> tuple[dict, float, float]:
    _section("TARGET PORTFOLIO")
    cols = st.columns(len(SLEEVES) + 3)
    for col, s in zip(cols, SLEEVES):
        col.number_input(f"{s.label} %", 0.0, 100.0, step=1.0, key=f"sw_w_{s.key}")
    cols[len(SLEEVES)].number_input("PUT -10% %", 0.0, 100.0, step=0.5, key="sw_put_w")
    cols[len(SLEEVES) + 1].number_input("CALL +3.5% %", 0.0, 100.0, step=0.5, key="sw_call_w")
    weights = {s.key: float(st.session_state[f"sw_w_{s.key}"]) for s in SLEEVES}
    tot = sum(weights.values())
    cols[len(SLEEVES) + 2].metric("Sleeves total", f"{tot:g} %")
    if abs(tot - 100) > 1e-6:
        st.warning(f"Sleeve weights add up to {tot:g} %, not 100 %.")
    return weights, float(st.session_state.sw_put_w), float(st.session_state.sw_call_w)


def _past_performance(weights, put_w, call_w, call_series):
    if not (CACHE / "NIFTYBEES.csv").exists():
        st.info("No cached results yet — press **Run backtests**.")
        return
    perf, proxied = build_perf(weights, put_w, call_series)
    show_all = st.checkbox(f"Show years before {HIDE_BEFORE} (hidden in the Excel sheet)", value=False,
                           key="sw_show_all")
    st.markdown(_perf_html(perf, proxied, weights, put_w, call_w, show_all), unsafe_allow_html=True)
    st.caption("Grey cell = no data for that year, proxy used (METALIETF & MODEFENCE → NIFTYBEES, "
               "SILVERBEES → GOLDBEES). PUT = premium lost each year. "
               "COMBO = Σ weight × return + CALL; CALL is added in portfolio % points as in your sheet. "
               "BENCHMARK = NIFTYBEES buy & hold.")


def _kite_holdings():
    """Kite holdings tagged by sleeve, or None when they have not been fetched."""
    ah = st.session_state.get("all_holdings")
    if not ah:
        return None
    excluded = {x.upper() for x in (getattr(st.session_state, "excluded_symbols", None) or set())}
    return holdings_by_sleeve(ah, bool(st.session_state.sw_t1), excluded)


def _recommended_snapshot(weights: dict):
    """Recommended Portfolio tracker: shows recommendation date, initial vs current value,
    and lets the user manually kick off REBALANCE NOW."""
    title_col, btn_col = st.columns([6, 2])
    with title_col:
        _section("RECOMMENDED PORTFOLIO  (model snapshot & live value)")
    with btn_col:
        st.write("")
        rebalance_clicked = st.button(
            "⚖️ REBALANCE NOW",
            type="primary",
            **_STRETCH,
            help="Locks the current target weights, portfolio capital, and latest momentum basket as the active recommendation.",
        )

    capital = float(st.session_state.sw_capital)
    det = _kite_holdings()
    snap = _load_snapshot()

    if rebalance_clicked or snap is None:
        snap = _build_snapshot(weights, capital, det)
        _save_snapshot(snap)
        if rebalance_clicked:
            st.toast(f"Portfolio rebalanced as of {snap['rebalanced_at']}", icon="✅")

    items = snap.get("items", [])
    cash_val = float(snap.get("cash_value", 0.0))
    if not items and cash_val == 0:
        st.info("No positions in the recommended snapshot yet. Ensure backtests are run and click **REBALANCE NOW**.")
        return

    live_prices = _live_price_map(det)
    rows = []
    for it in items:
        nsym = it["norm_sym"]
        qty = float(it["rec_qty"])
        rec_px = float(it["rec_price"])
        init_v = qty * rec_px

        # Price resolution: Live Kite LTP -> benchmark_prices latest close -> locked recommendation price
        cur_px = live_prices.get(nsym)
        if not cur_px or cur_px <= 0:
            try:
                cur_px = _last_close(nsym)
            except Exception:
                cur_px = None
        if not cur_px or cur_px <= 0:
            cur_px = rec_px

        cur_v = qty * cur_px
        pnl_rs = cur_v - init_v
        pnl_pct = ((cur_px / rec_px - 1.0) * 100.0) if rec_px > 0 else 0.0

        rows.append({
            "Sleeve": it["sleeve"],
            "Symbol": it["symbol"],
            "Qty": qty,
            "Rec Price": rec_px,
            "Current Price": cur_px,
            "Initial ₹": init_v,
            "Current ₹": cur_v,
            "P&L ₹": pnl_rs,
            "P&L %": pnl_pct,
        })

    df = pd.DataFrame(rows)
    init_total = (df["Initial ₹"].sum() if not df.empty else 0.0) + cash_val
    curr_total = (df["Current ₹"].sum() if not df.empty else 0.0) + cash_val
    total_pnl = curr_total - init_total
    total_pnl_pct = ((curr_total / init_total - 1.0) * 100.0) if init_total > 0 else 0.0

    m = st.columns(4)
    m[0].metric(
        "Recommendation Date",
        snap.get("rebalanced_at", "—"),
        delta=f"Signals: {snap['signal_as_of']}" if snap.get("signal_as_of") else None,
        delta_color="off",
    )
    m[1].metric("Initial Recommended Value", inr(init_total))
    m[2].metric(
        "Current Portfolio Value",
        inr(curr_total),
        delta=f"{inr(total_pnl, sign=True)} ({total_pnl_pct:+.2f}%)",
    )
    m[3].metric(
        "Positions / Model Cash",
        f"{len(df)} holdings",
        delta=f"Cash: {inr(cash_val)}" if cash_val > 0 else "Fully invested",
        delta_color="off",
    )

    if not df.empty:
        with st.expander("Recommended Portfolio Holdings Breakdown", expanded=False):
            colour = lambda v: ("" if pd.isna(v) else "color:#16a34a;font-weight:600" if v > 0
            else "color:#ef4444;font-weight:600" if v < 0 else "")
            sty = _style_map(df.style, colour, ["P&L ₹", "P&L %"])
            num = st.column_config.NumberColumn
            st.dataframe(sty, hide_index=True, **_STRETCH, column_config={
                "Qty": num(format="%d"),
                "Rec Price": num(format="%.2f"),
                "Current Price": num(format="%.2f"),
                "Initial ₹": num(format="%.0f"),
                "Current ₹": num(format="%.0f"),
                "P&L ₹": num(format="%.0f"),
                "P&L %": num(format="%.2f%%"),
            })
            st.caption("Current Value prices locked quantities using live Kite LTP where available, "
                       "falling back to the latest close in benchmark_prices.")


def _recommended(weights):
    _section("RECOMMENDED PORTFOLIO HOLDINGS  (vs existing Kite holdings)")
    capital = float(st.session_state.sw_capital)
    det = _kite_holdings()
    loaded = det is not None
    if not loaded:
        st.info("Kite holdings not loaded, so only the recommendation is shown. "
                "Go to Setup and click 'Fetch Holdings' to see the difference.")
        det = pd.DataFrame(columns=["sleeve", "symbol", "qty", "price", "value", "avg_cost"])

    model, cash, as_of = None, 0.0, None
    f = _orders_file()
    if f is None:
        st.warning("MOMENTUM 40 is left out: portfolio_orders.csv not found. Run its backtest.")
    else:
        try:
            model, cash, as_of = model_portfolio(pd.read_csv(f))
        except Exception as e:
            st.warning(f"MOMENTUM 40 is left out: could not read {f.name} ({e})")

    def etf_close(sym):
        try:
            return _last_close(sym)
        except Exception:
            return None

    reco = recommended_holdings(det, model, cash, weights, capital, etf_close)

    if model is not None:
        st.caption(f"Momentum basket: {len(model)} stocks, rebuilt from orders up to {as_of:%d %b %Y}.")
        f_sum = CACHE / "momentum_rebalances.csv"
        if f_sum.exists():
            r = pd.read_csv(f_sum, parse_dates=["date"]).sort_values("date", kind="stable")
            if "n_positions" in r.columns and len(r) and int(r.n_positions.iloc[-1]) != len(model):
                st.warning(f"The rebalance log says {int(r.n_positions.iloc[-1])} positions but the orders add up "
                           f"to {len(model)}. Check the momentum list before trading on it.")

    if loaded:
        m = st.columns(3)
        m[0].metric("To buy", inr(reco["Diff ₹"].clip(lower=0).sum()))
        m[1].metric("To sell", inr(-reco["Diff ₹"].clip(upper=0).sum()))
        m[2].metric("Symbols to change", int((reco.Action != "HOLD").sum()))
        view = reco
    else:
        view = reco[["Sleeve", "Symbol", "Price", "Recommended qty", "Recommended ₹"]]

    sty = view.style
    if loaded:
        sty = _style_map(sty, lambda v: "color:#16a34a;font-weight:600" if v == "BUY"
        else "color:#ef4444;font-weight:600" if v == "SELL" else "", ["Action"])
    num = st.column_config.NumberColumn
    st.dataframe(sty, hide_index=True, **_STRETCH, column_config={
        "Price": num(format="%.2f"),
        **{c: num(format="%d") for c in ("Kite qty", "Recommended qty", "Diff qty")},
        **{c: num(format="%.0f") for c in ("Kite ₹", "Recommended ₹", "Diff ₹")},
    })
    st.caption("Diff = recommended − Kite. Momentum stocks you hold that are not in the basket show as SELL. "
               "Stocks you do not hold are priced at their last price in the orders log, so check the live price.")


OPTION_COLS = ["Strike", "Expiry", "Qty", "Premium/unit"]


def _option_positions(kind: str, suffix: str) -> pd.DataFrame:
    """Hand-edited option positions; saved in state.json."""
    state_key, base_key, ed_key = f"sw_{kind.lower()}_pos", f"sw_{kind.lower()}_base", f"sw_{kind.lower()}_editor"
    # rebuild the editor's base only when the widget is new (first load / return to the page)
    if ed_key not in st.session_state or base_key not in st.session_state:
        base = pd.DataFrame(st.session_state[state_key], columns=OPTION_COLS)
        base = base.astype({"Strike": float, "Qty": float, "Premium/unit": float})
        base["Expiry"] = base.Expiry.fillna("").astype(str)
        st.session_state[base_key] = base
    num = st.column_config.NumberColumn
    st.markdown(f"**{kind} positions**")
    ed = st.data_editor(st.session_state[base_key], num_rows="dynamic", hide_index=True, key=ed_key, **_STRETCH,
                        column_config={
                            "Strike": num(f"Strike {suffix}", min_value=0.0, step=50.0, format="%.0f"),
                            "Expiry": st.column_config.TextColumn("Expiry", help="e.g. 2026-12-29"),
                            "Qty": num("Qty", min_value=0.0, step=1.0, format="%d"),
                            "Premium/unit": num("Premium/unit ₹", min_value=0.0, step=0.05, format="%.2f"),
                        })
    st.session_state[state_key] = ed.astype(object).where(ed.notna(), None).to_dict("records")
    return ed


def _holdings_fill(weights, put_w, call_w):
    _section("HOLDINGS vs TARGET  (filled quantity from Kite)")
    capital = float(st.session_state.sw_capital)
    top = st.container()                        # summary sits above the editors but includes their totals

    options = []
    for col, (kind, suffix, label, w) in zip(st.columns(2), (("PUT", "PE", "PUT -10%", put_w),
                                                             ("CALL", "CE", "CALL +3.5%", call_w))):
        with col:
            ed = _option_positions(kind, suffix)
        paid = float((pd.to_numeric(ed.Qty, errors="coerce") * pd.to_numeric(ed["Premium/unit"], errors="coerce")).sum())
        held = " · ".join(f"{r.Strike:,.0f} {suffix} × {r.Qty:,.0f}" for r in ed.itertuples()
                          if pd.notna(r.Strike) and pd.notna(r.Qty)) or "— none —"
        target = capital * w / 100
        options.append({"Sleeve": label, "Holding": held, "Value ₹": paid, "Target ₹": target,
                        "Filled %": (paid / target * 100) if target else np.nan, "Remaining ₹": target - paid,
                        "Qty to buy": np.nan})

    with top:
        _sleeve_fill(weights, options, capital)


def _sleeve_fill(weights, options, capital):
    det = _kite_holdings()
    if det is None:
        st.info("Holdings not loaded. Go to Setup and click 'Fetch Holdings'.")
        return

    with st.expander("Symbols per sleeve (comma-separated — add more as needed)"):
        cols = st.columns(len([x for x in SLEEVES if x.key != "MOMENTUM"]))
        for col, sl in zip(cols, [x for x in SLEEVES if x.key != "MOMENTUM"]):
            col.text_input(sl.label, key=f"sw_sym_{sl.key}")
        st.caption("MOMENTUM 40 = every other holding in the account(s) (minus the excluded symbols).")
        st.checkbox("Count T+1 quantity (bought, not yet settled) as filled", key="sw_t1")

    if det.empty:
        st.warning("No holdings with quantity found.")
        return

    rows = []
    for sl in SLEEVES:
        d = det[det.sleeve == sl.key]
        value = float(d.value.sum())
        target = capital * weights[sl.key] / 100
        row = {"Sleeve": sl.label, "Holding": "", "Value ₹": value, "Target ₹": target,
               "Filled %": (value / target * 100) if target else np.nan, "Remaining ₹": target - value,
               "Qty to buy": np.nan}
        if sl.key == "MOMENTUM":
            row["Holding"] = f"{len(d)} stocks"
        else:
            row["Holding"] = " · ".join(f"{r.symbol} {r.qty:,.0f}" for r in d.itertuples()) or "— none —"
            prim = str(st.session_state.get(f"sw_sym_{sl.key}", "")).split(",")[0].strip()
            pr = det[(det.symbol.map(_norm_sym) == _norm_sym(prim)) & (det.price > 0)]
            if len(pr) and target - value > 0:
                row["Qty to buy"] = float(np.floor((target - value) / pr.price.iloc[0]))
                row["Holding"] += f"   (buy {prim})"
        rows.append(row)
    summ = pd.DataFrame(rows + options)

    tot_v, tot_t = summ["Value ₹"].sum(), summ["Target ₹"].sum()
    m = st.columns(4)
    m[0].metric("Total holdings", inr(tot_v))
    m[1].metric("Total target", inr(tot_t))
    m[2].metric("Filled", f"{tot_v / tot_t * 100:.1f} %" if tot_t else "—")
    m[3].metric("Remaining to deploy", inr(tot_t - tot_v))

    st.dataframe(summ, hide_index=True, **_STRETCH, column_config={
        "Value ₹": st.column_config.NumberColumn(format="%.0f"),
        "Target ₹": st.column_config.NumberColumn(format="%.0f"),
        "Filled %": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
        "Remaining ₹": st.column_config.NumberColumn(format="%.0f"),
        "Qty to buy": st.column_config.NumberColumn(format="%d",
                                                    help="Remaining ₹ / last price of the first symbol of the sleeve"),
    })
    st.caption("Negative remaining = the sleeve is above target. Qty to buy is for the first symbol of each "
               "single-ETF sleeve; the momentum basket is bought through the order list below. "
               "PUT / CALL value = premium paid (qty × premium), and their budgets are on top of the sleeve weights.")

    with st.expander("Holding detail (per symbol, per account)"):
        pick = st.multiselect("Sleeve", [x.label for x in SLEEVES], default=[x.label for x in SLEEVES],
                              key="sw_hold_pick")
        lab = {x.key: x.label for x in SLEEVES}
        dd = det.assign(sleeve=det.sleeve.map(lab))
        dd = dd[dd.sleeve.isin(pick)].sort_values(["sleeve", "value"], ascending=[True, False])
        st.dataframe(dd, hide_index=True, **_STRETCH, column_config={
            "qty": st.column_config.NumberColumn("total qty", format="%d"),
            "price": st.column_config.NumberColumn(format="%.2f"),
            "value": st.column_config.NumberColumn("value ₹", format="%.0f"),
            "avg_cost": st.column_config.NumberColumn(format="%.2f"),
        })


def _order_detail_with_remaining(orders: pd.DataFrame, pick_date: str) -> pd.DataFrame:
    """Build ORDER DETAIL for `pick_date`, including post-trade remaining qty/amount
    and marking carried-over positions with no BUY/SELL on `pick_date` as HOLD."""
    o = orders.copy()
    o.columns = [str(c).lower() for c in o.columns]
    sym_col = next((c for c in ("symbol", "nse_symbol", "tradingsymbol", "ticker") if c in o.columns), None)
    if sym_col is None:
        raise ValueError(f"no symbol column in orders file (columns: {', '.join(o.columns)})")

    o["order_dt"] = pd.to_datetime(o["date"]).dt.normalize()
    o["order_day"] = o["order_dt"].dt.strftime("%Y-%m-%d")
    o["norm_sym"] = o[sym_col].map(_norm_sym)
    o["qty"] = pd.to_numeric(o["qty"], errors="coerce").fillna(0.0)
    o["price"] = pd.to_numeric(o["price"], errors="coerce").fillna(0.0)
    if "cost" not in o.columns:
        o["cost"] = 0.0
    else:
        o["cost"] = pd.to_numeric(o["cost"], errors="coerce").fillna(0.0)

    target_ts = pd.Timestamp(pick_date).normalize()
    prior_and_day = o[o["order_dt"] <= target_ts].sort_values("order_dt", kind="stable")

    # Track latest price and raw symbol up through target_ts
    last_px: dict[str, float] = {}
    raw_sym_map: dict[str, str] = {}
    for r in prior_and_day.itertuples(index=False):
        s = r.norm_sym
        raw_sym_map[s] = str(getattr(r, sym_col))
        if r.price > 0:
            last_px[s] = float(r.price)

    # Pre-day running quantity strictly before `pick_date`
    pre_day_qty: dict[str, float] = {}
    for r in prior_and_day[prior_and_day["order_dt"] < target_ts].itertuples(index=False):
        s = r.norm_sym
        side_u = str(r.side).upper()
        delta = r.qty if side_u == "BUY" else (-r.qty if side_u == "SELL" else 0.0)
        pre_day_qty[s] = pre_day_qty.get(s, 0.0) + delta

    # Replay rows on `pick_date` incrementally
    day_rows = prior_and_day[prior_and_day["order_day"] == pick_date]
    cur_qty = dict(pre_day_qty)
    traded_syms: set[str] = set()
    detail_records = []

    for r in day_rows.itertuples(index=False):
        s = r.norm_sym
        traded_syms.add(s)
        side_u = str(r.side).upper()
        delta = r.qty if side_u == "BUY" else (-r.qty if side_u == "SELL" else 0.0)
        cur_qty[s] = cur_qty.get(s, 0.0) + delta
        px = float(r.price) if r.price > 0 else last_px.get(s, 0.0)
        rem_q = max(cur_qty[s], 0.0)
        rec = {c: getattr(r, c) for c in orders.columns if hasattr(r, c)}
        rec["date"] = pick_date
        rec["side"] = side_u
        rec["qty"] = float(r.qty)
        rec["price"] = px
        rec["value"] = float(r.qty) * px
        rec["remaining_qty"] = rem_q
        rec["remaining_amount"] = rem_q * px
        detail_records.append(rec)

    # Carried-over positions with remaining qty > 0 that did not trade on `pick_date`
    for s, q in sorted(cur_qty.items()):
        if s in traded_syms or q <= 1e-6:
            continue
        px = last_px.get(s, 0.0)
        detail_records.append({
            "date": pick_date,
            sym_col: raw_sym_map.get(s, s),
            "side": "HOLD",
            "qty": 0.0,
            "price": px,
            "value": 0.0,
            "cost": 0.0,
            "cash_after": np.nan,
            "remaining_qty": q,
            "remaining_amount": q * px,
        })

    return pd.DataFrame(detail_records)


def _orders():
    f_sum, f_ord = CACHE / "momentum_rebalances.csv", CACHE / "momentum_orders.csv"
    _section("ORDERS SUMMARY")
    if not f_sum.exists():
        st.info("Run the MOMENTUM 40 backtest to get the rebalance log.")
    else:
        s = pd.read_csv(f_sum, parse_dates=["date"]).sort_values("date")
        full = st.checkbox("Show full history", value=False, key="sw_sum_full")
        if not full and (s.event == "EXIT").any():
            s = s.loc[s.index >= s.index[s.event == "EXIT"][-1]]       # from the latest EXIT onwards
        s = s.assign(date=s.date.dt.strftime("%Y-%m-%d"))
        st.dataframe(s, hide_index=True, **_STRETCH, column_config={
            "target_expo": st.column_config.NumberColumn("target_expo", format="%.3f"),
            "value_before": st.column_config.NumberColumn(format="%.0f"),
            "value_after": st.column_config.NumberColumn(format="%.0f"),
            "invested": st.column_config.NumberColumn(format="%.0f"),
            "cash": st.column_config.NumberColumn(format="%.0f"),
            "n_positions": st.column_config.NumberColumn(format="%d"),
        })

    _section("ORDER DETAIL")
    if not f_ord.exists():
        return
    o = pd.read_csv(f_ord, parse_dates=["date"]).sort_values("date")
    if o.empty:
        st.caption("No orders.")
        return
    dates = sorted(o.date.dt.strftime("%Y-%m-%d").unique(), reverse=True)
    pick = st.selectbox("Order date", dates, index=0, key="sw_ord_date")
    d = _order_detail_with_remaining(o, pick)

    b = d[d.side == "BUY"]
    s_ = d[d.side == "SELL"]
    h_ = d[d.side == "HOLD"]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Buy orders", f"{len(b)}", inr(b.value.sum()))
    m2.metric("Sell orders", f"{len(s_)}", inr(s_.value.sum()))
    m3.metric("Hold positions", f"{len(h_)}", inr(h_.remaining_amount.sum()))
    m4.metric("Total remaining ₹", inr(d.remaining_amount.sum()))

    def _side_style(v):
        if v == "BUY":
            return "color:#16a34a;font-weight:600"
        if v == "SELL":
            return "color:#ef4444;font-weight:600"
        if v == "HOLD":
            return "color:#d97706;font-weight:600"
        return ""

    sty = _style_map(d.style, _side_style, ["side"])
    st.dataframe(sty, hide_index=True, **_STRETCH, column_config={
        "qty": st.column_config.NumberColumn(format="%d"),
        "price": st.column_config.NumberColumn(format="%.2f"),
        "value": st.column_config.NumberColumn("value (₹)", format="%.0f"),
        "remaining_qty": st.column_config.NumberColumn("remaining qty", format="%d"),
        "remaining_amount": st.column_config.NumberColumn("remaining amount (₹)", format="%.0f"),
        "cost": st.column_config.NumberColumn(format="%.2f"),
        "cash_after": st.column_config.NumberColumn(format="%.0f"),
    })
    st.download_button("⬇ Download orders (CSV)", d.to_csv(index=False).encode(),
                       file_name=f"orders_{pick}.csv", mime="text/csv")


def _put_slot(put_w):
    _section("PUT -10%  (insurance — slot only)")
    capital = float(st.session_state.sw_capital)
    lot = int(st.session_state.sw_lot)
    try:
        d, spot = _nifty_spot()
    except Exception as e:
        d, spot = None, None
        st.warning(f"Could not read NIFTY spot from benchmark_prices: {e}")
    if spot is None:
        return
    otm = float(st.session_state.sw_put_otm)
    strike = _strike(spot, -otm)
    c = st.columns(5)
    c[0].metric(f"NIFTY ({d:%d %b %Y})", f"{spot:,.2f}")
    c[1].metric(f"Strike (−{otm:g}%)", f"{strike:,.0f} PE")
    c[2].metric("Quantity", f"{lot}", help="1 lot")
    c[3].metric(f"Notional ({lot} × NIFTY)", inr(spot * lot))
    c[4].metric(f"Premium budget ({put_w:g}%)", inr(capital * put_w / 100))
    st.caption("Bought manually as insurance — not backtested; PAST PERFORMANCE assumes the premium is lost (−100%).")


def _call_planner(call_w):
    _section("CALL +3.5%  — trade planner")
    capital = float(st.session_state.sw_capital)
    with st.expander("Call parameters"):
        p1, p2, p3, p4 = st.columns(4)
        p1.number_input("Lot size (qty)", 1, 1000, step=1, key="sw_lot")
        p2.number_input("Strike above spot %", 0.0, 20.0, step=0.5, key="sw_otm")
        p3.number_input("Premium % of spot", 0.0, 5.0, step=0.05, format="%.2f", key="sw_prem")
        p4.number_input("Notional per trade (₹, 0 = portfolio value)", 0.0, step=100_000.0, format="%.0f",
                        key="sw_call_notional")
    lot, otm, prem = int(st.session_state.sw_lot), float(st.session_state.sw_otm), float(st.session_state.sw_prem)
    notional = float(st.session_state.sw_call_notional) or capital

    try:
        d, spot = _nifty_spot()
    except Exception as e:
        d, spot = None, None
        st.warning(f"Could not read NIFTY spot from benchmark_prices: {e}")
    strike_now = None
    if spot is not None:
        strike_now = _strike(spot, otm)
        lots_now = max(round(notional / (spot * lot)), 1)
        c = st.columns(5)
        c[0].metric(f"NIFTY ({d:%d %b %Y})", f"{spot:,.2f}")
        c[1].metric(f"Strike (+{otm:g}%)", f"{strike_now:,.0f} CE")
        c[2].metric("Quantity", f"{lots_now * lot}", help=f"{lots_now} lot(s), from the notional per trade")
        c[3].metric("Notional (qty × NIFTY)", inr(spot * lots_now * lot))
        c[4].metric(f"Premium budget ({call_w:g}%)", inr(capital * call_w / 100))

    try:
        raw = _call_trades_raw()
    except Exception as e:
        st.warning("Could not build the call trades — run the MOMENTUM 40 backtest first so "
                   f"`portfolio_orders.csv` exists in the project root. ({e})")
        return None
    if raw.empty:
        st.info("No EXIT / SELL orders found in portfolio_orders.csv.")
        return None

    df = plan_calls(raw, notional, lot, otm, prem)
    if strike_now is not None:                      # open trades: strike off the latest NIFTY, like the PUT
        df.loc[df.status == "OPEN", "strike"] = strike_now
    open_ = df[df.status == "OPEN"]

    m = st.columns(4)
    m[0].metric("Open call trades", len(open_))
    m[1].metric("Premium for open trades", inr(open_.prem_rs.sum()))
    m[2].metric(f"Call budget ({call_w:g}%)", inr(capital * call_w / 100))
    m[3].metric("Notional per trade", inr(notional))

    if open_.empty:
        st.caption("No open call signal right now.")
    for _, r in open_.sort_values("entry_date", ascending=False).iterrows():
        if pd.isna(r.nifty_close):
            line = "NIFTY close for this date is missing in benchmark_prices"
        else:
            line = (f'BUY <b>{int(r.lots)} lot{"s" if r.lots > 1 else ""} ({int(r.qty)} qty)</b> '
                    f'NIFTY <b>{r.strike:,.0f} CE</b> · pay up to <b>₹{r.prem_unit:,.0f}</b> / unit '
                    f'≈ <b>{inr(r.prem_rs)}</b>')
        st.markdown(
            f'<div class="eet-card sw-buy"><div class="sw-big">{line}</div>'
            f'<div class="sw-muted">Signal {r.entry_date:%d %b %Y} · NIFTY {r.nifty_close:,.2f} · '
            f'NIFTYBEES {r.entry_close:,.2f} · hold till {"≈ " if r.expiry_est else ""}{r.expiry:%d %b %Y} '
            f'({CALL_HOLD_DAYS} trading days)</div></div>', unsafe_allow_html=True)

    st.markdown("**All call trades**")
    only_open = st.checkbox("Open only", value=False, key="sw_call_open")
    t = (open_ if only_open else df).sort_values("entry_date", ascending=False)
    view = pd.DataFrame({
        "Signal date": t.entry_date.dt.strftime("%Y-%m-%d"),
        "Status": t.status,
        "NIFTYBEES": t.entry_close,
        "NIFTY": t.nifty_close,
        "Strike CE": t.strike,
        "Lots": t.lots,
        "Qty": t.qty,
        "Premium/unit": t.prem_unit,
        "Premium ₹": t.prem_rs,
        "Exit date": t.expiry.dt.strftime("%Y-%m-%d") + np.where(t.expiry_est, " (est.)", ""),
        "NIFTYBEES chg %": t.chg_pct,
        "Net P&L %": t.net_pct,
        "Net P&L ₹": t.net_rs,
    })
    colour = lambda v: ("" if pd.isna(v) else "color:#16a34a" if v > 0 else "color:#ef4444" if v < 0 else "")
    sty = _style_map(view.style, colour, ["Net P&L %", "Net P&L ₹", "NIFTYBEES chg %"])
    st.dataframe(sty, hide_index=True, **_STRETCH, column_config={
        "NIFTYBEES": st.column_config.NumberColumn(format="%.2f"),
        "NIFTY": st.column_config.NumberColumn(format="%,.2f"),
        "Strike CE": st.column_config.NumberColumn(format="%.0f"),
        "Lots": st.column_config.NumberColumn(format="%d"),
        "Qty": st.column_config.NumberColumn(format="%d"),
        "Premium/unit": st.column_config.NumberColumn(format="%.1f"),
        "Premium ₹": st.column_config.NumberColumn(format="%.0f"),
        "NIFTYBEES chg %": st.column_config.NumberColumn(format="%.2f"),
        "Net P&L %": st.column_config.NumberColumn(format="%.2f"),
        "Net P&L ₹": st.column_config.NumberColumn(format="%.0f"),
    })

    yearly = call_yearly(df, otm)
    with st.expander("Yearly summary (same as the call_entries view)"):
        st.dataframe(yearly, **_STRETCH)
    st.caption(f"Model: buy a call {otm:g}% above NIFTY on the day of the momentum EXIT signal, hold "
               f"{CALL_HOLD_DAYS} trading days; premium assumed {prem:g}% of spot. Pays only if NIFTYBEES gains more "
               f"than {otm:g}%. Lots = notional ÷ (NIFTY × {lot}). Open trades show the strike "
               f"{otm:g}% above the latest NIFTY; closed trades keep the signal-day strike. Check the live option price before ordering.")
    return yearly


# ----------------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------------
def render():
    st.markdown(_CSS, unsafe_allow_html=True)
    _init_state()

    st.subheader("Swing Trading — Portfolio Management")
    st.markdown('<div class="eet-sub">Target portfolio, past performance, recommended holdings, '
                'momentum orders and the call / put overlay.</div>', unsafe_allow_html=True)

    _controls()
    weights, put_w, call_w = _target_portfolio()

    _performance_header()

    # CALL needs to be computed first: its yearly total feeds the CALL column of PAST PERFORMANCE
    call_series = pd.Series(dtype=float)
    try:
        raw = _call_trades_raw()
        if len(raw):
            plan = plan_calls(raw, float(st.session_state.sw_call_notional) or float(st.session_state.sw_capital),
                              int(st.session_state.sw_lot), float(st.session_state.sw_otm),
                              float(st.session_state.sw_prem))
            y = call_yearly(plan, float(st.session_state.sw_otm))
            if len(y):
                call_series = y.total_net_pnl_pct
    except Exception:
        pass                                    # the CALL section below explains what is missing

    _past_performance(weights, put_w, call_w, call_series)
    _recommended_snapshot(weights)
    _recommended(weights)
    _holdings_fill(weights, put_w, call_w)
    _orders()
    _put_slot(put_w)
    _call_planner(call_w)
    _save_state()


if __name__ == "__main__":
    st.set_page_config(page_title="Swing Trading", layout="wide")
    render()