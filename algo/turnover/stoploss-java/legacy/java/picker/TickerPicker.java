package picker;

import java.sql.SQLException;
import java.time.LocalDate;
import java.util.Map;
import java.util.NavigableMap;

/**
 * STAGE 1 contract: what to own. Nothing else about the strategy leaks out of this package.
 * Returns exec date -> (symbol -> target weight %), restricted to [from, to] (either may be null).
 */
public interface TickerPicker {
    NavigableMap<LocalDate, Map<String, Double>> rebalances(LocalDate from, LocalDate to) throws SQLException;
}
