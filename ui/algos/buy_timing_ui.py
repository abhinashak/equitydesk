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
import json
import math
import os
import re
import tempfile
from datetime import date, datetime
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
SAVE_PATH = Path(DEFAULT_MODEL_PATH).parent / "buy_timing_inputs.json"  # remembered inputs (today only)
NAN = float("nan")

PRICE_COLS = ["prev_close", "day_open", "px_0930", "px_0933", "or_low", "ltp_now"]
REQUIRED = ["prev_close", "day_open", "px_0930", "px_0933"]
STAGGER_TIMES = ("now", "11:00", "12:30", "14:00")  # the four entries of a stagger, each a quarter of the quantity
SECTION_INFO = {
    "BUY_NOW": ("Buy the full quantity now.", "🟢"),
    "STAGGER": ("Buy in four equal parts through the day, the first one now.", "🟡"),
    "WAIT_FOR_DIPBUY": ("Do not buy at the open. Buy once price has recovered 25% of the fall from the open, "
                        "measured from the day's lowest price.", "🔵"),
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


def _load_saved() -> dict:
    """Inputs saved earlier today (tickers, NIFTY, prices). Yesterday's prices are never reloaded."""
    try:
        data = json.loads(SAVE_PATH.read_text())
        return data if isinstance(data, dict) and data.get("date") == date.today().isoformat() else {}
    except Exception:
        return {}


def _save_inputs(orders_txt: str, use_nifty: bool, nifty: dict, quotes: pd.DataFrame) -> str:
    prices = {r["ticker"]: {c: _opt(r[c]) for c in PRICE_COLS} for _, r in quotes.iterrows()}
    stamp = datetime.now().strftime("%H:%M:%S")
    data = {"date": date.today().isoformat(), "saved_at": stamp, "orders_text": orders_txt,
            "use_nifty": bool(use_nifty), "nifty": nifty, "prices": prices}
    SAVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SAVE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, SAVE_PATH)
    return stamp


VERDICTS = {
    "unverified": ("warning", "Mostly dip-buy days, whose back-test outcomes look ahead (they use the day's actual "
                              "low). These numbers cannot confirm the model works."),
    "edge": ("success", "The model beat buying at the open every day in the test period, by more than the noise."),
    "possible": ("warning", "Ahead of buying at the open, but only by about the size of the noise: treat as unproven."),
    "none": ("error", "No edge over simply buying at the open in the test period. Don't rely on these suggestions."),
}


def _show_quality(model: dict) -> None:
    """Back-test of the trained policy: learned on the earlier days, replayed on the latest ones."""
    ev = model.get("evaluation") or {}
    st.markdown("**Model quality (back-test)**")
    if not ev.get("available"):
        st.info(f"Not enough history to back-test: {ev.get('reason', 'no evaluation in this model')}.")
        return
    o = ev["overall"]
    kind, text = VERDICTS[o["verdict"]]
    getattr(st, kind)(text)
    st.caption(f"Learned on days before {ev['cutoff']}, replayed on the {o['test_days']} ticker-days after. "
               "“Baseline” = buying every day at the open with the same stop.")
    m = st.columns(5)
    se2 = 2 * (o.get("edge_se_%") or 0)
    m[0].metric("Model, per day", f"{o['avg_per_day_%']:+.3f}%")
    m[1].metric("Baseline, per day", f"{o['baseline_per_day_%']:+.3f}%")
    m[2].metric("Edge", f"{o['edge_%']:+.3f}%", f"± {se2:.3f}% noise", delta_color="off")
    m[3].metric("Days traded", f"{o['traded_pct']:.0f}%")
    m[4].metric("Win rate", f"{o['win_rate_%']:.0f}%" if o["win_rate_%"] is not None else "–")
    share = ev.get("dip_trade_share_%", 0)
    if share > 0:
        x = ev.get("overall_ex_dip")
        line = (f"Dip-buy was the choice on {share:.0f}% of test days. Its back-test outcome uses the day's actual "
                "low as “the lowest price so far”, which looks ahead and flatters it. ")
        line += (f"Without those days: model {x['avg_per_day_%']:+.3f}% vs baseline {x['baseline_per_day_%']:+.3f}% "
                 f"per day (edge {x['edge_%']:+.3f}% ± {2 * (x.get('edge_se_%') or 0):.3f}%)."
                 if x else "Too few other days to judge the rest.")
        (st.warning if share >= 20 else st.caption)(line)
    if o["test_days"] < 200:
        st.warning(f"Only {o['test_days']} test days: this is too small to trust. Treat the verdict as a rough hint.")
    per = pd.DataFrame([{"ticker": k, "test days": v["test_days"], "traded %": v["traded_pct"],
                         "model %/day": v["avg_per_day_%"], "baseline %/day": v["baseline_per_day_%"],
                         "edge %": v["edge_%"], "win rate %": v["win_rate_%"], "verdict": v["verdict"]}
                        for k, v in ev["tickers"].items()])
    with st.expander("Per-ticker back-test"):
        st.dataframe(per, hide_index=True, use_container_width=True)
        if ev.get("not_evaluated"):
            st.caption("Too little history to test: " + ", ".join(ev["not_evaluated"]))
    st.caption("Optimistic by design: it ignores brokerage and slippage, assumes the dip trigger fills at its "
               "price, treats a stagger as buying at the day's average price, and skips the live “chasing” check. "
               "Real results will be lower.")


def _train(syms, upload, trades_path, model_path, nifty_path, use_nifty, prices, db_path) -> dict:
    """Train on `syms` from the trades CSV (upload wins over the typed path) and save the model file."""
    path = _save_upload(upload) if upload is not None else trades_path
    if upload is None and not Path(path).expanduser().exists():
        raise FileNotFoundError(f"Trades file not found: {path}")
    with st.spinner(f"Training on {len(syms)} ticker(s)…"):
        return train_model(syms, path, model_path,
                           nifty_3m_path=(nifty_path.strip() or None) if use_nifty else None,
                           prices=prices, use_sector=False, db_path=db_path.strip() or None)


def _model_ok(model: dict | None, syms: list[str], use_nifty: bool) -> bool:
    """Trained model usable for these tickers and this NIFTY setting (and trained without sector)?"""
    if not model:
        return False
    known = set(model.get("trained_tickers", [])) | set(model.get("missing_tickers", []))
    return (set(syms) <= known and bool(model.get("nifty_days", 0)) == use_nifty
            and not model.get("use_sector", True))


def _split4(qty: int) -> list[int]:
    """Four near-equal parts, the earlier ones taking any remainder: 82 -> [21, 21, 20, 20]."""
    base, rem = divmod(qty, 4)
    return [base + (1 if i < rem else 0) for i in range(4)]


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
        return "Buy now" if sec == "BUY_NOW" else "Buy the first part now; the rest through the day"
    trig = res["dip_trigger_px"]
    if trig is None:
        return "Wait: no dip below the open yet"
    return "Triggered: buy now" if ltp >= trig else f"Wait: buy when price reaches {trig:.2f} (now {ltp:.2f})"


def _plan(res: dict, qty: int, ltp: float, open_px: float, max_chase: float) -> dict:
    """Turn a model suggestion + intended quantity into a concrete order plan."""
    section = res["section"]
    now, later, level, schedule = 0, 0, None, ""
    if section == "BUY_NOW":
        now = qty
    elif section == "STAGGER":
        parts = _split4(qty)
        now, later = parts[0], qty - parts[0]
        schedule = " · ".join(f"{n} now" if t == "now" else f"{n} @{t}" for n, t in zip(parts, STAGGER_TIMES) if n)
    elif section == "WAIT_FOR_DIPBUY":
        later, level = qty, res["dip_trigger_px"]
    return {
        "ticker": res["ticker"], "section": section, "qty": qty,
        "buy_now_qty": now, "buy_later_qty": later, "later_price": level, "schedule": schedule,
        "low_px": res["lowest_so_far_px"],
        "ltp": ltp, "order_value": round(qty * ltp, 0), "stop": res["stop_from_0933_px"],
        "status": _live_status(res, ltp, open_px, max_chase),
        "conviction": round(res["active_weight"] * 100, 0), "samples": res["samples"],
        "gap_pct": res["stock_gap_pct"], "state": res["state"], "state_level": res["state_level"],
        "model": res["model"],
    }


SECTION_COLUMNS = {
    "BUY_NOW": ["ticker", "qty", "ltp", "order_value", "stop", "status", "conviction", "samples"],
    "STAGGER": ["ticker", "qty", "schedule", "ltp", "stop", "status", "conviction", "samples"],
    "WAIT_FOR_DIPBUY": ["ticker", "qty", "later_price", "low_px", "ltp", "stop", "status", "conviction", "samples"],
    "SKIP_FORDAY": ["ticker", "qty", "ltp", "gap_pct", "status", "samples"],
}
COLUMN_CONFIG = {
    "ticker": st.column_config.TextColumn("Ticker", width="small"),
    "qty": st.column_config.NumberColumn("Qty", format="%d"),
    "buy_now_qty": st.column_config.NumberColumn("Buy now", format="%d"),
    "buy_later_qty": st.column_config.NumberColumn("Buy later", format="%d"),
    "later_price": st.column_config.NumberColumn("Trigger px", format="%.2f"),
    "low_px": st.column_config.NumberColumn("Lowest so far", format="%.2f"),
    "schedule": st.column_config.TextColumn("Schedule (qty)", width="large"),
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

    saved = _load_saved()
    if saved and SS + "orders" not in st.session_state:  # first load of this session: restore today's inputs
        st.session_state[SS + "orders"] = saved.get("orders_text", "")
        st.session_state[SS + "usenifty"] = saved.get("use_nifty", True)
        for k, name in (("prev", "n_prev"), ("open", "n_open"), ("px", "n_px")):
            v = (saved.get("nifty") or {}).get(k) if isinstance(saved.get("nifty"), dict) else None
            if v is not None:
                st.session_state[SS + name] = float(v)
    st.session_state.setdefault(SS + "usenifty", True)

    # ------------------------------------------------------------------ tickers & context
    c1, c2 = st.columns([3, 2])
    with c1:
        orders_txt = st.text_area("Tickers and intended buy quantity (one per line)", key=SS + "orders",
                                  height=150, placeholder="TITAN\t+6\nETERNAL\t+82\nAPOLLOTYRE\t+42")
    with c2:
        use_nifty = st.checkbox("Use NIFTY (opening gap and 09:15 → 09:33 move)", key=SS + "usenifty",
                                help="The model learns how NIFTY's gap and early move changed the best entry. "
                                     "Untick to train and suggest without NIFTY. Enter its prices at the top of the form.")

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

    # ------------------------------------------------------------------ train
    t1, t2 = st.columns([1, 3])
    if t1.button("Train model", key=SS + "train", use_container_width=True,
                 help="Trains on the tickers above. No prices needed, so you can do it before the market opens."):
        try:
            st.session_state[SS + "model"] = _train(syms, upload, trades_path, model_path, nifty_path,
                                                    use_nifty, prices, db_path)
            st.session_state[SS + "trained_at"] = datetime.now().strftime("%H:%M:%S")
        except Exception as exc:  # surface DB / file problems instead of a stack trace
            st.error(f"Training failed: {exc}")
            st.session_state.pop(SS + "model", None)
    trained = st.session_state.get(SS + "model")
    if _model_ok(trained, syms, use_nifty):
        t2.success(f"Model ready (trained {st.session_state.get(SS + 'trained_at', '—')}) on "
                   f"{len(trained['trained_tickers'])} ticker(s); NIFTY days: {trained.get('nifty_days', 0)}. "
                   f"Saved to {model_path}.")
        if trained.get("missing_tickers"):
            st.warning("No daily history found for " + ", ".join(trained["missing_tickers"])
                       + "; they use the pooled fallback from the other tickers.")
        _show_quality(trained)
        with st.expander("Training summary"):
            st.dataframe(pd.DataFrame([{"ticker": k, "daily rows": v["rows"]}
                                       for k, v in trained["tickers"].items()]),
                         hide_index=True, use_container_width=True)
    else:
        t2.info("Not trained for these tickers yet. Press Train model, or Get suggestions will train for you.")

    # ------------------------------------------------------------------ price form
    base = pd.DataFrame({"ticker": syms, **{
        c: pd.Series([(saved.get("prices", {}).get(sym, {}).get(c) if saved.get("prices", {}).get(sym, {}).get(c)
                                                                      is not None else NAN) for sym in syms], dtype=float) for c in PRICE_COLS}})
    editor_key = SS + "prices_" + hashlib.md5(",".join(syms).encode()).hexdigest()[:8]  # reset if tickers change
    with st.form(SS + "form"):
        st.markdown("**Prices for the decision**")
        n1, n2, n3 = st.columns(3)
        n_prev = n1.number_input("NIFTY prev close", value=None, min_value=0.0, format="%.2f",
                                 key=SS + "n_prev", disabled=not use_nifty)
        n_open = n2.number_input("NIFTY open (09:15)", value=None, min_value=0.0, format="%.2f",
                                 key=SS + "n_open", disabled=not use_nifty)
        n_px = n3.number_input("NIFTY at 09:33", value=None, min_value=0.0, format="%.2f",
                               key=SS + "n_px", disabled=not use_nifty)
        st.caption("NIFTY gap = open vs prev close; early move = 09:33 vs open. Open and 09:33 are required when "
                   "NIFTY is on; without prev close the gap is left out and the model uses its no-gap history.")
        st.caption("Previous close, open, 09:30 and 09:33 prices are required. “Lowest so far” (the lowest "
                   "price since the open) sets the dip-buy trigger; blank means the lowest of open, 09:30 and 09:33. "
                   "“Price now” is only used for the status text; blank means the 09:33 price.")
        quotes = st.data_editor(
            base, key=editor_key, hide_index=True, use_container_width=True, disabled=["ticker"],
            column_config={
                "ticker": st.column_config.TextColumn("Ticker"),
                "prev_close": st.column_config.NumberColumn("Prev close", min_value=0.0, format="%.2f"),
                "day_open": st.column_config.NumberColumn("Open", min_value=0.0, format="%.2f"),
                "px_0930": st.column_config.NumberColumn("09:30 px", min_value=0.0, format="%.2f"),
                "px_0933": st.column_config.NumberColumn("09:33 px", min_value=0.0, format="%.2f"),
                "or_low": st.column_config.NumberColumn("Lowest so far", min_value=0.0, format="%.2f"),
                "ltp_now": st.column_config.NumberColumn("Price now", min_value=0.0, format="%.2f"),
            })
        b1, b2 = st.columns([1, 3])
        save_btn = b1.form_submit_button("Save prices", use_container_width=True)
        go = b2.form_submit_button("Get suggestions", type="primary", use_container_width=True)

    if save_btn or go:  # getting suggestions also remembers what was typed
        stamp = _save_inputs(orders_txt, use_nifty, {"prev": n_prev, "open": n_open, "px": n_px}, quotes)
        if save_btn:
            st.success(f"Saved at {stamp}. Reopening this page today restores these tickers and prices.")
    elif saved:
        st.caption(f"Restored from the save made at {saved.get('saved_at', '—')} today.")

    # ------------------------------------------------------------------ run
    if go:
        ready = quotes.dropna(subset=REQUIRED)
        skipped = [s for s in syms if s not in set(ready["ticker"])]
        path = _save_upload(upload) if upload is not None else trades_path
        if ready.empty:
            st.warning("Fill in prev close, open, 09:30 and 09:33 prices for at least one ticker.")
        elif use_nifty and not (n_open and n_px):
            st.warning("Enter NIFTY open and NIFTY at 09:33 (prev close too, if you have it), "
                       "or untick “Use NIFTY”.")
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
                    model = _train(run_syms, upload, trades_path, model_path, nifty_path, use_nifty, prices, db_path)
                    st.session_state[SS + "trained_at"] = datetime.now().strftime("%H:%M:%S")
                st.session_state[SS + "model"] = model
                max_chase = float(model.get("config", {}).get("max_chase_from_open_pct", 1.5))
                nifty_val = (n_px / n_open - 1) * 100 if use_nifty else None
                nifty_gap = (n_open / n_prev - 1) * 100 if (use_nifty and n_prev) else None
                plans = []
                for r in ready.itertuples(index=False):
                    res = suggest_action(
                        model, float(r.prev_close), float(r.day_open), float(r.px_0930), float(r.px_0933),
                        r.ticker, or_low=_opt(r.or_low), nifty_early_pct=nifty_val,
                        nifty_gap_pct=nifty_gap)
                    ltp = _opt(r.ltp_now) or float(r.px_0933)
                    plans.append(_plan(res, orders[r.ticker], ltp, float(r.day_open), max_chase))
                st.session_state[SS + "result"] = {
                    "plans": pd.DataFrame(plans), "skipped": skipped,
                    "missing": model.get("missing_tickers", []), "nifty_days": model.get("nifty_days", 0),
                    "nifty_early": nifty_val, "nifty_gap": nifty_gap,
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
    elif res.get("nifty_early") is not None:
        gap = res.get("nifty_gap")
        st.caption(f"NIFTY used: early move {res['nifty_early']:+.2f}%, opening gap "
                   + (f"{gap:+.2f}%." if gap is not None else "not given (no-gap history used)."))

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
        st.dataframe(plans[["ticker", "section", "state", "state_level", "model", "samples", "gap_pct", "conviction"]],
                     hide_index=True, use_container_width=True)
    st.download_button("Download plan CSV", plans.to_csv(index=False).encode(),
                       "buy_timing.csv", "text/csv", key="bt_dl")
    st.caption("Conviction is the model's weight on the chosen action given similar past mornings; it is a guide, "
               "not a probability. Stop is 2% below the 09:33 price.")


if __name__ == "__main__":
    render()