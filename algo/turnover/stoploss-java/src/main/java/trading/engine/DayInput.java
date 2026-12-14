package trading.engine;
import java.time.LocalDate; import java.util.Map;
/** All observations are as-of this session; adapters must not supply future observations. */
public record DayInput(LocalDate date, boolean scheduledRebalance, boolean immediateSignal,
 double vixClose, double vixRocRise, double vixRocFall, boolean vixRiskOff,
 double benchmarkClose, double benchmarkOpen, double benchmarkDesiredExposure,
 Map<String,Double> stockDesiredExposure, Map<String,Double> prices, Map<String,Double> markPrices,
 Map<String,Double> targetWeights, Map<String,Double> currentShares,
 double holdingsValue, long calendarDaysSincePriorSession) { }
