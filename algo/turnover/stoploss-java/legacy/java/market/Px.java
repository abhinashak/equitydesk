package market;

/** One daily bar plus the SMA50 (NaN until 50 closes exist). Shared by every stage. */
public record Px(double open, double high, double low, double close, double sma50) { }
