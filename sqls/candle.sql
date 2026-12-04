CREATE OR REPLACE VIEW candles_recent_15m AS
     SELECT
         regexp_extract(filename, 'ticker=([^/]+)', 1) AS nse_symbol,
         strptime(
             trim(candle[1]::VARCHAR, '"'),
             '%Y-%m-%dT%H:%M:%S%z'
         ) AS candle_ts,
         CAST(timezone('Asia/Kolkata', candle_ts) AS DATE) AS trade_date,
         candle[2]::DOUBLE AS candle_open,
         candle[3]::DOUBLE AS candle_high,
         candle[4]::DOUBLE AS candle_low,
         candle[5]::DOUBLE AS candle_close,
         candle[6]::BIGINT AS candle_volume,
         EXTRACT(HOUR FROM timezone('Asia/Kolkata', candle_ts)) AS hr,
         EXTRACT(MINUTE FROM timezone('Asia/Kolkata', candle_ts)) AS mins
     FROM read_json_auto(
         'data/candle/recent/ticker=*/data.json',
         filename = true
     ),
     UNNEST(data.candles) AS t(candle);
-- select * from candles_recent_15m limit 10;

-------------------------------------------
-- This is all historical candles.
-------------------------------------------
CREATE OR REPLACE VIEW candles_15m AS
SELECT
    symbol AS nse_symbol,
    "date" AS candle_ts,
    CAST(timezone('Asia/Kolkata', "date") AS DATE) AS trade_date,
    open AS candle_open,
    high AS candle_high,
    low AS candle_low,
    close AS candle_close,
    volume AS candle_volume,
    EXTRACT(HOUR FROM timezone('Asia/Kolkata', "date")) AS hr,
    EXTRACT(MINUTE FROM timezone('Asia/Kolkata', "date")) AS mins
FROM 'data/candle/candles_2015_2025.parquet';
-- select * from candles_15m limit 10;

-------------------------------------------
-- This is pct_candles_15m.
-------------------------------------------
SET VARIABLE use_recent = TRUE;
create or replace view pct_candles_15m as
    WITH base_candles AS (
        SELECT * FROM candles_recent_15m WHERE getvariable('use_recent')
        UNION ALL
        SELECT * FROM candles_15m WHERE NOT getvariable('use_recent')
         ),
     daily_summary AS (
             SELECT
                 nse_symbol,
                 trade_date,
                 MAX(CASE WHEN hr = 9 AND mins = 15 THEN candle_open END) AS day_open,
                 MAX(candle_high) AS day_high,
                 MIN(candle_low) AS day_low,
                 MAX(CASE WHEN hr = 15 AND mins = CASE WHEN getvariable('use_recent') THEN 0  ELSE 15  END THEN candle_close END) AS day_close,
                 SUM(candle_volume) AS day_volume,
                 AVG(candle_volume) AS avg_day_volume
             FROM base_candles
             GROUP BY nse_symbol, trade_date
         ),
         daily_with_prev AS (
             SELECT
                 nse_symbol,
                 trade_date,
                 LAG(day_close) OVER (PARTITION BY nse_symbol ORDER BY trade_date) AS prev_day_close_price,
                 LAG(avg_day_volume) OVER (PARTITION BY nse_symbol ORDER BY trade_date) AS prev_day_avg_volume,
                 day_open,
                 day_high,
                 day_low,
                 day_close,
                 day_volume
             FROM daily_summary
         ), pct_candles as (
         SELECT
                      b.nse_symbol,
                      b.trade_date,
                      d.prev_day_close_price,
                      d.prev_day_avg_volume,
                      d.day_open,
                      d.day_high,
                      d.day_low,
                      d.day_close,
                      d.day_volume,
                      b.candle_ts,
                      b.candle_open,
                      b.candle_high,
                      b.candle_low,
                      b.candle_close,
                      b.candle_volume,
                    strftime(candle_ts AT TIME ZONE 'Asia/Kolkata', '%H:%M') AS candle_slot,
                    ROUND((100*(candle_close - prev_day_close_price) / NULLIF(prev_day_close_price, 0)) , 2) AS close_pct,
                    ROUND((100*(candle_volume - prev_day_avg_volume)  / NULLIF(prev_day_avg_volume, 0)) ,2) AS vol_pct

                  FROM base_candles b
                  JOIN daily_with_prev d
                      ON b.nse_symbol = d.nse_symbol
                     AND b.trade_date = d.trade_date and prev_day_close_price is not NULL and candle_volume > 0
                  ORDER BY b.candle_ts )
        SELECT
            nse_symbol as ticker,
            trade_date,
            ROUND(MAX(prev_day_close_price), 2) AS prev_day_close_price,
            MAX(prev_day_avg_volume)          AS prev_day_avg_volume,
            ROUND(MAX(day_open), 2)       AS day_open,
            ROUND(MAX(day_high), 2)       AS day_high,
            ROUND(MAX(day_low), 2)        AS day_low,
            ROUND(MAX(day_close), 2)      AS day_close,
            MAX(day_volume)               AS day_volume,
            -- Price % change slots
            MAX(CASE WHEN candle_slot = '09:15' THEN close_pct END) AS p_09_15_pct,
            MAX(CASE WHEN candle_slot = '09:30' THEN close_pct END) AS p_09_30_pct,
            MAX(CASE WHEN candle_slot = '09:45' THEN close_pct END) AS p_09_45_pct,
            MAX(CASE WHEN candle_slot = '10:00' THEN close_pct END) AS p_10_00_pct,
            MAX(CASE WHEN candle_slot = '10:15' THEN close_pct END) AS p_10_15_pct,
            MAX(CASE WHEN candle_slot = '10:30' THEN close_pct END) AS p_10_30_pct,
            MAX(CASE WHEN candle_slot = '10:45' THEN close_pct END) AS p_10_45_pct,
            MAX(CASE WHEN candle_slot = '11:00' THEN close_pct END) AS p_11_00_pct,
            MAX(CASE WHEN candle_slot = '11:15' THEN close_pct END) AS p_11_15_pct,
            MAX(CASE WHEN candle_slot = '11:30' THEN close_pct END) AS p_11_30_pct,
            MAX(CASE WHEN candle_slot = '11:45' THEN close_pct END) AS p_11_45_pct,
            MAX(CASE WHEN candle_slot = '12:00' THEN close_pct END) AS p_12_00_pct,
            MAX(CASE WHEN candle_slot = '12:15' THEN close_pct END) AS p_12_15_pct,
            MAX(CASE WHEN candle_slot = '12:30' THEN close_pct END) AS p_12_30_pct,
            MAX(CASE WHEN candle_slot = '12:45' THEN close_pct END) AS p_12_45_pct,
            MAX(CASE WHEN candle_slot = '13:00' THEN close_pct END) AS p_13_00_pct,
            MAX(CASE WHEN candle_slot = '13:15' THEN close_pct END) AS p_13_15_pct,
            MAX(CASE WHEN candle_slot = '13:30' THEN close_pct END) AS p_13_30_pct,
            MAX(CASE WHEN candle_slot = '13:45' THEN close_pct END) AS p_13_45_pct,
            MAX(CASE WHEN candle_slot = '14:00' THEN close_pct END) AS p_14_00_pct,
            MAX(CASE WHEN candle_slot = '14:15' THEN close_pct END) AS p_14_15_pct,
            MAX(CASE WHEN candle_slot = '14:30' THEN close_pct END) AS p_14_30_pct,
            MAX(CASE WHEN candle_slot = '14:45' THEN close_pct END) AS p_14_45_pct,
            MAX(CASE WHEN candle_slot = '15:00' THEN close_pct END) AS p_15_00_pct,
            CAST(NULL AS DOUBLE) AS p_15_15_pct,
            -- Volume % change slots (vs prev_day_volume / 23)
            MAX(CASE WHEN candle_slot = '09:15' THEN vol_pct END) AS v_09_15_pct,
            MAX(CASE WHEN candle_slot = '09:30' THEN vol_pct END) AS v_09_30_pct,
            MAX(CASE WHEN candle_slot = '09:45' THEN vol_pct END) AS v_09_45_pct,
            MAX(CASE WHEN candle_slot = '10:00' THEN vol_pct END) AS v_10_00_pct,
            MAX(CASE WHEN candle_slot = '10:15' THEN vol_pct END) AS v_10_15_pct,
            MAX(CASE WHEN candle_slot = '10:30' THEN vol_pct END) AS v_10_30_pct,
            MAX(CASE WHEN candle_slot = '10:45' THEN vol_pct END) AS v_10_45_pct,
            MAX(CASE WHEN candle_slot = '11:00' THEN vol_pct END) AS v_11_00_pct,
            MAX(CASE WHEN candle_slot = '11:15' THEN vol_pct END) AS v_11_15_pct,
            MAX(CASE WHEN candle_slot = '11:30' THEN vol_pct END) AS v_11_30_pct,
            MAX(CASE WHEN candle_slot = '11:45' THEN vol_pct END) AS v_11_45_pct,
            MAX(CASE WHEN candle_slot = '12:00' THEN vol_pct END) AS v_12_00_pct,
            MAX(CASE WHEN candle_slot = '12:15' THEN vol_pct END) AS v_12_15_pct,
            MAX(CASE WHEN candle_slot = '12:30' THEN vol_pct END) AS v_12_30_pct,
            MAX(CASE WHEN candle_slot = '12:45' THEN vol_pct END) AS v_12_45_pct,
            MAX(CASE WHEN candle_slot = '13:00' THEN vol_pct END) AS v_13_00_pct,
            MAX(CASE WHEN candle_slot = '13:15' THEN vol_pct END) AS v_13_15_pct,
            MAX(CASE WHEN candle_slot = '13:30' THEN vol_pct END) AS v_13_30_pct,
            MAX(CASE WHEN candle_slot = '13:45' THEN vol_pct END) AS v_13_45_pct,
            MAX(CASE WHEN candle_slot = '14:00' THEN vol_pct END) AS v_14_00_pct,
            MAX(CASE WHEN candle_slot = '14:15' THEN vol_pct END) AS v_14_15_pct,
            MAX(CASE WHEN candle_slot = '14:30' THEN vol_pct END) AS v_14_30_pct,
            MAX(CASE WHEN candle_slot = '14:45' THEN vol_pct END) AS v_14_45_pct,
            MAX(CASE WHEN candle_slot = '15:00' THEN vol_pct END) AS v_15_00_pct,
            CAST(NULL AS DOUBLE) AS v_15_15_pct
        FROM pct_candles
        GROUP BY nse_symbol, trade_date
        ORDER BY nse_symbol, trade_date;

-------------------------------------------
-- This is pct_candles_15m_slabs.
-------------------------------------------
CREATE OR REPLACE view pct_candles_15m_slabs AS
        SELECT
            "ticker", "trade_date", "prev_day_close_price", "prev_day_avg_volume", "day_open", "day_high", "day_low", "day_close", "day_volume",
        CASE
            WHEN p_09_15_pct IS NULL THEN NULL
            WHEN p_09_15_pct < -5 THEN 0 WHEN p_09_15_pct < -3 THEN 1 WHEN p_09_15_pct < -2 THEN 2 WHEN p_09_15_pct < -1 THEN 3 WHEN p_09_15_pct < -0.75 THEN 4 WHEN p_09_15_pct < -0.3 THEN 5 WHEN p_09_15_pct < -0.15 THEN 6 WHEN p_09_15_pct < 0 THEN 7 WHEN p_09_15_pct < 0.15 THEN 8 WHEN p_09_15_pct < 0.3 THEN 9 WHEN p_09_15_pct < 0.75 THEN 10 WHEN p_09_15_pct < 1 THEN 11 WHEN p_09_15_pct < 2 THEN 12 WHEN p_09_15_pct < 3 THEN 13 WHEN p_09_15_pct < 5 THEN 14
            ELSE 15
        END AS p_09_15_pct
    ,
        CASE
            WHEN p_09_30_pct IS NULL THEN NULL
            WHEN p_09_30_pct < -5 THEN 0 WHEN p_09_30_pct < -3 THEN 1 WHEN p_09_30_pct < -2 THEN 2 WHEN p_09_30_pct < -1 THEN 3 WHEN p_09_30_pct < -0.75 THEN 4 WHEN p_09_30_pct < -0.3 THEN 5 WHEN p_09_30_pct < -0.15 THEN 6 WHEN p_09_30_pct < 0 THEN 7 WHEN p_09_30_pct < 0.15 THEN 8 WHEN p_09_30_pct < 0.3 THEN 9 WHEN p_09_30_pct < 0.75 THEN 10 WHEN p_09_30_pct < 1 THEN 11 WHEN p_09_30_pct < 2 THEN 12 WHEN p_09_30_pct < 3 THEN 13 WHEN p_09_30_pct < 5 THEN 14
            ELSE 15
        END AS p_09_30_pct
    ,
        CASE
            WHEN p_09_45_pct IS NULL THEN NULL
            WHEN p_09_45_pct < -5 THEN 0 WHEN p_09_45_pct < -3 THEN 1 WHEN p_09_45_pct < -2 THEN 2 WHEN p_09_45_pct < -1 THEN 3 WHEN p_09_45_pct < -0.75 THEN 4 WHEN p_09_45_pct < -0.3 THEN 5 WHEN p_09_45_pct < -0.15 THEN 6 WHEN p_09_45_pct < 0 THEN 7 WHEN p_09_45_pct < 0.15 THEN 8 WHEN p_09_45_pct < 0.3 THEN 9 WHEN p_09_45_pct < 0.75 THEN 10 WHEN p_09_45_pct < 1 THEN 11 WHEN p_09_45_pct < 2 THEN 12 WHEN p_09_45_pct < 3 THEN 13 WHEN p_09_45_pct < 5 THEN 14
            ELSE 15
        END AS p_09_45_pct
    ,
        CASE
            WHEN p_10_00_pct IS NULL THEN NULL
            WHEN p_10_00_pct < -5 THEN 0 WHEN p_10_00_pct < -3 THEN 1 WHEN p_10_00_pct < -2 THEN 2 WHEN p_10_00_pct < -1 THEN 3 WHEN p_10_00_pct < -0.75 THEN 4 WHEN p_10_00_pct < -0.3 THEN 5 WHEN p_10_00_pct < -0.15 THEN 6 WHEN p_10_00_pct < 0 THEN 7 WHEN p_10_00_pct < 0.15 THEN 8 WHEN p_10_00_pct < 0.3 THEN 9 WHEN p_10_00_pct < 0.75 THEN 10 WHEN p_10_00_pct < 1 THEN 11 WHEN p_10_00_pct < 2 THEN 12 WHEN p_10_00_pct < 3 THEN 13 WHEN p_10_00_pct < 5 THEN 14
            ELSE 15
        END AS p_10_00_pct
    ,
        CASE
            WHEN p_10_15_pct IS NULL THEN NULL
            WHEN p_10_15_pct < -5 THEN 0 WHEN p_10_15_pct < -3 THEN 1 WHEN p_10_15_pct < -2 THEN 2 WHEN p_10_15_pct < -1 THEN 3 WHEN p_10_15_pct < -0.75 THEN 4 WHEN p_10_15_pct < -0.3 THEN 5 WHEN p_10_15_pct < -0.15 THEN 6 WHEN p_10_15_pct < 0 THEN 7 WHEN p_10_15_pct < 0.15 THEN 8 WHEN p_10_15_pct < 0.3 THEN 9 WHEN p_10_15_pct < 0.75 THEN 10 WHEN p_10_15_pct < 1 THEN 11 WHEN p_10_15_pct < 2 THEN 12 WHEN p_10_15_pct < 3 THEN 13 WHEN p_10_15_pct < 5 THEN 14
            ELSE 15
        END AS p_10_15_pct
    ,
        CASE
            WHEN p_10_30_pct IS NULL THEN NULL
            WHEN p_10_30_pct < -5 THEN 0 WHEN p_10_30_pct < -3 THEN 1 WHEN p_10_30_pct < -2 THEN 2 WHEN p_10_30_pct < -1 THEN 3 WHEN p_10_30_pct < -0.75 THEN 4 WHEN p_10_30_pct < -0.3 THEN 5 WHEN p_10_30_pct < -0.15 THEN 6 WHEN p_10_30_pct < 0 THEN 7 WHEN p_10_30_pct < 0.15 THEN 8 WHEN p_10_30_pct < 0.3 THEN 9 WHEN p_10_30_pct < 0.75 THEN 10 WHEN p_10_30_pct < 1 THEN 11 WHEN p_10_30_pct < 2 THEN 12 WHEN p_10_30_pct < 3 THEN 13 WHEN p_10_30_pct < 5 THEN 14
            ELSE 15
        END AS p_10_30_pct
    ,
        CASE
            WHEN p_10_45_pct IS NULL THEN NULL
            WHEN p_10_45_pct < -5 THEN 0 WHEN p_10_45_pct < -3 THEN 1 WHEN p_10_45_pct < -2 THEN 2 WHEN p_10_45_pct < -1 THEN 3 WHEN p_10_45_pct < -0.75 THEN 4 WHEN p_10_45_pct < -0.3 THEN 5 WHEN p_10_45_pct < -0.15 THEN 6 WHEN p_10_45_pct < 0 THEN 7 WHEN p_10_45_pct < 0.15 THEN 8 WHEN p_10_45_pct < 0.3 THEN 9 WHEN p_10_45_pct < 0.75 THEN 10 WHEN p_10_45_pct < 1 THEN 11 WHEN p_10_45_pct < 2 THEN 12 WHEN p_10_45_pct < 3 THEN 13 WHEN p_10_45_pct < 5 THEN 14
            ELSE 15
        END AS p_10_45_pct
    ,
        CASE
            WHEN p_11_00_pct IS NULL THEN NULL
            WHEN p_11_00_pct < -5 THEN 0 WHEN p_11_00_pct < -3 THEN 1 WHEN p_11_00_pct < -2 THEN 2 WHEN p_11_00_pct < -1 THEN 3 WHEN p_11_00_pct < -0.75 THEN 4 WHEN p_11_00_pct < -0.3 THEN 5 WHEN p_11_00_pct < -0.15 THEN 6 WHEN p_11_00_pct < 0 THEN 7 WHEN p_11_00_pct < 0.15 THEN 8 WHEN p_11_00_pct < 0.3 THEN 9 WHEN p_11_00_pct < 0.75 THEN 10 WHEN p_11_00_pct < 1 THEN 11 WHEN p_11_00_pct < 2 THEN 12 WHEN p_11_00_pct < 3 THEN 13 WHEN p_11_00_pct < 5 THEN 14
            ELSE 15
        END AS p_11_00_pct
    ,
        CASE
            WHEN p_11_15_pct IS NULL THEN NULL
            WHEN p_11_15_pct < -5 THEN 0 WHEN p_11_15_pct < -3 THEN 1 WHEN p_11_15_pct < -2 THEN 2 WHEN p_11_15_pct < -1 THEN 3 WHEN p_11_15_pct < -0.75 THEN 4 WHEN p_11_15_pct < -0.3 THEN 5 WHEN p_11_15_pct < -0.15 THEN 6 WHEN p_11_15_pct < 0 THEN 7 WHEN p_11_15_pct < 0.15 THEN 8 WHEN p_11_15_pct < 0.3 THEN 9 WHEN p_11_15_pct < 0.75 THEN 10 WHEN p_11_15_pct < 1 THEN 11 WHEN p_11_15_pct < 2 THEN 12 WHEN p_11_15_pct < 3 THEN 13 WHEN p_11_15_pct < 5 THEN 14
            ELSE 15
        END AS p_11_15_pct
    ,
        CASE
            WHEN p_11_30_pct IS NULL THEN NULL
            WHEN p_11_30_pct < -5 THEN 0 WHEN p_11_30_pct < -3 THEN 1 WHEN p_11_30_pct < -2 THEN 2 WHEN p_11_30_pct < -1 THEN 3 WHEN p_11_30_pct < -0.75 THEN 4 WHEN p_11_30_pct < -0.3 THEN 5 WHEN p_11_30_pct < -0.15 THEN 6 WHEN p_11_30_pct < 0 THEN 7 WHEN p_11_30_pct < 0.15 THEN 8 WHEN p_11_30_pct < 0.3 THEN 9 WHEN p_11_30_pct < 0.75 THEN 10 WHEN p_11_30_pct < 1 THEN 11 WHEN p_11_30_pct < 2 THEN 12 WHEN p_11_30_pct < 3 THEN 13 WHEN p_11_30_pct < 5 THEN 14
            ELSE 15
        END AS p_11_30_pct
    ,
        CASE
            WHEN p_11_45_pct IS NULL THEN NULL
            WHEN p_11_45_pct < -5 THEN 0 WHEN p_11_45_pct < -3 THEN 1 WHEN p_11_45_pct < -2 THEN 2 WHEN p_11_45_pct < -1 THEN 3 WHEN p_11_45_pct < -0.75 THEN 4 WHEN p_11_45_pct < -0.3 THEN 5 WHEN p_11_45_pct < -0.15 THEN 6 WHEN p_11_45_pct < 0 THEN 7 WHEN p_11_45_pct < 0.15 THEN 8 WHEN p_11_45_pct < 0.3 THEN 9 WHEN p_11_45_pct < 0.75 THEN 10 WHEN p_11_45_pct < 1 THEN 11 WHEN p_11_45_pct < 2 THEN 12 WHEN p_11_45_pct < 3 THEN 13 WHEN p_11_45_pct < 5 THEN 14
            ELSE 15
        END AS p_11_45_pct
    ,
        CASE
            WHEN p_12_00_pct IS NULL THEN NULL
            WHEN p_12_00_pct < -5 THEN 0 WHEN p_12_00_pct < -3 THEN 1 WHEN p_12_00_pct < -2 THEN 2 WHEN p_12_00_pct < -1 THEN 3 WHEN p_12_00_pct < -0.75 THEN 4 WHEN p_12_00_pct < -0.3 THEN 5 WHEN p_12_00_pct < -0.15 THEN 6 WHEN p_12_00_pct < 0 THEN 7 WHEN p_12_00_pct < 0.15 THEN 8 WHEN p_12_00_pct < 0.3 THEN 9 WHEN p_12_00_pct < 0.75 THEN 10 WHEN p_12_00_pct < 1 THEN 11 WHEN p_12_00_pct < 2 THEN 12 WHEN p_12_00_pct < 3 THEN 13 WHEN p_12_00_pct < 5 THEN 14
            ELSE 15
        END AS p_12_00_pct
    ,
        CASE
            WHEN p_12_15_pct IS NULL THEN NULL
            WHEN p_12_15_pct < -5 THEN 0 WHEN p_12_15_pct < -3 THEN 1 WHEN p_12_15_pct < -2 THEN 2 WHEN p_12_15_pct < -1 THEN 3 WHEN p_12_15_pct < -0.75 THEN 4 WHEN p_12_15_pct < -0.3 THEN 5 WHEN p_12_15_pct < -0.15 THEN 6 WHEN p_12_15_pct < 0 THEN 7 WHEN p_12_15_pct < 0.15 THEN 8 WHEN p_12_15_pct < 0.3 THEN 9 WHEN p_12_15_pct < 0.75 THEN 10 WHEN p_12_15_pct < 1 THEN 11 WHEN p_12_15_pct < 2 THEN 12 WHEN p_12_15_pct < 3 THEN 13 WHEN p_12_15_pct < 5 THEN 14
            ELSE 15
        END AS p_12_15_pct
    ,
        CASE
            WHEN p_12_30_pct IS NULL THEN NULL
            WHEN p_12_30_pct < -5 THEN 0 WHEN p_12_30_pct < -3 THEN 1 WHEN p_12_30_pct < -2 THEN 2 WHEN p_12_30_pct < -1 THEN 3 WHEN p_12_30_pct < -0.75 THEN 4 WHEN p_12_30_pct < -0.3 THEN 5 WHEN p_12_30_pct < -0.15 THEN 6 WHEN p_12_30_pct < 0 THEN 7 WHEN p_12_30_pct < 0.15 THEN 8 WHEN p_12_30_pct < 0.3 THEN 9 WHEN p_12_30_pct < 0.75 THEN 10 WHEN p_12_30_pct < 1 THEN 11 WHEN p_12_30_pct < 2 THEN 12 WHEN p_12_30_pct < 3 THEN 13 WHEN p_12_30_pct < 5 THEN 14
            ELSE 15
        END AS p_12_30_pct
    ,
        CASE
            WHEN p_12_45_pct IS NULL THEN NULL
            WHEN p_12_45_pct < -5 THEN 0 WHEN p_12_45_pct < -3 THEN 1 WHEN p_12_45_pct < -2 THEN 2 WHEN p_12_45_pct < -1 THEN 3 WHEN p_12_45_pct < -0.75 THEN 4 WHEN p_12_45_pct < -0.3 THEN 5 WHEN p_12_45_pct < -0.15 THEN 6 WHEN p_12_45_pct < 0 THEN 7 WHEN p_12_45_pct < 0.15 THEN 8 WHEN p_12_45_pct < 0.3 THEN 9 WHEN p_12_45_pct < 0.75 THEN 10 WHEN p_12_45_pct < 1 THEN 11 WHEN p_12_45_pct < 2 THEN 12 WHEN p_12_45_pct < 3 THEN 13 WHEN p_12_45_pct < 5 THEN 14
            ELSE 15
        END AS p_12_45_pct
    ,
        CASE
            WHEN p_13_00_pct IS NULL THEN NULL
            WHEN p_13_00_pct < -5 THEN 0 WHEN p_13_00_pct < -3 THEN 1 WHEN p_13_00_pct < -2 THEN 2 WHEN p_13_00_pct < -1 THEN 3 WHEN p_13_00_pct < -0.75 THEN 4 WHEN p_13_00_pct < -0.3 THEN 5 WHEN p_13_00_pct < -0.15 THEN 6 WHEN p_13_00_pct < 0 THEN 7 WHEN p_13_00_pct < 0.15 THEN 8 WHEN p_13_00_pct < 0.3 THEN 9 WHEN p_13_00_pct < 0.75 THEN 10 WHEN p_13_00_pct < 1 THEN 11 WHEN p_13_00_pct < 2 THEN 12 WHEN p_13_00_pct < 3 THEN 13 WHEN p_13_00_pct < 5 THEN 14
            ELSE 15
        END AS p_13_00_pct
    ,
        CASE
            WHEN p_13_15_pct IS NULL THEN NULL
            WHEN p_13_15_pct < -5 THEN 0 WHEN p_13_15_pct < -3 THEN 1 WHEN p_13_15_pct < -2 THEN 2 WHEN p_13_15_pct < -1 THEN 3 WHEN p_13_15_pct < -0.75 THEN 4 WHEN p_13_15_pct < -0.3 THEN 5 WHEN p_13_15_pct < -0.15 THEN 6 WHEN p_13_15_pct < 0 THEN 7 WHEN p_13_15_pct < 0.15 THEN 8 WHEN p_13_15_pct < 0.3 THEN 9 WHEN p_13_15_pct < 0.75 THEN 10 WHEN p_13_15_pct < 1 THEN 11 WHEN p_13_15_pct < 2 THEN 12 WHEN p_13_15_pct < 3 THEN 13 WHEN p_13_15_pct < 5 THEN 14
            ELSE 15
        END AS p_13_15_pct
    ,
        CASE
            WHEN p_13_30_pct IS NULL THEN NULL
            WHEN p_13_30_pct < -5 THEN 0 WHEN p_13_30_pct < -3 THEN 1 WHEN p_13_30_pct < -2 THEN 2 WHEN p_13_30_pct < -1 THEN 3 WHEN p_13_30_pct < -0.75 THEN 4 WHEN p_13_30_pct < -0.3 THEN 5 WHEN p_13_30_pct < -0.15 THEN 6 WHEN p_13_30_pct < 0 THEN 7 WHEN p_13_30_pct < 0.15 THEN 8 WHEN p_13_30_pct < 0.3 THEN 9 WHEN p_13_30_pct < 0.75 THEN 10 WHEN p_13_30_pct < 1 THEN 11 WHEN p_13_30_pct < 2 THEN 12 WHEN p_13_30_pct < 3 THEN 13 WHEN p_13_30_pct < 5 THEN 14
            ELSE 15
        END AS p_13_30_pct
    ,
        CASE
            WHEN p_13_45_pct IS NULL THEN NULL
            WHEN p_13_45_pct < -5 THEN 0 WHEN p_13_45_pct < -3 THEN 1 WHEN p_13_45_pct < -2 THEN 2 WHEN p_13_45_pct < -1 THEN 3 WHEN p_13_45_pct < -0.75 THEN 4 WHEN p_13_45_pct < -0.3 THEN 5 WHEN p_13_45_pct < -0.15 THEN 6 WHEN p_13_45_pct < 0 THEN 7 WHEN p_13_45_pct < 0.15 THEN 8 WHEN p_13_45_pct < 0.3 THEN 9 WHEN p_13_45_pct < 0.75 THEN 10 WHEN p_13_45_pct < 1 THEN 11 WHEN p_13_45_pct < 2 THEN 12 WHEN p_13_45_pct < 3 THEN 13 WHEN p_13_45_pct < 5 THEN 14
            ELSE 15
        END AS p_13_45_pct
    ,
        CASE
            WHEN p_14_00_pct IS NULL THEN NULL
            WHEN p_14_00_pct < -5 THEN 0 WHEN p_14_00_pct < -3 THEN 1 WHEN p_14_00_pct < -2 THEN 2 WHEN p_14_00_pct < -1 THEN 3 WHEN p_14_00_pct < -0.75 THEN 4 WHEN p_14_00_pct < -0.3 THEN 5 WHEN p_14_00_pct < -0.15 THEN 6 WHEN p_14_00_pct < 0 THEN 7 WHEN p_14_00_pct < 0.15 THEN 8 WHEN p_14_00_pct < 0.3 THEN 9 WHEN p_14_00_pct < 0.75 THEN 10 WHEN p_14_00_pct < 1 THEN 11 WHEN p_14_00_pct < 2 THEN 12 WHEN p_14_00_pct < 3 THEN 13 WHEN p_14_00_pct < 5 THEN 14
            ELSE 15
        END AS p_14_00_pct
    ,
        CASE
            WHEN p_14_15_pct IS NULL THEN NULL
            WHEN p_14_15_pct < -5 THEN 0 WHEN p_14_15_pct < -3 THEN 1 WHEN p_14_15_pct < -2 THEN 2 WHEN p_14_15_pct < -1 THEN 3 WHEN p_14_15_pct < -0.75 THEN 4 WHEN p_14_15_pct < -0.3 THEN 5 WHEN p_14_15_pct < -0.15 THEN 6 WHEN p_14_15_pct < 0 THEN 7 WHEN p_14_15_pct < 0.15 THEN 8 WHEN p_14_15_pct < 0.3 THEN 9 WHEN p_14_15_pct < 0.75 THEN 10 WHEN p_14_15_pct < 1 THEN 11 WHEN p_14_15_pct < 2 THEN 12 WHEN p_14_15_pct < 3 THEN 13 WHEN p_14_15_pct < 5 THEN 14
            ELSE 15
        END AS p_14_15_pct
    ,
        CASE
            WHEN p_14_30_pct IS NULL THEN NULL
            WHEN p_14_30_pct < -5 THEN 0 WHEN p_14_30_pct < -3 THEN 1 WHEN p_14_30_pct < -2 THEN 2 WHEN p_14_30_pct < -1 THEN 3 WHEN p_14_30_pct < -0.75 THEN 4 WHEN p_14_30_pct < -0.3 THEN 5 WHEN p_14_30_pct < -0.15 THEN 6 WHEN p_14_30_pct < 0 THEN 7 WHEN p_14_30_pct < 0.15 THEN 8 WHEN p_14_30_pct < 0.3 THEN 9 WHEN p_14_30_pct < 0.75 THEN 10 WHEN p_14_30_pct < 1 THEN 11 WHEN p_14_30_pct < 2 THEN 12 WHEN p_14_30_pct < 3 THEN 13 WHEN p_14_30_pct < 5 THEN 14
            ELSE 15
        END AS p_14_30_pct
    ,
        CASE
            WHEN p_14_45_pct IS NULL THEN NULL
            WHEN p_14_45_pct < -5 THEN 0 WHEN p_14_45_pct < -3 THEN 1 WHEN p_14_45_pct < -2 THEN 2 WHEN p_14_45_pct < -1 THEN 3 WHEN p_14_45_pct < -0.75 THEN 4 WHEN p_14_45_pct < -0.3 THEN 5 WHEN p_14_45_pct < -0.15 THEN 6 WHEN p_14_45_pct < 0 THEN 7 WHEN p_14_45_pct < 0.15 THEN 8 WHEN p_14_45_pct < 0.3 THEN 9 WHEN p_14_45_pct < 0.75 THEN 10 WHEN p_14_45_pct < 1 THEN 11 WHEN p_14_45_pct < 2 THEN 12 WHEN p_14_45_pct < 3 THEN 13 WHEN p_14_45_pct < 5 THEN 14
            ELSE 15
        END AS p_14_45_pct
    ,
        CASE
            WHEN p_15_00_pct IS NULL THEN NULL
            WHEN p_15_00_pct < -5 THEN 0 WHEN p_15_00_pct < -3 THEN 1 WHEN p_15_00_pct < -2 THEN 2 WHEN p_15_00_pct < -1 THEN 3 WHEN p_15_00_pct < -0.75 THEN 4 WHEN p_15_00_pct < -0.3 THEN 5 WHEN p_15_00_pct < -0.15 THEN 6 WHEN p_15_00_pct < 0 THEN 7 WHEN p_15_00_pct < 0.15 THEN 8 WHEN p_15_00_pct < 0.3 THEN 9 WHEN p_15_00_pct < 0.75 THEN 10 WHEN p_15_00_pct < 1 THEN 11 WHEN p_15_00_pct < 2 THEN 12 WHEN p_15_00_pct < 3 THEN 13 WHEN p_15_00_pct < 5 THEN 14
            ELSE 15
        END AS p_15_00_pct
    ,
        CASE
            WHEN p_15_15_pct IS NULL THEN NULL
            WHEN p_15_15_pct < -5 THEN 0 WHEN p_15_15_pct < -3 THEN 1 WHEN p_15_15_pct < -2 THEN 2 WHEN p_15_15_pct < -1 THEN 3 WHEN p_15_15_pct < -0.75 THEN 4 WHEN p_15_15_pct < -0.3 THEN 5 WHEN p_15_15_pct < -0.15 THEN 6 WHEN p_15_15_pct < 0 THEN 7 WHEN p_15_15_pct < 0.15 THEN 8 WHEN p_15_15_pct < 0.3 THEN 9 WHEN p_15_15_pct < 0.75 THEN 10 WHEN p_15_15_pct < 1 THEN 11 WHEN p_15_15_pct < 2 THEN 12 WHEN p_15_15_pct < 3 THEN 13 WHEN p_15_15_pct < 5 THEN 14
            ELSE 15
        END AS p_15_15_pct
    ,
        CASE
            WHEN v_09_15_pct IS NULL THEN NULL
            WHEN v_09_15_pct < -100 THEN 0 WHEN v_09_15_pct < -60 THEN 1 WHEN v_09_15_pct < -40 THEN 2 WHEN v_09_15_pct < -20 THEN 3 WHEN v_09_15_pct < -15.0 THEN 4 WHEN v_09_15_pct < -6.0 THEN 5 WHEN v_09_15_pct < -3.0 THEN 6 WHEN v_09_15_pct < 0 THEN 7 WHEN v_09_15_pct < 3.0 THEN 8 WHEN v_09_15_pct < 6.0 THEN 9 WHEN v_09_15_pct < 15.0 THEN 10 WHEN v_09_15_pct < 20 THEN 11 WHEN v_09_15_pct < 40 THEN 12 WHEN v_09_15_pct < 60 THEN 13 WHEN v_09_15_pct < 100 THEN 14
            ELSE 15
        END AS v_09_15_pct
    ,
        CASE
            WHEN v_09_30_pct IS NULL THEN NULL
            WHEN v_09_30_pct < -100 THEN 0 WHEN v_09_30_pct < -60 THEN 1 WHEN v_09_30_pct < -40 THEN 2 WHEN v_09_30_pct < -20 THEN 3 WHEN v_09_30_pct < -15.0 THEN 4 WHEN v_09_30_pct < -6.0 THEN 5 WHEN v_09_30_pct < -3.0 THEN 6 WHEN v_09_30_pct < 0 THEN 7 WHEN v_09_30_pct < 3.0 THEN 8 WHEN v_09_30_pct < 6.0 THEN 9 WHEN v_09_30_pct < 15.0 THEN 10 WHEN v_09_30_pct < 20 THEN 11 WHEN v_09_30_pct < 40 THEN 12 WHEN v_09_30_pct < 60 THEN 13 WHEN v_09_30_pct < 100 THEN 14
            ELSE 15
        END AS v_09_30_pct
    ,
        CASE
            WHEN v_09_45_pct IS NULL THEN NULL
            WHEN v_09_45_pct < -100 THEN 0 WHEN v_09_45_pct < -60 THEN 1 WHEN v_09_45_pct < -40 THEN 2 WHEN v_09_45_pct < -20 THEN 3 WHEN v_09_45_pct < -15.0 THEN 4 WHEN v_09_45_pct < -6.0 THEN 5 WHEN v_09_45_pct < -3.0 THEN 6 WHEN v_09_45_pct < 0 THEN 7 WHEN v_09_45_pct < 3.0 THEN 8 WHEN v_09_45_pct < 6.0 THEN 9 WHEN v_09_45_pct < 15.0 THEN 10 WHEN v_09_45_pct < 20 THEN 11 WHEN v_09_45_pct < 40 THEN 12 WHEN v_09_45_pct < 60 THEN 13 WHEN v_09_45_pct < 100 THEN 14
            ELSE 15
        END AS v_09_45_pct
    ,
        CASE
            WHEN v_10_00_pct IS NULL THEN NULL
            WHEN v_10_00_pct < -100 THEN 0 WHEN v_10_00_pct < -60 THEN 1 WHEN v_10_00_pct < -40 THEN 2 WHEN v_10_00_pct < -20 THEN 3 WHEN v_10_00_pct < -15.0 THEN 4 WHEN v_10_00_pct < -6.0 THEN 5 WHEN v_10_00_pct < -3.0 THEN 6 WHEN v_10_00_pct < 0 THEN 7 WHEN v_10_00_pct < 3.0 THEN 8 WHEN v_10_00_pct < 6.0 THEN 9 WHEN v_10_00_pct < 15.0 THEN 10 WHEN v_10_00_pct < 20 THEN 11 WHEN v_10_00_pct < 40 THEN 12 WHEN v_10_00_pct < 60 THEN 13 WHEN v_10_00_pct < 100 THEN 14
            ELSE 15
        END AS v_10_00_pct
    ,
        CASE
            WHEN v_10_15_pct IS NULL THEN NULL
            WHEN v_10_15_pct < -100 THEN 0 WHEN v_10_15_pct < -60 THEN 1 WHEN v_10_15_pct < -40 THEN 2 WHEN v_10_15_pct < -20 THEN 3 WHEN v_10_15_pct < -15.0 THEN 4 WHEN v_10_15_pct < -6.0 THEN 5 WHEN v_10_15_pct < -3.0 THEN 6 WHEN v_10_15_pct < 0 THEN 7 WHEN v_10_15_pct < 3.0 THEN 8 WHEN v_10_15_pct < 6.0 THEN 9 WHEN v_10_15_pct < 15.0 THEN 10 WHEN v_10_15_pct < 20 THEN 11 WHEN v_10_15_pct < 40 THEN 12 WHEN v_10_15_pct < 60 THEN 13 WHEN v_10_15_pct < 100 THEN 14
            ELSE 15
        END AS v_10_15_pct
    ,
        CASE
            WHEN v_10_30_pct IS NULL THEN NULL
            WHEN v_10_30_pct < -100 THEN 0 WHEN v_10_30_pct < -60 THEN 1 WHEN v_10_30_pct < -40 THEN 2 WHEN v_10_30_pct < -20 THEN 3 WHEN v_10_30_pct < -15.0 THEN 4 WHEN v_10_30_pct < -6.0 THEN 5 WHEN v_10_30_pct < -3.0 THEN 6 WHEN v_10_30_pct < 0 THEN 7 WHEN v_10_30_pct < 3.0 THEN 8 WHEN v_10_30_pct < 6.0 THEN 9 WHEN v_10_30_pct < 15.0 THEN 10 WHEN v_10_30_pct < 20 THEN 11 WHEN v_10_30_pct < 40 THEN 12 WHEN v_10_30_pct < 60 THEN 13 WHEN v_10_30_pct < 100 THEN 14
            ELSE 15
        END AS v_10_30_pct
    ,
        CASE
            WHEN v_10_45_pct IS NULL THEN NULL
            WHEN v_10_45_pct < -100 THEN 0 WHEN v_10_45_pct < -60 THEN 1 WHEN v_10_45_pct < -40 THEN 2 WHEN v_10_45_pct < -20 THEN 3 WHEN v_10_45_pct < -15.0 THEN 4 WHEN v_10_45_pct < -6.0 THEN 5 WHEN v_10_45_pct < -3.0 THEN 6 WHEN v_10_45_pct < 0 THEN 7 WHEN v_10_45_pct < 3.0 THEN 8 WHEN v_10_45_pct < 6.0 THEN 9 WHEN v_10_45_pct < 15.0 THEN 10 WHEN v_10_45_pct < 20 THEN 11 WHEN v_10_45_pct < 40 THEN 12 WHEN v_10_45_pct < 60 THEN 13 WHEN v_10_45_pct < 100 THEN 14
            ELSE 15
        END AS v_10_45_pct
    ,
        CASE
            WHEN v_11_00_pct IS NULL THEN NULL
            WHEN v_11_00_pct < -100 THEN 0 WHEN v_11_00_pct < -60 THEN 1 WHEN v_11_00_pct < -40 THEN 2 WHEN v_11_00_pct < -20 THEN 3 WHEN v_11_00_pct < -15.0 THEN 4 WHEN v_11_00_pct < -6.0 THEN 5 WHEN v_11_00_pct < -3.0 THEN 6 WHEN v_11_00_pct < 0 THEN 7 WHEN v_11_00_pct < 3.0 THEN 8 WHEN v_11_00_pct < 6.0 THEN 9 WHEN v_11_00_pct < 15.0 THEN 10 WHEN v_11_00_pct < 20 THEN 11 WHEN v_11_00_pct < 40 THEN 12 WHEN v_11_00_pct < 60 THEN 13 WHEN v_11_00_pct < 100 THEN 14
            ELSE 15
        END AS v_11_00_pct
    ,
        CASE
            WHEN v_11_15_pct IS NULL THEN NULL
            WHEN v_11_15_pct < -100 THEN 0 WHEN v_11_15_pct < -60 THEN 1 WHEN v_11_15_pct < -40 THEN 2 WHEN v_11_15_pct < -20 THEN 3 WHEN v_11_15_pct < -15.0 THEN 4 WHEN v_11_15_pct < -6.0 THEN 5 WHEN v_11_15_pct < -3.0 THEN 6 WHEN v_11_15_pct < 0 THEN 7 WHEN v_11_15_pct < 3.0 THEN 8 WHEN v_11_15_pct < 6.0 THEN 9 WHEN v_11_15_pct < 15.0 THEN 10 WHEN v_11_15_pct < 20 THEN 11 WHEN v_11_15_pct < 40 THEN 12 WHEN v_11_15_pct < 60 THEN 13 WHEN v_11_15_pct < 100 THEN 14
            ELSE 15
        END AS v_11_15_pct
    ,
        CASE
            WHEN v_11_30_pct IS NULL THEN NULL
            WHEN v_11_30_pct < -100 THEN 0 WHEN v_11_30_pct < -60 THEN 1 WHEN v_11_30_pct < -40 THEN 2 WHEN v_11_30_pct < -20 THEN 3 WHEN v_11_30_pct < -15.0 THEN 4 WHEN v_11_30_pct < -6.0 THEN 5 WHEN v_11_30_pct < -3.0 THEN 6 WHEN v_11_30_pct < 0 THEN 7 WHEN v_11_30_pct < 3.0 THEN 8 WHEN v_11_30_pct < 6.0 THEN 9 WHEN v_11_30_pct < 15.0 THEN 10 WHEN v_11_30_pct < 20 THEN 11 WHEN v_11_30_pct < 40 THEN 12 WHEN v_11_30_pct < 60 THEN 13 WHEN v_11_30_pct < 100 THEN 14
            ELSE 15
        END AS v_11_30_pct
    ,
        CASE
            WHEN v_11_45_pct IS NULL THEN NULL
            WHEN v_11_45_pct < -100 THEN 0 WHEN v_11_45_pct < -60 THEN 1 WHEN v_11_45_pct < -40 THEN 2 WHEN v_11_45_pct < -20 THEN 3 WHEN v_11_45_pct < -15.0 THEN 4 WHEN v_11_45_pct < -6.0 THEN 5 WHEN v_11_45_pct < -3.0 THEN 6 WHEN v_11_45_pct < 0 THEN 7 WHEN v_11_45_pct < 3.0 THEN 8 WHEN v_11_45_pct < 6.0 THEN 9 WHEN v_11_45_pct < 15.0 THEN 10 WHEN v_11_45_pct < 20 THEN 11 WHEN v_11_45_pct < 40 THEN 12 WHEN v_11_45_pct < 60 THEN 13 WHEN v_11_45_pct < 100 THEN 14
            ELSE 15
        END AS v_11_45_pct
    ,
        CASE
            WHEN v_12_00_pct IS NULL THEN NULL
            WHEN v_12_00_pct < -100 THEN 0 WHEN v_12_00_pct < -60 THEN 1 WHEN v_12_00_pct < -40 THEN 2 WHEN v_12_00_pct < -20 THEN 3 WHEN v_12_00_pct < -15.0 THEN 4 WHEN v_12_00_pct < -6.0 THEN 5 WHEN v_12_00_pct < -3.0 THEN 6 WHEN v_12_00_pct < 0 THEN 7 WHEN v_12_00_pct < 3.0 THEN 8 WHEN v_12_00_pct < 6.0 THEN 9 WHEN v_12_00_pct < 15.0 THEN 10 WHEN v_12_00_pct < 20 THEN 11 WHEN v_12_00_pct < 40 THEN 12 WHEN v_12_00_pct < 60 THEN 13 WHEN v_12_00_pct < 100 THEN 14
            ELSE 15
        END AS v_12_00_pct
    ,
        CASE
            WHEN v_12_15_pct IS NULL THEN NULL
            WHEN v_12_15_pct < -100 THEN 0 WHEN v_12_15_pct < -60 THEN 1 WHEN v_12_15_pct < -40 THEN 2 WHEN v_12_15_pct < -20 THEN 3 WHEN v_12_15_pct < -15.0 THEN 4 WHEN v_12_15_pct < -6.0 THEN 5 WHEN v_12_15_pct < -3.0 THEN 6 WHEN v_12_15_pct < 0 THEN 7 WHEN v_12_15_pct < 3.0 THEN 8 WHEN v_12_15_pct < 6.0 THEN 9 WHEN v_12_15_pct < 15.0 THEN 10 WHEN v_12_15_pct < 20 THEN 11 WHEN v_12_15_pct < 40 THEN 12 WHEN v_12_15_pct < 60 THEN 13 WHEN v_12_15_pct < 100 THEN 14
            ELSE 15
        END AS v_12_15_pct
    ,
        CASE
            WHEN v_12_30_pct IS NULL THEN NULL
            WHEN v_12_30_pct < -100 THEN 0 WHEN v_12_30_pct < -60 THEN 1 WHEN v_12_30_pct < -40 THEN 2 WHEN v_12_30_pct < -20 THEN 3 WHEN v_12_30_pct < -15.0 THEN 4 WHEN v_12_30_pct < -6.0 THEN 5 WHEN v_12_30_pct < -3.0 THEN 6 WHEN v_12_30_pct < 0 THEN 7 WHEN v_12_30_pct < 3.0 THEN 8 WHEN v_12_30_pct < 6.0 THEN 9 WHEN v_12_30_pct < 15.0 THEN 10 WHEN v_12_30_pct < 20 THEN 11 WHEN v_12_30_pct < 40 THEN 12 WHEN v_12_30_pct < 60 THEN 13 WHEN v_12_30_pct < 100 THEN 14
            ELSE 15
        END AS v_12_30_pct
    ,
        CASE
            WHEN v_12_45_pct IS NULL THEN NULL
            WHEN v_12_45_pct < -100 THEN 0 WHEN v_12_45_pct < -60 THEN 1 WHEN v_12_45_pct < -40 THEN 2 WHEN v_12_45_pct < -20 THEN 3 WHEN v_12_45_pct < -15.0 THEN 4 WHEN v_12_45_pct < -6.0 THEN 5 WHEN v_12_45_pct < -3.0 THEN 6 WHEN v_12_45_pct < 0 THEN 7 WHEN v_12_45_pct < 3.0 THEN 8 WHEN v_12_45_pct < 6.0 THEN 9 WHEN v_12_45_pct < 15.0 THEN 10 WHEN v_12_45_pct < 20 THEN 11 WHEN v_12_45_pct < 40 THEN 12 WHEN v_12_45_pct < 60 THEN 13 WHEN v_12_45_pct < 100 THEN 14
            ELSE 15
        END AS v_12_45_pct
    ,
        CASE
            WHEN v_13_00_pct IS NULL THEN NULL
            WHEN v_13_00_pct < -100 THEN 0 WHEN v_13_00_pct < -60 THEN 1 WHEN v_13_00_pct < -40 THEN 2 WHEN v_13_00_pct < -20 THEN 3 WHEN v_13_00_pct < -15.0 THEN 4 WHEN v_13_00_pct < -6.0 THEN 5 WHEN v_13_00_pct < -3.0 THEN 6 WHEN v_13_00_pct < 0 THEN 7 WHEN v_13_00_pct < 3.0 THEN 8 WHEN v_13_00_pct < 6.0 THEN 9 WHEN v_13_00_pct < 15.0 THEN 10 WHEN v_13_00_pct < 20 THEN 11 WHEN v_13_00_pct < 40 THEN 12 WHEN v_13_00_pct < 60 THEN 13 WHEN v_13_00_pct < 100 THEN 14
            ELSE 15
        END AS v_13_00_pct
    ,
        CASE
            WHEN v_13_15_pct IS NULL THEN NULL
            WHEN v_13_15_pct < -100 THEN 0 WHEN v_13_15_pct < -60 THEN 1 WHEN v_13_15_pct < -40 THEN 2 WHEN v_13_15_pct < -20 THEN 3 WHEN v_13_15_pct < -15.0 THEN 4 WHEN v_13_15_pct < -6.0 THEN 5 WHEN v_13_15_pct < -3.0 THEN 6 WHEN v_13_15_pct < 0 THEN 7 WHEN v_13_15_pct < 3.0 THEN 8 WHEN v_13_15_pct < 6.0 THEN 9 WHEN v_13_15_pct < 15.0 THEN 10 WHEN v_13_15_pct < 20 THEN 11 WHEN v_13_15_pct < 40 THEN 12 WHEN v_13_15_pct < 60 THEN 13 WHEN v_13_15_pct < 100 THEN 14
            ELSE 15
        END AS v_13_15_pct
    ,
        CASE
            WHEN v_13_30_pct IS NULL THEN NULL
            WHEN v_13_30_pct < -100 THEN 0 WHEN v_13_30_pct < -60 THEN 1 WHEN v_13_30_pct < -40 THEN 2 WHEN v_13_30_pct < -20 THEN 3 WHEN v_13_30_pct < -15.0 THEN 4 WHEN v_13_30_pct < -6.0 THEN 5 WHEN v_13_30_pct < -3.0 THEN 6 WHEN v_13_30_pct < 0 THEN 7 WHEN v_13_30_pct < 3.0 THEN 8 WHEN v_13_30_pct < 6.0 THEN 9 WHEN v_13_30_pct < 15.0 THEN 10 WHEN v_13_30_pct < 20 THEN 11 WHEN v_13_30_pct < 40 THEN 12 WHEN v_13_30_pct < 60 THEN 13 WHEN v_13_30_pct < 100 THEN 14
            ELSE 15
        END AS v_13_30_pct
    ,
        CASE
            WHEN v_13_45_pct IS NULL THEN NULL
            WHEN v_13_45_pct < -100 THEN 0 WHEN v_13_45_pct < -60 THEN 1 WHEN v_13_45_pct < -40 THEN 2 WHEN v_13_45_pct < -20 THEN 3 WHEN v_13_45_pct < -15.0 THEN 4 WHEN v_13_45_pct < -6.0 THEN 5 WHEN v_13_45_pct < -3.0 THEN 6 WHEN v_13_45_pct < 0 THEN 7 WHEN v_13_45_pct < 3.0 THEN 8 WHEN v_13_45_pct < 6.0 THEN 9 WHEN v_13_45_pct < 15.0 THEN 10 WHEN v_13_45_pct < 20 THEN 11 WHEN v_13_45_pct < 40 THEN 12 WHEN v_13_45_pct < 60 THEN 13 WHEN v_13_45_pct < 100 THEN 14
            ELSE 15
        END AS v_13_45_pct
    ,
        CASE
            WHEN v_14_00_pct IS NULL THEN NULL
            WHEN v_14_00_pct < -100 THEN 0 WHEN v_14_00_pct < -60 THEN 1 WHEN v_14_00_pct < -40 THEN 2 WHEN v_14_00_pct < -20 THEN 3 WHEN v_14_00_pct < -15.0 THEN 4 WHEN v_14_00_pct < -6.0 THEN 5 WHEN v_14_00_pct < -3.0 THEN 6 WHEN v_14_00_pct < 0 THEN 7 WHEN v_14_00_pct < 3.0 THEN 8 WHEN v_14_00_pct < 6.0 THEN 9 WHEN v_14_00_pct < 15.0 THEN 10 WHEN v_14_00_pct < 20 THEN 11 WHEN v_14_00_pct < 40 THEN 12 WHEN v_14_00_pct < 60 THEN 13 WHEN v_14_00_pct < 100 THEN 14
            ELSE 15
        END AS v_14_00_pct
    ,
        CASE
            WHEN v_14_15_pct IS NULL THEN NULL
            WHEN v_14_15_pct < -100 THEN 0 WHEN v_14_15_pct < -60 THEN 1 WHEN v_14_15_pct < -40 THEN 2 WHEN v_14_15_pct < -20 THEN 3 WHEN v_14_15_pct < -15.0 THEN 4 WHEN v_14_15_pct < -6.0 THEN 5 WHEN v_14_15_pct < -3.0 THEN 6 WHEN v_14_15_pct < 0 THEN 7 WHEN v_14_15_pct < 3.0 THEN 8 WHEN v_14_15_pct < 6.0 THEN 9 WHEN v_14_15_pct < 15.0 THEN 10 WHEN v_14_15_pct < 20 THEN 11 WHEN v_14_15_pct < 40 THEN 12 WHEN v_14_15_pct < 60 THEN 13 WHEN v_14_15_pct < 100 THEN 14
            ELSE 15
        END AS v_14_15_pct
    ,
        CASE
            WHEN v_14_30_pct IS NULL THEN NULL
            WHEN v_14_30_pct < -100 THEN 0 WHEN v_14_30_pct < -60 THEN 1 WHEN v_14_30_pct < -40 THEN 2 WHEN v_14_30_pct < -20 THEN 3 WHEN v_14_30_pct < -15.0 THEN 4 WHEN v_14_30_pct < -6.0 THEN 5 WHEN v_14_30_pct < -3.0 THEN 6 WHEN v_14_30_pct < 0 THEN 7 WHEN v_14_30_pct < 3.0 THEN 8 WHEN v_14_30_pct < 6.0 THEN 9 WHEN v_14_30_pct < 15.0 THEN 10 WHEN v_14_30_pct < 20 THEN 11 WHEN v_14_30_pct < 40 THEN 12 WHEN v_14_30_pct < 60 THEN 13 WHEN v_14_30_pct < 100 THEN 14
            ELSE 15
        END AS v_14_30_pct
    ,
        CASE
            WHEN v_14_45_pct IS NULL THEN NULL
            WHEN v_14_45_pct < -100 THEN 0 WHEN v_14_45_pct < -60 THEN 1 WHEN v_14_45_pct < -40 THEN 2 WHEN v_14_45_pct < -20 THEN 3 WHEN v_14_45_pct < -15.0 THEN 4 WHEN v_14_45_pct < -6.0 THEN 5 WHEN v_14_45_pct < -3.0 THEN 6 WHEN v_14_45_pct < 0 THEN 7 WHEN v_14_45_pct < 3.0 THEN 8 WHEN v_14_45_pct < 6.0 THEN 9 WHEN v_14_45_pct < 15.0 THEN 10 WHEN v_14_45_pct < 20 THEN 11 WHEN v_14_45_pct < 40 THEN 12 WHEN v_14_45_pct < 60 THEN 13 WHEN v_14_45_pct < 100 THEN 14
            ELSE 15
        END AS v_14_45_pct
    ,
        CASE
            WHEN v_15_00_pct IS NULL THEN NULL
            WHEN v_15_00_pct < -100 THEN 0 WHEN v_15_00_pct < -60 THEN 1 WHEN v_15_00_pct < -40 THEN 2 WHEN v_15_00_pct < -20 THEN 3 WHEN v_15_00_pct < -15.0 THEN 4 WHEN v_15_00_pct < -6.0 THEN 5 WHEN v_15_00_pct < -3.0 THEN 6 WHEN v_15_00_pct < 0 THEN 7 WHEN v_15_00_pct < 3.0 THEN 8 WHEN v_15_00_pct < 6.0 THEN 9 WHEN v_15_00_pct < 15.0 THEN 10 WHEN v_15_00_pct < 20 THEN 11 WHEN v_15_00_pct < 40 THEN 12 WHEN v_15_00_pct < 60 THEN 13 WHEN v_15_00_pct < 100 THEN 14
            ELSE 15
        END AS v_15_00_pct
    ,
        CASE
            WHEN v_15_15_pct IS NULL THEN NULL
            WHEN v_15_15_pct < -100 THEN 0 WHEN v_15_15_pct < -60 THEN 1 WHEN v_15_15_pct < -40 THEN 2 WHEN v_15_15_pct < -20 THEN 3 WHEN v_15_15_pct < -15.0 THEN 4 WHEN v_15_15_pct < -6.0 THEN 5 WHEN v_15_15_pct < -3.0 THEN 6 WHEN v_15_15_pct < 0 THEN 7 WHEN v_15_15_pct < 3.0 THEN 8 WHEN v_15_15_pct < 6.0 THEN 9 WHEN v_15_15_pct < 15.0 THEN 10 WHEN v_15_15_pct < 20 THEN 11 WHEN v_15_15_pct < 40 THEN 12 WHEN v_15_15_pct < 60 THEN 13 WHEN v_15_15_pct < 100 THEN 14
            ELSE 15
        END AS v_15_15_pct
        FROM pct_candles_15m;


-------------------------------------------
-- This is pct_candles_15m_slabs_ngram.
-------------------------------------------
CREATE OR REPLACE VIEW pct_candles_15m_slabs_ngram AS
    WITH encoded AS (
        SELECT
            ticker,
            trade_date,
            list_value(
                (16 * p_09_15_pct + v_09_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_09_30_pct + v_09_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_09_45_pct + v_09_45_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_10_00_pct + v_10_00_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_10_15_pct + v_10_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_10_30_pct + v_10_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_10_45_pct + v_10_45_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_11_00_pct + v_11_00_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_11_15_pct + v_11_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_11_30_pct + v_11_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_11_45_pct + v_11_45_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_12_00_pct + v_12_00_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_12_15_pct + v_12_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_12_30_pct + v_12_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_12_45_pct + v_12_45_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_13_00_pct + v_13_00_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_13_15_pct + v_13_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_13_30_pct + v_13_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_13_45_pct + v_13_45_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_14_00_pct + v_14_00_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_14_15_pct + v_14_15_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_14_30_pct + v_14_30_pct * getvariable('volume_enabled'))::UTINYINT,
                (16 * p_14_45_pct + v_14_45_pct * getvariable('volume_enabled'))::UTINYINT
            ) AS candle_slabs,
            COALESCE(
                list_extract(candle_slabs, 1 + getvariable('sequence_length')) // 16,
                p_15_00_pct
            ) AS target_pct_slab,
            CASE
                WHEN target_pct_slab < p_15_00_pct THEN 1
                ELSE 0
            END AS close_direction
        FROM pct_candles_15m_slabs
        WHERE p_15_00_pct IS NOT NULL
    ),
    selected AS (
        SELECT
            ticker,
            trade_date,
            list_slice(candle_slabs, 1, getvariable('sequence_length')) AS pattern,
            close_direction
        FROM encoded
        WHERE
            len(
                list_filter(
                    list_slice(candle_slabs, 1, getvariable('sequence_length')),
                    lambda x: x IS NOT NULL
                )
            ) = getvariable('sequence_length')
    )
    SELECT
        array_to_string(
            list_transform(pattern, lambda x: x::VARCHAR),
            ':'
        ) AS input_pattern, * FROM selected;


CREATE OR REPLACE VIEW pct_candles_15m_slabs_ngram_occurances AS
    WITH patterns AS (
         SELECT ticker,input_pattern,
             close_direction,
             COUNT(*) AS occurrences
         FROM pct_candles_15m_slabs_ngram
         GROUP BY ticker,input_pattern, close_direction
     )
    SELECT
        ticker,
        input_pattern,
        close_direction,
        occurrences
    FROM patterns
    ORDER BY occurrences DESC;

/*
--    Aggregate 15-minute candle n-gram patterns by input_pattern.
SET VARIABLE volume_enabled = 0;
SET VARIABLE sequence_length = 4;
SET VARIABLE ticker = "SBIN";

-- Training data
SET VARIABLE use_recent = FALSE;
CREATE OR REPLACE TEMP TABLE training_patterns AS
SELECT
    input_pattern,
    COALESCE(SUM(occurrences) FILTER (WHERE close_direction = 1), 0) AS up_num,
    COALESCE(SUM(occurrences) FILTER (WHERE close_direction = 0), 0) AS down_num,
    SUM(occurrences) AS total_occurrences
FROM pct_candles_15m_slabs_ngram_occurances
WHERE ticker = getvariable('ticker')
GROUP BY input_pattern, ticker
HAVING
    SUM(occurrences) > 1
    AND POWER(
        COALESCE(SUM(occurrences) FILTER (WHERE close_direction = 1), 0)
        - COALESCE(SUM(occurrences) FILTER (WHERE close_direction = 0), 0),
        2
    ) >= 2;

-- Profit patterns
CREATE OR REPLACE VIEW profit_patterns as SELECT
             input_pattern,
             up_num,
             down_num,
             total_occurrences,
             CASE
                 WHEN total_occurrences > 0
                  AND (up_num::DOUBLE / total_occurrences) >= 0.70 THEN 'PROFIT'
                 ELSE 'NON_PROFIT'
             END AS pattern_type,
             ROUND(100.0 * (up_num - down_num) / NULLIF(total_occurrences, 0), 2) AS confidence_pct
         FROM training_patterns where pattern_type = 'PROFIT'
         ORDER BY
             confidence_pct DESC,
             total_occurrences DESC,
             input_pattern;

-- evaluate patterns
SET VARIABLE use_recent = TRUE;
select * from pct_candles_15m_slabs_ngram_occurances
where input in = 'select input_pattern from profit_patterns where '

WITH closes AS (
             SELECT
                 nse_symbol,
                 trade_date,
                 MAX(candle_close) FILTER (
                     WHERE candle_ts = (trade_date + TIME '10:00:00') AT TIME ZONE 'Asia/Kolkata'
                 ) AS close_10_00,
                 MAX(candle_close) FILTER (
                     WHERE candle_ts = (trade_date + TIME '15:00:00') AT TIME ZONE 'Asia/Kolkata'
                 ) AS close_15_00
             FROM candles_recent_15m
             WHERE nse_symbol = 'SBIN'
             GROUP BY
                 nse_symbol,
                 trade_date
         )
         SELECT
             p.*,
             c.close_10_00,
             c.close_15_00,
             c.close_15_00 - c.close_10_00 AS close_diff_1500_minus_1000
         FROM pct_candles_15m_slabs_ngram p
         LEFT JOIN closes c
           ON c.nse_symbol = p.ticker
          AND c.trade_date = p.trade_date
         WHERE p.ticker = 'SBIN'
           AND p.input_pattern = '96:80:80:80'
         ORDER BY p.trade_date;
*/
