package engine;

import core.sql.dao.DbConfig;
import core.sql.dao.JdbcConfigLoader;
import core.sql.dao.PoolFactory;
import market.PriceRepository;
import market.Px;
import picker.IpRebPicker;
import picker.RebalanceCalendar;
import picker.SingleSymbolPicker;
import picker.TickerPicker;
import stoploss.Config;
import stoploss.PortfolioStop;
import core.DbUtils;
import stoploss.utils.Tables;

import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.Statement;
import java.time.LocalDate;
import java.util.*;

/**
 * java engine.PickerMain [--stock-sl] [--portfolio-sl] [--symbol RELIANCE] [--bench NIFTYBEES]
 *                        [--from yyyy-mm-dd] [--to yyyy-mm-dd] [--sql sql/all.sql] [--trades]
 *                        [--reb-dates 2019-04-30,2019-06-28] [--pipeline sql/algo_pipeline.sql] [--init-capital N]
 *                        [--reb-reset-days 30] [--churn-days 5] [--attr-by-year]
 *                        [--regime-vol 20] [--regime-dd 8] [--min-order 5000] [--min-qty 4] [--drift-pct 10]
 * --reb-reset-days N adds pf_sl_rst / both_sl_rst: rebalance N calendar days after every portfolio exit/buy-back,
 *                      and pf_reb / both_reb: same, plus fresh picks on each exit (purge dropped names first)
 *                      and buy-back (buy toward the new weights, no selling).
 * --reb-dates replaces the SQL calendar (ip_params.rebalance) with your own decision dates.
 * Stage 1 picks (picker.*), stage 2 stops each stock, stage 3 scales the book from the benchmark.
 * No stop switch given: all combinations are compared.
 */
public final class PickerMain {
    public static void main(String[] args) throws Exception {
        System.setOut(new PrintStream(System.out, true, StandardCharsets.UTF_8));
        String symbol = null, bench = "NIFTYBEES", sql = "sql/all.sql";
        LocalDate from = null, to = null;
        boolean stockSl = false, pfSl = false, showTrades = false;
        String pipeline = "algo/turnover/stoploss-java/src/main/sqls/algo_pipeline.sql";
        List<LocalDate> rebDates = null;
        double capital = -1;
        int resetDays = 0;
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--stock-sl" -> stockSl = true;
                case "--portfolio-sl" -> pfSl = true;
                case "--symbol" -> symbol = args[++i].trim().toUpperCase();
                case "--bench" -> bench = args[++i].trim().toUpperCase();
                case "--sql" -> sql = args[++i];
                case "--from" -> from = LocalDate.parse(args[++i]);
                case "--to" -> to = LocalDate.parse(args[++i]);
                case "--trades" -> showTrades = true;
                case "--reb-reset-days" -> resetDays = Integer.parseInt(args[++i]);
                case "--pipeline" -> pipeline = args[++i];
                case "--churn-days" -> Attribution.churnDays = Integer.parseInt(args[++i]);
                case "--attr-by-year" -> Attribution.byYear = true;
                case "--cash-rate" -> PickerBacktest.cashRate = Double.parseDouble(args[++i]);
                case "--regime-vol" -> GatedStop.volPct = Double.parseDouble(args[++i]);
                case "--regime-dd" -> GatedStop.ddPct = Double.parseDouble(args[++i]);
                case "--trim-cooldown" -> GatedStop.trimCooldown = Integer.parseInt(args[++i]);
                case "--trim-override" -> GatedStop.trimOverride = Double.parseDouble(args[++i]);
                case "--buy-cooldown" -> GatedStop.buyCooldown = Integer.parseInt(args[++i]);
                case "--buy-override" -> GatedStop.buyOverride = Double.parseDouble(args[++i]);
                case "--min-order" -> PickerBacktest.minOrderRs = Double.parseDouble(args[++i]);
                case "--min-qty" -> PickerBacktest.minQty = Integer.parseInt(args[++i]);
                case "--drift-pct" -> PickerBacktest.driftPct = Double.parseDouble(args[++i]);
                case "--init-capital" -> capital = Double.parseDouble(args[++i]);
                case "--reb-dates" -> {
                    rebDates = new ArrayList<>();
                    for (String t : args[++i].split(",")) if (!t.isBlank()) rebDates.add(LocalDate.parse(t.trim()));
                }
                default -> throw new IllegalArgumentException("Unknown option " + args[i]);
            }
        }

        List<DbConfig> db = new JdbcConfigLoader().getConfiguration(
                "<list><pool> <poolName>duckdb</poolName><driverClass>org.duckdb.DuckDBDriver</driverClass>"
                        + "<connectionUrl>jdbc:duckdb:</connectionUrl></pool> </list>");
        PoolFactory.getInstance().setup(db.get(0));
        Config cfg = Config.defaults();

        // one connection shared by the picker and the price repository (same in-memory database)
        try (Connection con = DbUtils.getConnection()) {
            cfg = applyParams(con, cfg);                           // init_capital, cost_bps, stt_rate from ip_params
            if (capital > 0) cfg = cfg.withInitCapital(capital);
            PriceRepository repo = new PriceRepository(con);
            TickerPicker picker;
            Map<String, NavigableMap<LocalDate, Px>> prices;
            if (symbol != null) {                                   // any single ticker: 100% weight
                prices = repo.prices(PriceRepository.STOCKS, List.of(symbol));
                if (prices.isEmpty()) prices = repo.prices(PriceRepository.BENCHMARKS, List.of(symbol));
                if (prices.isEmpty()) throw new IllegalArgumentException("No prices for " + symbol);
                if (to != null) prices.put(symbol, prices.get(symbol).headMap(to, true));
                picker = new SingleSymbolPicker(symbol, prices.get(symbol));
            } else {
                if (rebDates != null) new RebalanceCalendar(con, Path.of(pipeline)).useDates(rebDates);
                picker = new IpRebPicker(con);
                prices = null;
            }

            NavigableMap<LocalDate, Map<String, Double>> reb = picker.rebalances(from, to);
            NavigableMap<LocalDate, Px> benchPx = repo.benchmark(bench);

            // Rebalance clock restarts after each portfolio exit / buy-back (second calendar, extra runs)
            NavigableMap<LocalDate, Map<String, Double>> rebReset = null, rebEvt = null;
            if (resetDays > 0) {
                if (symbol != null || rebDates != null || benchPx == null)
                    throw new IllegalArgumentException("--reb-reset-days needs the picker, a benchmark, and no --reb-dates/--symbol");
                LocalDate first = reb.firstKey();
                List<LocalDate> events = GatedStop.enabled()
                        ? GatedStop.eventDates(cfg, benchPx, first)
                        : PortfolioStop.eventDates(cfg, benchPx, first);
                List<LocalDate> decisions = RebalanceCalendar.resetDates(benchPx.navigableKeySet(), first, events, resetDays);
                new RebalanceCalendar(con, Path.of(pipeline)).useDates(decisions);
                rebReset = picker.rebalances(from, to);
                List<LocalDate> withEvents = new ArrayList<>(decisions);
                withEvents.addAll(RebalanceCalendar.eventDecisions(benchPx.navigableKeySet(), events));
                new RebalanceCalendar(con, Path.of(pipeline)).useDates(withEvents);
                rebEvt = picker.rebalances(from, to);
                if (!rebReset.firstKey().equals(first)) System.out.println("[warn] reset calendar starts " + rebReset.firstKey() + " not " + first);
                System.out.printf("[reb] default %d rebalances; reset every %d days: %d rebalances after %d portfolio events%n",
                        reb.size(), resetDays, rebReset.size(), events.size());
            }
            if (prices == null) {
                Set<String> symbols = new TreeSet<>();
                reb.values().forEach(w -> symbols.addAll(w.keySet()));
                if (rebReset != null) rebReset.values().forEach(w -> symbols.addAll(w.keySet()));
                if (rebEvt != null) rebEvt.values().forEach(w -> symbols.addAll(w.keySet()));
                prices = repo.prices(PriceRepository.STOCKS, symbols);
                if (to != null) for (var e : prices.entrySet()) e.setValue(e.getValue().headMap(to, true));
                Set<String> missing = new TreeSet<>(symbols);
                missing.removeAll(prices.keySet());
                if (!missing.isEmpty()) System.out.println("[warn] no prices, weight held as cash: " + missing);
            }
            if (GatedStop.regimeOn() && benchPx != null) GatedStop.printRegime(benchPx, reb.firstKey());
            report(cfg, reb, rebReset, rebEvt, prices, benchPx, bench, stockSl, pfSl, showTrades);
        }
    }

    /** Same source as single.Main: costs and capital come from ip_params when it exists. */
    private static Config applyParams(Connection con, Config cfg) throws java.sql.SQLException {
        try (Statement st = con.createStatement();
             ResultSet ex = st.executeQuery("SELECT count(*) FROM information_schema.tables WHERE lower(table_name) = 'ip_params'")) {
            ex.next();
            if (ex.getInt(1) == 0) { System.out.println("[params] ip_params not found -> Config defaults"); return cfg; }
        }
        try (Statement st = con.createStatement();
             ResultSet rs = st.executeQuery("SELECT init_capital, cost_bps, stt_rate FROM ip_params LIMIT 1")) {
            if (!rs.next()) return cfg;
            System.out.printf("[params] capital %,.0f  cost %.1f bps + stt %.4f per side%n", rs.getDouble(1), rs.getDouble(2), rs.getDouble(3));
            return cfg.withInitCapital(rs.getDouble(1)).withCosts(rs.getDouble(2), rs.getDouble(3));
        }
    }

    static void report(Config cfg, NavigableMap<LocalDate, Map<String, Double>> reb,
                       NavigableMap<LocalDate, Map<String, Double>> rebReset,
                       NavigableMap<LocalDate, Map<String, Double>> rebEvt,
                       Map<String, NavigableMap<LocalDate, Px>> prices,
                       NavigableMap<LocalDate, Px> benchPx, String bench,
                       boolean stockSl, boolean pfSl, boolean showTrades) {
        // Stage 1 only (no stops), then stage 2, stage 3, and 2+3. Stage 3 reads the benchmark, not the picker's NAV.
        var plain = PickerBacktest.run("picker", cfg, reb, prices, false, null);
        List<PickerBacktest.Result> runs = new ArrayList<>(List.of(plain));
        boolean all = !stockSl && !pfSl;
        boolean pfPossible = benchPx != null && !benchPx.isEmpty();
        if ((all || pfSl) && !pfPossible) System.out.println("[warn] no benchmark prices for " + bench + ", portfolio stop skipped");
        if (all || (stockSl && !pfSl)) runs.add(PickerBacktest.run("stock_sl", cfg, reb, prices, true, null));
        if (pfPossible && (all || (pfSl && !stockSl))) runs.add(PickerBacktest.run("pf_sl", cfg, reb, prices, false, benchPx));
        if (pfPossible && (all || (stockSl && pfSl))) runs.add(PickerBacktest.run("both_sl", cfg, reb, prices, true, benchPx));
        if (rebReset != null && pfPossible) {
            if (all || (pfSl && !stockSl)) runs.add(PickerBacktest.run("pf_sl_rst", cfg, rebReset, prices, false, benchPx));
            if (all || (stockSl && pfSl)) runs.add(PickerBacktest.run("both_sl_rst", cfg, rebReset, prices, true, benchPx));
        }
        if (rebEvt != null && pfPossible) {
            if (all || (pfSl && !stockSl)) runs.add(PickerBacktest.run("pf_reb", cfg, rebEvt, prices, false, benchPx, true));
            if (all || (stockSl && pfSl)) runs.add(PickerBacktest.run("both_reb", cfg, rebEvt, prices, true, benchPx, true));
        }

        List<String> names = new ArrayList<>();
        List<NavigableMap<LocalDate, Double>> curves = new ArrayList<>();
        if (benchPx != null) {
            NavigableMap<LocalDate, Double> b = new TreeMap<>();
            benchPx.subMap(plain.equity().firstKey(), true, plain.equity().lastKey(), true)
                    .forEach((d, p) -> b.put(d, p.close()));
            if (!b.isEmpty()) { names.add(bench); curves.add(b); }
        }
        runs.forEach(r -> { names.add(r.name()); curves.add(r.equity()); });

        TreeSet<Integer> years = new TreeSet<>();
        plain.equity().keySet().forEach(d -> years.add(d.getYear()));
        List<String[]> ret = new ArrayList<>(), dd = new ArrayList<>();
        for (int y : years) {
            String[] r = new String[curves.size() + 1], m = new String[curves.size() + 1];
            r[0] = m[0] = String.valueOf(y);
            for (int i = 0; i < curves.size(); i++) {
                var year = curves.get(i).subMap(LocalDate.of(y, 1, 1), true, LocalDate.of(y, 12, 31), true);
                if (year.isEmpty()) { r[i + 1] = m[i + 1] = ""; continue; }
                var before = curves.get(i).lowerEntry(year.firstKey());     // last year's close
                double start = before != null ? before.getValue() : year.firstEntry().getValue();
                double peak = start, worst = 0;
                for (double v : year.values()) { peak = Math.max(peak, v); worst = Math.min(worst, v / peak - 1); }
                r[i + 1] = Tables.f1((year.lastEntry().getValue() / start - 1) * 100);
                m[i + 1] = Tables.f1(worst * 100);
            }
            ret.add(r);
            dd.add(m);
        }
        for (var r : runs) {
            double peak = cfg.initCapital(), worst = 0;                  // whole period, cash included
            for (double v : r.equity().values()) { peak = Math.max(peak, v); worst = Math.min(worst, v / peak - 1); }
            System.out.printf("%-11s final equity %,.0f   trades %d   max_dd %.1f%%   cash interest %,.0f%n",
                    r.name(), r.equity().lastEntry().getValue(), r.trades().size(), worst * 100, r.interest());
        }

        Attribution.print(cfg, runs, prices);

        if (showTrades) {
            var last = runs.get(runs.size() - 1);
            List<String[]> rows = new ArrayList<>();
            for (var t : last.trades()) {
                rows.add(new String[]{t.date().toString(), t.symbol(), t.qty() > 0 ? "BUY" : "SELL",
                        Tables.n0(Math.abs(t.qty())), Tables.n2(t.price()), t.reason()});
            }
            /**
             Tables.print("TRADES " + last.name(), "LLLRRL",
             new String[]{"date", "symbol", "side", "qty", "price", "reason"}, rows);
             */
            Tables.csv( "TRADES " + last.name(), "LLLRRL",
                    new String[]{"date", "symbol", "side", "qty", "price", "reason"}, rows);
        }
        List<String> header = new ArrayList<>(List.of("yr"));
        header.addAll(names);
        String align = "R".repeat(header.size());
        Tables.print("MAX DRAWDOWN % WITHIN YEAR", align, header.toArray(String[]::new), dd);
        Tables.print("YEARLY RETURN %", align, header.toArray(String[]::new), ret);

    }
}