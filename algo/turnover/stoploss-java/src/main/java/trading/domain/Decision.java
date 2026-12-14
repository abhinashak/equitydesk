package trading.domain;

/** Strategy intent. Desired exposure is never changed by an execution gate. */
public record Decision(Kind kind, double targetExposure, String reason, boolean immediate) {
    public enum Kind { NORMAL, BUY, TRIM, DO_NOTHING }
    public static Decision normal(double target) { return new Decision(Kind.NORMAL, clamp(target), "NORMAL_ZONE", false); }
    public static Decision immediateNormal(double target, String why) { return new Decision(Kind.NORMAL, clamp(target), why, true); }
    public static Decision buy(double target, String why) { return new Decision(Kind.BUY, clamp(target), why, true); }
    public static Decision trim(double target, String why) { return new Decision(Kind.TRIM, clamp(target), why, true); }
    public static Decision none(String why) { return new Decision(Kind.DO_NOTHING, Double.NaN, why, false); }
    private static double clamp(double x) { return Math.max(0, Math.min(1, x)); }
}
