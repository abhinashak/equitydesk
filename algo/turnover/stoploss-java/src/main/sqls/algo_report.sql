


-- ---------- results ----------
-- Rebalance summary . turnover - Two-way portfolio rotation fraction

CREATE OR REPLACE TABLE ip_rebalances AS
    SELECT n.k, n.dec_dt, n.exec_dt, n.n_names, round(n.tau, 4) AS turnover,
           round(n.v_after / (1.0 - n.tau * (p.cost_bps / 10000.0 + p.stt_rate)) * n.tau * (p.cost_bps / 10000.0 + p.stt_rate), 2) AS cost_rs
    FROM ip_nav n CROSS JOIN ip_params p ORDER BY n.k;

    CREATE OR REPLACE TABLE ip_perf AS
    WITH s AS (
      SELECT 'Portfolio' AS who, date, port_eq AS v FROM ip_equity
      UNION ALL SELECT 'Benchmark', date, bench_eq FROM ip_equity
    ), r AS (
      SELECT who, date, v, v / lag(v) OVER (PARTITION BY who ORDER BY date) - 1.0 AS ret,
             v / max(v) OVER (PARTITION BY who ORDER BY date) - 1.0 AS dd
      FROM s
    )
    SELECT who,
           round(arg_max(v, date), 2) AS final_equity,
           round((arg_max(v, date) / arg_min(v, date) - 1.0) * 100, 2) AS total_return_pct,
           round((power(arg_max(v, date) / arg_min(v, date), 252.0 / greatest(1, count(*) - 1)) - 1.0) * 100, 2) AS cagr_pct,
           round(avg(ret) / nullif(stddev_pop(ret), 0) * sqrt(252.0), 2) AS sharpe,
           round(abs(min(dd)) * 100, 2) AS max_dd_pct
    FROM r GROUP BY who ORDER BY who DESC;

CREATE OR REPLACE TABLE ip_tracking AS
    WITH raw_r AS (
      SELECT
        idx,
        date,
        port_eq / NULLIF(lag(port_eq) OVER (ORDER BY idx), 0.0) - 1.0 AS rp,
        bench_eq / NULLIF(lag(bench_eq) OVER (ORDER BY idx), 0.0) - 1.0 AS rb
      FROM ip_equity
    ),
    valid_r AS (
      SELECT
        idx,
        date,
        rp,
        rb,
        (abs(rp) > 0.50 OR abs(rb) > 0.50) AS is_jump_artifact
      FROM raw_r
      WHERE rp IS NOT NULL
        AND rb IS NOT NULL
    ),
    clean_r AS (
      SELECT
        idx,
        date,
        rp,
        rb,
        (rp - rb) AS active_ret
      FROM valid_r
      WHERE NOT is_jump_artifact
    )
    SELECT
      round(corr(rp, rb), 4) AS correlation,
      round(covar_pop(rp, rb) / NULLIF(var_pop(rb), 0.0), 3) AS beta,
      round(stddev_pop(active_ret) * sqrt(252.0) * 100, 2) AS tracking_error_pct,
      round((avg(rp) - avg(rb)) * 252.0 * 100, 2) AS active_return_pct_pa,
      (SELECT sum(stale_marks) FROM ip_equity) AS stale_marks,
      (SELECT round(avg(tau) * 100, 1) FROM ip_nav WHERE k > 0) AS avg_turnover_pct_per_rebalance,
      (SELECT round(sum(cost_rs), 0) FROM ip_rebalances) AS total_cost_rs,
      (SELECT count(*) FROM valid_r WHERE is_jump_artifact) AS excluded_jump_days,
      (SELECT round(min(rb) * 100, 2) FROM valid_r) AS min_raw_bench_ret_pct,
      (SELECT round(max(rb) * 100, 2) FROM valid_r) AS max_raw_bench_ret_pct
    FROM clean_r;

CREATE OR REPLACE TABLE ip_yearly AS
    SELECT year(date) AS year,
           round((arg_max(port_eq, date) / coalesce(lag(arg_max(port_eq, date)) OVER (ORDER BY year(date)), (SELECT init_capital FROM ip_params)) - 1) * 100, 2) AS portfolio_pct,
           round((arg_max(bench_eq, date) / coalesce(lag(arg_max(bench_eq, date)) OVER (ORDER BY year(date)), (SELECT init_capital FROM ip_params)) - 1) * 100, 2) AS benchmark_pct
    FROM ip_equity GROUP BY year(date) ORDER BY year;

SELECT * FROM ip_perf;
SELECT * FROM ip_tracking;
SELECT * FROM ip_yearly;
SELECT * FROM holdings_on('2026-12-04');