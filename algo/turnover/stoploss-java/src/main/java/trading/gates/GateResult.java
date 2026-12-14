package trading.gates;
public record GateResult(boolean allowed, String code, String detail) {
 public static GateResult pass(String s) { return new GateResult(true,"PASS",s); }
 public static GateResult block(String code,String s) { return new GateResult(false,code,s); }
}
