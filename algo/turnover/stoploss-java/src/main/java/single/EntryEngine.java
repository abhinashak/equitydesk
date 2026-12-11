package single;

import java.util.Optional;

/**
 * Owns the re-entry reference price (last EXIT price), cooldown_days and cooldown_override_pct.
 * arm()   : called on every deeper exit rung (ratchets the entry price to that day's close)
 * check() : "should a re-entry GTT fire on this bar?"
 * reset() : called as soon as a GTT fires, so the next exit cycle starts clean
 */
public final class EntryEngine {
    public enum Kind { OVERRIDE, COOLDOWN_ELAPSED }

    public record Trigger(double triggerPx, Kind kind, double entryPx) { }

    private int cooldownDays;
    private double cooldownOverridePct;
    private Double entryPx;      // null = not armed
    private Integer exitRn;      // row number of the last exit

    public EntryEngine(int cooldownDays, double cooldownOverridePct) {
        this.cooldownDays = cooldownDays;
        this.cooldownOverridePct = cooldownOverridePct;
    }

    public void setCooldownDays(int d) { this.cooldownDays = d; }
    public void setCooldownOverridePct(double p) { this.cooldownOverridePct = p; }
    public double cooldownOverridePct() { return cooldownOverridePct; }

    public void arm(double exitPx, int rn) { this.entryPx = exitPx; this.exitRn = rn; }

    public void reset() { this.entryPx = null; this.exitRn = null; }

    public boolean isArmed() { return entryPx != null; }
    public Double entryPx() { return entryPx; }
    public Double overrideLevel() { return entryPx == null ? null : entryPx * (1.0 + cooldownOverridePct); }

    public Optional<Trigger> check(Bar bar, int rn, double targetShare) {

        //It does nothing if there's no exit to recover from (entryPx == null) or
        // you're already fully invested (targetShare >= 1.0).
        if (entryPx == null || targetShare >= 1.0) return Optional.empty();

        // Rule 1, override. If today's close is above the last exit price plus the override percentage,
        // buy back immediately, however recent the exit was.
        double ovr = entryPx * (1.0 + cooldownOverridePct);
        if (bar.close() > ovr)   // strong recovery: bypass the cooldown
            return Optional.of(new Trigger(ovr, Kind.OVERRIDE, entryPx));

        // Rule 2, cooldown. Otherwise, once at least cooldownDays trading days have passed since the last exit,
        // buy back if price has touched that exit price again.
        boolean cooled = exitRn == null || (rn - exitRn) >= cooldownDays;
        if (cooled && (bar.high() >= entryPx || bar.close() >= entryPx))
            return Optional.of(new Trigger(entryPx, Kind.COOLDOWN_ELAPSED, entryPx));
        return Optional.empty();
    }

    public String reasonFor(Trigger t) {
        return t.kind() == Kind.OVERRIDE
                ? String.format("GTT_OVERRIDE_%.2fPCT", cooldownOverridePct * 100.0)
                : "GTT_COOLDOWN_ELAPSED";
    }
}
