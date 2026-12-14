package single;

import java.time.LocalDate;

/** One ledger line: quantity, date and traded price are the facts; everything else is derived. */
public record Trade(int id, LocalDate date, Side side, double qty, double price, double fees,
                    String reason, Signal signal) {

    public enum Side { BUY, SELL }

    public double gross() { return qty * price; }

    public double signedQty() { return side == Side.BUY ? qty : -qty; }

    /** Cash effect on the fund (negative for buys). */
    public double cashImpact() { return side == Side.BUY ? -(gross() + fees) : gross() - fees; }
}
