-- ============================================================
-- fix_120_gainer_prepool.sql
-- 涨幅榜「候选池预筛」（2026-12-02 用户方案）：旁路落库，不改实盘。
--
-- 背景
--   现行 A 档 pre_pool_gate（execute_gainers_v2.py:546）是「事后闸门」：
--   先有 A 档信号（chg24≥50%）再回看前 24h 是否满足前置形态，命中写进
--   params JSON 快照，不落表。用户方案要把「前置信号」提前成候选池预筛：
--   扫描器每 30min 全市场扫一遍，凡满足
--     chg24 ∈ [10%, 30%) + 1h 量比 ≥ 3 + 收盘破前 4h 高点
--   即写进候选池（**不落 scan_gainer_signal、不告警、不下单**）。
--   池内币继续走现有 A/B 事件检测，触发后再走全套闸门下单——实盘口径零改动。
--
-- 设计
--   * 独立表 biz.gainer_prepool，与 scan_gainer_signal 完全解耦：
--     候选池行不产生任何信号/成交，日报/回测/执行器都不读它。
--   * 幂等：PRIMARY KEY (symbol, bar_ts)，同一已收盘 1h bar 只记一次；
--     重复扫描 ON CONFLICT DO NOTHING（不更新，保留首次命中快照）。
--   * 命中时间 bar_ts = 已收盘 1h bar 的 open_time（与扫描器事件口径一致）。
-- ============================================================

CREATE TABLE IF NOT EXISTS biz.gainer_prepool (
    symbol        TEXT        NOT NULL,   -- 合约符号，如 BTCUSDT（与 asset_klines 同口径）
    bar_ts        TIMESTAMPTZ NOT NULL,   -- 命中的已收盘 1h bar 开盘时间
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT NOW(),  -- 首次扫到该命中的时间
    close_px      NUMERIC(24,8),          -- 命中 bar 收盘价
    chg_24h_pct   NUMERIC(10,4),          -- 24h 涨幅（百分数）
    vr_1h         NUMERIC(10,4),          -- 1h 量比 = quote_vol / 前20根均量
    high_4h_prev  NUMERIC(24,8),          -- 被突破的前 4h 高点（max high of 前4根）
    quote_vol     NUMERIC(30,2),          -- 命中 bar 成交额
    PRIMARY KEY (symbol, bar_ts)
);

CREATE INDEX IF NOT EXISTS idx_gainer_prepool_bar_ts ON biz.gainer_prepool (bar_ts DESC);
CREATE INDEX IF NOT EXISTS idx_gainer_prepool_first_seen ON biz.gainer_prepool (first_seen DESC);

COMMENT ON TABLE biz.gainer_prepool IS
    '涨幅榜候选池预筛（旁路观察，不落信号/不告警/不下单）。条件 chg24∈[10%,30%)+1h量比≥3+收盘破前4h高点。';
COMMENT ON COLUMN biz.gainer_prepool.bar_ts IS
    '命中的已收盘 1h bar 的 open_time；与 scan_gainers_v2 事件 bar 口径一致。';
