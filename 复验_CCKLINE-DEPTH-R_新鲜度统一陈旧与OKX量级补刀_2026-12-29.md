# 复验报告 · CCKLINE-DEPTH-R-20261229（新鲜度 / 统一陈旧 / OKX 量级补刀）

> 状态：**已修待部署**。代码已提交 main，线上 `/api/version` 实测仍为 `aa5cf65`（2026-12-29 07:17:52Z 部署），未执行任何远程部署；部署由女王本地 `update.sh`，交 Muse 独立复验。
> 例外：`fix_126_okx_contract_unit.sql` 已对 prod 存量口径做一次性幂等校正（UPDATE，不删行），属 ③ 的数据闭环，不等同于代码部署。

---

## 0. 结论先行

| 项 | 结论 | 根因一句话 |
|---|---|---|
| ① 采集新鲜度 | 🔴→✅ 已修待部署 | 两个调度入口把容器内 workbench 根拼成 `/app/workbench`，而 bind-mount 实际为 `/app` ⇒ 每轮 `ModuleNotFoundError: No module named 'depth'` / `exit code 1`；页面「更新时间」用的是加载时间 |
| ② 陈旧判定 | 🔴→✅ 已修待部署 | `P2.metricBadgeHtml` 对所有 `stale` 写死「超过 48h 陈旧」，后端三轨却是 15/60/30 分钟三套阈值 ⇒ 46min 谎报 48h 且 HL 未标 |
| ③ OKX 量级 | 🔴→✅ 已修待部署 + 存量已校正 | OKX `BTC-USDT-SWAP` 的 `sz` 单位是**合约张数**（`ctVal=0.01 BTC`），按 BTC 直接 `px*sz` 放大 **100 倍** |
| 小瑕 ×3 | ✅ 已修待部署 | 水印改数据时间、K 线图补来源所、墙图标签垂直分离 |

---

## 1. ① 采集新鲜度：物证级 root cause

### 证据（prod 只读核验，2026-12-29 07:23 UTC）
- `sys.task`：`depth_liquidation_snapshot` 于 `07:20:00Z` 调度触发，`07:20:01Z` **failed / `exit code 1`**；`sys.task_log` 原文：
  ```
  [TASK] CMD: /usr/local/bin/python -u /app/scripts/bin/collect_depth_snapshot.py --probe-gate --no-hl
  File "/app/scripts/bin/collect_depth_snapshot.py", line 17, in <module>
      from depth.collector import main
  ModuleNotFoundError: No module named 'depth'
  ```
- DB 快照停在 06:34 UTC（盘口 / HL）、06:29 UTC（OKX 强平）——即 `aa5cf65` 部署前最后一次成功采集；验收时刻 15:20 CST = 07:20 UTC，已旧 46–51 分钟。
- 路径错配机制：`docker-compose.yml` 将 `./05_代码与脚本/workbench` 挂到 `/app`，故容器内 workbench 根就是 `/app`；入口脚本 `_BIN=/app/scripts/bin`，`_BIN.parent.parent / "workbench"` 却得到不存在的 `/app/workbench`。本地 `_BIN.parent.parent = 05_代码与脚本`，再拼 `/workbench` 恰好正确——**本地烟测通过掩盖了容器路径缺陷**。
- 同日 `collect_depth_outcome.py` 继承同一写法，4h 后验任务亦会同样 `ModuleNotFoundError`。
- `collector.py` 另有 `WORKSPACE_ROOT = Path(__file__).resolve().parents[3]`：容器 `/app/depth/collector.py` 仅两级父目录，硬取 `parents[3]` 会 IndexError（仅 `_db_url` 兜底路径触发，容器已注入 `DATABASE_URL` 故未暴露）。

### 修复
1. `scripts/bin/collect_depth_snapshot.py`、`scripts/bin/collect_depth_outcome.py`：按候选列表（`_BIN.parent.parent / "workbench"`、`_BIN.parent.parent`、`/app`）探测存在 `depth/__init__.py` 的根目录，本地与容器双形态均命中。
2. `Dockerfile`：补 `COPY 05_代码与脚本/workbench/depth /app/depth`（镜像与 bind-mount 一致）。
3. `depth/collector.py`：`WORKSPACE_ROOT` 改为按 `05_代码与脚本/scripts` 标记向上查找，不再硬取 `parents[3]`。
4. `depth/routes.py` + `static/depth_module.js`：新增 `data_as_of`（三轨最新数据时间），页面状态栏与三张 PNG 水印显示数据时间并单列「页面加载」时间；不再用加载时间冒充更新时间。

### 验收
- 模拟容器 `/app` 目录树注入：两个 bin 入口均定位到根而非 `/workbench`，`import depth.collector` 成功。
- 本地真实 5min 烟测 `--probe-gate --no-hl`：4 所盘口 4/4、OKX 强平 100 条、`ok=true`，新快照 `07:29:00Z`，接口 `data_as_of=07:29:00Z` ≠ `generated_at=07:31:54Z`。
- ⚠️ 容器内真实频率仍须部署后观察 ≥2 个 5min 周期与 1 个 30min HL 周期才能收口；本轮未远程部署，不改「已修待部署」状态。

---

## 2. ② 陈旧判定：统一口径

### 证据
- `static/p2_common.js` 第 64 行 `const STALE_HOURS = 48;`，第 226 行对所有 `m.stale===true` 一律渲染 `⚠ 超过 48h 陈旧`。
- `depth/routes.py` 原三轨阈值 `15.0 / 60.0 / 30.0` 分钟彼此不同：46min 的盘口（>15）标陈旧却显示「超过 48h」，同龄 HL（46<60）不标，OKX（>30）标陈旧仍显示「超过 48h」——**判定与文案双重不一致**。

### 修复
- 后端统一 `STALE_MAX_AGE_MIN = 45.0`（5min 盘口/OKX 强平约 9×周期；30min HL 仓位约 1.5×周期，容忍慢频抖动同时在 46min 同龄点上一致判陈旧）；`_metric()` 统一计算 `age_min` 并附带 `stale_threshold_min`，三轨共用一条判定公式。
- 前端 `P2.metricBadgeHtml`：当 metric 带 `stale_threshold_min` 时渲染 `⚠ 超过 45 分钟陈旧（数据年龄 N 分钟）`；其它页面无该字段时沿用 48h 回退，不破坏既有语义。
- 注入 46min 同龄三轨快照验证：三轨 `stale` 全 `True`，徽章文案含真实分钟阈值与年龄，无「48h」。

---

## 3. ③ OKX 量级口径：合约张数 ×100

### 证据
- 线上验收快照分所挂单：OKX `400 档 $1.09B`，Bybit `$68M`、Binance `$58M`、HL `$12M`；OKX 首档 `sz=1045.65`，而 Bybit 首档 `6.379 BTC`、Binance `5.09 BTC`。
- 查 OKX 官方公开规格 `GET /api/v5/public/instruments?instType=SWAP&instId=BTC-USDT-SWAP`：
  ```json
  {"ctType": "linear", "ctVal": "0.01", "ctValCcy": "BTC", "ctMult": "1", "lotSz": "0.01"}
  ```
  ⇒ `sz` 单位为**合约张数**，1 张 = 0.01 BTC；`parse_depth` 与 `collect_okx_filled` 把张数当 BTC 乘 `px`，名义 USD 放大 **100 倍**。
- 另一层口径差异：各所档位上限与实际覆盖带宽不等（实测 OKX 400 档仅 ±0.144%、Bybit 1000 档 ±0.47%、Binance 1000 档 ±0.298%、HL 20 档 ±0.042%），即使单位修对，各所总量也**不是同口径全深度横向对比**。

### 修复
- `depth/collector.py`：新增 `OKX_CT_VAL_BTC = 0.01`，`parse_depth` 对 OKX bids/asks 乘系数换算 BTC；`collect_okx_filled` 名义 `usd = px * sz * 0.01`。
- `scripts/migrations/fix_126_okx_contract_unit.sql`：一次性幂等校正历史 `biz.depth_wall_bucket`（`exchange='okx'`）与 `biz.depth_liq_filled` 的 `usd` ÷100，并由 `biz.depth_okx_unit_fix_log` 标记防重复执行；已对 prod 应用，实测：
  - 校正前 OKX `$1,091,324,388` / 总量 `$1.23B`；校正后 OKX `$10,913,244` / Bybit `$68,291,218` / Binance `$58,594,368` / HL `$12,133,508`（全部同量级）；
  - `biz.depth_liq_filled` 100 笔名义由 `$22.39M` → `$223,854`。
- `depth/routes.py`：新增分所 `band_pct`，在 `coverage` / `caliber` 明示档位带宽差异与 OKX 换算。
- `static/depth_module.js`：墙图注脚增加各所实际带宽与「OKX 已按 0.01BTC/张换算」，图例与分所表增加「实际带宽」列及非同口径对比警示。

---

## 4. 顺带小瑕

| 小瑕 | 修复 |
|---|---|
| PNG 水印加数据时间 | `frame()` 水印改为 `cckline.online · 数据 {data_as_of} · 导出 {stamp()}`，三图一致；口径卡 PNG 副标题同步 |
| K 线图注数据来源所 | footnote 增补 `来源：{d.wall.coverage} / Hyperliquid 仓位等效价` |
| 墙图左上文字重叠 | `frame()` 绘图区 `y0` 由 72 抬至 92；中间价标签 `y0-30`、买/卖标签 `y0-8` 垂直分离；注脚改两行 10px 防截断 |

---

## 5. 三通道验收

| 通道 | 结果 |
|---|---|
| 代码 / diff | 改动白名单：`Dockerfile`、`scripts/bin/collect_depth_snapshot.py`、`scripts/bin/collect_depth_outcome.py`、`scripts/migrations/fix_126_okx_contract_unit.sql`、`workbench/depth/{collector,routes}.py`、`workbench/static/{p2_common,depth_module}.js`、`workbench/templates/*.html`（版本号）、`workbench/CHANGELOG.md`、`workbench/test_depth_r_20261229.py`、本报告 |
| 线上 runtime | 基线 `/api/version=aa5cf65`；prod `sys.task_log` 与 DB 快照已取证；`fix_126` 已在 prod 应用并复核量级；**代码仍待本地 `update.sh` 部署** |
| 注入测试 | `test_depth_r_20261229.py` **23/23 PASS**（容器路径解析、OKX 换算、三轨统一陈旧、P2 分钟级徽章、Node 真跑三图水印/来源/标签坐标）；既有 10 套回归结果见下节 |

### 全量回归（11 套，2026-12-29 15:45 CST）
- ✅ `test_depth_20261229.py` 30/30、`test_depth_r_20261229.py` 23/23；`p1r` 43/43、`p2_knife2` 30/30、`p2_knife3` 28/28、`p2_knife4` 32/32、`p2r` 31/31、`p2r2` 27/27、`catalyst_quality_p1` / `consistency_p1` 全通过。
- ⚠️ `test_p2_knife1_20261229.py` **30/31**：唯一失败项 `首次请求耗时 8.71~9.07s（本地断言 <8s，线上同内网预期 <5s）`，对应 `/api/overview-brief` 冷请求；连续两次复现。本单未改动 `overview_brief.py` / 首屏接口，属本机连 prod DB 跨地域 RTT 下的耗时抖动或近期 DB 负载波动，**不报全绿**，请 Muse 在同内网部署后复测该耗时是否回落。
- 语法校验：`node --check` 两份 JS、`py_compile` 四份 Python 均通过。

---

## 6. 部署后 Muse 独立复验清单（女王本地 `update.sh` 后执行）

1. `/api/version` 应为本次 main commit（不再是 `aa5cf65`）。
2. 等待 ≥2 个 5min 周期与 1 个 30min HL 周期，查 `sys.task` 中 `depth_liquidation_snapshot` / `hl_position_liquidation` 为 `done`，`sys.task_log` 无 `No module named 'depth'`。
3. DB：三张快照表 `MAX(snapshot_ts)` 与当前 UTC 时间差应在设计频率内（盘口/OKX ≤10min，HL ≤35min）。
4. `GET /api/depth/overview`：返回 `data_as_of`（数据时间）≠ `generated_at`（生成时间）；三轨 `age_min` 与 `stale_threshold_min=45` 一致；`wall.sources[].band_pct` 非空；OKX 挂单量级约 $10M 而非 $1B。
5. `/depth` 页面：状态栏显示数据时间，三图水印含数据时间，墙图注脚含带宽差异与 OKX 换算，K 线图注含来源所，左上文字无重叠；陈旧徽章文案为「超过 45 分钟陈旧（数据年龄 N 分钟）」，不再出现「超过 48h 陈旧」。

---

## 7. 挂起与边界

- 挂起照旧：A1 / A2 / 链上标签覆盖 / 12 张备份表，第四刀未动。
- 未做：远程部署、接交易、买数据/代理/新服务器、WebSocket；全免费公开 REST 轮询约束不变。
