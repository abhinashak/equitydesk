-- SELECT * FROM ip_w_on('2026-12-05', 320, ['nifty50'], 44, 'ensemble', 0.80, 50, 'value');
CREATE OR REPLACE MACRO ip_w_on(
  p_exec_dt,
  p_lookback_cal_days,
  p_caps,
  p_top_n,
  p_sel_mode,
  p_ens_turnover,
  p_mom_days,
  p_mom_wt
) AS TABLE (
  WITH cfg AS (
    SELECT
      CAST(p_exec_dt AS DATE) AS req_exec_dt,
      coalesce(CAST(p_lookback_cal_days AS INTEGER), 320) AS eff_lookback_cal_days,
      coalesce(p_caps, ['nifty50']) AS eff_caps,
      coalesce(CAST(p_top_n AS BIGINT), 44) AS eff_top_n,
      coalesce(CAST(p_sel_mode AS VARCHAR), 'ensemble') AS eff_sel_mode,
      coalesce(CAST(p_ens_turnover AS DOUBLE), 0.80) AS eff_ens_turnover,
      coalesce(CAST(p_mom_days AS INTEGER), 50) AS eff_mom_days,
      coalesce(CAST(p_mom_wt AS VARCHAR), 'value') AS eff_mom_wt
  ),
  stocks_raw AS (
    SELECT
      CAST(t."Date" AS DATE) AS date,
      CAST(t."Open" AS DOUBLE) AS open,
      CAST(t."Close" AS DOUBLE) AS close,
      CAST(t."Volume" AS BIGINT) AS volume,
      CASE
        WHEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) IS NOT NULL
         AND UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR))) <> ''
          THEN UPPER(TRIM(CAST(t."nse_symbol" AS VARCHAR)))
        ELSE UPPER(TRIM(CAST(t."Ticker" AS VARCHAR)))
      END AS symbol
    FROM ticker_prices_extended t
    CROSS JOIN cfg c
    WHERE t."Close" > 0
      AND t."Open" > 0
      AND t."High" >= t."Low"
      AND t."Volume" > 0
      AND list_contains(c.eff_caps, LOWER(TRIM(CAST(t."market_cap" AS VARCHAR))))
      AND CAST(t."Date" AS DATE) <= c.req_exec_dt
      AND CAST(t."Date" AS DATE) >= c.req_exec_dt - CAST(GREATEST(c.eff_lookback_cal_days, c.eff_mom_days * 2 + 120) AS INTEGER)
    QUALIFY row_number() OVER (
      PARTITION BY symbol, CAST(t."Date" AS DATE)
      ORDER BY CAST(t."Volume" AS BIGINT) DESC
    ) = 1
  ),
  eff_dates AS (
    SELECT
      coalesce((SELECT max(date) FROM stocks_raw WHERE date <= c.req_exec_dt), c.req_exec_dt) AS exec_dt,
      (
        SELECT max(date)
        FROM stocks_raw
        WHERE date < coalesce((SELECT max(date) FROM stocks_raw WHERE date <= c.req_exec_dt), c.req_exec_dt)
      ) AS dec_dt
    FROM cfg c
  ),
  feat_base AS (
    SELECT
      s.symbol,
      s.date,
      s.close,
      row_number() OVER (PARTITION BY s.symbol ORDER BY s.date) AS rn,
      CASE
        WHEN count(*) OVER w = 60 THEN avg(s.close * CAST(s.volume AS DOUBLE)) OVER w
      END AS to60
    FROM stocks_raw s
    WINDOW w AS (PARTITION BY s.symbol ORDER BY s.date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)
  ),
  dec_feat AS (
    SELECT
      b.symbol,
      b.date,
      b.to60,
      b.close / NULLIF(m.close, 0.0) - 1.0 AS mom
    FROM feat_base b
    JOIN eff_dates d
      ON b.date = d.dec_dt
    CROSS JOIN cfg c
    LEFT JOIN feat_base m
      ON m.symbol = b.symbol
     AND m.rn = b.rn - c.eff_mom_days
    WHERE b.to60 IS NOT NULL
  ),
  ranked_turn AS (
    SELECT
      symbol,
      date,
      to60,
      row_number() OVER (ORDER BY to60 DESC, symbol) AS turnover_rk
    FROM dec_feat
  ),
  turn AS (
    SELECT
      d.exec_dt,
      d.dec_dt,
      rt.symbol,
      rt.to60 / NULLIF(sum(rt.to60) OVER (), 0.0) AS w_t
    FROM eff_dates d
    CROSS JOIN cfg c
    JOIN ranked_turn rt
      ON rt.turnover_rk <= c.eff_top_n
    WHERE d.dec_dt IS NOT NULL
  ),
  mom_rank AS (
    SELECT
      d.exec_dt,
      d.dec_dt,
      df.symbol,
      df.mom,
      row_number() OVER (ORDER BY df.mom DESC, df.symbol) AS rk
    FROM eff_dates d
    JOIN dec_feat df
      ON df.date = d.dec_dt
    WHERE d.dec_dt IS NOT NULL
      AND df.mom > 0
  ),
  mom_pick AS (
    SELECT
      m.exec_dt,
      m.dec_dt,
      m.symbol,
      CASE c.eff_mom_wt
        WHEN 'rank' THEN (count(*) OVER () - m.rk + 1)::DOUBLE
        ELSE m.mom
      END AS s
    FROM mom_rank m
    CROSS JOIN cfg c
    WHERE m.rk <= c.eff_top_n
  ),
  mom AS (
    SELECT
      exec_dt,
      dec_dt,
      symbol,
      s / NULLIF(sum(s) OVER (), 0.0) AS w_m
    FROM mom_pick
  ),
  mix AS (
    SELECT
      coalesce(t.exec_dt, m.exec_dt) AS exec_dt,
      coalesce(t.dec_dt, m.dec_dt) AS dec_dt,
      coalesce(t.symbol, m.symbol) AS symbol,
      coalesce(t.w_t, 0.0) AS w_t,
      coalesce(m.w_m, 0.0) AS w_m
    FROM turn t
    FULL OUTER JOIN mom m
      ON m.exec_dt = t.exec_dt
     AND m.symbol = t.symbol
  ),
  blend AS (
    SELECT
      x.exec_dt,
      x.dec_dt,
      x.symbol,
      CASE
        WHEN c.eff_sel_mode = 'turnover' THEN x.w_t
        ELSE c.eff_ens_turnover * x.w_t
             + (1.0 - c.eff_ens_turnover) * CASE
                 WHEN coalesce(sum(x.w_m) OVER (), 0.0) > 0 THEN x.w_m
                 ELSE x.w_t
               END
      END AS w
    FROM mix x
    CROSS JOIN cfg c
  )
  SELECT
    b.dec_dt,
    b.exec_dt,
    b.symbol,
    round(b.w,3),
    round( coalesce(x.open, a.close) ,1) AS pxo
  FROM blend b
  LEFT JOIN stocks_raw x
    ON x.symbol = b.symbol
   AND x.date = b.exec_dt
  ASOF LEFT JOIN stocks_raw a
    ON b.symbol = a.symbol
   AND b.exec_dt >= a.date
  WHERE b.w > 0
);