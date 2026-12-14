package single;

import java.time.LocalDate;
import java.util.*;

/** Append-only list of trades. Position on any date = sum of signed quantities up to that date. */
public final class TradeLedger {
    private final List<Trade> trades = new ArrayList<>();
    private final TreeMap<LocalDate, Double> endOfDayQty = new TreeMap<>();
    private double qty;

    public Trade record(LocalDate date, Trade.Side side, double q, double price, double fees,
                        String reason, Signal signal) {
        Trade t = new Trade(trades.size() + 1, date, side, q, price, fees, reason, signal);
        qty += t.signedQty();
        trades.add(t);
        endOfDayQty.put(date, qty);
        return t;
    }

    public double qty() { return qty; }

    public double qtyAsOf(LocalDate d) {
        Map.Entry<LocalDate, Double> e = endOfDayQty.floorEntry(d);
        return e == null ? 0.0 : e.getValue();
    }

    public List<Trade> trades() { return Collections.unmodifiableList(trades); }
}
