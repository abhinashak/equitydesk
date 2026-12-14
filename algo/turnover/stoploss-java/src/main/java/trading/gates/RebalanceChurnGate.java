package trading.gates;
import java.time.LocalDate; import java.time.temporal.ChronoUnit;
public final class RebalanceChurnGate {
 public GateResult evaluate(boolean enabled, LocalDate lastImmediate, LocalDate today, int cooldownsUsed, int maxCooldowns, int churnDays) {
   if(!enabled || lastImmediate==null) return GateResult.pass("no churn restriction");
   if(cooldownsUsed>=maxCooldowns) return GateResult.pass("forced rebalance after maximum cooldowns");
   long age=ChronoUnit.DAYS.between(lastImmediate,today);
   return age<churnDays?GateResult.block("CHURN", "immediate action was "+age+" days ago") : GateResult.pass("churn window elapsed");
 }
}
