-- CCKLINE-P0-20261226 / P0-3：信号入列前过滤审计日志
-- 记录过期事件、稳定币巨鲸误判、AI 评语方向互斥三类拦截，条数与原因可查。
CREATE TABLE IF NOT EXISTS biz.signal_filter_log (
    id          BIGSERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    stage       TEXT NOT NULL,          -- pre_entry_expired / pre_entry_stablecoin / ai_verdict_conflict
    signal_type TEXT,
    target      TEXT,
    asset_id    BIGINT,
    event_date  TEXT,
    days_old    INTEGER,
    expire_days INTEGER,
    action      TEXT NOT NULL DEFAULT 'drop',  -- drop / downgrade
    reason      TEXT NOT NULL,
    detail      JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_signal_filter_log_ts
    ON biz.signal_filter_log (ts DESC);
CREATE INDEX IF NOT EXISTS idx_signal_filter_log_stage_ts
    ON biz.signal_filter_log (stage, ts DESC);

COMMENT ON TABLE biz.signal_filter_log IS
    'P0-3 信号入列前过滤审计日志（工单 CCKLINE-P0-20261226）';
