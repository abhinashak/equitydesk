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
