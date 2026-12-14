package engine;

import market.Px;
import stoploss.Config;
import stoploss.utils.Tables;

import java.time.LocalDate;
import java.util.*;

/**
 * Where each run makes and loses money, built only from Result.trades().
 * P&L uses weighted-average cost; costs are |qty| * price * tcRate, as in PickerBacktest.trade().
 * Churn: a fill reversed on the same symbol within churnDays trading days (shares matched first-in first-out).
 */
final class Attribution {
    static int churnDays = 5;
    static boolean byYear = false;

    private static final class Inv { double qty, avg, buyFees; }

    private static final class Stat {
        int trades, odd, sells;
        double turnover, cost, gross, net;
    }

    private static final class Churn {
        int flips;
        double value, priceLoss, cost;
        void add(double v, double loss, double c) { flips++; value += v; priceLoss += loss; cost += c; }
    }

    /** A fill with shares not yet reversed. */
    private static final class Open {
        final PickerBacktest.Fill fill;
        final int day;
        double left;
        Open(PickerBacktest.Fill fill, int day) { this.fill = fill; this.day = day; this.left = Math.abs(fill.qty()); }
    }

    private Attribution() { }

    static void print(Config cfg, List<PickerBacktest.Result> runs, Map<String, NavigableMap<LocalDate, Px>> prices) {
        double tc = cfg.tcRate();
        List<String[]> reasons = new ArrayList<>(), years = new ArrayList<>(), recon = new ArrayList<>(),
                pairs = new ArrayList<>(), churnYears = new ArrayList<>();

        for (var r : runs) {
            Map<String, Stat> byReason = new TreeMap<>(), byYearReason = new TreeMap<>();
            Map<String, Churn> byPair = new TreeMap<>(), byChurnYear = new TreeMap<>();
            Map<String, Inv> inv = new TreeMap<>();
            Map<String, Deque<Open>> open = new HashMap<>();
            Map<LocalDate, Integer> dayNo = new HashMap<>();
            for (LocalDate d : r.equity().keySet()) dayNo.put(d, dayNo.size());
            double realized = 0, costs = 0;

            for (var t : r.trades()) {
                double q = Math.abs(t.qty()), value = q * t.price(), cost = value * tc;
                boolean sell = t.qty() < 0;
                Inv i = inv.computeIfAbsent(t.symbol(), k -> new Inv());
                double gross = 0, net = 0;
                if (sell) {
                    double buyShare = i.qty > 0 ? i.buyFees * Math.min(1, q / i.qty) : 0;
                    gross = q * (t.price() - i.avg);
                    net = gross - cost - buyShare;
                    i.buyFees -= buyShare;
                    i.qty -= q;
                } else {
                    i.avg = (i.avg * i.qty + value) / (i.qty + q);
                    i.qty += q;
                    i.buyFees += cost;
                }
                realized += gross;
                costs += cost;

                for (Stat s : new Stat[]{
                        byReason.computeIfAbsent(t.reason(), k -> new Stat()),
                        byYearReason.computeIfAbsent(t.date().getYear() + "|" + t.reason(), k -> new Stat())}) {
                    s.trades++;
                    if (q <= 3) s.odd++;
                    s.turnover += value;
                    s.cost += cost;
                    if (sell) { s.sells++; s.gross += gross; s.net += net; }
                }

                // ---- churn: does this fill reverse a recent opposite one? ----
                int day = dayNo.get(t.date());
                Deque<Open> queue = open.computeIfAbsent(t.symbol(), k -> new ArrayDeque<>());
                queue.removeIf(o -> day - o.day > churnDays);
                Open mine = new Open(t, day);
                for (Iterator<Open> it = queue.iterator(); it.hasNext() && mine.left > 0; ) {
                    Open o = it.next();
                    if ((o.fill.qty() < 0) == sell) continue;
                    double m = Math.min(mine.left, o.left);
                    double buyPx = sell ? o.fill.price() : t.price();
                    double sellPx = sell ? t.price() : o.fill.price();
                    double matched = m * t.price(), loss = m * (buyPx - sellPx), both = m * (buyPx + sellPx) * tc;
                    byPair.computeIfAbsent(o.fill.reason() + " -> " + t.reason(), k -> new Churn()).add(matched, loss, both);
                    byChurnYear.computeIfAbsent(String.valueOf(t.date().getYear()), k -> new Churn()).add(matched, loss, both);
                    mine.left -= m;
                    o.left -= m;
                    if (o.left <= 0) it.remove();
                }
                if (mine.left > 0) queue.add(mine);
            }

            // ---- reconciliation: realized + open - costs must equal the equity change ----
            LocalDate end = r.equity().lastKey();
            double openPnl = 0;
            for (var e : inv.entrySet()) {
                if (e.getValue().qty == 0) continue;
                double close = prices.get(e.getKey()).floorEntry(end).getValue().close();
                openPnl += e.getValue().qty * (close - e.getValue().avg);
            }
            double change = r.equity().lastEntry().getValue() - cfg.initCapital();
            recon.add(new String[]{r.name(), Tables.n0(realized), Tables.n0(openPnl), Tables.n0(costs),
                    Tables.n0(r.interest()), Tables.n0(change), Tables.n0(realized + openPnl - costs + r.interest() - change)});

            byReason.forEach((k, s) -> reasons.add(row(s, r.name(), k)));
            byYearReason.forEach((k, s) -> years.add(row(s, r.name(), k.substring(0, 4), k.substring(5))));
            byPair.entrySet().stream()
                    .sorted((a, b) -> Double.compare(b.getValue().priceLoss + b.getValue().cost,
                            a.getValue().priceLoss + a.getValue().cost))
                    .forEach(e -> pairs.add(row(e.getValue(), r.name(), e.getKey())));
            byChurnYear.forEach((k, c) -> churnYears.add(row(c, r.name(), k)));
        }

        String[] stat = {"trades", "qty_1_to_3", "avg_ticket", "turnover", "cost", "sells", "gross_pnl", "net_pnl"};
        String[] churn = {"flips", "matched_value", "price_loss", "cost_2_legs", "total_drag"};
        Tables.print("ATTRIBUTION BY REASON", "LLRRRRRRRR", head(stat, "run", "reason"), reasons);
        if (byYear) Tables.print("ATTRIBUTION BY YEAR AND REASON", "LLLRRRRRRRR", head(stat, "run", "yr", "reason"), years);
        Tables.print("RECONCILIATION (diff should be 0)", "LRRRRRR",
                new String[]{"run", "realized_gross", "open_pnl", "costs", "interest", "equity_change", "diff"}, recon);
        Tables.print("CHURN <= " + churnDays + " trading days, by reason pair (positive = money lost)", "LLRRRRR",
                head(churn, "run", "first -> reversed_by"), pairs);
        Tables.print("CHURN <= " + churnDays + " trading days, by year", "LLRRRRR", head(churn, "run", "yr"), churnYears);
    }

    private static String[] head(String[] cols, String... keys) {
        List<String> out = new ArrayList<>(List.of(keys));
        out.addAll(List.of(cols));
        return out.toArray(String[]::new);
    }

    private static String[] row(Stat s, String... keys) {
        return head(new String[]{String.valueOf(s.trades), String.valueOf(s.odd), Tables.n0(s.turnover / s.trades),
                Tables.n0(s.turnover), Tables.n0(s.cost), String.valueOf(s.sells),
                s.sells == 0 ? "" : Tables.n0(s.gross), s.sells == 0 ? "" : Tables.n0(s.net)}, keys);
    }

    private static String[] row(Churn c, String... keys) {
        return head(new String[]{String.valueOf(c.flips), Tables.n0(c.value), Tables.n0(c.priceLoss),
                Tables.n0(c.cost), Tables.n0(c.priceLoss + c.cost)}, keys);
    }
}