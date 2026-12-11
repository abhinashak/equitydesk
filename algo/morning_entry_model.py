"""
Configurable intraday entry-cutoff -> 3:00 PM direction PyTorch model (Polars + DuckDB).

Run from PROJECT_ROOT:
    python algo/morning_entry_model.py --cutoff-time 11:00 --epochs 500 --batch-size 64
    python algo/morning_entry_model.py --cutoff-time 10:30 --epochs 500 --batch-size 64
    python algo/morning_entry_model.py --evaluate-recent --model-path model/morning_entry_1130.pt

Reads all symbols from pct_candles_15m natively into Polars through
utils.db_utils.get_connection().
Trains one pooled binary classifier predicting whether target-time price
(default 15:00) > cutoff-time price (default 11:00), and saves it to
PROJECT_ROOT/model/morning_entry.pt.

All percentage values are percentage points: 0.50 means +0.50%.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
import polars as pl
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

from utils.db_utils import get_connection


MODEL_DIR = PROJECT_ROOT / "model"
DEFAULT_MODEL_PATH = MODEL_DIR / "morning_entry.pt"
DEFAULT_RECENT_TABLE = "candles_recent_15m"
DEFAULT_PCT_TABLE = "pct_candles_15m"
DEFAULT_CANDLES_TABLE = "candles_15m"
PARITY_TOLERANCE = 1e-3

DEFAULT_START_TIME = "09:30"
DEFAULT_CUTOFF_TIME = "11:00"
DEFAULT_TARGET_TIME = "15:00"
DATE_COLUMN = "Date"

# All standard NSE 15-minute candle timestamps from 09:15 to 15:15 IST.
ALL_15M_BARS = [
    "09:15", "09:30", "09:45",
    "10:00", "10:15", "10:30", "10:45",
    "11:00", "11:15", "11:30", "11:45",
    "12:00", "12:15", "12:30", "12:45",
    "13:00", "13:15", "13:30", "13:45",
    "14:00", "14:15", "14:30", "14:45",
    "15:00", "15:15",
]


def _normalize_hhmm(time_str: str) -> str:
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid time format {time_str!r}; expected 'HH:MM' (e.g. '11:00').")
    hh, mm = int(parts[0]), int(parts[1])
    normalized = f"{hh:02d}:{mm:02d}"
    if normalized not in ALL_15M_BARS:
        raise ValueError(
            f"Unsupported 15-minute bar {normalized!r}. Valid bars: {ALL_15M_BARS}"
        )
    return normalized


def resolve_window_config(
        start_time: str = DEFAULT_START_TIME,
        cutoff_time: str = DEFAULT_CUTOFF_TIME,
        target_time: str = DEFAULT_TARGET_TIME,
) -> dict[str, Any]:
    """Build feature column names, anchor column, and target column from HH:MM bounds."""
    start_bar = _normalize_hhmm(start_time)
    cutoff_bar = _normalize_hhmm(cutoff_time)
    target_bar = _normalize_hhmm(target_time)

    start_idx = ALL_15M_BARS.index(start_bar)
    cutoff_idx = ALL_15M_BARS.index(cutoff_bar)
    target_idx = ALL_15M_BARS.index(target_bar)

    if start_idx > cutoff_idx:
        raise ValueError(
            f"start_time ({start_bar}) cannot be after cutoff_time ({cutoff_bar})."
        )
    if cutoff_idx >= target_idx:
        raise ValueError(
            f"cutoff_time ({cutoff_bar}) must be strictly before target_time ({target_bar})."
        )

    feature_bars = ALL_15M_BARS[start_idx : cutoff_idx + 1]
    slot_tags = [b.replace(":", "_") for b in feature_bars]
    price_columns = [f"p_{s}_pct" for s in slot_tags]
    volume_columns = [f"v_{s}_pct" for s in slot_tags]
    feature_columns = price_columns + volume_columns

    cutoff_tag = cutoff_bar.replace(":", "_")
    target_tag = target_bar.replace(":", "_")
    anchor_price_col = f"p_{cutoff_tag}_pct"
    target_price_col = f"p_{target_tag}_pct"
    target_col = f"p_{target_tag}_gt_{cutoff_tag}"
    required_bars = list(dict.fromkeys(feature_bars + [target_bar]))

    return {
        "start_time": start_bar,
        "cutoff_time": cutoff_bar,
        "target_time": target_bar,
        "feature_bars": feature_bars,
        "slot_tags": slot_tags,
        "price_columns": price_columns,
        "volume_columns": volume_columns,
        "feature_columns": feature_columns,
        "anchor_price_column": anchor_price_col,
        "target_price_column": target_price_col,
        "target_column": target_col,
        "required_bars": required_bars,
    }


class MorningEntryNet(nn.Module):
    """Feed-forward binary classifier: N inputs -> 32 -> 16 -> 1 logit."""

    def __init__(self, input_dim: int):
        super().__init__()
        self.network = nn.Sequential(
            nn.Linear(input_dim, 32),
            nn.ReLU(),
            nn.Linear(32, 16),
            nn.ReLU(),
            nn.Linear(16, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.network(x).squeeze(-1)


def load_all_symbols_data(
        con=None,
        pct_table: str = DEFAULT_PCT_TABLE,
        window_cfg: dict[str, Any] | None = None,
) -> pl.DataFrame:
    """Load complete historical feature rows for every symbol as a Polars DataFrame."""
    cfg = window_cfg or resolve_window_config()
    owns_connection = con is None
    if owns_connection:
        con = get_connection()

    columns = list(
        dict.fromkeys(["ticker", DATE_COLUMN] + cfg["feature_columns"] + [cfg["target_price_column"]])
    )
    select_columns = ", ".join(f'"{c}"' for c in columns)
    sql = f"""
        SELECT {select_columns}
        FROM {pct_table}
        WHERE ticker IS NOT NULL
          AND trim(CAST(ticker AS VARCHAR)) <> ''
        ORDER BY "{DATE_COLUMN}", ticker
    """
    try:
        return con.execute(sql).pl()
    finally:
        if owns_connection:
            con.close()


def _table_exists(con: Any, table_name: str) -> bool:
    row = con.execute(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE lower(table_name) = lower(?)
        LIMIT 1
        """,
        [table_name],
    ).fetchone()
    return row is not None


def _table_columns(con: Any, table_name: str) -> set[str]:
    rows = con.execute(
        """
        SELECT lower(column_name)
        FROM information_schema.columns
        WHERE lower(table_name) = lower(?)
        """,
        [table_name],
    ).fetchall()
    return {r[0] for r in rows}


def load_recent_candles(
        con: Any,
        recent_table: str = DEFAULT_RECENT_TABLE,
        window_cfg: dict[str, Any] | None = None,
) -> pl.DataFrame:
    """
    Load recent 15-minute candle rows (or wide feature rows if a pre-pivoted recent
    view/table is passed) from DuckDB into Polars.
    """
    cfg = window_cfg or resolve_window_config()
    candidates = [recent_table]
    if recent_table != DEFAULT_CANDLES_TABLE and _table_exists(con, DEFAULT_CANDLES_TABLE):
        candidates.append(DEFAULT_CANDLES_TABLE)

    for tbl in candidates:
        if not _table_exists(con, tbl):
            continue
        cols = _table_columns(con, tbl)
        if {"ticker", "datetime", "close", "volume"}.issubset(cols):
            df = con.execute(
                f"""
                SELECT
                    upper(trim(CAST(ticker AS VARCHAR))) AS ticker,
                    CAST(datetime AS TIMESTAMPTZ) AS dt,
                    CAST(close AS DOUBLE) AS close,
                    CAST(volume AS DOUBLE) AS volume
                FROM {tbl}
                WHERE ticker IS NOT NULL
                  AND trim(CAST(ticker AS VARCHAR)) <> ''
                ORDER BY ticker, dt
                """
            ).pl()
            if not df.is_empty():
                return df
        elif {"symbol", "datetime", "close", "volume"}.issubset(cols):
            df = con.execute(
                f"""
                SELECT
                    regexp_replace(upper(trim(CAST(symbol AS VARCHAR))), '^[^:]+:', '') AS ticker,
                    CAST(datetime AS TIMESTAMPTZ) AS dt,
                    CAST(close AS DOUBLE) AS close,
                    CAST(volume AS DOUBLE) AS volume
                FROM {tbl}
                WHERE symbol IS NOT NULL
                  AND trim(CAST(symbol AS VARCHAR)) <> ''
                ORDER BY ticker, dt
                """
            ).pl()
            if not df.is_empty():
                return df

    if _table_exists(con, DEFAULT_PCT_TABLE):
        needed = list(
            dict.fromkeys(["ticker", DATE_COLUMN] + cfg["feature_columns"] + [cfg["target_price_column"]])
        )
        cols_sql = ", ".join(f'"{c}"' for c in needed)
        return con.execute(
            f"""
            SELECT {cols_sql}
            FROM {DEFAULT_PCT_TABLE}
            WHERE ticker IS NOT NULL
              AND trim(CAST(ticker AS VARCHAR)) <> ''
            ORDER BY "{DATE_COLUMN}", ticker
            """
        ).pl()

    return pl.DataFrame()


def build_features_from_candles(
        candles: pl.DataFrame,
        window_cfg: dict[str, Any] | None = None,
) -> pl.DataFrame:
    """
    Build start_time..cutoff_time price/volume percentage features and target_time
    column from raw 15-minute candles (or pass through if already in wide format).
    """
    cfg = window_cfg or resolve_window_config()
    if candles is None or candles.is_empty():
        return pl.DataFrame()

    feature_cols = cfg["feature_columns"]
    anchor_col = cfg["anchor_price_column"]
    target_price_col = cfg["target_price_column"]
    required_bars = cfg["required_bars"]
    slot_tags = cfg["slot_tags"]
    target_tag = cfg["target_time"].replace(":", "_")

    wide_required = set(feature_cols + [anchor_col, target_price_col])
    if wide_required.issubset(set(candles.columns)):
        return candles

    if not {"ticker", "dt", "close", "volume"}.issubset(set(candles.columns)):
        raise ValueError(
            "Expected candle columns ['ticker', 'dt', 'close', 'volume'] or "
            "wide feature columns."
        )

    ist = (
        candles.with_columns(
            pl.col("dt").dt.convert_time_zone("Asia/Kolkata").alias("dt_ist")
        )
        .with_columns(
            pl.col("dt_ist").dt.date().alias(DATE_COLUMN),
            pl.col("dt_ist").dt.strftime("%H:%M").alias("hhmm"),
            pl.col("close").cast(pl.Float64),
            pl.col("volume").cast(pl.Float64),
        )
        .sort(["ticker", "dt_ist"])
    )

    daily_summary = (
        ist.group_by(["ticker", DATE_COLUMN])
        .agg(
            pl.col("close").last().alias("day_close"),
            pl.col("volume").sum().alias("day_volume"),
        )
        .sort(["ticker", DATE_COLUMN])
        .with_columns(
            pl.col("day_close").shift(1).over("ticker").alias("prev_day_close"),
            pl.col("day_volume").shift(1).over("ticker").alias("prev_day_volume"),
        )
        .drop_nulls(["prev_day_close", "prev_day_volume"])
        .filter((pl.col("prev_day_close") > 0) & (pl.col("prev_day_volume") > 0))
    )

    bars_ist = ist.filter(pl.col("hhmm").is_in(required_bars))
    joined = bars_ist.join(
        daily_summary.select(["ticker", DATE_COLUMN, "prev_day_close", "prev_day_volume"]),
        on=["ticker", DATE_COLUMN],
        how="inner",
    ).with_columns(
        ((pl.col("close") - pl.col("prev_day_close")) / pl.col("prev_day_close") * 100.0).alias("p_pct"),
        (pl.col("volume") / (pl.col("prev_day_volume") / 23.0) * 100.0).alias("v_pct"),
        pl.col("hhmm").str.replace(":", "_").alias("slot"),
    )

    p_pivot = joined.pivot(
        values="p_pct",
        index=["ticker", DATE_COLUMN],
        on="slot",
        aggregate_function="last",
    )
    v_pivot = joined.pivot(
        values="v_pct",
        index=["ticker", DATE_COLUMN],
        on="slot",
        aggregate_function="last",
    )

    all_p_tags = list(dict.fromkeys(slot_tags + [target_tag]))
    p_rename = {s: f"p_{s}_pct" for s in all_p_tags if s in p_pivot.columns}
    v_rename = {s: f"v_{s}_pct" for s in slot_tags if s in v_pivot.columns}

    p_df = p_pivot.rename(p_rename)
    v_df = v_pivot.rename(v_rename).select(["ticker", DATE_COLUMN] + list(v_rename.values()))
    out = p_df.join(v_df, on=["ticker", DATE_COLUMN], how="inner")

    expected_cols = list(dict.fromkeys(feature_cols + [anchor_col, target_price_col]))
    if not set(expected_cols).issubset(set(out.columns)):
        return pl.DataFrame()

    return out.drop_nulls(subset=expected_cols).sort([DATE_COLUMN, "ticker"])


def _prepare_data(
        df: pl.DataFrame,
        window_cfg: dict[str, Any] | None = None,
) -> tuple[pl.DataFrame, tuple[np.ndarray, np.ndarray]]:
    cfg = window_cfg or resolve_window_config()
    feature_cols = cfg["feature_columns"]
    anchor_col = cfg["anchor_price_column"]
    target_price_col = cfg["target_price_column"]
    target_col = cfg["target_column"]

    needed_raw = list(dict.fromkeys(feature_cols + [anchor_col, target_price_col]))
    missing = [c for c in needed_raw if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")

    exprs: list[pl.Expr] = []
    if DATE_COLUMN in df.columns:
        parsed_date = (
            pl.col(DATE_COLUMN).cast(pl.Utf8).str.strptime(pl.Datetime, strict=False)
            if df.schema.get(DATE_COLUMN) in (pl.String, pl.Utf8)
            else pl.col(DATE_COLUMN).cast(pl.Datetime, strict=False)
        )
        exprs.append(parsed_date.alias(DATE_COLUMN))

    for col in needed_raw:
        exprs.append(pl.col(col).cast(pl.Float64, strict=False).alias(col))

    if "ticker" in df.columns:
        exprs.append(
            pl.col("ticker").cast(pl.Utf8).str.strip_chars().str.to_uppercase().alias("ticker")
        )

    work = df.with_columns(exprs)

    if DATE_COLUMN in work.columns:
        if work[DATE_COLUMN].null_count() > 0:
            raise ValueError("Invalid or missing Date values found.")
        work = work.sort(DATE_COLUMN, maintain_order=True)

    work = (
        work.drop_nulls(subset=needed_raw)
        .filter(
            pl.all_horizontal(
                [pl.col(c).is_finite() for c in needed_raw]
            )
        )
        .with_columns(
            (pl.col(target_price_col) > pl.col(anchor_col)).alias(target_col)
        )
    )

    if work.height < 30:
        raise ValueError(
            f"Only {work.height} complete dates available. "
            "At least 30 are required; more historical dates are strongly preferred."
        )

    X = work.select(feature_cols).to_numpy().astype(np.float32)
    y = work[target_col].cast(pl.Float32).to_numpy()
    if not np.isfinite(X).all() or not np.isfinite(y).all():
        raise ValueError("Non-finite values found in training data.")

    return work, (X, y)


def _fit_scalers(X_train: np.ndarray):
    x_mean = X_train.mean(axis=0)
    x_std = X_train.std(axis=0)
    x_std[x_std < 1e-8] = 1.0
    return x_mean, x_std


def _scale_x(X: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    return ((X - mean) / std).astype(np.float32)


def _roc_auc(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    pos = y_prob[y_true >= 0.5]
    neg = y_prob[y_true < 0.5]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    greater = np.sum(pos[:, None] > neg[None, :])
    equal = np.sum(pos[:, None] == neg[None, :])
    return float((greater + 0.5 * equal) / (len(pos) * len(neg)))


def _metrics(y_true: np.ndarray, y_logits: np.ndarray, threshold: float = 0.5) -> dict[str, float]:
    y_prob = 1.0 / (1.0 + np.exp(-np.clip(y_logits, -40.0, 40.0)))
    y_pred_bool = y_prob >= threshold
    y_true_bool = y_true >= 0.5

    accuracy = float(np.mean(y_pred_bool == y_true_bool) * 100.0)
    true_rate = float(np.mean(y_true_bool) * 100.0)
    pred_true_rate = float(np.mean(y_pred_bool) * 100.0)
    roc_auc = _roc_auc(y_true, y_prob)

    return {
        "accuracy_pct": accuracy,
        "roc_auc": roc_auc,
        "actual_true_pct": true_rate,
        "predicted_true_pct": pred_true_rate,
    }


def _print_metric_block(label: str, metrics: dict[str, float]) -> None:
    print(f"\n{label}:")
    print(f"  Accuracy:            {metrics['accuracy_pct']:.2f}%")
    if np.isfinite(metrics["roc_auc"]):
        print(f"  ROC-AUC:             {metrics['roc_auc']:.4f}")
    else:
        print("  ROC-AUC:             N/A (single class present)")
    print(f"  Actual True rate:    {metrics['actual_true_pct']:.2f}%")
    print(f"  Predicted True rate: {metrics['predicted_true_pct']:.2f}%")


def _fit_network_loop(
        model: nn.Module,
        loader: DataLoader,
        *,
        epochs: int,
        learning_rate: float,
        stage: str,
        log_every: int = 50,
) -> None:
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=learning_rate, weight_decay=1e-4
    )
    loss_fn = nn.BCEWithLogitsLoss()
    width = len(str(epochs))
    dataset_size = len(loader.dataset)

    for epoch in range(1, epochs + 1):
        model.train()
        running_loss = 0.0
        for bx, by in loader:
            optimizer.zero_grad()
            logits = model(bx)
            loss = loss_fn(logits, by)
            loss.backward()
            optimizer.step()
            running_loss += float(loss.item()) * len(bx)

        if epoch == 1 or epoch % log_every == 0 or epoch == epochs:
            avg_loss = running_loss / max(1, dataset_size)
            print(
                f"[{stage}] Epoch {epoch:>{width}}/{epochs} - bce_loss: {avg_loss:.6f}",
                flush=True,
            )


def train_model(
        df: pl.DataFrame,
        *,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        ticker: str | None = None,
        start_time: str = DEFAULT_START_TIME,
        cutoff_time: str = DEFAULT_CUTOFF_TIME,
        target_time: str = DEFAULT_TARGET_TIME,
        test_fraction: float = 0.20,
        epochs: int = 500,
        batch_size: int = 32,
        learning_rate: float = 0.001,
        seed: int = 42,
) -> dict[str, Any]:
    """
    Chronologically evaluate on the latest holdout dates, then refit on all
    available dates and save a .pt checkpoint for inference.
    """
    if not 0.05 <= test_fraction <= 0.40:
        raise ValueError("test_fraction must be between 0.05 and 0.40.")

    cfg = resolve_window_config(
        start_time=start_time,
        cutoff_time=cutoff_time,
        target_time=target_time,
    )
    feature_cols = cfg["feature_columns"]
    anchor_col = cfg["anchor_price_column"]
    target_price_col = cfg["target_price_column"]
    target_col = cfg["target_column"]

    work, (X, y) = _prepare_data(df, window_cfg=cfg)

    if DATE_COLUMN in work.columns:
        unique_dates = work[DATE_COLUMN].unique().sort()
        date_split = int(len(unique_dates) * (1.0 - test_fraction))
        if date_split < 1 or len(unique_dates) - date_split < 1:
            raise ValueError("Not enough distinct dates for a chronological holdout.")
        validation_start = unique_dates[date_split]
        train_mask = (
            work.select((pl.col(DATE_COLUMN) < validation_start).alias("is_train"))
            ["is_train"]
            .to_numpy()
        )
        test_mask = ~train_mask
    else:
        split_row = int(len(X) * (1.0 - test_fraction))
        train_mask = np.arange(len(X)) < split_row
        test_mask = ~train_mask

    X_train, y_train = X[train_mask], y[train_mask]
    X_test, y_test = X[test_mask], y[test_mask]
    if len(X_train) < 20 or len(X_test) < 5:
        raise ValueError(
            f"Not enough rows for a meaningful chronological holdout "
            f"(train={len(X_train)}, validation={len(X_test)})."
        )

    log_every = max(1, epochs // 10)

    x_mean, x_std = _fit_scalers(X_train)
    X_train_scaled = _scale_x(X_train, x_mean, x_std)
    X_test_scaled = _scale_x(X_test, x_mean, x_std)

    torch.manual_seed(seed)
    np.random.seed(seed)
    eval_model = MorningEntryNet(input_dim=len(feature_cols))
    train_ds = TensorDataset(
        torch.from_numpy(X_train_scaled),
        torch.from_numpy(y_train),
    )
    train_loader = DataLoader(
        train_ds,
        batch_size=min(batch_size, len(train_ds)),
        shuffle=True,
    )
    print(
        f"\nTraining validation model ({cfg['start_time']}..{cfg['cutoff_time']} -> {cfg['target_time']})...",
        flush=True,
    )
    _fit_network_loop(
        eval_model,
        train_loader,
        epochs=epochs,
        learning_rate=learning_rate,
        stage="val-split",
        log_every=log_every,
    )

    eval_model.eval()
    with torch.no_grad():
        train_logits = eval_model(torch.from_numpy(X_train_scaled)).numpy()
        test_logits = eval_model(torch.from_numpy(X_test_scaled)).numpy()

    train_metrics = _metrics(y_train, train_logits)
    validation_metrics = _metrics(y_test, test_logits)

    all_x_mean, all_x_std = _fit_scalers(X)
    X_all_scaled = _scale_x(X, all_x_mean, all_x_std)

    torch.manual_seed(seed)
    np.random.seed(seed)
    final_model = MorningEntryNet(input_dim=len(feature_cols))
    all_ds = TensorDataset(
        torch.from_numpy(X_all_scaled),
        torch.from_numpy(y),
    )
    all_loader = DataLoader(
        all_ds,
        batch_size=min(batch_size, len(all_ds)),
        shuffle=True,
    )
    print("\nFitting final model on all available data...", flush=True)
    _fit_network_loop(
        final_model,
        all_loader,
        epochs=epochs,
        learning_rate=learning_rate,
        stage="full-fit",
        log_every=log_every,
    )

    symbols = (
        work["ticker"].unique().sort().to_list()
        if "ticker" in work.columns
        else []
    )

    checkpoint = {
        "model_state_dict": final_model.state_dict(),
        "ticker": None,
        "training_symbols": symbols,
        "start_time": cfg["start_time"],
        "cutoff_time": cfg["cutoff_time"],
        "target_time": cfg["target_time"],
        "feature_columns": feature_cols,
        "anchor_price_column": anchor_col,
        "target_price_column": target_price_col,
        "target_column": target_col,
        "target_rule": f"{target_price_col} > {anchor_col}",
        "x_mean": all_x_mean.tolist(),
        "x_std": all_x_std.tolist(),
        "architecture": [len(feature_cols), 32, 16, 1],
        "epochs": epochs,
        "training_rows": len(X),
        "train_date_start": str(work[DATE_COLUMN].min()) if DATE_COLUMN in work.columns else None,
        "train_date_end": str(work[DATE_COLUMN].max()) if DATE_COLUMN in work.columns else None,
        "model_version": 4,
    }

    path = Path(model_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(checkpoint, path)

    test_df = work.filter(pl.Series(test_mask))
    result = {
        "ticker": "ALL_SYMBOLS" if "ticker" in work.columns else (ticker.upper() if ticker else None),
        "symbol_count": int(work["ticker"].n_unique()) if "ticker" in work.columns else 0,
        "symbols": symbols,
        "start_time": cfg["start_time"],
        "cutoff_time": cfg["cutoff_time"],
        "target_time": cfg["target_time"],
        "feature_columns": feature_cols,
        "model_path": str(path),
        "total_rows": len(X),
        "training_rows": len(X_train),
        "validation_rows": len(X_test),
        "training": train_metrics,
        "validation": validation_metrics,
        "validation_date_start": str(test_df[DATE_COLUMN].min())
        if DATE_COLUMN in work.columns else None,
        "validation_date_end": str(test_df[DATE_COLUMN].max())
        if DATE_COLUMN in work.columns else None,
    }

    print(f"\n=== {result['ticker'] or 'MODEL'} training report ===")
    print(
        f"Window: {cfg['start_time']}..{cfg['cutoff_time']} ({len(feature_cols)} features) "
        f"-> target: {target_price_col} > {anchor_col}"
    )
    if "ticker" in work.columns:
        print(f"Symbols: {result['symbol_count']}")
    print(f"Rows: {len(X)} | Train: {len(X_train)} | Holdout: {len(X_test)}")
    _print_metric_block(
        f"Training-set metrics (target: {target_price_col} > {anchor_col})",
        train_metrics,
    )
    _print_metric_block(
        "Chronological holdout metrics (more important)",
        validation_metrics,
    )
    if result["validation_date_start"] is not None:
        print(
            f"  Holdout dates:       {result['validation_date_start']} "
            f"to {result['validation_date_end']}"
        )
    print(f"\nSaved PyTorch model: {path}")

    return result


def train_all_symbols(
        *,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        pct_table: str = DEFAULT_PCT_TABLE,
        start_time: str = DEFAULT_START_TIME,
        cutoff_time: str = DEFAULT_CUTOFF_TIME,
        target_time: str = DEFAULT_TARGET_TIME,
        con=None,
        **training_options,
) -> dict[str, Any]:
    """Load every symbol from DuckDB into Polars and train one shared model."""
    cfg = resolve_window_config(
        start_time=start_time,
        cutoff_time=cutoff_time,
        target_time=target_time,
    )
    df = load_all_symbols_data(con=con, pct_table=pct_table, window_cfg=cfg)
    if df.is_empty():
        raise ValueError(f"No historical rows found in {pct_table}.")
    return train_model(
        df,
        model_path=model_path,
        ticker=None,
        start_time=cfg["start_time"],
        cutoff_time=cfg["cutoff_time"],
        target_time=cfg["target_time"],
        **training_options,
    )


def train_ticker(
        ticker: str,
        *,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        pct_table: str = DEFAULT_PCT_TABLE,
        start_time: str = DEFAULT_START_TIME,
        cutoff_time: str = DEFAULT_CUTOFF_TIME,
        target_time: str = DEFAULT_TARGET_TIME,
        **training_options,
) -> dict[str, Any]:
    """Compatibility helper for training a single-symbol model."""
    if not ticker or not ticker.strip():
        raise ValueError("ticker must be a non-empty symbol")
    cfg = resolve_window_config(
        start_time=start_time,
        cutoff_time=cutoff_time,
        target_time=target_time,
    )
    con = get_connection()
    try:
        columns = list(
            dict.fromkeys([DATE_COLUMN] + cfg["feature_columns"] + [cfg["target_price_column"]])
        )
        select_columns = ", ".join(f'"{c}"' for c in columns)
        df = con.execute(
            f'SELECT {select_columns} FROM {pct_table} '
            f'WHERE ticker = ? ORDER BY "{DATE_COLUMN}"',
            [ticker.strip().upper()],
        ).pl()
    finally:
        con.close()
    if df.is_empty():
        raise ValueError(f"No rows found in {pct_table} for ticker {ticker!r}")
    return train_model(
        df,
        model_path=model_path,
        ticker=ticker,
        start_time=cfg["start_time"],
        cutoff_time=cfg["cutoff_time"],
        target_time=cfg["target_time"],
        **training_options,
    )


def _load_checkpoint(model_path: str | Path, ticker: str | None = None):
    try:
        checkpoint = torch.load(model_path, map_location="cpu", weights_only=True)
    except TypeError:
        checkpoint = torch.load(model_path, map_location="cpu")

    version = checkpoint.get("model_version")
    if version == 3:
        checkpoint.setdefault("start_time", "09:30")
        checkpoint.setdefault("cutoff_time", "11:00")
        checkpoint.setdefault("target_time", "15:00")
        if "feature_columns" not in checkpoint:
            cfg = resolve_window_config("09:30", "11:00", "15:00")
            checkpoint["feature_columns"] = cfg["feature_columns"]
            checkpoint["anchor_price_column"] = cfg["anchor_price_column"]
            checkpoint["target_price_column"] = cfg["target_price_column"]
            checkpoint["target_column"] = cfg["target_column"]
    elif version != 4:
        raise ValueError(
            f"Unsupported model checkpoint version {version!r} (expected version 4; retrain model)."
        )

    saved_ticker = checkpoint.get("ticker")
    if ticker and saved_ticker and ticker.upper() != saved_ticker:
        raise ValueError(
            f"Model was trained for {saved_ticker}, not {ticker.upper()}."
        )

    feature_cols = checkpoint["feature_columns"]
    model = MorningEntryNet(input_dim=len(feature_cols))
    model.load_state_dict(checkpoint["model_state_dict"])
    model.eval()
    return checkpoint, model

def _parity_check(
        built: pl.DataFrame,
        con: Any,
        pct_table: str,
        window_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Compare rebuilt features and target against pct_table."""
    if "ticker" not in built.columns or DATE_COLUMN not in built.columns:
        return {"status": "unverified", "reason": "missing ticker or Date in built features"}
    if not _table_exists(con, pct_table):
        return {"status": "unverified", "reason": f"{pct_table} not found in DuckDB"}

    ref_cols = set(_table_columns(con, pct_table))
    wanted = list(
        dict.fromkeys(
            window_cfg["feature_columns"]
            + [window_cfg["anchor_price_column"], window_cfg["target_price_column"]]
        )
    )
    check_cols = [c for c in wanted if c in ref_cols and c in built.columns]
    if not check_cols:
        return {"status": "unverified", "reason": f"no overlapping columns in {pct_table}"}

    cols_sql = ", ".join(f'"{c}"' for c in check_cols)
    ref_df = con.execute(
        f'SELECT upper(trim(CAST(ticker AS VARCHAR))) AS ticker, "{DATE_COLUMN}", {cols_sql} '
        f'FROM {pct_table}'
    ).pl()
    if ref_df.is_empty():
        return {"status": "unverified", "reason": f"{pct_table} is empty"}

    ref_df = ref_df.with_columns(
        pl.col(DATE_COLUMN).cast(pl.Datetime, strict=False).alias(DATE_COLUMN)
    )
    built_dt = built.with_columns(
        pl.col(DATE_COLUMN).cast(pl.Datetime, strict=False).alias(DATE_COLUMN)
    )
    joined = built_dt.join(ref_df, on=["ticker", DATE_COLUMN], how="inner", suffix="_ref")
    if joined.is_empty():
        return {"status": "unverified", "reason": f"no overlapping ticker-dates in {pct_table}"}

    mean_abs_diff: dict[str, float] = {}
    for col in check_cols:
        diff_series = (joined[col].cast(pl.Float64) - joined[f"{col}_ref"].cast(pl.Float64)).abs()
        mean_abs_diff[col] = float(diff_series.mean())

    worst = max(mean_abs_diff.values()) if mean_abs_diff else 0.0
    status = "ok" if worst <= PARITY_TOLERANCE else "mismatch"
    return {
        "status": status,
        "matched_rows": joined.height,
        "mean_abs_diff": mean_abs_diff,
        "worst": worst,
    }


def evaluate_recent(
        *,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        recent_table: str = DEFAULT_RECENT_TABLE,
        pct_table: str = DEFAULT_PCT_TABLE,
        threshold: float = 0.5,
        con=None,
        force: bool = False,
        verbose_rows: int = 20,
) -> dict[str, Any]:
    """
    Score the saved binary model on recent real candles using the exact start_time,
    cutoff_time, and target_time stored in the model checkpoint.
    """
    checkpoint, model = _load_checkpoint(model_path)
    cfg = resolve_window_config(
        start_time=checkpoint.get("start_time", DEFAULT_START_TIME),
        cutoff_time=checkpoint.get("cutoff_time", DEFAULT_CUTOFF_TIME),
        target_time=checkpoint.get("target_time", DEFAULT_TARGET_TIME),
    )
    anchor_col = cfg["anchor_price_column"]
    target_price_col = cfg["target_price_column"]
    target_col = cfg["target_column"]

    owns_connection = con is None
    if owns_connection:
        con = get_connection()
    try:
        candles = load_recent_candles(con, recent_table, window_cfg=cfg)
        if candles is None or candles.is_empty():
            raise ValueError(f"No rows in {recent_table}.")
        built = build_features_from_candles(candles, window_cfg=cfg)
        if built is None or built.is_empty():
            raise ValueError(
                "No ticker/day in the recent data has all of the required bars "
                f"{cfg['required_bars']}. The {cfg['target_time']} bar must exist to measure accuracy."
            )
        parity = _parity_check(built, con, pct_table, window_cfg=cfg)
    finally:
        if owns_connection:
            con.close()

    prepared_df, (X, y) = _prepare_data(built, window_cfg=cfg)

    print(
        f"\n=== Recent-data evaluation ({cfg['start_time']}..{cfg['cutoff_time']} "
        f"-> {target_price_col} > {anchor_col}) ==="
    )
    date_summary = ""
    if DATE_COLUMN in prepared_df.columns:
        min_dt = str(prepared_df[DATE_COLUMN].min())
        max_dt = str(prepared_df[DATE_COLUMN].max())
        date_summary = f" | dates: {min_dt} to {max_dt}"
    ticker_summary = (
        f" | tickers: {prepared_df['ticker'].n_unique()}"
        if "ticker" in prepared_df.columns
        else ""
    )
    print(f"Scorable ticker-days: {prepared_df.height}{ticker_summary}{date_summary}")
    if checkpoint.get("train_date_end"):
        print(f"Model trained on dates up to: {checkpoint['train_date_end']}")

    print("\nFeature parity vs", pct_table, "->", parity.get("status", "unverified"))
    if parity.get("status") in ("ok", "mismatch") and isinstance(parity.get("mean_abs_diff"), dict):
        for col, d in parity["mean_abs_diff"].items():
            print(f"  {col:<14} mean |diff| = {d:.4f}")
    if parity.get("status") == "mismatch" and not force:
        worst = float(parity.get("worst", float("inf")))
        raise ValueError(
            f"Features rebuilt from candles do NOT match {pct_table} "
            f"(worst mean diff {worst:.4f} > {PARITY_TOLERANCE}). "
            "Fix build_features_from_candles() so it matches the training "
            "pipeline, or rerun with --force to evaluate anyway."
        )
    if parity.get("status") != "ok":
        print("  WARNING: feature definitions are unverified; treat results as indicative only.")

    mean = np.asarray(checkpoint["x_mean"], dtype=np.float32)
    std = np.asarray(checkpoint["x_std"], dtype=np.float32)
    with torch.no_grad():
        logits = model(torch.from_numpy(_scale_x(X, mean, std))).numpy()

    probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -40.0, 40.0)))
    pred_bool = probs >= threshold
    actual_bool = y >= 0.5

    model_metrics = _metrics(y, logits, threshold=threshold)
    always_false_metrics = {
        "accuracy_pct": float(np.mean(~actual_bool) * 100.0),
        "roc_auc": float("nan"),
        "actual_true_pct": float(np.mean(actual_bool) * 100.0),
        "predicted_true_pct": 0.0,
    }
    anchor_positive_logits = np.where(
        prepared_df[anchor_col].to_numpy() > 0.0, 10.0, -10.0
    ).astype(np.float32)
    anchor_pos_metrics = _metrics(y, anchor_positive_logits, threshold=0.5)

    z = np.abs((X - mean) / std)
    out_of_range_pct = float((z > 5).any(axis=1).mean() * 100.0)

    print(f"\nRows scored: {len(y)}")
    if len(y) < 100:
        print("  NOTE: fewer than 100 samples - accuracy numbers are very noisy.")
    print(f"Inputs > 5 std from training distribution: {out_of_range_pct:.1f}% of rows")
    _print_metric_block(
        f"Model ({target_price_col} > {anchor_col})",
        model_metrics,
    )
    _print_metric_block("Baseline: always False", always_false_metrics)
    _print_metric_block(f"Baseline: {anchor_col} > 0", anchor_pos_metrics)

    detail_cols = [c for c in ("ticker", DATE_COLUMN) if c in prepared_df.columns]
    detail = prepared_df.select(detail_cols).with_columns(
        pl.col(anchor_col).alias(anchor_col),
        pl.col(target_price_col).alias(target_price_col),
        pl.Series(f"actual_{target_col}", actual_bool),
        pl.Series(f"prob_{target_col}", probs.astype(np.float64)),
        pl.Series(f"pred_{target_col}", pred_bool),
        pl.Series("correct", pred_bool == actual_bool),
    )
    print(f"\nSample predictions (first {verbose_rows}):")
    with pl.Config(tbl_rows=verbose_rows, tbl_cols=12, float_precision=3):
        print(detail.head(verbose_rows))

    return {
        "rows": len(y),
        "start_time": cfg["start_time"],
        "cutoff_time": cfg["cutoff_time"],
        "target_time": cfg["target_time"],
        "parity": parity,
        "model": model_metrics,
        "baselines": {
            "always_false": always_false_metrics,
            "anchor_positive": anchor_pos_metrics,
        },
        "out_of_range_pct": out_of_range_pct,
        "detail": detail,
    }


def predict_price(
        features: dict[str, float] | None = None,
        *,
        threshold: float = 0.5,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        ticker: str | None = None,
        **kwargs: float,
) -> dict[str, Any]:
    """
    Inference API for one date. Pass a dict of feature_name -> value or keyword
    arguments matching checkpoint['feature_columns'] (e.g. p_09_30_pct=..., v_11_00_pct=...).
    """
    checkpoint, model = _load_checkpoint(model_path, ticker=ticker)
    feature_cols: list[str] = checkpoint["feature_columns"]
    target_col: str = checkpoint["target_column"]

    provided: dict[str, float] = {}
    if features:
        provided.update(features)
    provided.update(kwargs)

    missing = [c for c in feature_cols if c not in provided]
    if missing:
        raise ValueError(f"Missing required feature inputs for checkpoint: {missing}")

    values = np.array([[float(provided[c]) for c in feature_cols]], dtype=np.float32)
    if not np.isfinite(values).all():
        raise ValueError("All input feature values must be finite numbers.")

    mean = np.asarray(checkpoint["x_mean"], dtype=np.float32)
    std = np.asarray(checkpoint["x_std"], dtype=np.float32)
    scaled = (values - mean) / std

    with torch.no_grad():
        logit = float(model(torch.from_numpy(scaled)).item())

    prob = float(1.0 / (1.0 + np.exp(-np.clip(logit, -40.0, 40.0))))
    return {
        target_col: bool(prob >= threshold),
        f"{target_col}_prob": prob,
        "start_time": checkpoint.get("start_time"),
        "cutoff_time": checkpoint.get("cutoff_time"),
        "target_time": checkpoint.get("target_time"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train or evaluate configurable morning-cutoff -> 3:00 PM classifier using DuckDB + Polars."
    )
    parser.add_argument(
        "--start-time",
        default=DEFAULT_START_TIME,
        help="First 15-min bar to include in features, HH:MM (default: 09:30).",
    )
    parser.add_argument(
        "--cutoff-time",
        default=DEFAULT_CUTOFF_TIME,
        help="Last 15-min bar / entry anchor time to train up to, HH:MM (default: 11:00).",
    )
    parser.add_argument(
        "--target-time",
        default=DEFAULT_TARGET_TIME,
        help="Target 15-min bar to compare against cutoff-time, HH:MM (default: 15:00).",
    )
    parser.add_argument("--epochs", type=int, default=500)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--learning-rate", type=float, default=0.001)
    parser.add_argument("--test-fraction", type=float, default=0.20)
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--model-path", default=str(DEFAULT_MODEL_PATH))
    parser.add_argument("--pct-table", default=DEFAULT_PCT_TABLE)
    parser.add_argument(
        "--evaluate-recent",
        action="store_true",
        help="Evaluate saved model on recent candles instead of training.",
    )
    parser.add_argument("--recent-table", default=DEFAULT_RECENT_TABLE)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Evaluate recent data even if feature parity check reports a mismatch.",
    )
    parser.add_argument("--verbose-rows", type=int, default=20)
    args = parser.parse_args()

    if args.evaluate_recent:
        evaluate_recent(
            model_path=args.model_path,
            recent_table=args.recent_table,
            pct_table=args.pct_table,
            threshold=args.threshold,
            force=args.force,
            verbose_rows=args.verbose_rows,
        )
        return

    train_all_symbols(
        model_path=args.model_path,
        pct_table=args.pct_table,
        start_time=args.start_time,
        cutoff_time=args.cutoff_time,
        target_time=args.target_time,
        epochs=args.epochs,
        batch_size=args.batch_size,
        learning_rate=args.learning_rate,
        test_fraction=args.test_fraction,
    )


if __name__ == "__main__":
    main()