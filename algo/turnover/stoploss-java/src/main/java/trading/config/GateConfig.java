package trading.config;

/**
 * Every gate can be switched independently. Percentages are fractions unless named pct.
 */
public record GateConfig(
        boolean vixEnabled, boolean portfolioStopEnabled, boolean stockStopEnabled,
        boolean rebalanceChurnEnabled, boolean trimCooldownEnabled, boolean buyCooldownEnabled,
        boolean minimumOrderEnabled,
        int churnDays, int rebResetDays, int maxCooldowns,
        int trimCooldownDays, double trimOverridePct, int buyCooldownDays, double buyOverridePct,
        double minOrderValue, double minShares,
        double vixRiseMax, double vixRiseRoc, int vixRiseDays,
        double vixFallMax, double vixFallRoc, int vixFallDays,
        double trimExposure, double buyExposure, double cashInterestRate, double costBps, double sttRate) {
    public GateConfig {
        if (maxCooldowns < 0 || churnDays < 0 || rebResetDays < 0 || minOrderValue < 0 || minShares < 0)
            throw new IllegalArgumentException("Gate limits cannot be negative");
    }

    public static GateConfig defaults() {
        return new GateConfig(true, true, true, true, true, true, true, 5, 30, 2, 5, .02, 5, .02, 5000, 1,
                15, .25, 19, 25, -999, 5, 0, 1, .07, 5, .001);
    }
}
