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
import sys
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
#CUM_DN       = [0.00, 0.1, 0.02, 0.04, 0.08, 0.12, 0.24, 0.32, 0.64, 0.96, 1.0]
FALL_DN      = [2,    3,    4,    5,    6,    7,    8,    9,    10,   11,   12]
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


def backtest(df):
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
    return out, pd.DataFrame(trades, columns=["date", "side", "qty", "price", "cost", "cash_after", "shares_after"])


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


def max_dd(s):
    return (s / s.cummax() - 1).min()


def main(table):
    con = get_connection()
    cur = con.execute(f"select * from {table}")
    df = pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])
    df["d"] = pd.to_datetime(df["d"])
    df = df.sort_values("d").reset_index(drop=True)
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

    yr.to_csv("yearly_performance.csv", index=False)
    trades.to_csv("trades.csv", index=False)
    res.to_csv("equity_curve.csv", index=False)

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
        plt.tight_layout(); plt.savefig("performance.png", dpi=130)
    except ImportError:
        pass


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "NIFTYBEES")
