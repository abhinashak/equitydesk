package trading.gates;
public final class StockStoplossGate {
 public GateResult evaluate(boolean enabled, double desiredStockExposure, double appliedStockExposure) {
   if(!enabled) return GateResult.pass("stock stop disabled");
   return GateResult.pass("stock stop desired="+desiredStockExposure+", applied="+appliedStockExposure);
 }
}
