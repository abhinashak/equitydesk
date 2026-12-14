package trading.market;

import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.LocalDate;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.NavigableMap;
import java.util.TreeMap;

/**
 * Reads the externally-owned ticker_prices_extended and benchmark_prices views.
 * This class deliberately has no DDL, no bootstrap SQL, and no connection ownership:
 * the caller supplies and closes the JDBC connection.
 */
public final class DuckDbMarketDataSource implements MarketDataSource {
    private static final String STOCK_VIEW = "ticker_prices_extended";
    private static final String BENCHMARK_VIEW = "benchmark_prices";
    private final Connection connection;

    public DuckDbMarketDataSource(Connection connection) {
        this.connection = java.util.Objects.requireNonNull(connection, "connection");
    }

    @Override
    public Map<String, NavigableMap<LocalDate, MarketBar>> load(Series series, Collection<String> symbols)
            throws SQLException {
        java.util.Objects.requireNonNull(series, "series");
        if (symbols == null || symbols.isEmpty()) return Map.of();

        // Table names are selected only from this closed enum; symbols remain bound parameters.
        String view = series == Series.STOCKS ? STOCK_VIEW : BENCHMARK_VIEW;
        var requested = symbols.stream().filter(java.util.Objects::nonNull)
                .map(s -> s.trim().toUpperCase(Locale.ROOT)).filter(s -> !s.isEmpty())
                .distinct().sorted().toList();
        if (requested.isEmpty()) return Map.of();

        String placeholders = String.join(",", java.util.Collections.nCopies(requested.size(), "?"));
        String sql = """
            WITH raw AS (
                SELECT upper(coalesce(nullif(trim(nse_symbol), ''), trim(Ticker))) AS sym,
                       CAST(Date AS DATE) AS d, Open AS o, High AS h, Low AS l, Close AS c
                FROM %s
                WHERE Close > 0
                  AND upper(coalesce(nullif(trim(nse_symbol), ''), trim(Ticker))) IN (%s)
                QUALIFY row_number() OVER (PARTITION BY sym, d ORDER BY c DESC) = 1
            ), clean AS (
                SELECT sym, d, CASE WHEN o > 0 THEN o ELSE c END AS o,
                       h, nullif(l, 0) AS l, c
                FROM raw
            )
            SELECT sym, d, o, greatest(h, o, c), least(l, o, c), c,
                   CASE WHEN count(*) OVER w = 50 THEN avg(c) OVER w END AS sma50
            FROM clean
            WINDOW w AS (PARTITION BY sym ORDER BY d ROWS BETWEEN 49 PRECEDING AND CURRENT ROW)
            ORDER BY sym, d
            """.formatted(view, placeholders);

        Map<String, NavigableMap<LocalDate, MarketBar>> result = new LinkedHashMap<>();
        try (PreparedStatement statement = connection.prepareStatement(sql)) {
            for (int i = 0; i < requested.size(); i++) statement.setString(i + 1, requested.get(i));
            try (ResultSet rs = statement.executeQuery()) {
                while (rs.next()) {
                    String symbol = rs.getString("sym");
                    LocalDate date = rs.getDate("d").toLocalDate();
                    double sma50 = rs.getDouble("sma50");
                    if (rs.wasNull()) sma50 = Double.NaN;
                    result.computeIfAbsent(symbol, ignored -> new TreeMap<>()).put(date,
                            new MarketBar(rs.getDouble("o"), rs.getDouble(4), rs.getDouble(5),
                                    rs.getDouble("c"), sma50));
                }
            }
        }
        Map<String, NavigableMap<LocalDate, MarketBar>> immutable = new LinkedHashMap<>();
        result.forEach((symbol, bars) -> immutable.put(symbol,
                java.util.Collections.unmodifiableNavigableMap(bars)));
        return java.util.Collections.unmodifiableMap(immutable);
    }
}
