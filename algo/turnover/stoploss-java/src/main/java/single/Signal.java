package single;

import java.time.LocalDate;

/** Everything the strategy knew at the close of the signal day (feeds the entry/exit log). */
public record Signal(
        LocalDate date,
        int rn,
        double close,
        double sma50,            // NaN until the SMA window is full
        double diffFromSma,      // fraction, 0 when above SMA
        int rung,
        Double lastExitPx,       // entry (re-entry) reference price
        double overnightGapPct,  // fraction
        Double triggerPx,        // GTT trigger (entries only)
        double shareDelta,       // + entry / - exit, as fraction of the portfolio
        double targetShare) {    // invested share the strategy wants after the order
}
