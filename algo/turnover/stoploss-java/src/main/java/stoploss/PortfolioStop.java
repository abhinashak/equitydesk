package stoploss;

import market.Px;

import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.NavigableMap;

/**
 * STAGE 3: the same ladder, driven by the BENCHMARK (e.g. NIFTYBEES) instead of a stock.
 * Its exposure (0..1) scales every position. Nothing rests in the market for an index, so what the
 * close decides is applied at the next open: scale down on a deeper rung, scale back up (reinvest) on recovery.
 */
public final class PortfolioStop {
    public enum Action { NONE, REENTRY, REDUCE }

    private final StopLoss rule;

    public PortfolioStop(Config cfg) { rule = new StopLoss(cfg); }

    public double exposure() { return rule.exposure(); }

    /** Call once per session before trading. Tells the caller whether exposure just changed. */
    public Action atOpen() {
        if (rule.open(Double.MAX_VALUE)) return Action.REENTRY;   // MAX_VALUE: an index has no resting sell to beat
        if (rule.applyAtOpen()) return Action.REDUCE;
        return Action.NONE;
    }

    /** Feed the benchmark's close, high and SMA50 for the day. */
    public void close(int day, Px benchmark) {
        rule.close(day, benchmark.close(), benchmark.high(), benchmark.sma50());
    }

    /**
     * Every session on which the portfolio exposure changes (exit or buy-back is executed at that open),
     * from 'from' on. Depends only on the benchmark, so it can be known before the backtest runs.
     * Mirrors the engine's loop: one stop-day counter per benchmark bar, starting at 'from'.
     */
    public static List<LocalDate> eventDates(Config cfg, NavigableMap<LocalDate, Px> benchmark, LocalDate from) {
        PortfolioStop stop = new PortfolioStop(cfg);
        List<LocalDate> out = new ArrayList<>();
        int day = 0;
        for (var e : benchmark.tailMap(from, true).entrySet()) {
            if (stop.atOpen() != Action.NONE) out.add(e.getKey());
            stop.close(++day, e.getValue());
        }
        return out;
    }
}