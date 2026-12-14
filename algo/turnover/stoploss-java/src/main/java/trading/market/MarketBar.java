package trading.market;

/** Daily OHLC observation and trailing 50-session close average. */
public record MarketBar(double open, double high, double low, double close, double sma50) { }
