package trading.gates;
import java.time.LocalDate; import java.time.temporal.ChronoUnit;
public final class BuyCooldownGate {
 public GateResult evaluate(boolean enabled, LocalDate lastTrim, LocalDate today, int days, double benchmarkNow, double trimReference, double overridePct) {
   if(!enabled||lastTrim==null||ChronoUnit.DAYS.between(lastTrim,today)>=days) return GateResult.pass("buy cooldown clear");
   if(overridePct>0 && benchmarkNow>=trimReference*(1+overridePct)) return GateResult.pass("buy override reached");
   return GateResult.block("BUY_COOLDOWN","recent trim blocks buy");
 }
}
