#!/usr/bin/env python3
"""
PYTHONPATH=. python promotion/regime.py NIFTYBEES --regime-col regime --regime-lag 5 --p_caps nifty50 --p_top_n 44 --p_sel_mode ensemble --p_ens_turnover 0.80 --p_mom_days 50 --p_mom_wt value

Hysteresis regime-switching backtest using `get_connection()` from `utils.db_utils`:
- BEAR mode : the benchmark.py strategy (staggered exit / trend re-entry), traded in NIFTYBEES
- BULL mode : the momentum.py stock portfolio (ip_w_on weights), sized by the same benchmark exposure
- BEAR stays BEAR, switches to BULL only when the regime says BULL
- BULL stays BULL, switches to BEAR only when the regime says BEAR
- SIDEWAYS (or any other / missing label) NEVER switches: whichever mode is active simply carries on
  (the very first mode defaults to BEAR if the first label is not BULL / BEAR)

The regime label of day d is known at the close of d, so by default it is acted on at the open
of d+1 (--regime-lag 1).  --regime-lag 0 acts on it at the open of d itself (look-ahead).

Usage:
    PYTHONPATH=. python promotion/regime.py NIFTYBEES [--regime-col regime] [--regime-lag 1]
                                       [--start 2018-01-01] [--end 2026-12-10]
                                       [--capital 10000000]
                                       [--p_lookback_cal_days 320] [--p_caps nifty50] [--p_top_n 45]
                                       [--p_sel_mode ensemble] [--p_ens_turnover 0.75]
                                       [--p_mom_days 50] [--p_mom_wt value]
"""
import argparse
import os
import sys
import warnings

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils.db_utils import get_connection
import promotion.momentum as p2

nb = p2.nb                       # the benchmark.py module momentum.py already uses (one copy only)


def _fetch_df(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        rows = cur.fetchall()
        cols = [d[0].lower() for d in cur.description]
    finally:
        cur.close()
    return pd.DataFrame(rows, columns=cols)


def load_niftybees(conn, table="NIFTYBEES", regime_col="regime", start=None, end=None):
    df = _fetch_df(conn, f"select * from {table}")
    if df.empty:
        raise ValueError(f"{table} query returned no rows.")
    df["d"] = pd.to_datetime(df["d"])
    df = df.sort_values("d").reset_index(drop=True)

    if start:
        df = df[df["d"] >= pd.to_datetime(start)]
    if end:
        df = df[df["d"] <= pd.to_datetime(end)]
    df = df.reset_index(drop=True)

    col = regime_col.lower()
    if col not in df.columns:
        col = "regime" if "regime" in df.columns else "raw_regime"
    if col not in df.columns:
        raise KeyError(f"Neither 'regime' nor 'raw_regime' found in {table} columns: {list(df.columns)}")

    fallback = "raw_regime" if col == "regime" and "raw_regime" in df.columns else None
    regime_series = df[col].astype(str).str.strip().str.upper()
    if fallback is not None:
        missing_mask = df[col].isna() | (regime_series == "") | (regime_series == "NONE") | (regime_series == "NAN")
        regime_series = regime_series.where(~missing_mask, df[fallback].astype(str).str.strip().str.upper())

    df["active_regime"] = regime_series
    return df


def _resolve_mode(reg, current_mode):
    """BULL / BEAR switch the mode.  Anything else (SIDEWAYS, blank, ...) keeps the current mode."""
    if reg == "BULL":
        return "BULL"
    if reg == "BEAR":
        return "BEAR"
    return current_mode if current_mode is not None else "BEAR"


def _accrue_cash(cash, days, rate=nb.CASH_RATE):
    if days > 0 and cash > 0:
        return cash * ((1.0 + rate / 365.0) ** days)
    return cash


def _nifty_to_target(cash, sh, px, t, target_expo, orders, tag, sym):
    """Trade the benchmark instrument at px so its value is ~ target_expo x portfolio value.
    target_expo comes from the benchmark.py strategy (the same exposure momentum.py uses for stocks)."""
    total = cash + sh * px
    want = 0 if target_expo <= 0 else int((target_expo * total) // px)
    if want > sh:
        q = min(want - sh, int(cash // (px * (1.0 + nb.STT))))
        if q > 0:
            cost = q * px * nb.STT
            cash -= q * px + cost
            sh += q
            orders.append((t, tag, "BUY", sym, q, px, cost, cash))
    elif want < sh:
        q = sh - want
        cost = q * px * nb.STT + nb.SELL_FEE
        cash += q * px - cost
        sh -= q
        orders.append((t, tag, "SELL", sym, q, px, cost, cash))
    return cash, sh


def _liquidate_stock_book(book, px_map, t, tag="SWITCH"):
    for sym, qty in sorted(book.hold.items()):
        if qty <= 0:
            continue
        p = px_map.get(sym, book.last_px.get(sym))
        if p is None or p <= 0:
            warnings.warn(f"{t.date()}: no price to liquidate {sym}; keeping in last_px valuation")
            continue
        cost = qty * p * p2.STT + p2.SELL_FEE
        book.cash += qty * p - cost
        book._set(sym, 0)
        book.orders.append((t, tag, "SELL", sym, qty, p, cost, book.cash))


def _snap(t, event, val_before, cash, invested, n_positions):
    val_after = cash + invested
    return dict(date=t.date(), event=event,
                target_expo=round(invested / val_after, 2) if val_after > 0 else 0.0,
                value_before=val_before, value_after=val_after,
                invested=invested, cash=cash, n_positions=n_positions)


def run_merged(df, provider, capital=p2.CAPITAL, regime_lag=1, sym="NIFTYBEES"):
    df = df.sort_values("d").reset_index(drop=True)
    events, expo = p2.benchmark_events(df)           # benchmark.py strategy -> ENTRY/EXIT dates + exposure

    dates = [pd.Timestamp(x) for x in df["d"]]
    opens = df["o"].astype(float).tolist()
    regs = df["active_regime"].tolist()
    first_mode = _resolve_mode(regs[0], None)

    # Starting capital sits in whichever bucket is active on Day 0
    if first_mode == "BULL":
        cash = 0.0
        stock_book = p2.Book(float(capital))
    else:
        cash = float(capital)
        stock_book = p2.Book(0.0)

    nb_sh = 0
    next_rebal = dates[0] + pd.Timedelta(days=p2.REBALANCE_DAYS)

    all_orders, snaps = [], []
    marks = {dates[0]: float(capital)}
    info = dict(days_bull=0, days_bear=0, carried=0, switches=[], switches_on_sideways=0)

    def stock_rebalance(t, tag, target_expo):
        """momentum.py rebalance, priced with ip_w_on + direct prices for held names it dropped."""
        w = provider.get(t)
        if w.empty:
            warnings.warn(f"{t.date()}: ip_w_on returned no weights, {tag} skipped")
            return False
        w = provider.with_held(w, t, list(stock_book.hold))
        orders_before = len(stock_book.orders)
        snaps_before = len(stock_book.snaps)
        stock_book.rebalance(t, tag, target_expo, w)
        all_orders.extend(stock_book.orders[orders_before:])
        for s_row in stock_book.snaps[snaps_before:]:
            s_row = dict(s_row)
            s_row["date"] = pd.Timestamp(s_row["date"]).date()
            snaps.append(s_row)
        return True

    prev_mode = first_mode
    prev_date = dates[0]

    for i in range(1, len(df)):
        t = dates[i]
        sig_day = dates[i - 1]
        open_px = opens[i]
        reg = regs[max(i - regime_lag, 0)]           # regime signal, known before today's open
        mode = _resolve_mode(reg, prev_mode)         # SIDEWAYS -> unchanged
        ev = events.get(t)
        tgt = ev[1] if ev is not None else (float(expo.loc[sig_day]) if sig_day in expo.index else 1.0)

        # 1. Accrue cash interest over calendar days elapsed
        days = (t - prev_date).days
        if days > 0:
            if prev_mode == "BULL" and stock_book.cash > 0:
                stock_book.cash = _accrue_cash(stock_book.cash, days)
            elif prev_mode == "BEAR" and cash > 0:
                cash = _accrue_cash(cash, days)

        # 2. Regime switch (only on a BULL / BEAR label that differs from the current mode)
        switched = mode != prev_mode
        if switched:
            info["switches"].append((t.date(), prev_mode, mode))
            if reg not in ("BULL", "BEAR"):
                info["switches_on_sideways"] += 1    # cannot happen; kept as a check

            if prev_mode == "BULL":                  # BULL -> BEAR : stocks out, benchmark strategy in
                w = provider.with_held(provider.get(t), t, list(stock_book.hold))
                px_map = dict(zip(w.symbol, w.pxo))
                val_before = stock_book.value(px_map)
                orders_before = len(stock_book.orders)
                _liquidate_stock_book(stock_book, px_map, t, tag="SWITCH")
                all_orders.extend(stock_book.orders[orders_before:])
                cash += stock_book.cash
                stock_book.cash = 0.0
                cash, nb_sh = _nifty_to_target(cash, 0, open_px, t, tgt, all_orders, "SWITCH", sym)
                snaps.append(_snap(t, "SWITCH>BEAR", val_before, cash, nb_sh * open_px, 1 if nb_sh > 0 else 0))

            else:                                    # BEAR -> BULL : benchmark out, stock portfolio in
                val_before = cash + nb_sh * open_px
                if nb_sh > 0:
                    cash, nb_sh = _nifty_to_target(cash, nb_sh, open_px, t, 0.0, all_orders, "SWITCH", sym)
                stock_book.cash += cash
                cash = 0.0
                if tgt > 0 and stock_rebalance(t, "SWITCH", tgt):
                    snaps[-1]["event"] = "SWITCH>BULL"
                else:
                    snaps.append(_snap(t, "SWITCH>BULL", val_before, stock_book.cash, 0.0, 0))
                next_rebal = t + pd.Timedelta(days=p2.REBALANCE_DAYS)

        # 3. Within-regime execution (same day as a switch the switch trade already did it)
        elif mode == "BULL":                         # momentum.py
            if ev is not None or t >= next_rebal:
                tag, target_expo = ev if ev is not None else ("REBAL", float(expo.loc[sig_day]))
                if target_expo <= 0 and not stock_book.hold:
                    next_rebal = t + pd.Timedelta(days=p2.REBALANCE_DAYS)
                elif stock_rebalance(t, tag, target_expo):
                    next_rebal = t + pd.Timedelta(days=p2.REBALANCE_DAYS)
        else:                                        # BEAR: benchmark.py strategy in NIFTYBEES
            if ev is not None:
                val_before = cash + nb_sh * open_px
                orders_before = len(all_orders)
                cash, nb_sh = _nifty_to_target(cash, nb_sh, open_px, t, ev[1], all_orders, ev[0], sym)
                if len(all_orders) > orders_before:
                    snaps.append(_snap(t, ev[0], val_before, cash, nb_sh * open_px, 1 if nb_sh > 0 else 0))

        # 4. Mark the portfolio at today's open (after execution)
        if mode == "BULL":
            if stock_book.hold:
                w_m = provider.with_held(provider.get(t), t, list(stock_book.hold))
                px_m = dict(zip(w_m.symbol, w_m.pxo))
            else:
                px_m = {}
            marks[t] = stock_book.value(px_m)
        else:
            marks[t] = cash + nb_sh * open_px

        if reg not in ("BULL", "BEAR"):
            info["carried"] += 1
        info["days_bull" if mode == "BULL" else "days_bear"] += 1
        prev_mode = mode
        prev_date = t

    orders_df = pd.DataFrame(
        all_orders, columns=["date", "event", "side", "symbol", "qty", "price", "cost", "cash_after"]
    )
    snaps_df = pd.DataFrame(
        snaps, columns=["date", "event", "target_expo", "value_before", "value_after", "invested", "cash", "n_positions"]
    )
    final_positions = len(stock_book.hold) if prev_mode == "BULL" else (1 if nb_sh > 0 else 0)
    final_cash = stock_book.cash if prev_mode == "BULL" else cash
    return orders_df, snaps_df, marks, final_positions, final_cash, info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("table", nargs="?", default="NIFTYBEES")
    ap.add_argument("--regime-col", default="regime", help="'regime' or 'raw_regime'")
    ap.add_argument("--regime-lag", type=int, default=1,
                    help="trading days between a regime label and acting on it (1 = next open, 0 = same day)")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--capital", type=float, default=p2.CAPITAL)
    p2.add_weight_args(ap)
    args = ap.parse_args()
    p2.set_weight_args(args)

    conn = get_connection()
    provider = p2.DBWeights(conn=conn)
    try:
        df = load_niftybees(conn, args.table, regime_col=args.regime_col, start=args.start, end=args.end)
        orders, snaps, marks, final_positions, final_cash, info = run_merged(
            df, provider, capital=args.capital, regime_lag=args.regime_lag, sym=args.table)
        bench = p2.load_benchmark(conn, args.table)
    finally:
        provider.close()

    yr, tot = p2.yearly_report(marks, bench, args.capital, orders, args.table)

    pd.set_option(
        "display.float_format", "{:,.2f}".format,
        "display.width", 200,
        "display.max_rows", None,
    )

    print("\nREBALANCE / ENTRY / EXIT LOG")
    print(snaps.to_string(index=False) if len(snaps) else "  (none)")

    p2.print_report(args.table, yr, tot, orders, final_positions, final_cash)

    n_sw = len(info["switches"])
    to_bull = sum(1 for _, a, b in info["switches"] if b == "BULL")
    print(f"\n  REGIME   days in BULL {info['days_bull']} | BEAR {info['days_bear']} | "
          f"switches {n_sw} (to BULL {to_bull}, to BEAR {n_sw - to_bull})")
    print(f"  CHECK    SIDEWAYS/other-label days carried in the current mode: {info['carried']} | "
          f"switches made on such days: {info['switches_on_sideways']}")

    orders.to_csv("portfolio_orders.csv", index=False)
    snaps.to_csv("portfolio_rebalances.csv", index=False)
    yr.to_csv("portfolio_yearly.csv", index=False)


if __name__ == "__main__":
    main()
