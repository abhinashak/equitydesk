package single;

import stoploss.Config;
import stoploss.ExitSchedule;

import java.time.LocalDate;
import java.util.*;

/**
 * Daily loop (replaces the recursive CTEs):
 *   session t open : execute the order created by yesterday's signal (exit, or GTT re-entry w/ gap logic)
 *   session t close: compute SMA50 / rung, ask EntryEngine for a re-entry, else check for a deeper exit rung
 */
public final class Backtest {

    public record Daily(LocalDate date, double close, double sma50, double peak1y, double bottom1y,
                        int rung, double targetShare, double qty, double cash, double holdingValue,
                        double equity, double investedFrac, double cashFrac) { }

    public record Result(Config cfg, PriceTable prices, Portfolio portfolio, GTTEngine gtt, List<Daily> daily) { }

    private record Order(Trade.Side side, double shareDelta, double refPx, String reason,
                         Signal signal, GTTEngine.GttOrder gtt) { }

    public static Result run(Config cfg, PriceTable prices) {
        Fund fund = new Fund();
        TradeLedger ledger = new TradeLedger();
        Portfolio pf = new Portfolio(fund, ledger, prices, cfg.tcRate(), cfg.allowFractionalQty());
        EntryEngine entry = new EntryEngine(cfg.cooldownDays(), cfg.cooldownOverridePct());
        GTTEngine gtt = new GTTEngine(cfg.gttFillMode());

        int n = prices.size();
        List<Daily> daily = new ArrayList<>(n);
        int maxRung = 0;
        double targetShare = 1.0;
        Order pending = null;

        for (int i = 0; i < n; i++) {
            Bar bar = prices.get(i);
            int rn = i + 1;
            LocalDate d = bar.date();

            // ---- 1. session execution ----
            if (i == 0) {
                fund.deposit(d, cfg.initCapital(), "Initial capital");
                double q = cfg.initCapital() / bar.close();
                pf.buy(d, cfg.allowFractionalQty() ? q : Math.floor(q), bar.close(), "INITIAL_BUY", null);
            } else if (pending != null) {
                execute(cfg, pf, gtt, pending, bar);
                pending = null;
            }

            // ---- 2. indicators at the close ----
            double sma = bar.sma50();
            double peak = -Double.MAX_VALUE, bottom = Double.MAX_VALUE;
            for (int k = Math.max(0, i - cfg.rollingYrLen() + 1); k <= i; k++) {
                peak = Math.max(peak, prices.get(k).close());
                bottom = Math.min(bottom, prices.get(k).close());
            }
            boolean below = !Double.isNaN(sma) && bar.close() < sma;
            double diff = below ? (sma - bar.close()) / sma : 0.0;
            int rawRung = below ? ExitSchedule.rungFor(diff) : 0;

            // ---- 3. signal for the next session ----
            if (i > 0) {
                double prevClose = prices.get(i - 1).close();
                double gap = prevClose == 0 ? 0.0 : (bar.open() - prevClose) / prevClose;
                Optional<EntryEngine.Trigger> trig = entry.check(bar, rn, targetShare);

                if (trig.isPresent()) {
                    EntryEngine.Trigger t = trig.get();
                    double delta = 1.0 - targetShare;
                    Signal sig = new Signal(d, rn, bar.close(), sma, diff, maxRung, t.entryPx(), gap, t.triggerPx(), delta, 1.0);
                    String reason = entry.reasonFor(t);
                    GTTEngine.GttOrder g = gtt.set(d, t.triggerPx(), delta, reason);
                    pending = new Order(Trade.Side.BUY, delta, t.triggerPx(), reason, sig, g);
                    entry.reset();               // GTT fired -> clear entry price + exit counter
                    maxRung = 0;
                    targetShare = 1.0;
                } else if (below && rawRung > maxRung) {
                    double newShare = ExitSchedule.invShare(rawRung);
                    double delta = newShare - targetShare;
                    entry.arm(bar.close(), rn);  // ratchet the re-entry price down with every deeper rung
                    maxRung = rawRung;
                    Signal sig = new Signal(d, rn, bar.close(), sma, diff, rawRung, bar.close(), gap, null, delta, newShare);
                    pending = new Order(Trade.Side.SELL, delta, bar.close(), "SMA50_STEP_R" + rawRung, sig, null);
                    targetShare = newShare;
                }
            }

            // ---- 4. end-of-day snapshot, derived from fund + ledger + price table ----
            daily.add(new Daily(d, bar.close(), sma, peak, bottom, maxRung, targetShare,
                    pf.qty(d), pf.cash(d), pf.holdingValue(d), pf.equity(d), pf.investedFrac(d), pf.cashFrac(d)));
        }
        return new Result(cfg, prices, pf, gtt, daily);
    }

    private static void execute(Config cfg, Portfolio pf, GTTEngine gtt, Order o, Bar bar) {
        double fill;
        if (o.gtt() != null) fill = gtt.fillPrice(o.gtt(), bar);                         // GTT incl. gap-up logic
        else fill = cfg.exitFillMode() == Config.ExitFillMode.NEXT_OPEN ? bar.open() : o.refPx();

        double raw = Math.abs(o.shareDelta()) * 100.0 * cfg.fixedTradeAmt() / fill;       // 1% = fixedTradeAmt
        double qty = cfg.allowFractionalQty() ? raw : Math.floor(raw);

        if (o.side() == Trade.Side.BUY) pf.buy(bar.date(), qty, fill, o.reason(), o.signal());
        else pf.sell(bar.date(), qty, fill, o.reason(), o.signal());
        if (o.gtt() != null) gtt.markFilled(o.gtt(), bar.date(), fill);
    }
}
