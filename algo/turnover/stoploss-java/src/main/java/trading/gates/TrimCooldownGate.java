package trading.gates;
import java.time.LocalDate; import java.time.temporal.ChronoUnit;
public final class TrimCooldownGate {
 public GateResult evaluate(boolean enabled, LocalDate lastBuy, LocalDate today, int days, double benchmarkNow, double buyReference, double overridePct) {
   if(!enabled||lastBuy==null||ChronoUnit.DAYS.between(lastBuy,today)>=days) return GateResult.pass("trim cooldown clear");
   if(overridePct>0 && benchmarkNow<=buyReference*(1-overridePct)) return GateResult.pass("trim override reached");
   return GateResult.block("TRIM_COOLDOWN","recent buy blocks trim");
 }
}
