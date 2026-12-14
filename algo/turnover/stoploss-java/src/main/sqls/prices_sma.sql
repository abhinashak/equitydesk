CREATE OR REPLACE VIEW NIFTYBEES AS
WITH px_local AS (
    SELECT
        nse_symbol AS instrument,
        Date AS d,
        Open AS o,
        High AS h,
        Low AS l,
        Close AS c,
        Volume AS v
    FROM benchmark_prices
    WHERE nse_symbol = 'NIFTYBEES'
      AND Close > 0
),
ind AS (
    SELECT
        *,
        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
        ) AS sma50,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 20 PRECEDING AND CURRENT ROW
        ) AS sma21,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 13 PRECEDING AND CURRENT ROW
        ) AS sma14,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS sma7,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
        ) AS sma3,

        MAX(c) OVER (
            ORDER BY d
            ROWS BETWEEN 179 PRECEDING AND CURRENT ROW
        ) AS max_180d,

        MIN(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS min_7d,

        -- ---- regime inputs: NULL until a full window of history exists ----
        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW) = 200
             THEN AVG(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)
        END AS sma200,

        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW) = 252
             THEN MAX(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW)
        END AS max_252d
    FROM px_local
),
-- 1) raw daily state, using only data up to and including day d (no look-ahead)
raw AS (
    SELECT
        *,
        CASE
            WHEN sma200 IS NULL OR max_252d IS NULL THEN NULL
            WHEN (c < sma200 AND sma50 < sma200)
                 OR 100.0 * (c - max_252d) / max_252d <= -20       THEN 'BEAR'
            WHEN c > sma200 AND sma50 > sma200                      THEN 'BULL'
            ELSE 'SIDEWAYS'
        END AS raw_regime
    FROM ind
),
-- 2) hysteresis: a state is "confirmed" only when the last 5 closes all agree
confirm AS (
    SELECT
        *,
        CASE WHEN COUNT(raw_regime) OVER w5 = 5
                  AND MIN(raw_regime) OVER w5 = MAX(raw_regime) OVER w5
             THEN raw_regime
        END AS confirmed
    FROM raw
    WINDOW w5 AS (ORDER BY d ROWS BETWEEN 4 PRECEDING AND CURRENT ROW)
),
-- 3) regime = the most recent confirmed state (short blips never change it)
stamped AS (
    SELECT
        *,
        LAST_VALUE(confirmed IGNORE NULLS) OVER (
            ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS regime
    FROM confirm
)
SELECT
    instrument,
    d,
    ROUND(o, 2) AS o,
    ROUND(h, 2) AS h,
    ROUND(l, 2) AS l,
    ROUND(c, 2) AS c,
    v,
    ROUND(sma50, 2) AS sma50,
    ROUND(sma21, 2) AS sma21,
    ROUND(sma14, 2) AS sma14,
    ROUND(sma7, 2)  AS sma7,
    ROUND(sma3, 2)  AS sma3,
    ROUND(max_180d, 2) AS max_180d,
    ROUND(min_7d, 2)   AS min_7d,
    ROUND(100.0 * (c - max_180d) / NULLIF(max_180d, 0), 2) AS pct_from_max,
    ROUND(100.0 * (c - min_7d) / NULLIF(min_7d, 0), 2)   AS pct_from_min,
    -- appended columns (existing ones are unchanged)
    ROUND(sma200, 2)   AS sma200,
    ROUND(max_252d, 2) AS max_252d,
    ROUND(100.0 * (c - max_252d) / NULLIF(max_252d, 0), 2) AS pct_from_max_252,
    raw_regime,        -- today's unfiltered state
    regime             -- BULL / BEAR / SIDEWAYS, confirmed for 5 closes; NULL during warm-up
FROM stamped
WHERE d >= DATE '2018-09-01'
ORDER BY d;

--  ===========================================================================
--  MID150BEES
--  ===========================================================================

CREATE OR REPLACE VIEW MID150BEES AS
WITH px_local AS (
    SELECT
        nse_symbol AS instrument,
        Date AS d,
        Open AS o,
        High AS h,
        Low AS l,
        Close AS c,
        Volume AS v
    FROM benchmark_prices
    WHERE nse_symbol = 'MID150BEES'
      AND Close > 0
),
ind AS (
    SELECT
        *,
        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
        ) AS sma50,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 20 PRECEDING AND CURRENT ROW
        ) AS sma21,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 13 PRECEDING AND CURRENT ROW
        ) AS sma14,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS sma7,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
        ) AS sma3,

        MAX(c) OVER (
            ORDER BY d
            ROWS BETWEEN 179 PRECEDING AND CURRENT ROW
        ) AS max_180d,

        MIN(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS min_7d,

        -- ---- regime inputs: NULL until a full window of history exists ----
        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW) = 200
             THEN AVG(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)
        END AS sma200,

        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW) = 252
             THEN MAX(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW)
        END AS max_252d
    FROM px_local
),
-- 1) raw daily state, using only data up to and including day d (no look-ahead)
raw AS (
    SELECT
        *,
        CASE
            WHEN sma200 IS NULL OR max_252d IS NULL THEN NULL
            WHEN (c < sma200 AND sma50 < sma200)
                 OR 100.0 * (c - max_252d) / max_252d <= -20       THEN 'BEAR'
            WHEN c > sma200 AND sma50 > sma200                      THEN 'BULL'
            ELSE 'SIDEWAYS'
        END AS raw_regime
    FROM ind
),
-- 2) hysteresis: a state is "confirmed" only when the last 5 closes all agree
confirm AS (
    SELECT
        *,
        CASE WHEN COUNT(raw_regime) OVER w5 = 5
                  AND MIN(raw_regime) OVER w5 = MAX(raw_regime) OVER w5
             THEN raw_regime
        END AS confirmed
    FROM raw
    WINDOW w5 AS (ORDER BY d ROWS BETWEEN 4 PRECEDING AND CURRENT ROW)
),
-- 3) regime = the most recent confirmed state (short blips never change it)
stamped AS (
    SELECT
        *,
        LAST_VALUE(confirmed IGNORE NULLS) OVER (
            ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS regime
    FROM confirm
)
SELECT
    instrument,
    d,
    ROUND(o, 2) AS o,
    ROUND(h, 2) AS h,
    ROUND(l, 2) AS l,
    ROUND(c, 2) AS c,
    v,
    ROUND(sma50, 2) AS sma50,
    ROUND(sma21, 2) AS sma21,
    ROUND(sma14, 2) AS sma14,
    ROUND(sma7, 2)  AS sma7,
    ROUND(sma3, 2)  AS sma3,
    ROUND(max_180d, 2) AS max_180d,
    ROUND(min_7d, 2)   AS min_7d,
    ROUND(100.0 * (c - max_180d) / NULLIF(max_180d, 0), 2) AS pct_from_max,
    ROUND(100.0 * (c - min_7d) / NULLIF(min_7d, 0), 2)   AS pct_from_min,
    -- appended columns (existing ones are unchanged)
    ROUND(sma200, 2)   AS sma200,
    ROUND(max_252d, 2) AS max_252d,
    ROUND(100.0 * (c - max_252d) / NULLIF(max_252d, 0), 2) AS pct_from_max_252,
    raw_regime,        -- today's unfiltered state
    regime             -- BULL / BEAR / SIDEWAYS, confirmed for 5 closes; NULL during warm-up
FROM stamped
WHERE d >= DATE '2018-09-01'
ORDER BY d;

--  ===========================================================================
--  NIFTYSMLCAP250
--  ===========================================================================

CREATE OR REPLACE VIEW NIFTYSMLCAP250 AS
WITH px_local AS (
    SELECT
        nse_symbol AS instrument,
        Date AS d,
        Open AS o,
        High AS h,
        Low AS l,
        Close AS c,
        Volume AS v
    FROM benchmark_prices
    WHERE nse_symbol = 'NIFTYSMLCAP250'
      AND Close > 0
),
ind AS (
    SELECT
        *,
        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
        ) AS sma50,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 20 PRECEDING AND CURRENT ROW
        ) AS sma21,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 13 PRECEDING AND CURRENT ROW
        ) AS sma14,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS sma7,

        AVG(c) OVER (
            ORDER BY d
            ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
        ) AS sma3,

        MAX(c) OVER (
            ORDER BY d
            ROWS BETWEEN 179 PRECEDING AND CURRENT ROW
        ) AS max_180d,

        MIN(c) OVER (
            ORDER BY d
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ) AS min_7d,

        -- ---- regime inputs: NULL until a full window of history exists ----
        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW) = 200
             THEN AVG(c) OVER (ORDER BY d ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)
        END AS sma200,

        CASE WHEN COUNT(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW) = 252
             THEN MAX(c) OVER (ORDER BY d ROWS BETWEEN 251 PRECEDING AND CURRENT ROW)
        END AS max_252d
    FROM px_local
),
-- 1) raw daily state, using only data up to and including day d (no look-ahead)
raw AS (
    SELECT
        *,
        CASE
            WHEN sma200 IS NULL OR max_252d IS NULL THEN NULL
            WHEN (c < sma200 AND sma50 < sma200)
                 OR 100.0 * (c - max_252d) / max_252d <= -20       THEN 'BEAR'
            WHEN c > sma200 AND sma50 > sma200                      THEN 'BULL'
            ELSE 'SIDEWAYS'
        END AS raw_regime
    FROM ind
),
-- 2) hysteresis: a state is "confirmed" only when the last 5 closes all agree
confirm AS (
    SELECT
        *,
        CASE WHEN COUNT(raw_regime) OVER w5 = 5
                  AND MIN(raw_regime) OVER w5 = MAX(raw_regime) OVER w5
             THEN raw_regime
        END AS confirmed
    FROM raw
    WINDOW w5 AS (ORDER BY d ROWS BETWEEN 4 PRECEDING AND CURRENT ROW)
),
-- 3) regime = the most recent confirmed state (short blips never change it)
stamped AS (
    SELECT
        *,
        LAST_VALUE(confirmed IGNORE NULLS) OVER (
            ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS regime
    FROM confirm
)
SELECT
    instrument,
    d,
    ROUND(o, 2) AS o,
    ROUND(h, 2) AS h,
    ROUND(l, 2) AS l,
    ROUND(c, 2) AS c,
    v,
    ROUND(sma50, 2) AS sma50,
    ROUND(sma21, 2) AS sma21,
    ROUND(sma14, 2) AS sma14,
    ROUND(sma7, 2)  AS sma7,
    ROUND(sma3, 2)  AS sma3,
    ROUND(max_180d, 2) AS max_180d,
    ROUND(min_7d, 2)   AS min_7d,
    ROUND(100.0 * (c - max_180d) / NULLIF(max_180d, 0), 2) AS pct_from_max,
    ROUND(100.0 * (c - min_7d) / NULLIF(min_7d, 0), 2)   AS pct_from_min,
    -- appended columns (existing ones are unchanged)
    ROUND(sma200, 2)   AS sma200,
    ROUND(max_252d, 2) AS max_252d,
    ROUND(100.0 * (c - max_252d) / NULLIF(max_252d, 0), 2) AS pct_from_max_252,
    raw_regime,        -- today's unfiltered state
    regime             -- BULL / BEAR / SIDEWAYS, confirmed for 5 closes; NULL during warm-up
FROM stamped
WHERE d >= DATE '2018-09-01'
ORDER BY d;