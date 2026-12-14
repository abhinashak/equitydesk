package stoploss;

/** sl_exit_schedule: rung -> cumulative exit %, reversed (ratcheting) stepped schedule. */
public final class ExitSchedule {
    //private static final double[] CUM = {0.00, 0.01, 0.02, 0.04, 0.06, 0.10, 0.14, 0.22, 0.30, 0.46, 0.62, 0.94};
    private static final double[] CUM = {0.00, 0.01, 0.02, 0.04, 0.08, 0.12, 0.16, 0.24, 0.32, 0.64, 0.96, 1.0};
    public static final int MAX_RUNG = CUM.length - 1;

    private ExitSchedule() { }

    public static double cumExit(int rung) { return CUM[rung]; }

    public static double invShare(int rung) { return 1.0 - CUM[rung]; }

    /** floor(gap-below-SMA in %), capped at the last rung. */
    public static int rungFor(double diffFromSma) {
        return Math.min(MAX_RUNG, (int) Math.floor(diffFromSma * 100.0));
    }
}
