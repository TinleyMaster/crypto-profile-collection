# 复验报告：CCKLINE-P1/P2 刀 G+H（主资产兜底、同名代理资产守卫、新鲜度口径）

- 时间：2026-12-28 11:40 CST
- 基线 commit：`62d426d`（刀 F，已推 main）
- 本轮 commit：见文末（刀 G+H）
- 验收原则：线上只读实测 + 本地同 DB 端到端 + 注入测试；严格区分「已修已推 / 未部署」与「未修复」

---

## 一、结论先行（线上部署状态，实测非自报）

| 通道 | 实测结果 | 状态 |
|---|---|---|
| 线上静态资源 | `workbench.js?v=c1a18159`、`workbench.css?v=a778c456` | 🔴 刀 E / 刀 F / 刀 G+H 代码**均未部署**（线上仍是审计当天旧版） |
| DB 视图 DDL | `/api/cm/activity` XRP `adr_pct=94.79`（与长表 `91.36→94.79` 一致）、`/api/cm/mvrv` XRP `pct_full=13.03` | ✅ `fix_122` / `fix_123` **已在线上库生效**（无需部署） |
| 线上 `/api/catalysts` | `dedup_removed=0`、cid 46888 `related_assets=[]`、`n_assets=0` | 🔴 刀 E 去重与刀 G 主资产兜底尚未上线 |
| 线上 `/api/catalyst/performance` | `gap_events=8152`、`latest_base_time=2026-12-14` | 🔴 刀 F 缺口横幅未上线（但数据本身已在 API） |
| 线上 MVRV / 运维端点 | BTC `0.9966` / ETH `0.8303`；5 个运维端点全 403 | ✅ 刀 1/刀 2 已生效 |

> **部署卡点未变**：需在 `/opt/crypto-research` 执行 `git pull && bash update.sh`；`OPS_API_TOKEN` 未配置时公网运维区保持 403 fail-closed。

---

## 二、刀 G：两个「错误标注」的根因与修复

### G1 — 「2027-01-20 解锁 1218 万枚」无代币名 / 事件流关联标的 0 个

**Root cause（DB 实证）**：
- `biz.asset_catalyst` cid `46888`：`title='2027-01-20 解锁 1218 万枚'`，`source_code='research_manual'`，**`asset_id=2293`（AIOZ）**；
- 但 `biz.catalyst_impact` 中该 cid **无任何行**；
- `/api/catalysts` 的 `related_assets` 与 `n_assets` 只查 `catalyst_impact` ⇒ 主资产字段被完全忽略 ⇒ 前端只显示裸标题、无代币标签；
- 全表同类事件 **247 条**（近 365 天 242 条）有 `asset_id` 无 `impact` 行。

**修复**：`app.py` 主查询带出 `ac.asset_id AS primary_asset_id`，在 `assets_by_cat` 构建后对「无 impact 关联且有主资产」的事件从 `core.asset` 补 `canonical_symbol`，标 `asset_source='primary_asset'`，响应前移除内部字段。

**实证**：本地同 DB `/api/catalysts?limit=50` → cid 46888 `related_assets=[{symbol:'AIOZ', asset_id:2293, asset_source:'primary_asset'}]`，前端既有 `assetTags` 直接渲染 `AIOZ` 标签，无需改前端。

### G2 — META / SPCX / MSTR 用小额代币价给 A 级交易参数

**Root cause（DB 实证）**：不是价格计算错误，而是**同名股票主题代币被公司新闻误连**。`core.asset` 中 META/SPCX/MSTR 各有 6~27 个同名资产；实际被链接并出 A 级信号的全是与新闻主体无关的主题/衍生代币：

| 信号 ID | 资产 | 入场价 | 关联新闻 | 判定 |
|---|---|---|---|---|
| 83886582 | `SPACEX4200` (meme) | 0.0000406 | SpaceX 星舰第 16 次试飞 | ❌ 公司新闻 ≠ 同名 meme |
| 81137730 | `Metadium` | 0.0058634 | LG 电子与 Meta 合作开发芯片 | ❌ Meta ≠ Metadium |
| 81460646 / 84648244 | `MSTR2100` (meme) | 0.0129 / 0.0130 | Strategy 增持 500 BTC / BTC 反弹 | ❌ 公司持仓 ≠ 同名 meme |

**修复**：`catalyst/direction_guard.py` 新增 `is_equity_news_proxy_asset()` 与 `guard_signal()` 守卫：
- 识别 `_EQUITY_PROXY_NAME_RE`（tokenized stock / derivatives / Robinhood / Backpack Securities / Securitize / Dinari / SPACEX4200 / MSTR2100 / Metadium）；
- 若标题不含该代币自身链上事件词（`_ONCHAIN_SELF_EVENT_RE`：代币/链上/空投/解锁/上线/token/mint/airdrop/unlock/listing…），则 `tier` 封顶 `C`、清空 `entry_price/stop_loss/take_profit/rr_ratio`，并写 `proxy_stock_guard=true`、`tier_raw`、`tier_guard_reason`、`price_guard_reason` 可审计。

**实证（本地同 DB `/api/catalyst/signals?limit=200&tier=A`）**：32 条 A 级中 **4 条**被降级 C 且参数全清空；拉 `limit=300` 共 11 条守卫命中，全部为公司新闻误连同名代理资产，**零误伤**（代币自身空投/解锁事件不被拦）。

---

## 三、刀 H：大盘「新鲜度混排」

**Root cause**：`/api/market/overview` 正常返回带服务端 `fetched_at`（Unix 秒），但前端 `loadMarketOverview()` 用 `new Date().toLocaleTimeString()` 显示**浏览器拉取时刻**并标为「更新于」，因此出现「大盘标更新于 17:05、AI 文案却是 16:xx」。另顶部「文档深度发现」同样把刷新时刻标为「更新于」。

**修复**：`static/workbench.js` 改用 `data.fetched_at` 渲染「数据截至 MM-DD HH:MM」，warming 占位（`fetched_at=0`）显示「数据生成中」，stale 态追加「后台更新中…（N 分钟前数据）」；文档深度发现改标「刷新于」。静态版本 bump 至 `js?v=c1a18164`、`css?v=a778c459`。

---

## 四、三通道验收

| 通道 | 结果 |
|---|---|
| 源码 | `direction_guard.py`、`app.py`、`static/workbench.js`、`templates/index.html`、`test_consistency_p1_20261228.py`；`node --check` 通过 |
| 注入测试 | `test_consistency_p1_20261228.py` **33/33**、`test_catalyst_quality_p1_20261228.py` **34/34**、`test_ops_guard_p1_20261228.py` **19/19**（合计 **86/86**） |
| 线上 runtime | DB 视图 `fix_122`/`fix_123` 生效已确认；刀 G/H 需部署后复核 `v=c1a18164`、cid 46888 的 `AIOZ` 标签、A 级代理信号归零 |

---

## 五、Pending（本轮未擅动）

1. **部署**：`62d426d` + 刀 G+H 一次部署后统一收口；`OPS_API_TOKEN` 待拍板（配强 token 或永久关闭公网运维区）。
2. **存量脏数据物理 DELETE**：2,462 条 `null` 标题、90 条 BRCA/DEX 错连、87 组多源解锁重复、跨媒体转载重复行——展示层已止血，物理删除需明确授权。
3. **KOL 黄金/Bitdeer 标 BTC、Lido 标 ETH**：DB 实证 Bitdeer 确实产出 BTC、Lido 事件涉 ETH 生态，属标签粒度争议非硬错。
4. **窄/宽视口真机截图复核**：无浏览器渲染通道，静态 CSS 检查不能替代真机，保持未验证。
