package stoploss;

import market.Px;

import java.util.ArrayList;
import java.util.List;

/** STAGE 2: the SMA50 ladder applied to ONE stock, driven by that stock's own bars. One instance per held ticker. */
public final class StockStop {
    /** A sell that filled intraday: price, and the fraction of the full position to hold afterwards. */
    public record Fill(double px, double exposure) { }

    private final StopLoss rule;

    public StockStop(Config cfg) { rule = new StopLoss(cfg); }

    /** Fraction (0..1) of the picker's position that should be held now. */
    public double exposure() { return rule.exposure(); }

    /** @return true if the full position is bought back at this open. */
    public boolean open(double openPx) { return rule.open(openPx); }

    public List<Fill> intraday(double low) {
        List<Fill> out = new ArrayList<>();
        for (StopLoss.Fill f : rule.intraday(low)) out.add(new Fill(f.px(), f.exposure()));
        return out;
    }

    public void close(int day, Px px) { rule.close(day, px.close(), px.high(), px.sma50()); }
}
