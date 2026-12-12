--  ENSEMBLE OF PRICE AND TURNOVER.
-- 'nifty50' ,'midcap150','smallcap250','handpicked'
-- MID150BEES, JUNIORBEES, NIFTYBEES

CREATE OR REPLACE TABLE ip_params AS SELECT
  DATE '2019-01-01'    AS start_date,
  320                  AS warmup_days,
  'NIFTYBEES.NS'       AS bench_ticker,
  'NIFTYBEES'          AS bench_sym,
  ['nifty50']          AS caps,                -- used when universe_mode = 'label'
  44                   AS top_n,               -- used when universe_mode = 'pit_turnover'
  'monthly'              AS rebalance,           --  none | 5days | 15days | monthly | quarterly | semiannual | annual | never
  5.0                  AS cost_bps,            -- per rupee traded
  0.001                AS stt_rate,            --  0.1% STT on EVERY buy and EVERY sell (round trip = 0.2%)
  10000000.0            AS init_capital,
  -- ensemble of two top-n rankings (sel_mode = 'turnover' reproduces the original single ranking exactly)
  'ensemble'           AS sel_mode,            -- ensemble | turnover
  0.80                 AS ens_turnover,        -- share of the book that follows the turnover ranking
                                               -- (the rest, 1 - ens_turnover, follows positive price movement)
  50                   AS mom_days,            -- price movement = close / close[mom_days sessions ago] - 1
  'value'              AS mom_wt,              -- value: weight ~ size of the rise | rank: weight ~ rank (flatter)

  -- VIX gate. risk_off = no tickers suggested on that date (book goes to cash). First match wins:
  --   1) VIX outside [vix_rise_max, vix_fall_max]        -> invest
  --   2) falling: roc_fall <= vix_fall_roc               -> invest
  --   3) rising : roc_rise >= vix_rise_roc               -> stay out
  --   4) otherwise                                       -> invest
  -- roc_rise = vix_close / vix_close[vix_rise_days sessions ago] - 1
  -- roc_fall = vix_close / vix_close[vix_fall_days sessions ago] - 1
  19                   AS vix_rise_days,       -- look-back (sessions) for the rise test
  15.0                 AS vix_rise_max,        -- lower edge of the band
  0.25                 AS vix_rise_roc,        -- rising  if roc_rise >= this (+25%);  999 = never rising
  05                    AS vix_fall_days,       -- look-back (sessions) for the fall test
  25.0                 AS vix_fall_max,        -- upper edge of the band (999 = band applies to every VIX above vix_rise_max)
  -999                AS vix_fall_roc,        -- falling if roc_fall <= this (-10%);  -999 = never falling
  '^INDIAVIX'          AS vix_ticker,
  'INDIAVIX'           AS vix_sym;

-- ---------- ingest ----------
CREATE OR REPLACE TABLE ip_stocks AS
SELECT date, open, high, low, close, volume, market_cap, symbol FROM (
  SELECT CAST("Date" AS DATE) AS date, CAST("Open" AS DOUBLE) AS open, CAST("High" AS DOUBLE) AS high,
         CAST("Low" AS DOUBLE) AS low, CAST("Close" AS DOUBLE) AS close, CAST("Volume" AS BIGINT) AS volume,
         LOWER(TRIM(CAST("market_cap" AS VARCHAR))) AS market_cap,
         CASE WHEN UPPER(TRIM(CAST("nse_symbol" AS VARCHAR))) IS NOT NULL AND UPPER(TRIM(CAST("nse_symbol" AS VARCHAR))) <> ''
              THEN UPPER(TRIM(CAST("nse_symbol" AS VARCHAR))) ELSE UPPER(TRIM(CAST("Ticker" AS VARCHAR))) END AS symbol
  FROM ticker_prices_extended t CROSS JOIN ip_params p
  WHERE "Close" > 0 AND "Open" > 0 AND "High" >= "Low" AND "Volume" > 0
    AND CAST("Date" AS DATE) >= p.start_date - p.warmup_days
    AND list_contains(p.caps, t.market_cap)
) x
QUALIFY row_number() OVER (PARTITION BY symbol, date ORDER BY volume DESC) = 1;

CREATE OR REPLACE TABLE ip_bench AS
SELECT date, bench_close FROM (
  SELECT CAST("Date" AS DATE) AS date, CAST("Close" AS DOUBLE) AS bench_close
  FROM benchmark_prices b CROSS JOIN ip_params p
  WHERE (UPPER("Ticker") = UPPER(p.bench_ticker) OR UPPER("nse_symbol") = UPPER(p.bench_sym))
    AND CAST("Date" AS DATE) >= p.start_date - p.warmup_days
) x
QUALIFY row_number() OVER (PARTITION BY date ORDER BY bench_close DESC) = 1;

CREATE OR REPLACE TABLE ip_vix AS
WITH base AS (
  SELECT date, vix_close, row_number() OVER (ORDER BY date) AS rn FROM (
    SELECT CAST("Date" AS DATE) AS date, CAST("Close" AS DOUBLE) AS vix_close
    FROM benchmark_prices b CROSS JOIN ip_params p
    WHERE (UPPER("Ticker") = UPPER(p.vix_ticker) OR UPPER("nse_symbol") = UPPER(p.vix_sym))
      AND CAST("Date" AS DATE) >= p.start_date - p.warmup_days
      AND "Close" > 0
  ) x
  QUALIFY row_number() OVER (PARTITION BY date ORDER BY vix_close DESC) = 1
), roc AS (
  SELECT b.date, b.vix_close,
         b.vix_close / mr.vix_close - 1.0 AS vix_roc_rise,
         b.vix_close / mf.vix_close - 1.0 AS vix_roc_fall
  FROM base b CROSS JOIN ip_params p
  LEFT JOIN base mr ON mr.rn = b.rn - p.vix_rise_days
  LEFT JOIN base mf ON mf.rn = b.rn - p.vix_fall_days
)
SELECT r.date, r.vix_close, r.vix_roc_rise, r.vix_roc_fall,
       CASE WHEN r.vix_close < p.vix_rise_max OR r.vix_close > p.vix_fall_max THEN false   -- 1) outside band: invest
            WHEN coalesce(r.vix_roc_fall <= p.vix_fall_roc, false)             THEN false   -- 2) falling: invest
            WHEN coalesce(r.vix_roc_rise >= p.vix_rise_roc, false)             THEN true    -- 3) rising: stay out
            ELSE false                                                                      -- 4) otherwise: invest
       END AS risk_off
FROM roc r CROSS JOIN ip_params p;

CREATE OR REPLACE TABLE ip_feat AS
WITH ip_feat_base as (
    SELECT symbol, date, market_cap, open, close,
       row_number() OVER (PARTITION BY symbol ORDER BY date) AS rn,
       CASE WHEN count(*) OVER w = 60 THEN avg(close * CAST(volume AS DOUBLE)) OVER w END AS to60
    FROM ip_stocks
    WINDOW w AS (PARTITION BY symbol ORDER BY date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)
), ip_feat_mom AS (       -- price movement over the last mom_days sessions of the same symbol
    SELECT b.symbol, b.date, b.market_cap, b.open, b.close, b.to60, b.close / m.close - 1.0 AS mom
    FROM ip_feat_base b CROSS JOIN ip_params p
    LEFT JOIN ip_feat_base m ON m.symbol = b.symbol AND m.rn = b.rn - p.mom_days
)
select f.*, p.*, v.vix_close, v.vix_roc_rise, v.vix_roc_fall
from ip_feat_mom f CROSS JOIN ip_params p
ASOF LEFT JOIN ip_vix v ON f.date >= v.date          -- latest VIX close on or before the date (no look-ahead)
where f.date >= p.start_date and f.to60 is not NULL
  and (v.risk_off IS NULL OR NOT v.risk_off);   -- risk_off  =>  zero rows  =>  zero suggestions

-- ---------- turnover versus close-to-close price direction ----------
-- Turnover proxy = close * volume. Returns use today's close versus the prior
-- available close for the same symbol. The first available row per symbol is excluded.
-- Universe selection follows ip_params: market_cap labels, or daily top-N by trailing
-- 60-session turnover. For pit_turnover, the top-N ranking is recalculated each date.
CREATE OR REPLACE TABLE ip_turnover_daily AS
WITH price_returns AS (
  SELECT symbol, date, market_cap, close,
         close * CAST(volume AS DOUBLE) AS traded_value,
         close / lag(close) OVER (PARTITION BY symbol ORDER BY date) - 1.0 AS close_to_close_return
  FROM ip_stocks
), ranked AS (
  SELECT symbol, date, to60,
         row_number() OVER (PARTITION BY date ORDER BY to60 DESC, symbol) AS turnover_rk
  FROM ip_feat
  WHERE to60 IS NOT NULL
)
SELECT r.symbol, r.date, r.close, r.traded_value, r.close_to_close_return,
       CASE WHEN r.close_to_close_return > 0 THEN 'POSITIVE'
            WHEN r.close_to_close_return < 0 THEN 'NEGATIVE'
            ELSE 'FLAT' END AS movement
FROM price_returns r
JOIN ranked k ON k.symbol = r.symbol AND k.date = r.date
CROSS JOIN ip_params p
WHERE r.date >= p.start_date
  AND r.close_to_close_return IS NOT NULL
  AND k.turnover_rk <= p.top_n;

-- calendaring allignment to trade days and rebalance schedule ---
CREATE OR REPLACE TABLE ip_cal AS
SELECT row_number() OVER (ORDER BY date) - 1 AS idx, date AS dt
FROM ip_bench WHERE date >= (SELECT start_date FROM ip_params);

-- VIX gate per trading day (for algo_pipeline.sql: risk_off = 1 means hold cash / no picks)
CREATE OR REPLACE TABLE ip_vix_gate AS
SELECT c.idx, c.dt, v.vix_close, v.vix_roc_rise, v.vix_roc_fall, coalesce(v.risk_off, false) AS risk_off
FROM ip_cal c
ASOF LEFT JOIN ip_vix v ON c.dt >= v.date;

-- =====================================================================================
-- REBALANCE CALENDAR
--   ip_reb_interval()  -> comma separated decision dates produced by ip_params.rebalance (standalone use)
--   ip_reb(dec_dts)    -> the schedule table for ANY comma separated list of decision dates
--                         ('2019-04-30,2019-06-28' ; dates are snapped back to the last trading day <= date;
--                          NULL or '' = use ip_reb_interval()). The first trading day is always included so the
--                          book is invested from the start; the last trading day cannot be a decision date.
--   Java: CREATE OR REPLACE TABLE ip_reb AS SELECT * FROM ip_reb('2019-04-30,2019-06-28');  then re-run algo_pipeline.sql
-- =====================================================================================
CREATE OR REPLACE MACRO ip_reb_interval() AS (
  SELECT string_agg(strftime(dec_dt, '%Y-%m-%d'), ',' ORDER BY dec_dt)
  FROM (
    SELECT c.dt AS dec_dt
    FROM (SELECT idx, dt, lead(dt) OVER (ORDER BY idx) AS nxt FROM ip_cal) c CROSS JOIN ip_params p
    WHERE c.nxt IS NOT NULL
      AND CASE p.rebalance
            WHEN '5days'      THEN c.idx % 5 = 0
            WHEN '15days'     THEN c.idx % 15 = 0
            WHEN 'monthly'    THEN date_trunc('month', c.dt)   <> date_trunc('month', c.nxt)
            WHEN 'quarterly'  THEN date_trunc('quarter', c.dt) <> date_trunc('quarter', c.nxt)
            WHEN 'semiannual' THEN (year(c.dt) * 2 + (month(c.dt) - 1) // 6) <> (year(c.nxt) * 2 + (month(c.nxt) - 1) // 6)
            WHEN 'annual'     THEN year(c.dt) <> year(c.nxt)
            ELSE false END
  )
);

CREATE OR REPLACE MACRO ip_reb(dec_dts) AS TABLE (
  WITH src AS (
    SELECT CASE WHEN coalesce(trim(dec_dts), '') = '' THEN ip_reb_interval() ELSE dec_dts END AS s
  ),
  parts AS (SELECT unnest(string_split(s, ',')) AS x FROM src),
  want AS (SELECT CAST(trim(x) AS DATE) AS d FROM parts WHERE trim(x) <> ''),
  snapped AS (                                     -- last trading day on or before each wanted date
    SELECT DISTINCT c.idx
    FROM want w ASOF JOIN ip_cal c ON w.d >= c.dt
    UNION
    SELECT 0                                       -- always start invested
  ),
  f AS (
    SELECT s.idx AS dec_idx, c.dt AS dec_dt
    FROM snapped s JOIN ip_cal c ON c.idx = s.idx
    WHERE s.idx < (SELECT max(idx) FROM ip_cal)    -- needs a next session to execute on
  )
  SELECT row_number() OVER (ORDER BY dec_idx) - 1 AS k, dec_idx, dec_dt, dec_idx + 1 AS exec_idx,
         (SELECT dt FROM ip_cal WHERE idx = f.dec_idx + 1) AS exec_dt
  FROM f
);

-- standalone default: the calendar from ip_params.rebalance
CREATE OR REPLACE TABLE ip_reb AS SELECT * FROM ip_reb(NULL);
