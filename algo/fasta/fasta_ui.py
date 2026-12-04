"""FASTA ALGO - weekly rotation back-test, rendered as a Streamlit page.
# Advance days by x days.

"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st
import utils

from .capital_allocation import (
    _NO_TRADES, _track_record, _week_no, _normalize_market_cap, _apply_market_cap_ticker_caps, allocate_capital, allocate_picks,
    recency_win_ratio, split_capital,
)
from .transaction_costs import apply_transaction_costs

# Shared infrastructure: one process-wide DuckDB database and common JSON persistence.
from utils.db_utils import get_connection, reset_connection
from utils.file_utils import load_json_dict, save_json_atomic
from utils.yahoo_rss_news import show_news
from algo.fasta import fasta_sql as _FASTA_SQL
from algo.fasta import fasta_css
from algo.fasta.fasta_parameters import FastaParameters, Params
from algo.fasta.gtt_stop_loss import GTTStopLoss

# ==========================================
# STATIC CONFIGURATION (paths)
# ==========================================
CACHE_DIR = Path("outputs/fasta")
SETTINGS_FILE = CACHE_DIR / "fasta_settings.json"  # remembered UI settings (not touched by "Clear cached data")
RESULT_KEY = "fasta_result_v2"  # v2: result layout changed with multi-strategy (ignores stale sessions)

# `use_container_width` is being replaced by `width="stretch"` in newer Streamlit.
try:
    _ver = tuple(int(x) for x in st.__version__.split(".")[:2])
except Exception:
    _ver = (0, 0)
_W = {"width": "stretch"} if _ver >= (1, 49) else {"use_container_width": True}


# ==========================================
# PARAMETERS
# ==========================================

def _fasta_sql():
    return _FASTA_SQL

# ==========================================
# STOP-CHECKER DATA ADAPTER
# ==========================================
def stop_check(con, ticker, week_start, buy_price, stop_loss_pct=-2.0,
               entry_stoploss_gtt_multiplier=0.98, exit_day_mult=0.99):
    """Load one ticker-week from FASTA SQL, then delegate stop logic to GTTStopLoss."""
    week_start = pd.Timestamp(week_start).normalize()
    daily = _FASTA_SQL.load_stop_check_data(con, ticker, week_start)
    if daily.empty:
        return None
    daily.columns = [c.lower() for c in daily.columns]
    daily['date'] = pd.to_datetime(daily['date']).dt.normalize()
    daily = daily.sort_values('date', kind='stable').reset_index(drop=True)
    if buy_price:
        entry = float(buy_price)
    else:
        first = daily.iloc[0]
        ohlc = [first[c] for c in ('open', 'high', 'low', 'close') if c in daily.columns]
        entry = float(np.nanmean(ohlc))  # day average of the entry day
    eff_pct = GTTStopLoss.entry_stop_pct_from_mult(entry_stoploss_gtt_multiplier, stop_loss_pct)
    stop_px = GTTStopLoss.gtt_register(entry, eff_pct, entry_stoploss_gtt_multiplier)
    daily['low <= stop'] = daily['low'] <= stop_px
    daily['open <= stop'] = daily['open'] <= stop_px
    rec = {ticker: (pd.to_datetime(daily['date']).values.astype('datetime64[ns]'),
                    daily['open'].to_numpy(float), daily['low'].to_numpy(float))}
    fill = GTTStopLoss.gtt_daily_exit(
        rec, ticker, pd.Timestamp(daily['date'].iloc[0]),
        pd.Timestamp(daily['date'].iloc[-1]), stop_px,
        gap_aware=True,
        buy_price=entry,
        entry_stoploss_gtt_multiplier=entry_stoploss_gtt_multiplier,
        exit_day_mult=exit_day_mult,
    )
    return {"daily": daily, "entry": entry, "stop_px": stop_px, "fill": fill, "week_start": week_start}


# ==========================================
# N-GRAM PREDICTION + SIMULATION
# ==========================================
def get_recency_ngram_prediction(train_str, n, decay_factor):
    if len(train_str) >= n:
        last_n = train_str[-n:]
        transitions = {}
        total_weight = 0.0
        max_idx = len(train_str) - n
        for i in range(max_idx):
            if train_str[i:i + n] == last_n:
                nxt = train_str[i + n]
                age = max_idx - 1 - i
                weight = decay_factor ** age
                transitions[nxt] = transitions.get(nxt, 0.0) + weight
                total_weight += weight
        if transitions:
            best_char, best_weight = max(transitions.items(), key=lambda x: x[1])
            prob = best_weight / total_weight if total_weight > 0 else 0
            return best_char, prob

    if n > 1:
        return get_recency_ngram_prediction(train_str, n - 1, decay_factor)

    counts = {}
    total_weight = 0.0
    for i, char in enumerate(train_str):
        age = len(train_str) - 1 - i
        weight = decay_factor ** age
        counts[char] = counts.get(char, 0.0) + weight
        total_weight += weight
    if counts:
        best_char, best_weight = max(counts.items(), key=lambda x: x[1])
        return best_char, (best_weight / total_weight if total_weight > 0 else 0)
    return 'P', 0.0


# ==========================================
# STRATEGIES (pluggable "visitors")
# ==========================================
@dataclass(frozen=True)
class TickerWeek:
    """One ticker in one signal week, as a strategy sees it.
    `history` contains only completed prior weeks. `volume` is the prior week's average volume."""
    ticker: str
    week: pd.Timestamp
    history: np.ndarray      # bucket chars ('L' / 'P' / ...) of past completed weeks, oldest first
    volume: float            # previous completed week's average volume


@dataclass(frozen=True)
class Signal:
    buy: bool
    confidence: float = 0.0  # in %, used to rank the picks


class Strategy(ABC):
    key: str = ""            # stable id: stored in every trade row and in Params.strategies
    label: str = ""          # shown in the UI
    description: str = ""

    @abstractmethod
    def visit(self, ctx: TickerWeek, p: Params) -> Signal:
        """Decide whether to buy `ctx.ticker` this week."""


STRATEGIES: dict = {}


def register(cls):
    """Class decorator: make a strategy selectable by its key."""
    inst = cls()
    if not inst.key:
        raise ValueError(f"{cls.__name__} needs a non-empty `key`.")
    STRATEGIES[inst.key] = inst
    return cls


def resolve_strategies(keys):
    keys = list(dict.fromkeys(keys))  # de-duplicate, keep order
    if not keys:
        raise ValueError("Select at least one strategy.")
    unknown = [k for k in keys if k not in STRATEGIES]
    if unknown:
        raise ValueError(f"Unknown strategy {unknown}. Registered: {list(STRATEGIES)}")
    return [STRATEGIES[k] for k in keys]


class _NGramStrategy(Strategy):
    """Recency-weighted 4-gram predictor over the L/P history; buys when it predicts 'P' with enough confidence."""
    invert = False

    def visit(self, ctx, p):
        train_str = "".join(ctx.history)
        if self.invert:  # trend shift: swap the L/P labels before predicting
            train_str = train_str.translate(str.maketrans("LP", "PL"))
        pred_char, prob = get_recency_ngram_prediction(train_str, 4, p.decay_factor)
        confidence = round(prob * 100, 2)
        return Signal(pred_char == 'P' and confidence >= p.confidence_cutoff, confidence)


@register
class TrendShiftOff(_NGramStrategy):
    key = "trend_shift_off"
    label = "Trend shift OFF"
    description = "N-gram on the L/P history as is: buys where the pattern predicts 'P'."


@register
class TrendShiftOn(_NGramStrategy):
    key = "trend_shift_on"
    label = "Trend shift ON"
    description = "Same n-gram with L/P swapped first: buys where the plain pattern would predict 'L'."
    invert = True


# ==========================================
# WEEKLY CAPITAL COMPOUNDING / REBASING
# ==========================================
def _scale_trades_for_week(week_raw_trades: pd.DataFrame, base_cap: float, p: Params) -> pd.DataFrame:
    """Allocate and cost a single week's raw trades using `base_cap` as the weekly pool."""
    if week_raw_trades.empty:
        return pd.DataFrame()
    week_params = replace(p, weekly_capital=float(base_cap))
    alloc_week, _ = allocate_capital(week_raw_trades, week_params)
    return apply_transaction_costs(alloc_week, week_params)


def apply_weekly_capital_compounding(weekly_df, p: Params, raw_trades: pd.DataFrame | None = None):
    """Rebase each week's capital and scale trade sizes on both profit and loss when enabled.

    When `p.compound_weekly_capital` is True:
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
    When `p.compound_weekly_capital` is False:
    - Every week uses a fixed `p.weekly_capital` base.
    """
    out = weekly_df.copy()
    if out.empty:
        out['base_capital'] = pd.Series(dtype=float)
        out['rebased_next_capital'] = pd.Series(dtype=float)
        out['interest_rupees'] = pd.Series(dtype=float)
        out['trade_net_rupees'] = pd.Series(dtype=float)
        return out, pd.DataFrame()

    compounding = bool(getattr(p, "compound_weekly_capital", False))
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
            w_trades = _scale_trades_for_week(grouped_raw.get(wk, pd.DataFrame()), base_cap, p)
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


# ==========================================
# SIMULATION ENGINE
# ==========================================
@dataclass
class _StrategyRun:
    """Per-strategy state. Every strategy keeps its own portfolio halt and its own trade list
    (its stand-alone track record, which is what the capital split is scored on)."""
    halted: bool = False
    week_pnls: list = field(default_factory=list)
    shadow_pnls: list = field(default_factory=list)
    trades: list = field(default_factory=list)
    open_pos: dict = field(default_factory=dict)  # ticker -> position still held at last Friday's exit (carry candidate)


def resolve_picks_window(df, p: Params):
    """Resolve the entry week and completed training cutoff for PICKS without intra-week look-ahead.

    - If `p.picks_training_cutoff` is provided (e.g. Friday, Saturday/Sunday weekend, or any day in the
      running week), anchors to the last completed Friday on or before that date (`weekday`: Mon=0..Sun=6).
    - Passing Saturday or Sunday includes the completed Friday week (and weekend shadow updates),
      targeting the following Monday's entry window.
    - Passing any day of the running Mon–Thu week resolves back to the prior Friday so live intra-week
      bars never mutate `stock_in_shadow` or pick prices.
    """
    latest_data_date = pd.Timestamp(pd.to_datetime(df['last_date']).max()).normalize()
    if getattr(p, "cutoff_date", ""):
        anchor_day = pd.Timestamp(p.cutoff_date).normalize()
    else:
        anchor_day = latest_data_date
    adv = int(getattr(p, "advance_days", 0) or 0)
    if adv > 0:
        anchor_day = pd.Timestamp(_effective_today(anchor_day.date(), advance_days=adv)).normalize()

    days_since_friday = (anchor_day.weekday() - 4) % 7
    last_completed_friday = anchor_day - pd.Timedelta(days=days_since_friday)
    target_entry_week = last_completed_friday + pd.Timedelta(days=3)  # Entry Monday
    signal_week_end = target_entry_week + pd.Timedelta(days=3)      # Signal Thursday
    is_next_week = last_completed_friday >= latest_data_date
    return last_completed_friday, target_entry_week, signal_week_end, is_next_week


def run_simulation(df, daily_stops, strategies, p: Params, progress=None, log=None):
    """Back-test with point-in-time inputs and completed-week outcomes only."""
    if df.empty:
        return pd.DataFrame(), pd.DataFrame()

    work = df.copy()
    work['w_date'] = pd.to_datetime(work['w_date']).dt.normalize()
    if 'last_date' in work.columns:
        work['last_date'] = pd.to_datetime(work['last_date']).dt.normalize()
    else:
        work['last_date'] = work['w_date'] + pd.Timedelta(days=4)
    if 'first_date' in work.columns:
        work['first_date'] = pd.to_datetime(work['first_date']).dt.normalize()
    else:
        work['first_date'] = work['w_date']

    all_weeks = sorted(work['w_date'].dropna().unique())
    if not all_weeks:
        return pd.DataFrame(), pd.DataFrame()

    latest_week = pd.Timestamp(all_weeks[-1]).normalize()
    latest_rows = work.loc[work['w_date'] == latest_week]
    latest_data_date = latest_rows['last_date'].max()
    if getattr(p, "cutoff_date", ""):
        cutoff_day = pd.Timestamp(p.cutoff_date).normalize()
    else:  # no cutoff: run through the latest available data
        cutoff_day = latest_data_date + pd.Timedelta(days=1)
    adv = int(getattr(p, "advance_days", 0) or 0)
    if adv > 0:
        eff_anchor = pd.Timestamp(_effective_today(cutoff_day.date(), advance_days=adv)).normalize()
        if eff_anchor > cutoff_day:
            cutoff_day = eff_anchor
    cutoff_week_start = cutoff_day.to_period('W-SUN').start_time.normalize()
    latest_thursday = latest_week + pd.Timedelta(days=3)
    if latest_week < cutoff_week_start:
        latest_week_complete = True
    else:
        latest_week_complete = bool(
            (pd.notna(latest_data_date) and latest_data_date >= latest_thursday)
            or cutoff_day > latest_thursday
        )

    completed_weeks = set(pd.Timestamp(w).normalize() for w in all_weeks[:-1])
    if latest_week_complete:
        completed_weeks.add(latest_week)

    last_completed_friday, target_entry_week, _, _ = resolve_picks_window(work, p)

    has_volume = 'avg_volume' in work.columns
    median_volume_by_week = (
        work.groupby('w_date')['avg_volume'].median().to_dict() if has_volume else {}
    )

    ticker_data = {}
    for ticker, grp in work.groupby('ticker'):
        grp = grp.sort_values('w_date').reset_index(drop=True)
        if len(grp) < p.min_history:
            continue
        dates = pd.to_datetime(grp['w_date']).values.astype('datetime64[ns]')
        opens_arr = grp['open_price'].to_numpy(dtype=float) if 'open_price' in grp.columns else grp['close_price'].to_numpy(dtype=float)
        # Buy price = day average of the entry day (falls back to the open if unavailable)
        entries_arr = grp['entry_price'].to_numpy(dtype=float) if 'entry_price' in grp.columns else opens_arr
        entries_arr = np.where(np.isfinite(entries_arr) & (entries_arr > 0), entries_arr, opens_arr)
        lows_arr = grp['low_price'].to_numpy(dtype=float) if 'low_price' in grp.columns else grp['close_price'].to_numpy(dtype=float)
        closes_arr = grp['close_price'].to_numpy(dtype=float)
        raw_volumes = grp['avg_volume'].to_numpy(dtype=float) if has_volume else np.full(len(grp), np.nan)
        volume_by_week = {
            pd.Timestamp(d).normalize(): float(v)
            for d, v in zip(dates, raw_volumes)
            if np.isfinite(v)
        }
        prior_volumes = []
        prior_volume_medians = []
        for d in dates:
            prior_week = pd.Timestamp(d).normalize() - pd.Timedelta(days=7)
            prior_volumes.append(volume_by_week.get(prior_week, np.nan))
            prior_volume_medians.append(median_volume_by_week.get(prior_week, np.nan))

        ticker_data[ticker] = {
            'dates': dates,
            'first_dates': pd.to_datetime(grp['first_date']).values.astype('datetime64[ns]'),
            'last_dates': pd.to_datetime(grp['last_date']).values.astype('datetime64[ns]'),
            'opens': opens_arr,
            'entries': entries_arr,
            'closes': closes_arr,
            'lows': lows_arr,
            'volumes': raw_volumes,
            'prior_volumes': np.asarray(prior_volumes, dtype=float),
            'prior_volume_medians': np.asarray(prior_volume_medians, dtype=float),
            'chars': grp['bucket_char'].to_numpy(),
        }

    def passes_liquidity(tdict, idx, is_carry_trade):
        if not has_volume:
            return True
        volume = tdict['prior_volumes'][idx]
        threshold = tdict['prior_volume_medians'][idx]
        return bool(np.isfinite(volume) and np.isfinite(threshold) and volume >= threshold)

    stock_in_shadow = set()
    runs = {s.key: _StrategyRun() for s in strategies}

    for w_idx, w_date in enumerate(all_weeks):
        if progress and w_idx % 3 == 0:
            progress(w_idx / max(len(all_weeks), 1), f"Simulating week {w_idx + 1} of {len(all_weeks)}…")
        week_dt = pd.Timestamp(w_date).normalize()

        # Stop strictly before `target_entry_week` and skip incomplete weeks so intra-week
        # price movements cannot mutate `stock_in_shadow` before picks are generated.
        if week_dt >= target_entry_week or week_dt not in completed_weeks:
            continue

        for run in runs.values():
            run.week_pnls.clear()
            run.shadow_pnls.clear()

        for ticker, tdict in ticker_data.items():
            dates = tdict['dates']
            idx_match = np.where(dates == week_dt.to_datetime64())[0]
            if len(idx_match) == 0:
                continue
            i = int(idx_match[0])
            if i < p.min_history or len(tdict['chars'][:i]) < 5:
                continue

            prior_volume = tdict['prior_volumes'][i]
            was_in_shadow = ticker in stock_in_shadow

            buy_price = tdict['entries'][i]
            if not np.isfinite(buy_price) or buy_price <= 0:
                continue
            buy_date = pd.Timestamp(tdict['first_dates'][i])
            is_carry_trade = False
            effective_entry_mult = 0.98 if is_carry_trade else p.entry_stoploss_gtt_multiplier
            effective_stop_pct = GTTStopLoss.entry_stop_pct_from_mult(effective_entry_mult, p.stop_loss_pct)
            stop_price = GTTStopLoss.gtt_register(buy_price, effective_stop_pct, effective_entry_mult)
            week_last_day = pd.Timestamp(tdict['last_dates'][i]).normalize()
            holding_end = week_last_day
            has_stop_rec = GTTStopLoss._lookup_daily_stop(daily_stops, ticker) is not None
            gtt_fill = GTTStopLoss.gtt_daily_exit(
                daily_stops, ticker, buy_date, holding_end, stop_price,
                gap_aware=p.gap_aware_stop,
                debug_log=log,
                buy_price=buy_price,
                entry_stoploss_gtt_multiplier=effective_entry_mult,
                exit_day_mult=p.exit_day_mult,
            )

            if gtt_fill is not None:
                sell_price, stop_reason, sell_date = gtt_fill
                pnl_pct = round(((sell_price - buy_price) / buy_price) * 100.0, 2)
                exit_reason = stop_reason
                stock_in_shadow.add(ticker)
            elif daily_stops is None or not has_stop_rec:
                # Compatibility fallback when daily OHLC is unavailable for this ticker.
                week_low = float(tdict['lows'][i]) if np.isfinite(tdict['lows'][i]) else np.nan
                if GTTStopLoss.gtt_trigger(stop_price, week_low):
                    sell_price = stop_price
                    sell_date = week_last_day
                    pnl_pct = round(((sell_price - buy_price) / buy_price) * 100.0, 2)
                    exit_reason = (
                        "STOCK_STOP_LOSS_NODATA" if daily_stops is not None
                        else "STOCK_STOP_LOSS"
                    )
                    stock_in_shadow.add(ticker)
                else:
                    sell_price = tdict['closes'][i]
                    sell_date = week_last_day
                    pnl_pct = round(((sell_price - buy_price) / buy_price) * 100, 2)
                    exit_reason = "NORMAL_EXIT"
                    if pnl_pct <= p.stop_loss_pct:
                        exit_reason = "STOCK_STOP_LOSS"
                        stock_in_shadow.add(ticker)
            else:
                sell_price = tdict['closes'][i]
                sell_date = week_last_day
                pnl_pct = round(((sell_price - buy_price) / buy_price) * 100, 2)
                exit_reason = "NORMAL_EXIT"
                if pnl_pct <= p.stop_loss_pct:
                    exit_reason = "STOCK_STOP_LOSS"
                    stock_in_shadow.add(ticker)

            if was_in_shadow:
                if pnl_pct > 0.0:
                    stock_in_shadow.discard(ticker)
                else:
                    continue

            ctx = TickerWeek(ticker, week_dt, tdict['chars'][:i], prior_volume)
            liquidity_ok = passes_liquidity(tdict, i, is_carry_trade)
            has_complete_exit = True
            for strat in strategies:
                run = runs[strat.key]
                if run.halted:
                    run.open_pos.pop(ticker, None)
                    if has_complete_exit:
                        run.shadow_pnls.append(pnl_pct)
                    continue
                sig = strat.visit(ctx, p)
                if sig.buy and liquidity_ok and has_complete_exit:
                    # CARRY: held through last Friday's exit (not stopped) and signalled again. The weekly
                    # trade is unchanged (Monday-open buy, own stop, profit shown this week); only the
                    # charges differ: no sell charges for last week's row, no buy charges for this one.
                    pos = run.open_pos.get(ticker)
                    carried = bool(pos is not None and pos['last_week'] == week_dt - pd.Timedelta(days=7))
                    if carried:
                        pos['trade']['carry_out'] = True
                    trade = {
                        'ticker': ticker,
                        'strategy': strat.key,
                        'buy_date': buy_date.strftime('%Y-%m-%d'),
                        'sell_date': sell_date.strftime('%Y-%m-%d'),
                        'buy_price': round(buy_price, 2),
                        'sell_price': round(sell_price, 2),
                        'confidence': sig.confidence,
                        'exit_reason': exit_reason,
                        'pnl_pct': pnl_pct,
                        'carry_in': carried,
                        'carry_out': False,
                    }
                    run.trades.append(trade)
                    run.week_pnls.append(pnl_pct)
                    if exit_reason == "NORMAL_EXIT":
                        run.open_pos[ticker] = {'trade': trade, 'last_week': week_dt}
                    else:
                        run.open_pos.pop(ticker, None)
                else:
                    run.open_pos.pop(ticker, None)

        for run in runs.values():
            if run.halted:
                if run.shadow_pnls and sum(run.shadow_pnls) / len(run.shadow_pnls) > 0.0:
                    run.halted = False
            elif run.week_pnls and sum(run.week_pnls) / len(run.week_pnls) <= p.portfolio_halt_pct:
                run.halted = True

    # Generate PICKS strictly from completed history prior to `target_entry_week`
    picks = []
    expected_prior_week = target_entry_week - pd.Timedelta(days=7)
    for strat in strategies:
        if runs[strat.key].halted:
            continue
        for ticker, tdict in ticker_data.items():
            if ticker in stock_in_shadow:
                continue
            valid_idx = np.where(tdict['dates'] < target_entry_week.to_datetime64())[0]
            if len(valid_idx) == 0:
                continue
            last_i = int(valid_idx[-1])
            last_week_dt = pd.Timestamp(tdict['dates'][last_i]).normalize()
            if last_week_dt != expected_prior_week:
                continue

            history_slice = tdict['chars'][:last_i + 1]
            if len(history_slice) < p.min_history:
                continue

            if has_volume:
                vol = tdict['volumes'][last_i]
                med = median_volume_by_week.get(last_week_dt, np.nan)
                if not (np.isfinite(vol) and np.isfinite(med) and vol >= med):
                    continue
            else:
                vol = np.nan

            sig = strat.visit(TickerWeek(ticker, target_entry_week, history_slice, vol), p)
            if sig.buy:
                picks.append({
                    'ticker': ticker,
                    'strategy': strat.key,
                    'entry_date': target_entry_week.strftime('%Y-%m-%d'),
                    'price': float(tdict['closes'][last_i]),
                    'confidence': sig.confidence
                })

    trades = [t for run in runs.values() for t in run.trades]
    return pd.DataFrame(trades), pd.DataFrame(picks)


# ==========================================
# CAPITAL ALLOCATION ACROSS STRATEGIES
# ==========================================
def pick_window(df):
    if df.empty:
        return pd.NaT, pd.NaT, False

    required = {'w_date', 'last_date'}
    missing = required.difference(df.columns)
    if missing:
        raise KeyError(f"pick_window() requires columns: {sorted(missing)}")

    latest_week = pd.Timestamp(pd.to_datetime(df['w_date']).max()).normalize()
    latest_data_date = pd.Timestamp(pd.to_datetime(df['last_date']).max()).normalize()
    signal_week_end = latest_week + pd.Timedelta(days=3)
    for_next_week = latest_data_date >= signal_week_end
    return latest_week, signal_week_end, for_next_week


# ==========================================
# ANALYSIS
# ==========================================
_DROP_FOR_DISPLAY = ['sort_date', 'week_period', 'quarter_period', 'year_period']


def _parse_symbols(text):
    seen = {}
    for tok in re.split(r"[\s,;]+", text or ""):
        sym = _bare(tok.strip()).upper()
        if sym:
            seen[sym] = None
    return tuple(seen)


def _load_settings():
    return load_json_dict(SETTINGS_FILE)


def _save_settings(**updates):
    try:
        save_json_atomic({**_load_settings(), **updates}, SETTINGS_FILE)
        return True
    except OSError:
        return False

def has_universe_filter(p: Params) -> bool:
    return bool(p.market_caps) or any(
        v is not None for v in (p.min_market_cap_amt, p.min_fii_hold_pct, p.min_public_hold_pct))


@st.cache_data(show_spinner=False, ttl=600)
def load_market_cap_options():
    try:
        return _FASTA_SQL.load_market_cap_options(get_connection())
    except Exception:
        return []


def attach_market_cap(df, market_cap_map):
    if df.empty or "ticker" not in df:
        return df
    out = df.copy()
    bare = out["ticker"].map(lambda ticker: _bare(str(ticker)).upper())
    out["market_cap"] = bare.map(market_cap_map)
    return out


def universe_counts(p: Params):
    try:
        con = get_connection()
        everyone = {x for x in _FASTA_SQL.universe_symbols(con, Params()) if not x.startswith("^")}
        passing = {x for x in _FASTA_SQL.universe_symbols(con, p) if not x.startswith("^")}
        return len(passing), len(everyone)
    except Exception:
        return 0, None


def analyze(p: Params, progress=None, log=lambda m: None):
    con = get_connection()
    df = _FASTA_SQL.load_market_data(con, p, log, CACHE_DIR)
    if df.empty:
        raise ValueError("The market-data query returned no rows for this date window.")
    if has_universe_filter(p):
        allowed = _FASTA_SQL.universe_symbols(con, p)
        bare = df['ticker'].map(lambda t: _bare(t).upper())
        before = bare.nunique()
        df = df[bare.isin(allowed)].copy()
        log(f"[Universe filter] {df['ticker'].nunique()} of {before} tickers pass "
            f"(market_cap in {list(p.market_caps) or 'ALL'}, market_cap_amt > {p.min_market_cap_amt}, "
            f"fii_hold_pct > {p.min_fii_hold_pct}, public_hold_pct > {p.min_public_hold_pct}).")
        if df.empty:
            raise ValueError("No tickers pass the universe filters. Relax market cap / holding thresholds.")
    if p.restrict_tickers:
        wanted = set(p.restrict_tickers)
        bare = df['ticker'].map(lambda t: _bare(t).upper())
        df = df[bare.isin(wanted)].copy()
        found = set(bare[bare.isin(wanted)])
        log(f"[Portfolio filter] {len(found)} of {len(wanted)} portfolio tickers found in market data.")
        missing = sorted(wanted - found)
        if missing:
            log(f"[Portfolio filter] No market data for: {', '.join(missing)}")
        if df.empty:
            raise ValueError("None of the portfolio tickers were found in the market data.")
    if p.exclude_tickers:
        unwanted = set(p.exclude_tickers)
        bare = df['ticker'].map(lambda t: _bare(t).upper())
        removed = sorted(set(bare[bare.isin(unwanted)]))
        df = df[~bare.isin(unwanted)].copy()
        log(f"[Exclude list] Removed {len(removed)} of {len(unwanted)} listed tickers from the universe.")
        unknown = sorted(unwanted - set(removed))
        if unknown:
            log(f"[Exclude list] Not found in market data: {', '.join(unknown)}")
        if df.empty:
            raise ValueError("Every ticker in the universe is on the exclude list.")
    daily_stops = _FASTA_SQL.load_daily_stop_data(con, p, log, CACHE_DIR)
    nifty_weekly, nifty_q, nifty_y = _FASTA_SQL.load_nifty_benchmark(con, p, log, CACHE_DIR)

    # Carry point-in-time-unaware static segment metadata from the tickers dimension
    # into trades and picks so the segment caps can be applied consistently.
    market_cap_map = _FASTA_SQL.ticker_market_cap_map(con)
    strategies = resolve_strategies(p.strategies)
    raw_trades, picks_df = run_simulation(df, daily_stops, strategies, p, progress, log=log)
    raw_trades = attach_market_cap(raw_trades, market_cap_map)
    picks_df = attach_market_cap(picks_df, market_cap_map)
    training_through, wk_start, wk_end, is_next = resolve_picks_window(df, p)
    training_label = (
        f"training data available through {training_through:%a %Y-%m-%d}"
        if pd.notna(training_through) else "no prior-week training data available"
    )
    picks_title = (
        f"{'NEXT-WEEK' if is_next else 'CURRENT-WEEK'} PICKS — "
        f"entry/signal window Mon {wk_start:%Y-%m-%d} to Thu {wk_end:%Y-%m-%d} · "
        f"{training_label} (data strictly before entry week; signals at Thursday close | "
        f"CARRY = already held)"
    )

    record = _track_record(raw_trades)
    win_ratios_now = {s.key: recency_win_ratio(*record.get(s.key, _NO_TRADES), _week_no(wk_start), p)
                      for s in strategies}
    trades_df, alloc_df = allocate_capital(raw_trades, p)
    trades_df = apply_transaction_costs(trades_df, p)
    if not picks_df.empty:
        picks_df = (allocate_picks(picks_df, win_ratios_now, p)
                    .sort_values('confidence', ascending=False).reset_index(drop=True))

    res = {
        "params": asdict(p), "picks": picks_df, "picks_title": picks_title,
        "data_through": pd.Timestamp(pd.to_datetime(df['last_date']).max()).normalize(),
        "trades": trades_df, "weekly": None, "quarterly": None, "yearly": None,
        "kpis": None, "exit_stats": None, "stop_stats": None, "chart": None,
        "strategies": [s.key for s in strategies], "strategy_stats": None, "win_ratio_chart": None,
        "gap_check_on": bool(p.gap_aware_stop and daily_stops is not None), "log": [],
    }

    if not trades_df.empty:
        trades_df['sort_date'] = pd.to_datetime(trades_df['sell_date'])
        trades_df = trades_df.sort_values('sort_date', kind='stable').reset_index(drop=True)
        trades_df['week_period'] = pd.to_datetime(trades_df['buy_date']).dt.to_period('W')
        trades_df['quarter_period'] = trades_df['sort_date'].dt.to_period('Q')
        trades_df['year_period'] = trades_df['sort_date'].dt.to_period('Y')

        weekly_net = trades_df.groupby('week_period')['net_profit_rupees'].sum()
        weekly_cnt = trades_df.groupby('week_period').size()
        market_week_starts = pd.to_datetime(df['w_date']).dt.normalize()
        first_market_week = market_week_starts.min().to_period('W')
        last_closed_entry_week = (pd.Timestamp(wk_start).normalize() - pd.Timedelta(days=1)).to_period('W')
        if first_market_week <= last_closed_entry_week:
            calendar_weeks = pd.period_range(
                start=first_market_week, end=last_closed_entry_week, freq='W'
            )
        else:
            calendar_weeks = pd.PeriodIndex([], freq='W')
        weekly_net = weekly_net.reindex(calendar_weeks, fill_value=0.0)
        weekly_cnt = weekly_cnt.reindex(calendar_weeks, fill_value=0).astype(int)
        # Idle-capital interest inputs: capital invested each week, and cash freed by sales
        # (proceeds x weekday days until Friday). A carried-out row is not sold, so frees nothing.
        # Weekday cash-days only (sell date up to Friday, max 5); the Sat-Sun interest is applied to the whole
        # capital in apply_weekly_capital_compounding.
        week_sat = trades_df['week_period'].dt.start_time + pd.Timedelta(days=5)
        idle_days = (week_sat - pd.to_datetime(trades_df['sell_date'])).dt.days.clip(lower=0, upper=5)
        sold = ~trades_df['carry_out'].fillna(False).astype(bool) if 'carry_out' in trades_df else True
        proceeds = trades_df['position_capital'] + trades_df['net_profit_rupees']
        weekly_invested = trades_df.groupby('week_period')['position_capital'].sum().reindex(calendar_weeks, fill_value=0.0)
        weekly_freed = (proceeds * idle_days * sold).groupby(trades_df['week_period']).sum().reindex(calendar_weeks, fill_value=0.0)
        weekly_df = pd.DataFrame({
            'week_period': calendar_weeks, 'trades': weekly_cnt.values,
            'net_rupees': weekly_net.values,
            'invested': weekly_invested.values, 'freed_cash_days': weekly_freed.values})
        weekly_df, scaled_trades_df = apply_weekly_capital_compounding(weekly_df, p, raw_trades=raw_trades)
        if p.compound_weekly_capital and not scaled_trades_df.empty:
            trades_df = scaled_trades_df.copy()
            trades_df['sort_date'] = pd.to_datetime(trades_df['sell_date'])
            trades_df = trades_df.sort_values('sort_date', kind='stable').reset_index(drop=True)
            trades_df['week_period'] = pd.to_datetime(trades_df['buy_date']).dt.to_period('W')
            trades_df['quarter_period'] = trades_df['sort_date'].dt.to_period('Q')
            trades_df['year_period'] = trades_df['sort_date'].dt.to_period('Y')
        res["trades"] = trades_df

        stop_reasons = (
            "STOCK_STOP_LOSS",
            "STOPLOSS_ENTRYDAY",
            "STOPLOSS_EXITDAY",
            "STOPLOSS_MIDWEK",
            "STOP_OPENGAP",
            "STOCK_STOP_LOSS_GAP",
            "STOCK_STOP_LOSS_NODATA",
        )
        n_stops = int(trades_df['exit_reason'].isin(stop_reasons).sum())
        gaps = trades_df[trades_df['exit_reason'].isin(("STOP_OPENGAP", "STOCK_STOP_LOSS_GAP"))]
        nodata = int((trades_df['exit_reason'] == 'STOCK_STOP_LOSS_NODATA').sum())
        at_stop = int((
                              trades_df['exit_reason'].isin(("STOCK_STOP_LOSS", "STOPLOSS_ENTRYDAY", "STOPLOSS_EXITDAY", "STOPLOSS_MIDWEK"))
                              & (trades_df['pnl_pct'] == p.stop_loss_pct)
                      ).sum())
        res["stop_stats"] = {
            "n_stops": n_stops, "at_stop": at_stop, "gaps": len(gaps),
            "gap_avg": float(gaps['pnl_pct'].mean()) if len(gaps) else None,
            "nodata": nodata, "below_stop_weekly_exit": max(0, n_stops - at_stop - len(gaps) - nodata),
        }

        weekly_net = pd.Series(weekly_df['net_rupees'].values, index=calendar_weeks)  # now includes interest
        weekly_pct = (weekly_df['net_rupees'] / weekly_df['base_capital'].replace(0.0, np.nan)).fillna(0.0) * 100.0
        weekly_df['portfolio_ret'] = weekly_pct.values
        weekly_df['nifty_ret'] = weekly_df['week_period'].map(lambda w: nifty_weekly.get(w, 0.0))
        weekly_df['quarter_period'] = weekly_df['week_period'].dt.asfreq('Q')
        weekly_df['year_period'] = weekly_df['week_period'].dt.asfreq('Y')
        res["weekly"] = weekly_df

        q = weekly_df.groupby('quarter_period')['portfolio_ret'].sum()
        res["quarterly"] = pd.DataFrame({
            'Quarter': q.index.astype(str), 'Portfolio PnL %': q.values,
            'Nifty 50 %': [nifty_q.get(k, 0.0) for k in q.index]})
        weekly_pct.index = weekly_df['week_period']
        quarter_net = weekly_net.groupby(weekly_net.index.asfreq('Q')).sum()
        quarter_pct = weekly_pct.groupby(weekly_pct.index.asfreq('Q')).sum()
        best_q, worst_q = quarter_pct.idxmax(), quarter_pct.idxmin()
        y = weekly_df.groupby('year_period')['portfolio_ret'].sum()
        res["yearly"] = pd.DataFrame({
            'Year': y.index.astype(str), 'Portfolio PnL %': y.values,
            'Nifty 50 %': [nifty_y.get(k, 0.0) for k in y.index]})
        for key in ("quarterly", "yearly"):
            res[key]['Alpha %'] = res[key]['Portfolio PnL %'] - res[key]['Nifty 50 %']

        ch = weekly_df.sort_values('week_period')
        res["chart"] = pd.DataFrame({
            'Portfolio (cumulative %)': ch['portfolio_ret'].cumsum().values,
            'Nifty 50 (cumulative %, traded weeks)': ch['nifty_ret'].cumsum().values,
        }, index=ch['week_period'].dt.start_time)

        res["exit_stats"] = (trades_df.groupby('exit_reason')
                             .agg(trades=('ticker', 'count'), avg_pnl_pct=('pnl_pct', 'mean'),
                                  avg_net_pnl_pct=('net_pnl_pct', 'mean'), net_rupees=('net_profit_rupees', 'sum'))
                             .reset_index().sort_values('trades', ascending=False))

        keys = [s.key for s in strategies]
        by = trades_df.groupby('strategy')
        stats = pd.DataFrame({
            'trades': by.size(),
            'win rate %': by['pnl_pct'].apply(lambda s: float((s > 0).mean() * 100)),
            'avg net PnL %': by['net_pnl_pct'].mean(),
            'net ₹': by['net_profit_rupees'].sum(),
            'capital ₹': by['position_capital'].sum(),
        }).reindex(keys)
        stats['trades'] = stats['trades'].fillna(0).astype(int)
        stats['avg capital share %'] = alloc_df[alloc_df['weight'] > 0].groupby('strategy')['weight'].mean() * 100
        stats['win ratio now %'] = pd.Series(win_ratios_now) * 100
        res["strategy_stats"] = stats.rename_axis('strategy').reset_index()
        res["win_ratio_chart"] = alloc_df.pivot(index='week', columns='strategy', values='win_ratio') * 100

        total_trades = len(trades_df)
        overall = float(weekly_pct.sum())
        capital = float(trades_df.groupby('week_period')['position_capital'].sum().sum())
        rebased_capital_end = float(weekly_df['rebased_next_capital'].iloc[-1]) if not weekly_df.empty else float(p.weekly_capital)
        net_abs = float(trades_df['net_profit_rupees'].sum())
        gw, lw = weekly_pct.idxmax(), weekly_pct.idxmin()
        res["kpis"] = {
            "overall_pnl_pct": overall,
            "avg_pnl_per_trade_pct": overall / total_trades if total_trades else 0.0,
            "total_trades": total_trades,
            "total_costs": float(trades_df['total_transaction_cost'].sum()),
            "gross_abs": float(trades_df['gross_profit_rupees'].sum()),
            "rebased_capital_end": rebased_capital_end,
            "net_abs": net_abs,
            "interest_abs": float(weekly_df['interest_rupees'].sum()),
            "avg_net_abs_per_trade": float(trades_df['net_profit_rupees'].mean()),
            "capital_deployed": capital,
            "net_return_on_capital_pct": (net_abs / capital * 100.0) if capital else 0.0,
            "avg_net_pnl_pct": float(trades_df['net_pnl_pct'].mean()),
            "max_gain_week": (str(gw), float(weekly_pct.loc[gw]), float(weekly_net.loc[gw])),
            "max_loss_week": (str(lw), float(weekly_pct.loc[lw]), float(weekly_net.loc[lw])),
            "best_quarter": (str(best_q), float(quarter_pct.loc[best_q]), float(quarter_net.loc[best_q])),
            "worst_quarter": (str(worst_q), float(quarter_pct.loc[worst_q]), float(quarter_net.loc[worst_q])),
        }

    return res


# ==========================================
# UI HELPERS
# ==========================================
def _display(df):
    out = df.copy()
    for c in out.columns:
        if isinstance(out[c].dtype, pd.PeriodDtype):
            out[c] = out[c].astype(str)
    return out


def _table(df, **kw):
    st.dataframe(_display(df), hide_index=True, **_W, **kw)


def _signed(x, money=False, pct=False):
    s = f"{x:+,.2f}"
    return f"₹{s}" if money else (f"{s}%" if pct else s)


def _portfolio_symbols():
    holdings = st.session_state.get("all_holdings") or {}
    excl = {s.upper() for s in (st.session_state.get("excluded_symbols") or set())}
    return sorted({h["tradingsymbol"].upper()
                   for hs in holdings.values() for h in hs
                   if h.get("tradingsymbol") and h["tradingsymbol"].upper() not in excl})


def _effective_today(raw_today: date | None = None, advance_days: int = 0) -> date:
    """Return `raw_today` (defaulting to `date.today()`), optionally advanced by 0..3 days."""
    d = raw_today or utils.ProgramClock.today()
    days = int(advance_days or 0)
    if days <= 0:
        return d
    return (pd.Timestamp(d) + pd.Timedelta(days=days)).date()


NO_CUTOFF = date(1970, 1, 1)  # cutoff date value meaning "cleared / not used"


def _clear_caches():
    reset_connection()
    st.session_state.pop(RESULT_KEY, None)
    removed = 0
    if CACHE_DIR.exists():
        for f in CACHE_DIR.glob("cache_*.parquet"):
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# ==========================================
# REPORT SECTIONS
# ==========================================
def _bare(ticker):
    return re.sub(r"\.(NS|BO)$", "", ticker, flags=re.IGNORECASE)


def _basket(picks, capital, equal_weight=False, market_cap_caps_pct=None):
    """Build order basket across unique tickers.

    When `equal_weight=True`, capital is split equally across unique tickers.
    When `equal_weight=False`, allocations from `picks` are summed per unique ticker
    so they match the strategy-weighted `allocation` column in the picks table.
    """
    if equal_weight:
        df = picks.drop_duplicates(subset=['ticker'], keep='first').copy()
        df['allocation'] = capital / max(len(df), 1)
    else:
        aggregations = {'price': ('price', 'first'), 'allocation': ('allocation', 'sum')}
        if 'market_cap' in picks.columns:
            aggregations['market_cap'] = ('market_cap', 'first')
        df = picks.groupby('ticker', as_index=False, sort=False).agg(**aggregations)
    if equal_weight and 'market_cap' in picks.columns:
        cap_lookup = picks.drop_duplicates('ticker').set_index('ticker')['market_cap']
        df['market_cap'] = df['ticker'].map(cap_lookup)
    df = _apply_market_cap_ticker_caps(df, 'allocation', capital, market_cap_caps_pct)
    ok = df['price'] > 0
    df['qty'] = np.where(ok, np.floor(df['allocation'] / df['price'].where(ok, 1.0)), 0).astype(int)
    out = df[['ticker', 'price', 'allocation', 'qty']].copy()
    out['invested'] = out['qty'] * out['price']
    denom = capital if capital > 0 else 1.0
    out['alloc_pct'] = out['allocation'] / denom * 100.0
    out['invested_pct'] = out['invested'] / denom * 100.0
    return out


def _show_picks(res):
    st.subheader(res["picks_title"])
    picks = res["picks"]
    if picks.empty:
        st.info("No active buy picks for the current week matching the criteria.")
        return
    split = picks.groupby('strategy').agg(n=('ticker', 'count'), weight=('strategy_weight', 'first'))
    st.caption("Weekly pool split: " + " · ".join(
        f"{STRATEGIES[k].label if k in STRATEGIES else k} {r.weight:.0%} ({r.n} picks)" for k, r in split.iterrows()))
    # CARRY = a pick that is already held in the live portfolio: it can be kept through the
    # Friday exit instead of being sold and re-bought on Monday.
    held_now = set(_portfolio_symbols())
    picks = picks.copy()
    picks.insert(1, "carry", [_bare(str(t)).upper() in held_now for t in picks["ticker"]])
    if held_now:
        n_carry = int(picks["carry"].sum())
        carry_names = ", ".join(_bare(str(t)) for t in picks.loc[picks["carry"], "ticker"].unique())
        st.caption(f"Carry candidates (picked and already held): {n_carry} of {len(picks)} picks"
                   + (f" - {carry_names}" if n_carry else "") + ".")
    else:
        st.caption("Carry check unavailable: holdings not loaded (Setup → Fetch Holdings).")
    c1, c2 = st.columns([5, 2])
    with c1:
        _table(picks, column_config={
            "confidence": st.column_config.NumberColumn("confidence %", format="%.2f"),
            "price": st.column_config.NumberColumn("price", format="%.2f"),
            "strategy_win_ratio": st.column_config.NumberColumn("win ratio", format="%.3f"),
            "strategy_weight": st.column_config.NumberColumn("capital weight", format="%.3f"),
            "allocation": st.column_config.NumberColumn("allocation ₹", format="%.0f")})
    with c2:
        eq_weight = bool(res["params"].get("equal_weight_basket", False))
        default_pick_cap = (
            float(res["kpis"]["rebased_capital_end"])
            if res.get("kpis") and res["params"].get("compound_weekly_capital")
            else float(res["params"]["weekly_capital"])
        )
        capital = st.number_input("Capital (₹)", 0.0, 1e10, default_pick_cap, 10_000.0,
                                  key="fasta_pick_capital",
                                  help=("Equal weight across unique tickers. " if eq_weight else
                                        "Summed strategy allocations per unique ticker (scaled to Capital when changed). ")
                                       + "Quantity = whole shares at the latest close.")
        basket = _basket(
            picks, capital, equal_weight=eq_weight,
            market_cap_caps_pct=res["params"].get("market_cap_allocation_pct", {}),
        )
        deployed = float(basket['invested'].sum())
        deployed_pct = (deployed / capital * 100.0) if capital > 0 else 0.0
        st.caption(f"Available: ₹{capital:,.0f}  \nDeployed: ₹{deployed:,.0f} ({deployed_pct:.1f}%)  \n"
                   f"Unused: ₹{max(capital - deployed, 0.0):,.0f} ({max(100.0 - deployed_pct, 0.0):.1f}%)")
        mode = st.radio("List as", ["Quantity", "Amount ₹", "Percentage %"], horizontal=True, key="fasta_pick_mode",
                        help="Quantity: whole shares at the last close. Amount: the rupee allocation per ticker. "
                             "Percentage: each ticker's allocation as a % of Capital.")
        if mode == "Quantity":
            st.caption("Ticker list (copy): TICKER⇥+qty")
            zero_mask = basket['qty'] == 0
            ordered_basket = pd.concat([basket[~zero_mask], basket[zero_mask]], ignore_index=True)
            st.code("\n".join(f"{_bare(t)}\t+{q}" for t, q in zip(ordered_basket['ticker'], ordered_basket['qty'])), language=None)
            zero_qty = int(zero_mask.sum())
            if zero_qty:
                st.caption(f"Included all {len(basket)} picks; {zero_qty} pick(s) have quantity 0 because the allocation buys less than one share (listed at the end).")
        elif mode == "Amount ₹":
            st.caption("Ticker list (copy): TICKER⇥+amount")
            st.code("\n".join(f"{_bare(t)}\t+{a:.0f}" for t, a in zip(basket['ticker'], basket['allocation'])), language=None)
        else:
            st.caption("Ticker list (copy): TICKER⇥+% of Capital")
            st.code("\n".join(f"{_bare(t)}\t+{pc:.1f}" for t, pc in zip(basket['ticker'], basket['alloc_pct'])), language=None)
    with st.expander("Order basket detail"):
        _table(basket, column_config={
            "price": st.column_config.NumberColumn("last close", format="%.2f"),
            "allocation": st.column_config.NumberColumn("allocation ₹", format="%.0f"),
            "alloc_pct": st.column_config.NumberColumn("allocation %", format="%.1f"),
            "invested": st.column_config.NumberColumn("invested ₹", format="%.0f"),
            "invested_pct": st.column_config.NumberColumn("invested %", format="%.1f")})
        st.caption(f"Invested ₹{basket['invested'].sum():,.0f} of ₹{capital:,.0f} "
                   f"(the rest is whole-share rounding).")

    show_news(picks)


def _show_performance(res, p):
    k = res["kpis"]
    c = st.columns(4)
    c[0].metric("Initial capital (₹)", f"{p.weekly_capital:,.0f}",
                help="Capital the back-test starts with in week 1 (the weekly capital pool).")
    c[1].metric("Invested capital (₹)", f"{k['capital_deployed']:,.0f}",
                help="Total capital put into trades, summed over every week (each week's position capital).")
    c[2].metric("Net PnL (₹)", _signed(k["net_abs"], money=True))
    c[3].metric("Net return on capital traded", _signed(k["net_return_on_capital_pct"], pct=True))
    c = st.columns(5)
    c[0].metric("Completed trades", f"{k['total_trades']:,}")
    c[1].metric("Avg net PnL / trade", _signed(k["avg_net_pnl_pct"], pct=True))
    c[2].metric("Cumulative realised PnL", _signed(k["overall_pnl_pct"], pct=True),
                help="Sum of weekly portfolio returns across all weeks (includes idle-capital interest).")
    c[3].metric("Transaction costs (₹)", f"{k['total_costs']:,.2f}")
    c[4].metric("Idle capital interest (₹)", _signed(k.get("interest_abs", 0.0), money=True),
                help="Interest earned on capital that was not invested (annual rate accrued daily).")
    c = st.columns(4)
    gw, lw = k["max_gain_week"], k["max_loss_week"]
    bq, wq = k["best_quarter"], k["worst_quarter"]
    c[0].metric("Best week", _signed(gw[1], pct=True), f"₹{gw[2]:+,.0f}", help=gw[0])
    c[1].metric("Worst week", _signed(lw[1], pct=True), f"₹{lw[2]:+,.0f}", help=lw[0])
    c[2].metric("Best quarter", _signed(bq[1], pct=True), f"₹{bq[2]:+,.0f}", help=bq[0])
    c[3].metric("Worst quarter", _signed(wq[1], pct=True), f"₹{wq[2]:+,.0f}", help=wq[0])
    st.caption(f"Rebased capital: ₹{k.get('rebased_capital_end', p.weekly_capital):,.2f} · "
               f"Gross PnL ₹{k['gross_abs']:+,.2f} · Avg net PnL/trade ₹{k['avg_net_abs_per_trade']:+,.2f} · "
               f"Best week {gw[0]} · Worst week {lw[0]} · Best quarter {bq[0]} · Worst quarter {wq[0]}")

    st.subheader("Portfolio vs Nifty 50")
    st.line_chart(res["chart"])
    st.caption("Cumulative sum of weekly returns; Nifty is shown over the weeks the strategy traded.")

    st.subheader("Strategies")
    _table(res["strategy_stats"], column_config={
        c: st.column_config.NumberColumn(format="%+.2f" if c in ("avg net PnL %", "net ₹") else "%.2f")
        for c in ("win rate %", "avg net PnL %", "net ₹", "capital ₹", "avg capital share %", "win ratio now %")})
    st.line_chart(res["win_ratio_chart"])
    st.caption("Recency-weighted win ratio per strategy, scored on earlier weeks only. Each week's capital is split "
               "between the strategies that have trades that week in proportion to these ratios.")

    cq, cy = st.columns(2)
    fmt = {"Portfolio PnL %": st.column_config.NumberColumn(format="%+.2f"),
           "Nifty 50 %": st.column_config.NumberColumn(format="%+.2f"),
           "Alpha %": st.column_config.NumberColumn(format="%+.2f")}
    with cq:
        st.subheader("Quarterly")
        _table(res["quarterly"], column_config=fmt)
    with cy:
        st.subheader("Yearly")
        _table(res["yearly"], column_config=fmt)

    st.subheader("Exits")
    ss = res["stop_stats"]
    msg = (f"{ss['n_stops']} stop exits: {ss['at_stop']} filled exactly at {p.stop_loss_pct:+.2f}% "
           f"(opened above the stop, traded down through it), {ss['gaps']} gap-down fills"
           + (f" (average {ss['gap_avg']:+.2f}%)" if ss['gap_avg'] is not None else "")
           + f", {ss['nodata']} without daily data, {ss['below_stop_weekly_exit']} closed below the stop at the weekly exit.")
    st.info(msg + ("" if res["gap_check_on"] else "  Gap-aware fill pricing is OFF."))
    _table(res["exit_stats"], column_config={
        "avg_pnl_pct": st.column_config.NumberColumn(format="%+.2f"),
        "avg_net_pnl_pct": st.column_config.NumberColumn(format="%+.2f"),
        "net_rupees": st.column_config.NumberColumn("net ₹", format="%+,.2f")})


def _set_weeklog_week(week_key, selected_week):
    """Update the selected week in a Streamlit button callback."""
    st.session_state[week_key] = selected_week


def _download_all_trades_button(res, key, compact=False):
    """Download every trade of the complete run (all weeks, no filters) as CSV."""
    all_trades = res["trades"].drop(columns=_DROP_FOR_DISPLAY, errors="ignore")
    label = ("⬇ All trades (CSV)" if compact
             else f"⬇ Download ALL trades - all weeks, complete run (CSV) · {len(all_trades):,} trades")
    st.download_button(
        label,
        all_trades.to_csv(index=False).encode(),
        "fasta_all_trades_complete_run.csv", "text/csv",
        key=key, disabled=all_trades.empty, use_container_width=compact,
        help=f"All {len(all_trades):,} trades across all weeks, complete run",
    )


def _show_weekly(res):
    trades, weekly = res["trades"], res["weekly"].sort_values('week_period', ascending=False)
    weeks = [str(w) for w in weekly['week_period']]
    if not weeks:
        st.info("No weekly performance data is available.")
        return

    # Keep the selected week in session state so the dropdown and navigation
    # buttons remain synchronized across Streamlit reruns.
    week_key = "fasta_weeklog_selected_week"
    if st.session_state.get(week_key) not in weeks:
        st.session_state[week_key] = weeks[0]

    prev_col, week_col, next_col, dl_col = st.columns([1.4, 3.0, 1.4, 1.8], vertical_alignment="center")
    with prev_col:
        current_idx = weeks.index(st.session_state[week_key])
        st.button(
            "← Previous Week",
            key="fasta_weeklog_previous",
            disabled=current_idx >= len(weeks) - 1,
            use_container_width=True,
            on_click=_set_weeklog_week,
            args=(week_key, weeks[current_idx + 1]) if current_idx < len(weeks) - 1 else (),
        )

    with week_col:
        chosen = st.selectbox( "Week:",label_visibility="collapsed",
                               options=weeks, key=week_key,)
    with next_col:
        current_idx = weeks.index(chosen)
        st.button(
            "Next Week →",
            key="fasta_weeklog_next",
            disabled=current_idx <= 0,
            use_container_width=True,
            on_click=_set_weeklog_week,
            args=(week_key, weeks[current_idx - 1]) if current_idx > 0 else (),
        )
    with dl_col:
        _download_all_trades_button(res, "fasta_dl_all_trades_weekly", compact=True)
    row = weekly[weekly['week_period'].astype(str) == chosen].iloc[0]
    c = st.columns(4)
    c[0].metric("Portfolio PnL", _signed(row.portfolio_ret, pct=True))
    c[1].metric("Nifty 50", _signed(row.nifty_ret, pct=True))
    c[2].metric("Net PnL incl. interest (₹)", _signed(row.net_rupees, money=True),
                help=f"Includes idle-capital interest of ₹{row.interest_rupees:,.2f}.")
    c[3].metric("Trades", int(row.trades))
    if int(row.trades) == 0:
        st.info("No completed entry trades were recorded for this week. Trades whose exit window "
                "extends into the current/incomplete week are excluded from historical performance.")
    g = trades[trades['week_period'].astype(str) == chosen].drop(columns=_DROP_FOR_DISPLAY)
    _table(g)
    with st.expander("All weeks - summary"):
        w = weekly[['week_period', 'trades', 'portfolio_ret', 'nifty_ret', 'interest_rupees', 'net_rupees']].rename(columns={
            'week_period': 'week', 'portfolio_ret': 'portfolio %', 'nifty_ret': 'nifty %',
            'interest_rupees': 'interest ₹', 'net_rupees': 'net ₹ (incl. interest)'})
        _table(w)


def _show_trades(res):
    trades = res["trades"].drop(columns=_DROP_FOR_DISPLAY)
    c1, c2 = st.columns(2)
    tickers = c1.multiselect("Ticker", sorted(trades['ticker'].unique()))
    reasons = c2.multiselect("Exit reason", sorted(trades['exit_reason'].unique()))
    if tickers:
        trades = trades[trades['ticker'].isin(tickers)]
    if reasons:
        trades = trades[trades['exit_reason'].isin(reasons)]
    st.caption(f"{len(trades):,} trades")
    _table(trades)
    d1, d2 = st.columns(2)
    with d1:
        st.download_button("⬇ Download filtered view (CSV)", trades.to_csv(index=False).encode(),
                           "fasta_trades_filtered.csv", "text/csv", key="fasta_dl_filtered_trades")
    with d2:
        _download_all_trades_button(res, "fasta_dl_all_trades_tab")


def _show_stop_checker(default_entry_mult=0.98, default_exit_day_mult=0.99, default_stop=-2.0):
    st.caption("Shows the daily open/low of one ticker-week and what the stop logic does with it.")
    with st.form("fasta_stopcheck"):
        c1, c2, c3 = st.columns(3)
        ticker = c1.text_input("Ticker", placeholder="MAXHEALTH.NS")
        week = c2.date_input("Week start (Monday)", utils.ProgramClock.today())
        entry = c3.number_input("Entry price (0 = entry-day average)", 0.0, 1e7, 0.0, 0.5)
        c4, c5, c6 = st.columns(3)
        entry_m = c4.number_input("Entry stoploss GTT multiplier", 0.0, 1.10, float(default_entry_mult), 0.005, format="%.5f")
        exit_day_m = c6.number_input("Exitday stoploss multiplier (0 = off)", 0.0, 1.10, float(default_exit_day_mult), 0.005, format="%.5f")
        go = st.form_submit_button("Check")
    if not go:
        return
    if not ticker.strip():
        st.warning("Enter a ticker.")
        return
    stop = GTTStopLoss.entry_stop_pct_from_mult(entry_m, float(default_stop))
    try:
        out = stop_check(
            get_connection(), ticker.strip(), week, entry or None, stop,
            entry_stoploss_gtt_multiplier=entry_m, exit_day_mult=exit_day_m,
                                                    )
    except Exception as exc:
        st.error(f"Could not run the check: {exc}")
        return
    if out is None:
        st.warning(f"No daily rows for {ticker} in the week of {pd.Timestamp(week).date()} "
                   "(check the ticker spelling / date).")
        return
    st.write(f"**{ticker}** | week of {out['week_start'].date()} | entry {out['entry']:,.2f} | "
             f"stop {stop:+.2f}% = {out['stop_px']:,.2f}")
    _table(out["daily"])
    fill = out["fill"]
    if fill is None:
        st.success("The stop is never reached this week: no stop exit.")
    elif fill[1] in ("STOP_OPENGAP", "STOCK_STOP_LOSS_GAP"):
        st.error(f"{fill[2].date()} ({fill[1]}): it opened at {fill[0]:,.2f}, below the stop, so the exit is at that open "
                 f"({(fill[0] / out['entry'] - 1) * 100:+.2f}%), not at {stop:+.2f}%.")
    else:
        st.warning(f"{fill[2].date()} ({fill[1]}): it opened ABOVE the stop and then traded down through it, so the stop order "
                   f"fills at the stop price {fill[0]:,.2f} ({(fill[0] / out['entry'] - 1) * 100:+.2f}%).")


# ==========================================
# PAGE ENTRY POINT
# ==========================================
def render():
    st.header("⚙️ FASTA ALGO")
    st.caption("Multi-strategy weekly-rotation back-test with Nifty 50 benchmark. "
               "Signals use strictly past, completed weeks (no look-ahead).")

    tab_report, tab_stop = st.tabs(["📊 Back-test report", "🛑 Stop-loss checker"])

    with tab_report:
        p, submitted, clear_cache_clicked = FastaParameters.render_form()

        if clear_cache_clicked:
            n = _clear_caches()
            st.toast(f"Cleared {n} cache file(s). Run the analysis again.")
            st.rerun()

        if submitted and not p.strategies:
            st.warning("Select at least one strategy.")
            submitted = False
        if submitted:
            log_lines = []
            bar = st.progress(0.0, text="Loading data…")
            try:
                res = analyze(p, progress=lambda f, t: bar.progress(min(max(f, 0.0), 1.0), text=t),
                              log=log_lines.append)
            except Exception as exc:
                bar.empty()
                st.error(f"Analysis failed: {exc}")
                st.exception(exc)
            else:
                bar.empty()
                res["log"] = log_lines
                st.session_state[RESULT_KEY] = res


        res = st.session_state.get(RESULT_KEY)
        if res is None:
            st.info("Set the parameters and press **Run analysis**. The first run can take a while; "
                    "market data is cached to parquet afterwards.")
        else:
            rp = Params(**res["params"])
            st.caption(f"Window {rp.start_date} → {rp.cutoff_date or 'latest data'} · data through {res['data_through']:%Y-%m-%d} "
                       + f"· strategies: {', '.join(STRATEGIES[k].label if k in STRATEGIES else k for k in rp.strategies)} "
                         f"· confidence ≥ {rp.confidence_cutoff:g}% "
                         f"· entry mult {rp.entry_stoploss_gtt_multiplier:g} ({rp.stop_loss_pct:+.2f}%) "
                       + (f"· exit_day_mult {rp.exit_day_mult:g} " if rp.exit_day_mult > 0 else "· exit_day_mult OFF ")
                       + f"· ₹{rp.weekly_capital:,.0f}/week"
                       + (" · weekly capital compounded (profit & loss)"
                          if rp.compound_weekly_capital else "")
                       + (" · equal-weight basket" if rp.equal_weight_basket else " · strategy-weighted basket")
                       + (f" · portfolio only ({len(rp.restrict_tickers)} tickers)" if rp.restrict_tickers else "")
                       + (f" · {len(rp.exclude_tickers)} excluded" if rp.exclude_tickers else "")
                       + (f" · cap {'/'.join(rp.market_caps)}" if rp.market_caps else "")
                       + (f" · mcap amt > {rp.min_market_cap_amt:g}" if rp.min_market_cap_amt is not None else "")
                       + (f" · FII > {rp.min_fii_hold_pct:g}%" if rp.min_fii_hold_pct is not None else "")
                       + (f" · public > {rp.min_public_hold_pct:g}%" if rp.min_public_hold_pct is not None else ""))

            if res["kpis"] is None:
                st.warning("No completed transactions generated with current rules.")
                _show_picks(res)
            else:
                t_picks, t_perf, t_week, t_trades = st.tabs(
                    ["📌 Picks", "📈 Performance", "🗓️ Weekly log", "🧾 All trades"])
                with t_picks:
                    _show_picks(res)
                with t_perf:
                    _show_performance(res, rp)
                with t_week:
                    _show_weekly(res)
                with t_trades:
                    _show_trades(res)

            if res["log"]:
                with st.expander("Run log"):
                    st.code("\n".join(res["log"]), language=None)

    with tab_stop:
        res = st.session_state.get(RESULT_KEY)
        default_stop = res["params"]["stop_loss_pct"] if res else Params().stop_loss_pct
        default_entry_mult = res["params"].get("entry_stoploss_gtt_multiplier", Params().entry_stoploss_gtt_multiplier) if res else Params().entry_stoploss_gtt_multiplier
        default_exit_day_mult = res["params"].get("exit_day_mult", Params().exit_day_mult) if res else Params().exit_day_mult
        _show_stop_checker(default_entry_mult, default_exit_day_mult, default_stop)