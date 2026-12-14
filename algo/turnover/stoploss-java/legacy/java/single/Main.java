package single;

import stoploss.Config;
import stoploss.utils.Tables;

import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.time.LocalDate;

/**
 * Usage: java single.Main [--sql sql/all.sql] [--bench NIFTYBEES | --symbol RELIANCE] [--close-only]
 *                           [--db file.duckdb [--no-views]] [--gap-open] [--exit-next-open]
 *                           [--init-capital N] [--from yyyy-mm-dd] [--to yyyy-mm-dd] [--plain]
 * Default flow: open an IN-MEMORY DuckDB -> run sql/all.sql (creates views over your parquet files)
 *               -> read benchmark_prices / ticker_prices_extended + ip_params -> backtest -> tables.
 * Parquet paths inside all.sql are resolved from the directory you start the program in (like the DuckDB CLI).
 * --db opens a persistent file instead of in-memory. --csv / --demo bypass DuckDB (testing only).
 */
public final class Main {
    public static void main(String[] args) throws Exception {
        System.setOut(new PrintStream(System.out, true, StandardCharsets.UTF_8));

        Config cfg = Config.defaults();
        String csv = null, db = null, symbol = null, bench = "NIFTYBEES", sql = "sql/all.sql";
        boolean noViews = false, closeOnly = false, demo = false; LocalDate from = null, to = null;
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--csv" -> csv = args[++i];
                case "--db" -> db = args[++i];
                case "--symbol" -> symbol = args[++i];
                case "--bench" -> bench = args[++i];
                case "--sql" -> sql = args[++i];
                case "--no-views" -> noViews = true;
                case "--close-only" -> closeOnly = true;
                case "--gap-open" -> cfg = cfg.withGttFillMode(Config.GttFillMode.GAP_OPEN);
                case "--exit-next-open" -> cfg = cfg.withExitFillMode(Config.ExitFillMode.NEXT_OPEN);
                case "--init-capital" -> cfg = cfg.withInitCapital(Double.parseDouble(args[++i]));
                case "--from" -> from = LocalDate.parse(args[++i]);
                case "--to" -> to = LocalDate.parse(args[++i]);
                case "--plain" -> Tables.fancy = false;
                case "--demo" -> demo = true;
                default -> throw new IllegalArgumentException("Unknown option " + args[i]);
            }
        }

        PriceTable prices;
        try (DuckDbSource src = new DuckDbSource(db, noViews)) {
            cfg = src.applyParams(cfg);                        // init_capital, cost_bps, stt_rate from ip_params
            if (symbol != null) { prices = src.stock(symbol, closeOnly); cfg = cfg.withSymbol(symbol); }
            else { prices = src.market(bench, closeOnly); cfg = cfg.withSymbol(bench); }
        }

        Backtest.Result r = Backtest.run(cfg, prices);

        LocalDate lastDate = r.daily().get(r.daily().size() - 1).date();
        if (to == null) to = lastDate;
        if (from == null) from = to.minusDays(365);

        Reports.config(cfg);
        /**
        Reports.summary(r);
        Reports.byYear(r);
        Reports.entryExitLog(r);
        Reports.gttBook(r.gtt());

        Reports.ledger(r, from, to);
        Reports.fund(r.portfolio().fund(), from, to);
         */
         Reports.tradeStatement(r, LocalDate.of(2026,1,1),
                 LocalDate.of(2026,12,7), 100_000.0);
         Reports.yearly(r);
    }
}
