package single;

import java.time.LocalDate;

/**
 * Fund (cash) + TradeLedger (quantity) + PriceTable (close).
 * Holding value on any day is NOT stored: it is ledger quantity x price-table close.
 */
public final class Portfolio {
    private final Fund fund;
    private final TradeLedger ledger;
    private final PriceTable prices;
    private final double tcRate;
    private final boolean fractional;

    public Portfolio(Fund fund, TradeLedger ledger, PriceTable prices, double tcRate, boolean fractional) {
        this.fund = fund; this.ledger = ledger; this.prices = prices;
        this.tcRate = tcRate; this.fractional = fractional;
    }

    public Fund fund() { return fund; }
    public TradeLedger ledger() { return ledger; }

    /** Buys at most what the fund can afford (price + costs). Returns null if nothing could be bought. */
    public Trade buy(LocalDate d, double wantedQty, double px, String reason, Signal s) {
        double affordable = fund.balance() / (px * (1.0 + tcRate));
        if (!fractional) affordable = Math.floor(affordable);
        double q = Math.min(wantedQty, affordable);
        if (q <= 0) return null;
        double fees = q * px * tcRate;
        fund.withdraw(d, q * px + fees, String.format("BUY %s @ %.2f", fmtQty(q), px));
        return ledger.record(d, Trade.Side.BUY, q, px, fees, reason, s);
    }

    /** Sells at most what is held. Returns null if nothing could be sold. */
    public Trade sell(LocalDate d, double wantedQty, double px, String reason, Signal s) {
        double q = Math.min(wantedQty, ledger.qty());
        if (q <= 0) return null;
        double fees = q * px * tcRate;
        fund.deposit(d, q * px - fees, String.format("SELL %s @ %.2f", fmtQty(q), px));
        return ledger.record(d, Trade.Side.SELL, q, px, fees, reason, s);
    }

    private String fmtQty(double q) { return fractional ? String.format("%.4f", q) : String.format("%.0f", q); }

    // ----- derived, date-driven views -----
    public double qty(LocalDate d) { return ledger.qtyAsOf(d); }
    public double cash(LocalDate d) { return fund.balanceAsOf(d); }
    public double holdingValue(LocalDate d) { return ledger.qtyAsOf(d) * prices.close(d); }
    public double equity(LocalDate d) { return cash(d) + holdingValue(d); }

    public double investedFrac(LocalDate d) {
        double eq = equity(d);
        return eq == 0 ? 0 : holdingValue(d) / eq;
    }

    public double cashFrac(LocalDate d) {
        double eq = equity(d);
        return eq == 0 ? 0 : cash(d) / eq;
    }
}
