#!/usr/bin/env python3
"""
Contrarian "2nd-Winner" Game Portfolio Engine (No Separate Regime Override).

Rules:
  1. Each sleeve's cash fraction is (1 - signal_exposure) from benchmark.py.
  2. Portfolio cash target = prior-weighted cash across sleeves; remainder = equity pool.
  3. GAME scores sleeves on recency-weighted return / Ulcer drawdown, then assigns
     the largest game share to the 2nd-ranked sleeve (contrarian leader tilt).
"""
import argparse
import sys

import numpy as np
import pandas as pd

import benchmark as nb
import momentum as mom

# ------------------------------ Configuration ------------------------------
CAPITAL = 10_000_000.0
REBALANCE_DAYS = 21
HALF_LIFE_DAYS = 20
PRIOR_BLEND = 0.25                # 25% prior + 75% 2nd-winner game weights

# Rank order: [1st place, 2nd place, 3rd place, 4th place] -> 2nd gets highest share
RANK_SHARES = np.array([0.25, 0.40, 0.20, 0.15], dtype=float)

SLEEVES = [
    {
        "name": "S1_NIFTY_ETF",
        "prior": 50.0,
        "signal_table": "NIFTYBEES",
        "mode": "etf",
        "w_args": None,
    },
    {
        "name": "S2_NIFTY50_MOM",
        "prior": 30.0,
        "signal_table": "NIFTYBEES",
        "mode": "stocks",
        "w_args": (320, ["nifty50"], 44, "ensemble", 0.80, 50, "value"),
    },
    {
        "name": "S3_MID150_MOM",
        "prior": 20.0,
        "signal_table": "MID150BEES",
        "mode": "stocks",
        "w_args": (320, ["midcap150"], 48, "ensemble", 0.80, 50, "value"),
    },
    {
        "name": "S4_SML250_MOM",
        "prior": 10.0,
        "signal_table": "NIFTYSMLCAP250",
        "mode": "stocks",
        "w_args": (320, ["smallcap250"], 72, "ensemble", 0.80, 50, "value"),
    },
]


class MultiDBWeights(mom.DBWeights):
    def get_for(self, asof, w_args):
        key = (pd.Timestamp(asof).strftime("%Y-%m-%d"), str(w_args))
        if key not in self._cache:
            sql = "SELECT * FROM ip_w_on(%s)" % ", ".join(
                mom._lit(a) for a in (key[0], *w_args)
            )
            cur = self.conn.cursor()
            try:
                cur.execute(sql)
                rows = cur.fetchall()
                cols = [d[0] for d in cur.description]
            finally:
                cur.close()
            raw = pd.DataFrame(rows, columns=cols)
            self._cache[key] = self._normalise(raw, key[0])
        return self._cache[key]


def build_sleeve_shadow(df, sleeve):
    df = df.sort_values("d").reset_index(drop=True)
    res, trades = nb.backtest(df)
    dates = pd.to_datetime(df["d"])

    base_expo = pd.Series(
        (res["shares"] * res["c"] / res["equity"]).values, index=dates
    )
    if sleeve["mode"] == "etf":
        shadow_eq = pd.Series(res["equity"].values, index=dates)
    else:
        idx_ret = df["c"].pct_change().fillna(0.0).values
        sh_expo = base_expo.shift(1).fillna(0.0).values
        daily_r = sh_expo * idx_ret + (1.0 - sh_expo) * (nb.CASH_RATE / 365.0)
        shadow_eq = pd.Series(nb.CAPITAL * np.cumprod(1.0 + daily_r), index=dates)

    events = {}
    prev = 0.0
    for d, g in trades.groupby("date", sort=True):
        last = g.iloc[-1]
        after = last.shares_after * last.price / (last.cash_after + last.shares_after * last.price)
        events[pd.Timestamp(d)] = ("ENTRY" if after > prev else "EXIT", float(after))
        prev = after

    return {
        "df": df.set_index(dates),
        "shadow_eq": shadow_eq,
        "base_expo": base_expo,
        "events": events,
    }


def compute_second_winner_weights(shadows, asof_idx, priors):
    """
    Ranks sleeves by recency-weighted return / Ulcer drawdown, then awards
    RANK_SHARES[1] (highest) to the 2nd-best sleeve, RANK_SHARES[0] to 1st, etc.
    """
    n = len(SLEEVES)
    if asof_idx < 10:
        return priors.copy()

    lookback = min(90, asof_idx)
    decay = np.exp(-np.log(2) * np.arange(lookback)[::-1] / HALF_LIFE_DAYS)
    decay /= decay.sum()

    scores = np.zeros(n)
    for idx, sh in enumerate(shadows):
        eq_slice = sh["shadow_eq"].iloc[asof_idx - lookback : asof_idx + 1].values
        rets = np.diff(eq_slice) / np.maximum(eq_slice[:-1], 1e-9)
        w_ret = np.sum(decay * rets) * 252.0

        running_peak = np.maximum.accumulate(eq_slice[1:])
        dd = (eq_slice[1:] - running_peak) / running_peak
        ulcer = np.sqrt(np.sum(decay * (dd ** 2))) + 0.015
        scores[idx] = w_ret / ulcer

    # rank_order[0] = index of 1st place (highest score), rank_order[1] = 2nd place, ...
    rank_order = np.argsort(-scores)
    game_w = np.zeros(n)
    for place, sleeve_idx in enumerate(rank_order):
        game_w[sleeve_idx] = RANK_SHARES[place]

    blended = PRIOR_BLEND * priors + (1.0 - PRIOR_BLEND) * game_w
    return blended / blended.sum()


def run_dynamic_portfolio(start=None, end=None, capital=CAPITAL):
    provider = MultiDBWeights()
    try:
        raw_tables = {}
        for s in SLEEVES:
            tbl = s["signal_table"]
            if tbl not in raw_tables:
                tdf = mom.load_table(provider.conn, tbl)
                tdf["d"] = pd.to_datetime(tdf["d"])
                tdf = tdf.sort_values("d").drop_duplicates("d")
                if start:
                    tdf = tdf[tdf["d"] >= start]
                if end:
                    tdf = tdf[tdf["d"] <= end]
                raw_tables[tbl] = tdf.reset_index(drop=True)

        common_dates = sorted(
            set.intersection(*(set(df["d"]) for df in raw_tables.values()))
        )
        if len(common_dates) < 2:
            raise ValueError("Insufficient overlapping trading dates across signal tables.")

        shadows = [
            build_sleeve_shadow(
                raw_tables[s["signal_table"]][raw_tables[s["signal_table"]]["d"].isin(common_dates)].reset_index(drop=True),
                s,
            )
            for s in SLEEVES
        ]

        priors = np.array([s["prior"] for s in SLEEVES], dtype=float)
        priors /= priors.sum()

        book = mom.Book(capital)
        marks = {common_dates[0]: capital}
        next_rebal = common_dates[0] + pd.Timedelta(days=REBALANCE_DAYS)
        prev_date = common_dates[0]
        alloc_log = []

        for i in range(1, len(common_dates)):
            t = common_dates[i]
            sig_day = common_dates[i - 1]

            days = (t - prev_date).days
            if days > 0 and book.cash > 0:
                book.cash *= (1.0 + nb.CASH_RATE / 365.0) ** days
            prev_date = t

            any_event = any(t in sh["events"] for sh in shadows)
            if any_event or t >= next_rebal:
                # 1. Weighted cash position from each sleeve's signal cash (1 - base_expo)
                sleeve_expos = []
                for idx, sh in enumerate(shadows):
                    ev = sh["events"].get(t)
                    exp_i = ev[1] if ev is not None else float(sh["base_expo"].loc[sig_day])
                    sleeve_expos.append(float(np.clip(exp_i, 0.0, 1.0)))
                sleeve_expos = np.array(sleeve_expos)

                weighted_cash_pct = float(np.sum(priors * (1.0 - sleeve_expos)))
                weighted_cash_pct = float(np.clip(weighted_cash_pct, 0.0, 1.0))
                equity_pool_pct = 1.0 - weighted_cash_pct

                # 2. Distribute remaining equity pool via 2nd-winner game weights
                game_shares = compute_second_winner_weights(shadows, i - 1, priors)
                eff_weights = equity_pool_pct * game_shares

                # 3. Build unified target asset weights
                combined_rows = []
                for idx, s in enumerate(SLEEVES):
                    w_sleeve = float(eff_weights[idx])
                    if w_sleeve <= 1e-6:
                        continue
                    if s["mode"] == "etf":
                        etf_df = shadows[idx]["df"]
                        if t in etf_df.index:
                            px_open = float(etf_df.loc[t, "o"]) if "o" in etf_df.columns else float(etf_df.loc[t, "c"])
                        else:
                            px_open = provider._open_prices([s["signal_table"]], t).get(s["signal_table"], np.nan)
                        if pd.notna(px_open) and px_open > 0:
                            combined_rows.append(
                                pd.DataFrame([{"symbol": s["signal_table"], "w": w_sleeve, "pxo": px_open, "exec_dt": t}])
                            )
                    else:
                        sw = provider.get_for(t, s["w_args"])
                        if not sw.empty:
                            sub = sw[["symbol", "w", "pxo", "exec_dt"]].copy()
                            sub["w"] = sub["w"] * w_sleeve
                            combined_rows.append(sub)

                if combined_rows:
                    w_df = pd.concat(combined_rows, ignore_index=True)
                    w_df = (
                        w_df.groupby("symbol", as_index=False)
                        .agg({"w": "sum", "pxo": "first", "exec_dt": "first"})
                    )
                    tot_w = w_df["w"].sum()
                    if tot_w > 0:
                        w_df["w"] = w_df["w"] / tot_w
                    w_df = provider.with_held(w_df, t, list(book.hold))
                    for s in SLEEVES:
                        if s["mode"] == "etf" and s["signal_table"] in book.hold and s["signal_table"] not in set(w_df["symbol"]):
                            etf_df = shadows[0]["df"]
                            px_o = float(etf_df.loc[t, "o"]) if "o" in etf_df.columns else float(etf_df.loc[t, "c"])
                            w_df = pd.concat([
                                w_df,
                                pd.DataFrame([{"symbol": s["signal_table"], "w": 0.0, "pxo": px_o, "exec_dt": t}])
                            ], ignore_index=True)
                    book.rebalance(t, "EVENT" if any_event else "GAME_2ND_WIN", equity_pool_pct, w_df)
                elif book.hold:
                    empty_w = pd.DataFrame({
                        "symbol": pd.Series(dtype="str"),
                        "w": pd.Series(dtype="float64"),
                        "pxo": pd.Series(dtype="float64"),
                        "exec_dt": pd.Series(dtype="datetime64[ns]"),
                    })
                    empty_w = provider.with_held(empty_w, t, list(book.hold))
                    if "NIFTYBEES" in book.hold and "NIFTYBEES" not in set(empty_w["symbol"]):
                        etf_df = shadows[0]["df"]
                        px_o = float(etf_df.loc[t, "o"]) if "o" in etf_df.columns else float(etf_df.loc[t, "c"])
                        empty_w = pd.concat([
                            empty_w,
                            pd.DataFrame([{"symbol": "NIFTYBEES", "w": 0.0, "pxo": px_o, "exec_dt": t}])
                        ], ignore_index=True)
                    book.rebalance(t, "CASH_POOL", 0.0, empty_w)

                next_rebal = t + pd.Timedelta(days=REBALANCE_DAYS)
                alloc_log.append({
                    "date": t,
                    "share_S1": round(game_shares[0] * 100, 1),
                    "share_S2": round(game_shares[1] * 100, 1),
                    "share_S3": round(game_shares[2] * 100, 1),
                    "share_S4": round(game_shares[3] * 100, 1),
                    "eff_S1": round(eff_weights[0] * 100, 1),
                    "eff_S2": round(eff_weights[1] * 100, 1),
                    "eff_S3": round(eff_weights[2] * 100, 1),
                    "eff_S4": round(eff_weights[3] * 100, 1),
                    "weighted_cash_pct": round(weighted_cash_pct * 100, 1),
                })

            if book.hold:
                px_map = provider._open_prices([s for s in book.hold if s != "NIFTYBEES"], t)
                if "NIFTYBEES" in book.hold:
                    etf_df = shadows[0]["df"]
                    px_map["NIFTYBEES"] = float(etf_df.loc[t, "o"]) if "o" in etf_df.columns else float(etf_df.loc[t, "c"])
                marks[t] = book.value(px_map)
            else:
                marks[t] = book.cash

        bench = mom.load_benchmark(provider.conn, "NIFTYBEES")
        orders_df = pd.DataFrame(
            book.orders,
            columns=["date", "event", "side", "symbol", "qty", "price", "cost", "cash_after"],
        )
        snaps_df = pd.DataFrame(book.snaps)
        alloc_df = pd.DataFrame(alloc_log)
        yr, tot = mom.yearly_report(marks, bench, capital, orders_df, "NIFTYBEES")
        return yr, tot, orders_df, snaps_df, alloc_df, book
    finally:
        provider.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--capital", type=float, default=CAPITAL)
    args = ap.parse_args()

    yr, tot, orders, snaps, alloc_df, book = run_dynamic_portfolio(
        start=args.start, end=args.end, capital=args.capital
    )

    pd.set_option("display.float_format", "{:,.2f}".format, "display.width", 220)
    print("\n=== 2ND-WINNER GAME & WEIGHTED CASH LOG (LAST 25 EVENTS) ===")
    print(alloc_df.tail(25).to_string(index=False) if len(alloc_df) else "  (none)")
    mom.print_report("NIFTYBEES", yr, tot, orders, len(book.hold), book.cash)

    yr.to_csv("dynamic_portfolio_yearly.csv", index=False)
    alloc_df.to_csv("dynamic_game_weights.csv", index=False)
    orders.to_csv("dynamic_portfolio_orders.csv", index=False)


if __name__ == "__main__":
    sys.exit(main())
