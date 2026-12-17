"""
Swing Trading — portfolio management panel (Streamlit component).

Mirrors the "PORTFOLIO MANAGEMENT" sheet of Swing_Trading.xlsx:

    TODAY'S SIGNALS             ENTRY / EXIT queued on the last close, per sleeve (executes at the next open)
    TARGET PORTFOLIO            weights per sleeve (editable)
    PAST PERFORMANCE            year x sleeve table: PUT, CALL, COMBO, BENCHMARK
    RECOMMENDED PORTFOLIO       locked recommendation snapshot (date, initial vs current value) + REBALANCE NOW
    RECOMMENDED PORTFOLIO HOLDINGS  recommended qty per symbol and the difference vs. Kite holdings
    HOLDINGS vs TARGET          filled qty / value per sleeve (Kite) (sleeves only)
    ORDERS SUMMARY / DETAIL     from algo/fastai/momentum.py (portfolio_rebalances / portfolio_orders)
    PUT  -10%                   display slot only (NIFTY spot x lot); not backtested
    CALL +3.5%                  per-trade planner; EXIT signal dates of momentum.py go to the call_trades() DuckDB macro

Integrate in app.py:

    from ui.components.swing_trading import render as render_swing_trading
    render_swing_trading()

Backtest commands (PYTHONPATH=<project root>), results cached in <project root>/.swing_cache:
    ETF sleeves : python algo/fastai/benchmark.py <SYMBOL>      -> yearly_performance.csv (Strategy_pct, NIFTY_pct)
    MOMENTUM 40 : python algo/fastai/momentum.py "^NSEI" --p_caps smallcap250 midcap150 nifty50 --p_top_n 40
                  --p_sel_mode ensemble --p_ens_turnover 0.60 --p_mom_days 50 --p_mom_wt value
                                                      -> portfolio_yearly / portfolio_orders / portfolio_rebalances
TODAY'S SIGNALS do not need a backtest run: they call benchmark.latest_signal() directly (fast, cached 5 min).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st

from ui.components.table_widget import table_widget
from ui.pages.html_utils import (inject_portfolio_css, render_dataframe_cards,
                                 render_signal_banner, render_trend_banner)

# st.dataframe / button: `use_container_width` was replaced by width="stretch" in new Streamlit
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
OUT = ROOT / "outputs/fastai"            # OUT/latest = Refresh signals, OUT/backtest = Run backtests
STATE_FILE = CACHE / "state.json"
SNAPSHOT_FILE = CACHE / "recommended_snapshot.json"

START_YEAR = 2019            # first year shown in PAST PERFORMANCE
HIDE_BEFORE = 2024           # years before this are collapsed by default (rows 5-9 are hidden in the xlsx)
PUT_RETURN = -100.0          # put is bought as insurance: premium is assumed lost every year
NIFTY_SYMBOL = "^NSEI"       # nse_symbol of the index in benchmark_prices
CALL_HOLD_DAYS = 22          # trading days a call trade is held (hard-coded in the SQL macro as well)
SIGNALS_FROM = "2018-01-01"


@dataclass(frozen=True)
class Sleeve:
    key: str
    label: str
    script: str                    # benchmark.py | momentum.py
    args: tuple
    weight: float                  # default target weight %
    proxy: str | None = None       # sleeve whose return is used for years before this one has data

    @property
    def signal_table(self) -> str:         # series whose ENTRY / EXIT drives the sleeve
        return self.args[0]

    @property
    def clean_prices(self) -> bool:        # momentum.py cleans prices by default, benchmark.py does not
        return self.script == "momentum.py"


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
ETF_SLEEVES = [s for s in SLEEVES if s.key != "MOMENTUM"]
LABEL = {s.key: s.label for s in SLEEVES}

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
}

# DuckDB table macro call_trades(dates_csv) (same text as call_trades.sql). EXIT signal dates are read in Python
# from momentum.py's orders file and passed in as a comma-separated string, so the DB never touches a CSV.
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


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def inr(x, d: int = 0, sign: bool = False) -> str:
    """Rs with Indian digit grouping (12,34,567)."""
    if x is None or pd.isna(x):
        return "—"
    ip, _, fp = f"{abs(float(x)):.{d}f}".partition(".")
    if len(ip) > 3:
        ip = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", ip[:-3]) + "," + ip[-3:]
    pre = "-" if x < 0 else ("+" if sign and x > 0 else "")
    return f"{pre}₹{ip}" + (f".{fp}" if fp else "")


def pct(x, d: int = 2) -> str:
    return "" if x is None or pd.isna(x) else f"{x:,.{d}f}"


def sign_cls(x) -> str:
    return "" if x is None or pd.isna(x) else "sw-pos" if x > 0 else "sw-neg" if x < 0 else ""


def _style_map(styler, fn, subset):
    """Styler.map (pandas >= 2.1) with fallback to applymap."""
    return (styler.map if hasattr(styler, "map") else styler.applymap)(fn, subset=subset)


_GREEN, _RED, _AMBER = "color:#16a34a;font-weight:600", "color:#ef4444;font-weight:600", "color:#d97706;font-weight:600"


def _pnl_style(v) -> str:
    return "" if pd.isna(v) else _GREEN if v > 0 else _RED if v < 0 else ""


def _side_style(v) -> str:
    return {"BUY": _GREEN, "SELL": _RED, "HOLD": _AMBER}.get(v, "")


def _show(df: pd.DataFrame, fmt: dict | None = None, *, key: str, pnl=(), side=(), cfg: dict | None = None,
          filters: bool = True, hide_index: bool = True) -> None:
    """table_widget with number formats (fmt = {col: '%.0f'} or {col: (label, '%.0f')}), green/red colouring
    for pnl columns and BUY/SELL/HOLD colouring for side columns.  Unknown columns are ignored.
    Pass filters=False inside an st.expander (the filter box is an expander and they cannot be nested)."""
    cols = {}
    for c, f in (fmt or {}).items():
        if c in df.columns:
            label, f = f if isinstance(f, tuple) else (None, f)
            cols[c] = st.column_config.NumberColumn(label, format=f)
    cols.update(cfg or {})

    def style(sty):
        for names, fn in ((pnl, _pnl_style), (side, _side_style)):
            present = [c for c in names if c in df.columns]
            if present:
                sty = _style_map(sty, fn, present)
        return sty

    table_widget(df, key=key, height=None, column_config=cols, show_filters=filters, hide_index=hide_index,
                 style=style if (pnl or side) else None)


def _norm_sym(x) -> str:
    """Zerodha symbols: ignore case and series suffixes (SGBSEP28VI-GB == SGBSEP28VI)."""
    t = re.sub(r"^(NSE|BSE):|\.(NS|BO)$", "", str(x).strip().upper())
    return re.sub(r"-(GB|BE|BL|N\d+)$", "", t)


def _sym_list(text) -> list[str]:
    return [x.strip() for x in str(text).replace(";", ",").split(",") if x.strip()]


# ----------------------------------------------------------------------------
# state & snapshot persistence (kept in .swing_cache/)
# ----------------------------------------------------------------------------
def _read_json(path: Path):
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except Exception:
        return None


def _write_json(path: Path, data, indent: int) -> None:
    CACHE.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=indent))
    os.replace(tmp, path)


def _init_state():
    saved = _read_json(STATE_FILE) or {}
    for k, v in DEFAULT_STATE.items():
        st.session_state.setdefault(k, saved.get(k, v))


def _save_state():
    try:
        _write_json(STATE_FILE, {k: st.session_state[k] for k in DEFAULT_STATE if k in st.session_state}, 1)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# database
# ----------------------------------------------------------------------------
@contextmanager
def _cursor():
    from utils.db_utils import get_connection
    con = get_connection()
    try:
        cur = con.cursor()
        try:
            yield cur
        finally:
            cur.close()
    finally:
        con.close()


def _query(sql: str) -> pd.DataFrame:
    with _cursor() as cur:
        cur.execute(sql)
        return pd.DataFrame(cur.fetchall(), columns=[d[0] for d in cur.description])


def _exec(sql: str) -> None:
    with _cursor() as cur:
        cur.execute(sql)


def _momentum_file(name: str, kind: str = "latest") -> Path | None:
    f = OUT / kind / "MOMENTUM" / f"portfolio_{name}.csv"
    return f if f.exists() else None


def _orders_file() -> Path | None:
    return _momentum_file("orders")


def _last_rebalance(upto) -> pd.Timestamp | None:
    """Latest monthly rebalance (REBAL) date in momentum.py's log, on or before `upto`."""
    f = _momentum_file("rebalances")
    if f is None:
        return None
    r = pd.read_csv(f, parse_dates=["date"])
    d = r.date[(r.event.astype(str).str.upper() == "REBAL") & (r.date <= pd.Timestamp(upto))]
    return d.max() if len(d) else None


def signal_dates(orders: pd.DataFrame) -> pd.DatetimeIndex:
    """Dates of momentum EXIT / SELL orders (a call is bought on each of them)."""
    o = orders.copy()
    o.columns = [str(c).lower() for c in o.columns]
    o["date"] = pd.to_datetime(o["date"]).dt.normalize()
    m = ((o.event.astype(str).str.upper() == "EXIT") & (o.side.astype(str).str.upper() == "SELL")
         & (o["date"] >= pd.Timestamp(SIGNALS_FROM)))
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
    out = _query(f"SELECT * FROM call_trades('{','.join(sig.strftime('%Y-%m-%d'))}')")
    out["entry_date"] = pd.to_datetime(out.entry_date).dt.normalize()
    return out


def _call_trades_raw(kind: str = "latest") -> pd.DataFrame:
    f = _momentum_file("orders", kind)
    if f is None:
        raise FileNotFoundError("portfolio_orders.csv not found — run the MOMENTUM 40 backtest")
    return _load_call_trades(str(f), f.stat().st_mtime)


@st.cache_data(ttl=300, show_spinner=False)
def _latest_row(symbol: str):
    """(date, close) of the latest row of `symbol` in benchmark_prices, or (None, None)."""
    if not re.fullmatch(r"[A-Z0-9&\-^]+", symbol):
        return None, None
    d = _query(f"""SELECT "date" AS d, close AS c FROM benchmark_prices
                   WHERE nse_symbol = '{symbol}' ORDER BY "date" DESC LIMIT 1""")
    return (pd.Timestamp(d.d.iloc[0]), float(d.c.iloc[0])) if len(d) else (None, None)


def _nifty_spot():
    return _latest_row(NIFTY_SYMBOL)


@st.cache_data(ttl=300, show_spinner=False)
def _stock_closes() -> dict:
    """Latest close of every stock in ticker_prices_extended (same symbol rule as momentum.py)."""
    cutoff = (pd.Timestamp.today() - pd.Timedelta(days=45)).strftime("%Y-%m-%d")
    d = _query(f"""
        SELECT COALESCE(NULLIF(TRIM(CAST("nse_symbol" AS VARCHAR)), ''), CAST("Ticker" AS VARCHAR)) AS s,
               CAST("Close" AS DOUBLE) AS c, CAST("Date" AS DATE) AS d
        FROM ticker_prices_extended WHERE "Close" > 0 AND CAST("Date" AS DATE) >= DATE '{cutoff}'
        ORDER BY d""")
    return {_norm_sym(s): float(c) for s, c in zip(d.s, d.c)}           # later rows win


def _last_close(symbol: str):
    """Latest close: benchmark_prices (ETFs, indices), else ticker_prices_extended (stocks). Never raises."""
    for get in (lambda: _latest_row(symbol)[1], lambda: _stock_closes().get(_norm_sym(symbol))):
        try:
            px = get()
        except Exception:
            px = None
        if px:
            return px
    return None


def _strike(spot: float, otm: float) -> float:
    """NIFTY strike `otm` % away from spot (negative = below), rounded to 50."""
    return round(spot * (1 + otm / 100) / 50) * 50


# ----------------------------------------------------------------------------
# TODAY'S SIGNALS  (ENTRY / EXIT queued on the last close)
# ----------------------------------------------------------------------------
def _sleeve_signal(s: Sleeve) -> dict:
    """signal.json of the last refresh; before the first refresh, computed directly from full history."""
    f = OUT / "latest" / s.key / "signal.json"
    if f.exists():
        v = json.loads(f.read_text())
        for k in ("as_of", "last_date"):
            v[k] = pd.Timestamp(v[k]) if v[k] else None
        return v
    path = str(ROOT / "algo/fastai")
    if path not in sys.path:
        sys.path.insert(0, path)
    import benchmark
    return benchmark.latest_signal(s.signal_table, s.clean_prices)


def _sleeve_target_exposure(s: Sleeve) -> float:
    """Target exposure fraction [0..1] for non-momentum sleeves from their signal (`expo_after`).
    Defaults to 1.0 if a signal is unavailable so normal target sizing still works."""
    if s.key == "MOMENTUM":
        return 1.0
    try:
        v = _sleeve_signal(s)
        raw_expo = v.get("expo_after", v.get("expo_now", 1.0))
        return min(max(float(raw_expo), 0.0), 1.0)
    except Exception:
        return 1.0


def _bdays_stale(as_of: pd.Timestamp) -> bool:
    """True when the newest price bar is more than one business day behind today (holidays can false-alarm)."""
    return int(np.busday_count(as_of.date(), date.today())) > 1


@st.cache_data(ttl=300, show_spinner=False)
def _close_on(symbol: str, day: str):
    """(date, close) of the first bar of `symbol` on or after `day` (YYYY-MM-DD), else None."""
    if not re.fullmatch(r"[A-Z0-9&\-^]+", symbol):
        return None
    d = _query(f"""SELECT "date" AS d, close AS c FROM benchmark_prices WHERE nse_symbol = '{symbol}'
                   AND "date" >= '{day}' ORDER BY "date" LIMIT 1""")
    return (pd.Timestamp(d.d.iloc[0]), float(d.c.iloc[0])) if len(d) else None


def _momentum_last_orders(target: float):
    """Latest trading day in the orders log (monthly rebalance or signal), BUYs and SELLs, scaled to the
    recommended allocation.  -> (move text, gain ₹, order value text, last order text) or None."""
    f = _orders_file()
    if f is None:
        return "—", np.nan, "orders log not found", None
    o = pd.read_csv(f)
    o.columns = [str(c).lower() for c in o.columns]
    col = next((c for c in ("symbol", "nse_symbol", "tradingsymbol", "ticker") if c in o.columns), None)
    o["date"] = pd.to_datetime(o["date"]).dt.normalize()
    o["side"] = o.side.astype(str).str.upper()
    o = o[o.side.isin(["BUY", "SELL"])]
    if col is None or o.empty:
        return "—", np.nan, f"no BUY / SELL rows with a symbol in {f.name}", None
    day = o["date"].max()
    m = o[o["date"] == day]
    n_buy = int((m.side == "BUY").sum())
    label = f"{n_buy} BUY, {len(m) - n_buy} SELL on {day:%d %b %Y}"    # shown even if prices are missing

    # model value on that day -> factor that turns model quantities into recommended quantities
    total, f_sum = None, _momentum_file("rebalances")
    if f_sum:
        r = pd.read_csv(f_sum, parse_dates=["date"])
        r = r[r.date.dt.normalize() == day]
        if "value_after" in r.columns and len(r):
            total = float(r.value_after.iloc[-1])
    if not total:
        model, cash, _ = model_portfolio(pd.read_csv(f))
        total = float((model.qty * model.price).sum() + cash)
    if total <= 0:
        return "—", np.nan, "model value unavailable in the logs", label

    live = _live_price_map(_kite_holdings())
    sums = {"BUY": [0.0, 0.0], "SELL": [0.0, 0.0]}              # value at order price, value now
    priced = 0
    for sym, side, qty, price in zip(m[col].map(_norm_sym), m.side, m.qty, m.price):
        cur = live.get(sym) or _last_close(sym)
        if cur and price > 0:
            sums[side][0] += qty * price
            sums[side][1] += qty * cur
            priced += 1
    if not priced:
        syms = ", ".join(m[col].astype(str).head(3))
        return "—", np.nan, f"no current price for {syms}…", label
    k = target / total
    gain = k * ((sums["BUY"][1] - sums["BUY"][0]) - (sums["SELL"][1] - sums["SELL"][0]))
    move = " · ".join(f"{side} {(now / then - 1) * 100:+.2f}%" for side, (then, now) in sums.items() if then > 0)
    value = f"{inr(k * (sums['BUY'][0] + sums['SELL'][0]))} ({priced} of {len(m)} orders priced)"
    return move, gain, value, label


def _since_last_order(s: Sleeve, v: dict):
    """(move text, gain ₹, order value text, last order text or None) since the last order, or None.
    BUY gains when the price rises; SELL gains when it falls (the loss was avoided)."""
    target = float(st.session_state.sw_capital) * float(st.session_state[f"sw_w_{s.key}"]) / 100
    try:
        if s.key == "MOMENTUM":
            try:
                return _momentum_last_orders(target)
            except Exception as e:                       # say what failed instead of showing blanks
                return "—", np.nan, f"error: {type(e).__name__}: {e}"[:150], None
        side = str(v.get("last_side") or "").upper()
        if side not in ("BUY", "SELL"):
            return None
        day, label, basis, size = pd.Timestamp(v["last_date"]), None, "full sleeve", target
        # monthly rebalance: a sleeve that is in the market is reset to target on momentum's rebalance date
        reb = _last_rebalance(v["as_of"])
        month = _close_on(s.signal_table, f"{reb:%Y-%m-%d}") if reb is not None else None
        if month and month[0].normalize() > day.normalize() and v["expo_now"] > 0:
            day, side, size = month[0], "BUY", target * v["expo_now"]        # held, so a rise is a gain
            label, basis = f"Monthly rebalance on {day:%d %b %Y}", f"{v['expo_now']:.0%} of sleeve"
        bar = _close_on(s.signal_table, f"{day:%Y-%m-%d}")
        if not bar:
            return None
        move = v["close"] / bar[1] - 1
    except Exception:
        return None
    gain = size * move * (1 if side == "BUY" else -1)
    return f"{move * 100:+.2f}%", gain, f"{inr(size)} ({basis})", label


def _gain_text(x) -> str:
    if x is None or pd.isna(x):
        return "—"
    return f"🟢 GAIN {inr(x, sign=True)}" if x > 0 else f"🔴 LOSS {inr(x)}" if x < 0 else "₹0"


def _qty_held(s: Sleeve, v: dict) -> tuple[str, str]:
    """-> (shares the strategy holds in the latest run, the same position sized to your sleeve allocation)."""
    f = OUT / "latest" / s.key / "trades.csv"
    if s.key == "MOMENTUM" or not f.exists():
        return "—", "—"
    t = pd.read_csv(f)
    held = int(t.shares_after.iloc[-1]) if len(t) else 0
    target = float(st.session_state.sw_capital) * float(st.session_state[f"sw_w_{s.key}"]) / 100
    yours = int(target * v["expo_now"] // v["close"]) if v["close"] > 0 else 0
    return ("— (refresh)" if _wrong_capital(s) else f"{held:,}"), f"{yours:,}"


def _run_capital(s: Sleeve) -> float | None:
    """Starting capital of the latest run, read from its output (works for terminal runs too)."""
    f, col = ((_momentum_file("rebalances"), "value_before") if s.key == "MOMENTUM"
              else (OUT / "latest" / s.key / "equity_curve.csv", "equity"))
    if f is None or not f.exists():
        return None
    d = pd.read_csv(f, usecols=[col], nrows=1)
    return float(d[col].iloc[0]) if len(d) else None


def _wrong_capital(s: Sleeve) -> bool:
    run = _run_capital(s)                        # 1% slack: momentum's first row can include a little interest
    return run is not None and abs(run - _sleeve_capital(s)) > max(0.01 * _sleeve_capital(s), 1)


def _strategy_cash(s: Sleeve) -> str:
    """cash_after of the last trade in the latest run (interest earned since then is not included)."""
    f = (_momentum_file("orders") if s.key == "MOMENTUM" else OUT / "latest" / s.key / "trades.csv")
    if f is None or not f.exists():
        return "—"
    if _wrong_capital(s):
        return f"— (run used {inr(_run_capital(s))}, refresh)"
    t = pd.read_csv(f)
    return inr(t.cash_after.iloc[-1]) if len(t) else "—"


def _signal_rows(sigs: dict) -> pd.DataFrame:
    rows = []
    for s in SLEEVES:
        v = sigs.get(s.key)
        if v is None:
            continue
        sig = {"ENTRY": "🟢 ENTRY", "EXIT": "🔴 EXIT"}.get(v["status"], "— no action")
        last = f"{v['last_side']} on {v['last_date']:%d %b %Y}" if v["last_side"] else "—"
        res = _since_last_order(s, v)
        model_qty, my_qty = _qty_held(s, v)
        rows.append({
            "Sleeve": s.label,
            "Basis": (f"{s.signal_table} signal → resizes the 40-stock book" if s.key == "MOMENTUM"
                      else f"{s.signal_table} price & SMAs"),
            "Signal": sig,
            "Invested": f"{v['expo_now']:.0%} → {v['expo_after']:.0%}",
            "Close": f"{v['close']:,.2f}",
            "vs SMA50": f"{(v['close'] / v['sma50'] - 1) * 100:+.2f}%",
            "Strategy qty": model_qty,
            "Qty for your allocation": my_qty,
            "Strategy cash": _strategy_cash(s),
            "Last order": (res[3] if res else None) or last,
            "Move since order": res[0] if res else "—",
            "Gain / Loss": _gain_text(res[1] if res else None),
            "Order value": res[2] if res else "—",
            "_gain": res[1] if res else np.nan,
            "_live": v["status"] != "NONE",
        })
    return pd.DataFrame(rows).sort_values("_live", ascending=False, kind="stable").drop(columns="_live")


def _todays_signals():
    title, btn = st.columns([6, 2])
    with title:
        _section("TODAY'S SIGNALS  (ENTRY / EXIT)")
    with btn:
        st.write("")
        refresh = st.button("↻ Refresh signals", key="sw_sig_refresh", **_STRETCH,
                            help="Re-runs momentum.py and every benchmark.py from 1 January, then reloads the screen.")
    if refresh:
        _run_all(SLEEVES, "latest", f"{date.today().year}-01-01")

    sigs, errs = {}, {}
    for s in SLEEVES:
        try:
            sigs[s.key] = _sleeve_signal(s)
        except Exception as e:
            errs[s.label] = str(e)
    if errs:
        st.warning("Signal unavailable for: " + "; ".join(f"{k} ({v[:120]})" for k, v in errs.items()))
    if not sigs:
        return

    stale = [s.label for s in SLEEVES if _wrong_capital(s)]
    if stale:
        st.warning(f"Results for {', '.join(stale)} used a capital other than portfolio value × weight. "
                   "Click **Refresh signals**.")

    as_of = max(v["as_of"] for v in sigs.values())
    live = [(s, sigs[s.key]) for s in SLEEVES if s.key in sigs and sigs[s.key]["status"] != "NONE"]
    n_exit = sum(v["status"] == "EXIT" for _, v in live)
    n_entry = len(live) - n_exit

    left, right = st.columns([2, 1])
    with left:
        if live:
            parts = [f"{n} {k}" for n, k in ((n_exit, "EXIT"), (n_entry, "ENTRY")) if n]
            render_signal_banner(
                "EXIT" if n_exit else "ENTRY", " · ".join(parts) + " to place at the next open",
                f"Decided on the close of {as_of:%a %d %b %Y}.",
                [f"{s.label}: {v['status']} → {v['expo_after']:.0%} invested" for s, v in live])
        else:
            render_signal_banner("NONE", "No ENTRY or EXIT today",
                                 f"All {len(sigs)} sleeves hold their position (close of {as_of:%a %d %b %Y}).")
    with right:
        m = sigs.get("MOMENTUM")                    # ^NSEI drives the 40-stock momentum book
        if m:
            render_trend_banner(m["table"], m["close"], m["sma50"], label="Market Trend")

    if _bdays_stale(as_of):
        st.warning(f"Latest price bar is {as_of:%d %b %Y} — data looks stale, so today's signal may be missing.")
    table = _signal_rows(sigs)
    if table["_gain"].notna().any():
        st.metric("Gain / loss since each sleeve's last order", _gain_text(table["_gain"].sum()))
    render_dataframe_cards(table.drop(columns="_gain"), "Sleeve",
                           ["Signal", "Invested", "Strategy qty", "Qty for your allocation", "Strategy cash", "Close", "vs SMA50", "Last order", "Move since order",
                            "Gain / Loss", "Order value"], subtitle_column="Basis")
    st.caption("Gain / loss: after a BUY a rise is a gain; after a SELL a fall is a gain (loss avoided). ETF sleeves "
               "are measured from the later of the last signal order and the latest monthly rebalance. MOMENTUM 40 "
               "uses all BUYs and SELLs of the latest day in the orders log, scaled to its allocation. Excludes costs and taxes.")
    st.caption("A signal is decided on a day's close and executed at the next market open. ENTRY = buy "
               "(invest cash), EXIT = sell (a staggered tranche). Invested = share of the sleeve in the market, "
               "now → after the order. MOMENTUM 40 follows the ^NSEI signal and re-sizes its stock book.")


# ----------------------------------------------------------------------------
# backtest runners (same commands you run by hand)
# ----------------------------------------------------------------------------
def _sleeve_capital(s: Sleeve) -> int:
    """Portfolio value x sleeve weight."""
    return int(round(float(st.session_state.sw_capital) * float(st.session_state[f"sw_w_{s.key}"]) / 100))


def run_sleeve(s: Sleeve, kind: str, start: str, end: str | None = None) -> None:
    """Run the script (cwd = project root) writing into OUT/<kind>/<sleeve>, and keep its printout."""
    out = OUT / kind / s.key
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(ROOT / "algo/fastai" / s.script), *s.args, "--start", start, "--out_dir", str(out)]
    capital = _sleeve_capital(s)
    if capital <= 0:
        raise ValueError("portfolio value x weight is 0, so there is nothing to run")
    cmd += ["--capital", str(capital)] + (["--end", end] if end else [])
    p = subprocess.run(cmd, cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT)},
                       capture_output=True, text=True, timeout=3 * 3600)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout)[-1500:])
    (out / "report.txt").write_text(f"{s.label}: {start} to {end or 'latest'}, capital {inr(capital)}\n{p.stdout}")
    (out / "capital.txt").write_text(str(capital))


def _run_all(sleeves, kind: str, start: str, end: str | None = None) -> None:
    errs = []
    with st.status("Running…", expanded=True) as stt:
        for s in sleeves:
            stt.write(f"▶ {s.label}  ({s.script} {s.args[0]} from {start})")
            try:
                run_sleeve(s, kind, start, end)
                stt.write(f"✓ {s.label}")
            except Exception as e:                       # keep going; show what failed
                errs.append(s.label)
                stt.write(f"✗ {s.label}: {e}")
        stt.update(label="Done" if not errs else f"Failed, older results kept: {', '.join(errs)}",
                   state="error" if errs else "complete", expanded=bool(errs))
    st.cache_data.clear()


def _yearly_file(key: str) -> Path:
    return OUT / "backtest" / key / ("portfolio_yearly.csv" if key == "MOMENTUM" else "yearly_performance.csv")


def _yearly(key: str, col: str) -> pd.Series:
    f = _yearly_file(key)
    return pd.read_csv(f).set_index("Year")[col].astype(float) if f.exists() else pd.Series(dtype=float)


def _last_run() -> datetime | None:
    fs = [_yearly_file(s.key) for s in SLEEVES]
    return datetime.fromtimestamp(min(f.stat().st_mtime for f in fs)) if all(f.exists() for f in fs) else None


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
    return c.groupby("trade_year").agg(total_signals=("net_pct", "size"), itm_trades=("itm", "sum"),
                                       avg_gross_profit_pct=("gross_pct", "mean"),
                                       total_net_pnl_pct=("net_pct", "sum"),
                                       avg_net_pnl_pct=("net_pct", "mean")).round(2)


def _call_series(kind: str) -> pd.Series:
    """CALL yearly net P&L % (feeds the CALL column of PAST PERFORMANCE). Empty if momentum has not been run."""
    try:
        raw = _call_trades_raw(kind)
        if len(raw):
            plan = plan_calls(raw, float(st.session_state.sw_call_notional) or float(st.session_state.sw_capital),
                              int(st.session_state.sw_lot), float(st.session_state.sw_otm),
                              float(st.session_state.sw_prem))
            y = call_yearly(plan, float(st.session_state.sw_otm))
            if len(y):
                return y.total_net_pnl_pct
    except Exception:
        pass                                    # the CALL section below explains what is missing
    return pd.Series(dtype=float)


def sleeve_symbol_map() -> dict:
    """normalised symbol -> sleeve key, from the (editable) symbol lists."""
    return {_norm_sym(x): sl.key for sl in ETF_SLEEVES
            for x in _sym_list(st.session_state.get(f"sw_sym_{sl.key}", ""))}


_HOLD_COLS = ["sleeve", "symbol", "qty", "price", "value", "avg_cost"]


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
        return pd.DataFrame(columns=_HOLD_COLS)
    d = pd.DataFrame(rows)
    d["cost"] = d.qty * d.avg_cost
    g = d.groupby(["sleeve", "symbol"], sort=False).agg(qty=("qty", "sum"), price=("price", "max"),
                                                        cost=("cost", "sum")).reset_index()
    per_acc = d.pivot_table(index=["sleeve", "symbol"], columns="account", values="qty", aggfunc="sum",
                            fill_value=0).reset_index()
    g = g.merge(per_acc, on=["sleeve", "symbol"], how="left")
    g["value"] = g.qty * g.price
    g["avg_cost"] = np.where(g.qty > 0, g.cost / g.qty, 0.0)
    return g[["sleeve", "symbol"] + [a for a in all_holdings if a in g.columns] + ["qty", "price", "value", "avg_cost"]]


def build_perf(weights: dict, put_w: float, call_series: pd.Series):
    """-> (DataFrame indexed by year, set of (year, key) cells filled from a proxy sleeve)."""
    raw = {s.key: _yearly(s.key, "Strategy_pct") for s in SLEEVES}
    bench = _yearly("NIFTYBEES", "NIFTY_pct")     # BENCHMARK = NIFTYBEES buy & hold
    years = set(bench.index) | set(call_series.index)
    for v in raw.values():
        years |= set(v.index)
    years = sorted(set(bench.index) | {y for v in raw.values() for y in v.index})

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
                      + put_w * PUT_RETURN / 100 + (0 if pd.isna(r["CALL"]) else r["CALL"]))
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


def _momentum_model():
    """-> (model, cash, as_of, problem).  model is None (and problem says why) if the orders file is unusable."""
    f = _orders_file()
    if f is None:
        return None, 0.0, None, "portfolio_orders.csv not found. Run its backtest."
    try:
        model, cash, as_of = model_portfolio(pd.read_csv(f))
        return model, cash, as_of, None
    except Exception as e:
        return None, 0.0, None, f"could not read {f.name} ({e})"


def _action(diff: float) -> str:
    return "BUY" if diff > 0 else "SELL" if diff < 0 else "HOLD"


def recommended_holdings(det: pd.DataFrame, model, cash: float, weights: dict, capital: float) -> pd.DataFrame:
    """One row per symbol: recommended qty / value / % vs. what Kite holds.
    Non-MOMENTUM sleeves scale target allocation by their signal's target exposure (`expo_after`),
    so a 0% invested signal keeps recommended position size at 0 (cash).
    model = None (no orders file) leaves MOMENTUM 40 out, so its stocks are not shown as SELL."""
    det = det.assign(key=det.symbol.map(_norm_sym))
    rows = []

    def add(sleeve, symbol, price, kite_qty, kite_val, rec_qty, rec_val):
        diff_qty, diff_val = rec_qty - kite_qty, rec_val - kite_val
        rows.append({
            "Sleeve": sleeve, "Symbol": symbol, "Price": price,
            "Kite qty": kite_qty, "Recommended qty": rec_qty, "Diff qty": diff_qty,
            "Action": _action(diff_val if pd.isna(diff_qty) else diff_qty),
            "Kite ₹": kite_val, "Recommended ₹": rec_val, "Diff ₹": diff_val,
            "Kite %": kite_val / capital * 100.0 if capital > 0 else 0.0,
            "Recommended %": rec_val / capital * 100.0 if capital > 0 else 0.0,
        })

    for sl in SLEEVES:
        d = det[det.sleeve == sl.key]
        base_target = capital * weights[sl.key] / 100
        if sl.key != "MOMENTUM":
            expo = _sleeve_target_exposure(sl)
            target = base_target * expo
            names = [x.upper() for x in _sym_list(st.session_state.get(f"sw_sym_{sl.key}", ""))]
            prim = names[0] if names else sl.key
            mine = d[d.key == _norm_sym(prim)]
            qty, value = float(mine.qty.sum()), float(d.value.sum())    # value includes the other symbols
            price = float(mine.price.max()) if len(mine) else _last_close(_norm_sym(prim))
            if price and price > 0:
                rec_qty = max(float(np.trunc(target / price)), 0.0) if expo <= 0 else (
                        qty + max(float(np.trunc((target - value) / price)), -qty)
                )
            else:
                price, rec_qty = np.nan, np.nan
            others = sorted(set(d.symbol[d.key != _norm_sym(prim)]))
            add(sl.label, prim + (f" (+ {', '.join(others)})" if others else ""), price, qty, value, rec_qty, target)
            continue
        if model is None:
            continue
        held = d.groupby("key").agg(qty=("qty", "sum"), value=("value", "sum"), price=("price", "max"))
        price = model.price.astype(float).copy()
        price.update(held.price[held.price > 0])                         # Kite price wins over the log price
        model_val = model.qty * price
        total = model_val.sum() + cash                                   # keeps the model's cash share in cash
        for sym in sorted(set(model.index) | set(held.index)):
            px = float(price[sym]) if sym in price.index else float(held.price[sym])
            rec_val = base_target * model_val.get(sym, 0.0) / total if total > 0 else 0.0
            add(sl.label, sym, px, float(held.qty.get(sym, 0)), float(held.value.get(sym, 0.0)),
                float(np.floor(rec_val / px)) if px > 0 else 0.0, rec_val)
    return pd.DataFrame(rows)


def _run_basis() -> str | None:
    """First order date in the latest orders file: tells runs with different start dates apart."""
    f = _orders_file()
    d = pd.read_csv(f, usecols=["date"]).date if f else []
    return str(min(d))[:10] if len(d) else None


def _build_snapshot(weights: dict, capital: float, det: pd.DataFrame | None) -> dict:
    """Compute and freeze a recommended portfolio snapshot at the current timestamp."""
    det = _empty_holdings() if det is None else det
    model, cash, as_of, _ = _momentum_model()
    reco = recommended_holdings(det, model, cash, weights, capital)

    mom_cash_alloc = 0.0                       # unallocated momentum cash
    if model is not None:
        held = det[det.sleeve == "MOMENTUM"].assign(key=lambda x: x.symbol.map(_norm_sym)).groupby("key").agg(
            price=("price", "max"))
        px = model.price.astype(float).copy()
        px.update(held.price[held.price > 0])
        total_model = float((model.qty * px).sum() + cash)
        if total_model > 0:
            mom_cash_alloc = capital * weights["MOMENTUM"] / 100.0 * cash / total_model

    items = []
    for _, r in reco.iterrows():
        qty = float(r["Recommended qty"]) if pd.notna(r["Recommended qty"]) else 0.0
        if qty <= 0:
            continue
        px = float(r["Price"]) if pd.notna(r["Price"]) else 0.0
        items.append({"sleeve": r["Sleeve"], "symbol": r["Symbol"],
                      "norm_sym": _norm_sym(str(r["Symbol"]).split(" (")[0]),      # strip " (+ ...)" suffix
                      "rec_qty": qty, "rec_price": px, "init_value": qty * px})
    return {"basis": _run_basis(), "rebalanced_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "signal_as_of": f"{as_of:%Y-%m-%d}" if as_of is not None else None,
            "capital": capital, "weights": weights, "cash_value": round(mom_cash_alloc, 2), "items": items}


def _live_price_map(det: pd.DataFrame | None) -> dict[str, float]:
    """Map normalised symbol -> latest price from Kite holdings."""
    if det is None or det.empty:
        return {}
    g = det.assign(key=det.symbol.map(_norm_sym)).groupby("key")["price"].max()
    return {k: float(v) for k, v in g.items() if pd.notna(v) and v > 0}


def _empty_holdings() -> pd.DataFrame:
    return pd.DataFrame(columns=_HOLD_COLS)


def _kite_holdings():
    """Kite holdings tagged by sleeve, or None when they have not been fetched."""
    ah = st.session_state.get("all_holdings")
    if not ah:
        return None
    excluded = {x.upper() for x in (getattr(st.session_state, "excluded_symbols", None) or set())}
    return holdings_by_sleeve(ah, bool(st.session_state.sw_t1), excluded)


# ----------------------------------------------------------------------------
# rendering helpers
# ----------------------------------------------------------------------------
_CSS = """
<style>
.eet-sub {color:#6b7280; font-size:0.9rem; margin:-0.4rem 0 0.8rem 0;}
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
td.sw-put.sw-pos, td.sw-call.sw-pos, td.sw-combo.sw-pos {color:#15803d;}
td.sw-put.sw-neg, td.sw-call.sw-neg, td.sw-combo.sw-neg {color:#b91c1c;}
.sw-avg td {font-weight:700; border-top:2px solid rgba(128,128,128,.6);}
</style>
"""


def _section(title: str):
    st.markdown(f'<div class="sw-sec">{title}</div>', unsafe_allow_html=True)


def _html_table(header: list[tuple[str, str]], rows: list[list[tuple[str, str]]],
                extra_row_cls: dict | None = None) -> str:
    h = "".join(f'<th class="{c}">{t}</th>' for t, c in header)
    body = "".join(
        f'<tr class="{(extra_row_cls or {}).get(i, "")}">' + "".join(f'<td class="{c}">{t}</td>' for t, c in r) + "</tr>"
        for i, r in enumerate(rows))
    return f'<div class="sw-wrap"><table class="sw-tbl"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table></div>'


_COL_CLS = {"PUT": "sw-put", "CALL": "sw-call", "COMBO": "sw-combo"}
_PERF_COLS = [s.key for s in SLEEVES] + ["PUT", "CALL", "COMBO", "BENCHMARK"]
_PERF_LABELS = {**LABEL, "PUT": "PUT -10%", "CALL": "CALL +3.5%", "COMBO": "COMBO", "BENCHMARK": "BENCHMARK"}


def _perf_html(perf: pd.DataFrame, proxied: set, weights: dict, put_w: float, call_w: float, show_all: bool) -> str:
    header = [("YEAR", "")] + [(_PERF_LABELS[c], "sw-h" if c in weights else _COL_CLS.get(c, "")) for c in _PERF_COLS]
    w_of = {**{k: f"{v:g}" for k, v in weights.items()}, "PUT": f"{put_w:g}", "CALL": f"{call_w:g}",
            "COMBO": f"{sum(weights.values()):g}"}
    rows = [[("WEIGHT %", "sw-w")] + [(w_of.get(c, ""), "sw-w") for c in _PERF_COLS]]

    this_year = date.today().year
    for y, r in (perf if show_all else perf[perf.index >= HIDE_BEFORE]).iterrows():
        line = [(f"{y} YTD" if y == this_year else str(y), "")]
        for c in _PERF_COLS:
            cls = [_COL_CLS.get(c, ""), sign_cls(r[c]), "sw-proxy" if (y, c) in proxied else ""]
            line.append((pct(r[c]), " ".join(x for x in cls if x)))
        rows.append(line)

    avg = perf.mean(numeric_only=True)
    rows.append([("AVG (all yrs)", "")] + [
        (pct(avg[c]), " ".join(x for x in (_COL_CLS.get(c, ""), sign_cls(avg[c])) if x)) for c in _PERF_COLS])
    return _html_table(header, rows, {len(rows) - 1: "sw-avg"})


# ----------------------------------------------------------------------------
# page sections
# ----------------------------------------------------------------------------
def _controls():
    c1, _ = st.columns([2, 6])
    c1.number_input("Portfolio value (₹)", min_value=0.0, step=100_000.0, format="%.0f", key="sw_capital")


def _performance_header():
    """PAST PERFORMANCE title with the backtest controls on its right (runs before the CALL series and the
    table are computed, so both already see the fresh results)."""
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
    d1, d2 = st.columns(8)[:2]
    start = d1.date_input("Backtest start", date(2018, 1, 1), min_value=date(2005, 1, 1), key="sw_bt_start")
    end = d2.date_input("Backtest end", date.today(), min_value=date(2005, 1, 1), key="sw_bt_end")
    if go:
        if start >= end:
            st.error("Backtest start must be before the end date.")
        else:
            _run_all([s for s in SLEEVES if s.label in picked], "backtest", f"{start}", f"{end}")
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
    if not _yearly_file("NIFTYBEES").exists():
        st.info("No cached results yet — press **Run backtests**.")
        return
    perf, proxied = build_perf(weights, put_w, call_series)
    st.markdown(_perf_html(perf, proxied, weights, put_w, call_w, True), unsafe_allow_html=True)
    st.caption("Grey cell = no data for that year, proxy used (METALIETF & MODEFENCE → NIFTYBEES, "
               "SILVERBEES → GOLDBEES). PUT = premium lost each year. "
               "COMBO = Σ weight × return + CALL; CALL is added in portfolio % points as in your sheet. "
               "BENCHMARK = NIFTYBEES buy & hold.")
    reports = {s.label: OUT / "backtest" / s.key / "report.txt" for s in SLEEVES}
    reports = {k: f for k, f in reports.items() if f.exists()}
    if reports:
        pick = st.selectbox("Backtest report", list(reports), key="sw_bt_report")
        st.code(reports[pick].read_text(), language=None)


def _recommended_snapshot(weights: dict):
    """Recommended Portfolio tracker: recommendation date, initial vs current value, manual REBALANCE NOW."""
    title_col, btn_col = st.columns([6, 2])
    with title_col:
        _section("RECOMMENDED PORTFOLIO  (model snapshot & live value)")
    with btn_col:
        st.write("")
        rebalance_clicked = st.button(
            "⚖️ REBALANCE NOW", type="primary", **_STRETCH,
            help="Locks the current target weights, portfolio capital, and latest momentum basket as the active recommendation.")

    det = _kite_holdings()
    snap = _read_json(SNAPSHOT_FILE)
    # monthly: take a fresh snapshot once the orders log is newer than the saved one
    as_of = _momentum_model()[2]
    new_month = (snap is not None and as_of is not None
                 and (f"{as_of:%Y-%m-%d}" > str(snap.get("signal_as_of") or "") or snap.get("basis") != _run_basis()))
    new_month = new_month or (snap is not None and (snap.get("capital") != float(st.session_state.sw_capital)
                                                    or snap.get("weights") != weights))
    if rebalance_clicked or snap is None or new_month:
        snap = _build_snapshot(weights, float(st.session_state.sw_capital), det)
        _write_json(SNAPSHOT_FILE, snap, 2)
        if rebalance_clicked or new_month:
            st.toast(f"Portfolio rebalanced as of {snap['rebalanced_at']}", icon="✅")

    items, cash_val = snap.get("items", []), float(snap.get("cash_value", 0.0))
    if not items and cash_val == 0:
        st.info("No positions in the recommended snapshot yet. Ensure backtests are run and click **REBALANCE NOW**.")
        return

    live_prices = _live_price_map(det)
    rows = []
    for it in items:
        qty, rec_px = float(it["rec_qty"]), float(it["rec_price"])
        # price: live Kite LTP -> latest close in benchmark_prices -> locked recommendation price
        cur_px = live_prices.get(it["norm_sym"]) or _last_close(it["norm_sym"]) or rec_px
        init_v, cur_v = qty * rec_px, qty * cur_px
        rows.append({"Sleeve": it["sleeve"], "Symbol": it["symbol"], "Qty": qty, "Rec Price": rec_px,
                     "Current Price": cur_px, "Initial ₹": init_v, "Current ₹": cur_v, "P&L ₹": cur_v - init_v,
                     "P&L %": (cur_px / rec_px - 1.0) * 100.0 if rec_px > 0 else 0.0})
    df = pd.DataFrame(rows)

    init_total = (df["Initial ₹"].sum() if not df.empty else 0.0) + cash_val
    curr_total = (df["Current ₹"].sum() if not df.empty else 0.0) + cash_val
    total_pnl = curr_total - init_total
    m = st.columns(4)
    m[0].metric("Recommendation Date", snap.get("rebalanced_at", "—"),
                delta=f"Signals: {snap['signal_as_of']}" if snap.get("signal_as_of") else None, delta_color="off")
    m[1].metric("Initial Recommended Value", inr(init_total))
    m[2].metric("Current Portfolio Value", inr(curr_total),
                delta=f"{inr(total_pnl, sign=True)} ({(curr_total / init_total - 1) * 100 if init_total > 0 else 0.0:+.2f}%)")
    m[3].metric("Positions / Model Cash", f"{len(df)} holdings",
                delta=f"Cash: {inr(cash_val)}" if cash_val > 0 else "Fully invested", delta_color="off")

    if not df.empty:
        if st.toggle("Recommended Portfolio Holdings Breakdown", key="sw_show_breakdown"):
            _show(df, {"Qty": "%d", "Rec Price": "%.2f", "Current Price": "%.2f", "Initial ₹": "%.0f",
                       "Current ₹": "%.0f", "P&L ₹": "%.0f", "P&L %": "%.2f%%"}, pnl=("P&L ₹", "P&L %"), key="sw_tbl_snapshot")
            st.caption("Current Value prices locked quantities using live Kite LTP where available, "
                       "falling back to the latest close in benchmark_prices.")


def _recommended(weights) -> pd.DataFrame:
    _section("RECOMMENDED PORTFOLIO HOLDINGS  (vs existing Kite holdings)")
    capital = float(st.session_state.sw_capital)
    det = _kite_holdings()
    loaded = det is not None
    if not loaded:
        st.info("Kite holdings not loaded, so only the recommendation is shown. "
                "Go to Setup and click 'Fetch Holdings' to see the difference.")
        det = _empty_holdings()

    model, cash, as_of, problem = _momentum_model()
    if problem:
        st.warning(f"MOMENTUM 40 is left out: {problem}")
    reco = recommended_holdings(det, model, cash, weights, capital)

    if model is not None:
        st.caption(f"Momentum basket: {len(model)} stocks, rebuilt from orders up to {as_of:%d %b %Y}.")
        f_sum = _momentum_file("rebalances")
        if f_sum:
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
    _show(view, {"Price": "%.2f", **dict.fromkeys(("Kite qty", "Recommended qty", "Diff qty"), "%d"),
                 **dict.fromkeys(("Kite ₹", "Recommended ₹", "Diff ₹"), "%.0f"),
                 **dict.fromkeys(("Kite %", "Recommended %"), "%.2f%%")}, side=("Action",) if loaded else (), key="sw_tbl_reco")
    st.caption("Diff = recommended − Kite. ETF sleeves scale target allocation by their signal's target exposure "
               "(0% invested signal = stay in cash). Momentum stocks you hold that are not in the basket show as SELL.")
    return reco


def _holdings_fill(weights, reco: pd.DataFrame | None = None):
    _section("HOLDINGS vs TARGET  (filled quantity from Kite)")
    _sleeve_fill(weights, float(st.session_state.sw_capital), reco=reco)


def _sleeve_fill(weights, capital, reco: pd.DataFrame | None = None):
    det = _kite_holdings()
    if det is None:
        st.info("Holdings not loaded. Go to Setup and click 'Fetch Holdings'.")
        return

    with st.expander("Symbols per sleeve (comma-separated — add more as needed)"):
        for col, sl in zip(st.columns(len(ETF_SLEEVES)), ETF_SLEEVES):
            col.text_input(sl.label, key=f"sw_sym_{sl.key}")
        st.caption("MOMENTUM 40 = every other holding in the account(s) (minus the excluded symbols).")
        st.checkbox("Count T+1 quantity (bought, not yet settled) as filled", key="sw_t1")

    if det.empty:
        st.warning("No holdings with quantity found.")
        return

    if reco is None:
        model, cash, _, _ = _momentum_model()
        reco = recommended_holdings(det, model, cash, weights, capital)

    rows = []
    for sl in SLEEVES:
        d = det[det.sleeve == sl.key]
        r_sl = reco[reco["Sleeve"] == sl.label] if (reco is not None and not reco.empty) else pd.DataFrame()
        has_reco = not r_sl.empty
        rec_qty = float(r_sl["Recommended qty"].dropna().sum()) if has_reco and r_sl["Recommended qty"].notna().any() else np.nan
        kite_qty = float(r_sl["Kite qty"].dropna().sum()) if has_reco and r_sl["Kite qty"].notna().any() else float(d.qty.sum())
        rec_val = float(r_sl["Recommended ₹"].sum()) if has_reco else capital * weights[sl.key] / 100
        kite_val = float(r_sl["Kite ₹"].sum()) if has_reco else float(d.value.sum())

        value, target = float(d.value.sum()), capital * weights[sl.key] / 100
        rem_rs = (rec_val - kite_val) if has_reco else (target - value)
        qty_to_buy = max(rec_qty - kite_qty, 0.0) if (has_reco and pd.notna(rec_qty)) else np.nan

        row = {"Sleeve": sl.label, "Holding": "", "Value ₹": value, "Target ₹": target,
               "Filled %": value / target * 100 if target else np.nan, "Remaining ₹": rem_rs,
               "Qty to buy": qty_to_buy}
        if sl.key == "MOMENTUM":
            row["Holding"] = f"{len(d)} stocks"
        else:
            row["Holding"] = " · ".join(f"{r.symbol} {r.qty:,.0f}" for r in d.itertuples()) or "— none —"
            prim = (_sym_list(st.session_state.get(f"sw_sym_{sl.key}", "")) or [""])[0]
            if pd.notna(qty_to_buy) and qty_to_buy > 0 and prim:
                row["Holding"] += f"   (buy {prim})"
        rows.append(row)
    summ = pd.DataFrame(rows)

    tot_v, tot_t = summ["Value ₹"].sum(), summ["Target ₹"].sum()
    m = st.columns(4)
    m[0].metric("Total holdings", inr(tot_v))
    m[1].metric("Total target", inr(tot_t))
    m[2].metric("Filled", f"{tot_v / tot_t * 100:.1f} %" if tot_t else "—")
    m[3].metric("Remaining to deploy", inr(tot_t - tot_v))

    _show(summ, key="sw_tbl_fill", fmt={"Value ₹": "%.0f", "Target ₹": "%.0f", "Remaining ₹": "%.0f"},
          cfg={"Filled %": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
               "Qty to buy": st.column_config.NumberColumn(
                   format="%d", help="max(Recommended qty − Kite qty, 0) from RECOMMENDED PORTFOLIO HOLDINGS")})
    st.caption("Remaining ₹ = Recommended ₹ − Kite ₹ (negative = above recommended target). "
               "Qty to buy = max(Recommended qty − Kite qty, 0) from RECOMMENDED PORTFOLIO HOLDINGS.")

    if st.toggle("Holding detail (per symbol, per account)", key="sw_show_detail"):
        pick = st.multiselect("Sleeve", list(LABEL.values()), default=list(LABEL.values()), key="sw_hold_pick")
        dd = det.assign(sleeve=det.sleeve.map(LABEL))
        dd = dd[dd.sleeve.isin(pick)].sort_values(["sleeve", "value"], ascending=[True, False])
        _show(dd, {"qty": ("total qty", "%d"), "price": "%.2f", "value": ("value ₹", "%.0f"), "avg_cost": "%.2f"}, key="sw_tbl_detail")


def _order_detail_with_remaining(orders: pd.DataFrame, pick_date: str) -> pd.DataFrame:
    """ORDER DETAIL for `pick_date`, with post-trade remaining qty/amount; carried-over positions with no
    BUY/SELL that day are listed as HOLD."""
    o = orders.copy()
    o.columns = [str(c).lower() for c in o.columns]
    sym_col = next((c for c in ("symbol", "nse_symbol", "tradingsymbol", "ticker") if c in o.columns), None)
    if sym_col is None:
        raise ValueError(f"no symbol column in orders file (columns: {', '.join(o.columns)})")

    o["order_dt"] = pd.to_datetime(o["date"]).dt.normalize()
    o["order_day"] = o["order_dt"].dt.strftime("%Y-%m-%d")
    o["norm_sym"] = o[sym_col].map(_norm_sym)
    for c in ("qty", "price", "cost"):
        o[c] = pd.to_numeric(o[c], errors="coerce").fillna(0.0) if c in o.columns else 0.0

    target_ts = pd.Timestamp(pick_date).normalize()
    upto = o[o["order_dt"] <= target_ts].sort_values("order_dt", kind="stable")

    def delta(r):
        side = str(r.side).upper()
        return r.qty if side == "BUY" else -r.qty if side == "SELL" else 0.0

    last_px: dict[str, float] = {}               # latest price / raw symbol up to the picked date
    raw_sym: dict[str, str] = {}
    for r in upto.itertuples(index=False):
        raw_sym[r.norm_sym] = str(getattr(r, sym_col))
        if r.price > 0:
            last_px[r.norm_sym] = float(r.price)

    cur_qty: dict[str, float] = {}               # running quantity strictly before the picked date
    for r in upto[upto["order_dt"] < target_ts].itertuples(index=False):
        cur_qty[r.norm_sym] = cur_qty.get(r.norm_sym, 0.0) + delta(r)

    records, traded = [], set()
    for r in upto[upto["order_day"] == pick_date].itertuples(index=False):   # replay the picked day
        s = r.norm_sym
        traded.add(s)
        cur_qty[s] = cur_qty.get(s, 0.0) + delta(r)
        px = float(r.price) if r.price > 0 else last_px.get(s, 0.0)
        rem = max(cur_qty[s], 0.0)
        rec = {c: getattr(r, c) for c in orders.columns if hasattr(r, c)}
        rec.update(date=pick_date, side=str(r.side).upper(), qty=float(r.qty), price=px, value=float(r.qty) * px,
                   remaining_qty=rem, remaining_amount=rem * px)
        records.append(rec)

    for s, q in sorted(cur_qty.items()):          # carried-over positions that did not trade that day
        if s not in traded and q > 1e-6:
            px = last_px.get(s, 0.0)
            records.append({"date": pick_date, sym_col: raw_sym.get(s, s), "side": "HOLD", "qty": 0.0, "price": px,
                            "value": 0.0, "cost": 0.0, "cash_after": np.nan, "remaining_qty": q,
                            "remaining_amount": q * px})
    return pd.DataFrame(records)


def _orders():
    f_sum, f_ord = _momentum_file("rebalances"), _momentum_file("orders")
    _section("ORDERS SUMMARY")
    if not f_sum:
        st.info("Run the MOMENTUM 40 backtest to get the rebalance log.")
    else:
        s = pd.read_csv(f_sum, parse_dates=["date"]).sort_values("date")
        if not st.checkbox("Show full history", value=False, key="sw_sum_full") and (s.event == "EXIT").any():
            s = s.loc[s.index >= s.index[s.event == "EXIT"][-1]]       # from the latest EXIT onwards
        _show(s.assign(date=s.date.dt.strftime("%Y-%m-%d")),
              {"target_expo": "%.3f", **dict.fromkeys(("value_before", "value_after", "invested", "cash"), "%.0f"),
               "n_positions": "%d"}, key="sw_tbl_rebalances")

    _section("ORDER DETAIL")
    if not f_ord:
        return
    o = pd.read_csv(f_ord, parse_dates=["date"]).sort_values("date")
    if o.empty:
        st.caption("No orders.")
        return
    pick = st.selectbox("Order date", sorted(o.date.dt.strftime("%Y-%m-%d").unique(), reverse=True), index=0,
                        key="sw_ord_date")
    d = _order_detail_with_remaining(o, pick)

    b, s_, h_ = d[d.side == "BUY"], d[d.side == "SELL"], d[d.side == "HOLD"]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Buy orders", f"{len(b)}", inr(b.value.sum()))
    m2.metric("Sell orders", f"{len(s_)}", inr(s_.value.sum()))
    m3.metric("Hold positions", f"{len(h_)}", inr(h_.remaining_amount.sum()))
    m4.metric("Total remaining ₹", inr(d.remaining_amount.sum()))

    _show(d, {"qty": "%d", "price": "%.2f", "value": ("value (₹)", "%.0f"), "remaining_qty": ("remaining qty", "%d"),
              "remaining_amount": ("remaining amount (₹)", "%.0f"), "cost": "%.2f", "cash_after": "%.0f"},
          side=("side",), key=f"sw_tbl_orders_{pick}")
    st.download_button("⬇ Download orders (CSV)", d.to_csv(index=False).encode(),
                       file_name=f"orders_{pick}.csv", mime="text/csv")


PUT_SLEEVES = ("METALIETF", "NIFTYBEES", "MOMENTUM", "MODEFENCE")     # hedge what is invested
CALL_SLEEVES = ("METALIETF", "NIFTYBEES", "MOMENTUM")                 # replace what was exited to cash


def _exposure_split(keys, key: str) -> pd.DataFrame:
    """Sleeve allocation split into invested / cash by the strategy's current exposure. Shows the table."""
    rows, missing = [], []
    for sl in (x for x in SLEEVES if x.key in keys):
        try:
            expo = min(max(float(_sleeve_signal(sl)["expo_now"]), 0.0), 1.0)
        except Exception:
            missing.append(sl.label)
            continue
        alloc = _sleeve_capital(sl)
        rows.append({"Sleeve": sl.label, "Allocation ₹": alloc, "Invested %": expo * 100,
                     "Invested ₹": alloc * expo, "Cash ₹": alloc * (1 - expo)})
    if missing:
        st.warning(f"No signal for {', '.join(missing)}, so the total below leaves it out.")
    df = pd.DataFrame(rows, columns=["Sleeve", "Allocation ₹", "Invested %", "Invested ₹", "Cash ₹"])
    _show(df, {"Allocation ₹": "%.0f", "Invested %": "%.0f%%", "Invested ₹": "%.0f", "Cash ₹": "%.0f"},
          key=key, filters=False)
    return df


def _lots(amount: float, spot: float, lot: int) -> tuple[float, int]:
    """(exact lots for `amount` of NIFTY, nearest whole lots)."""
    exact = amount / (spot * lot)
    return exact, int(exact + 0.5)


def _lot_note(amount: float, spot: float, lot: int) -> None:
    exact, whole = _lots(amount, spot, lot)
    if amount > 0 and whole == 0:
        st.warning(f"{inr(amount)} is only {exact:.2f} of a lot. One lot is {inr(spot * lot)} of NIFTY, "
                   f"{spot * lot / amount:.1f}× the amount.")
    elif amount > 0:
        st.caption(f"Exact size {exact:.2f} lots; {whole} lot(s) cover {whole * spot * lot / amount:.0%}.")


def _put_slot(put_w):
    _section("PUT -10%  (insurance — slot only)")
    capital, lot = float(st.session_state.sw_capital), int(st.session_state.sw_lot)
    invested = float(_exposure_split(PUT_SLEEVES, "sw_tbl_put_split")["Invested ₹"].sum())
    try:
        d, spot = _nifty_spot()
    except Exception as e:
        st.warning(f"Could not read NIFTY spot from benchmark_prices: {e}")
        return
    if spot is None:
        return
    otm = float(st.session_state.sw_put_otm)
    lots = _lots(invested, spot, lot)[1]
    c = st.columns(5)
    c[0].metric("Invested amount to hedge", inr(invested))
    c[1].metric(f"Strike (−{otm:g}%)", f"{_strike(spot, -otm):,.0f} PE", help=f"NIFTY {spot:,.2f} on {d:%d %b %Y}")
    c[2].metric("Lots to buy", f"{lots}", help=f"{lots * lot} qty")
    c[3].metric("NIFTY value covered", inr(lots * lot * spot))
    c[4].metric(f"Premium budget ({put_w:g}%)", inr(capital * put_w / 100))
    _lot_note(invested, spot, lot)
    st.caption("Invested = sleeve allocation × the strategy's invested %. Gold, silver and cash are excluded. "
               "Bought manually; PAST PERFORMANCE assumes the premium is lost (−100%).")


def _call_planner(call_w):
    _section("CALL +3.5%  — trade planner")
    capital = float(st.session_state.sw_capital)
    with st.expander("Call parameters"):
        p1, p2, p3, p4 = st.columns(4)
        p1.number_input("Lot size (qty)", 1, 1000, step=1, key="sw_lot")
        p2.number_input("Strike above spot %", 0.0, 20.0, step=0.5, key="sw_otm")
        p3.number_input("Premium % of spot", 0.0, 5.0, step=0.05, format="%.2f", key="sw_prem")
        p4.number_input("CALL value (₹, 0 = cash from exits)", 0.0, step=100_000.0, format="%.0f",
                        key="sw_call_notional")
    lot, otm, prem = int(st.session_state.sw_lot), float(st.session_state.sw_otm), float(st.session_state.sw_prem)
    cash = float(_exposure_split(CALL_SLEEVES, "sw_tbl_call_split")["Cash ₹"].sum())
    value = float(st.session_state.sw_call_notional) or cash
    notional = float(st.session_state.sw_call_notional) or capital      # sizes the history table below

    d = spot = strike_now = None
    try:
        d, spot = _nifty_spot()
    except Exception as e:
        st.warning(f"Could not read NIFTY spot from benchmark_prices: {e}")
    if spot is not None:
        strike_now = _strike(spot, otm)
        lots_now = _lots(value, spot, lot)[1]
        c = st.columns(5)
        c[0].metric("Cash from exits" if value == cash else "CALL value", inr(value))
        c[1].metric(f"Strike (+{otm:g}%)", f"{strike_now:,.0f} CE", help=f"NIFTY {spot:,.2f} on {d:%d %b %Y}")
        c[2].metric("Lots to buy", f"{lots_now}", help=f"{lots_now * lot} qty")
        c[3].metric("Estimated premium", inr(lots_now * lot * spot * prem / 100))
        c[4].metric(f"Premium budget ({call_w:g}%)", inr(capital * call_w / 100))
        if value <= 0:
            st.info("Nothing has been exited to cash, so there is no CALL to buy.")
        _lot_note(value, spot, lot)

    try:
        raw = _call_trades_raw()
    except Exception as e:
        st.warning("Could not build the call trades — run the MOMENTUM 40 backtest first so "
                   f"`portfolio_orders.csv` exists in the project root. ({e})")
        return
    if raw.empty:
        st.info("No EXIT / SELL orders found in portfolio_orders.csv.")
        return

    df = plan_calls(raw, notional, lot, otm, prem)
    if strike_now is not None:                      # open trades: strike off the latest NIFTY, like the PUT
        df.loc[df.status == "OPEN", "strike"] = strike_now
    open_ = df[df.status == "OPEN"]

    st.markdown("**All call trades**")
    t = (open_ if st.checkbox("Open only", value=False, key="sw_call_open") else df).sort_values(
        "entry_date", ascending=False)
    view = pd.DataFrame({
        "Signal date": t.entry_date.dt.strftime("%Y-%m-%d"), "Status": t.status, "NIFTYBEES": t.entry_close,
        "NIFTY": t.nifty_close, "Strike CE": t.strike, "Lots": t.lots, "Qty": t.qty, "Premium/unit": t.prem_unit,
        "Premium ₹": t.prem_rs, "Exit date": t.expiry.dt.strftime("%Y-%m-%d") + np.where(t.expiry_est, " (est.)", ""),
        "NIFTYBEES chg %": t.chg_pct, "Net P&L %": t.net_pct, "Net P&L ₹": t.net_rs})
    _show(view, {"NIFTYBEES": "%.2f", "NIFTY": "%.2f", "Strike CE": "%.0f", "Lots": "%d", "Qty": "%d",
                 "Premium/unit": "%.1f", "Premium ₹": "%.0f", "NIFTYBEES chg %": "%.2f", "Net P&L %": "%.2f",
                 "Net P&L ₹": "%.0f"}, pnl=("Net P&L %", "Net P&L ₹", "NIFTYBEES chg %"), key="sw_tbl_calls")

    with st.expander("Yearly summary (same as the call_entries view)"):
        _show(call_yearly(df, otm), hide_index=False, filters=False, key="sw_tbl_call_year")
    st.caption(f"Model: buy a call {otm:g}% above NIFTY on the day of the momentum EXIT signal, hold "
               f"{CALL_HOLD_DAYS} trading days; premium assumed {prem:g}% of spot. Pays only if NIFTYBEES gains more "
               f"than {otm:g}%. Lots = notional ÷ (NIFTY × {lot}). Open trades show the strike "
               f"{otm:g}% above the latest NIFTY; closed trades keep the signal-day strike. Check the live option price before ordering.")


# ----------------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------------
def render():
    st.markdown(_CSS, unsafe_allow_html=True)
    inject_portfolio_css()                      # .portfolio-data-card used by the signal / call cards
    _init_state()

    st.subheader("Swing Trading — Portfolio Management")
    st.markdown('<div class="eet-sub">Today\'s ENTRY / EXIT signals, target portfolio, past performance, '
                'recommended holdings, momentum orders and the call / put overlay.</div>', unsafe_allow_html=True)

    _controls()
    weights, put_w, call_w = _target_portfolio()
    _todays_signals()
    _performance_header()
    _past_performance(weights, put_w, call_w, _call_series("backtest"))   # CALL yearly total feeds the CALL column
    _recommended_snapshot(weights)
    reco = _recommended(weights)
    _holdings_fill(weights, reco=reco)
    _orders()
    _put_slot(put_w)
    _call_planner(call_w)
    _save_state()


if __name__ == "__main__":
    st.set_page_config(page_title="Swing Trading", layout="wide")
    render()