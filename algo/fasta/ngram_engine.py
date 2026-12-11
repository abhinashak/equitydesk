"""N-gram prediction and the two N-gram strategies (trend shift OFF / ON). Non-UI.

Input is the cleansed weekly dataframe from `fasta_sql.load_market_data`; the engine keeps each
ticker's L/P bucket history and asks the strategies for buy signals using only weeks strictly
before the week being decided (no look-ahead).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from algo.fasta.fasta_parameters import Params


# ==========================================
# N-GRAM PREDICTION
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
# ENGINE (owns the strategies, fed by the cleansed dataframe)
# ==========================================
class NGramEngine:
    """Maintains the N-gram strategies over the cleansed market dataframe.

    `df` needs columns: ticker, w_date, bucket_char (avg_volume is used when present).
    `strategy_keys` defaults to `p.strategies`, else both N-gram strategies.
    """
    DEFAULT_KEYS = ("trend_shift_off", "trend_shift_on")
    REQUIRED_COLUMNS = ("ticker", "w_date", "bucket_char")

    def __init__(self, df: pd.DataFrame, p: "Params", strategy_keys=None):
        missing = [c for c in self.REQUIRED_COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(f"NGramEngine needs columns {missing} in the market dataframe.")
        self.p = p
        keys = strategy_keys or getattr(p, "strategies", None) or self.DEFAULT_KEYS
        self.strategies = resolve_strategies(keys)

        work = df.copy()
        work["w_date"] = pd.to_datetime(work["w_date"]).dt.normalize()
        if "avg_volume" not in work.columns:
            work["avg_volume"] = np.nan
        self._by_ticker: dict = {}
        for ticker, grp in work.groupby("ticker"):
            grp = grp.sort_values("w_date")
            self._by_ticker[ticker] = (
                grp["w_date"].values.astype("datetime64[ns]"),
                grp["bucket_char"].to_numpy(),
                grp["avg_volume"].to_numpy(dtype=float),
            )

    @property
    def tickers(self) -> list:
        return list(self._by_ticker)

    def history(self, ticker, before) -> np.ndarray:
        """Bucket chars of `ticker`'s weeks strictly before `before`, oldest first."""
        dates, chars, _ = self._by_ticker[ticker]
        return chars[dates < pd.Timestamp(before).normalize().to_datetime64()]

    def visit(self, ticker, week, volume: float = np.nan) -> dict:
        """{strategy key: Signal} for `ticker` in `week`, from completed prior weeks only."""
        ctx = TickerWeek(ticker, pd.Timestamp(week).normalize(), self.history(ticker, week), volume)
        return {s.key: s.visit(ctx, self.p) for s in self.strategies}

    def signals(self, week) -> pd.DataFrame:
        """Signals of every strategy for every ticker with at least `p.min_history` prior weeks."""
        week = pd.Timestamp(week).normalize()
        rows = []
        for ticker in self._by_ticker:
            if len(self.history(ticker, week)) < self.p.min_history:
                continue
            for key, sig in self.visit(ticker, week).items():
                rows.append({"ticker": ticker, "week": week, "strategy": key,
                             "buy": sig.buy, "confidence": sig.confidence})
        return pd.DataFrame(rows, columns=["ticker", "week", "strategy", "buy", "confidence"])