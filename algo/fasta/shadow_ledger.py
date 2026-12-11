"""Shadow-mode bookkeeping for the FASTA back-test simulation."""
from __future__ import annotations

from collections import defaultdict


class ShadowLedger:
    """Dated ledger of everything that is in shadow mode.

    Two kinds of subject can be in shadow:
      * ticker   - stopped out; stays parked until it posts a positive week.
      * strategy - portfolio halted; resumes once its shadow (would-be) PnLs for a week average > 0.

    Nothing is ever cleared. Every shadow period is a record with the date it started and the
    date it ended (None while still open), and a halted strategy's shadow PnLs are stored per
    week so the resume test reads only the week it is asked about.
    """

    TICKER = "ticker"
    STRATEGY = "strategy"

    def __init__(self, ticker_shadow: bool = True):
        # ticker_shadow=False switches ticker shadow off: no ticker is ever parked, skipped or
        # excluded from picks. Strategy halt/resume bookkeeping is not affected.
        self.ticker_shadow = bool(ticker_shadow)
        self._records: list = []     # every shadow period, oldest first
        self._open: dict = {}        # (kind, key) -> the record that is still open
        self._strategy_pnls = defaultdict(lambda: defaultdict(list))  # key -> week -> [pnl_pct]

    # ---- generic ----
    def _start(self, kind, key, on) -> None:
        if (kind, key) in self._open:      # already shadowed: keep the original start date
            return
        rec = {"kind": kind, "key": key, "shadowed_on": on, "cleared_on": None}
        self._records.append(rec)
        self._open[(kind, key)] = rec

    def _end(self, kind, key, on) -> None:
        rec = self._open.pop((kind, key), None)
        if rec is not None:
            rec["cleared_on"] = on

    @property
    def records(self) -> list:
        """Copy of all shadow periods: dicts with kind, key, shadowed_on, cleared_on."""
        return [dict(r) for r in self._records]

    # ---- ticker shadow ----
    def __contains__(self, ticker) -> bool:
        """True while the ticker is currently in shadow."""
        return (self.TICKER, ticker) in self._open

    def park(self, ticker, on) -> None:
        """Put a stopped-out ticker into shadow as of date `on` (no-op when ticker shadow is off)."""
        if self.ticker_shadow:
            self._start(self.TICKER, ticker, on)

    def release(self, ticker, on) -> None:
        self._end(self.TICKER, ticker, on)

    def skip_ticker(self, ticker, was_in_shadow: bool, pnl_pct: float, on) -> bool:
        """Handle a ticker that was in shadow when the week began; True means skip its trades.

        A shadowed ticker is never traded in the week it is evaluated, whatever that week's result:
        deciding on this week's PnL would use information not known when the week's picks are made.
        A positive week only releases it (cleared on `on`), so it is tradable from the NEXT week -
        exactly what the picks generator sees. Tickers not in shadow at the start of the week are
        never skipped.
        """
        if not was_in_shadow:
            return False
        if pnl_pct > 0.0:
            self.release(ticker, on)
        return True

    # ---- strategy shadow ----
    def halt(self, strategy_key, on) -> None:
        self._start(self.STRATEGY, strategy_key, on)

    def resume(self, strategy_key, on) -> None:
        self._end(self.STRATEGY, strategy_key, on)

    def record_halted(self, strategy_key, week, pnl_pct: float) -> None:
        """Store the would-be PnL a halted strategy missed for `week`."""
        self._strategy_pnls[strategy_key][week].append(pnl_pct)

    def should_resume(self, strategy_key, week) -> bool:
        pnls = self._strategy_pnls.get(strategy_key, {}).get(week)
        return bool(pnls) and sum(pnls) / len(pnls) > 0.0