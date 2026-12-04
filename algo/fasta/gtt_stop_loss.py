"""GTT and daily stop-loss calculations used by FASTA.

This module is intentionally independent of Streamlit and FASTA SQL.
Call the public static methods from other modules as needed.
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd


class GTTStopLoss:
    """Stateless GTT/stop-loss API for simulation and external callers."""

    @staticmethod
    def entry_stop_pct_from_mult(entry_mult, fallback_pct=-2.0):
        """Convert an entry GTT multiplier (e.g. 0.98) to percentage offset (e.g. -2.0)."""
        try:
            m = float(entry_mult)
            if np.isfinite(m) and m > 0.0:
                return round((m - 1.0) * 100.0, 4)
        except (TypeError, ValueError):
            pass
        return float(fallback_pct)


    @staticmethod
    def gtt_register(buy_price, stop_loss_pct=None, entry_stoploss_gtt_multiplier=None):
        """Register a GTT stop price from the executed buy price."""
        buy_price = float(buy_price)
        if not np.isfinite(buy_price) or buy_price <= 0:
            raise ValueError("GTT registration requires a positive finite buy price.")
        if entry_stoploss_gtt_multiplier is not None:
            m = float(entry_stoploss_gtt_multiplier)
            if np.isfinite(m) and m > 0.0:
                return buy_price * m
        pct = -2.0 if stop_loss_pct is None else float(stop_loss_pct)
        return buy_price * (1.0 + pct / 100.0)


    @staticmethod
    def gtt_trigger(stop_price, day_low):
        """Daily GTT trigger: signal when the day's low reaches or crosses the stop."""
        return bool(
            np.isfinite(day_low)
            and np.isfinite(stop_price)
            and float(day_low) <= float(stop_price)
        )


    @staticmethod
    def _lookup_daily_stop(daily_stops, ticker):
        if not daily_stops:
            return None
        if ticker in daily_stops:
            return daily_stops[ticker]
        bare = re.sub(r"\.(NS|BO)$", "", str(ticker), flags=re.IGNORECASE).upper()
        return daily_stops.get(bare)


    @staticmethod
    def gtt_daily_exit(
            daily_stops, ticker, entry_date, end_date, stop_price, gap_aware=True,
            debug_log=None, buy_price=None, entry_stoploss_gtt_multiplier=0.98,
            exit_day_mult=0.99,
    ):
        """Return (fill_price, reason, fill_date) for the first daily GTT trigger.

        Order of stoploss GTT multipliers (0.0 disables a day-of-week ratchet):
        1. Entry stoploss GTT multiplier (`entry_stoploss_gtt_multiplier`, default 0.98):
           sets base stop `buy_price * entry_stoploss_gtt_multiplier` (falling back to
           `stop_price` if `buy_price` is not provided).
        2. Exit-day stoploss multiplier (`exit_day_mult`, default 0.99, 0.0 = off):
           on the exit day (hardcoded to Friday, weekday 4), candidate is
           `max(base_stop, day_open * exit_day_mult)`.
        """
        rec = GTTStopLoss._lookup_daily_stop(daily_stops, ticker)
        if rec is None:
            return None

        dates, opens, lows = rec
        if len(dates) == 0:
            return None

        entry_day = pd.Timestamp(entry_date).normalize()
        end_day = pd.Timestamp(end_date).normalize()
        entry_mult = float(entry_stoploss_gtt_multiplier) if entry_stoploss_gtt_multiplier is not None else 0.0
        exit_day_mult = float(exit_day_mult) if exit_day_mult is not None else 0.0

        order = np.argsort(dates, kind="stable")
        dates, opens, lows = dates[order], opens[order], lows[order]

        start_idx = np.searchsorted(dates, entry_day.to_datetime64(), side="left")
        end_idx = np.searchsorted(dates, end_day.to_datetime64(), side="right")
        original_stop = float(stop_price)
        if buy_price is not None and np.isfinite(buy_price) and float(buy_price) > 0 and np.isfinite(entry_mult) and entry_mult > 0.0:
            base_stop = float(buy_price) * entry_mult
        else:
            base_stop = original_stop
        active_stop = max(original_stop, base_stop) if (np.isfinite(original_stop) and np.isfinite(base_stop)) else base_stop
        ratcheted_on = None
        for idx in range(start_idx, end_idx):
            trigger_date = pd.Timestamp(dates[idx]).normalize()
            day_open = opens[idx]
            # 3. Exit-day stoploss multiplier: exit day is hardcoded to Friday (weekday 4)
            if np.isfinite(exit_day_mult) and exit_day_mult > 0.0 and trigger_date.weekday() == 4:
                if np.isfinite(day_open) and day_open > 0:
                    exit_day_candidate = max(base_stop, float(day_open) * exit_day_mult)
                    prev_stop = active_stop
                    active_stop = max(active_stop, exit_day_candidate)
                    if active_stop > prev_stop:
                        ratcheted_on = trigger_date
                    if debug_log is not None:
                        debug_log(
                            f"[GTT-EXITDAY] {ticker} entry={entry_day.date()} exit_day={trigger_date.date()} "
                            f"base_stop={base_stop:.2f} prev_stop={prev_stop:.2f} exit_day_open={float(day_open):.2f} "
                            f"exit_day_mult={exit_day_mult:.5f} cand={exit_day_candidate:.2f} -> active_stop={active_stop:.2f} low={float(lows[idx]):.2f}"
                        )

            if not GTTStopLoss.gtt_trigger(active_stop, lows[idx]):
                continue

            is_gap = bool(
                gap_aware
                and trigger_date > entry_day
                and np.isfinite(opens[idx])
                and opens[idx] <= active_stop
            )
            if is_gap:
                reason = "STOP_OPENGAP"
                fill_price = float(opens[idx])
            elif trigger_date == entry_day:
                reason = "STOPLOSS_ENTRYDAY"
                fill_price = float(active_stop)
            elif trigger_date == end_day:
                reason = "STOPLOSS_EXITDAY"
                fill_price = float(active_stop)
            else:
                reason = "STOPLOSS_MIDWEK"
                fill_price = float(active_stop)
            if debug_log is not None:
                debug_log(
                    f"[GTT-FIRE] {ticker} entry={entry_day.date()} fire={trigger_date.date()} "
                    f"exit_day_reset={ratcheted_on.date() if ratcheted_on else None} "
                    f"orig_stop={original_stop:.2f} final_stop={active_stop:.2f} "
                    f"low={float(lows[idx]):.2f} fill={fill_price:.2f} reason={reason}"
                )
            return fill_price, reason, trigger_date
        return None

