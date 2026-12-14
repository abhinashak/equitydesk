package single;

import stoploss.Config;

import java.time.LocalDate;
import java.util.*;
import java.util.stream.Collectors;

import static stoploss.utils.Tables.*;

/** The SELECT statements of the SQL file, as tables. */
public final class Reports {
    private Reports() { }

    private record YearStats(int yr, int days, double startEq, double endEq, double stepRet, double benchRet,
                             double stepDd, double benchDd, double avgInv, double minInv, double avgCash,
                             long exits, long entries) { }

    private static List<YearStats> yearStats(Backtest.Result r) {
        Map<Integer, List<Backtest.Daily>> byYear = r.daily().stream()
                .collect(Collectors.groupingBy(x -> x.date().getYear(), TreeMap::new, Collectors.toList()));
        List<YearStats> out = new ArrayList<>();
        for (var e : byYear.entrySet()) {
            List<Backtest.Daily> l = e.getValue();
            Backtest.Daily first = l.get(0), last = l.get(l.size() - 1);
            double runE = -Double.MAX_VALUE, runB = -Double.MAX_VALUE, ddE = 0, ddB = 0;
            double sumInv = 0, minInv = Double.MAX_VALUE, sumCash = 0;
            for (Backtest.Daily d : l) {
                runE = Math.max(runE, d.equity());  ddE = Math.min(ddE, d.equity() / runE - 1.0);
                runB = Math.max(runB, d.close());   ddB = Math.min(ddB, d.close() / runB - 1.0);
                sumInv += d.investedFrac(); minInv = Math.min(minInv, d.investedFrac()); sumCash += d.cashFrac();
            }
            int yr = e.getKey();
            long ex = r.portfolio().ledger().trades().stream()
                    .filter(t -> t.date().getYear() == yr && t.signal() != null && t.side() == Trade.Side.SELL).count();
            long en = r.portfolio().ledger().trades().stream()
                    .filter(t -> t.date().getYear() == yr && t.signal() != null && t.side() == Trade.Side.BUY).count();
            out.add(new YearStats(yr, l.size(), first.equity(), last.equity(),
                    last.equity() / first.equity() - 1.0, last.close() / first.close() - 1.0, ddE, ddB,
                    sumInv / l.size(), minInv, sumCash / l.size(), ex, en));
        }
        return out;
    }

    public static void config(Config c) {
        List<String[]> rows = new ArrayList<>();
        rows.add(new String[]{"symbol", c.symbol()});
        rows.add(new String[]{"sma_len / rolling_yr_len", c.smaLen() + " / " + c.rollingYrLen()});
        rows.add(new String[]{"cooldown_days", String.valueOf(c.cooldownDays())});
        rows.add(new String[]{"cooldown_override_pct", f2(c.cooldownOverridePct() * 100) + " %"});
        rows.add(new String[]{"gtt_fill_mode", c.gttFillMode().name()});
        rows.add(new String[]{"exit_fill_mode", c.exitFillMode().name()});
        rows.add(new String[]{"fixed_trade_amt (per 1%)", n0(c.fixedTradeAmt())});
        rows.add(new String[]{"allow_fractional_qty", String.valueOf(c.allowFractionalQty())});
        rows.add(new String[]{"init_capital", n0(c.initCapital())});
        rows.add(new String[]{"tc_rate", String.format("%.5f", c.tcRate())});
        print("CONFIG", "LL", new String[]{"parameter", "value"}, rows);
    }

    /** sl_by_year */
    public static void byYear(Backtest.Result r) {
        List<String[]> rows = new ArrayList<>();
        for (YearStats y : yearStats(r))
            rows.add(new String[]{String.valueOf(y.yr), f1(y.stepRet * 100), f1(y.benchRet * 100),
                    f1((y.stepRet - y.benchRet) * 100), f1(y.stepDd * 100), f1(y.benchDd * 100),
                    f1(y.avgInv * 100), f1(y.minInv * 100)});
        print("SL_BY_YEAR", "RRRRRRRR",
                new String[]{"yr", "step_ret_pct", "bench_ret_pct", "diff_pts", "step_dd_pct", "bench_dd_pct",
                        "avg_inv_pct", "min_inv_pct"}, rows);
    }

    /** sl_yearly_report */
    public static void yearly(Backtest.Result r) {
        List<String[]> rows = new ArrayList<>();
        for (YearStats y : yearStats(r))
            rows.add(new String[]{String.valueOf(y.yr), String.valueOf(y.days), n2(y.startEq), n2(y.endEq),
                    f2(y.stepRet * 100), f2(y.benchRet * 100), f2((y.stepRet - y.benchRet) * 100),
                    f2(y.stepDd * 100), f2(y.benchDd * 100), f1(y.avgInv * 100), f1(y.minInv * 100),
                    f1(y.avgCash * 100), String.valueOf(y.exits), String.valueOf(y.entries)});
        print("SL_YEARLY_REPORT", "RRRRRRRRRRRRRR",
                new String[]{"yr", "days", "start_eq", "end_eq", "step_ret_pct", "bench_ret_pct", "alpha_pts",
                        "step_max_dd", "bench_max_dd", "avg_inv", "min_inv", "avg_cash", "exits", "entries"}, rows);
    }

    /** sl_entry_exit_log */
    public static void entryExitLog(Backtest.Result r) {
        Map<LocalDate, Backtest.Daily> byDate = new HashMap<>();
        r.daily().forEach(d -> byDate.put(d.date(), d));
        List<String[]> rows = new ArrayList<>();
        for (Trade t : r.portfolio().ledger().trades()) {
            Signal s = t.signal();
            if (s == null) continue;                                   // skip the initial buy
            Bar b = r.prices().bar(t.date());
            Backtest.Daily d = byDate.get(t.date());
            boolean buy = t.side() == Trade.Side.BUY;
            rows.add(new String[]{t.date().toString(), s.date().toString(), r.cfg().symbol(),
                    buy ? "ENTRY" : "EXIT", t.reason(), f2(s.close()),
                    f2(s.triggerPx()), buy ? f2(t.price()) : "", f2(b.open()), f2(b.close()),
                    f2(s.overnightGapPct() * 100), f2(s.sma50()), f2(s.diffFromSma() * 100),
                    String.valueOf(s.rung()), f2(s.lastExitPx()), f1(Math.abs(s.shareDelta()) * 100),
                    f1(s.targetShare() * 100), f2(d.peak1y()), f2(d.bottom1y())});
        }
        print("SL_ENTRY_EXIT_LOG", "LLLLLRRRRRRRRRRRRRR",
                new String[]{"exec_date", "signal_date", "symbol", "action", "reason", "signal_close", "gtt_trigger",
                        "gtt_fill", "exec_open", "exec_close", "sig_gap_pct", "sma50", "diff_pct", "rung",
                        "last_exit_px", "traded_pct", "held_inv_pct", "1y_peak", "1y_bottom"}, rows);
    }

    /** Final query of the SQL file: per-trade statement for a date window, scaled to a reference capital. */
    public static void tradeStatement(Backtest.Result r, LocalDate from, LocalDate to, double refCapital) {
        double scale = refCapital / r.cfg().initCapital();
        Map<Integer, double[]> pnl = reentryPnl(r);              // whole ledger, so exits before 'from' count
        List<String[]> rows = new ArrayList<>();
        for (Trade t : r.portfolio().ledger().trades()) {
            if (t.signal() == null || t.date().isBefore(from) || t.date().isAfter(to)) continue;
            LocalDate d = t.date();
            double eq = r.portfolio().equity(d);
            double inv = r.portfolio().holdingValue(d);
            double[] p = pnl.get(t.id());                        // null on exits
            rows.add(new String[]{d.toString(), t.signal().date().toString(),
                    t.side() == Trade.Side.BUY ? "ENTRY" : "EXIT", t.reason(),
                    f1(Math.abs(t.signal().shareDelta()) * 100), f2(t.price()),
                    n0(eq * scale), n0(t.gross() * scale), f1(inv / eq * 100), n0(inv * scale),
                    n0(r.portfolio().cash(d) * scale),
                    p == null ? "" : n0(p[0] * scale), p == null ? "" : f2(p[1])});
        }

        print("TRADE STATEMENT " + from + " .. " + to + "  (scaled to capital " + n0(refCapital) + ")",
                "LLLLRRRRRRRRR",
                new String[]{"exec_date", "signal_date", "action", "reason", "tranche_pct", "fill_px",
                        "portfolio_val", "traded_amt", "invested_pct", "invested_val", "cash_held",
                        "reentry_pnl", "reentry_pnl_pct"}, rows);
    }

    /** Raw ledger: quantity, date, traded price (+ running position). */
    public static void ledger(Backtest.Result r, LocalDate from, LocalDate to) {
        List<String[]> rows = new ArrayList<>();
        for (Trade t : r.portfolio().ledger().trades()) {
            if (t.date().isBefore(from) || t.date().isAfter(to)) continue;
            rows.add(new String[]{String.valueOf(t.id()), t.date().toString(), t.side().name(),
                    String.format("%,.0f", t.qty()), f2(t.price()), n2(t.gross()), n2(t.fees()),
                    String.format("%,.0f", r.portfolio().qty(t.date())), t.reason()});
        }
        print("TRADE LEDGER " + from + " .. " + to, "RLLRRRRRL",
                new String[]{"#", "date", "side", "qty", "price", "gross", "fees", "position_after", "reason"}, rows);
    }

    /** Fund statement: DEPOSIT / WITHDRAW with running balance. */
    public static void fund(Fund f, LocalDate from, LocalDate to) {
        List<String[]> rows = new ArrayList<>();
        for (Fund.Entry e : f.entries()) {
            if (e.date().isBefore(from) || e.date().isAfter(to)) continue;
            rows.add(new String[]{String.valueOf(e.id()), e.date().toString(), e.type().name(),
                    n2(e.amount()), n2(e.balance()), e.note()});
        }
        print("FUND STATEMENT " + from + " .. " + to, "RLLRRL",
                new String[]{"#", "date", "type", "amount", "balance", "note"}, rows);
    }

    /** GTT order book with gap-up visibility. */
    public static void gttBook(GTTEngine g) {
        List<String[]> rows = new ArrayList<>();
        for (GTTEngine.GttOrder o : g.book())
            rows.add(new String[]{String.valueOf(o.id), o.signalDate.toString(), o.reason, f2(o.triggerPx),
                    f1(o.shareDelta * 100), o.status.name(),
                    o.fillDate == null ? "" : o.fillDate.toString(), f2(o.fillPx),
                    o.fillPx == null ? "" : (o.gapped() ? "GAP-UP +" + f2((o.fillPx / o.triggerPx - 1) * 100) + "%" : "")});
        print("GTT ORDER BOOK", "RLLRRLLRL",
                new String[]{"#", "set_on", "reason", "trigger_px", "size_pct", "status", "filled_on", "fill_px", "gap"}, rows);
    }

    public static void summary(Backtest.Result r) {
        Backtest.Daily first = r.daily().get(0), last = r.daily().get(r.daily().size() - 1);
        double stepRet = last.equity() / first.equity() - 1, benchRet = last.close() / first.close() - 1;
        List<String[]> rows = new ArrayList<>();
        rows.add(new String[]{"period", first.date() + " .. " + last.date()});
        rows.add(new String[]{"final equity", n0(last.equity())});
        rows.add(new String[]{"strategy return %", f2(stepRet * 100)});
        rows.add(new String[]{"buy & hold return %", f2(benchRet * 100)});
        rows.add(new String[]{"trades (incl. initial buy)", String.valueOf(r.portfolio().ledger().trades().size())});
        rows.add(new String[]{"final qty / cash", String.format("%,.0f", last.qty()) + " / " + n0(last.cash())});
        print("SUMMARY", "LL", new String[]{"metric", "value"}, rows);
    }

    private static Map<Integer, double[]> reentryPnl(Backtest.Result r) {
        Map<Integer, double[]> out = new HashMap<>();
        double soldQty = 0, soldNet = 0;
        for (Trade t : r.portfolio().ledger().trades()) {
            if (t.side() == Trade.Side.SELL) {
                soldQty += t.qty();
                soldNet += t.cashImpact();            // proceeds after fees
            } else if (soldQty > 0) {
                double buyBack = soldQty * (t.price() + t.fees() / t.qty());
                out.put(t.id(), new double[]{soldNet - buyBack, (soldNet / buyBack - 1) * 100});
                soldQty = 0;
                soldNet = 0;
            }
        }
        return out;
    }
}
