#!/usr/bin/env python3
"""
PYTHONPATH=. python promotion/momentum.py NIFTYBEES --p_caps nifty50 --p_top_n 44 --p_sel_mode ensemble --p_ens_turnover 0.80 --p_mom_days 50 --p_mom_wt value
momentum stock portfolio.

Usage:
    python momentum.py NIFTYBEES [--start 2024-01-01] [--end 2026-12-05]
                                                         [--capital 1000000]
                                                         [--p_lookback_cal_days 320] [--p_caps nifty50]
                                                         [--p_top_n 45] [--p_sel_mode ensemble]
                                                         [--p_ens_turnover 0.75] [--p_mom_days 50]
                                                         [--p_mom_wt value]

FLOW
----
1. NIFTYBEES is NEVER bought.  It is only a signal source: the staggered ENTRY / EXIT
   logic in nifty_backtest_4.py is run on the NIFTYBEES file and tells us what fraction
   of the capital should be in the market (the benchmark exposure %).
2. The money is invested in the stocks returned by the DB function ip_w_on(...),
   in proportion to their weights.
3. Rebalance every REBALANCE_DAYS (30) calendar days.  Whenever a benchmark ENTRY or EXIT
   happens, the stock book is re-sized + re-weighted that day, and the 30-day rebalance
   clock restarts from that day (i.e. the due rebalance is pushed out by 30 more days).
4. On every ENTRY / EXIT / rebalance:
        target equity  = benchmark exposure % x total portfolio value
        target per stock = target equity x weight
   and BUY / SELL orders are generated to reach those targets (SELLs first, BUYs after).

TIMING
------
The benchmark signal is generated on the close of day s and executes at the open of the
next trading day t.  Weights are requested "as of" s; the DB returns exec_dt (= t) and
pxo (open price on t), and all stock orders are filled at pxo.

COSTS / CASH   (same as benchmark.py)
    STT 0.11 % on BUY and SELL turnover, Rs 20 per SELL order (per stock),
    idle cash earns 6.5 % p.a. accrued daily on calendar days.
"""
import argparse
import hashlib
import math
import os
import pickle
import sys
import warnings

import numpy as np
import pandas as pd

import benchmark as nb

# ------------------------------ parameters ---------------------------------
CAPITAL = 1_000_0000.0
CASH_RATE = nb.CASH_RATE
STT = nb.STT
SELL_FEE = nb.SELL_FEE
REBALANCE_DAYS = 30                      # calendar days

# ip_w_on(p_exec_dt, *WEIGHTS_ARGS) =
#   (p_lookback_cal_days, p_caps, p_top_n, p_sel_mode, p_ens_turnover, p_mom_days, p_mom_wt)
WEIGHTS_ARGS = (320, ["nifty50"], 45, "ensemble", 0.75, 50, "value")
# ---------------------------------------------------------------------------


def _lit(v):
    """SQL literal for the simple types used in WEIGHTS_ARGS."""
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_lit(x) for x in v) + "]"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return repr(v)


def weights_sql(day):
    return "SELECT * FROM ip_w_on(%s)" % ", ".join(_lit(a) for a in (day, *WEIGHTS_ARGS))


# ------------------------------ weights from DB -----------------------------
class DBWeights:
    """Fetches (and caches) ip_w_on weights for a day, using utils.db_utils.get_connection()."""

    def __init__(self, conn=None, use_disk_cache=True):
        if conn is None:
            from utils.db_utils import get_connection
            conn = get_connection()
        self.conn = conn
        self._cache = {}
        self._px_cache = {}               # (date, symbol) -> price (None = not found)
        self._hist = {}                   # symbol -> DataFrame[open, close] indexed by date
        self._horizon = None              # (lo, hi) date range of the whole backtest
        self._disk = None
        if use_disk_cache:
            tag = hashlib.md5(repr(WEIGHTS_ARGS).encode()).hexdigest()[:12]
            os.makedirs(".ipw_cache", exist_ok=True)
            self._disk = os.path.join(".ipw_cache", f"weights_{tag}.pkl")
            if os.path.exists(self._disk):
                try:
                    with open(self._disk, "rb") as f:
                        self._cache = pickle.load(f)
                except Exception:
                    self._cache = {}

    def _save(self):
        if self._disk:
            with open(self._disk, "wb") as f:
                pickle.dump(self._cache, f)

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def set_horizon(self, lo, hi):
        """Backtest date range; lets price history be bulk-loaded once per symbol."""
        self._horizon = (pd.Timestamp(lo), pd.Timestamp(hi))

    def get(self, asof):
        key = pd.Timestamp(asof).strftime("%Y-%m-%d")
        if key not in self._cache:
            self._cache[key] = self._normalise(self._query(key), key)
            self._save()
        return self._cache[key]

    def _query(self, day):
        cur = self.conn.cursor()
        try:
            cur.execute(weights_sql(day))
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
        finally:
            cur.close()
        return pd.DataFrame(rows, columns=cols)

    def _load_hist(self, symbols):
        """ONE query for the full backtest range of every symbol not yet in memory."""
        need = [x for x in symbols if x not in self._hist]
        if not need:
            return
        lo, hi = self._horizon
        sql = f"""
            SELECT symbol, d, open, close FROM (
                SELECT
                    CASE WHEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) IS NOT NULL
                          AND UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) <> ''
                         THEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR)))
                         ELSE UPPER(TRIM(CAST(t."Ticker" AS VARCHAR)))
                    END AS symbol,
                    CAST(t."Date" AS DATE) AS d,
                    CAST(t."Open" AS DOUBLE) AS open,
                    CAST(t."Close" AS DOUBLE) AS close,
                    CAST(t."Volume" AS BIGINT) AS volume
                FROM ticker_prices_extended t
                WHERE t."Close" > 0 AND t."Open" > 0 AND t."High" >= t."Low" AND t."Volume" > 0
                  AND CAST(t."Date" AS DATE) <= DATE '{hi:%Y-%m-%d}'
                  AND CAST(t."Date" AS DATE) >= DATE '{lo:%Y-%m-%d}' - 30
            ) q
            WHERE symbol IN ({", ".join(_lit(x) for x in need)})
            QUALIFY row_number() OVER (PARTITION BY symbol, d ORDER BY volume DESC) = 1
        """
        cur = self.conn.cursor()
        try:
            cur.execute(sql)
            rows = cur.fetchall()
        finally:
            cur.close()
        df = pd.DataFrame(rows, columns=["symbol", "d", "open", "close"])
        df["d"] = pd.to_datetime(df["d"])
        for sym, g in df.groupby("symbol"):
            self._hist[str(sym)] = g.set_index("d")[["open", "close"]].sort_index()
        for x in need:                                   # symbols with no rows at all
            self._hist.setdefault(x, pd.DataFrame(columns=["open", "close"], dtype=float))

    def _lookup(self, sym, day):
        """Open on `day`, else last close within the previous 30 days, else None (in memory)."""
        h = self._hist.get(sym)
        if h is None or h.empty:
            return None
        i = h.index.searchsorted(day, side="right") - 1
        if i < 0:
            return None
        d = h.index[i]
        if (day - d).days > 30:
            return None
        return float(h.open.iat[i] if d == day else h.close.iat[i])

    def mark_prices(self, held, asof):
        """{symbol: price} for valuing holdings on `asof`.  No ip_w_on call: uses weights already
        fetched for that day if any, otherwise the in-memory price history."""
        day = pd.Timestamp(asof)
        key = day.strftime("%Y-%m-%d")
        px = {}
        if key in self._cache:
            w = self._cache[key]
            px = dict(zip(w.symbol, w.pxo))
        miss = [x for x in held if x not in px]
        if miss:
            if self._horizon is not None:
                self._load_hist(miss)
                for x in miss:
                    p = self._lookup(x, day)
                    if p is not None:
                        px[x] = p
            else:
                px.update(self._open_prices(miss, asof))
        return px

    def _open_prices(self, symbols, asof):
        """{symbol: price} straight from ticker_prices_extended: the open on `asof`, or the last
        close before it if the stock did not trade that day.  Same symbol rule and sanity filters
        as ip_w_on, but no universe / selection filter (used only for stocks we already hold)."""
        key = pd.Timestamp(asof).strftime("%Y-%m-%d")
        need = [x for x in symbols if (key, x) not in self._px_cache]
        if need:
            sql = f"""
                SELECT symbol, CASE WHEN d = DATE '{key}' THEN open ELSE close END AS px
                FROM (
                    SELECT
                        CASE WHEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) IS NOT NULL
                              AND UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) <> ''
                             THEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR)))
                             ELSE UPPER(TRIM(CAST(t."Ticker" AS VARCHAR)))
                        END AS symbol,
                        CAST(t."Date" AS DATE) AS d,
                        CAST(t."Open" AS DOUBLE) AS open,
                        CAST(t."Close" AS DOUBLE) AS close,
                        CAST(t."Volume" AS BIGINT) AS volume
                    FROM ticker_prices_extended t
                    WHERE t."Close" > 0 AND t."Open" > 0 AND t."High" >= t."Low" AND t."Volume" > 0
                      AND CAST(t."Date" AS DATE) <= DATE '{key}'
                      AND CAST(t."Date" AS DATE) >= DATE '{key}' - 30
                ) q
                WHERE symbol IN ({", ".join(_lit(x) for x in need)})
                QUALIFY row_number() OVER (PARTITION BY symbol ORDER BY d DESC, volume DESC) = 1
            """
            cur = self.conn.cursor()
            try:
                cur.execute(sql)
                found = {str(r[0]): float(r[1]) for r in cur.fetchall()}
            finally:
                cur.close()
            for x in need:
                self._px_cache[(key, x)] = found.get(x)
        return {x: self._px_cache[(key, x)] for x in symbols if self._px_cache.get((key, x)) is not None}

    def with_held(self, w, asof, held):
        """w (from get) plus zero-weight rows, priced from the price table, for held stocks that
        ip_w_on did not return (it only returns the names it currently selects)."""
        have = set(w.symbol)
        miss = [x for x in held if x not in have]
        if not miss:
            return w
        px = self._open_prices(miss, asof)
        if not px:
            return w
        exec_dt = w.exec_dt.iloc[0] if len(w) else pd.Timestamp(asof)
        extra = pd.DataFrame({"symbol": list(px), "w": 0.0, "pxo": list(px.values()), "exec_dt": exec_dt})
        return pd.concat([w, extra], ignore_index=True)

    @staticmethod
    def _pick(cols, names, what, fallback_prefix=None):
        for n in names:
            if n in cols:
                return n
        if fallback_prefix:
            for c in cols:
                if c.startswith(fallback_prefix):
                    return c
        raise KeyError(f"ip_w_on result has no {what} column; columns are {list(cols)}")

    def _normalise(self, raw, day):
        """-> DataFrame[symbol, w, pxo, exec_dt] with weights summing to 1."""
        if raw.empty:
            return pd.DataFrame(columns=["symbol", "w", "pxo", "exec_dt"])
        raw = raw.copy()
        raw.columns = [str(c).lower() for c in raw.columns]
        sym = self._pick(raw.columns, ["symbol", "ticker"], "symbol")
        px = self._pick(raw.columns, ["pxo", "px_open", "open"], "open-price (pxo)")
        w = self._pick(raw.columns, ["w", "weight", "wt", "wgt"], "weight", fallback_prefix="round(")
        out = pd.DataFrame({
            "symbol": raw[sym].astype(str),
            "w": pd.to_numeric(raw[w], errors="coerce"),
            "pxo": pd.to_numeric(raw[px], errors="coerce"),
            "exec_dt": pd.to_datetime(raw["exec_dt"]) if "exec_dt" in raw.columns else pd.NaT,
        })
        # keep every row with a price (needed to value / sell holdings); weight may be 0
        out["w"] = out.w.fillna(0.0).clip(lower=0.0)
        out = out[out.pxo > 0].drop_duplicates("symbol")
        tot = out.w.sum()
        out["w"] = out.w / tot if tot > 0 else out.w
        return out.reset_index(drop=True)


# ------------------------------ benchmark signals ---------------------------
def benchmark_events(df):
    """
    Run the NIFTYBEES strategy (virtual - nothing is invested in it).
    Returns
        events : {exec_date: (kind, exposure_after)}  kind = ENTRY / EXIT
        expo   : Series indexed by date, benchmark exposure at that day's close
    """
    res, trades = nb.backtest(df)
    expo = pd.Series((res.shares * res.c / res.equity).values, index=res.d.values)

    events = {}
    prev = 0.0
    for d, g in trades.groupby("date", sort=True):
        last = g.iloc[-1]
        after = last.shares_after * last.price / (last.cash_after + last.shares_after * last.price)
        events[pd.Timestamp(d)] = ("ENTRY" if after > prev else "EXIT", float(after))
        prev = after
    return events, expo


# ------------------------------ portfolio engine ----------------------------
class Book:
    def __init__(self, capital):
        self.cash = capital
        self.hold = {}            # symbol -> qty
        self.last_px = {}         # symbol -> last known price
        self.orders = []          # executed orders
        self.snaps = []           # one row per rebalance event

    def value(self, px):
        return self.cash + sum(q * px.get(s, self.last_px.get(s, 0.0)) for s, q in self.hold.items())

    def rebalance(self, t, tag, target_expo, w):
        px = dict(zip(w.symbol, w.pxo))
        self.last_px.update(px)
        w = w[w.w > 0]                    # zero-weight names: priced above, but no target
        missing = [s for s in self.hold if s not in px]
        if missing:
            warnings.warn(f"{t.date()}: no price in ip_w_on for held {missing}; using last known price")

        total = self.value(px)
        tgt_val = target_expo * total
        target = {s: int(math.floor(tgt_val * wt / p)) for s, wt, p in zip(w.symbol, w.w, w.pxo)}
        # whole-share flooring leaves cash on the table (expensive stocks, small capital):
        # hand the remaining exposure room back, one share at a time, to the stocks that are
        # furthest below their target value.  Never exceeds target exposure.
        room = tgt_val - sum(target[s] * p for s, p in zip(w.symbol, w.pxo))
        wmap = dict(zip(w.symbol, w.w))
        while True:
            best, best_def = None, 0.0
            for s, wt in wmap.items():
                p = px[s]
                if p * (1 + STT) > room:
                    continue
                deficit = wt * tgt_val - target[s] * p
                if deficit >= p / 2 and deficit > best_def:
                    best, best_def = s, deficit
            if best is None:
                break
            target[best] += 1
            room -= px[best] * (1 + STT)
        # held names that dropped out of the weights are sold completely
        for s in self.hold:
            target.setdefault(s, 0)

        sells, buys = [], []
        for s, tq in target.items():
            cur = self.hold.get(s, 0)
            if tq < cur:
                sells.append((s, cur - tq))
            elif tq > cur:
                buys.append((s, tq - cur))

        # SELLs first
        for s, q in sorted(sells):
            p = px.get(s, self.last_px.get(s))
            if p is None:
                continue
            cost = q * p * STT + SELL_FEE
            self.cash += q * p - cost
            self._set(s, self.hold.get(s, 0) - q)
            self.orders.append((t, tag, "SELL", s, q, p, cost, self.cash))

        # then BUYs.  If cash (incl. STT) is a little short, trim one share at a time from the
        # stock that is furthest above its target value (whole orders are never dropped).
        wmap = dict(zip(w.symbol, w.w))
        buys = dict(buys)
        need = sum(q * px[s] * (1 + STT) for s, q in buys.items())
        while need > self.cash and buys:
            s = max(buys, key=lambda k: (self.hold.get(k, 0) + buys[k]) * px[k] - wmap[k] * tgt_val)
            buys[s] -= 1
            need -= px[s] * (1 + STT)
            if buys[s] == 0:
                del buys[s]
        for s, q in sorted(buys.items()):
            p = px[s]
            cost = q * p * STT
            self.cash -= q * p + cost
            self._set(s, self.hold.get(s, 0) + q)
            self.orders.append((t, tag, "BUY", s, q, p, cost, self.cash))

        after = self.value(px)
        self.snaps.append(dict(date=t, event=tag, target_expo=target_expo, value_before=total,
                               value_after=after, invested=after - self.cash, cash=self.cash,
                               n_positions=len(self.hold)))

    def _set(self, s, q):
        if q > 0:
            self.hold[s] = q
        else:
            self.hold.pop(s, None)


def load_table(conn, table):
    """Whole <table> (e.g. NIFTYBEES) as a DataFrame."""
    cur = conn.cursor()
    try:
        cur.execute(f"select * from {table}")
        rows, cols = cur.fetchall(), [d[0] for d in cur.description]
    finally:
        cur.close()
    return pd.DataFrame(rows, columns=cols)


def load_benchmark(conn, table):
    """Benchmark price series from <table> -> Series(open price) indexed by date."""
    cur = conn.cursor()
    try:
        cur.execute(f"select * from {table}")
        rows, cols = cur.fetchall(), [d[0].lower() for d in cur.description]
    finally:
        cur.close()
    b = pd.DataFrame(rows, columns=cols)
    dcol = next((c for c in ("date", "dt", "trade_date", "price_date", "d") if c in b.columns), None)
    pcol = next((c for c in ("open", "o", "px_open", "pxo", "close", "c", "px_close") if c in b.columns), None)
    if dcol is None or pcol is None:
        raise KeyError(f"{table}: cannot find date/price columns in {list(b.columns)}")
    s = pd.Series(pd.to_numeric(b[pcol]).values, index=pd.to_datetime(b[dcol])).sort_index()
    return s[~s.index.duplicated()]


def run(df, provider, capital=CAPITAL):
    """Returns orders, rebalance log, book and marks {date: portfolio value at that day's open}."""
    df = df.sort_values("d").reset_index(drop=True)
    events, expo = benchmark_events(df)
    book = Book(capital)

    dates = [pd.Timestamp(x) for x in df.d]
    if hasattr(provider, "set_horizon"):
        provider.set_horizon(dates[0], dates[-1])
    # marks = portfolio value at the open of every trading day
    marks = {dates[0]: capital}
    next_rebal = dates[0] + pd.Timedelta(days=REBALANCE_DAYS)
    prev_date = dates[0]

    def act(t, tag, target_expo):
        """Re-size / re-weight the book at t's open.  True if the book was traded."""
        if target_expo <= 0 and not book.hold:
            return True                       # nothing wanted, nothing held: no DB call
        # ip_w_on(t) -> decision on t-1 close, exec_dt = t, pxo = open of t
        w = provider.get(t)
        if w.empty:
            warnings.warn(f"{t.date()}: ip_w_on returned no weights, {tag} skipped")
            return False
        w = provider.with_held(w, t, list(book.hold))
        if w.exec_dt.notna().any() and w.exec_dt.iloc[0] != t:
            warnings.warn(f"{t.date()}: weights exec_dt is {w.exec_dt.iloc[0].date()}, expected {t.date()}")
        book.rebalance(t, tag, target_expo, w)
        return True

    for i in range(1, len(dates)):
        t, sig_day = dates[i], dates[i - 1]

        # cash interest on calendar days elapsed
        days = (t - prev_date).days
        if days > 0 and book.cash > 0:
            book.cash *= (1 + CASH_RATE / 365) ** days
        prev_date = t

        ev = events.get(t)
        if ev is not None or t >= next_rebal:
            tag, target_expo = ev if ev is not None else ("REBAL", float(expo.loc[sig_day]))
            if act(t, tag, target_expo):
                # an ENTRY/EXIT (or a due rebalance) restarts the 30-day clock
                next_rebal = t + pd.Timedelta(days=REBALANCE_DAYS)

        if book.hold:
            px = provider.mark_prices(list(book.hold), t)
            miss = [s for s in book.hold if s not in px]
            if miss:
                warnings.warn(f"{t.date()}: mark uses last known price for {miss}")
        else:
            px = {}
        marks[t] = book.value(px)

    cols = ["date", "event", "side", "symbol", "qty", "price", "cost", "cash_after"]
    return pd.DataFrame(book.orders, columns=cols), pd.DataFrame(book.snaps), book, marks


def yearly_report(marks, bench, capital, orders, label="NIFTYBEES"):
    """Year-by-year + overall stats: portfolio vs <label> buy & hold (same capital, same buy cost).
    Both series are marked at the open of each trading day."""
    m = pd.Series(marks).sort_index()
    start = m.index[0]
    bpx = bench.reindex(bench.index.union(m.index)).ffill()
    p0 = float(bpx.loc[bpx.index > start].iloc[0]) if (bpx.index > start).any() else float(bpx.loc[start])
    q0 = int(capital // (p0 * (1 + STT)))
    bval = (capital - q0 * p0 * (1 + STT)) + q0 * bpx.loc[m.index]
    bval.iloc[0] = capital

    res = pd.DataFrame({"d": m.index, "equity": m.values, "bench": bval.values})
    res["year"] = res.d.dt.year
    odates = pd.to_datetime(orders.date) if len(orders) else pd.Series([], dtype="datetime64[ns]")

    rows, prev_s, prev_b = [], capital, capital
    for y, g in res.groupby("year"):
        s_end, b_end = g.equity.iloc[-1], g.bench.iloc[-1]
        s_ret, b_ret = s_end / prev_s - 1, b_end / prev_b - 1
        rows.append(dict(Year=y,
                         Strategy_pct=s_ret * 100, NIFTY_pct=b_ret * 100,
                         Alpha_pct=(s_ret - b_ret) * 100,
                         Strat_MaxDD_pct=nb.max_dd(g.equity) * 100,
                         NIFTY_MaxDD_pct=nb.max_dd(g.bench) * 100,
                         Trades=int((odates.dt.year == y).sum())))
        prev_s, prev_b = s_end, b_end
    yr = pd.DataFrame(rows)

    yrs = (res.d.iloc[-1] - res.d.iloc[0]).days / 365.25
    cagr = lambda x: (x.iloc[-1] / capital) ** (1 / yrs) - 1
    sr, br = res.equity.pct_change().dropna(), res.bench.pct_change().dropna()
    rf_d = nb.RF / 252
    beta = np.cov(sr, br)[0, 1] / br.var()
    jensen = ((sr.mean() - rf_d) - beta * (br.mean() - rf_d)) * 252
    sharpe = lambda r: (r.mean() - rf_d) / r.std() * np.sqrt(252)
    tot = dict(start=res.d.iloc[0], end=res.d.iloc[-1], yrs=yrs,
               p=res.equity.iloc[-1], b=res.bench.iloc[-1],
               cagr_p=cagr(res.equity), cagr_b=cagr(res.bench),
               jensen=jensen, beta=beta,
               dd_p=nb.max_dd(res.equity), dd_b=nb.max_dd(res.bench),
               sharpe_p=sharpe(sr), sharpe_b=sharpe(br))
    return yr, tot


def add_weight_args(ap):
    """ip_w_on arguments (p_exec_dt is the rebalance date, supplied by the backtest itself)."""
    ap.add_argument("--p_lookback_cal_days", type=int, default=WEIGHTS_ARGS[0])
    ap.add_argument("--p_caps", nargs="+", default=WEIGHTS_ARGS[1])
    ap.add_argument("--p_top_n", type=int, default=WEIGHTS_ARGS[2])
    ap.add_argument("--p_sel_mode", default=WEIGHTS_ARGS[3])
    ap.add_argument("--p_ens_turnover", type=float, default=WEIGHTS_ARGS[4])
    ap.add_argument("--p_mom_days", type=int, default=WEIGHTS_ARGS[5])
    ap.add_argument("--p_mom_wt", default=WEIGHTS_ARGS[6])


def set_weight_args(a):
    global WEIGHTS_ARGS
    WEIGHTS_ARGS = (a.p_lookback_cal_days, list(a.p_caps), a.p_top_n, a.p_sel_mode,
                    a.p_ens_turnover, a.p_mom_days, a.p_mom_wt)


def print_report(label, yr, tot, orders, positions, cash):
    """Year-by-year table + overall stats (same layout as benchmark.py)."""
    print(f"\nYEAR-BY-YEAR  (Alpha = Strategy return - {label}  return, in % points)")
    print(yr.to_string(index=False))
    print("\nOVERALL  %s -> %s (%.1f yrs)" % (tot["start"].date(), tot["end"].date(), tot["yrs"]))
    print(f"  Final value   Strategy Rs {tot['p']:,.0f} | NIFTY Rs {tot['b']:,.0f}")
    print(f"  CAGR          Strategy {tot['cagr_p']*100:.2f}% | NIFTY {tot['cagr_b']*100:.2f}%")
    print(f"  CAGR alpha    {(tot['cagr_p']-tot['cagr_b'])*100:.2f} % pts")
    print(f"  Jensen alpha  {tot['jensen']*100:.2f}% p.a.   beta {tot['beta']:.2f}  (rf {nb.RF*100:.1f}%)")
    print(f"  Max drawdown  Strategy {tot['dd_p']*100:.2f}% | NIFTY {tot['dd_b']*100:.2f}%")
    print(f"  Sharpe        Strategy {tot['sharpe_p']:.2f} | NIFTY {tot['sharpe_b']:.2f}")
    n_buy = int((orders.side == "BUY").sum()) if len(orders) else 0
    n_sell = int((orders.side == "SELL").sum()) if len(orders) else 0
    cost = orders.cost.sum() if len(orders) else 0.0
    print(f"  Orders        {len(orders)}  (buys {n_buy}, sells {n_sell}), total STT+fees Rs {cost:,.0f}")
    print(f"  Positions {positions} | cash Rs {cash:,.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("table", nargs="?", default="NIFTYBEES")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--capital", type=float, default=CAPITAL)
    ap.add_argument("--no_cache", action="store_true", help="ignore/skip the on-disk ip_w_on cache")
    add_weight_args(ap)
    a = ap.parse_args()
    set_weight_args(a)

    provider = DBWeights(use_disk_cache=not a.no_cache)
    try:
        df = load_table(provider.conn, a.table)
        df["d"] = pd.to_datetime(df["d"])
        df = df.sort_values("d")
        if a.start:
            df = df[df.d >= a.start]
        if a.end:
            df = df[df.d <= a.end]
        orders, snaps, book, marks = run(df, provider, a.capital)
        bench = load_benchmark(provider.conn, a.table)
    finally:
        provider.close()

    yr, tot = yearly_report(marks, bench, a.capital, orders, a.table)
    pd.set_option("display.float_format", "{:,.2f}".format, "display.width", 200)
    print("\nREBALANCE / ENTRY / EXIT LOG")
    print(snaps.to_string(index=False) if len(snaps) else "  (none)")
    print_report(a.table, yr, tot, orders, len(book.hold), book.cash)
    orders.to_csv("portfolio_orders.csv", index=False)
    snaps.to_csv("portfolio_rebalances.csv", index=False)
    yr.to_csv("portfolio_yearly.csv", index=False)


if __name__ == "__main__":
    sys.exit(main())
