package market;

import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.LocalDate;
import java.util.Collection;
import java.util.HashMap;
import java.util.Map;
import java.util.NavigableMap;
import java.util.TreeMap;
import java.util.stream.Collectors;

/** Daily prices (with SMA50) for stocks and for the benchmark. Used by all three stages. */
public final class PriceRepository {
    public static final String STOCKS = "ticker_prices_extended";
    public static final String BENCHMARKS = "benchmark_prices";

    private final Connection con;

    public PriceRepository(Connection con) { this.con = con; }

    /** SMA50 is computed over each symbol's full history; the backtest itself starts at the first rebalance. */
    public Map<String, NavigableMap<LocalDate, Px>> prices(String table, Collection<String> symbols) throws SQLException {
        Map<String, NavigableMap<LocalDate, Px>> out = new HashMap<>();
        if (symbols.isEmpty()) return out;
        String in = symbols.stream().map(s -> "'" + s.replace("'", "''") + "'").collect(Collectors.joining(","));
        String q = """
                WITH raw AS (
                    SELECT upper(coalesce(nullif(trim(nse_symbol), ''), trim(Ticker))) AS sym,
                           CAST(Date AS DATE) AS d, Open AS o, High AS h, Low AS l, Close AS c
                    FROM %s
                    WHERE Close > 0
                      AND upper(coalesce(nullif(trim(nse_symbol), ''), trim(Ticker))) IN (%s)
                    QUALIFY row_number() OVER (PARTITION BY sym, d ORDER BY c DESC) = 1
                ), clean AS (
                    SELECT sym, d, CASE WHEN o > 0 THEN o ELSE c END AS o, h, nullif(l, 0) AS l, c FROM raw
                )
                SELECT sym, d, o, greatest(h, o, c), least(l, o, c), c,
                       CASE WHEN count(*) OVER w = 50 THEN avg(c) OVER w END
                FROM clean
                WINDOW w AS (PARTITION BY sym ORDER BY d ROWS BETWEEN 49 PRECEDING AND CURRENT ROW)
                """.formatted(table, in);
        try (Statement st = con.createStatement(); ResultSet rs = st.executeQuery(q)) {
            while (rs.next()) {
                double sma = rs.getDouble(7);
                if (rs.wasNull()) sma = Double.NaN;
                out.computeIfAbsent(rs.getString(1), k -> new TreeMap<>()).put(LocalDate.parse(rs.getString(2)),
                        new Px(rs.getDouble(3), rs.getDouble(4), rs.getDouble(5), rs.getDouble(6), sma));
            }
        }
        return out;
    }

    /** The benchmark series (stage 3 signal). null if the symbol has no rows. */
    public NavigableMap<LocalDate, Px> benchmark(String symbol) throws SQLException {
        return prices(BENCHMARKS, java.util.List.of(symbol)).get(symbol);
    }
}
