# CCKLINE-DEPTH-20261229 · 盘口深度 + 清算双轨复验报告

> 复验时间：2026-12-29 15:11 CST
> 口径：**「已修待部署」≠「已部署」**；线上 `/api/version` 在提交前为 `ab583fc`（P2R2），本次未远程部署。
> 部署由女王本地 `update.sh`，Muse 独立验收；本单不接交易、不买数据、不换服务器、不动第四刀。

## 0. 结论总览

| 刀 | 内容 | 本地状态 | 线上状态 |
|---|---|---|---|
| 刀 0 | 生产出口只读探针闸门 | ✅ 已落地，本机出口 `50.7.158.234` 实测 7/7 通 | ⏳ **已修待部署**，生产容器 IP 待部署后实测 |
| 刀 1 | 免费公开采集 + 5 张新表 + 3 条调度 | ✅ 迁移已应用，全量采集实跑通过 | ⏳ **已修待部署**，调度待容器生效 |
| 刀 2 | `/api/depth/overview` + `/api/depth/probe` | ✅ 200 / fail-closed 403·403·200 | ⏳ **已修待部署** |
| 刀 3 | `/depth` 独立页三图 + 水印 + R4 看门狗 | ✅ 200，Node 真跑三图绘制与水印 | ⏳ **已修待部署** |
| 刀 4 | 后验 `depth_level_outcome` + now 到期闸门 | ✅ 143 观测点 pending，到期闸门注入通过 | ⏳ **已修待部署** |

**三通道验收**：
1. **commit / diff**：仅白名单提交本单新增与修改文件（见 §5），不夹带并发进程改动。
2. **线上 runtime**：提交前 `/api/version = ab583fc`；本单上线后的 runtime 与生产 IP 探针**未验收**，须部署后由 Muse 核对。
3. **注入测试**：新增 `test_depth_20261229.py` **30/30 PASS**；既有 9 套回归 **全部 exit=0**（43+31+30+28+32+31+27 + 2 套计数脚本，无失败项）。

## 1. 刀 0 · 生产 IP 探针闸门

- 交付：`depth/probe.py` + `app.py` `/api/depth/probe`（`@ops_auth_required`，不写库、不执行任务）。
- 本机出口 `50.7.158.234` 实测：Bybit 1000 档 / OKX 400 档 / Binance 1000 档 / Hyperliquid 20 档 / OKX 强平 100 条 / HL `metaAndAssetCtxs` / HL 排行榜流式均 200；判定 `ok: 盘口覆盖 4 所`。
- 生产服务器可达性**间接旁证**：`sys.task` 显示 `exchange_announcements`（OKX/Bybit/Bitget）、`chase_risk` 与 `binance_lsr_daily`（Binance）近 1h 均 `done`；Hyperliquid 无既有任务旁证 ⇒ **不臆断生产 IP 对 HL 可达**，部署后须在运维区输 `OPS_API_TOKEN` 调 `/api/depth/probe` 实测，不通即按 `depth_exchanges_ok` 自动换所/降所数并标注覆盖。
- 关键成本修复：HL 全量排行榜实测 **40.5MB / 30s**，改流式前缀解析 TopN（**196KB / 2.4s**），读够即断连。

## 2. 刀 1 · 免费公开采集与存储

| 表 / 脚本 | 内容 | 实测 |
|---|---|---|
| `fix_125_depth_liquidation.sql` | 5 张新表：`depth_wall_bucket`、`depth_source_snapshot`、`depth_liq_filled`、`hl_liquidation_position`、`depth_level_outcome` | 幂等执行成功 |
| `collect_depth_snapshot.py`（5min `--probe-gate --no-hl`） | 4 所盘口按 $25 桶 / ±2% 聚合 + OKX 已成交强平明细 | 4/4 所 OK，OKX 强平 100 条 |
| `collect_depth_snapshot.py`（30min `--hl-only --top-n 200`） | HL 排行榜 Top200 流式地址池 + `clearinghouseState` 官方 `liquidationPx` + `metaAndAssetCtxs` OI 分母 | 200/200 地址、74 个 BTC 仓位、64 个可解析清算价、**名义覆盖 27.18% of HL BTC OI ($2.57B)** |
| `collect_depth_outcome.py`（4h） | 墙位/清算簇触及后价格反应结算 | 143 观测点（64 墙位 + 67 HL 簇 + 12 OKX 簇），全部 `pending`（未到期不结算） |

**采集纪律**：全免费公开 REST、无 key、无代理、无 WS；串行 + 请求间隔 + 退避重试；单所失败只写 `depth_source_snapshot(ok=false,error)` 不中断；7 天 / 30 天 / 90 天分级保留；不触碰 `biz.orderbook_depth_history` 等 CoinGlass 付费 4h 标定表。

## 3. 刀 2 / 刀 3 · 接口与三图

- `/api/depth/overview`：30s TTL 单聚合接口，三轨 `MetricBadge` 四要素齐全（来源 / 更新 / 覆盖率 / 口径 / stale），`stale` 阈值分别 15min / 60min / 30min，缺测不写 0；`?refresh=1` 绕过缓存。
- `/depth` 独立页（首页导航「盘口深度 ↗」）：**不进入首屏并行加载**；三张 Canvas 图 + 分所覆盖表 + 出图按钮；统一浅色底 `#f8fafc`、边框、`cckline.online · UTC` 角标与口径注脚；口径卡直接调 `P2.renderPng` / `P2.downloadPng`。
- 三轨口径（写死在后端 `disclaimer`、前端护栏、图内注脚）：
  - 深度墙：**挂单观测**（可撤单，非确定支撑/阻力）；
  - HL 簇：**仓位推算 · 账户级组合清算等效价**（仅 HL 公开大户池，非全网、非单币独立触发价；±15% 窗口外 43 个等效价另计不绘制）；
  - OKX 簇：**已发生强平 · 事后观测**（不是未平仓推算清算簇）。
- K 线叠加图只叠加中间价 ±6% 内的高名义墙位与 HL 等效价，红涨绿跌，避免远端 cross 等效价压扁 K 线。
- R4 失败态：`SECTION_WATCH` 与 `SECTION_MAP` 新增 `/api/depth/overview`（20s 看门狗 + 最后成功时间 + 重试），`P2` 缓存版本 `p2d1 → p2d2`。

## 4. 本轮类级缺陷与修复（真实暴露，非自报）

| # | 暴露方式 | 根因 | 修复 |
|---|---|---|---|
| 1 | 探针首次跑 HL 排行榜 `JSONDecodeError` | 全量 40.5MB / 30s，读上限截断 | 流式前缀 TopN，196KB / 2.4s 断连 |
| 2 | 全量采集主键冲突 `hl_liquidation_position_pkey` | 排行榜同一 `ethAddress` 重复出现 | 按地址去重（保留首次排名）+ UPSERT 幂等 |
| 3 | 后验脚本 `psycopg.InterfaceError: cursor is closed` | `Conn.execute` 用 `with cursor()` 提前关闭却返回 cursor | 重构 `Conn`：写返回 rowcount，读统一 `fetchone/fetchall` |
| 4 | Node 真跑三图 `HL等效` 未绘制 | 远端 cross 等效价超出 K 线 y 范围被裁 | ±6% 过滤 + 图内注明完整 ±15% 见簇图 |
| 5 | Node 真跑 `loadDepthOverview(true).then` 报 undefined | 函数末尾缺 `return fetch(...)` | 补 return，调用方可等待 |
| 6 | 跨地域 DB 接口 15.68s | ~12 条 SQL × 0.3~0.5s RTT | 合并最新时间戳为 1 条、每所桶统计改内存聚合，降至 6 条 SQL（容器内同机房预期更快） |

## 5. 改动文件与交接

- 新增：`depth/{__init__,probe,collector,routes,outcome}.py`、`static/depth_module.js`、`templates/depth.html`、`scripts/migrations/fix_125_depth_liquidation.sql`、`scripts/bin/collect_depth_snapshot.py`、`scripts/bin/collect_depth_outcome.py`、`test_depth_20261229.py`、本报告。
- 修改：`app.py`（蓝图 + `/depth` + `/api/depth/probe`）、`scheduler.py`（3 条任务）、`static/p2_common.js`（SECTION_MAP + SECTION_WATCH）、`templates/{index,catalyst,onchain_alert}.html`（导航 + `p2d2`）、`CHANGELOG.md`。
- **挂起照旧**：A1 `chain_holder_snapshot_base`、A2 积压与 open 结算 0、链上标签覆盖率、12 张 `cleanup_backup_20261228_*` 备份表；第四刀不动。
- **部署与验收**：女王本地跑 `update.sh` → 核对 `/api/version` 与 main 一致 → 在运维区用 `OPS_API_TOKEN` 调 `GET /api/depth/probe` 留存生产出口 IP 与覆盖判定 → 访问 `/depth` 核对三图、MetricBadge 与水印 → 交 Muse 独立验收。后验需等观测点 24h 窗口走完才会出现 `resolved`（当前全 `pending` 属正确行为）。
