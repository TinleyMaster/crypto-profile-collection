-- Catalyst Pre2 事前波动前兆 · 每日监控事实表（宽表，一天一行）
-- 写入方：scripts/bin/catalyst_pre2_daily_mail.py（--mail / --save 时同事务 UPSERT）
-- 口径与 /api/catalyst/exante、/api/catalyst/exante/monitor 完全同源：
--   特征严格早于信号生成时间（market_date < created_at::date），不混入事后特征，不预测涨跌方向。

CREATE TABLE IF NOT EXISTS biz.catalyst_pre2_daily (
    report_date       DATE        NOT NULL,          -- UTC 自然日（主键）
    open_total        INTEGER     NOT NULL DEFAULT 0, -- 全量 open 池校验条数
    pre2_hits         INTEGER     NOT NULL DEFAULT 0, -- 当日 pre2 命中总条数
    avg7              NUMERIC(10,2),                 -- 近 7 日命中均值
    delta7            NUMERIC(10,2),                 -- 今日 - 近 7 日均值
    hit_source        TEXT        NOT NULL DEFAULT 'live', -- live=当日实盘 / backfill=缺日同口径回算
    leak_alerts       INTEGER     NOT NULL DEFAULT 0, -- 全量 open 池时序防泄漏告警条数
    hit_leak_alerts   INTEGER     NOT NULL DEFAULT 0, -- 当日命中清单泄露告警条数
    no_market_daily   INTEGER     NOT NULL DEFAULT 0, -- 无事前日线标的数
    oos_lift          NUMERIC(10,2),                 -- OOS lift = big13(pre2=2)/big13(pre2=0)
    d30_lift          NUMERIC(10,2),                 -- 近 30 天 lift
    lift_drop_pct     NUMERIC(10,1),                 -- lift 环比下滑百分比（正=下滑）
    hi_drop_pct       NUMERIC(10,1),                 -- pre2=2 绝对 big13 环比下跌百分比（正=下跌）
    driver            TEXT,                          -- 归因：baseline / factor_decay / mixed / stable / unknown
    risk_alert        BOOLEAN     NOT NULL DEFAULT FALSE,
    pool_baselines    JSONB       NOT NULL DEFAULT '{}'::jsonb, -- IS/OOS/30D 全池基线 big13/big19
    layers            JSONB       NOT NULL DEFAULT '{}'::jsonb, -- IS/OOS/30D × pre2=0/1/2/ALL 分层明细
    risk_flags        JSONB       NOT NULL DEFAULT '[]'::jsonb, -- 触发的风险预警条目
    notes             JSONB       NOT NULL DEFAULT '[]'::jsonb, -- 定性备注（基线变化 vs 因子绝对效果）
    hits_snapshot     JSONB       NOT NULL DEFAULT '[]'::jsonb, -- 当日命中标的快照（用于审计）
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (report_date)
);

CREATE INDEX IF NOT EXISTS ix_catalyst_pre2_daily_date_desc
    ON biz.catalyst_pre2_daily (report_date DESC);

COMMENT ON TABLE biz.catalyst_pre2_daily IS
    'Catalyst Pre2 事前波动前兆每日监控事实表；一日一行，记录命中数、分层 big13/big19/lift、全池基线、时序防泄漏告警与归因；仅统计事实，不预测涨跌方向';
COMMENT ON COLUMN biz.catalyst_pre2_daily.hit_source IS 'live=当日实盘快照；backfill=缺日按同口径回算，后续实盘 UPSERT 覆盖';
COMMENT ON COLUMN biz.catalyst_pre2_daily.layers IS '按 period(IS/OOS/30D) 与 pre2 桶(0/1/2/ALL) 存 n/big13/big19/hit72/abs72/lift';
