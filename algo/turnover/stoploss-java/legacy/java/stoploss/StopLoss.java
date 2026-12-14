package stoploss;

import java.util.*;

/**
 * The stop-loss rule for ONE series (a stock, or the portfolio NAV).
 *   close    : deeper SMA50 rung -> set a sell at that close; recovery -> flag a buy-back
 *   open     : buy back, unless a waiting sell triggers at the open
 *   intraday : a sell fills when the low reaches its trigger
 */
final class StopLoss {
    private record Order(double triggerPx, double exposure) { }
    record Fill(double px, double exposure) { }

    private final int cooldownDays;
    private final double overridePct;
    private final List<Order> orders = new ArrayList<>();
    private double exposure = 1.0;      // fraction of the full position that should be held now
    private int maxRung, exitDay;
    private double exitPx;
    private boolean buyBack;

    StopLoss(Config cfg) { cooldownDays = cfg.cooldownDays(); overridePct = cfg.cooldownOverridePct(); }

    double exposure() { return exposure; }

    /** @return true if the full position is bought back at this open. */
    boolean open(double openPx) {
        if (!buyBack) return false;
        buyBack = false;
        if (orders.stream().anyMatch(o -> openPx <= o.triggerPx())) return false;   // selling today, no buy
        orders.clear();
        exposure = 1.0;
        maxRung = 0;
        return true;
    }

    List<Fill> intraday(double low) {
        List<Fill> fills = new ArrayList<>();
        for (Iterator<Order> it = orders.iterator(); it.hasNext(); ) {
            Order o = it.next();
            if (low > o.triggerPx()) continue;
            exposure = o.exposure();
            fills.add(new Fill(o.triggerPx(), o.exposure()));
            it.remove();
        }
        return fills;
    }

    /** Portfolio level: there is no NAV order to rest in the market, so apply what was set at the next open. */
    boolean applyAtOpen() {
        if (orders.isEmpty()) return false;
        exposure = orders.get(orders.size() - 1).exposure();
        orders.clear();
        return true;
    }

    void close(int day, double close, double high, double sma50) {
        if (maxRung > 0) {
            boolean override = close > exitPx * (1 + overridePct);
            boolean cooled = day - exitDay >= cooldownDays && high >= exitPx;
            if (override || cooled) { buyBack = true; return; }
        }
        if (Double.isNaN(sma50) || close >= sma50) return;
        int rung = ExitSchedule.rungFor((sma50 - close) / sma50);
        if (rung <= maxRung) return;
        maxRung = rung;
        exitPx = close;
        exitDay = day;
        orders.add(new Order(close, ExitSchedule.invShare(rung)));
    }
}