-- CCKLINE-P2-20261229 刀 3 / C2：展示层快照表（只存展示字段，不动数据管道）
-- 保留上限：90 天（写入时清理过期行，另由每日清理兜底），过期链接返回 410 明确提示，
-- 绝不静默回退显示当前数值。
CREATE TABLE IF NOT EXISTS biz.display_snapshot (
    snap_id       BIGSERIAL PRIMARY KEY,
    scope         TEXT NOT NULL CHECK (scope IN ('catalyst', 'unlock', 'onchain')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at    TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '90 days'),
    as_of         TEXT,
    payload       JSONB NOT NULL,
    source_urls   TEXT[] NOT NULL DEFAULT '{}',
    caliber_note  TEXT
);

CREATE INDEX IF NOT EXISTS idx_display_snapshot_scope_created
    ON biz.display_snapshot (scope, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_display_snapshot_expires
    ON biz.display_snapshot (expires_at);

COMMENT ON TABLE biz.display_snapshot IS
  'P2 C2 展示快照：仅存前端一次读取的展示字段供「复制此刻链接」回看，保留 90 天，不参与任何数据管道';
