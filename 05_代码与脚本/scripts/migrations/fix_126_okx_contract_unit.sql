-- CCKLINE-DEPTH-R-20261229 · ③ OKX 合约张数单位一次性口径校正
-- root cause：OKX BTC-USDT-SWAP 的 sz 单位为「张」（public/instruments: ctVal=0.01 BTC,
--             ctValCcy=BTC, ctMult=1），采集器原按 px*sz 直接当 USD，放大 100 倍
--             （OKX 假 $1.09B / 总量 $1.23B，实际约 $10.9M，与 Bybit/Binance 同量级）。
-- 只做幂等口径校正（不涉及删除/清表）；标记表确保重复执行不二次缩放。

CREATE TABLE IF NOT EXISTS biz.depth_okx_unit_fix_log (
    fix_key    TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note       TEXT
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM biz.depth_okx_unit_fix_log WHERE fix_key = 'okx_ct_val_0p01_20261229') THEN
        UPDATE biz.depth_wall_bucket
           SET usd = ROUND(usd * 0.01, 2)
         WHERE exchange = 'okx' AND usd IS NOT NULL;

        UPDATE biz.depth_liq_filled
           SET usd = ROUND(usd * 0.01, 2)
         WHERE inst_family = 'BTC-USDT' AND usd IS NOT NULL;

        INSERT INTO biz.depth_okx_unit_fix_log (fix_key, note)
        VALUES ('okx_ct_val_0p01_20261229',
                'OKX sz 张数×ctVal(0.01 BTC) 换算，历史 depth_wall_bucket / depth_liq_filled.usd ÷ 100');
    END IF;
END $$;

COMMENT ON COLUMN biz.depth_wall_bucket.usd IS
  '±2% 价格桶内挂单 USD 静态存量；OKX 已按 ctVal=0.01 BTC 换算为真实 BTC 数量（与 Bybit/Binance/HL 同量纲，但各所档位覆盖带宽不同）';
COMMENT ON COLUMN biz.depth_liq_filled.usd IS
  'OKX 已发生强平名义 USD = bk_px * sz * 0.01（sz 为合约张数，1 张 = 0.01 BTC）';
