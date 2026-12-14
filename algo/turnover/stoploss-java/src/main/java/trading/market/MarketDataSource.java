package trading.market;

import java.sql.SQLException;
import java.time.LocalDate;
import java.util.Collection;
import java.util.Map;
import java.util.NavigableMap;

/** Read-only contract for market data owned by the external data application. */
public interface MarketDataSource {
    enum Series { STOCKS, BENCHMARK }

    Map<String, NavigableMap<LocalDate, MarketBar>> load(Series series, Collection<String> symbols)
            throws SQLException;
}
