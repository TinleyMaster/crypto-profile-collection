-- CCKLINE-P1P2-20261228 / P1-7 解锁同日双源冲突：提供 canonical 解锁事件视图
--
-- Root cause（prod 只读实测 2026-12-28）：
--   biz.asset_unlock_event 主键含 source_code，同一 (asset_id, unlock_date, unlock_type)
--   同时落了 tokenomics.com 与 tokenomist 两条，比例/金额口径不同。
--   实测 AEON(11070) 2026-12-27 解锁 32,000,000 枚：
--     tokenomics.com → unlock_ratio_mcap=12.7517%, unlock_value_usd=437,542.80
--     tokenomist     → unlock_ratio_mcap=13.2255%, unlock_value_usd=965,801.21
--   全表 4370 行中 87 组同键多源重复（174 行）。
--   展示层各查询未指定 canonical source ⇒ 同屏出现 12.75% / 13.23% 自相矛盾。
--
-- 修复：只读视图按 (asset_id, unlock_date, unlock_type) 去重，
--   优先 tokenomics.com（与 app.py 任务说明「tokenomics.com 优先 / tokenomist.ai 兜底」一致），
--   物理表不删行，审计与回源不受影响。

CREATE OR REPLACE VIEW biz.v_unlock_event_canonical AS
SELECT DISTINCT ON (asset_id, unlock_date, unlock_type) *
FROM biz.asset_unlock_event
ORDER BY asset_id, unlock_date, unlock_type,
    CASE source_code
        WHEN 'tokenomics.com' THEN 0
        WHEN 'tokenomist.ai'  THEN 1
        WHEN 'tokenomist'     THEN 2
        WHEN 'AI测算'         THEN 3
        ELSE 4
    END,
    updated_at DESC NULLS LAST,
    created_at DESC NULLS LAST;

COMMENT ON VIEW biz.v_unlock_event_canonical IS
    'fix_123：同日同解锁类型多源去重，tokenomics.com 优先；供展示层统一取数';
