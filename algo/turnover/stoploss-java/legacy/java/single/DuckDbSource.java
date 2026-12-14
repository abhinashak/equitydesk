package single;

import stoploss.Config;

import core.DbUtils;

import java.sql.*;
import java.time.LocalDate;
import java.util.*;

/**
 * DuckDB access:
 *   1. open the connection
 *   2. runScript("sql/all.sql")  -> creates the views the SQL strategy expects (ip_params, ...)
 *   3. read prices from benchmark_prices / ticker_prices_extended, params from ip_params
 */
public final class DuckDbSource implements AutoCloseable {
    private final Connection con;

    /** dbPath == null -> in-memory database (views over parquet files are re-created by sql/all.sql each run). */
    public DuckDbSource(String dbPath, boolean readOnly) throws SQLException {
        this.con = DbUtils.getConnection();
    }



    /** scope = 'market': benchmark_prices filtered on nse_symbol or Ticker. */
    public PriceTable market(String symbol, boolean closeOnly) throws SQLException {
        return prices("benchmark_prices", symbol, closeOnly);
    }

    /** scope = 'stock': ticker_prices_extended filtered on nse_symbol or Ticker. */
    public PriceTable stock(String symbol, boolean closeOnly) throws SQLException {
        return prices("ticker_prices_extended", symbol, closeOnly);
    }

    private PriceTable prices(String table, String symbol, boolean closeOnly) throws SQLException {
        String q = """
            WITH px AS (
                SELECT CAST(Date AS DATE) AS d, Open AS o, High AS h, Low AS l, Close AS c
                FROM %s
                WHERE (nse_symbol = ? OR Ticker = ?) AND Close > 0
                QUALIFY row_number() OVER (PARTITION BY CAST(Date AS DATE) ORDER BY Close DESC) = 1
            ), ind AS (                                   -- SMA50 over the full history
                SELECT *, CASE WHEN count(*) OVER w = 50 THEN avg(c) OVER w END AS sma50
                FROM px
                WINDOW w AS (ORDER BY d ROWS BETWEEN 49 PRECEDING AND CURRENT ROW)
            )
            SELECT d,
                   CASE WHEN o > 0 THEN o ELSE c END                 AS o,
                   greatest(h, CASE WHEN o > 0 THEN o ELSE c END, c) AS h,
                   least(nullif(l, 0), CASE WHEN o > 0 THEN o ELSE c END, c) AS l,
                   c, sma50
            FROM ind
            WHERE d >= (SELECT start_date FROM ip_params LIMIT 1)   -- filter last
            ORDER BY d
            """.formatted(table);
        List<Bar> bars = new ArrayList<>();
        try (PreparedStatement ps = con.prepareStatement(q)) {
            ps.setString(1, symbol);
            ps.setString(2, symbol);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    LocalDate d = toDate(rs.getObject(1));
                    double c = rs.getDouble(5);
                    double sma = rs.getDouble(6);
                    if (rs.wasNull()) sma = Double.NaN;
                    bars.add(closeOnly ? new Bar(d, c, c, c, c, sma)
                            : new Bar(d, rs.getDouble(2), rs.getDouble(3), rs.getDouble(4), c, sma));
                }
            }
        }
        if (bars.isEmpty())
            throw new SQLException("No rows in " + table + " for symbol '" + symbol + "'. Available: " + sampleSymbols(table));
        return new PriceTable(bars);
    }

    private String sampleSymbols(String table) {
        List<String> s = new ArrayList<>();
        try (Statement st = con.createStatement();
             ResultSet rs = st.executeQuery("SELECT DISTINCT nse_symbol, Ticker FROM " + table + " ORDER BY 1 LIMIT 15")) {
            while (rs.next()) s.add(rs.getString(1) + " / " + rs.getString(2));
        } catch (SQLException ignored) { }
        return s.toString();
    }

    /** ip_params (created by all.sql) -> init_capital, cost_bps, stt_rate. Falls back to Config defaults if absent. */
    public Config applyParams(Config cfg) throws SQLException {
        try (Statement st = con.createStatement();
             ResultSet ex = st.executeQuery("SELECT count(*) FROM information_schema.tables WHERE lower(table_name) = 'ip_params'")) {
            ex.next();
            if (ex.getInt(1) == 0) {
                System.out.println("[params] ip_params not found (does sql/all.sql create it?) -> using Config defaults");
                return cfg;
            }
        }
        try (Statement st = con.createStatement();
             ResultSet rs = st.executeQuery("SELECT init_capital, cost_bps, stt_rate FROM ip_params LIMIT 1")) {
            if (!rs.next()) throw new SQLException("ip_params is empty");
            System.out.println("[params] loaded from ip_params");
            return cfg.withInitCapital(rs.getDouble(1)).withCosts(rs.getDouble(2), rs.getDouble(3));
        }
    }

    private static LocalDate toDate(Object o) {
        if (o instanceof java.sql.Date d) return d.toLocalDate();
        if (o instanceof Timestamp t) return t.toLocalDateTime().toLocalDate();
        if (o instanceof LocalDate l) return l;
        return LocalDate.parse(o.toString().substring(0, 10));
    }

    @Override public void close() throws SQLException { con.close(); }
}
