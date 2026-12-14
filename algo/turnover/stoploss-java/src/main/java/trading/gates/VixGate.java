package trading.gates;

import trading.config.GateConfig;
import trading.domain.Decision;
import java.time.LocalDate;
import java.util.NavigableMap;

/** Direct Java port of sqls/algo.sql ip_vix first-match rules; all lookbacks are VIX sessions. */
public final class VixGate {
 public record Reading(double close, double rocRise, double rocFall, boolean riskOff) { }
 public Reading reading(NavigableMap<LocalDate,Double> closes, LocalDate date, GateConfig c) {
   var e=closes.floorEntry(date); if(e==null) return null;
   var dates=closes.headMap(e.getKey(),true).navigableKeySet().toArray(LocalDate[]::new);
   int i=dates.length-1; double now=e.getValue();
   Double rise=i-c.vixRiseDays()>=0?closes.get(dates[i-c.vixRiseDays()]):null;
   Double fall=i-c.vixFallDays()>=0?closes.get(dates[i-c.vixFallDays()]):null;
   double rr=rise==null?Double.NaN:now/rise-1, rf=fall==null?Double.NaN:now/fall-1;
   // SQL order is intentional: outside band => invest; falling => invest; rising => risk-off.
   boolean riskOff = !(now<c.vixRiseMax() || now>c.vixFallMax())
       && !(Double.isFinite(rf) && rf<=c.vixFallRoc())
       &&  (Double.isFinite(rr) && rr>=c.vixRiseRoc());
   return new Reading(now,rr,rf,riskOff);
 }
 public Decision decide(Reading r, boolean wasRiskOff, double currentDesired, GateConfig c) {
   if(r==null) return Decision.normal(currentDesired);
   if(r.riskOff()) return Decision.trim(c.trimExposure(),"VIX_RISK_OFF");
   if(wasRiskOff) return Decision.buy(c.buyExposure(),"VIX_CONFIDENCE_RECOVERED");
   return Decision.normal(currentDesired);
 }
}
