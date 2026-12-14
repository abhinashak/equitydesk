package single;

import java.time.LocalDate;

public record Bar(LocalDate date, double open, double high, double low, double close, double sma50) {
    public static Bar closeOnly(LocalDate d, double close) { return new Bar(d, close, close, close, close, Double.NaN); }
}
