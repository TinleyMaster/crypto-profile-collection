-- fix_125: CCKLINE-DEPTH-20261229 · BTC 单点盘口深度 + 清算双轨（全免费公开 REST 轮询快照）
--
-- ⚠️ 口径铁律（与前端 MetricBadge / 推断标注护栏一致）：
--   1. 盘口深度 = 静态挂单观测（USD 存量），可撤单 ⇒ 不是确定支撑/阻力，与成交额（流量）不同量纲，严禁换算。
--   2. Hyperliquid liquidationPx = 官方仓位清算价，但 cross 仓位是**账户级组合清算等效价**，
--      仅覆盖 Hyperliquid 公开大户地址池（按账户价值 TopN），非全网；NULL = 无可用清算价，严禁补 0。
--   3. OKX liquidation-orders = **已发生**强平成交（事后观测），不是未平仓推算清算簇。
--   4. 三类数据分轨存储、分轨展示，严禁合并成单一「清算线」。
--   5. 现有 biz.orderbook_depth_history / biz.liquidation_history 为 CoinGlass 付费 4h 标定表，
--      与本套免费实时快照不同口径，严禁混算。
--
-- 应用方式（幂等，可重复执行）：
--   python 05_代码与脚本/scripts/apply_migration.py fix_125_depth_liquidation.sql

-- 1. 盘口按价格桶聚合的挂单 USD（$25/桶，±2% 价格带）
CREATE TABLE IF NOT EXISTS biz.depth_wall_bucket (
    snapshot_ts   TIMESTAMPTZ    NOT NULL,        -- 批次对齐时间戳（UTC）
    exchange      TEXT           NOT NULL,        -- bybit / okx / binance / hyperliquid
    market_type   TEXT           NOT NULL,        -- perp / spot
    symbol        TEXT           NOT NULL,        -- BTCUSDT
    side          TEXT           NOT NULL CHECK (side IN ('bid', 'ask')),
    price_bucket  NUMERIC(14,2)  NOT NULL,        -- floor(px/25)*25，价格桶下沿 USD
    usd           NUMERIC(24,2)  NOT NULL,        -- 桶内累计挂单 USD = Σ(px*qty)，静态存量
    levels_raw    INTEGER        NOT NULL DEFAULT 0,  -- 原始 L2 档位数（口径标注用）
    fetched_at    TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    PRIMARY KEY (snapshot_ts, exchange, market_type, symbol, side, price_bucket)
);
CREATE INDEX IF NOT EXISTS idx_depth_wall_sym_ts
    ON biz.depth_wall_bucket (symbol, snapshot_ts DESC);

COMMENT ON TABLE biz.depth_wall_bucket IS
  'BTC 单点盘口深度墙：各免费公开交易所 L2 挂单按 $25 价格桶聚合的 USD 存量。'
  '⚠️ 挂单观测，可撤单，非确定支撑/阻力；与成交额（流量）不同量纲；禁止与 CoinGlass 4h 标定表混算。';

-- 2. 每批每所采集元信息（覆盖率/价差/失败降级的单一真相）
CREATE TABLE IF NOT EXISTS biz.depth_source_snapshot (
    snapshot_ts   TIMESTAMPTZ    NOT NULL,
    exchange      TEXT           NOT NULL,
    market_type   TEXT           NOT NULL,
    symbol        TEXT           NOT NULL,
    levels        INTEGER,                        -- 实际返回档位数（可能因交易所上限静默截断）
    best_bid      NUMERIC(18,6),
    best_ask      NUMERIC(18,6),
    spread_bps    NUMERIC(12,4),                  -- (best_ask-best_bid)/mid*10000
    latency_ms    INTEGER,
    ok            BOOLEAN        NOT NULL DEFAULT FALSE,
    error         TEXT,                           -- 失败原因；单所失败不整轮中断
    fetched_at    TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    PRIMARY KEY (snapshot_ts, exchange, market_type, symbol)
);
CREATE INDEX IF NOT EXISTS idx_depth_source_ts ON biz.depth_source_snapshot (snapshot_ts DESC);

COMMENT ON TABLE biz.depth_source_snapshot IS
  '每批每所盘口采集元信息：档位/价差/延迟/成功或失败原因。'
  '展示覆盖率=ok源数/计划源数；缺所时按所降级标注，不补 0、不伪造深度。';

-- 3. OKX 已发生强平明细（事后观测轨；与未平仓仓位推算严格分离）
CREATE TABLE IF NOT EXISTS biz.depth_liq_filled (
    inst_family   TEXT           NOT NULL,        -- BTC-USDT
    event_ms      BIGINT         NOT NULL,        -- OKX 强平时间（ms）
    bk_px         NUMERIC(18,6)  NOT NULL,        -- 强平价（事后）
    pos_side      TEXT           NOT NULL,        -- long / short
    side          TEXT,                           -- buy / sell
    sz            NUMERIC(24,8)  NOT NULL,        -- 强平数量（合约张数）
    usd           NUMERIC(24,2),                  -- sz * bk_px（USD 名义，近似）
    bk_loss       NUMERIC(24,2),
    batch_ts      TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    fetched_at    TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    PRIMARY KEY (inst_family, event_ms, pos_side, sz, bk_px)
);
CREATE INDEX IF NOT EXISTS idx_depth_liq_filled_ts ON biz.depth_liq_filled (inst_family, event_ms DESC);

COMMENT ON TABLE biz.depth_liq_filled IS
  'OKX 公开已成交强平明细（/api/v5/public/liquidation-orders，事后观测）。'
  '⚠️ 不是未平仓推算清算簇，展示须标注「已发生强平 · 事后观测」，严禁与 Hyperliquid 仓位推算合并。';

-- 4. Hyperliquid 大户仓位清算价（仓位推算轨，账户级等效）
CREATE TABLE IF NOT EXISTS biz.hl_liquidation_position (
    snapshot_ts        TIMESTAMPTZ   NOT NULL,
    address            TEXT          NOT NULL,     -- Hyperliquid 地址（公开排行榜 TopN）
    coin               TEXT          NOT NULL,     -- BTC
    szi                NUMERIC(24,8) NOT NULL,     -- 仓位方向/规模（正多负空）
    entry_px           NUMERIC(20,8),
    liquidation_px     NUMERIC(20,8),              -- 官方 liquidationPx；NULL 严禁补 0
    position_value_usd NUMERIC(24,2),
    leverage_type      TEXT,                       -- cross / isolated
    leverage_value     NUMERIC(8,2),
    account_value_usd  NUMERIC(24,2),
    oi_usd             NUMERIC(24,2),              -- 该币种全所 OI 名义（覆盖率分母）
    fetched_at         TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (snapshot_ts, address, coin)
);
CREATE INDEX IF NOT EXISTS idx_hl_liq_pos_coin_ts ON biz.hl_liquidation_position (coin, snapshot_ts DESC);

COMMENT ON TABLE biz.hl_liquidation_position IS
  'Hyperliquid 公开大户地址池 clearinghouseState 仓位快照（含官方 liquidationPx）。'
  '⚠️ cross 仓位清算价为账户级组合清算等效价，非独立单币触发价；仅覆盖 TopN 大户地址，非全网。'
  '⚠️ liquidation_px IS NULL 表示无可用清算价，严禁补 0。';

-- 5. 墙位 / 清算簇触及后价格反应（后验，刀 4）
CREATE TABLE IF NOT EXISTS biz.depth_level_outcome (
    level_id        BIGSERIAL     PRIMARY KEY,
    symbol          TEXT          NOT NULL,        -- BTCUSDT
    track           TEXT          NOT NULL CHECK (track IN ('depth_wall', 'hl_position', 'okx_filled')),
    exchange        TEXT          NOT NULL,
    side            TEXT          NOT NULL,        -- bid / ask / long_liq / short_liq
    level_price     NUMERIC(18,6) NOT NULL,        -- 墙位/簇价位
    observe_ts      TIMESTAMPTZ   NOT NULL,        -- 观测开始（快照批次时间）
    base_px         NUMERIC(18,6),                 -- observe_ts 时基准价
    cluster_usd     NUMERIC(24,2),                 -- 该价位挂单 USD 或清算名义 USD
    first_touch_ts  TIMESTAMPTZ,                   -- 首次触及时间（K 线 high/low 判定）
    ret_1h          NUMERIC(12,6),
    ret_4h          NUMERIC(12,6),
    ret_24h         NUMERIC(12,6),
    max_gain_24h    NUMERIC(12,6),
    max_drawdown_24h NUMERIC(12,6),
    outcome_state   TEXT          NOT NULL DEFAULT 'pending',  -- pending / resolved / no_data
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    UNIQUE (symbol, track, exchange, side, level_price, observe_ts)
);
CREATE INDEX IF NOT EXISTS idx_depth_outcome_state_ts ON biz.depth_level_outcome (outcome_state, observe_ts);

COMMENT ON TABLE biz.depth_level_outcome IS
  '盘口墙位/清算簇触及后价格反应后验表（复用 biz.asset_klines，零新增外部请求）。'
  '⚠️ 必须带 now 到期闸门：仅窗口已走完的历史观测才结算，禁止把「base 到最新」冒充 24h 收益。';
