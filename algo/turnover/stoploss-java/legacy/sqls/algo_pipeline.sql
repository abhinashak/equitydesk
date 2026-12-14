--   ENSEMBLE OF PRICE AND TURNOVER.
-- Rebuilt whenever ip_reb changes (Java re-runs this file after replacing ip_reb).

-- ---------- target weights at each decision date ----------
CREATE OR REPLACE TABLE ip_w AS
WITH turn AS (            -- sleeve 1: the ORIGINAL ranking: top-n by 60-session turnover, weight ~ turnover
    SELECT r.k, f.symbol, f.to60 / sum(f.to60) OVER (PARTITION BY r.k) AS w_t
    FROM ip_reb r
    JOIN ip_feat f ON f.date = r.dec_dt
    JOIN ip_turnover_daily t ON t.date = f.date AND t.symbol = f.symbol
),
mom_rank AS (             -- sleeve 2: top-n by price movement, positive movers only
    SELECT r.k, f.symbol, f.mom,
           row_number() OVER (PARTITION BY r.k ORDER BY f.mom DESC, f.symbol) AS rk
    FROM ip_reb r
    JOIN ip_feat f ON f.date = r.dec_dt
    WHERE f.mom > 0
),
mom_pick AS (
    SELECT m.k, m.symbol,
           CASE p.mom_wt WHEN 'rank' THEN count(*) OVER (PARTITION BY m.k) - m.rk + 1 ELSE m.mom END AS s
    FROM mom_rank m CROSS JOIN ip_params p
    WHERE m.rk <= p.top_n
),
mom AS (SELECT k, symbol, s / sum(s) OVER (PARTITION BY k) AS w_m FROM mom_pick),
mix AS (
    SELECT coalesce(t.k, m.k) AS k, coalesce(t.symbol, m.symbol) AS symbol,
           coalesce(t.w_t, 0.0) AS w_t, coalesce(m.w_m, 0.0) AS w_m
    FROM turn t FULL OUTER JOIN mom m ON m.k = t.k AND m.symbol = t.symbol
),
blend AS (
    SELECT x.k, x.symbol,
           CASE WHEN p.sel_mode = 'turnover' THEN x.w_t
                -- no positive mover on that date: the momentum share falls back to the turnover ranking
                ELSE p.ens_turnover * x.w_t
                     + (1.0 - p.ens_turnover) * CASE WHEN sum(x.w_m) OVER (PARTITION BY x.k) > 0 THEN x.w_m ELSE x.w_t END
           END AS w
    FROM mix x CROSS JOIN ip_params p
)
SELECT b.k, r.exec_idx, r.exec_dt, b.symbol, b.w, coalesce(x.open, a.close) AS pxo
FROM blend b
JOIN ip_reb r ON r.k = b.k
LEFT JOIN ip_stocks x
    ON x.symbol = b.symbol
   AND x.date = r.exec_dt
ASOF LEFT JOIN ip_stocks a
    ON b.symbol = a.symbol
   AND r.exec_dt >= a.date
WHERE b.w > 0;

-- select * from ip_w where exec_dt = DATE '2019-04-01';

-- previous holdings re-priced at the next execution date
CREATE OR REPLACE TABLE ip_old AS
SELECT w.k + 1 AS k,e.exec_dt, w.symbol,  w.w AS w_old, w.pxo AS px0, coalesce(x.open, a.close) AS px1
FROM ip_w w JOIN ip_reb e ON e.k = w.k + 1
LEFT JOIN ip_stocks x ON x.symbol = w.symbol AND x.date = e.exec_dt
ASOF LEFT JOIN ip_stocks a ON w.symbol = a.symbol AND e.exec_dt >= a.date;

-- gross holding growth factor (G) and
-- one-way-pair turnover - the share of portfolio value rotated
CREATE OR REPLACE TABLE ip_trade AS
     WITH reb_dates AS (
       SELECT DISTINCT k, exec_dt
       FROM ip_reb
     ),
     g AS (
       SELECT
         o.k,
         coalesce(o.exec_dt, r.exec_dt) AS exec_dt,
         sum(o.w_old * o.px1 / o.px0) AS g
       FROM ip_old o
       LEFT JOIN reb_dates r ON r.k = o.k
       GROUP BY o.k, coalesce(o.exec_dt, r.exec_dt)
     ),
     comb AS (
       SELECT
         coalesce(o.k, n.k) AS k,
         coalesce(o.exec_dt, n.exec_dt, r.exec_dt) AS exec_dt,
         coalesce(o.symbol, n.symbol) AS symbol,
         coalesce(o.w_old * o.px1 / o.px0, 0.0) AS old_rel,
         coalesce(n.w, 0.0) AS w_new
       FROM ip_old o
       FULL OUTER JOIN ip_w n
         ON o.k = n.k AND o.symbol = n.symbol
       LEFT JOIN reb_dates r
         ON r.k = coalesce(o.k, n.k)
     )
     SELECT
       c.k,
       coalesce(c.exec_dt, g.exec_dt) AS exec_dt,
       g.g,
       sum(abs(c.w_new * g.g - c.old_rel)) / NULLIF(g.g, 0.0) AS tau
     FROM comb c
     JOIN g ON g.k = c.k
     GROUP BY c.k, coalesce(c.exec_dt, g.exec_dt), g.g
     ORDER BY c.k;

-- rebalance-checkpoint Net Asset Value schedule
-- p.init_capital
CREATE OR REPLACE TABLE ip_nav AS
    SELECT r.k, r.dec_dt, r.exec_idx, r.exec_dt,
           coalesce(t.g, 1.0) AS g, coalesce(t.tau, 1.0) AS tau,
           p.init_capital * exp(sum(ln(coalesce(t.g, 1.0) * (1.0 - coalesce(t.tau, 1.0) * (p.cost_bps / 10000.0 + p.stt_rate))))
                                OVER (ORDER BY r.k)) AS v_after,
           (SELECT count(*) FROM ip_w w WHERE w.k = r.k) AS n_names
    FROM ip_reb r CROSS JOIN ip_params p LEFT JOIN ip_trade t ON t.k = r.k;


-- ---------- daily equity ----------
CREATE OR REPLACE TABLE ip_equity AS
    WITH held AS (
      SELECT c.idx, c.dt, n.k, n.v_after * sum(w.w * coalesce(s.close, a.close) / w.pxo) AS eq,
             count(*) FILTER (WHERE s.close IS NULL) AS stale
      FROM ip_cal c
      ASOF LEFT JOIN ip_nav n ON c.idx >= n.exec_idx
      JOIN ip_w w ON w.k = n.k
      LEFT JOIN ip_stocks s ON s.symbol = w.symbol AND s.date = c.dt
      ASOF LEFT JOIN ip_stocks a ON w.symbol = a.symbol AND c.dt >= a.date
      GROUP BY c.idx, c.dt, n.k, n.v_after
    )
    SELECT c.idx, c.dt AS date, h.k,
           coalesce(h.eq, p.init_capital) AS port_eq,
           p.init_capital * b.bench_close / first_value(b.bench_close) OVER (ORDER BY c.idx) AS bench_eq,
           coalesce(h.stale, 0) AS stale_marks
    FROM ip_cal c CROSS JOIN ip_params p
    LEFT JOIN held h ON h.idx = c.idx
    JOIN ip_bench b ON b.date = c.dt
    ORDER BY c.idx;



-- holdings_on the value
CREATE OR REPLACE MACRO holdings_on(as_of_date) AS TABLE (
  WITH p AS (
    SELECT CAST(as_of_date AS DATE) AS target_dt
  ),
  active_reb AS (
    SELECT n.k, n.dec_dt, n.exec_dt, n.v_after
    FROM ip_nav n
    CROSS JOIN p
    WHERE n.exec_dt <= p.target_dt
    ORDER BY n.exec_dt DESC
    LIMIT 1
  ),
  calc AS (
    SELECT
      p.target_dt AS as_of_date,
      ar.k AS rebalance_k,
      ar.exec_dt AS reb_exec_dt,
      w.symbol,
      round(w.w * 100, 2) AS target_wt_pct,
      round(w.pxo, 2) AS entry_pxo,
      round(coalesce(s.close, a.close), 2) AS mark_px,
      coalesce(s.date, a.date) AS px_date,
      ar.v_after * w.w AS alloc_cost_rs,
      ar.v_after * (w.w * coalesce(s.close, a.close) / NULLIF(w.pxo, 0.0)) AS position_val_rs
    FROM active_reb ar
    CROSS JOIN p
    JOIN ip_w w ON w.k = ar.k
    LEFT JOIN ip_stocks s
      ON s.symbol = w.symbol AND s.date = p.target_dt
    ASOF LEFT JOIN ip_stocks a
      ON a.symbol = w.symbol AND p.target_dt >= a.date
  )
  SELECT
    as_of_date,
    rebalance_k,
    reb_exec_dt,
    symbol,
    target_wt_pct,
    entry_pxo,
    mark_px,
    px_date,
    round(alloc_cost_rs, 2) AS alloc_cost_rs,
    round(position_val_rs, 2) AS position_val_rs,
    round(position_val_rs - alloc_cost_rs, 2) AS pnl_rs,
    round((position_val_rs / NULLIF(alloc_cost_rs, 0.0) - 1.0) * 100, 2) AS pnl_pct
  FROM calc
  ORDER BY pnl_rs DESC, symbol
);

-------------  REBALNCE AMOUNT ------
CREATE OR REPLACE MACRO rebalance_diff(dt1, dt2) AS TABLE (
  WITH d AS (
    SELECT CAST(dt1 AS DATE) AS d1, CAST(dt2 AS DATE) AS d2
  ),
  h1 AS (
    SELECT symbol, target_wt_pct AS wt1, mark_px AS px1, position_val_rs AS val1,
           CAST(floor(position_val_rs / NULLIF(mark_px, 0.0)) AS BIGINT) AS sh1
    FROM holdings_on(CAST(dt1 AS DATE))
  ),
  h2 AS (
    SELECT symbol, target_wt_pct AS wt2, mark_px AS px2, position_val_rs AS val2,
           CAST(floor(position_val_rs / NULLIF(mark_px, 0.0)) AS BIGINT) AS sh2
    FROM holdings_on(CAST(dt2 AS DATE))
  )
  SELECT
    coalesce(h1.symbol, h2.symbol) AS symbol,
    CASE
      WHEN coalesce(h2.sh2, 0) > coalesce(h1.sh1, 0) THEN 'BUY'
      WHEN coalesce(h2.sh2, 0) < coalesce(h1.sh1, 0) THEN 'SELL'
      ELSE 'HOLD'
    END AS action,
    coalesce(h1.sh1, 0) AS sh1,
    coalesce(h2.sh2, 0) AS sh2,
    coalesce(h2.sh2, 0) - coalesce(h1.sh1, 0) AS delta_sh,
    round(coalesce(h1.wt1, 0.0), 2) AS wt1_pct,
    round(coalesce(h2.wt2, 0.0), 2) AS wt2_pct,
    round(coalesce(h2.px2, h1.px1, 0.0), 2) AS px,
    round(abs(coalesce(h2.sh2, 0) - coalesce(h1.sh1, 0)) * coalesce(h2.px2, h1.px1, 0.0), 2) AS trade_val_rs
  FROM h1
  FULL OUTER JOIN h2 ON h1.symbol = h2.symbol
  ORDER BY
    CASE action WHEN 'SELL' THEN 1 WHEN 'BUY' THEN 2 ELSE 3 END,
    trade_val_rs DESC,
    symbol
);

-- Usage:
-- SELECT * FROM rebalance_diff('2026-12-01', '2026-12-04') where trade_val_rs > 2000 ;