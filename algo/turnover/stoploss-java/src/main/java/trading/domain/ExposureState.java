package trading.domain;

/** The three exposure values have deliberately separate lifecycles. */
public final class ExposureState {
    private double desired = 1.0, permitted = 1.0, applied = 1.0;
    public double desired() { return desired; }
    public double permitted() { return permitted; }
    public double applied() { return applied; }
    public void desired(double v) { desired = clamp(v); }
    public void permitted(double v) { permitted = clamp(v); }
    public void applied(double v) { applied = clamp(v); }
    private static double clamp(double v) { return Math.max(0, Math.min(1, v)); }
}
