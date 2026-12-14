package trading.clock;

import java.time.LocalDate;
import java.util.Iterator;
import java.util.NavigableSet;

/** One clock for both modes: past dates replay the same day lifecycle; today is a live decision. */
public final class TradingClock implements Iterable<LocalDate> {
    public enum Mode { BACKTEST, DAILY }
    private final Mode mode; private final LocalDate today; private final NavigableSet<LocalDate> sessions;
    private TradingClock(Mode mode, LocalDate today, NavigableSet<LocalDate> sessions) {
        this.mode=mode; this.today=today; this.sessions=sessions;
    }
    public static TradingClock backtest(NavigableSet<LocalDate> sessions, LocalDate from, LocalDate through) {
        var s = sessions.subSet(from, true, through, true);
        return new TradingClock(Mode.BACKTEST, through, new java.util.TreeSet<>(s));
    }
    public static TradingClock daily(NavigableSet<LocalDate> sessions, LocalDate today) {
        var s = new java.util.TreeSet<LocalDate>();
        // Never replay the prior session as if it were today's live decision on a holiday/weekend.
        if (sessions.contains(today)) s.add(today);
        return new TradingClock(Mode.DAILY, today, s);
    }
    public Mode mode() { return mode; }
    public LocalDate today() { return today; }
    @Override public Iterator<LocalDate> iterator() { return sessions.iterator(); }
}
