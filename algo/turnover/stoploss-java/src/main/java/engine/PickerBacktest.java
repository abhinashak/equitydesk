package engine;

import market.Px;
import stoploss.Config;
import stoploss.StockStop;

import java.time.LocalDate;
import java.util.*;

/**
 * Composes the three stages:
 *   1. picker weights (rebalances)            what to own
 *   2. StockStop, one per held ticker         optional, scales a single stock out/in
 *   3. PortfolioStop, driven by the benchmark optional, scales the whole book out/in
 * Target units = floor(base * stockExposure * portfolioExposure), so the stages stay independent.
 */
public final class PickerBacktest {
    public record Fill(LocalDate date, String symbol, double qty, double price, String reason) { }   // qty < 0 = sell
    public record Result(String name, NavigableMap<LocalDate, Double> equity, List<Fill> trades, double interest) { }

    private static final class Pos {
        double base, units, last;       // base = units the picker wants before any stop
        boolean dirty;                  // needs trading at the next open
        String why = "REBALANCE";
        final StockStop stop;
        Pos(Config cfg) { stop = new StockStop(cfg); }
    }

    /** Noise filters, 0 = off. */
    static double minOrderRs = 0;      // smallest REBALANCE / PF_TRIM / PF_TOPUP ticket
    static int minQty = 0;             // smallest number of shares for the same three
    static double driftPct = 0;        // REBALANCE only: ignore changes below this % of the position

    static double cashRate = 0;        // annual rate on idle cash, 0.07 = 7%; 0 = off

    private double interest;
    private final Config cfg;
    private final Map<String, NavigableMap<LocalDate, Px>> prices;
    private final Map<String, Pos> book = new TreeMap<>();
    private final List<Fill> trades = new ArrayList<>();
    private double cash;

    private PickerBacktest(Config cfg, Map<String, NavigableMap<LocalDate, Px>> prices) {
        this.cfg = cfg;
        this.prices = prices;
        this.cash = cfg.initCapital();
    }

    /**
     * @param rebalances exec date -> (symbol -> weight %)
     * @param stockStop  stage 2 on/off
     * @param benchmark  stage 3 signal series (NIFTYBEES bars with SMA50). null = portfolio stop off
     */
    public static Result run(String name, Config cfg, NavigableMap<LocalDate, Map<String, Double>> rebalances,
                             Map<String, NavigableMap<LocalDate, Px>> prices,
                             boolean stockStop, NavigableMap<LocalDate, Px> benchmark) {
        return new PickerBacktest(cfg, prices).run(name, rebalances, stockStop, benchmark, false);
    }

    /**
     * @param pfPriority true = on every portfolio exit / buy-back the picker weights of THAT open (the rebalance map must
     *                   hold an entry on the event's execution date) decide who is sold or bought, instead of pro rata.
     *                   Exit: every name above its new target (dropped names: target 0) is cut in proportion to its overweight.
     *                   Buy-back: buy toward the new weights in proportion to each name's shortfall; never sell.
     */
    public static Result run(String name, Config cfg, NavigableMap<LocalDate, Map<String, Double>> rebalances,
                             Map<String, NavigableMap<LocalDate, Px>> prices,
                             boolean stockStop, NavigableMap<LocalDate, Px> benchmark, boolean pfPriority) {
        return new PickerBacktest(cfg, prices).run(name, rebalances, stockStop, benchmark, pfPriority);
    }

    private Result run(String name, NavigableMap<LocalDate, Map<String, Double>> rebalances,
                       boolean stockStop, NavigableMap<LocalDate, Px> benchmark, boolean pfPriority) {
        TreeSet<LocalDate> days = new TreeSet<>();
        prices.values().forEach(m -> days.addAll(m.keySet()));

        NavigableMap<LocalDate, Double> equity = new TreeMap<>();
        GatedStop pfStop = new GatedStop(cfg, benchmark);
        Iterator<Map.Entry<LocalDate, Map<String, Double>>> reb = rebalances.entrySet().iterator();
        Map.Entry<LocalDate, Map<String, Double>> next = reb.hasNext() ? reb.next() : null;
        int day = 0, pfDay = 0;

        LocalDate prev = null;
        for (LocalDate d : days.tailSet(rebalances.firstKey(), true)) {
            day++;
            // cash held since the previous session earns rate/365 for every calendar day
            if (prev != null && cashRate > 0) {
                double earned = cash * cashRate / 365.0 * java.time.temporal.ChronoUnit.DAYS.between(prev, d);
                cash += earned;
                interest += earned;
            }
            prev = d;
            // ---- open: portfolio stop, picker rebalance, stock buy-backs ----
            GatedStop.Move act = benchmark != null ? pfStop.atOpen() : GatedStop.Move.NONE;
            Map<String, Double> eventWeights = pfPriority && act != GatedStop.Move.NONE ? rebalances.get(d) : null;
            if (act != GatedStop.Move.NONE && eventWeights == null)
                markAll(act == GatedStop.Move.REENTRY ? "PF_REENTRY" : "PF_STOP");     // pro rata, as before
            if (eventWeights != null) {
                if (act == GatedStop.Move.REENTRY) buyTowards(d, eventWeights);
                else shrinkTo(d, eventWeights, pfStop.exposure());
            }
            if (next != null && !d.isBefore(next.getKey())) {
                Map<String, Double> weights = null;
                while (next != null && !d.isBefore(next.getKey())) {
                    boolean eventEntry = eventWeights != null && next.getKey().equals(d);   // weights only, not a rebalance
                    if (!eventEntry) weights = next.getValue();
                    next = reb.hasNext() ? reb.next() : null;
                }
                if (weights != null) rebalance(d, weights);
            }
            for (var e : book.entrySet()) {
                Px px = prices.get(e.getKey()).get(d);
                Pos p = e.getValue();
                if (px != null && stockStop && p.stop.open(px.open())) { p.dirty = true; p.why = "REENTRY"; }
            }
            tradeAtOpen(d, pfStop.exposure());

            // ---- intraday: stock stops ----
            if (stockStop) {
                for (var e : book.entrySet()) {
                    Px px = prices.get(e.getKey()).get(d);
                    if (px == null) continue;
                    Pos p = e.getValue();
                    for (StockStop.Fill f : p.stop.intraday(px.low())) {
                        double target = Math.floor(p.base * f.exposure() * pfStop.exposure());
                        if (target < p.units) trade(d, e.getKey(), p, target - p.units, f.px(), "STOCK_STOP");
                    }
                }
            }

            // ---- close: mark, then decide for the next session ----
            double total = cash;
            for (var e : book.entrySet()) {
                Px px = prices.get(e.getKey()).get(d);
                Pos p = e.getValue();
                if (px != null) {
                    p.last = px.close();
                    if (stockStop) p.stop.close(day, px);
                }
                total += p.units * p.last;
            }
            equity.put(d, total);
            book.values().removeIf(p -> p.units == 0 && p.base == 0);

            if (benchmark != null) {
                Px b = benchmark.get(d);
                if (b != null) pfStop.close(++pfDay, d, b);
            }
        }
        return new Result(name, equity, trades, interest);
    }

    private double mark(String sym, Pos p, LocalDate d) {
        Px px = prices.get(sym).get(d);
        return px != null ? px.open() : p.last;
    }

    /** Re-base every position so that base * stockExposure * pfExposure == units (later stock stops stay consistent). */
    private void rebase(double pfExposure) {
        for (Pos p : book.values()) {
            double den = p.stop.exposure() * pfExposure;
            p.base = p.units == 0 ? 0 : (den > 0 ? p.units / den : p.units) + 1e-6;
        }
    }

    private void sellRs(LocalDate d, String sym, Pos p, double rs, String why) {
        Px px = prices.get(sym).get(d);
        if (px == null || p.units <= 0 || rs <= 0) return;
        double qty = Math.min(p.units, Math.ceil(rs / px.open()));
        if (qty > 0) trade(d, sym, p, -qty, px.open(), why);
    }

    /** PORTFOLIO EXIT with fresh weights: the cut is shared by every name above its new target, in proportion to how far above. */
    private void shrinkTo(LocalDate d, Map<String, Double> w, double x) {
        double invested = 0;
        Map<String, Double> val = new TreeMap<>();
        for (var e : book.entrySet()) {
            double v = e.getValue().units * mark(e.getKey(), e.getValue(), d);
            val.put(e.getKey(), v);
            invested += v;
        }
        double target = x * (cash + invested);
        double excess = invested - target;

        // Every name above its new target (dropped names have target 0) gives up the same FRACTION of its
        // overweight, so the money to raise is spread over all of them in proportion to the weight change.
        Map<String, Double> need = new TreeMap<>();
        double needSum = 0;
        for (var e : val.entrySet()) {
            double n = e.getValue() - w.getOrDefault(e.getKey(), 0.0) / 100.0 * target;
            if (n > 0 && book.get(e.getKey()).units > 0) { need.put(e.getKey(), n); needSum += n; }
        }
        if (filtering()) {
            sellLargestFirst(d, w, need, val, excess);
            rebase(x);
            return;
        }
        if (excess > 0 && needSum > 0) {
            double f = Math.min(1.0, excess / needSum);
            for (var e : need.entrySet()) {
                double sell = e.getValue() * f;
                sellRs(d, e.getKey(), book.get(e.getKey()), sell,
                        w.getOrDefault(e.getKey(), 0.0) <= 0 ? "PF_PURGE" : "PF_TRIM");
                val.merge(e.getKey(), -sell, Double::sum);
            }
            excess -= needSum * f;
        }
        // still short (every name already at its target): pro rata on what is left
        if (excess > 1) {
            double rest = val.values().stream().mapToDouble(Double::doubleValue).sum();
            if (rest > 0) for (var e : book.entrySet())
                sellRs(d, e.getKey(), e.getValue(), excess * val.get(e.getKey()) / rest, "PF_TRIM");
        }
        rebase(x);
    }

    private static boolean filtering() { return minOrderRs > 0 || minQty > 0; }

    /** Largest overweight first; if that is not enough, largest remaining holding. */
    private void sellLargestFirst(LocalDate d, Map<String, Double> w, Map<String, Double> need,
                                  Map<String, Double> val, double excess) {
        for (Map<String, Double> pool : List.of(need, val)) {
            var order = pool.entrySet().stream()
                    .sorted(Map.Entry.<String, Double>comparingByValue().reversed()).map(Map.Entry::getKey).toList();
            for (String sym : order) {
                Pos p = book.get(sym);
                Px px = prices.get(sym).get(d);
                if (excess <= 0) return;
                if (px == null || p.units <= 0) continue;
                double rs = Math.min(excess, pool == need ? need.get(sym) : p.units * px.open());
                double qty = Math.min(p.units, Math.ceil(rs / px.open()));
                String why = w.getOrDefault(sym, 0.0) <= 0 ? "PF_PURGE" : "PF_TRIM";
                if (qty <= 0 || tooSmall(p, -qty, px.open(), why)) continue;
                trade(d, sym, p, -qty, px.open(), why);
                excess -= qty * px.open();
            }
        }
    }

    /** PORTFOLIO BUY-BACK with fresh weights: buy only what is below its new weight; never sell. */
    private void buyTowards(LocalDate d, Map<String, Double> w) {
        double invested = 0;
        for (var e : book.entrySet()) invested += e.getValue().units * mark(e.getKey(), e.getValue(), d);
        double total = cash + invested;
        Map<String, Double> want = new TreeMap<>();
        double deficitSum = 0;
        for (var e : w.entrySet()) {
            NavigableMap<LocalDate, Px> series = prices.get(e.getKey());
            Px px = series == null ? null : series.get(d);
            if (px == null || e.getValue() <= 0) continue;
            Pos p = book.get(e.getKey());
            double s = p == null ? 1.0 : p.stop.exposure();          // a stock in its own stop is not topped up to full
            double have = p == null ? 0 : p.units * px.open();
            double deficit = e.getValue() / 100.0 * total * s - have;
            if (deficit >= px.open()) { want.put(e.getKey(), deficit); deficitSum += deficit; }
        }
        double scale = deficitSum > 0 ? Math.min(1.0, cash / (1 + cfg.tcRate()) / deficitSum) : 0;
        double budget = Math.min(deficitSum, cash / (1 + cfg.tcRate()));
        var order = new ArrayList<>(want.entrySet());
        if (filtering()) order.sort(Map.Entry.<String, Double>comparingByValue().reversed());
        for (var e : order) {
            Pos p = book.computeIfAbsent(e.getKey(), k -> new Pos(cfg));
            double open = prices.get(e.getKey()).get(d).open();
            if (p.last == 0) p.last = open;
            double rs = filtering() ? Math.min(budget, e.getValue()) : e.getValue() * scale;
            double qty = Math.floor(rs / open);
            if (qty > 0 && !tooSmall(p, qty, open, "PF_TOPUP")) {
                trade(d, e.getKey(), p, qty, open, "PF_TOPUP");
                budget -= qty * open;
            }
        }
        for (var e : book.entrySet()) {                              // keep what is held; aim at the new weight
            Pos p = e.getValue();
            double s = p.stop.exposure();
            double keep = p.units == 0 ? 0 : p.units / s + 1e-6;
            Px px = prices.get(e.getKey()).get(d);
            double full = px != null && w.getOrDefault(e.getKey(), 0.0) > 0
                    ? Math.floor(w.get(e.getKey()) / 100.0 * total / px.open()) : 0;
            p.base = Math.max(keep, full);
        }
    }

    private void markAll(String why) {
        book.values().forEach(p -> { p.dirty = true; p.why = why; });
    }

    private void rebalance(LocalDate d, Map<String, Double> weights) {
        double total = cash;
        for (var e : book.entrySet()) {
            Px px = prices.get(e.getKey()).get(d);
            total += e.getValue().units * (px != null ? px.open() : e.getValue().last);
        }
        book.values().forEach(p -> { p.base = 0; p.dirty = true; p.why = "REBALANCE"; });
        for (var w : weights.entrySet()) {
            NavigableMap<LocalDate, Px> series = prices.get(w.getKey());
            if (series == null) continue;                       // no prices: weight stays in cash
            Map.Entry<LocalDate, Px> px = series.floorEntry(d);
            if (px == null) continue;
            Pos p = book.computeIfAbsent(w.getKey(), k -> new Pos(cfg));
            double ref = px.getKey().equals(d) ? px.getValue().open() : px.getValue().close();
            p.base = total * w.getValue() / 100.0 / ref;
            p.dirty = true;
            p.why = "REBALANCE";
            if (p.last == 0) p.last = ref;
        }
    }

    /** Sells first so the cash is there for the buys. */
    private void tradeAtOpen(LocalDate d, double pfExposure) {
        for (boolean selling : new boolean[]{true, false}) {
            for (var e : book.entrySet()) {
                Pos p = e.getValue();
                Px px = prices.get(e.getKey()).get(d);
                if (!p.dirty || px == null) continue;
                double delta = Math.floor(p.base * p.stop.exposure() * pfExposure) - p.units;
                if (delta == 0) { p.dirty = false; continue; }
                if ((delta < 0) != selling) continue;
                trade(d, e.getKey(), p, delta, px.open(), p.why);
                p.dirty = false;
            }
        }
    }

    /** New positions and complete exits are never filtered. */
    private static boolean tooSmall(Pos p, double qty, double px, String why) {
        boolean adjustment = why.equals("REBALANCE") || why.equals("PF_TRIM") || why.equals("PF_TOPUP");
        if (!adjustment || p.units == 0 || qty <= -p.units) return false;
        if (Math.abs(qty) * px < minOrderRs || Math.abs(qty) < minQty) return true;
        return why.equals("REBALANCE") && Math.abs(qty) < p.units * driftPct / 100.0;
    }

    private void trade(LocalDate d, String symbol, Pos p, double qty, double px, String why) {
        double tc = cfg.tcRate();
        if (qty > 0) qty = Math.min(qty, Math.floor(cash / (px * (1 + tc))));
        if (qty == 0 || tooSmall(p, qty, px, why)) return;
        cash -= qty * px + Math.abs(qty) * px * tc;
        p.units += qty;
        trades.add(new Fill(d, symbol, qty, px, why));
    }
}