# 更新日志（Changelog）

> 公开变更记录，按日追加，**修正项只追加、不删改历史**。
> **状态口径机制（P2R-R1）**：正文不写死任何会随部署过期的静态部署状态词；
> 每条部署状态以 `/changelog` 页首实时读取 `/api/version` 的 `commit` 与 `deployed_at` 为准，
> 已部署条目在标题中标注实际部署 commit 与时间，未部署条目由页首「部署对账」动态披露。
> 站内页：`/changelog`；本文件与站内页同源。

## 2026-12-29 · CCKLINE-DEPTH-R 新鲜度 / 统一陈旧 / OKX 量级补刀（部署状态见页首实时对账）

- **[修正] 采集器容器内模块路径（① 新鲜度）**：两个 `collect_depth_*.py` 调度入口不再假定 `/app/workbench`，改为探测存在 `depth/__init__.py` 的 workbench 根（容器 bind-mount `/app`，本地 `05_代码与脚本/workbench`）；`Dockerfile` 补 `COPY workbench/depth /app/depth`；`collector.py` 的 `WORKSPACE_ROOT` 兼容容器浅目录。
  - 以前：`ModuleNotFoundError: No module named 'depth'` 让 5min 调度每轮 `exit code 1`，快照停滞在部署前 46–51 分钟。
- **[修正] 数据时间与加载时间分离（①）**：`/api/depth/overview` 新增 `data_as_of`（三轨最新数据时间），页面状态栏与三张 PNG 水印均显示数据时间并单列页面加载时间。
- **[修正] 三轨统一陈旧判定与真实文案（②）**：后端统一 `STALE_MAX_AGE_MIN = 45`，每轨返回 `age_min` / `stale_threshold_min`；`P2.metricBadgeHtml` 分钟级徽章显示「超过 45 分钟陈旧（数据年龄 N 分钟）」，不再对所有 stale 套用「超过 48h 陈旧」。
- **[修正] OKX 合约张数单位换算与存量校正（③）**：OKX `BTC-USDT-SWAP` 的 `sz` 单位为张（`ctVal=0.01 BTC`，`ctMult=1`），`parse_depth` 与 OKX 已发生强平明细统一乘 `0.01` 换算 BTC/USD；`fix_126` 一次性幂等校正历史 `depth_wall_bucket` / `depth_liq_filled` 名义（÷100）；新增分所实际覆盖带宽 `band_pct`，图内/图例/表格标注「各所档位上限与带宽不同，非同口径全深度对比」。
  - 以前：OKX 400 档被放大 100 倍成 $1.09B，占总量 $1.23B 绝大部分，而 Bybit/Binance 仅 $58M/$68M。
- **[修正] 小瑕**：PNG 水印增加数据时间；K 线图注补数据来源所；墙图中间价与买/卖挂单标签垂直分离，消除左上文字重叠。

## 2026-12-29 · CCKLINE-DEPTH-20261229 盘口深度 + 清算双轨（部署状态见页首实时对账）

- **[新增] 刀 0 生产出口只读探针闸门**：`/api/depth/probe` 受 `OPS_API_TOKEN` fail-closed 保护，在容器内实测 Bybit / OKX / Binance / Hyperliquid 公开盘口与清算端点可达性、档位、限频头和出口 IP；Hyperliquid 排行榜采用流式前缀解析 TopN（约 200KB / 2s，避免全量 40.5MB / 30s 下载），单所 403/429 重试后按覆盖率降级，不中断整轮。
- **[新增] 刀 1 免费公开轮询采集与存储**：`fix_125` 新增 5 张表（盘口 $25 桶 / 每所元信息 / OKX 已发生强平 / HL 仓位清算价 / 触及后验）；`collect_depth_snapshot.py` 挂 5min（盘口 + OKX 强平）与 30min（HL Top200 仓位）调度，全免费公开 REST、无 key、无代理、无 WS；HL 排行榜重复地址去重 + UPSERT 幂等。
- **[新增] 刀 2 后端只读接口**：`/api/depth/overview` 单一聚合接口 30s TTL，三轨均带 `MetricBadge` 四要素（来源 / 时间 / 覆盖率 / 口径）与陈旧标记；按所降级不补 0；列出 48h 1h K 线供墙位叠加，零实时交易所请求。
- **[新增] 刀 3 独立页 `/depth` 三图**：盘口深度墙（分所堆叠）、清算价位簇双轨并列（左：HL 仓位推算账户级组合清算等效价；右：OKX 已发生强平事后观测）、K 线叠加墙位（仅 ±6% 内等效价，红涨绿跌）；沿用 `P2` 浅色水印出图与 R4 板块看门狗/失败态，首页导航新增「盘口深度 ↗」，不拖首屏。
- **[新增] 刀 4 后验结算**：`collect_depth_outcome.py` 每 4h 从快照提取墙位/清算簇观测点，复用 `biz.asset_klines` 5m 判触及与 1h/4h/24h 价格反应；now 到期闸门保证未到期列留 NULL，缺 K 线标 `no_data` 不补 0；独立表不污染 `biz.catalyst_outcome`。
- **口径护栏**：三轨分开展示，全部标注「挂单观测（可撤单）/ 仓位推算（账户级组合清算等效价，仅 HL 大户池）/ 已发生强平（事后观测）」，严禁写成确定支撑、阻力或必到价；与 CoinGlass 付费 4h 标定表严禁混算。

## 2026-12-29 · CCKLINE-P2R2 小补刀（部署状态见页首实时对账）

- **[修正] 催化剂决策台卡片关联代币类别徽章（S1/R2）**：信号卡与事件卡统一复用 `P2.renderRelatedAssets`，每张卡上的关联代币均显示与 B2 闸门同源的中文类别徽章（原生加密 / 稳定币 / 代币化股票 / TradFi 衍生品 / 非加密标的），非原生加密进独立隔离区；移除裸英文 `资产类别：xxx`。
  - 以前：`symbolsHtml` 只渲染代码，且后端分组事件卡只给 `symbols` 字符串数组，无逐标的 `asset_class`，`/catalyst` 全文无中文类别徽章。
  - 影响范围：`catalyst/routes.py`、`catalyst/direction_guard.py`、`templates/catalyst.html`。
- **[修正] 同事件收敛资产键子集兼容（S2/R6）**：不同来源对同一新闻漏连主资产/少连关联标的时（一方资产 token 严格子集于另一方），允许跨桶进入强指纹比对（提案号 / 一致交易参数 / 归一化标题签名）；已合并组与同文新来源再次收敛时累积既有 `merged_sources` / `merged_card_count` / `merged_catalyst_ids`，不再来源数倒退。
  - 以前：Metis 资产模型事件火星财经来源缺主资产 METIS，`symbols` 6 vs 8 导致 `_asset_key` 不等，被第一句分桶检查直接拦截，3 源已合并卡与第 4 源双卡并存。
  - 影响范围：`catalyst/direction_guard.py`。

## 2026-12-29 · CCKLINE-P2R 独立验收残留补刀（部署状态见页首实时对账）

- **[修正] 更新日志状态措辞机制（R1）**：正文不再写死会随部署过期的静态部署状态词；`/changelog` 页首实时读取 `/api/version` 的 `commit` 与 `deployed_at` 做部署对账，已部署条目标题标注实际 commit 与时间。
  - 以前：P2 条目在部署后仍停留在「等待部署」措辞，与 `/api/version=f8de51d` 矛盾。
  - 影响范围：`CHANGELOG.md`、`changelog_view.py`、`app.py`。
- **[修正] 关联代币类别徽章全站点（R2）**：首页「最新催化剂事件」、大盘事件日历、催化剂决策台统一经 `P2.renderRelatedAssets` 渲染，所有关联代币带类别徽章，非原生加密进隔离区，与 B2 闸门同源 `ASSET_CLASS_SQL`。
  - 以前：`related_assets[].asset_class` 已有，前端只显示代码，SPCX 等代币化股票看似加密代币。
  - 影响范围：`static/p2_common.js`、`static/workbench.js`、`templates/catalyst.html`。
- **[修正] 链上异动榜类别隔离（R3）**：`/api/onchain-alert/ranking` 与 `/api/onchain-alert/token` 补 `asset_class`，榜单/流水/出图行统一标注非原生加密类别，与每日变化榜同口径。
  - 以前：SOXLx/MUx 等代币化股票与加密资产在净流入榜混排，无类别标识。
  - 影响范围：`onchain_alert.py`、`templates/onchain_alert.html`。
- **[修正] 板块超时失败态与 NaN 清零（R4/R5）**：所有「加载中…」占位纳入板块看门狗，超时给失败态（含最后成功时间）+ 重试并披露首屏加载策略；子分覆盖度与分数缺测显示「无数据」，不再输出 `NaN%` / `N/A`。
  - 以前：证伪面板/催化剂概览未滚动触发时永不发请求、永不超时；覆盖度字段缺测时直接 `toFixed` 得 `NaN%`。
  - 影响范围：`static/p2_common.js`、`static/workbench.js`。
- **[修正] 同事件收敛标题归一化（R6）**：指纹补跨语言/大小写/标点归一化与共享专名簇，剔除 `ERC-20` 等通用代币标准号误当提案编号；收敛注来源数回退 `source` 字段。
  - 以前：中英/大小写变体双卡并存，且「来源 0 个」因字段名别名不一致而误报。
  - 影响范围：`catalyst/direction_guard.py`。
- **[修正] 附带小项**：PNG 筛选行不再暴露原始 `/api/...` URL，改可读中文筛选标签；AI 解读句内编号引用上页面展示 `[#R#]` 对照表与免责声明。
  - 影响范围：`static/p2_common.js`、`ai_ref_guard.py`、`overview_brief.py`、`static/workbench.js`、`templates/catalyst.html`、`templates/onchain_alert.html`。

## 2026-12-29 · CCKLINE-P2 收敛与传播层（已部署 `f8de51d` · 2026-12-29 11:10:47 CST / 03:10:47 UTC）

> **提交链对账**：`76490ec`（P1R 代码）→ `ed89525`（P1R 报告）→ `03dd28b`（P2 刀 1~4 代码）→ `e1e2172`（P2 报告补充）→ `f8de51d`（补提交 `_ops_private.html`，修复线上首页 TemplateNotFound 500）。
> 线上 `/api/version` 的 `commit=f8de51d` 是 main 最新 tip，已完整包含 `03dd28b` 与 `e1e2172`；「自报 03dd28b/e1e2172」指代码与报告提交，「部署 commit f8de51d」指 update.sh 拉取的最终 HEAD，两者是同一条提交链的祖先与末端，非版本冲突。
> 过去正文的部署状态是提交时刻的静态快照，未随部署回写 → 本次改为由 `/changelog` 页首实时对账，避免再犯。

- **[新增] 首屏一句话概况（C1）**：复用早报落库出口 `biz.daily_brief_snapshot.payload.M0_tldr`，新建轻量 `/api/overview-brief`；顶部访客向展示一句话观测结论 + 6 个带来源/更新时间/覆盖率/口径的关键数字 + 72h 解锁与 24h 信号摘要。
  - 以前：首页直达资产库，无访客向结论；早报结论仅存在于 Python 侧与每日快照表，无 HTTP 出口；`/api/catalyst/overview` 实测约 15s，无法支撑首屏 5s。
  - 影响范围：首页首屏；`overview_brief.py`、`app.py`、`workbench.js`、`p2_common.js`。
- **[修正] 数字标注规范组件化（B3）**：全部对外数字经 `metric_badge()` / `P2.metricBadgeHtml()` 输出；缺测留空或「无数据」不写 0；>48h 子源自动降级。补齐催化剂多口径换算表、顶部 A/B/C 与卡面 tier 映射、观察池 C 卡误标「可动作」、`[object Object]` 关联维度原文、AIOZ 解锁源覆盖说明、KOL 今日信号与列表行数差额口径。
  - 以前：同一指标多口径无换算说明，字面 `[object Object]` 可由 `esc(String(obj))` 外泄，C 卡带「可动作」标签。
  - 影响范围：催化剂决策台、事件日历、每日变化榜、KOL 页、解锁追踪、首屏概况。
- **[修正] 决策层同事件收敛（B1）**：收敛键从 `catalyst_id` 扩为 `(asset_key, event_fingerprint, 72h)`，指纹依次为提案编号（通用正则）、完全一致交易参数三元组、归一化标题签名、≥2 稀有专名实体；同事件无论方向一致与否均收敛单卡，方向分歧在卡内披露。
  - 以前：IIP-729（3 个 catalyst_id × 11 资产）、XTZ Vienna 双源等参数完全相同的卡片仍并存。
  - 影响范围：`catalyst/direction_guard.py`、所有 `/api/catalyst/*` 守卫池路径。
- **[修正] 非决策层类别标注与隔离（B2）**：事件日历关联代币按 `asset_class` 显示类别徽章，非加密标的进隔离区；每日变化榜与连板榜按同一 `ASSET_CLASS_SQL` 闸门隔离代币化股票/TradFi 衍生品。
  - 以前：SPCX/SPY/COIN/PQC 统一标「关联代币」；AAOI/CRCL/GOOGL/NVDA 仅在 tooltip 说明却与加密资产混排。
  - 影响范围：`templates/catalyst.html`、`static/workbench.js`、`static/p2_common.js`。
- **[新增] 骨架屏 / 超时失败态 / 重试（B4）**：全局 fetch guard 记录最后成功时间并注入板块级失败态与重试入口，板块进入加载即显示骨架；概况接口 20s 缓存、决策台 60s 缓存。
  - 以前：催化剂概览/证伪面板滚动到附近才加载，长时间「加载中」且无最后成功时间。
  - 影响范围：首页、`/catalyst`、`p2_common.js`。
- **[新增] 出图传播与展示快照（C2）**：催化剂决策台、解锁日历、链上异动三处支持固定浅色带水印 PNG（可选内容块、含数据时间与口径注脚）与「复制此刻链接」。新增展示表 `biz.display_snapshot`（`fix_124`，**仅存展示字段，不参与数据管道**），保留上限 **90 天**，写入时清理过期行；链接过期返回 410 + 明确失效提示，**不静默显示当前数值**。
  - 以前：无 PNG 导出管线与可回看链接，URL 无时间参数。
  - 影响范围：`display_snapshot.py`、`app.py`、`p2_common.js` 及三处页面。
- **[新增] 公开更新日志与 AI 解读护栏（C3/C4）**：`/changelog` 与 `CHANGELOG.md` 同源；程序产出 `[#R1]..[#R6]` 填数表，AI 只引用编号，引用失效或自报未绑定数字自动标注并丢弃；页面固定「AI 可能看错，不是买卖建议」。
  - 以前：无公开变更记录；AI 评语无编号引用契约与失效标注。
  - 影响范围：`ai_ref_guard.py`、`overview_brief.py`、`p2_common.js`、首页概况区。
- **[挂起] A1 / A2**：`chain_holder_snapshot_base` 最近 done 仍停 2026-12-27 07:58:45 UTC（未关闭）；`catalyst_outcome_collect` 管道在跑但按 `created_at ASC` 排队积压 22,725 条、open 已结算 0（未关闭）。本单不改数据管道，仅持续补证据。

## 2026-12-28 · CCKLINE-P1R 独立验收补刀（已部署 `ed89525`）

- **[修正] 运维残留面（B1）**：`/api/exchange-wallets/{pending,verify,stats}` 与 `/api/scheduler/feed` 补 `@ops_auth_required`；私有侧栏受 `.ops-unlocked` 门控；403 全局静默不弹 toast。
  - 以前：未登录可滚动查看调度实时日志与 62 条地址验证队列及验证按钮，导航弹 403 错误 toast。
  - 影响范围：首页私有区、4 个运维端点。Muse 独立复验已通过。
- **[修正] 标注与方向闸门（B4）**：闸门改为结构化类别全排（`catalyst/asset_class.py`，不做符号名单）；稳定币清空全部交易参数；方向↔入场/止损/目标一致性校验；同事件方向冲突收敛单卡；null 标题 API/展示双层拦截；事件计数同源。
  - 以前：可动作池混入 C 级卡与代币化股票，USDC 仍给锚定价参数，POL 利好但目标价 -73.1%，同事件利好利空并存，事件日历 5 条标题为 `null`。
  - 影响范围：`catalyst/routes.py`、`direction_guard.py`、`macro_market.py`。Muse 判定「部分通过」，P2 线 B 继续收敛。
- **[修正] 解锁同源（B6）**：`list_watchlist` 默认读取 `biz.v_unlock_event_canonical`（全站近期解锁），手工追踪退化为过滤；条目带代币全名+金额+来源；AEON 同日冲突收敛 canonical 单值 `12.7517%`。
  - 以前：解锁追踪默认空、需逐币手工添加，与事件日历/高危不同源、无全名。
  - 影响范围：`db_stats.py`、`/api/watchlist`、首页解锁追踪。Muse 判定「部分通过」，P2 线 B3 补齐源覆盖说明。
- **[新增] 部署版本标识**：`/api/version` 暴露 commit、部署时间与静态指纹，`update.sh` 写 `APP_COMMIT`/`APP_DEPLOYED_AT`。
  - 以前：无法区分「已合入 main」与「容器已重建生效」。
  - 影响范围：部署对账与三通道验收。Muse 独立复验已通过。

## 2026-12-28 · CCKLINE-P1/P2 与存量清理（已部署）

- **[修正] 5 个运维端点 fail-closed 鉴权**：`OPS_API_TOKEN` + `X-Ops-Token`；未配置 token 时公网一律 403。以前运维端点公网裸奔。
- **[修正] MVRV 量纲（B2）**：`db_stats.py` 从 `cap_mrkt_cur / sply_cur` 改为 `cap_mvrv_cur`。以前 MVRV 显示为价格量纲。
- **[修正] 分位视图口径（fix_122）**：逐指标非 NULL `percent_rank`。以前外层 `WHERE cap_mvrv_cur IS NOT NULL` 误删其他指标样本（XRP 90.3 vs 91.4）。
- **[修正] 解锁 canonical 视图（fix_123）**：同日同量多源重复收敛为单值（AEON 12.75 vs 13.23）。以前多源重复导致跨页数值冲突。
- **[修正] 代理资产与幽灵信号**：代币化股票/TradFi 代理资产降 C；KOL 无标的幽灵信号清方向并排除列表/统计；`outcome` 加 14d 到期闸门清 189 行伪造收益。
- **[修正] 窄视口溢出**：390px 从 400px 收敛到 390px，零横向溢出。以前 `.oa-main` 单行 flex + `.oa-kol flex-shrink:0` 撑破视口。
- **[清理] D1~D5 存量（用户授权 A 方案）**：服务端备份 12 张表（含 8 张级联子表备份）后，D3 删 222、D4 删 86、D5 清 802 direction，D1/D2 单事务级联删主表 3,682 + 子表 50,819 = 54,501 行；逐表 `before-after==backup_rows` 全匹配。12 张备份表保留周期待用户拍板，本轮不删。

## 2026-12-26 · CCKLINE-P0 四刀（已部署）

- **[修正] HTTPS 与 TLS**：`Caddyfile` 补 `cckline.online, www.cckline.online` 自动 HTTPS 与 http→https；删除 `_exchange_announce.py` Bybit `verify=False`。以前 HTTPS `ERR_SSL_PROTOCOL_ERROR`、Bybit 绕过证书校验。
- **[新增] `/portfolio-risk` 页面**：补路由与模板、依赖。以前 404。
- **[修正] 信号入列前过滤**：新增 `signal_filter_guard.py` 与 `/api/signal-filter-log`，过滤过期、稳定币、AI 评语冲突。以前脏信号直接入列。
- **[修正] 链上标签覆盖率可信口径**：`onchain_alert.py` 输出 `labeled_usd/total_usd/coverage_pct/untrustworthy`。以前只看命中表导致停更误报。
