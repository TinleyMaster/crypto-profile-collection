# 加密货币投研资料采集系统 (Crypto Profile Collection)

一套**加密货币投研资料采集与沉淀系统**，采用 **Python 数据处理引擎 + Flask Web 工作台 + 定时调度器（scheduler.py）** 的架构。

核心思路：把"从多数据源抓取币种/协议资料，找到官网/白皮书/文档，再将文档变成可沉淀资产"这件事，拆成**层层可维护的流水线**，并在末端提供**投研分析工具箱**（代币经济学、解锁时间表、链上数据等）。

## 公开更新日志

按日记录新增 / 改进 / 修正（含「以前错在哪、影响范围」），修正项只追加、不删改历史：
- 站内页：`https://cckline.online/changelog`
- 单一真相文件：[`05_代码与脚本/workbench/CHANGELOG.md`](05_代码与脚本/workbench/CHANGELOG.md)

---

## 技术架构

```
┌───────────────────────────────────────────────────────────────────┐
│  biz    业务消费层  doc_source_entry / doc_asset / research_url   │
│                    coin_basic / asset_sector                      │
│                    asset_tokenomics / asset_token_unlocks         │
│                    onchain_holder_snapshot / onchain_transfer_log │
│                    onchain_exchange_wallet                        │
│                    asset_social_heat / asset_market_daily         │
│                    asset_raises / asset_hacks                     │
│                    asset_derivatives / daily_recommendation       │
│                    asset_contract_security / asset_liquidity      │
│                    asset_insider_clusters                         │
│                    asset_holder_qualitative                       │
│                    asset_risk_labels / asset_lifecycle            │
│                    asset_catalyst / catalyst_impact               │
│                    cm_asset_onchain_daily / obm_btc_daily         │
│                    doc_source_notebooklm / research_notebook      │
│                    research_thesis / research_message             │
│                    unlock_watchlist / opportunity_watchlist       │
│                    dl_protocol_checked                            │
│                    kol_profile / kol_post / kol_signal            │
├───────────────────────────────────────────────────────────────────┤
│  core   统一实体层  asset / asset_source_map                       │
│                    asset_contract_map                             │
├───────────────────────────────────────────────────────────────────┤
│  src_*  来源解析层  src_cmc / src_cg / src_dl / dexscreener       │
│                    src_binance                                    │
├───────────────────────────────────────────────────────────────────┤
│  raw    原始响应层  api_response                                  │
├───────────────────────────────────────────────────────────────────┤
│  sys    系统元数据  ingest_run / source_platform / task_run       │
└───────────────────────────────────────────────────────────────────┘
```

**主要数据源：**

| 数据源 | 用途 | 接口 |
|--------|------|------|
| CoinMarketCap | 币种信息 + URLs（官网/文档/GitHub/Twitter/Telegram/Reddit/Facebook） | CMC API |
| CoinGecko | 币种列表 + coin_info（links 提取文档入口） | CoinGecko API |
| DeFiLlama | 协议列表 + TVL（url/twitter 提取官网链接）+ 协议详情（audit_links 审计 / raises 融资轮次 / 评级页）+ /hacks 异常事件 | DL API |
| DexScreener | 无文档入口资产的兜底补充（官网/社交链接） | DexScreener API |
| Binance Web3 | 无文档入口资产的兜底补充 + 每日投研推荐 | Binance Web3 API |
| Ethplorer | 链上持仓快照（Top 持有者、持仓集中度） | Ethplorer API |
| Tokenomist / tokenomics.com | 代币解锁时间表 + 代币经济学四板块（overview / unlocks / revenue / valuation） | 网页爬取（Playwright 无头浏览器） |
| Binance / OKX / Bybit / Bitget / Gate 永续合约公开接口 | 衍生品资金面（资金费率 / OI / 成交，本地多交易所求和） | 匿名 REST API |
| Binance Square（币安广场） | KOL 交易信号监控（实时喊单识别 + 邮件提醒） | Playwright 无头浏览器 + bapi 接口 |
| CoinMetrics Community API | BTC/ETH 多币链上指标（交易所净流/余额/活跃地址/HashRate/ROI/手续费），免费档 | REST API（日频） |
| Open Bitcoin Metrics (OBM) | 23 项 BTC 链上指标（liveliness/dormancy/CDD/hashrate/age-band），GitHub CSV | GitHub raw CSV |
| RugCheck | Solana 合约安全扫描 + Insider 网络聚类检测（mint 权限/流动性锁定/内幕关联钱包） | 公开 REST API（/report） |
| DexScreener + GeckoTerminal | DEX 流动性扫描（双源聚合）：流动池数量 / 总流动性 USD / Top 池占比 | 公开 REST API |
| Binance News / Binance Square News | 催化剂事件摄入（币安公告 + 广场新闻），因子化标记市场影响 | Playwright + bapi 接口 |

---

## 文档处理流水线

```
Phase A: 资产核心构建
  CMC/CG/DL 数据源 → 跨源匹配 → core.asset（统一实体）
  去重（按合约地址）、coin_basic 基础数据
  搜索回退自动入库：core.asset 搜不到时从 src_cmc 自动补录
            │
            ▼
Phase B1: 文档入口发现              ← 已完成
  CMC/CG/DL 三大数据源提取官网/文档链接
  双源补充（DexScreener + Binance Web3）兜底无文档入口资产
  biz.doc_source_entry ~220,000+ 条
            │
            ▼
Phase B2: 深度文档发现              ← 进行中
  从官网和文档页 HTML 中进一步抓取嵌入的 PDF/白皮书链接
  并发 8 worker，优先处理 official_website → docs
  聚合类域名阻断（30+ 域名，防止跨资产污染）
  SPA 检测：识别 JS 渲染页面，标记 needs_browser=TRUE
  单资产重新爬取：B2→B3→B2 循环最多 6 轮，覆盖 about/team/roadmap 等子页面
            │
            ▼
Phase B3: 无头浏览器爬取            ← 进行中
  用 Playwright 渲染 JS 页面，提取 B2 静态爬取无法处理的 SPA 网站链接
  4 并发浏览器窗口，8 秒超时，HEAD 预检跳过非 HTML 内容
  SPA 回溯扫描：重检历史已爬取页面，识别遗漏的 SPA 页面
  写入的链接回流到 B2 继续深度爬取，形成闭环
            │
            ▼
Phase B4: AI 噪声清理               ← 进行中
  多层防御：源头阻断 → 规则直删 → AI 按资产分组判断
  密度触发 + 项目标识匹配：同一域名下 >5 条链接时触发拦截
  审计报告白名单保留：AI 提示词携带资产上下文，避免误删本项目审计
  关联 >50 资产的非审计域名 → AI 误判纠正机制
  单资产域名 >100 链接且占比 >90% → 重置 re-evaluate
            │
            ▼
Phase C: 投研分析提取              ← 进行中
  代币经济学提取（tokenomics.com 四板块优先，未命中弹网址框 → URL/AI 测算）
  代币解锁测算（tokenomics.com 四板块 + 未命中弹网址框 → URL/AI 测算）
  链上数据分析（区块浏览器 HTML 解析持仓集中度 + 大额转账告警）
  社交热度（单币按需：社区规模 + 实时舆情 + 趋势新闻 + 市场热度）
            │
            ▼
Phase D: 一键投研（NotebookLM 风格） ← 进行中
  单代币对应一个笔记本，自动收集全部已采资料快照 + 21 类完整性清单
  缺失项一键补齐：按缺失类型映射动作串行执行（deep/spa/第三方/AI 分类等）
  AI 问答（RAG）：严格依据资料库回答，强制 [编号] 标注来源
  对话与资料快照持久化（biz.research_notebook / biz.research_message）
```

---

## 第三方专项数据源（Phase B2 third_party 扩展）

在深度文档发现之外，针对「审计 / 第三方评级 / 融资 / 链上异常」四类投研资料，从 DefiLlama 协议详情与 `/hacks` 接口结构化补入：

| 脚本 | 数据 | 落库 |
|------|------|------|
| `phase_b2_third_party.py` | DefiLlama `audit_links`（审计报告链接）+ 协议页（第三方评级） | `biz.doc_source_entry`（content_topics=audit / third_party_rating） |
| `phase_b2_third_party_raises.py` | DefiLlama `raises` 字段（TGE / 融资轮次） | `biz.asset_raises`（结构化表） |
| `phase_b2_third_party_hacks.py` | DefiLlama `/hacks` 全量异常事件 | `biz.asset_hacks`（结构化表） |

- 审计/评级是「URL 维度」，落 `doc_source_entry`；融资/异常是「结构化维度」（无稳定可映射 URL），落独立表。
- raises/hacks 均按 `defillamaId` → `src_dl.protocol_list` → `core.asset_source_map` 映射到资产；无法映射的直接跳过。
- raises 用 `biz.dl_protocol_checked` 标记断点续跑；hacks 全量一次性拉取。

---

## 文档链接统一分类体系

对 `biz.doc_source_entry` / `biz.doc_asset` / `biz.research_url` 的全部链接，统一做「**来源类型 + 内容主题**」两个正交维度的分类，取代早期分散在 `infer_entry_type` / `infer_doc_type` / `_classify_url` 三处不一致的规则。

**统一 taxonomy（单一数据源，`mapping/taxonomy.py`）**
- `SOURCE_TYPES` 来源类型：`official_website` / `docs` / `docs_portal` / `whitepaper_page` / `github` / `medium` / `announcement` / `twitter` / `telegram` / `reddit` / `facebook` / `other`
- `CONTENT_TOPICS` 内容主题（20 类多标签）：`whitepaper` / `docs` / `audit` / `deck` / `tokenomics` / `research` / `announcement` / `roadmap` / `tge_ido` / `lp_liquidity` / `treasury_multisig` / `team_vc` / `dao_governance` / `bug_bounty` / `exchange_listing` / `competitor` / `major_event` / `third_party_rating` / `onchain_abnormal` / `other`
- `CONTENT_TOPIC_KEYWORDS`：每个主题的关键词规则（多词 `-`/`_` 归一化为空格后匹配）
- `DOMAIN_SOURCE_TYPES`：域名 → 来源类型（github.com→github、x.com→twitter 等）

**两层分类**
1. **L1 规则（免费、确定性）**：`mapping/classify_link.py` 的 `classify_link()`，按优先级「域名规则 → CMC `url_key` 元数据 → 标签/URL 关键词 → 兜底」判定，输出 `method` + `confidence`：
   - `domain` 0.98 / `url_key` 0.9 / `keyword` 0.6 / `default` 0.3（主题 `["other"]`）
2. **L2 AI 内容分类**：`llm_client.batch_classify_content_topics()` + `backfill_ai_classify_links.py`，对 L1 低置信度项（`default`/0.3）抓页面正文（HTML 去标签 / PDF 用 PyPDF2），喂 LLM 输出对齐 20 类 taxonomy 的多标签 + `confidence` + `reason`，回写 `classify_method='ai_content'`（正文明确 0.8~0.95，仅凭 URL 0.5~0.7）。

**落库字段**：每条链接最终带 `content_topics TEXT[]` + `classify_method TEXT` + `classify_confidence REAL`，供一键投研的 21 类缺失清单精确判定。

**新链接分类的两阶段流程**

B2 深度爬取发现的新链接不是一步到位精确分类，而是「规则初分 → AI 精分」递进：

1. **阶段 0：B2 即时分类（规则，秒级）**
   - B2 每抓到一个新链接，立刻调用 `classify_link()` 按域名 / URL 关键词规则初分，写入 `content_topics` + `classify_method` + `classify_confidence`。
   - 域名精确匹配（0.98）/ CMC url_key 元数据（0.9）/ URL 关键词命中（0.6）/ 兜底 `other`（0.3）。
   - **局限**：很多文档页 URL 路径是语义化的（如 `/getting-started`、`/core-concepts`），不含特征关键词，会被暂标为 `other`（置信度 0.3）。

2. **阶段 1：规则回填（`backfill_classify_links.py`）**
   - 对存量 `content_topics IS NULL` 的记录，用统一分类器补充分类（利用 CMC url_key 元数据等 B2 时拿不到的信息）。
   - 纯规则、免费、速度快。

3. **阶段 2：AI 内容分类（`backfill_ai_classify_links.py`，调度器每日 10:00 跑）**
   - 对阶段 0/1 低置信度项（`classify_method='default'`，即 `content_topics=['other']`），抓页面正文（HTML 去标签 / PDF 抽文本），喂 LLM 做多标签分类。
   - 回写 `classify_method='ai_content'` + 置信度 + 分类理由。
   - 抓不到正文的 SPA 页面 → 标 `ai_failed` + `needs_browser=TRUE`，交 B3 无头浏览器重抓后再分类。

**结论**：新爬取的链接刚入库时分类可能不准（尤其是 docs 类很多暂标 `other`），过一天 AI 分类跑完后质量会被修正到可用水平。

**回填脚本**
- `backfill_classify_links.py`：阶段1，规则 + 元数据（已全量跑通）
- `backfill_ai_classify_links.py`：阶段2，AI 内容分类（主键分页 + 并发抓正文 + LLM 批量分类 + 断点续跑）

---

## 分赛道体系（sector.py 单一数据源）

所有赛道相关的分类、评分、采集优先级、解锁预警规则统一收敛在 `crypto_research/mapping/sector.py`，各脚本禁止重复硬编码赛道规则。

**赛道枚举（12 类）**：`l1`（L1 公链）/ `l2`（L2 二层）/ `defi` / `meme` / `gamefi` / `rwa` / `ai` / `cex_token`（平台币）/ `derivatives` / `depin` / `infra` / `other`。

**主赛道判定**：`core.asset.primary_sector` 是统一主赛道字段，由 `refresh_asset_sectors.py` 从 CMC tags + category_hint 归一化写入（`CMC_TAG_SECTOR_MAP` / `CMC_CATEGORY_SECTOR_MAP` 只映射「明确赛道」标签，ecosystem 类不参与判定，避免误判）；取置信度最高者为 `primary_sector`，无明确赛道回退 `other`。

**分赛道评分权重**（`SECTOR_SCORE_WEIGHTS`）：市场五维（volume / change_24h / txns / buy_ratio / momentum）按赛道微调，`get_sector_weights()` 未知赛道回退 `DEFAULT_SCORE_WEIGHTS`。例如 Meme 重涨幅与买入占比、DeFi 重交易量与流动性。

**分赛道采集优先级**：`SECTOR_COLLECT_PRIORITY`（资产级，L2 95 / AI 90 最高、meme 45 最低）+ `SECTOR_TOPIC_PRIORITY`（主题级，对齐 `taxonomy.CONTENT_TOPICS`）。`select_target_assets.sql` 的 `sector_priority` CASE 映射必须与 `SECTOR_COLLECT_PRIORITY` 保持一致。

**分赛道资料展示**（`get_sector_visible_material_keys` / `topic_priority_rank`）：投研页「资料完整性」清单按赛道只展示该赛道关心的资料类型——基础资料（官网/白皮书/GitHub/合约/链上/社交）所有赛道展示；代币解锁数据除 Meme（无 vesting）外均展示；主题类资料按 `SECTOR_TOPIC_PRIORITY` 命中展示。

**分赛道解锁预警**（`SECTOR_UNLOCK_ALERT_DAYS`）：L2 / AI 提前 21 天预警（解锁密集/叙事敏感），多数赛道默认 14 天，Meme 无 vesting 不解锁预警、改监控大户转账（`phase_watchlist_monitor.py` 复用 `unlock_alert_sent_at` 字段去重）。

---

## Phase C：投研分析工具箱

针对单个资产的深度投研分析，从 Web 工作台的"投研分析"面板触发。

### 代币经济学提取

从 tokenomics.com 结构化数据或文档中提取代币经济学数据，写入 `biz.asset_tokenomics`。

**优先数据源：tokenomics.com 结构化平台**

命中后直接使用平台结构化数据入库，**跳过文档解析与 LLM**，并将四个子板块分别保存：

- **Overview**：TGE 日期、总供应量、分配表、投资者轮次、FAQ
- **Unlocks**：释放进度、下一次解锁、Cliff 解锁事件列表
- **Revenue**：协议收入 FAQ、收入报表（原文文本 + 表格）
- **Valuation**：FDV、P/E 等估值数据（原文文本 + 表格）

**提取流程（三层降级）：**
```
① tokenomics.com 优先：slug 推断 + 无头浏览器爬取四板块
   ├─ 命中 → 四板块分别入库（overview/unlocks/revenue/valuation），跳过 LLM
   └─ 未命中 ↓
② 前端弹网址输入框：用户提供 tokenomics / 白皮书网址
   ├─ 有网址 → Playwright 抓取该网址 → LLM 提取结构化字段
   └─ 无网址 ↓
③ AI 测算：收集全部文档链接 → LLM 筛选相关链接 → 抓取 → LLM 提取
```

**数据来源（AI 测算时）：**
1. **文档层**：tokenomics / whitepaper / docs 类型的文档
2. **网页层**：官网 deep_crawl 子页面
3. **API 层**：CMC 市场数据 + CoinGecko supply 数据（补充总/最大/流通供应）

**提取字段：** total_supply、max_supply、circulating_supply、buy/sell tax、contract_renounced、lp_locked、allocation（分配比例）、burn_info、emission_schedule、governance_info、utility_info 等。

**数据表：** `biz.asset_tokenomics`（按 asset_id 唯一，ON CONFLICT 更新）

### 代币解锁测算

从 [tokenomics.com](https://app.tokenomics.com/)（原 Tokenomist / TokenUnlocks）用 Playwright 无头浏览器爬取解锁时间表。

**为什么不用 API：** Tokenomist API 按次收费，单币投研场景用爬虫更经济。

**爬取内容（四板块）：**
- **Overview 页面**：TGE 日期、总供应、释放进度、市值、FDV、流通率、分配表、投资者轮次、FAQ
- **Unlock Events 页面**：Cliff 解锁事件列表（日期、解锁价值、释放比例、分配类别数、状态）
- **Revenue 页面**：协议收入 FAQ + 收入报表
- **Valuation 页面**：FDV、P/E 等估值数据

**查询流程（缓存优先 + 三层降级）：**
```
① 缓存优先：命中 biz.asset_token_unlocks 缓存则秒级返回
② tokenomics.com 爬取：slug 推断（CG ID → symbol/name → 搜索兜底）
   ├─ 命中 → 四板块分别入库
   └─ 未命中 ↓
③ 前端弹网址输入框：用户提供 tokenomics 网址
   ├─ 有网址 → 提取 slug 重爬 tokenomics.com，仍失败则回退 AI
   └─ 无网址 ↓
④ AI 测算：基于代币经济学数据 + 当前价格/市值/FDV 估算解锁时间表
   （价格/市值/FDV 缺失时直接报错，不调用 AI）
```

**数据表：** `biz.asset_token_unlocks`（按 asset_id 唯一）

**注意：**
- 自动关闭 CLI 广告弹窗（Dismiss / Escape）
- slug 推断优先使用 CoinGecko ID，兜底 symbol/name；搜索 API 被 Cloudflare 拦截时改用无头浏览器首页搜索
- 免费版只能看到 Cliff 大额解锁事件，逐日解锁数据需要 Pro
- AI 测算结果带 methodology（数据来源/关键假设/计算步骤/置信度）和 input_snapshot 供核验

### 解锁追踪列表（Watchlist）

手动将代币加入解锁追踪列表，后台定期监控价格跌幅与解锁到期，触发邮件提醒。

**功能：**
- **加入追踪**：记录加入时价格（entry_price），可设置目标解锁日期、解锁占比、做空计划备注
- **列表展示**：跌幅（相对 entry_price）、到期天数、临近（≤14 天）/逾期标记
- **后台监控**：`phase_watchlist_monitor.py` 定期检查，触发两类提醒：
  1. 解锁到期提醒：target_unlock_date 距今 ≤ `UNLOCK_ALERT_DAYS`（默认 14 天）且未提醒过
  2. 空头趋势提醒：最新价相对 entry_price 跌幅 ≤ `-TREND_DROP_PCT%`（默认 -15%）且未提醒过
- **邮件通知**：SMTP 配置（SMTP_HOST/PORT/USER/PASS/TO/FROM）

**数据表：** `biz.unlock_watchlist`（按 asset_id 唯一）

### 链上数据分析

分层策略——**告警常驻 + 快照每日 + 明细按需**：

| 层级 | 功能 | 触发方式 | 数据表 | 状态 |
|------|------|---------|--------|------|
| 快照层 | 持仓集中度 / Holder 数 | 每日单次全量 | `biz.onchain_holder_snapshot` | 运行中 |
| 告警层 | 多链大额转账监控 + 地址标签富化 | 后台自动循环 | `biz.onchain_transfer_log`（标签数组列）+ `biz.onchain_address_label` | 运行中 |
| 明细层 | 持仓 + 大额转账明细 | 投研按需查询 | `biz.onchain_holder_snapshot` / `onchain_transfer_log` | 可用 |

**多链支持（`phase_chain_transfer_monitor.py` 的 `SUPPORTED_CHAINS`，共 12 链）：** `eth` / `bsc` / `solana` / `polygon` / `arbitrum` / `base` / `optimism` / `avalanche` / `tron` / `ton` / `sui` / `aptos`。快照 / 持仓 / 转账客户端按链分流（RPC 公共节点覆盖 EVM 系，Solana/Tron/Aptos/Sui/Ton 各有专用客户端），详见「Web 工作台 → 项目结构」。

**地址标签体系（富化大额转账）：** `AddressLabelResolver`（单链内存缓存，主查 `biz.onchain_address_label`，兜底 `biz.onchain_exchange_wallet`）+ `LabelEnricher`（陌生地址→`ExplorerLabelFetcher` 抓取→写 `onchain_address_label`→回填 `onchain_transfer_log.from_labels/to_labels/from_label_names/to_label_names`）。标签富化仅在 `ENRICH_SUPPORTED_CHAINS={eth,base,polygon}` 开启；标签来源 `explorer_html`，类型白名单 `ALLOWED_LABEL_TYPES`。标签库由 `crawl_explorer_labels.py` / `import_explorer_label_csv.py` / `backfill_transfer_labels.py` 维护。

**持仓分布数据来源：** 优先使用区块浏览器 HTML 解析（BSCScan/Etherscan 等 BeautifulSoup 抓取），Base 链优先 Blockscout 免费 REST API；不依赖 Etherscan API（BSCScan 已无免费 API）。

### 社交热度

单币按需拉取，四维度加权综合评分（0-100），结果写入 `biz.asset_social_heat` 缓存。

| 维度 | 数据来源（免费公开 API） | 指标 |
|------|------------------------|------|
| 社区规模 | CoinGecko `/coins/{id}`（community_data） | Twitter 粉丝、Reddit 订阅、Telegram 成员、GitHub Stars |
| 实时舆情 | Reddit 搜索 JSON + Google News RSS + LLM 情绪分析 | 情绪正负、情绪分、看涨/看跌占比、热点主题 |
| 趋势新闻 | CoinGecko `/search/trending` + `/coins/{id}/status_updates` + Google News | 热搜位次、项目动态、相关新闻 |
| 市场热度 | CoinGecko `/coins/{id}`（market_data） | 24h 成交、涨跌幅、市值排名 |

**综合评分：** 社区规模 25% + 舆情情绪 30% + 趋势新闻 25% + 市场热度 20%，缺失维度自动剔除并重新归一化；输出 `confidence`（high/medium/low，按可用维度数）。

**容错：** 各维度独立 try/except，单源失败不阻断整体；无 CoinGecko 映射且各源均无数据时返回 `not_found`；CoinGecko demo key 限流(429)时自动重试并回退公共 API；Reddit 无鉴权接口常被 403 拦截，自动降级到 Google News；搜索词附带 `crypto` 关键词以消除通用符号歧义（如 APR=年利率）。LLM 情绪仅在拿到 Reddit/项目动态/新闻文本时调用。本期不含 X/Twitter 抓取（免费 API 已停用，爬取脆弱）。

**数据表：** `biz.asset_social_heat`（按 asset_id 唯一），含 `community_json` / `sentiment_json` / `trend_json` / `market_json` / `score_detail_json` / `methodology_json` / `input_snapshot_json`。

### 合约安全扫描

`phase_chain_contract_security.py` + `contract_security_client.py`：按链分流扫描合约安全风险，首期支持 **Solana（RugCheck）**，结果 UPSERT 到 `biz.asset_contract_security`（asset_id 唯一）。

**扫描内容：**
- Mint 权限 / 冻结权限 / 黑名单权限
- 流动性锁定状态（LP locked）
- Top 持有者集中度
- 合约是否已放弃（renounced）
- 综合风险评分（risk_score）+ 风险标签（risk_label: safe / warning / danger）

**数据表：** `biz.asset_contract_security`（asset_id + chain 复合主键）

### DEX 流动性扫描

`phase_chain_liquidity.py` + 双源客户端（`dexscreener_liquidity_client.py` + `geckoterminal_liquidity_client.py`）：聚合 DexScreener + GeckoTerminal 两个 DEX 搜索引擎，取最全面结果入库。

**采集指标：**
- `pool_count`：流动池数量
- `total_liquidity_usd`：总锁仓流动性（USD）
- `top_pool_share_pct`：Top 流动池占比（集中度风险）
- `top_pair_address` / `top_pair_dex`：主力交易池信息

**数据源降级：** GeckoTerminal 优先（免费且数据全），DexScreener 兜底；任一源有数据即入库。
**数据表：** `biz.asset_liquidity`（asset_id + chain 复合主键）

### Solana Insider 网络聚类

`phase_chain_insider_clusters.py` + `insider_cluster_client.py`：调用 RugCheck `/report` 接口，检测 Solana 代币的 **内幕关联钱包网络**——识别部署者、早期持有者、流动性提供者之间的关联聚类，判断是否为「关联高度集中的内部人控盘」。

**核心指标：**
- `graph_insiders_detected`：检测到的内幕钱包数
- `insider_network_count`：关联网络中的地址数
- `insider_dominance`：内幕地址持仓占比（集中度）
- `insider_account_ratio`：内幕地址数占总持有者比例
- `risk_label`：综合风险标签（low / medium / high）

**数据表：** `biz.asset_insider_clusters`（asset_id 唯一）

### Meme 专项分析

针对 Meme 赛道的专项投研工具链，基于多源链上+社交数据做纯规则判定（零 LLM、零 API 成本）。

> **规则引擎核心位置**：纯规则计算核心位于 `workbench/meme_risk.py`（`compute_meme_risk`）与 `workbench/meme_lifecycle.py`（`compute_lifecycle`），`scripts/bin/phase_meme_risk_labels.py` / `phase_meme_lifecycle.py` 是遍历资产 + UPSERT 入库的**包装器**（引擎核心在 workbench，入库在 bin，非独立实现）。

#### 五维风险标签（`phase_meme_risk_labels.py`）

**五轴评分模型**（每轴 0-100 分 + red/yellow/green/unknown 四档标签，加权合成总风险）：

| 轴 | 数据源 | 评分逻辑 |
|---|--------|---------|
| `contract` 合约安全 | `biz.asset_contract_security` | risk_score 直读 + 布尔红旗叠加（mint/冻结/黑名单权限） |
| `liquidity` 流动性 | `biz.asset_liquidity` | 总流动性 USD + 池数 + Top 池占比（流动性越低风险越高） |
| `holder` 筹码集中度 | `biz.onchain_holder_snapshot` / `asset_holder_qualitative` | 鲸鱼持仓变化率 + 持有者数变化（精确快照优先，无则定性兜底） |
| `lifecycle` 生命周期 | `biz.asset_lifecycle` | 上线年龄分桶（越早期风险越高） |
| `social` 社交热度 | `biz.kol_signal` + `biz.asset_github_repo` + DEX 热搜 | 死盘/零社交=高风险；高关注度=低分 |
| `dex_trending` DEX 热搜 | `biz.asset_social_heat.dex_trending_json`（GeckoTerminal + DexScreener 热搜，`phase_dex_trending_heat.py`，MEME-09） | DEX 热搜榜上有名=高关注信号，`dex_boost_score` 加权 |

**输出：** `biz.asset_risk_labels`——`axes_computed`（计算到的轴数）、`total_score`（加权总分）、`risk_label`（综合评级：block/high/medium/low/unknown）、`flags`（红旗列表）、`detail`（各轴明细 JSON）。

#### 四阶段生命周期（`phase_meme_lifecycle.py`）

**四阶段模型**（纯规则，阈值外置在 `market_rules.yaml`）：

- `launch` 首发期：上线 ≤7 天，成交量低，流动性薄
- `bloom` 爆发期：成交量放大，持有者快速增长，社交媒体热议
- `diverge` 分化期：成交量回落，鲸鱼开始出货，价格剧烈震荡
- `decay` 衰退期：流动性萎缩，持有者持续流失，社区死寂
- `unknown`：数据不足无法判定

**输入：** 流动性 + 持仓快照 + KOL 信号 + GitHub 活跃度 + 衍生品信号（任一有数据即触发计算）。
**数据表：** `biz.asset_lifecycle`（asset_id 唯一）

#### 定性持仓活跃度（`phase_meme_holder_qualitative.py`）

针对「有转账日志但无精确持仓快照」的长尾小币，从 `biz.onchain_transfer_log` 聚合出定性的筹码活跃度指标，作为风险/生命周期计算的兜底数据源：

- `active_addresses_24h / 7d`：活跃地址数
- `transfer_count_24h / 7d`：转账笔数
- `whale_transfer_count_24h / 7d`：大额转账笔数
- `exchange_inflow_usd_24h / 7d`：交易所净流入 USD

**数据表：** `biz.asset_holder_qualitative`（asset_id + chain 复合主键）

### 竞品结构化对比

`get_sector_competitors()` + `GET /api/research/<asset_id>/competitors`：按 `primary_sector` 找同赛道币，聚合关键指标横向对比（目标币置顶）。

**对比维度：** 基础（市值 / FDV / 价格）、代币经济学（总供应 / 流通量 / 未流通占比 / 买卖税）、链上（Top10 集中度 / 持有者数）、社交（热度分 / X 粉丝）、解锁（未来 30 天解锁 %）、融资（轮数 / 总额）。市值/FDV/价格从 `biz.asset_token_unlocks.input_snapshot_json` 降级取，无数据则为空。

### 情绪 × 价格 × 链上 背离检测

`get_divergence_signals()` + `GET /api/research/<asset_id>/divergence`：基于社交热度分 + 价格涨跌幅 + 链上持仓/转账变化率，识别两类经典背离（各条件满足 ≥3 条才触发）：

- **顶部背离（看空）**：情绪高涨（>65）+ 价格滞涨（24h<5% 或 7d<10%）+ 链上资金流出（鲸鱼 7d 减持 >3% 或 24h 大额转入交易所 >市值 0.1%）→ 散户 FOMO 而聪明钱出货。
- **底部背离（看多）**：情绪低迷（<35）+ 价格抗跌（24h>-5% 或 7d>-10%）+ 链上资金流入（鲸鱼 7d 增持 >3% 或持有者 7d 增长 >5%）→ 散户绝望而聪明钱吸筹。

输出信号列表 + 各维度原始指标 + 数据可用性；`severity` 按命中条件数分 high/medium。

### 衍生品 / 资金面数据（多交易所聚合）

`get_asset_derivatives()` + `derivatives_client.py` + `GET /api/research/<asset_id>/derivatives`：匿名调用 Binance / OKX / Bybit / Bitget / Gate 五家公开 REST 接口，本地并行探测 + 聚合求和：

- **资金费率**：实时 + 7d/30d 历史平均（按 OI 加权）。
- **未平仓合约 OI**：总价值 + 24h 变化。
- **CVD 成交净流入**：拉近期成交本地计算主动买/卖净额。

仅主流币有永续合约，Meme 小币无合约时返回「未找到衍生品数据」；结果 15 分钟 DB 缓存（`biz.asset_derivatives`，含 `exchanges_json` / `available_exchanges`）。

### 链上 CEX 净流入（方案 B）

`get_cex_netflow()` + `GET /api/research/<asset_id>/cex-netflow`：不依赖 CryptoQuant，用已有 `biz.onchain_transfer_log` + `biz.onchain_exchange_wallet`（交易所钱包地址库，16 个高可信度 CEX 钱包种子）自己计算。

CEX Netflow = 从交易所转出金额 − 转入交易所金额（正值=提币到链上，潜在看涨；负值=充值到交易所，潜在抛压），输出 24h/7d 净流入 + 按交易所分组明细。主流币链上监控采集中，Meme 小币暂不纳入。

### 鲸鱼 / 聪明钱行为流

`get_whale_flow()` + `GET /api/research/<asset_id>/whale-flow`：不依赖预定义鲸鱼地址标签，从两个维度综合判断增持/减持方向：

1. **持仓集中度变化**（`biz.onchain_holder_snapshot` 最新快照的 `whale_balance_change_7d/30d_pct` + Top10/Top100 集中度）。
2. **大额转账流向**（`biz.onchain_transfer_log` 按金额分级 >1M / 100K-1M / 10K-100K + 交易所进出方向分类）。

`_compute_whale_signal()` 加权评分（鲸鱼 7d 持仓 40% + 鲸鱼 30d 持仓 20% + 24h 净流向 25% + 7d 净流向 15%），归一化到 -100~+100：>20 增持、<-20 减持、否则中性，输出 `stance` + `confidence` + 因子明细 + Top 大额转账明细。

### 链上快照趋势化

`get_onchain_holder_trend()` + `GET /api/onchain/holder/<asset_id>/trend?days=30`：持仓集中度（Top10/Top50/Top100）、持有者数、鲸鱼持仓变化等指标按快照日期展开为时间序列，前端 SVG sparkline 迷你趋势图展示 7/30 天变化率，支持按链切换。

### 市值分层（排序层）

`get_market_tier()` + `search_assets(tier=...)` + `GET /api/search?q=...&tier=top100`：基于 CMC 排名将资产分为四层，投研结论按分层圈定范围，避免被小币稀释失真。

| 分层 | CMC 排名 | 说明 |
|------|---------|------|
| `top100` | 1-100 | 主流币，数据最齐全 |
| `top500` | 1-500 | 中盘币，投研主力范围 |
| `top1000` | 1-1000 | 小盘币，需谨慎 |
| `other` | >1000 或无排名 | 土狗/新币，高风险 |

搜索接口、社交热度排行榜、覆盖率统计、相关性矩阵等均支持 `tier` 参数过滤。

### 行情历史落库

`etl_asset_market_daily_from_cmc.py`：从 CMC 快照（`src_cmc.cmc_quote_snapshot`）按日聚合，UPSERT 到 `biz.asset_market_daily`，零额外 API 成本。

- **粒度**：日级（每日最后一条快照）
- **字段**：price_usd / market_cap / fdv / volume_24h / change_24h / change_7d / circulating_supply / total_supply
- **API**：`GET /api/research/<asset_id>/market-history?days=30`
- **用途**：解锁事件研究、相关性矩阵、信号层异动检测、趋势分析等所有时间序列功能的地基

### 价格尖刺修复（数据质量）

`remediate_price_spikes.py` + `fix_020_price_spike_anomaly_column.sql`：保障 conviction / MVRV 等引擎的行情数据源质量。

- **异常标记**：`fix_020` 给 `src_cmc.cmc_asset_quote_snapshot` 与 `biz.asset_market_daily` 加 `is_anomaly` 列。
- **修复逻辑**：扫描 `price_usd` 偏离 90 日 10 分位锚 >10× 的异常日，用 `ingest_cmc_historical_quotes` 历史数据覆盖或置 `NULL`（避免单日异常尖刺污染涨跌幅/相关性计算）。
- 属被动修复，由诊断脚本触发，非日常调度主链路。

### 信号层（异动检测 diff）

`detect_asset_signals()` + `GET /api/research/<asset_id>/signals`：机器擅长发现 diff，不擅长判断重要性——只做异动检测 + 严重程度分级，不做投资建议。

| 信号类型 | 触发条件（warning / critical） |
|---------|-------------------------------|
| 价格异动 | 24h 涨跌 ≥15% / ≥30% |
| 成交量放大 | 24h 量 vs 7 日均量 ≥2x / ≥5x |
| OI 异动 | 24h OI 变化 ≥±20% / ≥±50% |
| 资金费率极端 | 费率 > 0.05% 或 < -0.05%（warning） |
| 解锁临近 | 30 天解锁 ≥5% / ≥20% |

按 severity（critical > warning）排序，输出信号列表 + 各维度原始值。

### 长期尾部资产筛选（Long-tail Screen）

`phase_long_tail_screen.py` + `create_long_tail_screen_P2.sql`：对全市场 7000+ 长尾资产做三轴低保真评分（holder / social / momentum），落 `biz.long_tail_screen`。

- **定位**：比 conviction 引擎（仅 HIGH/MED）更宽的长尾候选层，用于从土狗/新币中快速筛出「有异动苗头」的候选，再喂入精准投研。
- **三轴**：holder 活跃度、social 热度、momentum 短期动量；纯规则、低成本、批量跑。
- 与 Meme 专项无关，是全市场通用的长尾发现层。

### 研究结论生成（四维模板化）

`generate_research_thesis()` + `POST /api/research/<asset_id>/thesis`：基于资料库 LLM 生成结构化研究结论（`stance` 看多/看空/中性 + `conviction` 置信度 + 论点/风险/催化剂/关键指标），严格依据资料库事实并 `[编号]` 标注来源，附加抛压评分作量化辅助；每次生成追加一条新记录（`biz.research_thesis`），保留历史版本用于「当时判断 vs 后续走势」回溯。

**四维框架模板化**：结论强制按「**估值 / 筹码 / 情绪 / 催化**」四维组织，每维包含 summary + 要点列表 + 引用，而非 LLM 自由发挥。LLM system prompt 注入四维框架说明 + 衍生品/链上定量指标说明，确保每维都挂数据、挂引用。

**定量指标注入**：thesis 生成时自动采集 8 项衍生品指标（资金费率 / OI / OI 变化 / CVD / 多空比等）+ 链上持仓数据 + 解锁压力数据，作为定量部分喂给 LLM，避免结论只谈定性。

**解锁事件研究**：`analyze_unlock_event_impact()` + `GET /api/unlocks/event-impact/<asset_id>`——基于历史解锁事件做事件研究法分析，计算每个事件前后 N 天的 pre_return / post_return / max_drawdown / max_rally / volume_surge，汇总平均收益、正收益占比、大额解锁单独统计，用于 thesis 中解锁催化维度的量化支撑。

**相关性矩阵**：`compute_correlation_matrix()` + `GET /api/research/correlation-matrix`——基于日收益率的 Pearson 相关系数，支持按市值分层取 top N 或指定资产列表，输出 N×N 矩阵 + Top 正相关/负相关配对，用于判断赛道联动性与 Beta 暴露。

**社媒趋势排行榜**：`get_social_heat_leaderboard()` + `GET /api/social/leaderboard`——按市值分层展示社交热度最高的资产（综合评分 / 情绪分 / 热搜排名）+ 情绪分布统计（positive/neutral/negative），用于发现市场情绪热点。

**覆盖率统计按分层**：`get_coverage_by_tier()` + `GET /api/coverage-by-tier`——5 个分层（top100/top500/top1000/other/all）× 6 个维度（白皮书/代币经济/社交/解锁/衍生品/链上），直观展示各分层的数据完整度。

---

## 大盘分析板块（宏观市场）

`/api/market/overview` + `macro_market.py`（2900+ 行），聚合多维数据输出大盘分析 + 机会发现。

### 七维度数据架构

| 维度 | 数据源 | 说明 |
|------|--------|------|
| 1 体量 | CMC + CoinGecko | 总市值/总量/BTC主导率/ETH主导率/稳定币市值 |
| 2 盘面 | Binance REST API | BTC/ETH/ETHBTC 价格+技术面 |
| 3 情绪 | CMC 恐贪 + altcoin_season + CEFI（链上净流覆盖） | 情绪子分 |
| 3 衍生品 | Binance/OKX/Bybit/Bitget/Gate + CoinGlass | funding_rate / open_interest / 多空比 / 24h 爆仓概况（`biz.liquidation_snapshot` 滚动窗口，**只展示不进分**） |
| 4 机构 | CRYPTOETF API | ETF 净流入 |
| 5 板块 | CMC 分类 + DeFiLlama TVL | 叙事/链/稳定币净流入排名 |
| mvrv_universe | biz.cm_asset_onchain_daily | 14 币 MVRV 百分位极值 |
| 6 链上 | CM Community（BTC 专属） | 交易所净流/余额趋势/HashRate/活跃地址/ROI |
| 6a 网络健康 | CM Community（14 币） | AdrActCnt 分位 + ROI_30d + 网络衰退检测 |

### 机会发现引擎（conviction_score 0-100）

`score_opportunities()` 聚合 P0-3 真实字段合成机会清单：

- **P0-1 MVRV 估值回归**：MVRV 百分位 ≤15% → HIGH，≤30% → MED
- **P0-2 BTC 周期调制**：phase 作为 conviction 调制器（early_bottom 抬高 long，early_top 压低）
- **P0-3 复合 conviction**：六轴加权（MVRV 25% + cycle 20% + funding 15% + netflow 15% + stable 10% + ROI 15%）
- **CM BTC 链上积累**：CM 原生交易所净流（替代死链路 CoinGlass）
- 机会按 conviction_score 降序排列，HIGH 红色置顶 / MED 黄色 / LOW 折叠观察池

### 机会观察列表（Opportunity Watchlist）

`biz.opportunity_watchlist`（`create_opportunity_watchlist_P1.sql`，按 `asset_id` 唯一）是机会发现引擎「LOW 折叠观察池 → 升级告警」的持久化外延：

- **加入观察**：用户从机会卡「加入观察」后记录资产，`trigger_rule` 默认 `conviction_upgrade`。
- **升级告警**：监控 conviction_score 从 LOW 升级到 MED/HIGH 时触发提醒（写 `last_alerted_at` + `alert_count` 去重）。
- 与「解锁追踪列表」（`biz.unlock_watchlist`）是两套独立的 watchlist，前者看机会评分变化、后者看解锁/空头趋势。

### 大盘早报邮件

`send_daily_brief.py` → `render_brief_html` → `EmailNotifier`（复用已有 SMTP 封装）：

1. `build_daily_brief.py` 生成 brief（M0~M6 + DIFF）
2. `brief_ai.py` 喂 LLM 生成 AI 叙事段落（Ark 优先，降级不崩溃）
3. 渲染 HTML（HIGH 红/MED 黄卡片 + DIFF 趋势箭头 + AI 解读蓝框）
4. 调度：每日 08:30 快照 → 09:00 邮件

**24h 爆仓概况（3衍生品）**：数据来自 `biz.liquidation_snapshot`（CoinGlass `liquidation/coin-list`，08:30 取数时**只读 DB、零接口调用**）。
口径为 **滚动 24h 窗口快照**，覆盖范围为**池内 N 个标的合计**（不得写成「全网爆仓」）；四档 `1h/4h/12h/24h` 属同族滚动窗口，可比较占比，**严禁跨桶差分**。
多空分列（`long/short_liq_usd_24h`，`fix_068`）为后补列 ⇒ 旧行为 NULL，此时**只显示合计、不显示方向**（`status=partial`），不补 0。
该模块**只展示、不进分**（不进入 `compute_emotion_subscore` 的可见范围）。
取数锚定「最近一个批次窗口」（取值只留代码常量），窗口内无行则**整行隐藏**；脚注带 **`数据截至 HH:MM`**（北京时间）以披露时效。

### 降级铁律

每个维度独立 try/except，源异常标 `status=error/degraded`（211 处），AI 不可用时省略 AI 段，结构化早报照发。

---

## CM/OBM 链上指标模块

从 CoinMetrics Community 免费档拉取 BTC/ETH 多币链上指标，支撑大盘板信号发现。

### 数据管道

```
CM Community API (免费)
   ↓ backfill_cm_onchain.py (T-1 增量)
biz.cm_asset_onchain_daily (18+ 列: flow_in/out_ex_usd / sply_ex_usd /
   adr_act_cnt / hash_rate / roi_1yr / roi_30d / fee_tot_ntv ...)
   ↓  percentile 预计算 (cm_onchain_percentile_full)
大盘板 macro_market.py 消费 → 6链上 + 6a网络健康 + conviction 调制
```

### 关键边界

1. **交易所流量 = BTC 专属**：ETH/LINK/UNI 的 flow 字段返回 None，SOL 整体 403
2. **活跃地址多资产可用**：ETH 849K、LINK 4.4K 均正常
3. **SOL 免费档 403**：任何 CM 信号都不含 SOL
4. **100 行窗口**：免费 call 只返近期快照，长分位靠 DB 历史累积

---

## 催化剂事件全链路（Catalyst Pipeline）

催化剂管道覆盖「事件摄入 → AI 预处理 → 规则因子化 → 研究结论重生 → 决策信号」全链路，数据源以币安公告（Binance CMS）+ 币安广场新闻为主（币安广场喊单类已并入 KOL 信号管道，见下章）。产出 `biz.catalyst_*` 系列结构化表与 `/api/catalyst` 决策接口。

### 完整管道流程

```
摄入 catalyst_ingest_all.py
  ├─ sources/binance_cms.py（注册 binance_news / binance_listing / binance_api 三类 catalog）
  ├─ pipeline.upsert_catalyst_item()：content_hash 跨源去重 + (source_code,source_article_id) 同源去重
  ├─ linker.map_pairs_to_asset_ids()：交易对 / 现金标签 → 多资产关联，写 biz.catalyst_asset_link
        │
        ▼
AI 预处理 process_catalyst_ai.py
  ├─ 调 LLM 写 ai_event_type / ai_sentiment / ai_summary / ai_keywords（规则前置省 token）
  └─ 写 ai_processed / ai_processed_at
        │
        ▼
规则因子化 build_catalyst_impact.py（零 LLM）
  ├─ RULE 字典：event_type → (direction, strength, horizon_days)
  ├─ 例：listing→bullish/strong/7d，delisting→bearish/strong/0d，tech_upgrade→bullish/medium/14d
  ├─ title 兜底：标题提取 token（3-6 位大写+混合大小写）匹配 core.asset（DISTINCT ON symbol 取市值最大 1 个，防扩散）
  ├─ 误配词库：HIP/API/USD/COIN/BTC/ETH/SOL/BNB 已排除
  └─ delisting 专用：混合大小写匹配覆盖 HyENA/Lakala 等非全大写币名 → 写 biz.catalyst_impact
        │
        ▼
研究结论重生 catalyst_thesis_regen.py
  ├─ 读 biz.catalyst_regen_cursor 复合游标 (last_ts, last_asset_id) 增量
  ├─ 调 generate_research_thesis 生成 biz.research_thesis
  └─ 失败入 biz.catalyst_regen_failed，下次重试
        │
        ▼
决策管道 phase_catalyst_pipeline.py（写 biz.catalyst_signal 等）
  ├─ 快通道 --fast（15min，零 LLM）：L1 规则分类 → G0 市场环境 → G1 分级 → G2 共振 → G6 信号
  └─ 慢通道 --slow（4h）：G3 二阶受益 → G4 基本面 → G5 技术面 → G6 重算 → 过期巡检 → G7 AI 决策增强
```

### 决策层模块（G0–G7）

| 层 | 模块 | 职责 |
|----|------|------|
| G0 | `catalyst.grade` / `MarketRegime` | 市场环境判定（牛市 / 熊市 / 震荡） |
| G1 | `catalyst.grade` | 催化剂分级（`catalyst_kind` / `base_strength`） |
| G2 | `catalyst.resonance` | 共振检测（`resonance_score` / `state` / `excess_ret`） |
| G3 | `catalyst.second_order` | 二阶受益展开（`order_level` / `sector_name`） |
| G4 | `catalyst.fundamental` | 基本面校验（`fundamental_pass`） |
| G5 | `catalyst.technical` | 技术面状态（`technical_state`） |
| G6 | `catalyst.signal` | 信号合成（tier A/B/C、`persistence`、`rr_ratio`、`composite_score`、`confidence`） |
| G7 | `catalyst.decision` + `catalyst.notifier` | AI 决策增强 + 告警（`entry`/`stop`/`take_profit`、`expires_at`、`invalidation`） |

辅助模块：`catalyst_trace`（信号追踪）、`asset_filter`（资产过滤）、`classify`（RuleEventClassifier）。

### 关键数据库表

| 表 | 用途 | 关键字段 |
|----|------|---------|
| `biz.asset_catalyst` | 核心事件表 | `content_hash`（跨源去重）、`source_codes`（多源合并）、`related_pairs`、`rule_event_type`、`ai_event_type`/`ai_sentiment`/`ai_summary`、`asset_id` |
| `biz.catalyst_asset_link` | 事件-资产多对多 | `(catalyst_id,asset_id)` PK、`link_source`（trading_pairs/cashtag/manual）、`confidence` |
| `biz.catalyst_impact` | 规则因子化结果 | `impact_direction`（bullish/bearish/neutral）、`impact_strength`（strong/medium/weak）、`horizon_days` |
| `biz.catalyst_grade` | G1 分级 | `catalyst_kind`、`base_strength` |
| `biz.catalyst_resonance` | G2 共振 | `resonance_score`、`state`、`excess_ret` |
| `biz.catalyst_second_order` | G3 二阶受益 | `order_level`、`sector_name` |
| `biz.catalyst_signal` | G6 决策信号 | `tier`（A/B/C）、`status`（open/expired/invalid/done）、`kind`、`persistence`、`fundamental_pass`、`technical_state`、`entry_price`/`stop_loss`/`take_profit`、`rr_ratio`、`composite_score`、`confidence`、`regime`、`ai_reason`、`investment_cycle`、`expires_at`、`invalidation` |
| `biz.catalyst_regen_cursor` / `biz.catalyst_regen_failed` | thesis 重生游标 / 失败重试 | — |

视图 `v_asset_catalyst_recent` + 函数 `get_asset_catalysts(asset_id, days)` 供前端查询。

### API 路由

`catalyst.routes.py` 注册 `catalyst_bp` 到 `/api/catalyst`：

- `GET /api/catalyst/health`：健康检查
- `GET /api/catalyst/signals`：信号列表（支持 tier/status/kind/technical_state/order/hours/sort 过滤）
- `GET /api/catalyst/signals/<id>`：单信号详情
- `GET /api/catalyst/stats`：信号统计

### 调度配置（scheduler.py）

| 调度 key | 频率 | 脚本 |
|----------|------|------|
| `catalyst_run_all` | 每 12h | `catalyst_run_all.py`（摄入→AI→因子化→thesis 全链路编排） |
| `catalyst_fast_pipeline` | 每 15min | `phase_catalyst_pipeline.py --fast` |
| `catalyst_slow_pipeline` | 每 4h | `phase_catalyst_pipeline.py --slow` |

> 注：原 `sources/binance_square_news.py` 已废弃，币安广场喊单类事件并入 KOL 信号管道（`kol_daemon`，`kol_type='catalyst'`）。规则配置依赖 `catalyst_rules.yaml`（`rule_event_keywords` / `token_hint_pattern`）。

监控币安广场等平台的交易类 KOL 发帖，通过 AI 自动区分「实时喊单」与「事后晒单」，只对有跟单价值的实时信号发邮件提醒，同时全量存档用于后续回测博主胜率。

访问路径：`/kol`（Web 工作台 → KOL 信号监控面板）。

### 核心流程

```
博主配置（DB INSERT，不改代码）
        │
        ▼
Playwright 无头浏览器抓取（30 秒轮询，按博主增量拉取）
  币安广场：拦截 /bapi/composite/* 接口 + __NEXT_DATA__ 兜底
        │
        ▼
帖子存档（biz.kol_post，平台+帖子ID 唯一约束去重）
        │
        ▼
LLM AI 结构化分类（14 个字段，规则强制校验）
  post_type / direction / symbol / entry_condition / entry_price
  stop_loss / take_profit / leverage / support_level / resistance_level
  already_entered / has_pnl_number / confidence / signal_summary
        │
        ▼
币种匹配（core.asset，精确匹配 + 50+ 别名 + 交易对后缀剥离）
        │
        ▼
信号过滤 → 邮件提醒（仅 prediction + 未进场 + 置信度≥0.8）
  邮件内容：信号详情 + 原文摘要 + 交叉验证数据（解锁/转账/资金费率/OI）
```

### AI 分类体系（五分类 + 链上信号维度，优先级从高到低）

| 类型 | 含义 | 跟单价值 |
|---|---|---|
| `noise` | 与交易/行情完全无关（生活、营销、广告、闲聊、转发等） | 无 |
| `onchain` | 链上数据/资金流监控（鲸鱼转账、交易所流入流出、爆仓清算、吸筹派发、聪明钱异动），客观事实情报 | 中（情报/归因） |
| `after_action` | 事后晒单：已进场或已有盈亏结果 | 中（验证用） |
| `prediction` | 前瞻喊单：给出明确入场条件，博主尚未进场 | 高（可跟单） |
| `analysis` | 纯行情分析/观点分享，无明确操作建议 | 低（参考） |

**判断优先级（从高到低）：**

1. **第 1 优先级：noise**（无交易信号，直接排除）——与交易完全无关、纯营销广告、纯闲聊、纯转发、只有图片无文字等
2. **第 2 优先级：after_action**（事后晒单）——博主明确表示已进场 / 出现具体盈亏数字 / 晒持仓截图 / 回顾性语言 + 交易结果
3. **第 3 优先级：prediction**（前瞻喊单）——有明确入场条件（突破型/回踩型/现价型/区间型）+ 未进场 + 无盈亏数字；有止损止盈位也算；有压力位/支撑位 + 操作建议也算
4. **第 4 优先级：analysis**（纯分析）——只讲方向判断、行情分析、宏观观点，但无明确入场条件、无止损止盈、未给出操作建议

**规则强制修正**：`already_entered = true` 或 `has_pnl_number = true` 时，无条件强制设为 `after_action`（但 noise 优先级更高）。

### 数据库表（biz schema）

| 表 | 用途 | 关键字段 |
|----|------|---------|
| `biz.kol_profile` | 博主档案 | platform_code, platform_user_id, nickname, follower_count, is_active, last_post_id, win_rate, total_signals |
| `biz.kol_post` | 帖子原文（全量存档） | platform_post_id（唯一）, content_text, image_urls, posted_at, raw_json, ai_failed, ai_retry_count |
| `biz.kol_signal` | AI 分析信号 | post_type（五分类：prediction/after_action/analysis/noise/onchain）, direction, symbol, entry_condition, entry_price, stop_loss, take_profit, leverage, **support_level, resistance_level**, already_entered, has_pnl_number, confidence, is_alerted, **signal_category**（trading/onchain/news）, **signal_subtype**（whale_move/exchange_flow/liquidation/accumulation/distribution/smart_money）, **event_direction**（inflow/outflow/liquidated_long/liquidated_short/accumulating/distributing）, **from_address/to_address/event_amount/event_token/event_usd_value/tx_hash/event_exchange/address_label/event_time**（链上事件字段）, backtest_*（回测预留） |

### Web 面板功能（3 个 Tab）

- **信号列表**：按类型/方向/博主筛选，置信度进度条，告警状态，详情弹窗（原文 + AI 结构化 + 图片）
- **博主管理**：新增/启用/停用博主，粉丝数、信号数、胜率展示，**手动立即抓取**按钮
- **帖子存档**：全量帖子浏览，AI 分析状态，原文链接

### 调度方式

- **主监控**：`kol_daemon.py` 常驻守护进程（30 秒间隔，由 supervisord 管理）
- **兜底调度**：已迁移到 `kol_daemon.py` 常驻进程（`kol_monitor_run.py` 已弃用删除）

### 可扩展性

- 新增平台只需继承 `BaseScraper` 并注册到 `_SCRAPER_REGISTRY`
- AI 分类、过滤、邮件、存档逻辑全部复用
- 首期支持币安广场，预留 Twitter/X、Telegram 扩展位

### 本期不做

- 自动跟单交易（只做信号提醒，不接交易所 API）
- 图片 OCR 识别持仓截图（首期通过文本上下文判断）

### 信号回测

`kol_backtest_batch.py` 对 `prediction` 类信号用日频行情（`biz.asset_market_daily`）做简化回测，结果写回 `kol_signal.backtest_*` 字段。

**回测规则：**
- **入场价**：信号发布当日收盘价（或 `entry_price`，优先 entry_price）
- **止损**：`stop_loss`（缺失则按方向默认 -10%）
- **止盈**：`take_profit`（缺失则按方向默认 +20%）
- **持仓窗口**：30 天
- **结果判定**：先触发止损/止盈则记为对应命中；都没触发则按期末价计算 PnL

**幂等保证**：`backtest_done = TRUE` 的信号跳过，可重复运行。

---

## 每日投研推荐

基于市场数据驱动的投研价值评分，从 Binance Web3 API + CMC API 双源交叉验证：

1. **评分维度**：24h 交易量、价格涨跌幅、交易笔数、买入占比、短期动量；评分权重按代币赛道（`SECTOR_SCORE_WEIGHTS`）微调，未知赛道回退默认权重
2. **跨源匹配（按合约地址）**：CMC 提取 `platform.token_address`，与 Binance 数据以**合约地址**作为唯一键交叉匹配（EVM 合约地址统一小写归一化，非 EVM 如 Solana base58 保持原样），无合约地址时回退 symbol。避免同名 symbol 的不同代币（如多个「牛来」meme）互相污染 name/contract
3. **交叉验证共识**：双源共识标记（2/3 表示双源命中，1/3 表示单源）
4. **前端展示**：默认显示 5 个代币，点击"加载更多"展示全部
5. **信息展示**：项目名称、合约地址、交易量、涨跌幅、评分（symbol/name/chain/contract 均来自匹配到的同一 token）
6. **一键投研**：点击代币直接打开资料面板 + 投研分析

### 推荐质量回测

`_archive_daily_recommendations()`（每日推荐自动存档到 `biz.daily_recommendation`，按 `(rec_date, symbol, chain)` 去重）+ `get_recommendation_backtest()` + `GET /api/market/backtest`。

- **收益近似**：用「推荐日存档价格 vs 当前价格」近似计算持有收益（`biz.asset_price_daily` 积累后可升级为精确 1d/3d/7d 周期回测）。
- **指标**：平均收益率、胜率、中位数收益、盈亏比（profit_factor）、最佳/最差推荐。
- **分层**：按评分分层（高 ≥70 / 中 50-70 / 低 <50）与按赛道分层，用于校准评分权重。

### 赛道轮动热力图

`get_sector_heatmap()` + `GET /api/market/sector-heatmap`：按 `primary_sector` 聚合多源交叉验证结果，输出各赛道上榜代币数、平均 24h 涨幅、平均综合评分、赛道龙头代币、综合热度分（heat_score 归一化 0-100）。

---

## Web 工作台

基于 Flask 的轻量级操作面板，部署在 Zeabur 云端，提供：

### 仪表盘
- 资产总数、活跃资产、有文档链接的资产数
- 文档链接来源分布（CMC / CG / DL / DexScreener / Binance / deep_crawl）
- 任务进度（CG 币种详情、CG/CMC/DL 文档入口补充、双源补充、B2 深度文档发现、SPA 无头浏览器爬取、B2 AI 噪声清理、链上持仓快照）
- 覆盖率统计按市值分层（白皮书 / 代币经济 / 社交 / 解锁 / 衍生品 / 链上，5 层 × 6 维）

### 币种查询与投研分析
- **搜索**：按 symbol / name / **合约地址**搜索（pg_trgm GIN 索引加速模糊搜索）。合约地址匹配：EVM（`0x` 开头）大小写不敏感、支持部分前缀匹配；非 EVM（如 Solana base58）精确匹配（大小写敏感）。搜索结果展示**代币赛道分类徽章**（`primary_sector` → 中文标签）
- **市值分层筛选**：搜索结果支持按 CMC 排名分层（top100 / top500 / top1000 / other），圈定投研范围，避免被小币稀释
- **搜索回退**：core.asset 搜不到时，自动从 src_cmc 查找（按 symbol/name）并写入 core.asset
- **资料面板**：文档链接列表（按来源分类，标注入库来源）
- **一键复制全部链接** / **NotebookLM 精选**
- **🤖 一键投研**：全屏 NotebookLM 风格投研页（自动收集资料 + 21 类完整性清单 + AI 问答带引用 + 对话持久化）
- **投研分析面板**：
  - 💰 代币经济学提取（tokenomics.com 四板块优先，未命中弹网址框 → URL/AI 测算）
  - 🔓 代币解锁测算（tokenomics.com 四板块，未命中弹网址框 → URL/AI 测算）
  - 📊 链上数据分析（持仓集中度 + 大额转账 + 快照趋势化 sparkline）
  - 📱 社交热度（社区规模 + 舆情 + 趋势 + 市场热度，综合评分）
  - 📡 情绪 × 价格 × 链上 背离检测
  - 🏆 同赛道竞品结构化对比
  - 📈 衍生品资金面（多交易所聚合：资金费率 / OI / CVD）
  - 🔗 链上 CEX 净流入
  - 🐋 鲸鱼 / 聪明钱行为流（持仓变化 + 大额转账方向）
  - 📉 行情历史（日级 K 线，解锁事件研究 / 相关性矩阵地基）
  - 🚨 异动信号（价格 / 成交量 / OI / 资金费率 / 解锁 5 类 diff 检测）
  - 🔬 解锁事件研究（历史解锁前后价格走势，事件研究法）
  - 🎯 研究结论生成（四维模板化：估值 / 筹码 / 情绪 / 催化 + 定量指标注入）
- **单资产重新爬取**：B2→B3→B2 循环最多 6 轮，深度覆盖子页面
- **手动添加官网链接** / **创建新资产**

### 任务面板

按分类展示全部任务，支持一键启动、实时日志查看、终止运行中任务。

| 分类 | 任务 | 说明 | 状态 |
|------|------|------|------|
| 数据源采集 | CG 新增币种入库 | CG 独有币种补充到 core.asset（先于拉取详情） | 可见 |
| | CG 拉取币种详情（自动循环） | CoinGecko coin_info 拉取 | 可见 |
| | CMC 拉取全量币种列表 | CMC listing/map 全量币种列表，写入 src_cmc.cmc_asset_map（CMC 后续步骤前置） | 可见 |
| | CMC 拉取币种详情 | CoinMarketCap asset_info 拉取（urls/描述/标签） | 可见 |
| | CMC 资产全量入库（自动循环） | 从 src_cmc 全量写入 core.asset，每批 500 | 可见 |
| | DL 拉取协议列表 | DefiLlama 全量协议列表拉取 | 可见 |
| | CG 补充文档入口（自动循环） | 从 coin_info links 提取文档链接 | 可见 |
| | CMC 补充文档入口（自动循环） | 从 cmc_asset_info urls 提取文档链接 | 可见 |
| | DL 补充文档入口（自动循环） | 从 DefiLlama protocol_list 提取官网链接 | 可见 |
| | 双源补充文档入口（自动循环） | DexScreener+Binance 双源兜底补充 | 可见 |
| | 第三方评级/审计回填（自动循环） | DefiLlama 协议详情，提取审计链接 + 评级页写入 doc_source_entry | 可见 |
| | TGE/融资轮次采集（自动循环） | DefiLlama 协议详情 raises 字段，写入 biz.asset_raises | 可见 |
| | 链上异常事件采集（hacks） | DefiLlama /hacks 全量异常事件，写入 biz.asset_hacks | 可见 |
| | B3 SPA 无头浏览器爬取（自动循环） | Playwright 渲染 JS 页面，提取 SPA 网站链接 | 可见 |
| 文档采集 | B2 深度文档发现（自动循环） | 从官网 HTML 抓取嵌入的 PDF/白皮书链接 | 可见 |
| AI 筛选 | B4 AI 噪声清理（按资产·自动循环） | AI 按域名粒度批量判断噪声 | 可见 |
| 投研分析 | C 代币经济学批量提取（自动循环） | 批量提取所有资产 tokenomics 数据（每批10个，无候选自动停止） | 可见 |
| 链上数据 | 链上持仓快照采集（每日单次） | 拉取 Top 持有者，计算持仓集中度 | 可见 |
| | 持仓分布爬取（区块浏览器 HTML） | 从 BSCScan/Etherscan 网页解析持仓分布（集中度/Top50/CEX标签），无需 API Key | 可见 |
| 诊断 | 噪声诊断报告 | 今日新增文档链接的噪声情况 | 可见 |
| | 数据链路诊断 | 全链路健康度检查 | 可见 |
| | 高条目资产污染溯源 | 分析文档链接 >500 的代币污染链路 | 可见 |
| 维护 | 重置高条目资产（>500条） | 清除高条目资产的 deep_crawl 数据 | 可见 |

---

## SPA 处理体系

现代 Web 应用越来越多使用 JS 框架（React/Vue/Next/Nuxt），静态 `requests.get` 无法获取页面内容。系统通过三层机制处理 SPA：

```
第一层 ── B2 实时检测
  深度爬取时检测 SPA 特征：0 链接 + (HTML < 5000 字节 或 框架标记)
  标记 needs_browser=TRUE，交由 B3 无头浏览器处理
            │
            ▼
第二层 ── 回溯扫描（一次性任务，已完成）
  扫描历史已爬取页面，用轻量 HTTP 请求检测 SPA 标记
  识别遗漏的 SPA 页面，标记 needs_browser=TRUE
  已处理页面打 retro_scan_checked_at 时间戳，不重复扫描
            │
            ▼
第三层 ── B3 无头浏览器爬取
  Playwright Chromium 渲染 JS 页面
  4 并发窗口，8 秒超时，domcontentloaded 等待策略
  HEAD 预检：跳过 PDF/图片/死链等非 HTML 内容
  失败链接保留 needs_browser=TRUE 下轮重试
  发现的链接写入 doc_source_entry，回流到 B2 继续深度爬取
```

**SPA 检测规则**：
- 0 个链接 + HTML < 5000 字节
- 或包含 `id="app"` / `id="root"` / `id="__next"` / `id="__nuxt"`
- 或包含 `react-dom` / `vue` 引用
- 或包含 `window.__NUXT__` / `__NEXT_DATA__`

**B3 与 B2 闭环**：
```
B3 爬取 → 发现新链接 → 写入 doc_source_entry → B2 深度爬取
    → 遇到 SPA 页面 → 标记 needs_browser=TRUE → B3 爬取 → ...
```

**单资产重爬流程**：
```
B2 深度爬取 → B3 SPA 爬取 → B2 再爬 → B3 再爬 → ...（最多 6 轮）
  单资产模式跳过聚合域名过滤，保留审计/白皮书等跨域链接
```

---

## 噪声清理体系

多层防御策略：

```
第一层 ── B2 源头阻断
  phase_b2_deep_doc_discovery.py 中 AGGREGATION_DOMAINS + GLOBAL_LINK_BLACKLIST
  30+ 聚合域名（code4rena, sherlock, backed.fi 等），爬取时直接跳过
  密度触发 + 项目标识匹配：同域名下 >5 条链接时触发拦截
  审计报告含项目标识（代币符号/名称分词/域名）则保留，否则拦截
            │
            ▼
第二层 ── 规则直删
  phase_b2_ai_noise_clean_by_asset.py 中 RULE_NOISE_DOMAINS
  22+ 噪声域名（pump.fun, docs.rs, coinmarketcap 等），直接删除
            │
            ▼
第三层 ── AI 按资产分组判断
  按资产聚合域名，AI 一次判断该资产所有域名是否噪声
  审计平台白名单（25+ 域名）保留
  AI 提示词携带资产上下文（[SYMBOL NAME] 前缀），避免误删本项目审计
  关联 >50 资产的非审计域名 → AI 误判纠正机制
  单资产域名 >100 链接且占比 >90% → 重置 re-evaluate
```

---

## 搜索优化与资产入库

### 搜索性能
- `pg_trgm` 扩展 + GIN 索引加速 `ILIKE '%query%'` 模糊搜索
- `canonical_symbol` 和 `canonical_name` 双字段索引，`core.asset_contract` 合约地址关联匹配
- 查询响应从 ~12ms（全表扫描）优化至 ~0.1ms（Bitmap Index Scan）
- 搜索排序：合约地址精确匹配 > symbol 精确匹配 > 前缀匹配 > 包含匹配
- 合约地址匹配：EVM（`0x` 开头）统一小写、支持部分前缀匹配；非 EVM（Solana base58）精确匹配、大小写敏感

### 资产入库流程
1. **批量入库**：CMC/CG/DL 数据源 → 跨源匹配 → core.asset
2. **CG 独有币种补充**：CG 有但 CMC 没有的币种，单独入库
3. **搜索回退自动入库**：搜索时 core.asset 搜不到，自动从 src_cmc.cmc_asset_map 查找并写入 core.asset + asset_source_map
4. **CMC 全量补录**：`cmc_backfill_assets_auto` 任务，每批 500 资产，自动循环直到全部入库

---

## NotebookLM 投研精选

智能选出最有价值的 50 个投研链接：

1. **配额粗筛**：按类型优先分配配额（白皮书 3、文档 5、官网 3、GitHub 5、博客 5、审计 3、其他 3）
2. **AI 排序**：DeepSeek 按投研价值排序
3. **缓存**：结果写入 `biz.doc_source_notebooklm`，下次秒出
4. **排除**：Twitter/Reddit/Telegram 等社交链接不参与精选

---

## 一键投研笔记本（NotebookLM 风格）

在单个代币搜索面板点击「🤖 一键投研」，跳转到全屏投研页：一个代币对应一个笔记本，自动收集该代币全部已收集资料并保存对话与资料快照，下次重新打开可继续。

**自动收集的资料快照**（`_collect_asset_snapshot`）：
- 文档入口 `doc_source_entry`（按类型排序）
- 文档文件 `doc_asset`（whitepaper / tokenomics / audit 优先）
- 投研精选 `research_url` + NotebookLM 精选 `doc_source_notebooklm`
- 结构化数据：代币经济学 `asset_tokenomics`、链上持仓 `onchain_holder_snapshot`、社交热度 `asset_social_heat`、解锁数据 `asset_token_unlocks`、合约地址 `asset_contract`

**21 类投研资料完整性清单**（`RESEARCH_MATERIAL_TYPES` + `_compute_missing_materials`）：
- 前 9 类结构化精确判定：官网 / 白皮书文档 / GitHub 仓库 / 审计报告 / 代币经济学 / 链上持仓 / 社交热度 / 代币解锁 / 合约地址
- 后 12 类 `content_topics` 精确判定：TGE&IDO / LP 流动性 / 国库&多签 / 团队&VC / 路线图 / 治理 DAO / 漏洞赏金 / 交易所上线 / 竞品对比 / 重大公告 / 第三方评级 / 链上异常（由 `_MATERIAL_TOPIC_MAP` 映射到内容主题，不再依赖 URL/标题关键词猜测）
- **分赛道过滤**（`get_sector_visible_material_keys`）：按代币赛道只展示该赛道关心的资料类型，无关类型隐藏。基础资料（官网/白皮书/GitHub/合约/链上/社交）所有赛道展示；代币解锁数据除 Meme（无 vesting）外均展示；主题类资料按 `SECTOR_TOPIC_PRIORITY` 命中展示
- **分赛道排序**（`topic_priority_rank`）：缺失项优先；缺失项内部按赛道主题优先级排序（如 DeFi 的审计、Meme 的交易所上线排最前），官网缺失最优先

投研页侧栏显示**代币分类**（`sector_label`），snapshot 携带 `sector` 字段供上述过滤/排序使用。

**AI 问答（RAG 式，`ask_research_notebook`）**：
- 严格只依据资料库回答，强制 `[编号]` 标注来源，返回 `{answer, citations}`；资料库无相关信息时明说、不编造
- **资料时效性**：文档来源带 `published_at`（发布/更新日期），正文按「类型优先 + 发布时间倒序」排序（新的在前），上下文显式标注发布时间，避免引用过时资料
- 正文抽取：HTML 去标签 + PDF（PyPDF2，最多 30 页、2500 字 snippet）
- 历史对话持久化到 `biz.research_message`（外键级联删除），下次打开保留

**API**
- `GET /api/research/<asset_id>/notebook`：打开（不存在则创建）笔记本
- `POST /api/research/notebook/<notebook_id>/ask`：提问（后台任务，前端轮询）

**数据表**：`biz.research_notebook`（asset_id 唯一）+ `biz.research_message`

---

## 缺失资料自动补齐

针对 21 类投研资料完整性清单中的缺失项，提供「单币一键补齐」和「批量补齐」两条流水线。

### 单币缺失一键补齐（`fill_missing_materials`）

投研页「补齐缺失」按钮触发：采集当前快照 → 计算缺失清单 → 按缺失项映射动作 → 按依赖顺序串行执行 → 重新采集对比补齐前后变化。

缺失类型 → 动作映射（`_MISSING_FILL_ACTIONS`），动作按 `_FILL_ACTION_ORDER` 顺序执行：

| 动作 | 脚本 / 逻辑 | 作用 |
|------|-------------|------|
| `deep` | `phase_b2_deep_doc_discovery.py --asset-id` | 文档深爬（单资产放宽模式） |
| `spa` | `phase_b2_spa_browser_crawl.py --asset-id` | SPA 浏览器兜底 |
| `third_party` | `phase_b2_third_party.py --asset-id` | 审计 / 评级链接 |
| `raises` | `phase_b2_third_party_raises.py --asset-id` | TGE / 融资轮次 |
| `hacks` | `phase_b2_third_party_hacks.py --asset-id` | 链上异常事件 |
| `ai_classify` | `ai_classify_asset` | AI 正文多标签分类 |
| `tokenomics` / `holders` / `social` / `unlocks` | 对应结构化补齐 | 代币经济学 / 持仓 / 社交 / 解锁 |

单个动作失败不中断整体，最终返回补齐前后缺失变化。

### 批量补齐（新币 + 热门赛道）

- `select_missing_material_distribution.sql`：诊断各资料类型缺失分布，决定先补哪类。
- `select_target_assets.sql`：生成目标资产清单（新币 `date_launched >= 2025` ∪ 热门赛道 7 类）。
- `collect_assets_batch.py`：节流批量编排，逐资产调用 `collect_asset_materials.py`（deep → spa → third_party → ai_classify 五阶段），jsonl 断点续跑。

### 自有站点主题抢救（第一步）

针对「有官网入口、但缺失自有站点主题」的资产，`phase_b2_rescue_ownsite_topics.py` 按「staging + 多轮深爬 + 按需 SPA 提升」抢救：

1. **staging**：`select_ownsite_rescue_targets.sql` 选出缺失「国库/多签、团队/VC、审计、漏洞赏金、交易所上线、公告」且含官网入口的资产（缺失多者优先）。
2. **多轮深爬**：重置官网 `deep_crawled_at` 后，用单资产放宽模式（含 sitemap 全站索引）反复深爬，直到无未爬官网/文档入口。
3. **按需提升**：仅当存在 `needs_browser=TRUE` 且重试未超限的 SPA 页面时，才提升到 Playwright 浏览器爬取。

只针对自有站点主题，不涉及第三方数据源；官网没有对应页面就跳过（不硬造数据）。

---

## 项目结构

```
├── 02_数据库设计/              # 数据库 Schema 设计文档 + SQL
├── 04_架构与代码方案/          # 项目完整逻辑文档
├── 05_代码与脚本/
│   ├── scripts/                # 核心 Python 脚本
│   │   ├── bin/                # 入口脚本（scheduler / 工作台调用）
│   │   │   ├── ingest_*.py     # 数据源采集（CG/CMC/DL）
│   │   │   ├── bootstrap_*.py  # source → core 批量映射
│   │   │   ├── backfill_*.py   # 历史数据回填（含链接分类阶段1/阶段2、KOL信号重标）
│   │   │   ├── refresh_*.py    # 核心资产/文档入口刷新
│   │   │   ├── supplement_*.py # 双源(DexScreener+Binance)兜底补充
│   │   │   ├── phase_b2_*.py   # 深度文档发现 + SPA 爬取 + AI 噪声清理 + 第三方专项(审计/评级/融资/异常) + 自有站点主题抢救
│   │   │   ├── phase_c_*.py    # 代币经济学提取 + 社交热度
│   │   │   ├── phase_chain_*.py # 链上数据 + 解锁数据
│   │   │   ├── phase_derivatives_batch.py # 衍生品资金面批量采集
│   │   │   ├── phase_watchlist_monitor.py # 解锁追踪监控 + 告警
│   │   │   ├── etl_*.py        # ETL 脚本（行情历史日级聚合等）
│   │   │   ├── *_liquidity_client.py # DEX 流动性客户端（dexscreener/geckoterminal，位于 bin/ 非 clients/）
│   │   │   ├── diag_*.py       # 诊断脚本
│   │   │   ├── curate_*.py     # NotebookLM 精选
│   │   │   ├── collect_*.py    # GitHub 活跃度采集 + 批量补齐编排
│   │   │   ├── kol_*.py        # KOL 监控调度 + 批量回测
│   │   │   └── run_*_pipeline.py # 一键流水线（CMC/CG/DL）
│   │   ├── migrations/         # 数据库迁移脚本（fix_*.sql，已至 fix_036）+ 新建表 SQL（create_opportunity_watchlist_P1 / create_long_tail_screen_P2 等）
│   │   ├── src/crypto_research/ # 可复用模块
│   │   │   ├── clients/        # API 客户端（22 个）
│   │   │   │   ├── cmc_client.py         # CoinMarketCap
│   │   │   │   ├── coingecko_client.py   # CoinGecko
│   │   │   │   ├── defillama_client.py   # DeFiLlama
│   │   │   │   ├── ethplorer_client.py   # Ethplorer（持仓快照）
│   │   │   │   ├── etherscan_client.py   # Etherscan / BSCScan
│   │   │   │   ├── http_client.py        # 通用 HTTP
│   │   │   │   ├── llm_client.py         # LLM（DeepSeek）
│   │   │   │   ├── contract_security_client.py # RugCheck 合约安全
│   │   │   │   ├── insider_cluster_client.py   # RugCheck 内幕网络聚类
│   │   │   │   ├── cryptoetf_client.py   # CRYPTOETF API（ETF 净流）
│   │   │   │   ├── notifier.py           # SMTP 邮件封装
│   │   │   │   ├── rpc_client.py         # EVM 系公共 RPC（eth/bsc/polygon/arbitrum/base/optimism/avalanche 转账）
│   │   │   │   ├── solana_client.py      # Solana（Helius）
│   │   │   │   ├── tron_client.py        # Tron（TronGrid）
│   │   │   │   ├── aptos_client.py       # Aptos（Indexer GraphQL）
│   │   │   │   ├── sui_client.py         # Sui（publicnode RPC）
│   │   │   │   ├── ton_client.py         # TON（TON Center v3）
│   │   │   │   ├── firecrawl_search_client.py # Firecrawl 搜索
│   │   │   │   ├── address_label_resolver.py  # 单链地址标签解析（onchain_address_label / onchain_exchange_wallet）
│   │   │   │   ├── label_enricher.py     # 陌生地址标签富化（写 onchain_address_label + 回填 transfer_log）
│   │   │   │   └── explorer_label_fetcher.py   # 区块浏览器标签抓取（eth/bsc/arbitrum/base/polygon）
│   │   │   ├── parsers/        # 响应解析器
│   │   │   ├── mapping/        # 映射逻辑 + 链接分类（taxonomy / classify_link）+ 代币赛道（sector）
│   │   │   ├── db/             # 数据库工具
│   │   │   └── utils/          # 通用工具
│   │   └── sql/                # SQL 模板
│   │       ├── core/           # 核心表（insert_asset, upsert_asset_source_map）
│   │       ├── biz/            # 业务表（doc_source_entry, onchain_*, tokenomics, unlocks, kol_*）
│   │       ├── src_cmc/        # CMC 数据源
│   │       ├── src_cg/         # CoinGecko 数据源
│   │       ├── src_dl/         # DeFiLlama 数据源
│   │       └── sys/            # 系统表（ingest_run）
│   │
│   └── workbench/              # Flask Web 工作台 + 调度器 + 部署配置（单容器）
│       ├── supervisord.conf    # 单容器多进程编排：gunicorn + scheduler + kol_daemon + watchdog
│       ├── gunicorn_config.py  # gunicorn 启动配置（读取 PORT 环境变量）
│       ├── app.py              # 主应用 + API 路由
│       ├── task_manager.py     # 后台任务管理器（Popen 实时流式输出）
│       ├── db_stats.py         # 数据库统计查询 + 进度计算 + 搜索（含合约地址搜索、赛道过滤）
│       ├── binance_market.py   # Binance Web3 市场数据 + 评分（套用分赛道权重）
│       ├── cmc_market.py       # CMC 市场数据（提取 platform.token_address 供跨源匹配）
│       ├── cross_market.py     # 多源交叉验证（按合约地址匹配）+ 每日推荐存档 + 赛道热力图
│       ├── derivatives_client.py # 5 家交易所衍生品客户端（资金费率/OI/成交）
│       ├── scheduler.py        # 定时调度器（APScheduler，替代 n8n 调度）
│       ├── scheduler_watchdog.py # 调度看门狗（30min 轮询关键 cron，超 18h 未 done 邮件告警+补跑）
│       ├── kol_daemon.py       # KOL 信号监控守护进程（30s 轮询）
│       ├── backtest_opportunities.py # 机会级回测（OBI-OPT-BACKTEST-001，基于 market_overview_snapshot）
│       ├── meme_risk.py        # Meme 风险标签规则引擎核心（compute_meme_risk）
│       ├── meme_lifecycle.py   # Meme 生命周期规则引擎核心（compute_lifecycle）
│       ├── ai_signal_analyzer.py # KOL 信号 AI 分析（链上子类型 enrich）
│       ├── brief_data_model.py # 早报数据模型
│       ├── ethbtc_market.py    # ETH/BTC 盘面技术面
│       ├── kol/                # KOL 信号监控模块
│       │   ├── db.py           # 数据库操作（博主/帖子/信号 CRUD）
│       │   ├── scraper.py      # 多平台抓取器（币安广场 Playwright）
│       │   ├── classifier.py   # AI 信号分类与结构化提取
│       │   ├── notifier.py     # 信号邮件提醒（含交叉验证数据）
│       │   ├── asset_match.py  # 币种匹配（关联 core.asset）
│       │   ├── routes.py       # Flask 蓝图（API 路由）
│       │   ├── runner.py       # 主流程编排（抓取→AI→匹配→告警）
│       │   └── sources/        # KOL 数据源（binance_cms / binance_square_news scraper）
│       ├── catalyst/           # 催化剂决策管道模块
│       │   ├── models.py       # CatalystItem / content_hash
│       │   ├── base.py         # BaseCatalystSource
│       │   ├── db.py           # 催化剂 DB 操作
│       │   ├── pipeline.py     # 摄入 upsert + 跨源/同源去重编排
│       │   ├── runner.py       # 管道编排
│       │   ├── linker.py       # 交易对/现金标签 → 资产关联（含 _CANONICAL_TOP_SYMBOLS 白名单）
│       │   ├── classify.py     # RuleEventClassifier
│       │   ├── grade.py        # G0 市场环境 / G1 分级
│       │   ├── resonance.py    # G2 共振
│       │   ├── second_order.py # G3 二阶受益
│       │   ├── fundamental.py  # G4 基本面
│       │   ├── technical.py    # G5 技术面
│       │   ├── signal.py       # G6 信号合成
│       │   ├── decision.py     # G7 AI 决策增强
│       │   ├── notifier.py     # 决策告警
│       │   ├── catalyst_trace.py # 信号追踪
│       │   ├── asset_filter.py # 资产过滤
│       │   ├── routes.py       # /api/catalyst 蓝图
│       │   └── sources/        # 催化剂数据源（binance_cms / binance_square_news 等）
│       └── templates/          # 前端页面
│           ├── index.html      # 仪表盘 + 币种查询 + 任务面板 + 投研分析 + 回测/赛道热力图
│           ├── research.html   # 一键投研笔记本页
│           └── kol.html        # KOL 信号监控面板
│
├── 测试报告/                   # 工单、验收报告、偏差分析等测试文档
├── 07_测试与验收/              # 诊断脚本与报告
├── Dockerfile                  # 工作台 Docker 镜像（构建上下文=仓库根，docker build . 即用此文件）
└── README.md                   # 本文件
```

---

## 配置

需要以下环境变量（`05_代码与脚本/scripts/.env` 文件）：

| 变量 | 说明 | 必填 |
|------|------|------|
| `DATABASE_URL` | PostgreSQL 连接串 | ✅ |
| `CMC_API_KEY` | CoinMarketCap API Key | ✅ |
| `COINGECKO_API_KEY` | CoinGecko API Key（支持逗号分隔多 key 轮替） | ❌ |
| `GITHUB_TOKEN` | GitHub Token（可选，提升 API 限流） | ❌ |
| `ETHERSCAN_API_KEY` | Etherscan API Key（可选，链上数据） | ❌ |
| `BSCSCAN_API_KEY` | BSCScan API Key（可选，链上数据） | ❌ |
| `ETHPLORER_API_KEY` | Ethplorer API Key（可选，持仓快照） | ❌ |
| `OPENAI_API_KEY` / `ARK_API_KEY` | LLM API Key（代币经济学提取 + AI 噪声清理 + AI 链接分类） | ❌ |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_TO` / `SMTP_FROM` | 邮件通知（解锁提醒 + 空头告警 + 调度失败告警），端口 465=SSL / 587=STARTTLS | ❌ |
| `PORT` | Web 监听端口：容器由 Zeabur 注入（默认 9999），本地 `python app.py` 默认 5000 | ❌ |
| `SCHEDULER_TIMEZONE` | 调度器时区，默认 `Asia/Shanghai` | ❌ |
| `SCHEDULER_ENABLED` | 调度器任务白名单（逗号分隔 key），空=全部启用 | ❌ |
| `SCHEDULER_LOG_DIR` | 调度器日志目录，默认 `/app/task_state/scheduler` | ❌ |
| `TREND_DROP_PCT` | 空头趋势跌幅阈值（%），默认 15 | ❌ |
| `UNLOCK_ALERT_DAYS` | 解锁提前提醒天数，默认 14（分赛道会覆盖） | ❌ |
| `WHALE_TRANSFER_MIN_USD` | Meme 大户转账告警阈值（美元），默认 100000 | ❌ |
| `MIN_NEW_ASSET_ID` | B2 新币水位线，只处理 asset_id >= 该值的新资产，老语料跳过 | ❌ |
| `KOL_POLL_INTERVAL` | KOL 监控轮询间隔（秒），默认 30 | ❌ |
| `KOL_ALERT_CONFIDENCE` | KOL 信号邮件告警置信度阈值（0~1），默认 0.8 | ❌ |

### 本地运行

```bash
cd 05_代码与脚本/workbench
pip install -r requirements.txt
playwright install chromium
python app.py
# 打开 http://localhost:5000
```

### Docker 部署

```bash
# 构建上下文 = 仓库根目录（Dockerfile 在根目录，COPY 路径 05_代码与脚本/...）
docker build -t crypto-workbench .
docker run -p 9999:9999 -e PORT=9999 -e DATABASE_URL=... crypto-workbench
```

> 容器内 `supervisord` 同时拉起 gunicorn（Web）、scheduler（定时任务）、kol_daemon（KOL 轮询）三个进程，**单容器即可完整运行，无需额外服务**。Web 端口读取 `PORT` 环境变量（Zeabur 自动注入，默认 9999）。

---

## 数据去重保证

- `ON CONFLICT DO UPDATE` 主键级去重
- `content_hash` UNIQUE 约束（文档内容级去重）
- `(asset_id, entry_url)` 唯一约束（文档入口）
- `(chain, tx_hash, contract_address, from_address, to_address)` 唯一约束（转账日志）
- Python 层 `seen.set()` 辅助去重
- URL 归一化处理

---

## 关键工程约束

- CoinGecko API 调用限 60 次/分钟
- Ethplorer API 调用限 0.5 次/秒（~30 次/分钟）
- DexScreener API 请求间隔 1.2 秒（~50 次/分钟）
- B2 深度爬取并发数 8 worker
- B2 自动循环单轮超时 30 分钟
- SPA 无头浏览器爬取 4 并发窗口，8 秒超时，HEAD 预检 8 秒
- SPA 回溯扫描 10 线程并发，每批 500 页
- 候选 SQL 必须包含 `dse.entry_id IS NULL` 或 `retro_scan_checked_at IS NULL` 避免重复处理
- 自动循环脚本 `entry_count == 0` 时终止
- 子进程使用 `Popen` + 双线程实时流式输出，避免日志缓冲卡住
- 线程池 `shutdown(wait=False)` 避免死锁
- 写入失败 `conn.rollback()` 重置事务，避免后续 SQL 被拒绝
- `discovered_from` 字段限制 VARCHAR(64)，URL 前缀需截断适配
- 单币按需提取（代币经济学/解锁）始终加 `--force` 覆盖已有数据，避免「已有数据」提前 return 导致无结果
- 代币经济学/解锁未命中 tokenomics.com 时，前端先弹网址输入框，用户未提供网址才走 AI 测算
- AI 测算解锁数据要求价格/市值/FDV 齐全，任一缺失直接报错、不调用 AI
- 衍生品资金面多交易所并行探测，结果 15 分钟 DB 缓存（`biz.asset_derivatives`）
- 鲸鱼行为流 / CEX 净流入不依赖预定义鲸鱼/交易所地址标签，改用「持仓快照变化 + 大额转账分级 + 交易所钱包种子」数据驱动方案
- 赛道规则（分类/评分/采集优先级/解锁预警）统一收敛在 `mapping/sector.py`，各脚本禁止重复硬编码

---

## 定时调度器（scheduler.py）

用 **APScheduler** 替代 n8n 的调度职责。n8n 原本的编排/调度/重试逻辑已被代码吸收（一键流水线 `run_*_pipeline.py`、自循环 `*_auto.py`、Web 工作台 `TaskManager`、`phase_watchlist_monitor.py`），n8n 只剩「到点把脚本踢起来」，由本调度器承担。

**职责**：
1. 按调度表定时启动 `scripts/bin` 下的脚本（调用方式与工作台 `TaskManager` 一致）。
2. 同一任务不重叠：`max_instances=1 + coalesce`，前一轮未结束则跳过新触发（脚本本身幂等，重叠也只是浪费资源）。
3. 子进程日志实时流式写入日志文件（也打到 stdout 便于 `docker logs` 查看）。
4. 子进程非零退出 → SMTP 邮件告警（复用 `SMTP_HOST/PORT/USER/PASS/TO/FROM`）。

**用法**：

```bash
python scheduler.py                 # 前台常驻
python scheduler.py --list          # 打印调度表
python scheduler.py --run-once cmc_pipeline   # 立即执行某个任务一次（测试/补跑）
```

**默认调度表**（编辑 `scheduler.py` 的 `SCHEDULE` 可调整）：

| 时间（Asia/Shanghai） | 任务 | 说明 |
|------|------|------|
| 每日 03:00 | CMC 一键流水线 | 数据源 |
| 每日 04:00 | DefiLlama 一键流水线 | 数据源 |
| 每周一 05:00 | CoinGecko 一键流水线 | 月配额 10k，低频 |
| 每日 05:30 | 链上持仓快照 | 每日单次 |
| 每日 06:00 | CMC/CG/DL 补充文档入口 | 自循环 |
| 每日 07:00 | 双源补充文档入口 | 自循环 |
| 每日 08:00 | 第三方评级/审计 + TGE/融资 | 自循环 |
| 每周一 08:30 | 链上异常事件（hacks） | — |
| 每 6 小时 | B2 深度文档发现 | 自循环 |
| 每日 09:00 | B3 SPA 无头浏览器爬取 | 自循环 |
| 每日 09:00 | 代币解锁数据采集（100 币） | tokenomics.com 爬取 |
| 每日 10:00 | B4 AI 噪声清理 | 自循环 |
| 每日 10:00 | 催化剂全链路（摄入→AI→thesis） | 每 12 小时 |
| 每日 08:30 | 每日早报快照 + 趋势 diff | 早报落库 |
| 每日 09:00 | 每日早报邮件发送 | AI 叙事 + HTML |
| 每日 06:30 | CM 链上指标 T-1 增量拉取 | CoinMetrics |
| 每日 07:00 | CM 链上指标入库验证 | 自动验证 |
| 周一三五 04:00 | OBM BTC 数据下载 | GitHub CSV |
| 周一三五 04:30 | OBM BTC 链上指标入库 | 长表 |
| 每 30 分钟 | 大额转账监控 + 解锁/空头/大户监控 | 跑到完/单次 |

**环境变量**（可选）：`SCHEDULER_TIMEZONE`（默认 `Asia/Shanghai`）、`SCHEDULER_ENABLED`（逗号分隔 key 白名单，空=全部）、`SCHEDULER_LOG_DIR`（默认 `/app/task_state/scheduler`）。

### B2 自动循环的停止机制（不会无限爬取）

`phase_b2_auto_loop.py` 是「定时启动 → 跑到没东西可爬 → 退出 → 等下一次定时」的模式，有 4 层停止保护：

1. **Pending 数量阈值（主要停止条件）**：每跑完一轮查询待爬数量，全部可爬类型的 pending 低于 **500 条**就自动停。
2. **最大轮数上限（安全兜底）**：最多跑 **200 轮**强制停，每轮 1000 条上限，总量最多 20 万条。
3. **单轮超时保护**：单轮最长 **30 分钟**，卡住了强制跳过继续下一轮，不会吊死。
4. **新币水位线**：只处理 `asset_id >= MIN_NEW_ASSET_ID` 的新资产，老的已成熟语料不会反复爬。

调度器每 6 小时踢一次 B2 自动循环，每次启动后自己跑到 pending < 500 或跑满 200 轮就退出，不会 24 小时不停爬。

### 调度看门狗（scheduler_watchdog.py）

`scheduler_watchdog.py` 是**独立于 scheduler.py 的常驻看门狗进程**（由 supervisord 托管），职责是兜底 scheduler 自身的异常（scheduler 卡死/崩溃导致关键任务不跑时，看门狗仍能告警+补跑）。

- **轮询**：每 30min 检查 `sys.task` 中关键 cron 白名单任务。
- **阈值**：任务超 **18h** 未完成（`done`）→ SMTP 邮件告警 + 自动补跑一次。
- **与 scheduler 区别**：scheduler 负责「到点踢脚本」，watchdog 负责「盯 scheduler 有没有正常踢」，二者职责互补，不是同一物。

### 机会回测（backtest_opportunities.py）

`backtest_opportunities.py`（工单 OBI-OPT-BACKTEST-001）：基于 `market_overview_snapshot` 中的 `opportunity_list`，回测各 `signal_type`（MVRV 回归 / 周期调制 / 复合 conviction 等）的命中率与 alpha，用于校准机会发现引擎权重。

- **与 KOL 回测区别**：`kol_backtest_batch.py` 回测的是 KOL 喊单信号（`kol_signal.backtest_*`），本脚本回测的是**机会级信号**（大盘引擎产出），二者对象不同。

---

## 数据覆盖与基础设施（09-01 复验，2026-09-15 同步更新）

> **2026-09-15 同步说明**：本次更新补入的代码现状与 README 偏差——催化剂决策管道全链路（G0–G7 + `/api/catalyst`）、多链（12 链）链上监控与地址标签体系、机会观察列表 / 长期尾部筛选 / 价格尖刺修复 / 赛道叙事资金流 ETL / DEX 趋势热度、调度看门狗（scheduler_watchdog，18h 阈值）与机会级回测（backtest_opportunities）。相关章节已同步，项目结构树已修正（catalyst/、kol/sources/、clients 多链客户端、迁移 SQL 至 fix_036）。

### 已接入前端的数据烟囱

| 数据 | 数据源 | 表 | 前端路由 | 状态 |
|------|--------|-----|---------|------|
| TVL（DeFi 总锁仓量） | DeFiLlama | 内嵌于 macro_market | 维度5 叙事榜 | ✅ 已展示（含绝对值+变化率） |
| GitHub 活跃度 | GitHub API | biz.github_repo_activity | /api/github/overview | ✅ 已接入 |
| 黑客/安全事件 | DefiLlama /hacks | biz.asset_hacks | /api/hack/feed | ✅ 已接入 |
| 融资轮次 | DefiLlama /raises | biz.asset_raises | /api/funding/rounds | ✅ 已接入（含数据截止日期） |

### CEX 地址覆盖与链上标签库

CEX 钱包种子库 `biz.onchain_exchange_wallet`（人工核验）+ 自动采集的地址标签库 `biz.onchain_address_label`（区块浏览器爬取 / CSV 导入）共同支撑 CEX 净流入计算。

**CEX 钱包种子（人工核验，`onchain_exchange_wallet`）**

| 链 | 地址数 | 主要交易所 | 备注 |
|----|--------|-----------|------|
| ETH | 13 | Binance(7), Coinbase(3), OKX(2), Huobi(1) | 完善 |
| BSC | 7 | Binance(3), Coinbase(2), OKX(2), KuCoin(1) | 09-01 补充 |
| TRON | 9 | Binance(5), OKX(2), Huobi(2) | 09-01 新增 |

**自动地址标签库（`onchain_address_label`，多标签 + confidence 排序）**

- 覆盖链：`eth` / `bsc` / `polygon` / `base` / `arbitrum` / `optimism` / `avalanche` / `solana` 等（随 `crawl_explorer_labels.py` / `import_explorer_label_csv.py` 持续扩充）。
- 标签类型：`exchange` / `smart_money` / `whale` / `mev_bot` / `market_maker` / `dex` / `bridge` / `project_team`。
- 唯一约束：`UNIQUE(address, chain, label_type, label_name)`；大小写敏感链 `{solana,tron,ton,sui,aptos}`。

### 待观察项

- **孤儿表**：`token_discovery_*` 等表在代码库中未发现（可能已清理），无需处置。
- **CEX 净流准确性**：BSC/TRON 地址补充后需重算净流验证量级合理性；`onchain_address_label` 自动标签库置信度 medium，需抽样核验后再提升为 high（见 `fix_and_import_labels.py`）。
- **标签富化覆盖**：`ENRICH_SUPPORTED_CHAINS={eth,base,polygon}` 仅 3 链开启运行时富化，其余链转账记录暂不自动补标签。

---

## 部署平台

- **数据库**：Zeabur PostgreSQL
- **Web 工作台 / 调度器 / KOL 监控**：共用**同一个 Docker 镜像、同一个 Zeabur 服务（单容器）**。容器入口 `supervisord -c /app/supervisord.conf` 一次性拉起三个常驻进程：

| 进程 | 命令 | 职责 |
|------|------|------|
| `gunicorn` | `gunicorn app:app --bind 0.0.0.0:$PORT` | Web 工作台（Flask API + 前端），端口读 `PORT`（默认 9999） |
| `scheduler` | `python /app/scheduler.py` | APScheduler 定时任务，到点提交到 TaskManager 队列 |
| `kol_daemon` | `python /app/kol_daemon.py` | KOL 信号监控守护进程（30s 轮询） |

- Web 与 scheduler 共享 `/app/task_state` 目录；调度器触发的脚本由 `TaskManager` 用 `Popen` 实时执行，日志可在 Web 工作台「任务面板」查看（等价于手动点「运行」）。
- 三个进程均 `autorestart=true`，挂掉自动拉起。
- 手动触发任务：Web 工作台任务面板，或 `python scheduler.py --run-once <key>`。
- **Zeabur 部署**：项目页「+ 添加服务」→ GitHub → 选同一仓库 `crypto-profile-collection` → 分支 `main` → 构建方式 **Dockerfile**（根目录 `Dockerfile`）→ 注入环境变量（`DATABASE_URL`、`CMC_API_KEY`、`COINGECKO_API_KEY`、`SMTP_*` 等，无需 `SERVICE_ROLE`）→ 重新部署。验证：进「日志」看 gunicorn / `[调度]` / kol_daemon 的启动输出，或「命令」执行 `python scheduler.py --list`。

> 早期版本曾用 `SERVICE_ROLE=web/scheduler` 把 Web 与调度器拆成两个 Zeabur 服务，现已统一为**单容器 supervisord 编排**，`SERVICE_ROLE` 已废弃，也不再需要单独建调度服务。

---

## License

MIT
