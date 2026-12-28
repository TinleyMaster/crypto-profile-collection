-- CCKLINE-P1P2-20261228 / P1-3 多口径矛盾：统一全历史与滚动分位视图样本集
--
-- Root cause（prod 只读实测 2026-12-28）：
--   长表 VIEW biz.cm_onchain_percentile 逐指标剔除 NULL 后各自 percent_rank；
--   宽表 VIEW biz.cm_onchain_percentile_full / _roll365 在最外层用
--   `WHERE cap_mvrv_cur IS NOT NULL` 把整行剔除，导致其他指标缺失了大量历史样本。
--   实测 XRP(asset_id=1127)：cm_asset_onchain_daily 共 5107 天，其中 592 天
--   cap_mvrv_cur IS NULL、591 天 adr_act_cnt 非空（主要为 2014 年早期低活跃日）。
--   结果同日同指标 adr_act 两套分位不一致：
--     12-24 宽表 90.23% vs 长表 91.36%；12-26 宽表 94.11% vs 长表 94.79%。
--   前端卡片读宽表、AI 文案读长表 ⇒ 同屏「XRP 分位 90.3% vs 91.4%」矛盾。
--
-- 修复：宽表改为与长表完全相同的「逐指标非 NULL 样本」percent_rank 口径，
--   输出列名/行集（仍仅保留 cap_mvrv_cur IS NOT NULL 的币日）保持不变。
--   非破坏性 DDL（CREATE OR REPLACE VIEW），可回退：旧定义见本目录下方注释。
--
-- 旧 biz.cm_onchain_percentile_full 定义（回退用）：
--   SELECT asset_id, cm_symbol, metric_date,
--     round((100.0::double precision * percent_rank() OVER (PARTITION BY asset_id ORDER BY cap_mvrv_cur))::numeric, 2) AS mvrv_pct_full,
--     ... (adr_act_cnt / tx_tfr_cnt / flow_in_ex_usd / flow_out_ex_usd / roi_30d / roi_1yr / volume_reported_spot_usd_1d)
--     CASE WHEN percent_rank() OVER (PARTITION BY asset_id ORDER BY cap_mvrv_cur) > 0.90 THEN 'HIGH'
--          WHEN percent_rank() OVER (PARTITION BY asset_id ORDER BY cap_mvrv_cur) < 0.10 THEN 'LOW'
--          ELSE 'NONE' END AS mvrv_extreme
--   FROM biz.cm_asset_onchain_daily WHERE cap_mvrv_cur IS NOT NULL;

CREATE OR REPLACE VIEW biz.cm_onchain_percentile_full AS
WITH d AS (
    SELECT asset_id, cm_symbol, metric_date,
           cap_mvrv_cur, adr_act_cnt, tx_tfr_cnt,
           flow_in_ex_usd, flow_out_ex_usd, roi_30d, roi_1yr,
           volume_reported_spot_usd_1d
    FROM biz.cm_asset_onchain_daily
),
long AS (
    SELECT asset_id, metric_date, 'mvrv' AS metric, cap_mvrv_cur AS value FROM d WHERE cap_mvrv_cur IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'adr_act',    adr_act_cnt                  FROM d WHERE adr_act_cnt IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'tx_tfr',     tx_tfr_cnt                   FROM d WHERE tx_tfr_cnt IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'flow_in',    flow_in_ex_usd               FROM d WHERE flow_in_ex_usd IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'flow_out',   flow_out_ex_usd              FROM d WHERE flow_out_ex_usd IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'roi30d',     roi_30d                      FROM d WHERE roi_30d IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'roi1yr',     roi_1yr                      FROM d WHERE roi_1yr IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'vol',        volume_reported_spot_usd_1d  FROM d WHERE volume_reported_spot_usd_1d IS NOT NULL
),
pct AS (
    SELECT asset_id, metric_date, metric,
           percent_rank() OVER (PARTITION BY asset_id, metric ORDER BY value) AS pr_full,
           round((100.0 * percent_rank() OVER (PARTITION BY asset_id, metric ORDER BY value))::numeric, 2) AS pct_full
    FROM long
)
SELECT d.asset_id, d.cm_symbol, d.metric_date,
       MAX(CASE WHEN p.metric = 'mvrv'     THEN p.pct_full END) AS mvrv_pct_full,
       MAX(CASE WHEN p.metric = 'adr_act'  THEN p.pct_full END) AS adr_pct_full,
       MAX(CASE WHEN p.metric = 'tx_tfr'   THEN p.pct_full END) AS tx_pct_full,
       MAX(CASE WHEN p.metric = 'flow_in'  THEN p.pct_full END) AS flow_in_pct_full,
       MAX(CASE WHEN p.metric = 'flow_out' THEN p.pct_full END) AS flow_out_pct_full,
       MAX(CASE WHEN p.metric = 'roi30d'   THEN p.pct_full END) AS roi_30d_pct_full,
       MAX(CASE WHEN p.metric = 'roi1yr'   THEN p.pct_full END) AS roi_1yr_pct_full,
       MAX(CASE WHEN p.metric = 'vol'      THEN p.pct_full END) AS vol_pct_full,
       CASE
           WHEN MAX(CASE WHEN p.metric = 'mvrv' THEN p.pr_full END) > 0.90 THEN 'HIGH'
           WHEN MAX(CASE WHEN p.metric = 'mvrv' THEN p.pr_full END) < 0.10 THEN 'LOW'
           ELSE 'NONE'
       END AS mvrv_extreme
FROM d
LEFT JOIN pct p ON p.asset_id = d.asset_id AND p.metric_date = d.metric_date
WHERE d.cap_mvrv_cur IS NOT NULL
GROUP BY d.asset_id, d.cm_symbol, d.metric_date;

CREATE OR REPLACE VIEW biz.cm_onchain_percentile_roll365 AS
WITH d AS (
    SELECT asset_id, cm_symbol, metric_date,
           cap_mvrv_cur, adr_act_cnt, tx_tfr_cnt,
           flow_in_ex_usd, flow_out_ex_usd, roi_30d, roi_1yr,
           volume_reported_spot_usd_1d
    FROM biz.cm_asset_onchain_daily
),
long AS (
    SELECT asset_id, metric_date, 'mvrv' AS metric, cap_mvrv_cur AS value FROM d WHERE cap_mvrv_cur IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'adr_act',    adr_act_cnt                  FROM d WHERE adr_act_cnt IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'tx_tfr',     tx_tfr_cnt                   FROM d WHERE tx_tfr_cnt IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'flow_in',    flow_in_ex_usd               FROM d WHERE flow_in_ex_usd IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'flow_out',   flow_out_ex_usd              FROM d WHERE flow_out_ex_usd IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'roi30d',     roi_30d                      FROM d WHERE roi_30d IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'roi1yr',     roi_1yr                      FROM d WHERE roi_1yr IS NOT NULL
    UNION ALL SELECT asset_id, metric_date, 'vol',        volume_reported_spot_usd_1d  FROM d WHERE volume_reported_spot_usd_1d IS NOT NULL
),
pct AS (
    SELECT asset_id, metric_date, metric,
           percent_rank() OVER (PARTITION BY asset_id, metric ORDER BY value ROWS BETWEEN 364 PRECEDING AND CURRENT ROW) AS pr_roll,
           round((100.0 * percent_rank() OVER (PARTITION BY asset_id, metric ORDER BY value ROWS BETWEEN 364 PRECEDING AND CURRENT ROW))::numeric, 2) AS pct_roll
    FROM long
)
SELECT d.asset_id, d.cm_symbol, d.metric_date,
       MAX(CASE WHEN p.metric = 'mvrv'     THEN p.pct_roll END) AS mvrv_pct_roll365,
       MAX(CASE WHEN p.metric = 'adr_act'  THEN p.pct_roll END) AS adr_pct_roll365,
       MAX(CASE WHEN p.metric = 'tx_tfr'   THEN p.pct_roll END) AS tx_pct_roll365,
       MAX(CASE WHEN p.metric = 'flow_in'  THEN p.pct_roll END) AS flow_in_pct_roll365,
       MAX(CASE WHEN p.metric = 'flow_out' THEN p.pct_roll END) AS flow_out_pct_roll365,
       MAX(CASE WHEN p.metric = 'roi30d'   THEN p.pct_roll END) AS roi_30d_pct_roll365,
       MAX(CASE WHEN p.metric = 'roi1yr'   THEN p.pct_roll END) AS roi_1yr_pct_roll365,
       MAX(CASE WHEN p.metric = 'vol'      THEN p.pct_roll END) AS vol_pct_roll365,
       CASE
           WHEN MAX(CASE WHEN p.metric = 'mvrv' THEN p.pr_roll END) > 0.90 THEN 'HIGH'
           WHEN MAX(CASE WHEN p.metric = 'mvrv' THEN p.pr_roll END) < 0.10 THEN 'LOW'
           ELSE 'NONE'
       END AS mvrv_extreme_roll365
FROM d
LEFT JOIN pct p ON p.asset_id = d.asset_id AND p.metric_date = d.metric_date
WHERE d.cap_mvrv_cur IS NOT NULL
GROUP BY d.asset_id, d.cm_symbol, d.metric_date;

COMMENT ON VIEW biz.cm_onchain_percentile_full IS
    'fix_122：逐指标非 NULL 样本 percent_rank，与 biz.cm_onchain_percentile 口径严格一致';
COMMENT ON VIEW biz.cm_onchain_percentile_roll365 IS
    'fix_122：逐指标非 NULL 样本滚动 percent_rank，与 biz.cm_onchain_percentile 口径严格一致';
