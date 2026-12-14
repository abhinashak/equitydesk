package trading.gates;
/** Deliberately called only after desired order quantities have been generated. */
public final class MinimumOrderGate {
 public GateResult evaluate(boolean enabled, double shares, double value, double minShares, double minValue) {
   if(!enabled) return GateResult.pass("minimum-order gate disabled");
   if(Math.abs(shares)+1e-9<minShares || Math.abs(value)+1e-9<minValue)
     return GateResult.block("MIN_ORDER","generated order below shares/value threshold");
   return GateResult.pass("generated order meets minimums");
 }
}
