"""
Streamlit page: Morning buy timing (manual prices).

1. Paste tickers with the quantity you intend to buy (one per line).
2. Punch in the prices in the form (previous close, open, 09:30 and 09:33 prices; optionally the 09:15-09:33
   high/low and the current price).
3. "Get suggestions" trains the morning entry model on just those tickers (only when needed) and sorts them into
   BUY_NOW / STAGGER / WAIT_FOR_DIPBUY / SKIP_FORDAY.

Sector context is switched off for now. Place in ui/pages/buy_timing_ui.py and call `render()` from your router.
"""

from __future__ import annotations

import hashlib
import math
import re
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from algo.morning_entry_model import (
    DEFAULT_MODEL_PATH,
    DEFAULT_NIFTY_3M,
    DEFAULT_TRADES_CSV,
    SECTIONS,
    bare_symbol,
    load_model,
    suggest_action,
    train_model,
)
from ui.components.table_widget import table_widget

SS = "bt_"  # session_state prefix
NAN = float("nan")

PRICE_COLS = ["prev_close", "day_open", "px_0930", "px_0933", "or_high", "or_low", "ltp_now"]
REQUIRED = ["prev_close", "day_open", "px_0930", "px_0933"]
SECTION_INFO = {
    "BUY_NOW": ("Buy the full quantity now.", "🟢"),
    "STAGGER": ("Buy the first part now; add the rest only on strength above the early high.", "🟡"),
    "WAIT_FOR_DIPBUY": ("Do not buy yet. Buy when price recovers up to the dip trigger.", "🔵"),
    "SKIP_FORDAY": ("No entry today.", "⚪"),
}
_ORDER_RE = re.compile(r"^\s*([A-Za-z0-9&_.\-]+)\s*[\s,:=]\s*([+\-]?\d+)\s*$")


# --------------------------------------------------------------------------- helpers
def _parse_orders(text: str) -> tuple[dict[str, int], list[str]]:
    """'TITAN\\t+6' lines -> ({'TITAN': 6}, warnings). Repeated tickers are summed."""
    orders: dict[str, int] = {}
    warns: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _ORDER_RE.match(line)
        if not m:
            warns.append(f"Could not read “{line.strip()}” (expected: TICKER  +QTY).")
            continue
        sym, qty = bare_symbol(m.group(1)), int(m.group(2))
        if qty <= 0:
            warns.append(f"{sym}: quantity {qty:+d} is not a buy; ignored.")
            continue
        orders[sym] = orders.get(sym, 0) + qty
    return orders, warns


def _save_upload(upload) -> str:
    """The model reads the trades CSV from a path, so persist the upload to a temp file."""
    digest = hashlib.md5(upload.getvalue()).hexdigest()[:12]
    tmp = Path(tempfile.gettempdir()) / f"bt_{digest}_{Path(upload.name).name}"
    if not tmp.exists():
        tmp.write_bytes(upload.getvalue())
    return str(tmp)


def _opt(v):
    return None if v is None or pd.isna(v) else float(v)


def _model_ok(model: dict | None, syms: list[str], use_nifty: bool) -> bool:
    """Trained model usable for these tickers and this NIFTY setting (and trained without sector)?"""
    if not model:
        return False
    known = set(model.get("trained_tickers", [])) | set(model.get("missing_tickers", []))
    return (set(syms) <= known and bool(model.get("nifty_days", 0)) == use_nifty
            and not model.get("use_sector", True))


def _live_status(res: dict, ltp: float, open_px: float, max_chase: float) -> str:
    sec = res["section"]
    if sec == "SKIP_FORDAY":
        return "Skip today"
    if sec in ("BUY_NOW", "STAGGER"):
        ext = (ltp / open_px - 1) * 100 if open_px > 0 else 0.0
        if ltp <= res["stop_from_0933_px"]:
            return "Below the stop level: do not buy"
        if ext > max_chase:
            return f"Up {ext:.1f}% from open: chasing, consider waiting"
        if sec == "BUY_NOW":
            return "Buy now"
        lvl = res["early_high_strength_px"]
        return "Buy first part now; rest is triggered" if ltp >= lvl else f"Buy first part now; add the rest above {lvl:.2f}"
    trig = res["dip_recovery_trigger_px"]
    if trig is None:
        return "Wait: no dip below the open yet"
    return "Triggered: buy now" if ltp >= trig else f"Wait: price {ltp:.2f} is below the trigger {trig:.2f}"


def _plan(res: dict, qty: int, ltp: float, open_px: float, max_chase: float) -> dict:
    """Turn a model suggestion + intended quantity into a concrete order plan."""
    section = res["section"]
    now, later, level = 0, 0, None
    if section == "BUY_NOW":
        now = qty
    elif section == "STAGGER":
        now = math.ceil(qty / 2)
        later, level = qty - now, res["early_high_strength_px"]
    elif section == "WAIT_FOR_DIPBUY":
        later, level = qty, res["dip_recovery_trigger_px"]
    return {
        "ticker": res["ticker"], "section": section, "qty": qty,
        "buy_now_qty": now, "buy_later_qty": later, "later_price": level,
        "ltp": ltp, "order_value": round(qty * ltp, 0), "stop": res["stop_from_0933_px"],
        "status": _live_status(res, ltp, open_px, max_chase),
        "conviction": round(res["active_weight"] * 100, 0), "samples": res["samples"],
        "gap_pct": res["stock_gap_pct"], "state": res["state"], "model": res["model"],
    }


SECTION_COLUMNS = {
    "BUY_NOW": ["ticker", "qty", "ltp", "order_value", "stop", "status", "conviction", "samples"],
    "STAGGER": ["ticker", "qty", "buy_now_qty", "buy_later_qty", "later_price", "ltp", "stop", "status", "conviction"],
    "WAIT_FOR_DIPBUY": ["ticker", "qty", "later_price", "ltp", "stop", "status", "conviction", "samples"],
    "SKIP_FORDAY": ["ticker", "qty", "ltp", "gap_pct", "status", "samples"],
}
COLUMN_CONFIG = {
    "ticker": st.column_config.TextColumn("Ticker", width="small"),
    "qty": st.column_config.NumberColumn("Qty", format="%d"),
    "buy_now_qty": st.column_config.NumberColumn("Buy now", format="%d"),
    "buy_later_qty": st.column_config.NumberColumn("Buy later", format="%d"),
    "later_price": st.column_config.NumberColumn("Trigger px", format="%.2f"),
    "ltp": st.column_config.NumberColumn("Price used", format="%.2f"),
    "order_value": st.column_config.NumberColumn("Value ≈", format="%,.0f"),
    "stop": st.column_config.NumberColumn("Stop (−2%)", format="%.2f"),
    "status": st.column_config.TextColumn("Status", width="large"),
    "conviction": st.column_config.ProgressColumn("Conviction", min_value=0, max_value=100, format="%.0f"),
    "samples": st.column_config.NumberColumn("History days", format="%d"),
    "gap_pct": st.column_config.NumberColumn("Gap %", format="%.2f"),
}


# --------------------------------------------------------------------------- page
def render():
    st.markdown("""
    <style>
    .bt-sub {color:#6b7280; font-size:0.9rem; margin:-0.4rem 0 0.8rem 0;}
    .bt-sec {margin:1.1rem 0 .1rem 0; font-size:1.15rem; font-weight:600;}
    .bt-cap {color:#6b7280; font-size:.85rem; margin-bottom:.35rem;}
    div[data-testid="stExpander"] {border-radius:10px;}
    </style>
    """, unsafe_allow_html=True)

    st.title("Morning Buy Timing")
    st.markdown('<div class="bt-sub">Trains on past trades for just your tickers, then uses the prices you punch in '
                'to decide <b>how</b> to buy each one today. Sector context is off for now.</div>',
                unsafe_allow_html=True)

    # ------------------------------------------------------------------ tickers & context
    c1, c2 = st.columns([3, 2])
    with c1:
        orders_txt = st.text_area("Tickers and intended buy quantity (one per line)", key=SS + "orders",
                                  height=150, placeholder="TITAN\t+6\nETERNAL\t+82\nAPOLLOTYRE\t+42")
    with c2:
        use_nifty = st.checkbox("Use NIFTY 09:15 → 09:33 move", value=True, key=SS + "usenifty",
                                help="Untick to train and suggest without the NIFTY feature.")
        nifty_early = st.number_input("NIFTY move 09:15 → 09:33 (%)", value=0.0, step=0.05, format="%.2f",
                                      key=SS + "nifty", disabled=not use_nifty)

    orders, warns = _parse_orders(orders_txt)
    for w in warns:
        st.warning(w)

    with st.expander("Data & model files"):
        d1, d2 = st.columns(2)
        upload = d1.file_uploader("Trades CSV (optional upload)", type="csv", key=SS + "upload")
        trades_path = d1.text_input("…or trades CSV path", value=DEFAULT_TRADES_CSV, key=SS + "trades")
        db_path = d1.text_input("Daily prices DuckDB file (optional)", key=SS + "db",
                                help="Only used when the trades CSV has no Date/Open/High/Low/Close columns. "
                                     "Needs a ticker_prices table. Blank = the project's utils.db_utils connection.")
        nifty_path = d2.text_input("NIFTY 3-minute Parquet", value=DEFAULT_NIFTY_3M, key=SS + "niftypath")
        model_path = d2.text_input("Model file", value=DEFAULT_MODEL_PATH, key=SS + "model_path")
        prices = d2.selectbox("Daily prices from", ["auto", "csv", "db"], key=SS + "prices",
                              help="auto = trades CSV if it has OHLC columns, else the database.")
        reuse = d2.checkbox("Reuse the saved model if it already fits", value=False, key=SS + "reuse")

    if not orders:
        st.info("Paste your tickers and quantities above (for example `TITAN  +6`).")
        return

    syms = list(orders)

    # ------------------------------------------------------------------ price form
    base = pd.DataFrame({"ticker": syms, **{c: pd.Series([NAN] * len(syms), dtype=float) for c in PRICE_COLS}})
    editor_key = SS + "prices_" + hashlib.md5(",".join(syms).encode()).hexdigest()[:8]  # reset if tickers change
    with st.form(SS + "form"):
        st.markdown("**Prices for the decision**")
        st.caption("Previous close, open, 09:30 and 09:33 prices are required. Opening-range high/low "
                   "(09:15–09:33) are optional and sharpen the dip trigger. “Price now” is only used for the "
                   "status text; blank means the 09:33 price.")
        quotes = st.data_editor(
            base, key=editor_key, hide_index=True, use_container_width=True, disabled=["ticker"],
            column_config={
                "ticker": st.column_config.TextColumn("Ticker"),
                "prev_close": st.column_config.NumberColumn("Prev close", min_value=0.0, format="%.2f"),
                "day_open": st.column_config.NumberColumn("Open", min_value=0.0, format="%.2f"),
                "px_0930": st.column_config.NumberColumn("09:30 px", min_value=0.0, format="%.2f"),
                "px_0933": st.column_config.NumberColumn("09:33 px", min_value=0.0, format="%.2f"),
                "or_high": st.column_config.NumberColumn("Range high", min_value=0.0, format="%.2f"),
                "or_low": st.column_config.NumberColumn("Range low", min_value=0.0, format="%.2f"),
                "ltp_now": st.column_config.NumberColumn("Price now", min_value=0.0, format="%.2f"),
            })
        go = st.form_submit_button("Get suggestions", type="primary", use_container_width=True)

    # ------------------------------------------------------------------ run
    if go:
        ready = quotes.dropna(subset=REQUIRED)
        skipped = [s for s in syms if s not in set(ready["ticker"])]
        path = _save_upload(upload) if upload is not None else trades_path
        if ready.empty:
            st.warning("Fill in prev close, open, 09:30 and 09:33 prices for at least one ticker.")
        else:
            run_syms = list(ready["ticker"])
            try:
                model = st.session_state.get(SS + "model")
                if not _model_ok(model, run_syms, use_nifty):
                    model = None
                    if reuse:
                        try:
                            cand = load_model(model_path)
                            model = cand if _model_ok(cand, run_syms, use_nifty) else None
                        except Exception:
                            model = None
                if model is None:
                    if upload is None and not Path(path).expanduser().exists():
                        raise FileNotFoundError(f"Trades file not found: {path}")
                    with st.spinner(f"Training on {len(run_syms)} ticker(s)…"):
                        model = train_model(run_syms, path, model_path,
                                            nifty_3m_path=(nifty_path.strip() or None) if use_nifty else None,
                                            prices=prices, use_sector=False, db_path=db_path.strip() or None)
                st.session_state[SS + "model"] = model
                max_chase = float(model.get("config", {}).get("max_chase_from_open_pct", 1.5))
                nifty_val = float(nifty_early) if use_nifty else None
                plans = []
                for r in ready.itertuples(index=False):
                    res = suggest_action(
                        model, float(r.prev_close), float(r.day_open), float(r.px_0930), float(r.px_0933),
                        r.ticker, or_high=_opt(r.or_high), or_low=_opt(r.or_low), nifty_early_pct=nifty_val)
                    ltp = _opt(r.ltp_now) or float(r.px_0933)
                    plans.append(_plan(res, orders[r.ticker], ltp, float(r.day_open), max_chase))
                st.session_state[SS + "result"] = {
                    "plans": pd.DataFrame(plans), "skipped": skipped,
                    "missing": model.get("missing_tickers", []), "nifty_days": model.get("nifty_days", 0),
                }
            except Exception as exc:  # surface DB / file problems instead of a stack trace
                st.error(f"Analysis failed: {exc}")
                st.session_state.pop(SS + "result", None)

    res = st.session_state.get(SS + "result")
    if not res:
        st.info("Enter the prices and press **Get suggestions**.")
        return

    # ------------------------------------------------------------------ results
    plans: pd.DataFrame = res["plans"]
    if res["skipped"]:
        st.warning("Prices incomplete, so not evaluated: " + ", ".join(res["skipped"]))
    if res["missing"]:
        st.warning("No daily history found for " + ", ".join(res["missing"])
                   + "; they use the pooled fallback from the other tickers.")
    if res["nifty_days"] == 0:
        st.caption("NIFTY is not part of this model, so it is not informing these suggestions.")

    counts = plans["section"].value_counts()
    for col, sec in zip(st.columns(4), SECTIONS):
        col.metric(sec.replace("_", " ").title(), int(counts.get(sec, 0)))

    for sec in SECTIONS:
        text, icon = SECTION_INFO[sec]
        part = plans[plans["section"] == sec]
        st.markdown(f'<div class="bt-sec">{icon} {sec} ({len(part)})</div><div class="bt-cap">{text}</div>',
                    unsafe_allow_html=True)
        if part.empty:
            st.caption("None.")
            continue
        cols = SECTION_COLUMNS[sec]
        table_widget(part[cols].reset_index(drop=True), key=f"bt_{sec.lower()}",
                     height=min(420, 76 + 36 * len(part)),
                     column_config={c: COLUMN_CONFIG[c] for c in cols})

    with st.expander("Model details"):
        st.dataframe(plans[["ticker", "section", "state", "model", "samples", "gap_pct", "conviction"]],
                     hide_index=True, use_container_width=True)
    st.download_button("Download plan CSV", plans.to_csv(index=False).encode(),
                       "buy_timing.csv", "text/csv", key="bt_dl")
    st.caption("Conviction is the model's weight on the chosen action given similar past mornings; it is a guide, "
               "not a probability. Stop is 2% below the 09:33 price.")


if __name__ == "__main__":
    render()