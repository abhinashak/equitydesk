#!/usr/bin/env python3
"""
NIFTYBEES staggered-exit / trend re-entry backtest.

Usage:  PYTHONPATH=. python promotion/benchmark.py  NIFTYBEES

RULES (as interpreted from the spec)
------------------------------------
Signals are computed on the CLOSE of day t; orders execute at the OPEN of day t+1
(set EXEC = "close" to trade on the signal close instead).

ENTRY
  * ARM flag  : turns ON when pct_from_max (close vs 180-day max) <= -10 %.
  * sma21 < close < sma50 : invest ALL cash, but only if the flag is ON.
  * close > sma50         : invest ALL cash (flag irrelevant); flag is then reset.

EXIT (only while close < sma21 < sma50; set DN_REQUIRES_SMA21=False for close < sma50)
  * Staggered: when the fall from the 180d max reaches FALL_DN[i], the cumulative
    fraction CUM_DN[i] of the position held at the start of the exit episode is sold.
  * The episode reference resets whenever we buy.
FAST RE-ENTRY: after a full exit (flag armed, close<sma21<sma50), re-buy once close>sma7>sma14.
MIN HOLD: no sells for MIN_HOLD_DAYS trading days after a buy (stops buy-then-sell-next-day whipsaws).
UNARM: close > sma50 disarms all exits; cash is invested at once (100 % invested).
OPTIONAL cool-off: COOLOFF_DAYS (default 0) delays re-entry above SMA50.

CASH   : earns 6.5 % p.a., accrued daily on calendar days (compounded daily).
COSTS  : STT 0.11 % on BUY and on SELL turnover, plus Rs 20 platform fee per SELL order.
BENCH  : NIFTYBEES buy & hold (same start, same capital, same one-time buy cost).
"""
import argparse
import json
import os
import numpy as np
import pandas as pd
from utils.db_utils import get_connection

# ------------------------------ parameters ---------------------------------
CAPITAL      = 1_000_000.0
CASH_RATE    = 0.065
STT          = 0.0011
SELL_FEE     = 20.0
ARM_DD       = -10.0          # % from 180d max that arms the invest flag
# BELOW SMA50 ladder (v2 tightened): 8 % at a 2 % fall ... everything by a 12 % fall
CUM_DN       = [0.08, 0.12, 0.16, 0.24, 0.32, 0.40, 0.48, 0.64, 0.80, 0.96, 1.0]
FALL_DN      = [2,    3,    4,    5,    6,    7,    8,    9,    10,   11,   12]

#CUM_DN       = [0.08, 0.12, 0.16, 0.24, 0.32, 0.40, 0.48, 0.64, 0.80, 0.96, 1.0]
#FALL_DN      = [10,    11,    12,    13,    14,    15,    16,    17,    18,   19,   20]
DN_REQUIRES_SMA21 = True      # True: sell only when close < sma21 < sma50
# UNARM RULE: while close > SMA50 the exit logic is disarmed -> no sells are generated, a
# sell queued the previous day is cancelled if the open is above the previous SMA50, and
# all cash is invested immediately (100 % invested).
UNARM_ABOVE_SMA50 = True
CANCEL_QUEUED_SELL = False    # also cancel yesterday's queued sell if today opens above prev SMA50
# RE-ENTRY COOL-OFF (0 = off). Any value > 0 delays investing above SMA50, which conflicts
# with the unarm rule, so it is off by default.
COOLOFF_DAYS = 0
# FIRST-SELL DELAY: while armed (close < sma21 < sma50) the first sell of an exit episode waits
# until that condition has held for this many consecutive days (0 = off). Counter resets when
# the condition breaks or close > sma50. Later ladder tranches are not delayed.
SELL_DELAY_DAYS = 0
# MIN SELL SIZE: skip a sell worth less than this % of portfolio value. The skipped shares are
# not lost: the next tranche catches up to the cumulative target. A full exit always goes through.
MIN_SELL_PCT = 2.0
# LADDER ANCHOR: False -> fall is measured from the 180d max (CSV pct_from_max).
# True  -> fall is measured from a reference high that is RE-ANCHORED on every buy: the
#          share-weighted average of the old reference high and the buy price, then lifted
#          to any new high. A position re-bought at a depressed price is not liquidated
#          again for a fall that has already happened.
REANCHOR = False
# With REANCHOR on, a HARD STOP keeps crash protection: if the fall from the 180d max reaches
# this % the whole position is sold regardless of the re-anchored ladder (None = no hard stop).
REANCHOR_HARD_STOP = None
# EXPOSURE CAP BELOW SMA50: re-entries made while close < sma50 (zone / fast re-entry) may only
# take equity up to this fraction of the portfolio (None = invest all). Above SMA50 it is always 100 %.
BELOW_SMA50_MAX_EXPO = None
# DAILY SELL CAP: the ladder may sell at most this fraction of the episode's starting shares per
# day (None = no cap). Slows liquidation in choppy dips; the rest is sold on following days.
MAX_SELL_PER_DAY = None
# RE-ENTRY QUALITY FILTERS (zone = sma21 < close < sma50, buys allowed only when flag is armed)
ZONE_BUY = True            # False -> never re-buy inside the zone; wait for close > sma50
ZONE_RISE_DAYS = 0         # >0 -> zone buy needs sma21 > sma21 from this many days ago (turning up)
MIN_HOLD_DAYS = 8          # >0 -> no sells until this many trading days after the last buy
FAST_REENTRY = True        # True -> after a FULL exit (flag armed, close < sma21 < sma50) re-buy as soon as
#         close > sma7 > sma14 (short-term turn up); best combined with REANCHOR
COOLOFF_ZONE = False          # True: cool-off also applies to buys in the sma21<close<sma50 zone
# OPEN-FILL LIMIT: with EXEC="open" orders are LIMIT orders anchored to the previous close:
# BUY limit = prev close * (1+L%), SELL limit = prev close * (1-L%). If the open is worse than the
# limit, the order fills at the limit only if the day's range reached it, otherwise it is dropped
# (signals are re-generated every day). None = plain market-at-open. Guards against bad opening prints.
OPEN_LIMIT_PCT = 1.0
EXEC         = "open"         # "open" (next day open) or "close" (signal-day close)
RF           = CASH_RATE      # risk-free used for Jensen alpha
# ---------------------------------------------------------------------------


def backtest(df, with_pending=False):
    """with_pending=True also returns the order decided on the LAST bar's close (executes next open)."""
    df = df.reset_index(drop=True)
    n = len(df)
    cash, sh = CAPITAL, 0
    flag = False
    ref_sh, sold_lvl = 0, 0          # exit-episode reference shares / levels done
    pending = None                   # order decided today, executed next bar
    last_sell = None
    prev_sma50 = None
    shares = []
    armed_days = 0
    hi = None
    last_buy_i = -10**6
    df = df.assign(sma21_lag=df.sma21.shift(max(ZONE_RISE_DAYS, 1)))
    eq, trades = [], []
    prev_date = df.d.iloc[0]

    for i in range(n):
        r = df.iloc[i]
        # 1) accrue interest on cash for the calendar days elapsed
        days = (r.d - prev_date).days
        if days > 0 and cash > 0:
            cash *= (1 + CASH_RATE / 365) ** days
        prev_date = r.d

        # 2) execute pending order from the previous bar
        if (pending and EXEC == "open" and UNARM_ABOVE_SMA50 and CANCEL_QUEUED_SELL and pending[0] == "SELL"
                and prev_sma50 is not None and r.o > prev_sma50):
            pending = None                       # market opened above SMA50 -> exits unarmed
        if pending and EXEC == "open":
            px = r.o
            if OPEN_LIMIT_PCT is not None and i > 0:
                pc = df.c.iloc[i - 1]
                if pending[0] == "BUY":
                    lim = pc * (1 + OPEN_LIMIT_PCT / 100)
                    if px > lim:
                        px = lim if r.l <= lim else None
                else:
                    lim = pc * (1 - OPEN_LIMIT_PCT / 100)
                    if px < lim:
                        px = lim if r.h >= lim else None
            if px is None:
                pending = None
        if pending and EXEC == "open":
            sh0 = sh
            cash, sh, ref_sh, sold_lvl = execute(pending, px, r.d, cash, sh, ref_sh, sold_lvl, trades)
            if sh > sh0:
                last_buy_i = i
                hi = px if sh0 == 0 or hi is None else (sh0 * hi + (sh - sh0) * px) / sh
            if trades and trades[-1][1] == "SELL" and trades[-1][0] == r.d:
                last_sell = r.d
            pending = None

        # 3) generate signals on today's close
        c = r.c
        if hi is not None:
            hi = max(hi, c)
        fall = (hi - c) / hi * 100 if (REANCHOR and hi) else -r.pct_from_max
        if r.pct_from_max <= ARM_DD:
            flag = True
        armed_days = armed_days + 1 if (c < r.sma21 < r.sma50) else 0
        order = None
        if c > r.sma50:
            ref_sh = 0                           # exit episode cleared (exits unarmed)
            cooled = last_sell is None or (r.d - last_sell).days >= COOLOFF_DAYS
            if cooled and cash > c * (1 + STT):
                order = ("BUY",)
            if cooled:
                flag = False
        elif r.sma21 < c < r.sma50:
            cooled = (not COOLOFF_ZONE) or last_sell is None or (r.d - last_sell).days >= COOLOFF_DAYS
            rising = ZONE_RISE_DAYS == 0 or r.sma21 > r.sma21_lag
            if ZONE_BUY and rising and flag and cooled and cash > c * (1 + STT):
                order = ("BUY", BELOW_SMA50_MAX_EXPO)
        elif FAST_REENTRY and sh == 0 and flag and c < r.sma21 and c > r.sma7 > r.sma14 and cash > c * (1 + STT):
            order = ("BUY", BELOW_SMA50_MAX_EXPO)
        elif sh > 0 and (c < r.sma21 < r.sma50 or (not DN_REQUIRES_SMA21 and c < r.sma50)):
            first_sell = ref_sh == 0
            held_ok = (i - last_buy_i) >= MIN_HOLD_DAYS
            if held_ok and not (first_sell and armed_days < SELL_DELAY_DAYS):
                tgt = ladder(fall, FALL_DN, CUM_DN)
                if REANCHOR and REANCHOR_HARD_STOP and -r.pct_from_max >= REANCHOR_HARD_STOP:
                    tgt = 1.0
                order = sell_order(tgt, sh, ref_sh)
                if order and tgt < 1.0 and order[1] * c < MIN_SELL_PCT / 100 * (cash + sh * c):
                    order = None                 # tranche too small to be worth STT + fee
        pending = order

        if EXEC == "close" and pending:
            sh0 = sh
            cash, sh, ref_sh, sold_lvl = execute(pending, c, r.d, cash, sh, ref_sh, sold_lvl, trades)
            if sh > sh0:
                last_buy_i = i
                hi = c if sh0 == 0 or hi is None else (sh0 * hi + (sh - sh0) * c) / sh
            if trades and trades[-1][1] == "SELL" and trades[-1][0] == r.d:
                last_sell = r.d
            pending = None

        eq.append(cash + sh * c)
        shares.append(sh)
        prev_sma50 = r.sma50

    out = df[["d", "c"]].copy()
    out["equity"] = eq
    out["shares"] = shares
    out["above50"] = (df.c > df.sma50).values
    tr = pd.DataFrame(trades, columns=["date", "side", "qty", "price", "cost", "cash_after", "shares_after"])
    return (out, tr, pending) if with_pending else (out, tr)


def ladder(fall, falls, cums):
    """Cumulative fraction that should be sold for a given fall-from-max (%)."""
    t = 0.0
    for f, c in zip(falls, cums):
        if fall >= f:
            t = c
    return t


def sell_order(tgt, sh, ref_sh):
    if tgt <= 0:
        return None
    ref = ref_sh if ref_sh > 0 else sh
    qty = sh if tgt >= 1.0 else min(sh, int(round(tgt * ref)) - (ref - sh))
    if MAX_SELL_PER_DAY and qty > 0:
        qty = min(qty, max(1, int(MAX_SELL_PER_DAY * ref)))
    return ("SELL", qty, ref) if qty > 0 else None


def execute(order, px, date, cash, sh, ref_sh, sold_lvl, trades):
    if order[0] == "BUY":
        cap = order[1] if len(order) > 1 else None
        budget = cash if cap is None else min(cash, max(0.0, cap * (cash + sh * px) - sh * px))
        qty = int(budget // (px * (1 + STT)))
        if qty > 0:
            cost = qty * px * STT
            cash -= qty * px + cost
            sh += qty
            ref_sh, sold_lvl = 0, 0          # new episode
            trades.append((date, "BUY", qty, px, cost, cash, sh))
    else:
        qty = min(order[1], sh)
        if qty > 0:
            cost = qty * px * STT + SELL_FEE
            cash += qty * px - cost
            if ref_sh == 0:
                ref_sh = order[2]        # episode reference = shares held before first sell
            sh -= qty
            if sh == 0:
                ref_sh = 0
            trades.append((date, "SELL", qty, px, cost, cash, sh))
    return cash, sh, ref_sh, sold_lvl



# ------------------------------ price-data cleaning -------------------------
CLEAN_GAP_PCT = 5.0      # a move/gap larger than this is suspect (see clean_prices)


def load_reference(con, symbol, macro="BENCHMARK"):
    try:
        safe_sym = str(symbol).replace("'", "''")
        cur = con.cursor()
        cur.execute(f"SELECT d, c FROM {macro}('{safe_sym}')")
        rows, names = cur.fetchall(), [x[0].lower() for x in cur.description]
        cur.close()
        r = pd.DataFrame(rows, columns=names)
        r["d"] = pd.to_datetime(r["d"]).dt.normalize()
        r["c"] = pd.to_numeric(r["c"], errors="coerce")
        return r.dropna(subset=["c"]).drop_duplicates("d")
    except Exception as e:                       # reference is optional
        print(f"  [clean] reference macro {macro}('{symbol}') not usable ({e}); cleaning without it")
        return None


INDEX_FOR = {"NIFTYBEES": "^NSEI"}     # ETF table -> index symbol in benchmark_prices


def load_index(con, symbol, table="benchmark_prices"):
    """Underlying index {d, o, c} used to rebuild bad ETF opens, or None."""
    idx_sym = INDEX_FOR.get(symbol)
    if not idx_sym:
        return None
    try:
        cur = con.cursor()
        cur.execute(f'select CAST("Date" AS DATE) AS d, "Open" AS o, "Close" AS c from {table} '
                    f"where nse_symbol = '{idx_sym}'")
        rows, names = cur.fetchall(), [x[0].lower() for x in cur.description]
        cur.close()
        r = pd.DataFrame(rows, columns=names)
        r["d"] = pd.to_datetime(r["d"]).dt.normalize()
        for k in ("o", "c"):
            r[k] = pd.to_numeric(r[k], errors="coerce")
        return r.dropna(subset=["o", "c"]).drop_duplicates("d")
    except Exception as e:
        print(f"  [clean] index {idx_sym} not usable ({e}); opens will use the previous close")
        return None


def clean_prices(df, ref=None, idx=None, gap_pct=CLEAN_GAP_PCT, tol_pct=0.5, verbose=True):
    """Repair bad prints in an OHLC frame (columns d,o,h,l,c,[sma7..sma50,pct_from_max]).

    1. duplicate dates          -> keep the row whose close matches `ref` (else the last one)
    2. close != ref close       -> close replaced by the reference close (> tol_pct apart)
    3. one-day close spikes     -> row dropped when |move| > gap_pct and the next close is back
                                   within gap_pct/2.5 of the previous close
    4. bad OPEN prints          -> open outside [low, high], NaN/<=0, or a gap > gap_pct from the
                                   previous close while the day's CLOSE barely moved.  Replaced by
                                   prev_close * (index_open / index_prev_close) when `idx` is given
                                   and that estimate validates on the clean days (else prev close)
    4b. bad HIGH / LOW          -> a high (low) more than gap_pct beyond max (min) of open, close
                                   and previous close is clamped to max (min) of open and close
    5. if any close was changed/dropped, sma7/14/21/50 (and pct_from_max when my 180-calendar-day
       definition reproduces the table's own column) are recomputed from the cleaned closes.
    Everything repaired is printed so it can be checked against the source."""
    df = df.copy()
    df["d"] = pd.to_datetime(df["d"]).dt.normalize()
    for k in ("o", "h", "l", "c"):
        df[k] = pd.to_numeric(df[k], errors="coerce")
    df = df.sort_values("d", kind="stable")
    notes, rebuild = [], False

    bad = df.c.isna() | (df.c <= 0)
    if bad.any():
        notes.append(f"{int(bad.sum())} rows with missing/non-positive close dropped")
        df, rebuild = df[~bad], True

    dup = df.duplicated("d", keep=False)
    if dup.any():
        if ref is not None:
            rc = df.d.map(ref.set_index("d").c)
            df = df.assign(_dev=(df.c / rc - 1).abs().fillna(9)).sort_values(["d", "_dev"], kind="stable")
            df = df.drop_duplicates("d", keep="first").drop(columns="_dev")
        else:
            df = df.drop_duplicates("d", keep="last")
        notes.append(f"{int(dup.sum() - df.d.isin(df.d[dup]).sum())} duplicate-date rows dropped")
        rebuild = True

    if ref is not None:
        rc = df.d.map(ref.set_index("d").c)
        mm = rc.notna() & ((df.c / rc - 1).abs() > tol_pct / 100)
        if mm.any():
            for d, a, b in list(zip(df.d[mm], df.c[mm], rc[mm]))[:10]:
                notes.append(f"close {d.date()}: {a:.2f} -> reference {b:.2f}")
            df.loc[mm, "c"] = rc[mm]
            rebuild = True

    for _ in range(3):
        c = df.c
        mv = (c / c.shift(1) - 1).abs() * 100
        back = (c.shift(-1) / c.shift(1) - 1).abs() * 100
        spike = (mv > gap_pct) & (back < gap_pct / 2.5)
        if not spike.any():
            break
        for d, v in list(zip(df.d[spike], c[spike]))[:10]:
            notes.append(f"close spike {d.date()} ({v:.2f}) dropped")
        df, rebuild = df[~spike], True
    df = df.reset_index(drop=True)

    pc = df.c.shift(1)
    gap = (df.o / pc - 1).abs() * 100
    cmv = (df.c / pc - 1).abs() * 100
    bad_o = (df.o.isna() | (df.o <= 0) | (df.o < df.l * 0.998) | (df.o > df.h * 1.002)
             | ((gap > gap_pct) & (cmv < gap_pct / 2)))
    new_o = pc.fillna(df.c)
    how = "prev close"
    if idx is not None and len(idx):
        ix = idx.set_index("d")
        io, ic = df.d.map(ix.o), df.d.map(ix.c)
        est = pc * (io / ic.shift(1))
        est = est.where(est.notna() & ((est / pc - 1).abs() < 0.10))
        ok = (~bad_o) & est.notna() & df.o.notna()
        if ok.sum() >= 50:
            err = ((est / df.o - 1).abs() * 100)[ok]
            q50, q90 = err.median(), err.quantile(0.9)
            gap_only = ((new_o / df.o - 1).abs() * 100)[ok].median()
            notes.append(f"index open-estimate check on {int(ok.sum())} clean days: median |error| "
                         f"{q50:.2f}% (90th pct {q90:.2f}%) vs {gap_only:.2f}% for prev-close")
            if q50 < gap_only:
                new_o, how = est.fillna(new_o), "index-gap estimate"
                thr = max(0.75, 4 * q90)
                extra = est.notna() & ~bad_o & ((df.o / est - 1).abs() * 100 > thr)
                if extra.any():
                    notes.append(f"{int(extra.sum())} more opens differ from the index-implied open "
                                 f"by > {thr:.2f}%")
                    bad_o = bad_o | extra
    if bad_o.any():
        for i in df.index[bad_o][:15]:
            notes.append(f"open {df.d[i].date()}: {df.o[i]:.2f} -> {new_o[i]:.2f} "
                         f"({how}; day close {df.c[i]:.2f})")
        if bad_o.sum() > 15:
            notes.append(f"... and {int(bad_o.sum()) - 15} more bad opens")
        orig_o = df.o.copy()
        df.loc[bad_o, "o"] = new_o[bad_o]
    else:
        orig_o = df.o
    df["o"] = df.o.fillna(df.c)

    top = pd.concat([df.o, df.c], axis=1).max(axis=1)
    bot = pd.concat([df.o, df.c], axis=1).min(axis=1)
    top_all, bot_all = pd.concat([top, pc], axis=1).max(axis=1), pd.concat([bot, pc], axis=1).min(axis=1)
    bad_h = (df.h.isna() | (df.h > top_all * (1 + gap_pct / 100))
             | (bad_o & (df.h >= orig_o * 0.999)))          # the glitch print also landed in High
    bad_l = df.l.isna() | (df.l < bot_all * (1 - gap_pct / 100))
    if bad_h.any() or bad_l.any():
        notes.append(f"{int(bad_h.sum())} bad highs and {int(bad_l.sum())} bad lows clamped to the "
                     f"open/close range")
    df.loc[bad_h, "h"] = top[bad_h]
    df.loc[bad_l, "l"] = bot[bad_l]
    df["h"] = pd.concat([df.h, df.o, df.c], axis=1).max(axis=1)
    df["l"] = pd.concat([df.l, df.o, df.c], axis=1).min(axis=1)

    if rebuild:
        for w in (7, 14, 21, 50):
            if f"sma{w}" in df:
                df[f"sma{w}"] = df.c.rolling(w, min_periods=w).mean()
        if "pct_from_max" in df:
            cand = 100 * (df.c / df.set_index("d").c.rolling("180D").max().values - 1)
            if (cand - df.pct_from_max).abs().median() < 0.05:
                df["pct_from_max"] = cand
            else:
                notes.append("pct_from_max NOT recomputed (180-calendar-day definition does not "
                             "match the table); check that column")
        notes.append("sma7/14/21/50 recomputed from the cleaned closes")
    if verbose:
        print("\n[clean] price data: " + ("no repairs needed" if not notes else f"{len(notes)} note(s)"))
        for n in notes:
            print("  [clean] " + n)
        print()
    return df


def load_frame(con, table, clean=False):
    """Price/SMA frame for <table> from the BENCHMARK() macro (same loading as main())."""
    safe_sym = str(table).replace("'", "''")
    cur = con.execute(f"SELECT * FROM BENCHMARK('{safe_sym}')")
    try:
        df = pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])
    finally:
        cur.close()
    df["d"] = pd.to_datetime(df["d"])
    df = df.sort_values("d").reset_index(drop=True)
    if clean:
        df = clean_prices(df, load_reference(con, table), load_index(con, table))
    return df


def latest_signal(table, clean=False):
    """Is there an ENTRY or EXIT to act on at the next open?

    Signals are decided on a bar's close and executed at the next open, so the order queued on the
    last bar is the one to place now.  Returns a dict:
        status  ENTRY | EXIT | NONE       as_of  date of the last bar
        expo_now / expo_after             fraction of the sleeve invested now / after the order
        close, sma50, last_side, last_date (last executed trade)
    """
    con = get_connection()
    try:
        df = load_frame(con, table, clean)
    finally:
        con.close()
    return signal_from(df, table)


def signal_from(df, table):
    """latest_signal() for an already loaded (and date-filtered) frame."""
    res, trades, pending = backtest(df, with_pending=True)
    last, eq = res.iloc[-1], float(res.equity.iloc[-1])
    sh, px = float(last.shares), float(last.c)
    expo_now = sh * px / eq if eq else 0.0
    status, expo_after, qty = "NONE", expo_now, 0
    if pending and EXEC == "open":
        qty = int(pending[1]) if pending[0] == "SELL" else 0
        if pending[0] == "BUY":
            status = "ENTRY"
            cap = pending[1] if len(pending) > 1 else None
            expo_after = 1.0 if cap is None else max(expo_now, float(cap))
        else:
            status, expo_after = "EXIT", max(sh - qty, 0.0) * px / eq
    tl = trades.iloc[-1] if len(trades) else None
    return dict(table=table, status=status, as_of=pd.Timestamp(last.d), close=px,
                sma50=float(df.sma50.iloc[-1]), expo_now=expo_now, expo_after=expo_after, qty=qty,
                last_side=None if tl is None else tl.side,
                last_date=None if tl is None else pd.Timestamp(tl.date))


def max_dd(s):
    return (s / s.cummax() - 1).min()


def write_signal(df, table, out_dir):
    with open(os.path.join(out_dir, "signal.json"), "w") as f:
        json.dump(signal_from(df, table), f, default=str)


def main():
    global CAPITAL
    ap = argparse.ArgumentParser()
    ap.add_argument("table", nargs="?", default="NIFTYBEES")
    ap.add_argument("--capital", type=float, default=CAPITAL)
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--out_dir", help="default: outputs/fastai/latest/<table>")
    ap.add_argument("--clean", action="store_true")
    ap.add_argument("--no_clean", action="store_true")
    a = ap.parse_args()
    table, CAPITAL = a.table, a.capital
    out_dir = a.out_dir or os.path.join("outputs/fastai/latest", table)
    os.makedirs(out_dir, exist_ok=True)

    con = get_connection()
    try:
        df = load_frame(con, table, clean=a.clean and not a.no_clean)
    finally:
        con.close()
    if a.start:
        df = df[df.d >= a.start]
    if a.end:
        df = df[df.d <= a.end]
    if len(df) < 2:
        raise SystemExit(f"{table}: fewer than 2 price bars between {a.start} and {a.end}")
    res, trades = backtest(df)

    # benchmark: buy & hold at first execution price
    p0 = df.o.iloc[1] if EXEC == "open" else df.c.iloc[0]
    q0 = int(CAPITAL // (p0 * (1 + STT)))
    bench = (CAPITAL - q0 * p0 * (1 + STT)) + q0 * df.c
    res["bench"] = bench.values
    res["year"] = res.d.dt.year

    # ---- year by year
    rows = []
    prev_s, prev_b = CAPITAL, CAPITAL
    for y, g in res.groupby("year"):
        s_end, b_end = g.equity.iloc[-1], g.bench.iloc[-1]
        s_ret, b_ret = s_end / prev_s - 1, b_end / prev_b - 1
        gg = res[res.year == y]
        rows.append(dict(Year=y,
                         Strategy_pct=s_ret * 100, NIFTY_pct=b_ret * 100,
                         Alpha_pct=(s_ret - b_ret) * 100,
                         Strat_MaxDD_pct=max_dd(gg.equity) * 100,
                         NIFTY_MaxDD_pct=max_dd(gg.bench) * 100,
                         Trades=int((trades.date.dt.year == y).sum())))
        prev_s, prev_b = s_end, b_end
    yr = pd.DataFrame(rows)

    # ---- overall stats
    yrs = (res.d.iloc[-1] - res.d.iloc[0]).days / 365.25
    cagr = lambda s: (s.iloc[-1] / CAPITAL) ** (1 / yrs) - 1
    sr, br = res.equity.pct_change().dropna(), res.bench.pct_change().dropna()
    rf_d = RF / 252
    beta = np.cov(sr, br)[0, 1] / br.var()
    jensen = ((sr.mean() - rf_d) - beta * (br.mean() - rf_d)) * 252
    sharpe = lambda r: (r.mean() - rf_d) / r.std() * np.sqrt(252)

    pd.set_option("display.float_format", "{:,.2f}".format, "display.width", 200)
    print(f"\nYEAR-BY-YEAR  (Alpha = Strategy return - {table}  return, in % points)")
    print(yr.to_string(index=False))
    print("\nOVERALL  %s -> %s (%.1f yrs)" % (res.d.iloc[0].date(), res.d.iloc[-1].date(), yrs))
    print(f"  Final value   Strategy Rs {res.equity.iloc[-1]:,.0f} | NIFTY Rs {res.bench.iloc[-1]:,.0f}")
    print(f"  CAGR          Strategy {cagr(res.equity)*100:.2f}% | NIFTY {cagr(res.bench)*100:.2f}%")
    print(f"  CAGR alpha    {(cagr(res.equity)-cagr(res.bench))*100:.2f} % pts")
    print(f"  Jensen alpha  {jensen*100:.2f}% p.a.   beta {beta:.2f}  (rf {RF*100:.1f}%)")
    print(f"  Max drawdown  Strategy {max_dd(res.equity)*100:.2f}% | NIFTY {max_dd(res.bench)*100:.2f}%")
    print(f"  Sharpe        Strategy {sharpe(sr):.2f} | NIFTY {sharpe(br):.2f}")
    print(f"  Orders        {len(trades)}  (buys {(trades.side=='BUY').sum()}, sells {(trades.side=='SELL').sum()}), "
          f"total STT+fees Rs {trades.cost.sum():,.0f}")

    # ---- unarm / exposure check
    res["expo"] = res.shares * res.c / res.equity
    ab = res[res.above50]
    sells_above = trades[(trades.side == "SELL") & trades.date.isin(ab.d)]
    print(f"\n  CHECK close>SMA50: {len(ab)} days | exposure >=99%: {(ab.expo>=.99).sum()} days "
          f"({(ab.expo>=.99).mean():.1%}) | min exposure {ab.expo.min():.1%} | avg {ab.expo.mean():.1%}")
    print(f"  CHECK sells executed on days that closed above SMA50: {len(sells_above)}")

    yr.to_csv(f"{out_dir}/yearly_performance.csv", index=False)
    trades.to_csv(f"{out_dir}/trades.csv", index=False)
    write_signal(df, table, out_dir)
    res.to_csv(f"{out_dir}/equity_curve.csv", index=False)

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(2, 1, figsize=(11, 8), sharex=True, gridspec_kw={"height_ratios": [3, 1.5]})
        ax[0].plot(res.d, res.equity / CAPITAL, label="Strategy")
        ax[0].plot(res.d, res.bench / CAPITAL, label="NIFTY buy&hold")
        ax[0].set_yscale("log"); ax[0].set_ylabel("Growth of 1 (log)"); ax[0].legend(); ax[0].grid(alpha=.3)
        ax[1].fill_between(res.d, (res.equity / res.equity.cummax() - 1) * 100, alpha=.5, label="Strategy DD")
        ax[1].plot(res.d, (res.bench / res.bench.cummax() - 1) * 100, color="C1", lw=1, label="NIFTY DD")
        ax[1].set_ylabel("Drawdown %"); ax[1].legend(); ax[1].grid(alpha=.3)
        plt.tight_layout(); plt.savefig(f"{out_dir}/performance.png", dpi=130)
    except ImportError:
        pass


if __name__ == "__main__":
    main()