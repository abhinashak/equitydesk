-- call_trades(dates_csv): one row per call trade for the given signal dates.
--
--   SELECT * FROM call_trades('2026-12-03,2026-12-10');
--
-- dates_csv  comma-separated list of signal dates (the momentum EXIT / SELL dates from
--            portfolio_orders.csv).  A call is bought at the NIFTYBEES close of each date and held
--            22 trading days.  Open trades (exit not yet known) are returned with NULL exit_*.
CREATE OR REPLACE MACRO call_trades(dates_csv) AS TABLE
    WITH n AS (
        SELECT
            "date" AS entry_date,
            close  AS entry_close,
            LEAD("date", 22) OVER (PARTITION BY nse_symbol ORDER BY "date") AS exit_date,
            LEAD(close, 22)  OVER (PARTITION BY nse_symbol ORDER BY "date") AS exit_close
        FROM benchmark_prices
        WHERE nse_symbol = 'NIFTYBEES'
    ),
    ix AS (
        SELECT "date" AS d, close AS nifty_close
        FROM benchmark_prices
        WHERE nse_symbol = '^NSEI'
    ),
    e AS (
        SELECT DISTINCT CAST(TRIM(x) AS DATE) AS signal_date
        FROM (SELECT UNNEST(STRING_SPLIT(dates_csv, ',')) AS x)
        WHERE TRIM(x) <> ''
    )
    SELECT n.entry_date, n.entry_close, ix.nifty_close, n.exit_date, n.exit_close
    FROM n
    INNER JOIN e  ON n.entry_date = e.signal_date
    LEFT  JOIN ix ON ix.d = n.entry_date
    ORDER BY n.entry_date;