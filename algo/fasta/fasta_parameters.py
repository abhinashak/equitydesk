"""FASTA parameter model and Streamlit parameter form."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date

import pandas as pd
import streamlit as st

import utils.ProgramClock
import utils.ProgramClock as program_clock

# Sentinel date used by FASTA to represent a disabled cutoff date.
NO_CUTOFF = date(1970, 1, 1)


@dataclass(frozen=True)
class Params:
    # Data window
    start_date: str = "2017-04-01"
    cutoff_date: str = ""
    restrict_tickers: tuple = ()      # bare upper-case symbols; empty = analyse the whole market universe
    exclude_tickers: tuple = ()       # bare upper-case symbols never traded or picked (applied after restrict_tickers)

    # Universe inclusion filters (AND-ed; read from the `tickers` table). Unset = no filtering on that field.
    market_caps: tuple = ()           # selected `market_cap` buckets; empty = ALL (no filter, NULL rows included)
    min_market_cap_amt: float | None = None   # keep only market_cap_amt > this
    min_fii_hold_pct: float | None = None     # keep only fii_hold_pct > this
    min_public_hold_pct: float | None = None  # keep only public_hold_pct > this

    # Strategy rules & filters
    confidence_cutoff: float = 72.0
    entry_stoploss_gtt_multiplier: float = 0.98  # Entry stoploss GTT multiplier on buy_price (e.g. 0.98 = -2.00%)
    exit_day_mult: float = 0.99                  # Exit-day stoploss multiplier on the exit day's open; 0.0 = disabled
    stop_loss_pct: float = -2.00                 # Derived/synced base stop-loss % from entry_stoploss_gtt_multiplier
    gap_aware_stop: bool = True       # a stock that OPENS below the stop exits at that open, not at the stop
    portfolio_halt_pct: float = -4.0
    min_history: int = 10
    decay_factor: float = 0.98
    equal_weight_basket: bool = False # False = follow strategy/pick allocation; True = split equally across unique tickers
    compound_weekly_capital: bool = True  # True = rebase next week's capital on both weekly net profit and loss
    advance_days: int = 0              # 0, 1, 2, or 3 days to advance anchor/cutoff date

    # Strategies & capital split (keys from the STRATEGIES registry)
    strategies: tuple = ("trend_shift_off", "trend_shift_on")
    allocation_decay: float = 0.97     # per-week decay applied to a strategy's past trades when scoring its win ratio
    win_ratio_prior: float = 5.0       # pseudo-trades at a 50% win ratio; keeps a strategy's first trades from swinging the split
    market_cap_allocation_pct: dict = field(default_factory=dict)

    # Transaction cost model (Indian cash equity delivery) - verify against your broker/exchange
    weekly_capital: float = 1000000.0  # total capital pool per trading week, split across selected stocks
    brokerage_rate: float = 0.0
    brokerage_cap: float = 0.0         # per order; 0 = no cap
    stt_buy_rate: float = 0.001        # 0.10%
    stt_sell_rate: float = 0.001       # 0.10%
    exchange_txn_rate: float = 0.0000325
    sebi_turnover_rate: float = 0.000001
    stamp_duty_buy_rate: float = 0.00015
    gst_rate: float = 0.18
    dp_charge_per_sell: float = 18.80
    idle_interest_rate: float = 0.065  # annual rate, simple /365 daily: idle cash Mon-Fri, whole capital Sat-Sun

class FastaParameters:
    """Owns FASTA parameter configuration and its Streamlit form."""

    @staticmethod
    def render_form():
        # Resolve application helpers lazily to avoid a module import cycle.
        from algo.fasta import fasta_ui as ui

        _load_settings = ui._load_settings
        _save_settings = ui._save_settings
        _effective_today = ui._effective_today
        load_market_cap_options = ui.load_market_cap_options
        universe_counts = ui.universe_counts
        _portfolio_symbols = ui._portfolio_symbols
        _parse_symbols = ui._parse_symbols
        _normalize_market_cap = ui._normalize_market_cap
        RESULT_KEY = ui.RESULT_KEY
        STRATEGIES = ui.STRATEGIES
        GTTStopLoss = ui.GTTStopLoss
        fasta_css = ui.fasta_css
        _W = ui._W
        SETTINGS_FILE = ui.SETTINGS_FILE

        saved = _load_settings()
        adv_saved = int(saved.get("advance_days", 0) or 0)
        eff_today = _effective_today(utils.ProgramClock.today(), advance_days=adv_saved)
        D = Params(cutoff_date=eff_today.isoformat(), advance_days=adv_saved)
        cap_opts = load_market_cap_options()

        # A Revert click is handled at the start of the next rerun, before any
        # widgets are instantiated. The dynamic form key recreates form widgets
        # from the persisted values instead of retaining their unsaved state.
        if st.session_state.pop("fasta_revert_pending", False):
            saved = _load_settings()
            st.session_state["fasta_market_caps"] = [x for x in saved.get("market_caps", []) if x in cap_opts]
            st.session_state["fasta_amt_on"] = saved.get("min_market_cap_amt") is not None
            st.session_state["fasta_amt_val"] = float(saved.get("min_market_cap_amt", 10000.0) or 10000.0)
            st.session_state["fasta_fii_on"] = saved.get("min_fii_hold_pct") is not None
            st.session_state["fasta_fii_val"] = float(saved.get("min_fii_hold_pct", 5.0) if saved.get("min_fii_hold_pct") is not None else 5.0)
            st.session_state["fasta_pub_on"] = saved.get("min_public_hold_pct") is not None
            st.session_state["fasta_pub_val"] = float(saved.get("min_public_hold_pct", 10.0) if saved.get("min_public_hold_pct") is not None else 10.0)
            st.session_state["fasta_form_nonce"] = int(st.session_state.get("fasta_form_nonce", 0)) + 1
            st.session_state["fasta_revert_notice"] = True

        form_nonce = int(st.session_state.get("fasta_form_nonce", 0))

        def setting(name, default):
            return saved.get(name, default)

        def saved_date(name, default, blank_as=None):
            value = setting(name, default.isoformat())
            if blank_as is not None and (value is None or str(value).strip() == ""):
                return blank_as
            try:
                return date.fromisoformat(str(value))
            except (TypeError, ValueError):
                return default

        open_it = RESULT_KEY not in st.session_state
        with st.expander("⚙️ Parameters", expanded=open_it):
            st.markdown("**Universe filters** (all conditions are AND-ed)")
            caps_sel = st.multiselect(
                "Market cap", cap_opts,
                default=[x for x in setting("market_caps", []) if x in cap_opts],
                disabled=not cap_opts, key="fasta_market_caps",
                placeholder="ALL (no filter)",
                help="Distinct market_cap values from the tickers table. Leave empty for ALL "
                     "(includes stocks with no market cap data). Selecting any excludes unclassified stocks.")
            f1, f2, f3 = st.columns(3)
            amt_saved = setting("min_market_cap_amt", None)
            fii_saved = setting("min_fii_hold_pct", None)
            pub_saved = setting("min_public_hold_pct", None)
            amt_on = f1.checkbox("Market cap amount >", amt_saved is not None, key="fasta_amt_on")
            amt_val = f1.number_input("market_cap_amt", 0.0, 1e9,
                                      float(amt_saved if amt_saved is not None else 10000.0), 500.0,
                                      disabled=not amt_on, label_visibility="collapsed", key="fasta_amt_val")
            fii_on = f2.checkbox("FII holding % >", fii_saved is not None, key="fasta_fii_on")
            fii_val = f2.number_input("fii_hold_pct", 0.0, 100.0,
                                      float(fii_saved if fii_saved is not None else 5.0), 0.5,
                                      disabled=not fii_on, label_visibility="collapsed", key="fasta_fii_val")
            pub_on = f3.checkbox("Public holding % >", pub_saved is not None, key="fasta_pub_on")
            pub_val = f3.number_input("public_hold_pct", 0.0, 100.0,
                                      float(pub_saved if pub_saved is not None else 10.0), 0.5,
                                      disabled=not pub_on, label_visibility="collapsed", key="fasta_pub_val")
            uf = Params(market_caps=tuple(caps_sel),
                        min_market_cap_amt=float(amt_val) if amt_on else None,
                        min_fii_hold_pct=float(fii_val) if fii_on else None,
                        min_public_hold_pct=float(pub_val) if pub_on else None)
            n_in, n_all = universe_counts(uf)
            if n_all is None:
                st.caption("Could not read the tickers table, so the stock count is unavailable.")
            elif n_in == 0:
                st.warning(f"0 of {n_all:,} stocks match these filters. Relax them before running.")
            elif n_in == n_all:
                st.success(f"All {n_all:,} stocks are included (no filter narrows the universe).")
            else:
                st.success(f"{n_in:,} of {n_all:,} stocks are included.")
            st.caption("Tick a box to apply that filter. A stock with no data in a ticked field is excluded. "
                       "Counts come from the tickers table; stocks without enough price history are dropped at run time.")

            with st.form(f"fasta_params_{form_nonce}"):
                t_strat, t_data, t_cost = st.tabs(["Strategy", "Data window", "Transaction costs"])
                with t_strat:
                    c1, c2, c3 = st.columns(3)
                    conf = c1.number_input("Confidence cutoff (%)", 0.0, 100.0,
                                           float(setting("confidence_cutoff", D.confidence_cutoff)), 1.0)
                    halt = c2.number_input("Portfolio halt (%)", -50.0, 0.0,
                                           float(setting("portfolio_halt_pct", D.portfolio_halt_pct)), 0.5)
                    min_hist = c3.number_input("Min history (weeks)", 5, 200,
                                               int(setting("min_history", D.min_history)), 1)
                    decay = c1.number_input("Recency decay factor", 0.5, 1.0,
                                            float(setting("decay_factor", D.decay_factor)), 0.01)
                    entry_mult_default = float(setting("entry_stoploss_gtt_multiplier", D.entry_stoploss_gtt_multiplier))
                    entry_mult = c2.number_input(
                        "Entry stoploss multiplier", 0.0, 1.10,
                        entry_mult_default, 0.005,
                        format="%.5f",
                        help="Base stop multiplier applied to buy_price (e.g. 0.98 sets a 2% stop below entry).")
                    exit_day_mult = c3.number_input(
                        "Exitday stoploss multiplier (0 = off)", 0.0, 1.10,
                        float(setting("exit_day_mult", setting("friday_stop_loss", D.exit_day_mult))), 0.005,
                        format="%.5f",
                        help="Exit-day stop candidate: max(entry_stop, day_open * exit_day_mult). Set to 0.0 to disable.")
                    stop = GTTStopLoss.entry_stop_pct_from_mult(entry_mult, float(setting("stop_loss_pct", D.stop_loss_pct)))
                    gap = c1.checkbox("Gap-aware stop fills", bool(setting("gap_aware_stop", D.gap_aware_stop)),
                                      help="A stock that opens below the stop price exits at that open, not at the stop.")
                    eq_basket = st.checkbox(
                        "Equal-weight order basket across unique tickers",
                        value=bool(setting("equal_weight_basket", D.equal_weight_basket)),
                        help="When unchecked, the order basket sums each ticker's strategy-weighted allocation from the "
                             "picks table. When checked, capital is split equally across unique tickers.")
                    strategies = st.multiselect(
                        "Strategies", list(STRATEGIES),
                        default=[k for k in setting("strategies", list(D.strategies)) if k in STRATEGIES],
                        format_func=lambda k: STRATEGIES[k].label,
                        help="\\n".join(f"- **{s.label}**: {s.description}" for s in STRATEGIES.values()))
                    c1, c2 = st.columns(2)
                    alloc_decay = c1.number_input(
                        "Win-ratio recency decay (per week)", 0.5, 1.0,
                        float(setting("allocation_decay", D.allocation_decay)), 0.01,
                        help="A strategy's trade n weeks old counts decay^n when scoring its win ratio. Lower = reacts faster.")
                    win_prior = c2.number_input(
                        "Win-ratio prior (pseudo-trades)", 0.0, 100.0,
                        float(setting("win_ratio_prior", D.win_ratio_prior)), 1.0,
                        help="Pseudo-trades at a 50% win ratio. Keeps the split near even until a strategy has a record.")
                    st.caption("Maximum allocation per ticker for each market_cap value currently present in the tickers table. "
                               "These controls are generated from the database values, so new or renamed values appear "
                               "automatically. New/unconfigured categories default to 5%. Excess is redistributed to "
                               "other eligible tickers; any amount that cannot be placed remains as cash. "
                               "Set a value to 0% for no cap on that category.")
                    st.warning("Disclaimer: Point-in-time market segmentation will have look-ahead bias in historical results.")
                    saved_caps = setting("market_cap_allocation_pct", {})
                    market_cap_allocation_pct = {}
                    if cap_opts:
                        cap_cols = st.columns(min(3, len(cap_opts)))
                        for i, market_cap_value in enumerate(cap_opts):
                            normalized_key = _normalize_market_cap(market_cap_value)
                            default_pct = float(saved_caps.get(str(market_cap_value), 5.0))
                            with cap_cols[i % len(cap_cols)]:
                                market_cap_allocation_pct[str(market_cap_value)] = st.number_input(
                                    f"{market_cap_value} max allocation (%)", 0.0, 100.0,
                                    default_pct, 0.5, key=f"fasta_market_cap_alloc_{normalized_key}_{form_nonce}",
                                )
                    else:
                        st.info("No market_cap values found in the tickers table. No segment allocation caps are available.")
                    exclude_text = st.text_area(
                        "Exclude stocks", value="\\n".join(setting("exclude_tickers", [])), height=110,
                        key=f"fasta_exclude_text_{form_nonce}", placeholder="One symbol per line or comma-separated, e.g. WELCORP",
                        help="Never traded or picked, in the back-test and in the picks. .NS / .BO is ignored.")

                with t_data:
                    c1, c2, c3 = st.columns(3)
                    start = c1.date_input("Start date", saved_date("start_date", date(2017, 4, 1)))
                    cutoff = c2.date_input(
                        "Cutoff date", saved_date("cutoff_date", eff_today, blank_as=NO_CUTOFF),
                        min_value=NO_CUTOFF,
                        help="Set to 01/01/1970 to clear the cutoff: the run then uses all data up to the latest available date.")
                    advance_days_ui = c3.selectbox(
                        "Advance date by (days)",
                        options=[0, 1, 2, 3],
                        index=[0, 1, 2, 3].index(adv_saved if adv_saved in (0, 1, 2, 3) else 0),
                        help="Advance the anchor/cutoff date by 1, 2, or 3 days (0 = no advance) so limited data rolls forward.",
                    )
                    held = _portfolio_symbols()
                    saved_restrict = bool(setting("restrict_to_portfolio", False))
                    restrict = st.checkbox(
                        "Restrict to portfolio tickers", value=saved_restrict, disabled=not held,
                        help="Run the back-test and picks only on stocks currently held (live holdings, excluding "
                             "excluded symbols). Note: the weekly capital pool is then split across fewer stocks.")
                    if held:
                        st.caption(f"{len(held)} tickers in your holdings.")
                    else:
                        st.caption("Holdings not loaded - go to Setup and click 'Fetch Holdings' to enable this option.")

                with t_cost:
                    st.caption("Indian cash-equity delivery. Rates are assumptions - verify against your broker/exchange.")
                    c1, c2, c3 = st.columns(3)
                    cap = c1.number_input("Weekly capital pool (₹)", 1000.0, 1e9,
                                          float(setting("weekly_capital", D.weekly_capital)), 10_000.0)
                    brk = c2.number_input("Brokerage rate", 0.0, 0.05,
                                          float(setting("brokerage_rate", D.brokerage_rate)), 1e-4, format="%.6f")
                    brk_cap = c3.number_input("Brokerage cap per order (₹, 0 = none)", 0.0, 1e5,
                                              float(setting("brokerage_cap", D.brokerage_cap)), 10.0)
                    stt_b = c1.number_input("STT buy rate", 0.0, 0.01,
                                            float(setting("stt_buy_rate", D.stt_buy_rate)), 1e-4, format="%.6f")
                    stt_s = c2.number_input("STT sell rate", 0.0, 0.01,
                                            float(setting("stt_sell_rate", D.stt_sell_rate)), 1e-4, format="%.6f")
                    exch = c3.number_input("Exchange txn rate", 0.0, 0.01,
                                           float(setting("exchange_txn_rate", D.exchange_txn_rate)), 1e-6, format="%.7f")
                    sebi = c1.number_input("SEBI turnover rate", 0.0, 0.01,
                                           float(setting("sebi_turnover_rate", D.sebi_turnover_rate)), 1e-6, format="%.7f")
                    stamp = c2.number_input("Stamp duty (buy) rate", 0.0, 0.01,
                                            float(setting("stamp_duty_buy_rate", D.stamp_duty_buy_rate)), 1e-5, format="%.6f")
                    gst = c3.number_input("GST rate", 0.0, 1.0,
                                          float(setting("gst_rate", D.gst_rate)), 0.01)
                    dp = c1.number_input("DP charge per sell (₹)", 0.0, 500.0,
                                         float(setting("dp_charge_per_sell", D.dp_charge_per_sell)), 0.1)
                    idle_rate_pct = c2.number_input(
                        "Idle capital interest (% p.a.)", 0.0, 30.0,
                        float(setting("idle_interest_rate", D.idle_interest_rate)) * 100.0, 0.1,
                        help="Annual rate accrued daily (rate / 365). Mon-Fri: undeployed cash, and sale proceeds "
                             "from the sell date to Friday. Sat-Sun: the whole week-end capital (incl. profit/loss). "
                             "Added to weekly PnL and compounded into next week's capital.")
                    compound_wk_cap = st.checkbox(
                        "Compound weekly capital (rebase on both profit and loss)",
                        value=bool(setting("compound_weekly_capital", D.compound_weekly_capital)),
                        help="When enabled, each week's capital base is rebased to prior base capital + prior week net PnL (both gains and losses).")

                # Keep all four actions on one line. Run Analysis retains the app's
                # primary red styling; the utility actions use Indigo and Emerald.
                st.markdown(
                    fasta_css.ACTION_BUTTON,
                    unsafe_allow_html=True,
                )
                cache_col, revert_col, save_col, run_col = st.columns(4)
                with cache_col:
                    clear_cache_clicked = st.form_submit_button(
                        "🧹 Clear Cache", type="secondary", key="fasta_clear_cache", **_W
                    )
                with revert_col:
                    revert_clicked = st.form_submit_button(
                        "↩ Revert Settings", type="secondary", key="fasta_revert_settings", **_W
                    )
                with save_col:
                    save_clicked = st.form_submit_button(
                        "💾 Save Settings", type="secondary", key="fasta_save_settings", **_W
                    )
                with run_col:
                    submitted = st.form_submit_button(
                        "▶ Run Analysis", type="primary", key="fasta_run_analysis", **_W
                    )

        if st.session_state.pop("fasta_revert_notice", False):
            st.success("Reverted to the last saved FASTA settings.")
        if revert_clicked:
            st.session_state["fasta_revert_pending"] = True
            st.rerun()

        p = Params(
            start_date=start.isoformat(),
            cutoff_date="" if cutoff <= NO_CUTOFF else cutoff.isoformat(),
            restrict_tickers=tuple(held) if (restrict and held) else (),
            confidence_cutoff=conf, entry_stoploss_gtt_multiplier=entry_mult,
            exit_day_mult=exit_day_mult, stop_loss_pct=stop, gap_aware_stop=gap,
            equal_weight_basket=eq_basket, strategies=tuple(strategies),
            allocation_decay=alloc_decay, win_ratio_prior=win_prior,
            market_cap_allocation_pct=market_cap_allocation_pct,
            portfolio_halt_pct=halt, min_history=int(min_hist), decay_factor=decay,
            exclude_tickers=_parse_symbols(exclude_text),
            market_caps=tuple(caps_sel),
            min_market_cap_amt=float(amt_val) if amt_on else None,
            min_fii_hold_pct=float(fii_val) if fii_on else None,
            min_public_hold_pct=float(pub_val) if pub_on else None,
            weekly_capital=cap, brokerage_rate=brk, brokerage_cap=brk_cap,
            stt_buy_rate=stt_b, stt_sell_rate=stt_s, exchange_txn_rate=exch,
            sebi_turnover_rate=sebi, stamp_duty_buy_rate=stamp, gst_rate=gst, dp_charge_per_sell=dp, idle_interest_rate=idle_rate_pct / 100.0,
            compound_weekly_capital=bool(compound_wk_cap),
            advance_days=int(advance_days_ui))

        if save_clicked:
            settings_payload = asdict(p)
            settings_payload["restrict_to_portfolio"] = bool(restrict)
            if _save_settings(**settings_payload):
                st.success(f"Settings saved to {SETTINGS_FILE}. You can manually edit this JSON file to reverse or adjust values.")
            else:
                st.error(f"Could not save FASTA settings to {SETTINGS_FILE}.")
        return p, submitted, clear_cache_clicked
