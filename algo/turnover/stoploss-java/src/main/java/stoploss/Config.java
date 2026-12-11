package stoploss;

/** Mirrors sl_sma_cfg + the cost columns of ip_params. */
public record Config(
        String symbol,
        int smaLen,                    // 50-day simple moving average
        int rollingYrLen,              // ~1 year of trading days (peak / bottom window)
        int cooldownDays,              // trading days after an EXIT before a re-ENTRY is allowed
        double cooldownOverridePct,    // close above entry px * (1+pct) bypasses the cooldown
        GttFillMode gttFillMode,
        ExitFillMode exitFillMode,
        boolean allowFractionalQty,
        double initCapital,
        double costBps,
        double sttRate) {

    public enum GttFillMode {
        /** GTT fills exactly at its trigger price. */
        GTT_LIMIT,
        /** If the execution-day open gaps above the trigger, fill at the open instead. */
        GAP_OPEN
    }

    public enum ExitFillMode {
        /** Parity with the SQL: exits fill at the signal-day close, booked on the next session. */
        SIGNAL_CLOSE,
        /** Exits fill at the next session's open (what the SQL header comment describes). */
        NEXT_OPEN
    }

    public static Config defaults() {
        return new Config("NIFTYBEES", 50, 252, 7,
                0.0025,
                GttFillMode.GTT_LIMIT, ExitFillMode.SIGNAL_CLOSE,
                true, 10_000_000.0,
                5.0, 0.0001);      // ip_params is not in the SQL file: adjust to your values
    }

    public double tcRate() { return costBps / 10_000.0 + sttRate; }

    public Config withGttFillMode(GttFillMode m) {
        return new Config(symbol, smaLen, rollingYrLen, cooldownDays, cooldownOverridePct, m, exitFillMode,
                allowFractionalQty, initCapital, costBps, sttRate);
    }

    public Config withExitFillMode(ExitFillMode m) {
        return new Config(symbol, smaLen, rollingYrLen, cooldownDays, cooldownOverridePct, gttFillMode, m,
                allowFractionalQty, initCapital, costBps, sttRate);
    }

    public Config withCosts(double costBps, double sttRate) {
        return new Config(symbol, smaLen, rollingYrLen, cooldownDays, cooldownOverridePct, gttFillMode, exitFillMode,
                allowFractionalQty, initCapital, costBps, sttRate);
    }

    public Config withSymbol(String s) {
        return new Config(s, smaLen, rollingYrLen, cooldownDays, cooldownOverridePct, gttFillMode, exitFillMode,
                 allowFractionalQty, initCapital, costBps, sttRate);
    }

    public Config withInitCapital(double c) {
        return new Config(symbol, smaLen, rollingYrLen, cooldownDays, cooldownOverridePct, gttFillMode, exitFillMode,
                allowFractionalQty, c, costBps, sttRate);
    }

    /** Rupee value of a 1% tranche. */
    public double fixedTradeAmt() { return initCapital / 100.0; }
}
