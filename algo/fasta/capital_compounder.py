"""Weekly capital compounding / rebasing. Non-UI."""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pandas as pd

from .capital_allocation import allocate_capital
from .transaction_costs import apply_transaction_costs

if TYPE_CHECKING:
    from algo.fasta.fasta_parameters import Params


class WeeklyCapitalCompounder:
    """Rebases each week's capital from the previous week's result (see `apply`).

    `enabled` switches compounding on/off. Left as None it is read from the settings
    (`p.compound_weekly_capital`); pass True/False to override, or set `compounder.enabled`
    later. When off, every week uses the fixed `p.weekly_capital`.
    """

    def __init__(self, p: "Params", enabled: bool | None = None):
        self.p = p
        self.enabled = bool(getattr(p, "compound_weekly_capital", False)) if enabled is None else bool(enabled)

    def scale_week(self, week_raw_trades: pd.DataFrame, base_cap: float) -> pd.DataFrame:
        """Allocate and cost a single week's raw trades using `base_cap` as the weekly pool."""
        if week_raw_trades.empty:
            return pd.DataFrame()
        week_params = replace(self.p, weekly_capital=float(base_cap))
        alloc_week, _ = allocate_capital(week_raw_trades, week_params)
        return apply_transaction_costs(alloc_week, week_params)

    def apply(self, weekly_df, raw_trades: pd.DataFrame | None = None):
        """Rebase each week's capital and scale trade sizes on both profit and loss when enabled.

        When compounding is enabled (`self.enabled`, default `p.compound_weekly_capital`):
        - Week 1 starts at `p.weekly_capital`.
        - When `raw_trades` is provided, each week's trades are sized and costed against that
          week's `base_cap` (via `weekly_capital = base_cap`) so profits and losses compound
          into both trade sizes and next week's capital base.
        Idle capital earns `p.idle_interest_rate` p.a. (simple interest, rate / 365 per day) in two stages:
        1. Mon-Fri (5 days): only the part of the week's base capital that is not invested earns interest, plus cash
           freed by a sale from the sell date until Friday.
        2. Sat-Sun (2 days): the WHOLE week-end capital (base + trade net PnL + Mon-Fri interest) earns interest.
        i.e. compounded = base + net_pnl + (1 + r*5/365)-style weekday interest on cash,
             next_week_capital = compounded * (1 + r*2/365).
        Total interest is added to `net_rupees` (and reported in `interest_rupees`); next week is invested from
        `next_week_capital`.
        When compounding is disabled:
        - Every week uses a fixed `p.weekly_capital` base.
        """
        p = self.p
        out = weekly_df.copy()
        if out.empty:
            out['base_capital'] = pd.Series(dtype=float)
            out['rebased_next_capital'] = pd.Series(dtype=float)
            out['interest_rupees'] = pd.Series(dtype=float)
            out['trade_net_rupees'] = pd.Series(dtype=float)
            return out, pd.DataFrame()

        compounding = self.enabled
        daily_rate = float(getattr(p, "idle_interest_rate", 0.0) or 0.0) / 365.0

        use_scaled_trades = compounding and raw_trades is not None and not raw_trades.empty
        if use_scaled_trades:
            wk_raw = raw_trades.copy()
            wk_raw['_week_period'] = pd.to_datetime(wk_raw['buy_date']).dt.to_period('W')
            grouped_raw = {k: g.drop(columns=['_week_period']) for k, g in wk_raw.groupby('_week_period')}
        else:
            grouped_raw = {}

        current_base = float(p.weekly_capital)
        base_caps = []
        next_caps = []
        invested_list = []
        freed_list = []
        trade_net_list = []
        interest_list = []
        totals_list = []
        scaled_trade_frames = []

        for _, row in out.iterrows():
            wk = row['week_period']
            base_cap = current_base if compounding else float(p.weekly_capital)

            if use_scaled_trades:
                w_trades = self.scale_week(grouped_raw.get(wk, pd.DataFrame()), base_cap)
                if not w_trades.empty:
                    scaled_trade_frames.append(w_trades)
                    inv_k = float(w_trades['position_capital'].sum())
                    net_pnl_k = float(w_trades['net_profit_rupees'].sum())
                    week_sat = wk.start_time + pd.Timedelta(days=5)
                    idle_days = (week_sat - pd.to_datetime(w_trades['sell_date'])).dt.days.clip(lower=0, upper=5)
                    sold = ~w_trades['carry_out'].fillna(False).astype(bool) if 'carry_out' in w_trades else True
                    proceeds = w_trades['position_capital'] + w_trades['net_profit_rupees']
                    freed_k = float((proceeds * idle_days * sold).sum())
                else:
                    inv_k = 0.0
                    net_pnl_k = 0.0
                    freed_k = 0.0
            else:
                inv_k = float(row.get('invested', 0.0) or 0.0)
                net_pnl_k = float(row.get('net_rupees', 0.0) or 0.0)
                freed_k = float(row.get('freed_cash_days', 0.0) or 0.0)

            # Mon-Fri: interest only on cash that was idle (never invested, or freed by a sale)
            weekday_interest = daily_rate * (max(base_cap - inv_k, 0.0) * 5.0 + freed_k)
            # Friday close: capital = base + trade net PnL + weekday interest
            compounded_capital = max(0.0, base_cap + net_pnl_k + weekday_interest)
            # Sat-Sun: the whole capital earns interest for 2 days
            weekend_interest = daily_rate * 2.0 * compounded_capital
            idle_interest = weekday_interest + weekend_interest
            total_net = net_pnl_k + idle_interest
            rebased_end = compounded_capital + weekend_interest

            base_caps.append(base_cap)
            next_caps.append(rebased_end)
            invested_list.append(inv_k)
            freed_list.append(freed_k)
            trade_net_list.append(net_pnl_k)
            interest_list.append(idle_interest)
            totals_list.append(total_net)

            if compounding:
                current_base = rebased_end

        out['invested'] = invested_list
        out['freed_cash_days'] = freed_list
        out['trade_net_rupees'] = trade_net_list
        out['interest_rupees'] = interest_list
        out['net_rupees'] = totals_list  # trade net PnL + idle-capital interest
        out['base_capital'] = base_caps
        out['rebased_next_capital'] = next_caps

        scaled_trades_df = pd.concat(scaled_trade_frames, ignore_index=True) if scaled_trade_frames else pd.DataFrame()
        return out, scaled_trades_df