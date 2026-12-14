package single;

import stoploss.Config;

import java.time.LocalDate;
import java.util.*;

/**
 * Good-Till-Triggered book. Sets the GTT values (trigger price, size) when the EntryEngine fires
 * and decides the fill price on the execution session, including the gap-up case:
 * the signal is detected at the close, so the order only meets the market on the NEXT session; if that
 * session opens above the trigger, GAP_OPEN mode fills at the open instead of the (stale) trigger.
 */
public final class GTTEngine {
    public enum Status { SET, FILLED }

    public static final class GttOrder {
        public final int id;
        public final LocalDate signalDate;
        public final double triggerPx;
        public final double shareDelta;
        public final String reason;
        public Status status = Status.SET;
        public LocalDate fillDate;
        public Double fillPx;

        GttOrder(int id, LocalDate signalDate, double triggerPx, double shareDelta, String reason) {
            this.id = id; this.signalDate = signalDate; this.triggerPx = triggerPx;
            this.shareDelta = shareDelta; this.reason = reason;
        }

        public boolean gapped() { return fillPx != null && fillPx > triggerPx + 1e-9; }
    }

    private final Config.GttFillMode mode;
    private final List<GttOrder> book = new ArrayList<>();

    public GTTEngine(Config.GttFillMode mode) { this.mode = mode; }

    public GttOrder set(LocalDate signalDate, double triggerPx, double shareDelta, String reason) {
        GttOrder o = new GttOrder(book.size() + 1, signalDate, triggerPx, shareDelta, reason);
        book.add(o);
        return o;
    }

    public double fillPrice(GttOrder o, Bar execBar) {
        if (mode == Config.GttFillMode.GAP_OPEN && execBar.open() > o.triggerPx) return execBar.open();
        return o.triggerPx;
    }

    public void markFilled(GttOrder o, LocalDate d, double px) {
        o.status = Status.FILLED; o.fillDate = d; o.fillPx = px;
    }

    public List<GttOrder> book() { return Collections.unmodifiableList(book); }
}
