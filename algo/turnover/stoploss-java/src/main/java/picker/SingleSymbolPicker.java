package picker;

import market.Px;

import java.time.LocalDate;
import java.util.Map;
import java.util.NavigableMap;
import java.util.TreeMap;

/** Any single ticker held at 100% from its first trading day on or after 'from'. */
public final class SingleSymbolPicker implements TickerPicker {
    private final String symbol;
    private final NavigableMap<LocalDate, Px> series;

    public SingleSymbolPicker(String symbol, NavigableMap<LocalDate, Px> series) {
        this.symbol = symbol;
        this.series = series;
    }

    @Override
    public NavigableMap<LocalDate, Map<String, Double>> rebalances(LocalDate from, LocalDate to) {
        LocalDate start = series.ceilingKey(from != null ? from : LocalDate.of(1900, 1, 1));
        if (start == null || (to != null && start.isAfter(to)))
            throw new IllegalArgumentException("No prices for " + symbol + " in that window");
        return new TreeMap<>(Map.of(start, Map.of(symbol, 100.0)));
    }
}
