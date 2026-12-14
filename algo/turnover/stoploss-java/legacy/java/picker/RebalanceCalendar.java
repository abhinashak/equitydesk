package picker;

import stoploss.SqlScript;

import java.io.IOException;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.LocalDate;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HashSet;
import java.util.List;
import java.util.NavigableSet;
import java.util.Set;
import java.util.stream.Collectors;

/**
 * Lets Java decide WHEN the picker rebalances. Replaces the ip_reb table with the schedule built by the SQL macro
 * ip_reb('d1,d2,...') and re-runs the SQL that depends on it (ip_w, ip_old, ip_trade, ip_nav, ip_equity).
 * Dates are snapped back to the last trading day; the first trading day is always included.
 */
public final class RebalanceCalendar {
    private final Connection con;
    private final Path pipelineSql;      // sql/algo_pipeline.sql

    public RebalanceCalendar(Connection con, Path pipelineSql) {
        this.con = con;
        this.pipelineSql = pipelineSql;
    }

    /** Decision dates chosen outside SQL (any calendar: stop-loss signal days, FOMC days, ...). */
    public void useDates(Collection<LocalDate> decisionDates) throws SQLException, IOException {
        String csv = decisionDates.stream().distinct().sorted().map(LocalDate::toString)
                .collect(Collectors.joining(","));              // LocalDate text only: safe to inline
        rebuild("'" + csv + "'");
    }

    /** Back to the calendar in ip_params.rebalance. */
    public void useInterval() throws SQLException, IOException { rebuild("NULL"); }

    private void rebuild(String dateArg) throws SQLException, IOException {
        try (Statement st = con.createStatement()) {
            st.execute("CREATE OR REPLACE TABLE ip_reb AS SELECT * FROM ip_reb(" + dateArg + ")");
            for (String sql : SqlScript.load(pipelineSql)) st.execute(sql);
        }
    }

    /**
     * Decision dates where the rebalance clock restarts after every event: the next rebalance executes
     * gapDays CALENDAR days after the later of (previous rebalance execution, last event execution).
     * @param sessions  trading days (e.g. the benchmark's)
     * @param firstExec execution date of the first rebalance (the backtest start)
     * @param events    sessions on which an exit / buy-back executed
     */
    public static List<LocalDate> resetDates(NavigableSet<LocalDate> sessions, LocalDate firstExec,
                                             Collection<LocalDate> events, int gapDays) {
        Set<LocalDate> ev = new HashSet<>(events);
        List<LocalDate> out = new ArrayList<>();
        LocalDate before = sessions.lower(firstExec);            // decision whose execution day is firstExec
        if (before != null) out.add(before);
        LocalDate anchor = firstExec;
        List<LocalDate> days = new ArrayList<>(sessions.tailSet(firstExec, true));
        for (int i = 0; i + 1 < days.size(); i++) {
            LocalDate d = days.get(i);
            if (ev.contains(d)) anchor = d;                      // event executes at this open: restart the clock
            LocalDate exec = days.get(i + 1);                    // a decision at today's close executes tomorrow
            if (!ev.contains(exec) && ChronoUnit.DAYS.between(anchor, exec) >= gapDays) { out.add(d); anchor = exec; }
        }
        return out;
    }

    /** The decision date whose execution is each event day, so the picker has fresh weights at that open. */
    public static List<LocalDate> eventDecisions(NavigableSet<LocalDate> sessions, Collection<LocalDate> events) {
        List<LocalDate> out = new ArrayList<>();
        for (LocalDate e : events) {
            LocalDate d = sessions.lower(e);
            if (d != null) out.add(d);
        }
        return out;
    }
}