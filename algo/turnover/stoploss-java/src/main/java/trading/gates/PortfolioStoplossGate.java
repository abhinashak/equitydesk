package trading.gates;
/** Applies benchmark ladder intent, without mutating the ladder when execution is blocked. */
public final class PortfolioStoplossGate {
 public GateResult evaluate(boolean enabled, double desiredStopExposure, double currentApplied) {
   if(!enabled) return GateResult.pass("portfolio stop disabled");
   if(desiredStopExposure==currentApplied) return GateResult.pass("no benchmark rung change");
   return GateResult.pass("benchmark stop requests exposure="+desiredStopExposure);
 }
}
