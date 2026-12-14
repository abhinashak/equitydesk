package picker;

import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.NavigableMap;
import java.util.TreeMap;

/** The stock picker's SQL outputs: ip_reb (rebalance dates) and holdings_on(date) (weights). */
public final class IpRebPicker implements TickerPicker {
    private final Connection con;

    public IpRebPicker(Connection con) { this.con = con; }

    @Override
    public NavigableMap<LocalDate, Map<String, Double>> rebalances(LocalDate from, LocalDate to) throws SQLException {
        List<LocalDate> dates = new ArrayList<>();
        try (Statement st = con.createStatement();
             ResultSet rs = st.executeQuery("SELECT DISTINCT CAST(exec_dt AS DATE) FROM ip_reb ORDER BY 1")) {
            while (rs.next()) {
                LocalDate d = LocalDate.parse(rs.getString(1));
                if ((from == null || !d.isBefore(from)) && (to == null || !d.isAfter(to))) dates.add(d);
            }
        }
        NavigableMap<LocalDate, Map<String, Double>> out = new TreeMap<>();
        for (LocalDate d : dates) {
            Map<String, Double> weights = new TreeMap<>();
            try (Statement st = con.createStatement();
                 ResultSet rs = st.executeQuery("SELECT symbol, target_wt_pct, CAST(reb_exec_dt AS DATE) "
                         + "FROM holdings_on(DATE '" + d + "')")) {
                while (rs.next()) {
                    if (!d.toString().equals(rs.getString(3)))
                        throw new SQLException("holdings_on(" + d + ") returned rebalance " + rs.getString(3));
                    weights.put(rs.getString(1).trim().toUpperCase(), rs.getDouble(2));
                }
            }
            out.put(d, weights);
        }
        if (out.isEmpty()) throw new SQLException("No rebalance dates in ip_reb for that window");
        return out;
    }
}
