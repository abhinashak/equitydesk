package engine;

import market.Px;
import stoploss.Config;
import stoploss.PortfolioStop;

import java.time.LocalDate;
import java.util.*;

/**
 * PortfolioStop behind a market-regime gate.
 * Cuts are passed on only while the benchmark is stressed; the gate never holds back a buy-back.
 * A cut held back in a calm market is applied if stress starts while the stop is still signalling it.
 * After a buy-back, a cut also waits trimCooldown trading days, unless the benchmark has fallen
 * trimOverride below the close at which that buy-back was decided.
 * After a cut, a buy-back likewise waits buyCooldown trading days, unless the benchmark has risen
 * buyOverride above the close at which that cut was decided.
 * All settings 0 = identical to PortfolioStop.
 */
final class GatedStop {
    enum Move { NONE, EXIT, REENTRY }

    static double volPct = 0;      // 20-day realised volatility, annualised %
    static double ddPct = 0;       // % below the 252-day high
    static int trimCooldown = 0;       // trading days after a buy-back with no cut
    static double trimOverride = 0;    // fraction, 0.02 = a 2% fall cuts anyway; 0 = no override

    private final PortfolioStop stop;
    private final Set<LocalDate> stressDays;
    private boolean stressed;
    static int buyCooldown = 0;        // trading days after a cut with no buy-back
    static double buyOverride = 0;     // fraction, 0.02 = a 2% rise buys back anyway; 0 = no override
    private double exposure = 1.0;
    private int cutDay = -1;
    private double cutRef;
    private int today, buyDay = -1;            // trading-day numbers
    private double lastClose, buyRef;

    GatedStop(Config cfg, NavigableMap<LocalDate, Px> bench) {
        stop = new PortfolioStop(cfg);
        stressDays = regimeOn() && bench != null ? stressDays(bench) : Set.of();
    }

    static boolean regimeOn() { return volPct > 0 || ddPct > 0; }

    static boolean enabled() { return regimeOn() || trimCooldown > 0 || buyCooldown > 0; }

    /** Call at the open. Uses only the regime known at the previous close. */
    Move atOpen() {
        PortfolioStop.Action a = stop.atOpen();
        if (!enabled()) {
            exposure = stop.exposure();
            if (a == PortfolioStop.Action.NONE) return Move.NONE;
            return a == PortfolioStop.Action.REENTRY ? Move.REENTRY : Move.EXIT;
        }
        double wanted = stop.exposure();
        if (wanted == exposure) return Move.NONE;
        boolean cut = wanted < exposure;
        if (cut && ((regimeOn() && !stressed) || cooling())) return Move.NONE;     // applied later if still signalled
        if (!cut && waitingToBuy()) return Move.NONE;                              // applied later if still signalled
        if (cut) {
            cutDay = today + 1;
            cutRef = lastClose;
        } else {
            buyDay = today + 1;
            buyRef = lastClose;
        }
        Move move = cut ? Move.EXIT : Move.REENTRY;
        exposure = wanted;
        return move;
    }

    private boolean cooling() {
        if (trimCooldown <= 0 || buyDay < 0 || today + 1 - buyDay >= trimCooldown) return false;
        boolean fellEnough = trimOverride > 0 && lastClose <= buyRef * (1 - trimOverride);
        return !fellEnough;
    }

    private boolean waitingToBuy() {
        if (buyCooldown <= 0 || cutDay < 0 || today + 1 - cutDay >= buyCooldown) return false;
        boolean roseEnough = buyOverride > 0 && lastClose >= cutRef * (1 + buyOverride);
        return !roseEnough;
    }

    double exposure() { return exposure; }

    void close(int day, LocalDate d, Px bar) {
        stop.close(day, bar);
        stressed = stressDays.contains(d);
        today = day;
        lastClose = bar.close();
    }

    /** Days on which the gated stop actually acts, for the event-driven rebalance calendars. */
    static List<LocalDate> eventDates(Config cfg, NavigableMap<LocalDate, Px> bench, LocalDate first) {
        GatedStop g = new GatedStop(cfg, bench);
        List<LocalDate> out = new ArrayList<>();
        int day = 0;
        for (var e : bench.tailMap(first, true).entrySet()) {
            if (g.atOpen() != Move.NONE) out.add(e.getKey());
            g.close(++day, e.getKey(), e.getValue());
        }
        return out;
    }

    static Set<LocalDate> stressDays(NavigableMap<LocalDate, Px> bench) {
        List<LocalDate> dates = new ArrayList<>(bench.keySet());
        double[] c = bench.values().stream().mapToDouble(Px::close).toArray();
        Set<LocalDate> out = new HashSet<>();
        for (int i = 20; i < c.length; i++) {
            double sum = 0, sq = 0;
            for (int k = i - 19; k <= i; k++) {
                double r = c[k] / c[k - 1] - 1;
                sum += r;
                sq += r * r;
            }
            double vol = Math.sqrt(Math.max(0, (sq - sum * sum / 20) / 19) * 252) * 100;
            double high = 0;
            for (int k = Math.max(0, i - 251); k <= i; k++) high = Math.max(high, c[k]);
            double dd = (1 - c[i] / high) * 100;
            if ((volPct > 0 && vol >= volPct) || (ddPct > 0 && dd >= ddPct)) out.add(dates.get(i));
        }
        return out;
    }

    static void printRegime(NavigableMap<LocalDate, Px> bench, LocalDate first) {
        Set<LocalDate> stress = stressDays(bench);
        Map<Integer, int[]> byYear = new TreeMap<>();
        for (LocalDate d : bench.tailMap(first, true).keySet()) {
            int[] n = byYear.computeIfAbsent(d.getYear(), k -> new int[2]);
            n[0]++;
            if (stress.contains(d)) n[1]++;
        }
        System.out.printf("[regime] stressed when vol >= %.1f%% or drawdown >= %.1f%% (0 = unused)%n", volPct, ddPct);
        byYear.forEach((y, n) -> System.out.printf("[regime] %d: %d of %d days stressed%n", y, n[1], n[0]));
    }
}