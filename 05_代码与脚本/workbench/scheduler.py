"""
定时调度器：用 APScheduler 按 cron 表达式触发采集任务，提交到 TaskManager 统一执行。

设计：
  - 调度器只负责「到点提交任务」，不直接执行脚本
  - 任务执行、日志、状态全由 TaskManager 统一管理（工作台可查）
  - 同一任务不重叠：提交前检查是否已有同名任务在 running/pending，有则跳过
  - 失败告警：SMTP 邮件（复用 SMTP_* 环境变量）

用法：
    python scheduler.py                 # 前台常驻
    python scheduler.py --list          # 打印调度表
    python scheduler.py --run-once <key>  # 立即提交某个任务一次（测试/补跑）

环境变量（均可选）：
    SCHEDULER_TIMEZONE  时区（默认 Asia/Shanghai）
    SCHEDULER_ENABLED   逗号分隔的 key 白名单，空 = 全部启用
    SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / SMTP_TO / SMTP_FROM  失败邮件告警
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

# 复用 task_manager 的状态/日志路径和文件锁工具
if os.path.exists("/app/scripts/bin"):
    _DEFAULT_STATE_DIR = Path("/app/task_state")
else:
    _DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "task_state"

STATE_DIR = Path(os.getenv("SCHEDULER_LOG_DIR") or _DEFAULT_STATE_DIR)
STATE_DIR.mkdir(parents=True, exist_ok=True)

# 把 workbench 目录加入 path，直接 import task_manager 的工具函数
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 把 scripts/src 加入 path（crypto_research 包）
# 容器内路径 /app/scripts/src，本地为 ../../scripts/src
if os.path.exists("/app/scripts/src"):
    _SCRIPTS_SRC = Path("/app/scripts/src")
else:
    _SCRIPTS_SRC = Path(__file__).resolve().parent.parent / "scripts" / "src"
if str(_SCRIPTS_SRC) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_SRC))

from task_manager import (  # noqa: E402
    LOG_DIR,
    ORPHAN_ON_RESTART_ERROR,
    STATE_FILE,
    WORKER_SCRIPTS_DIR,
    _append_log,
    _get_db,
    _insert_task,
    _load_task,
)

import uuid  # noqa: E402

TZ = os.getenv("SCHEDULER_TIMEZONE", "Asia/Shanghai")

# 调度表：(key, cron, script, args, 说明, category)
# cron 为 5 段式（分 时 日 月 周）。
# ⚠️ 周字段（第 5 段）必须用英文名（mon/tue/…/sun）：APScheduler 的 CronTrigger 是
#    0=周一、1=周二…（非标准 cron 的 0=周日），用数字会整体错位一天（2026-10-02 已修 7 处）。
# category: core(默认) / chain(链上重任务) / monitor(监控)
SCHEDULE: list[tuple[str, str, str, list[str], str, str]] = [
    # ═══ 数据源流水线 ═══
    ("cmc_pipeline", "0 3 * * *", "run_cmc_pipeline.py", [], "CMC 一键流水线（每日）", "core"),
    ("dl_pipeline", "0 4 * * *", "run_dl_pipeline.py", [], "DefiLlama 一键流水线（每日）", "core"),
    ("cg_pipeline", "0 5 * * mon", "run_cg_pipeline.py", [], "CoinGecko 一键流水线（每周一，月配额 10k）", "core"),

    # ═══ 链上快照（每日运行；长尾由 batch 内「最近采集日」旋转跨日覆盖）═══
    # P2-1: 从早高峰(05:30-07:00)挪到午后(14:00-15:00)削峰；持仓数据慢变，午后跑不影响
    #       早间 long_tail/meme_risk/lifecycle 消费"最新快照"。
    # OBI-OPT-SNAPSHOT-FRESHNESS X3（2026-09-27）：原隔日（`1,3,5` / `2,4,6`）令每条链天然
    #       滞后 1–2 天；改每日，并把四链错峰到 14:00 / 14:20 / 14:40 / 15:00（避免 RPC 并发挤兑）。
    #       单轮 `--limit` 保留：无界「跑到完」会把 chain 并发槽位饿死（史实见下方 L148 注释）；
    #       长尾不再靠放大 limit，而由 phase_chain_holder_batch 的
    #       「最近采集日 ASC NULLS FIRST」排序跨日轮转覆盖。
    # ⚠️ 超时 45s → 90s（2026-10-03 处置）：免费持币 API（ethplorer/binplorer/blockscout）对
    #       容器出口 IP 的响应已劣化到 ~40-50s（本地直连仍 <1s，容器 45s 超时临界被整轮杀灭；
    #       10-01/10-02 全链 0 快照即此）。实测容器 90s 超时单币可成功。配合
    #       phase_chain_holder_batch 的连续失败熔断（--max-consec-fail 20）与 scrape 直连修复
    #       （去掉每子进程连接池退出 20s 空耗），单轮仍可落在 12h 硬超时内。
    ("chain_holder_snapshot_bsc", "0 14 * * *", "phase_chain_holder_batch.py", ["--chains", "bsc", "--limit", "1200", "--delay", "0.3", "--timeout", "90"], "链上持仓快照 - BSC 链（每日 14:00，单轮上限 1200 防超时；长尾跨日轮转）", "chain"),
    ("chain_holder_snapshot_eth", "20 14 * * *", "phase_chain_holder_batch.py", ["--chains", "eth", "--limit", "1200", "--delay", "0.3", "--timeout", "90"], "链上持仓快照 - ETH 链（每日 14:20，单轮上限 1200 防超时；长尾跨日轮转）", "chain"),
    # ⚠️ 2026-10-07 拆分：原 `base,arb` 合并在**同一任务**里顺序处理（base 在前）。
    #   base 待采 1328 > limit 800，恒先跑；当 Base Blockscout 对容器出口劣化到 ~58s/币
    #   （10-05/10-06 实测）时，base 单链就吃满 12h 硬超时 → arb **永远轮不到**，
    #   造成 arbitrum 连续 3 天无快照（10-04 后断更），而 base 因先跑仍新鲜。
    #   改为一链一任务后，两条链各自独立提交、独立占用 chain 槽位：base 超时被收割也不会
    #   再吞掉 arb 的轮次（arb 在其后排队，base 结束/被杀即开跑）。与 bsc/eth/solana
    #   的既有「一链一任务」形态一致。
    ("chain_holder_snapshot_base", "40 14 * * *", "phase_chain_holder_batch.py", ["--chains", "base", "--limit", "800", "--delay", "0.3", "--timeout", "90", "--workers", "3"], "链上持仓快照 - Base 链（每日 14:40，并发 3× 缓减 Blockscout 58s/币劣化，单轮上限 800 防超时）", "chain"),
    ("chain_holder_snapshot_arb", "50 14 * * *", "phase_chain_holder_batch.py", ["--chains", "arb", "--limit", "800", "--delay", "0.3", "--timeout", "90", "--workers", "3"], "链上持仓快照 - Arbitrum 链（每日 14:50，并发 3× 缓减 Blockscout 劣化，单轮上限 800）", "chain"),
    ("chain_holder_snapshot_solana", "0 15 * * *", "phase_chain_holder_batch.py", ["--chains", "solana", "--limit", "300", "--delay", "0.5", "--timeout", "60"], "链上持仓快照 - Solana 链（每日 15:00，单轮上限 300 防超时；长尾跨日轮转）", "chain"),
    ("contract_security_scan", "0 8 * * *", "phase_chain_contract_security.py", ["--limit", "100"], "合约安全扫描 - GoPlus/RugCheck（每日 100 币）", "chain"),
    ("meme_risk_daily", "30 8 * * *", "phase_meme_risk_labels.py", ["--limit", "100"], "Meme 五维风险标签（每日 08:30）", "core"),
    ("lifecycle_daily", "0 9 * * *", "phase_meme_lifecycle.py", ["--limit", "300"], "资产生命周期（meme+非meme，每日 09:00，catalyst 池优先）", "core"),
    ("insider_cluster_weekly", "30 4 * * mon", "phase_chain_insider_clusters.py", ["--limit", "9999"],
     "Meme insider 钱包聚类 - Solana（每周一 04:30，RugCheck /report）", "chain"),

    # ═══ MEME 调度补齐（2026-09-11，方案 A）═══
    ("chain_coverage_daily", "30 7 * * *", "phase_build_chain_coverage.py", [],
     "链覆盖状态声明（每日 07:30，须在 holder snapshot 07:00 后）", "core"),
    ("meme_dex_trending_daily", "30 9 * * *", "phase_dex_trending_heat.py", ["--limit", "200"],
     "Meme DEX 热搜/趋势补全（每日 09:30，GeckoTerminal+DexScreener）", "core"),
    ("meme_holder_qualitative_daily", "0 10 * * *", "phase_meme_holder_qualitative.py", ["--limit", "100"],
     "Meme 降级定性持仓活跃度（每日 10:00，可选）", "core"),

    # ═══ 每日数据同步/矫正总调度（串起所有同步/对齐/去重/兜底任务，按依赖顺序执行）═══
    ("data_sync_daily", "30 6 * * *", "run_data_sync_daily.py", [],
     "每日数据同步/矫正总调度（赛道→去重→文档入口→第三方→supply对齐→diff→链接重标→解锁→KOL回测）", "core"),

    # ═══ 每周专项 ═══
    ("third_party_hacks", "30 8 * * mon", "phase_b2_third_party_hacks.py", [], "链上异常事件采集（每周一）", "core"),
    # 刀2 复验 47bcb4d §五 #5：biz.signal_type_calibration 原为一次性快照，只能人工重跑，
    # 校准窗口随样本陈旧失真（macro_market 按 window_end DESC 取最新窗口消费）。
    # 纳入周级重算：周日 05:00 北京，避开每日早高峰（data_sync_daily 06:30）。
    # 落表键 (signal_type, horizon_days, window_end) 幂等，重跑不产生重复行。
    # ⚠️ day_of_week 必须用名称：APScheduler 的 CronTrigger 是 0=周一（非标准 cron 的 0=周日），
    #    原写法 "0 5 * * 0" 实际跑在周一，与「周日」意图错位一天（已于 2026-10-02 修）。
    ("signal_type_calibration_weekly", "0 5 * * sun", "run_signal_type_calibration_backtest.py",
     ["--days", "30"], "signal_type 回测校准周级重算（每周日 05:00，写入 biz.signal_type_calibration）", "core"),

    # ═══ 投研结论前向跟踪（P4，2026-09-27）═══
    # 方案：04_架构与代码方案/投研页三档确定性可落地方案_2026-09-27.md §1.3/§5。
    # biz.research_thesis 此前无任何前向收益链路 → 三档闸门阈值无数据可校准。
    # 每日 07:50 回填 as_of+7/30/90 到期行的前向收益（幂等，含现成的 asset_market_daily 06:15 ETL 之后）。
    ("thesis_forward_backfill", "50 7 * * *", "backfill_thesis_forward_track.py", [],
     "投研结论前向跟踪回填 T+7/30/90 收益（每日 07:50，写入 biz.thesis_forward_track）", "core"),

    # ═══ 早报机会清单前向追踪（W-13，2026-09-27）═══
    # 机会清单此前只在 payload JSON，无独立持久化 →「W-03 改了排序是否真的提升指导意义」
    # 无数据可答。build_daily_brief 已落 biz.opportunity_snapshot，本任务每日回填到期行的
    # T+1/T+7 前向收益；积累后按 calibration_gate 分组比较收益（周报 SQL 见脚本头注释）。
    # 07:55 排在 thesis_forward_backfill(07:50) 与 asset_market_daily 06:15 ETL 之后。
    ("opportunity_outcome_backfill", "55 7 * * *", "backfill_opportunity_outcome.py", [],
     "机会清单前向收益回填 T+1/T+7（每日 07:55，写入 biz.opportunity_snapshot）", "core"),

    # ═══ 投研数据提取 ═══
    # P1-1: CMC 行情快照每日 3 次（04/12/20 UTC），防单日采集失败导致快照缺口
    # 脚本内建失败重试 3 次（指数退避），多时段 + 重试 = 单日零缺漏
    ("cmc_quote_snapshot", "0 4,12,20 * * *", "ingest_cmc_quote_snapshot.py", ["--top", "10000"], "CMC 行情快照（每日3次 04/12/20 UTC，全量映射资产，内建重试）", "core"),
    # A 补：快照缺口自检 + 自动回填（每天 09:00 检查最近 3 天，低于 7000 行用 historical API 自动补）
    ("cmc_snapshot_gap_check", "0 9 * * *", "check_cmc_snapshot_gap.py", ["--days", "3", "--threshold", "7000", "--apply", "--batch-size", "100"], "CMC 快照缺口自检+自动回填（每日检查，historical API 兜底）", "core"),
    ("etl_asset_market_daily", "15 */6 * * *", "etl_asset_market_daily_from_cmc.py", [], "行情快照→日级 ETL（每 6 小时，全量回填，CMC 快照后）", "core"),
    ("sync_core_supply", "20 */6 * * *", "sync_core_supply_from_cmc.py", ["--sync"], "主表 supply/市值对齐 CMC（每 6 小时，ETL 后）", "core"),
    # P0-2: 删除 daily_diff_summary 独立调度（已在 data_sync_daily 中运行一次）
    # ("daily_diff_summary", "30 */6 * * *", "daily_diff_generator.py", [], "每日 diff 变化榜（每 6 小时，ETL 后）——已移入 data_sync_daily", "core"),
    # 兜底（2026-09-29，诊断_变化榜数据卡09-27）：`data_sync_daily` 以「关键任务失败 →
    # 整跑失败」的串行模型运行，一旦前置关键任务（如 `资产同名去重` 撞锁）失败，排在后面的
    # `每日 diff 变化榜` 就被连累不执行（实测 09-28 22:30 UTC 那次即此）。虽然子任务隔离
    # （df4444f）已消除 break，仍加一条与 data_sync_daily 解耦的兜底：每日 08:05（ETL 06:15
    # 与日同步 06:30 之后、早报快照 08:30 之前）幂等重生成一次（ON CONFLICT DO NOTHING）。
    # 榜单数据源（2026-10-12 起）：每日变化榜改用币安 USDT 永续日线，须先物化当日
    # 日线 + 刷新「币安可交易池」。排在 08:05 的 diff 兜底之前，早报快照（08:30）前就绪。
    ("binance_daily_refresh", "0 8 * * *", "refresh_binance_daily.py", [],
     "币安日线物化 + 可交易池刷新（变化榜数据源，每日 08:00）", "core"),
    ("daily_diff_fallback", "5 8 * * *", "daily_diff_generator.py", [],
     "每日变化榜兜底（每日 08:05，ETL/日同步后，幂等；防日同步关键任务失败连累）", "core"),
    ("social_heat_batch", "0 8 * * *", "phase_c_social_heat_batch.py", ["--limit", "500", "--delay", "0.5", "--timeout", "60"], "社交热度批量采集（每日 08:00，早报快照前就绪）", "core"),
    # 错峰（2026-09-29 告警收敛）：原 `30 */6` 与 `data_sync_daily`（`30 6`，其内部
    # 「资产同名去重」会 DELETE core.asset、级联 ~42 张 FK 子表）**同 06:30 起跑**，
    # 本任务（写 `biz.asset_derivatives`，是 core.asset 的 FK 子表）持续 ~12min 持锁，
    # 让去重等锁超时 → 整条日同步 failed → 反复告警。改 `5 */6`（06:05 起跑、约 06:17 完成，
    # 与 06:30 的去重错开）。universe 只依赖 core.asset.market_cap_rank，不依赖同窗 ETL，错峰无副作用。
    ("derivatives_batch", "5 */6 * * *", "phase_derivatives_batch.py", ["--limit", "200", "--delay", "0.2"], "衍生品资金面批量采集（每 6 小时 top 200；错峰 06:05 避开日同步去重撞锁）", "core"),

    # ═══ CoinGlass V4 数据接入（工单_CoinGlass_V4接入_按优先级_2026-09-28.md）═══
    # 红线：**仅新增，不改既有链路**（binance fapi / biz.asset_derivatives 原样保留）。
    # 额度纪律：HOBBYIST 全局限 30 req/min，三个作业统一串行 + min_request_gap=2.5s
    #   （≈24 req/min），故**必须错峰**且单轮 ≤25 min（远小于容器寿命 ≈74.6 min）；
    #   与 scan_daemon 的 coin-list（5 min 一轮 ≈0.2 req/min）共享额度仍留 6 req/min 余量。
    # CGV4-002：4h 爆仓历史**日频增量**（复活通路——脚本早已落地但从未挂过调度，
    #   导致 biz.liquidation_history 只在 2026-09-28 被手动全量回填过一次）。
    #   ⚠️ 日频**不得**用 --resume：游标语义是「已覆盖到 done_through」，日频复用会永久跳过
    #   （--days 7 窗口仅需覆盖「相邻两轮之间的新增桶」+ 一周失败冗余；@4h 单请求即覆盖全窗口，
    #   请求数与 --days 无关，缩小窗口只为压低无谓写放大）。
    ("coinglass_liq_history_binance", "10 1 * * *", "phase_backfill_liq_history.py",
     ["--scope", "binance", "--interval", "4h", "--days", "7"],
     "CoinGlass 爆仓历史-单所 Binance（每日 01:10，4h 分段增量）", "core"),
    ("coinglass_liq_history_all", "10 2 * * *", "phase_backfill_liq_history.py",
     ["--scope", "all", "--interval", "4h", "--days", "7"],
     "CoinGlass 爆仓历史-多所聚合（每日 02:10，4h 分段增量）", "core"),
    # CGV4-003：跨所衍生品快照（OI 聚合/分所/币本位 + 各所资金费率）→ biz.coinglass_derivatives_snapshot。
    #   当前定位「跨所备用/对账源」：只入库、不改既有 Binance fapi / biz.asset_derivatives 链路。
    #   资金费率 1 次拉全（1900+ 币）；OI 每币 1 次 ⇒ ≈528 请求 ≈22 min。多空比默认不采
    #   （既有决议走 Binance 免费端点，--with-ls 可显式开启）。
    #   消费侧下一步：等 2–3 天数据积累后跑 scripts/bin/phase_audit_coinglass_vs_binance.py
    #   对账，再决定是否并行注入。
    ("coinglass_derivatives_snapshot", "10 3 * * *", "ingest_coinglass_derivatives.py",
     ["--limit", "600"],
     "CoinGlass 跨所衍生品快照（每日 03:10，OI 聚合/分所/币本位 + 各所资金费率）", "core"),
    # Binance 多空比日频采集 → biz.long_short_ratio（period='1d'）→ 每日变化榜「多空比榜」。
    #   Binance 免费 /futures/data/*（本轮实测可通，未被 418 封），Top 150 × 3 端点 ≈ 15 min；
    #   03:20 错开 coinglass 03:10、早于 data_sync_daily 06:30（内含 daily_diff 生成）。
    ("binance_lsr_daily", "20 3 * * *", "ingest_binance_lsr.py", [],
     "Binance 多空比日频采集（每日 03:20，Top 150 USDT 永续 × 大户持仓/账户/全体）", "core"),
    # SCAN-LIQ-DEPTH-001 阶段 A：盘口深度历史**日频保鲜** → biz.orderbook_depth_history。
    #   ⚠️ 与 CGV4-002 同一教训：只落地脚本不挂调度 = 通路没心跳 ⇒ 回填当天即停更。
    #   ⚠️ 日频**不得**用 --resume（游标语义会让日频永久全跳过，同爆仓回填）。
    #   单轮 ≈294 请求 ≈12 min；错峰 04:10（前三条 01:10/02:10/03:10 各 ≤22 min，已完成）。
    #   ⚠️ range 格式敏感（1.0 静默空集）——由客户端 `_norm_range()` 兜底，CLI 无需特判。
    ("coinglass_ob_depth", "10 4 * * *", "phase_backfill_ob_depth.py",
     ["--scope", "binance", "--interval", "4h", "--days", "7", "--range", "1"],
     "CoinGlass 盘口深度历史-单所 Binance（每日 04:10，±1% 挂单深度 @4h）", "core"),
    # 爆仓极值日窗口覆盖层（fix_088，2026-10-03 投研结论落地）：BTC/ETH 日频爆仓环境 +
    # 可行动窗口 → biz.liq_daily_regime，供早报/告警环境段只读展示。
    # 自刷新输入（币安 1d K线 + CoinGlass @1d 爆仓，~6 次请求）；05:30 错开 01-04 点
    # CoinGlass 作业、早于早报快照 08:30。
    ("liq_daily_regime", "30 5 * * *", "build_liq_daily_regime.py", [],
     "爆仓极值日窗口覆盖层（每日 05:30，BTC/ETH 日频 regime → biz.liq_daily_regime）", "core"),
    # ETF 资金流日频入库（每日 06:00 + 12:00 北京，早于早报快照 08:30；cryptoetf.today 为 T+1 更新）
    # 此前该 ingest 未注册调度，导致 biz.etf_flow_daily 停留在旧日期（早报 ETF 数据滞后）
    # 双跑（2026-09-18 审计 F3）：上游 T-1 数据发布偏晚（实测 09-17 数据在 09-18 09:35 北京仍未发布），
    # 06:00 首跑 + 12:00 补跑，配合增量回补（F2）在上游补数后自动修正，避免占位 0 固化。
    ("ingest_cryptoetf_flow", "0 6,12 * * *", "ingest_cryptoetf_flow.py", [], "CryptoETF 日频资金流入库（每日双跑，全资产增量）", "core"),
    ("tokenomics_extract_batch", "30 9 * * *", "phase_c_extract_tokenomics_auto.py", ["--batch-size", "20", "--max-rounds", "50"], "代币经济学批量提取（每日）", "core"),
    ("whitepaper_summary_extract", "0 10 * * *", "extract_whitepaper_summary.py", ["--all", "--limit", "20"], "白皮书结构化摘要提取（每日 20 份，需 LLM）", "core"),
    ("token_unlocks_batch", "0 7 * * *", "phase_chain_token_unlocks_batch.py", ["--limit", "100", "--delay", "0.2", "--timeout", "40"], "代币解锁数据采集（每日 07:00，早报快照前；提速+失败率阈值）", "core"),
    # 稳定币总供给（DeFiLlama stablecoins.llama.fi 免费源）——此前未注册调度，表恒空（2026-09-15 P1）
    ("stablecoin_supply_daily", "45 5 * * *", "ingest_stablecoin_supply.py", [], "稳定币总供给日频采集（DeFiLlama 免费源，补齐缺失日期）", "core"),
    ("github_activity", "0 11 * * *", "collect_github_activity.py", ["--limit", "50"], "GitHub 仓库活跃度采集（每日 50 个仓库）", "core"),

    # ═══ NotebookLM 精选（默认不启用，需消耗 LLM 配额，手动打开）═══
    # ("notebooklm_curate_batch", "0 12 * * *", "curate_notebooklm.py", ["--batch", "20"], "NotebookLM 精选批量（每日 20 个资产，需 LLM）", "core"),

    # ═══ 文档深度爬取 ═══
    # P1-3: B2 深度文档发现降频为每日（非实时需求）
    ("b2_auto_loop", "0 3 * * *", "phase_b2_auto_loop.py", [], "B2 深度文档发现（每日凌晨 3 点，非实时）", "core"),
    ("spa_browser_crawl_auto", "0 9 * * *", "phase_b2_spa_browser_crawl_auto.py", [], "B3 SPA 无头浏览器爬取", "core"),
    ("b2_ai_noise_clean_by_asset_auto", "0 10 * * *", "phase_b2_ai_noise_clean_by_asset_auto.py", [], "B4 AI 噪声清理（按资产）", "core"),

    # ═══ 监控告警 ═══
    # chain_transfer_monitor_auto 已迁移为常驻守护进程（supervisord），
    # 不再占用 chain 并发槽位，scheduler 不再调度，避免每天 5 小时级任务饿死其他 chain 任务
    # ("chain_transfer_monitor_auto", "*/30 * * * *", "phase_chain_transfer_monitor_auto.py", [], "大额转账监控（跑到完）", "chain"),
    # watchlist_monitor 已迁移到 scan_daemon 常驻进程（30min 轮询），scheduler 不再调度
    # ("watchlist_monitor", "*/30 * * * *", "phase_watchlist_monitor.py", [], "解锁/空头/大户监控（单次）", "monitor"),
    ("binance_bapi_health", "0 9,21 * * *", "binance_bapi_healthcheck.py", [], "Binance bapi 存活探测+失败邮件告警（每日2次）", "monitor"),
    # 标签富化积压提醒（2026-09-29）：monitor_auto 云端只收集不爬取（服务器 IP 被 Cloudflare 拦），
    #   爬取靠本地 backfill_enrich_labels 手动跑——此前该提醒脚本从未挂调度，富化断供 11 天无人知晓
    #   （标签库 09-18 后零新增，积压 5,878 陌生地址静默）。每日 10:00 查积压，超 500 发邮件。
    ("enrich_reminder", "0 10 * * *", "enrich_reminder.py", [],
     "链上标签富化积压提醒（每日 10:00，陌生地址>500 发邮件，只查 DB 不爬取）", "monitor"),
    # 扩容就绪检查（2026-10-13）：实盘达标（Tier1/Tier2）才允许加资金，达标即邮件通知，
    #   tier 跃迁去重（biz.scale_ready_state），未达标静默。样本以天计，每 6h 足够。
    ("scale_readiness", "30 */6 * * *", "scale_readiness.py", ["--alert"],
     "扩容就绪检查（每6h，达标即邮件通知，tier 跃迁去重）", "monitor"),

    # ═══ 链上净流因子（P0 数据利用 2026-09-29）═══
    # 资产×小时交易所净流聚合（读侧 union 归因，与 onchain_alert 页同口径）。
    # 幂等 upsert（不含进行中的当前小时，错过窗口下轮自动补齐）；
    # 消费者 JOIN core.asset 取 symbol（早报评分/扫描池/catalyst 验证后续接入）。
    #
    # 回看窗 168h 而非 6h（2026-10-01 修复）：transfer_log 迟到写入是常态，实测 14d
    #   延迟分布 6~24h 11.8% / 24~72h 2.4% / >72h 2.1%。窗口只有 6h 时，凡迟到 >6h
    #   的转账永远落在后续任何一次窗口之外 ⇒ 留下永久低覆盖小时（当时 336 小时里
    #   202 个覆盖 <90%，整体仅 76.8% 成交量）。放宽到 7d 后迟到行可被后续窗口自愈。
    ("onchain_netflow_factor", "20 * * * *", "backfill_netflow_factor.py", ["--hours", "168"],
     "资产净流因子小时聚合（每小时 :20，回看 7d 幂等 upsert，覆盖迟到写入）", "core"),
    # 每日深修复：回看 30d 重算，兜住 >7d 才入库的极端迟到行（避免累积成静默缺口）。
    ("onchain_netflow_repair", "40 4 * * *", "backfill_netflow_factor.py", ["--hours", "720"],
     "资产净流因子每日深修复（回看 30d 重算，兜 >7d 极端迟到行）", "core"),
    # 净流异动告警（2026-10-07 剂量-反应回测落地）：
    #   「单日净流 ≥5% 市值」= 事件日级（上币/解锁/迁移/巨鲸异动），次日大概率跑输 BTC ≈2%，
    #   语义 = 异动提示 + 「次日勿追高」风控，不做多空断言。每 30 分钟扫描 24h 窗口，
    #   同资产 24h 冷却（biz.netflow_alert_log 留痕去重）。需净流因子先回填（:20 之后跑）。
    # ⚠️ 2026-12-03 已停用（用户反馈「🌊 净流异动」邮件无用，要求停发）：
    #   取消调度 scan_netflow_alert.py，不再发邮件/不再写冷却表。脚本与 biz.netflow_alert_log
    #   均保留，日后如需恢复，取消下面两行注释即可（冷却表历史记录仍在）。
    # ("netflow_alert", "*/30 * * * *", "scan_netflow_alert.py", ["--window-hours", "24"],
    #  "净流异动告警（24h 窗口，≥1%市值关注/≥5%事件日级，24h冷却；每 30 分钟）", "core"),
    # seed_exchange_wallets 已弃用（2026-08-28），由 collect_exchange_wallets 替代
    # ("seed_exchange_wallets", "0 3 * * 1", "seed_exchange_wallets_auto.py", [], "交易所钱包地址自动采集（每周一）", "core"),
    # P0-2 修复：净流轴从仅 ETH 扩展到 ETH+BSC+TRON
    # 03:40：与 cmc_ohlcv_weekly(03:30) 错峰，避免同分钟争 core 槽位（03:50 已被 perf_from_market_daily 占用）
    ("collect_exchange_wallets", "40 3 * * mon", "collect_exchange_wallets.py", ["--chains", "eth,bsc,tron", "--sources", "community,ethplorer", "--apply"], "CEX 地址分级收集-社区源+快照标签（每周一，社区库更新慢）", "core"),

    # ═══ KOL 信号监控（已迁移到 kol_daemon.py 常驻进程，scheduler 不再兜底，避免重复抓取）═══
    # ("kol_monitor_fallback", "*/5 * * * *", "kol_monitor_run.py", ["--run-once"], "KOL 信号监控兜底", "core"),

    # ═══ 催化剂模块 ═══
    # P1-2/P1-6: 摄入+AI+thesis 每12h（DeepSeek 额度有限），决策管道慢通道每4h
    # 快通道（原每15分钟）已迁移为独立常驻进程 catalyst_fast_daemon（supervisord 管理）
    ("catalyst_run_all", "0 */12 * * *", "catalyst_run_all.py", [], "催化剂全链路：摄入→AI预处理→thesis重生（每 12 小时）", "core"),
    # 交易所上新公告（2026-10-16 数据源诊断补口）：原催化剂源 source_url 域 99.8% 来自
    #   币安（KOL 二手转述），**零外部交易所源**。OKX/Bitget/Bybit 公告为一手/免费/免 key/
    #   分钟级/标题自带 symbol（可经 linker 直接落 asset_id，实测归属率 83%）。
    #   对时延敏感，故独立每 30 分钟调度（catalyst_run_all 的 12h 全源摄入太慢）；
    #   只打 3 个轻量端点，压力可忽略。⚠️ 服务器需 git pull + 重启 supervisor 才生效。
    ("exchange_announcements", "*/30 * * * *", "ingest_exchange_announcements.py", [], "交易所上新公告（OKX/Bitget/Bybit，每 30 分钟）", "core"),
    # P1-6: 决策管道慢通道独立调度（4h 一次，仅跑二阶展开+G3G5+巡检，不消耗 LLM 额度）
    ("catalyst_slow_pipeline", "30 */4 * * *", "phase_catalyst_pipeline.py", ["--slow"], "催化剂决策管道慢通道（每 4 小时）", "core"),
    # 审计 2026-09-29 P2-3：重大事件此前只随慢通道（4h）/catalyst_run_all（12h）/快 daemon 发送，
    #   快 daemon 间歇失效时事件排队数小时（实测 XLM 8.6h）。独立高频兜底：每 30 分钟只读候选 +
    #   原子去重（同资产 24h + 发送锁），不会重复发信，把时延上限压到 ~30min。
    ("catalyst_major_events", "*/30 * * * *", "send_major_events.py", [], "重大事件通道·低时延兜底（每 30 分钟）", "core"),
    # 催化剂周报：概览+A级清单，自然周去重，每周一 09:00 发送
    ("catalyst_weekly_report", "0 9 * * mon", "send_catalyst_weekly.py", [], "催化剂周报（每周一 09:00）", "core"),
    # 审计 2026-10-02 P0-1：catalyst_outcome 自 2026-09-18 起停摆 15 天（9/18 后 26,441 条信号
    #   回填率 0%）——根因是 collect_catalyst_outcome.py 从未注册调度（结果回流层无任何定时任务）。
    #   该脚本幂等：只结算未结算的 (catalyst_id, asset_id)，7d/14d 窗口走 daily 推进，重复跑无害。
    #   频率选 4h 对齐慢通道节奏（窗口 4h/24h/72h 天然按此推进），错峰 :15 避开 slow 的 :30 槽位。
    # 2026-12-12 P0-1 OOM 修复：连续 4 次（12-11 12:15/16:15/20:15 + 12-12 00:15）exit -9，
    #   日志卡在"预加载 K线/CMC/日频..."——根因是脚本全量 fetchall 预加载
    #   389 万行 1h K线 + 265 万 CMC + 84 万日频撑爆容器内存（同期其它任务全 done，排除部署重启）。
    #   加 --limit 800 分批（实测 12 符号/13.9 万行/16 秒结算 400，无 OOM），每 4h 消化一批；
    #   pending 队列按 created_at ASC 稳定推进，积压会逐轮收敛，不再触发 OOM。
    ("catalyst_outcome_collect", "15 */4 * * *", "collect_catalyst_outcome.py", ["--limit", "800"], "催化剂结局结算（outcome 回填·分批 limit800 防 OOM，每 4 小时）", "core"),
    # 审计 2026-10-02 P1-3：catalyst_calibration 21 行窗口全部锁死在 2026-09-11~09-18 ——
    #   根因是 calibrate_catalyst_weights.py 从未注册调度（校准表只在手工/一次性跑过）。
    #   周级重算：依赖 outcome（已由 catalyst_outcome_collect 保证持续回流），周日 05:00 错峰
    #   signal_type_calibration_weekly（同样周日 05:00，改到 05:30 避免同分钟争 core 槽位）。
    ("catalyst_calibration_weekly", "30 5 * * sun", "calibrate_catalyst_weights.py", [], "催化剂权重校准周级重算（每周日 05:30，2026-10-02 P1-3 补注册）", "core"),

    # ═══ 大盘早报邮件 ═══
    ("daily_brief_email", "0 9 * * *", "send_daily_brief.py", [], "每日大盘早报邮件发送（09:00，在 snapshot 之后）", "core"),
    # 盘面变化与触发：替代静态「大盘定调」读数，只报变化量+阈值触发+真实 T+1 兑现
    # （情绪/结构/周期/温度计日常读数 116~546 天回测无前瞻力，已剔除；DXY20d/稳定币30d/温度计≥90 仅跨阈触发）
    ("market_change_digest", "5 9 * * *", "send_market_change_digest.py", [],
     "盘面变化与触发汇总邮件（09:05，信号池变化/T+1兑现/宏观与稳定币阈值/异动）", "core"),
    # 系统体检告警：板块明细已由 09:05/09:20/21:30/21:45 四封独立汇总承接，本任务只报链路异常与昨日 T+1 兑现
    ("daily_signal_digest", "10 9 * * *", "send_daily_signal_digest.py", [],
     "系统体检告警邮件（09:10，心跳/快照新鲜度/发信状态/数据质量/昨日兑现）", "core"),
    # 板块资金净流入每日汇总：覆盖首页 #sector-flow-full-section（纯代码只读快照与底表）
    ("sector_flow_digest", "20 9 * * *", "send_sector_flow_digest.py", [],
     "板块资金净流入汇总邮件（09:20，三窗榜单/成分币贡献/稳定币分位/数据质量）", "core"),
    # 解锁追踪每日汇总：覆盖首页 #unlock（未来 7 日大额解锁 / 抛压榜 / 历史解锁反应分档）
    ("unlock_digest", "25 9 * * *", "send_unlock_digest.py", [],
     "解锁追踪汇总邮件（09:25，大额解锁/抛压榜/历史反应分档/数据质量）", "core"),
    # 交易假设证伪每日汇总：覆盖首页 #backtest（30d 精确匹配回测 / 评分分层 / 固定持有期 / 事件兑现）
    ("backtest_digest", "30 9 * * *", "send_backtest_digest.py", [],
     "交易假设证伪汇总邮件（09:30，评分分层/持有期衰减/事件兑现/极值复盘）", "core"),
    # 链上异动每日汇总：覆盖 /onchain-alert（24h 交易所净流/大额单笔/未标注占比）
    ("onchain_alert_digest", "35 9 * * *", "send_onchain_alert_digest.py", [],
     "链上异动汇总邮件（09:35，交易所净流/大额单笔/流水总览/数据质量）", "core"),
    # KOL 观点每日汇总：覆盖 /kol 板块当日全部观点，21:30 发信保证全天观点落库完整
    ("kol_digest", "30 21 * * *", "send_kol_digest.py", [],
     "KOL 观点汇总邮件（21:30，按博主汇总当日观点/共识分歧/链路）", "core"),
    # 催化剂每日汇总：覆盖 /catalyst 板块，21:45 发信（晚于 20:15 末班 outcome 结算）
    ("catalyst_digest", "45 21 * * *", "send_catalyst_digest.py", [],
     "催化剂汇总邮件（21:45，A/B级信号/C级观察/兑现/降信息重复/链路）", "core"),
    # 高亮信号增量提醒：只读 08:30 落库的 overview 快照（不重算/不调 LLM），
    # 仅「新增卡片」或「tier 升到 HIGH / 共振源数增加」时发信，24h 冷却去重。
    ("highlight_alert", "5 * * * *", "send_highlight_alert.py", [], "高亮信号增量邮件提醒（每小时探测，仅新增/升级发信）", "core"),

    # ═══ 涨幅榜实盘策略（涨幅榜扫描 → 实际出场结算 → 日报）═══
    # 结算幂等（已 matured 行跳过、censored 重算），每日 08:15 错峰（liquidity_scan 08:10 /
    # meme_risk_daily 08:30）；日报紧随其后 08:20 只读 outcome 表发送。
    ("gainer_outcome_collect", "15 8 * * *", "collect_gainer_outcome.py", ["--days", "7"],
     "涨幅榜信号实际出场结算（每日 08:15，TRAIL3%/FIX12h 口径 → biz.scan_gainer_outcome）", "core"),
    ("gainer_daily_report", "20 8 * * *", "build_gainer_daily_report.py", [],
     "涨幅榜实盘策略日报邮件（每日 08:20，结算后发送）", "core"),
    # ═══ 候选池预筛（2026-12-02 用户方案：旁路观察，实盘口径零改动）═══
    # 每 30min 扫全市场：chg24∈[10%,30%)+1h量比≥3+破前4h高点 → 写 gainer_prepool；
    # 不落 gainer 信号/不告警/不下单。每日 23:55 发当天命中清单邮件。
    ("gainer_prepool_scan", "7,37 * * * *", "scan_gainer_prepool.py", ["--apply"],
     "涨幅榜候选池预筛扫描（每30min，命中写 biz.gainer_prepool，旁路不下单）", "core"),
    ("gainer_prepool_brief", "55 23 * * *", "send_prepool_brief.py", [],
     "涨幅榜候选池命中清单邮件（每日 23:55，观察非实盘 → SMTP_TO）", "core"),

    # ═══ 追涨风险告警（涨幅榜回测 → 盘面扫描落地）═══
    # 依据：《涨幅榜冲高回落回测方案_2026-10-03.md》Part C（币安永续版）：
    # 涨幅≥20% + 正资金费率（拥挤多头）+ 放量 ⇒ 次日跌概率 62~64%（vs 近零费率 48%）。
    # 每 30 分钟扫描一次，同合约 6h 冷却；只告警"勿追/规避"，非做空信号。
    # 2026-12-02：按用户要求取消此类邮件推送，改为仅落库留数据、不再发信。
    #   --dry-run-email 是脚本现成参数：--apply 照常写 biz.scan_chase_risk，
    #   只在 notifier.send() 前 return，日志仍打印命中与 HTML 供排障。
    #   冷却基于 biz.scan_chase_risk.alert_ts（recent_alerts），与 emailed_at 无关，
    #   故停邮件不影响 6h 去重；恢复邮件只需删掉该参数，无 DB 迁移。
    ("chase_risk", "*/30 * * * *", "scan_chase_risk.py", ["--apply", "--dry-run-email"], "追涨风险告警（仅落库不发信；币安涨幅≥20%+正资金费率+放量；每30分钟，6h冷却）", "core"),

    # ═══ DEX 流动性扫描（MEME-03）═══
    ("liquidity_scan", "10 8 * * *", "phase_chain_liquidity.py", ["--limit", "100"], "DEX 流动性扫描（DexScreener+GeckoTerminal，每日 08:10）", "chain"),

    # ═══ P2-① 长尾轻量初筛 ═══
    ("long_tail_screen_daily", "37 6 * * *", "phase_long_tail_screen.py", [], "长尾初筛：全市场 7000+ 资产 holder/social/momentum 三轴评分（每日 06:37）", "core"),

    # ═══ CM / OBM 链上指标定时调度 ═══
    # OBM 数据源为日更（周一三五会系统性滞后），改为每日；CM MVRV 为实时估值信号，保持每日 T-1 增量。
    ("cm_obm_download", "0 4 * * *", "download_obm_data.py", ["--out", "/app/data_external/obm"], "OBM 从 GitHub 下载数据（每日 04:00，上游日更）", "core"),
    ("cm_obm_ingest", "30 4 * * *", "ingest_obm_btc_daily.py", [], "OBM BTC 链上指标入库（每日 04:30，含新鲜度告警）", "core"),
    ("cm_incremental", "30 6 * * *", "backfill_cm_onchain.py", ["--incremental"], "CM 链上指标 T-1 增量拉取（每日 06:30）", "core"),
    ("cm_validate_onchain", "0 7 * * *", "validate_cm_onchain.py", [], "CM 链上指标入库验证（每日 07:00）", "core"),

    # ═══ 大盘数据日频总控（采集 + 快照） ═══
    # 串行执行：恐贪 → BTC OI → CEFI → 赛道 TVL → 大盘快照
    # 替代原 5 个独立调度，保证依赖顺序，单点监控
    ("market_daily", "0 3 * * *", "run_market_daily.py", [], "大盘数据日频总控（4个数据源采集 + 快照生成，串行）", "core"),

    # ═══ 早报快照 ═══
    ("daily_brief_snapshot", "30 8 * * *", "build_daily_brief.py", [], "每日早报快照落库+趋势diff（Asia/Shanghai 08:30）", "core"),

    # ═══ CMC 宏观/趋势/空投持久化（P0 免费档，无需付费 key）═══
    # 宏观三指标（全球市值/恐贪/山寨季）每日 03:15（早于 04:00 行情快照，保证当日有值）
    ("cmc_macro_daily", "15 3 * * *", "ingest_cmc_macro.py", [], "CMC 宏观三指标落库（全球市值/恐贪/山寨季）", "core"),
    # 趋势榜（涨跌/搜索/访问/新上市）每日 03:20
    ("cmc_trending_daily", "20 3 * * *", "ingest_cmc_trending.py", [], "CMC 趋势榜落库（涨幅/跌幅/搜索/访问/新上市）", "core"),
    # 空投事件（每日 ONGOING + UPCOMING，合并调度见脚本 --status）
    ("cmc_airdrops_daily", "25 3 * * *", "ingest_cmc_airdrops.py", ["--status", "ONGOING"], "CMC 空投事件落库（每日）", "core"),

    # ═══ CMC 付费档持久化（需 Startup/Professional 套餐，403 时自动跳过）═══
    # OHLCV K线回填（每周一次，避免频繁消耗付费额度；配合解锁/回测分析）
    ("cmc_ohlcv_weekly", "30 3 * * mon", "ingest_cmc_ohlcv.py", ["--days", "90", "--top", "1000"], "CMC 历史 OHLCV 回填（每周一，top1000×90天，需付费套餐，403 自动跳过）", "core"),
    # CMC 分类刷新（列表每日 + 成员按 7 天窗口续传）——此前未注册调度，last_updated 冻结（2026-09-15 P2）
    ("cmc_category_refresh", "30 2 * * *", "ingest_cmc_category.py", [], "CMC 分类刷新（列表每日，成员按 7 天窗口续传省配额）", "core"),
    # 叙事板块→资产映射 ETL（B2 修复 2026-09-23）：此前**未注册调度**，biz.sector_narrative_asset
    # 停更在 2026-08-29 → macro_market 叙事榜的 DB 兜底/成分币全失效（线上 DEGRADED: P1-1 叙事榜缺失）。
    # 纯 DB→DB（src_cmc.cmc_category_member → biz.sector_narrative_asset），紧跟分类刷新后跑。
    ("etl_sector_narrative", "35 2 * * *", "etl_sector_narrative_assets.py", [], "叙事板块→资产映射 ETL（每日，cmc_category_refresh 后）", "core"),

    # ═══ ATH/ATL 免费回填（biz.asset_market_daily 自算，无需 CMC 付费套餐）═══
    # 每日增量：只处理当日未算过的资产，用免费行情自算 all_time ATH/ATL/距高点回撤
    ("perf_from_market_daily", "50 3 * * *", "backfill_perf_from_market_daily.py", ["--min-days", "15"], "ATH/ATL 免费自算回填（每日增量，asset_market_daily 源）", "core"),

    # ═══ 盘面异动扫描系统（已全部迁移为常驻进程 scan_daemon.py，scheduler 不再调度）═══
    # 迁移原因：5/15/30 分钟级高频任务走调度器有以下问题：
    #   1. 每次 subprocess 冷启动开销大（2-5s）
    #   2. 与 core 并发槽位的长任务竞争，容易错过时间窗口
    #   3. 无法共享 DB 连接池、币对列表、HTTP session 等缓存
    # 迁移列表：
    #   - scan_klines           (5min)   → scan_daemon
    #   - scan_oi_cvd           (5min)   → scan_daemon
    #   - scan_main_pool        (15min)  → scan_daemon
    #   - scan_accumulation_pool(30min)  → scan_daemon
    #   - scan_alert_monitor    (5min)   → scan_daemon
    #   - watchlist_monitor     (30min)  → scan_daemon
    #   - catalyst_fast_pipeline(15min)  → catalyst_fast_daemon
    #
    # 仍由 scheduler 调度（≥4h 或低频维护任务）：
    # ═══ v1→v2 切换（2026-10-06）：v1 信号+告警已退役 ═══
    # 以下 v1 支持任务随 v1 退役停掉（supervisord 的 scan_daemon 已改 --only 只跑数据采集，
    # 邮件告警由下方 scan_gainers_v2 承接）：
    #   - scan_oi_backfill（每周 OI 历史回填，服务 v1 回测）
    #   - scan_funding_backfill（funding 历史增量，服务 v1 funding 消融）
    #   - scan_cvd_ready_check（CVD 就绪提醒，服务 v1 回测复校）
    #   - scan_outcome_settle / scan_edge_report / scan_edge_email（v1 告警质量日报，见下节）
    # 保留：scan_event_watchlist（**onchain_alert 页面依赖 event_watchlist**，与 v1 告警无关）、
    #        scan_freshness_watchdog（已按 v2 口径更新预期任务集）。
    # ("scan_oi_backfill", "0 1 * * sun", "phase_backfill_oi_history.py", [],
    #  "盘面扫描·OI 历史回填（每周日，维护 30 天 1h OI 窗口，断点续跑）", "core"),
    # funding 历史此前只挂工作台任务表（scan_funding_backfill，默认 --full），**未注册调度** ⇒
    # 2026-09-17 后无人采集、biz.funding_rate_hist 静默停滞 14 天（A3 holdout 复盘时发现：
    # funding 消融在 test 段无数据，§12.1-B26）。8h 结算点，日频增量足以保鲜：
    # 正常滞后 ≤3h，看门狗阈值 24h 有 ~9× 余量。02:40 避开 01:00 周日 OI 回填、
    # 03:05 CVD 就绪检查，以及 06:30/08:10/08:20/09:00 的邮件与早报高峰。
    # ═══ 2026-10-22 恢复（本次停摆 17 天）═══
    # 该行随 2026-10-06 v1→v2 切换被一并注释，归类为「v1 funding 消融支持任务」。
    # 但 funding_rate_hist 并非只有 v1 使用：拥挤度标签、费率历史分位、本币投研的
    # 资金费率维度都依赖它。停掉后全库 528 个 symbol 的 max(funding_time) 冻结在
    # 2026-10-05，静默 17 天无人察觉 —— 与 09-17 那次「未注册调度导致停 14 天」
    # 是同一个根因复发。
    # 该脚本无告警副作用（只写 funding_rate_hist），恢复调度风险面为零。
    ("scan_funding_backfill", "40 2 * * *", "phase_backfill_funding_history.py",
     ["--incremental"],
     "盘面扫描·funding 历史增量（每天 02:40，只补缺失结算点，供 funding 消融/拥挤度标签/资金费率分位）", "core"),
    ("scan_event_watchlist", "17 */6 * * *", "phase_build_event_watchlist.py", [],
     "盘面扫描·事件预置层（解锁/链上转账 → event_watchlist，每 6 小时；onchain_alert 依赖，保留）", "core"),
    # ("scan_cvd_ready_check", "5 3 * * *", "phase_check_cvd_ready.py", [],
    #  "盘面扫描·CVD 数据就绪检查（每天，精确 CVD 积累≥14 天自动邮件提醒复校）", "core"),
    # 外部看门狗（2026-09-21）：scan_daemon 内置停摆告警随进程死亡而失效（Zeabur 部署被移除
    # 后采集静默停摆 63h 无人知晓）。此任务独立于 scan_daemon 存活，只查数据是否停更，
    # 停摆>30min 告警（6h 去重），恢复后自动发解除邮件。
    ("scan_freshness_watchdog", "20 * * * *", "check_scan_freshness.py", [],
     "盘面扫描·外部看门狗（每小时，独立于 scan_daemon 存活，数据停摆>30min 告警邮件）", "monitor"),
    # OBI-OPT-SNAPSHOT-FRESHNESS X3（2026-09-27）：链上持仓快照原为隔日运行，滞后 1–2 天且
    # 无外部看门狗（单轮失败即整日空缺、无人知晓）。本任务按链查最新 snapshot_date，
    # 任一条链滞后 >2 天即告警（6h 去重，恢复后自动发解除邮件）。
    ("onchain_snapshot_freshness", "20 * * * *", "check_onchain_snapshot_freshness.py", [],
     "链上快照·外部看门狗（每小时，按链查最新快照日，滞后>2天告警邮件，6h 去重）", "monitor"),
    # 2026-09-27 solana 合约地址脏值修复：写入方已逐一加护栏，但唯一索引仍是大小写敏感的
    # `UNIQUE (chain, contract_address)` —— 若未来再出现降格路径，脏小写行会与正确值并存而非
    # 报冲突覆盖，无法从结构上完全闭合。本任务每小时独立检查三类信号（形态非法/原生 mint、
    # 仅大小写不同的并存变体、coin_basic 派生不一致），任一 >0 即告警（6h 去重，恢复后解除）。
    ("contract_addr_hygiene", "20 * * * *", "check_contract_addr_hygiene.py", [],
     "合约地址·外部看门狗（每小时，查 solana 脏值/大小写并存/派生不一致，告警邮件，6h 去重）", "monitor"),

    # ═══ 告警胜率赔率日报（04_架构与代码方案/告警胜率赔率日报方案_2026-09-23.md §7）═══
    # ⚠️ v1→v2 切换（2026-10-06）：v1 信号+告警已退役，质量日报/结局结算随之停掉。
    # 如需给 v2 信号（scan_gainer_signal）补结果闭环，按 v2 文档 §8 P4 单独实现。
    # 结算每小时增量推进未到期窗口；聚合与发信分离，08:20 发信与 09:00 早报解耦
    # ("scan_outcome_settle", "5 * * * *", "collect_scan_outcome.py", [],
    #  "盘面告警·结局增量结算（每小时，T+1h/4h/12h/24h 方向对齐净收益 + BTC beta 对照）", "core"),
    # ("scan_edge_report", "10 8 * * *", "build_scan_edge_report.py", [],
    #  "盘面告警·质量日报聚合（08:10，胜率/赔率/PF/平衡线 + 阈值-行情失配判定）", "core"),
    # ("scan_edge_email", "20 8 * * *", "send_scan_edge_report.py", [],
    #  "盘面告警·质量日报邮件（08:20，与 09:00 早报解耦）", "core"),

    # ═══ 盘面异动扫描 v2（2026-10-06，替代 v1 邮件告警）═══
    # 依据：《盘面异动扫描系统设计方案_v2_2026-10-05.md》。**2026-10-11 口径改造**：
    # 改为读 biz.asset_klines 的最后一根【已收盘】1h bar（放量大阳事件：chg1h≥3% & vr≥2），
    # 与 backtest_trade_params.py 事件定义逐行对齐（旧版读滚动 ticker/24hr，入场滞后中位 ~14.5h）。
    # 扫描点错开到 :05/:35（scan_daemon 每 5min 刷新 klines，避开整点 :00 撞未落终值的 bar）；
    # 事件 bar 幂等去重（params.event_bar_ts）；--apply 落库 + --alert 发邮件。
    ("scan_gainers_v2", "5,35 * * * *", "scan_gainers_v2.py", ["--apply", "--alert"],
     "盘面异动扫描 v2·1h事件bar信号（每小时:05/:35，落库+邮件告警）", "core"),

    # ═══ 实证联动因子效果验证 ═══
    # 二阶受益已接入 asset_linkage_factor（2026-10-02 c155ac8）。脚本每日只读对比
    # linkage_factor vs sector 的 72h 命中质量，样本≥25 且 7 天冷却外才发邮件通知，
    # 避免用户遗忘验证节点。09:40 错开早报(09:00)/edge邮件(08:20)槽位。
    ("linkage_validation", "40 9 * * *", "validate_linkage_factor.py", [],
     "联动因子效果验证+通知（每日 09:40，样本≥25 且 7 天冷却外才发信）", "core"),

    # ═══ 投研多维指标物化（P1.6/P1.7/P1.8/P1.9，2026-10-16 补注册）═══
    # 背景：价格弹性 / 解锁反应 / 资金流因子 三条指标体系上线时只跑过一次全量
    #   `--batch` 落库（329 / 549 / 927 资产），**没有任何心跳** → 与「catalyst_outcome
    #   停摆 15 天」（2026-10-02 P0-1）、「biz.liquidation_history 手动回填当天即停更」
    #   （CGV4-002）同一类事故：脚本落地 ≠ 通路活着。本块把三条 --batch + 物化视图刷新
    #   接进日更，让看板/选币能按当日数据筛。
    #
    # 为什么排在夜间 21:40–22:40（而非早高峰）：
    #   ① 上游全部就绪：解锁事件来自 token_unlocks_batch(07:00)、日线来自
    #      binance_daily_refresh(08:00) / etl_asset_market_daily(每 6h)、催化剂结局来自
    #      catalyst_outcome_collect(每 4h，末班 20:15)、盘口深度来自 coinglass_ob_depth(04:10)。
    #   ② 避开 06:00–06:45 的 data_sync_daily（其「资产同名去重」会 DELETE core.asset
    #      并级联 ~42 张 FK 子表）——三条指标都按 asset_id 写 biz 表、MV 还要读 core.asset，
    #      贴太近会撞锁（史实：derivatives_batch 06:30 撞锁致整条日同步 failed，2026-09-29）。
    #   ③ 避开 01:00–05:30 的 CoinGlass 作业带与 10:00 的四个 core 任务堆叠。
    #   三任务串行错峰（不再同一分钟抢 core 槽位），as_of = 当日，供次日投研/看板直接读。
    ("asset_price_elasticity_batch", "40 21 * * *", "asset_price_elasticity.py", ["--batch"],
     "价格弹性批量物化（每日 21:40，P1.6 → biz.asset_price_elasticity）", "core"),
    # CMC 下次解锁抓取（P1.7 补强）：**必须排在 asset_unlock_reaction_batch 之前**——
    #   reaction v3 的 next_unlock_beneficiary 会读 biz.asset_unlock_next_cmc 兜底。
    #   纯 HTTP 翻页 ~14 页 × 1s ≈ 40s；robots.txt 未屏蔽该路径。
    ("cmc_unlock_ingest", "50 21 * * *", "ingest_cmc_unlocks.py", ["--sleep", "0.8"],
     "CMC 下次解锁抓取（每日 21:50，P1.7 补强 → biz.asset_unlock_next_cmc，reaction 前）", "core"),
    ("asset_unlock_reaction_batch", "55 21 * * *", "asset_unlock_reaction.py", ["--batch"],
     "解锁表现批量物化（每日 21:55，P1.7 → biz.asset_unlock_reaction）", "core"),
    # 跨所 OI 采集（2026-10-22 补链）：与 OFI 完全同型的断更事故——
    #   biz.cg_oi_hist 有 92 万行、ts 覆盖整一年，但 fetched_at 全在 10-06 07:28
    #   ~ 10-07 06:11 这 8 小时内，仓库里**没有任何写入方**。表停在 10-07，
    #   7 个 sop 开关（coinglass_oi）拿到的是两周前的 OI。
    #   排 20:00 而非跟 cg_taker 挤在 21 点：两个都要 CoinGlass 额度，
    #   524 币 × 2.5s ≈ 22 min，20:00 跑完不影响 21:15 的 OFI 采集。
    ("cg_oi_ingest", "0 20 * * *", "ingest_cg_oi.py", [],
     "跨所聚合 OI 采集（每日 20:00 → biz.cg_oi_hist，供 sop coinglass_oi 开关）", "core"),
    # OFI 采集（P1.8 补链）：asset_flow_factor 的资金流分有 40% 权重来自
    #   biz.cg_taker_volume_hist，但该表此前**无任何定时写入方**（2026-10-22 审计：
    #   919k 行全在一次 8 小时历史回填中写入，此后断更 15 天，因子静默用旧数据打分）。
    #   524 币 × 2.5s ≈ 22 min，必须排在 22:10 的资金流因子之前。
    ("cg_taker_ingest", "15 21 * * *", "ingest_cg_taker.py", [],
     "OFI 主动成交采集（每日 21:15 → biz.cg_taker_volume_hist，先于资金流因子）", "core"),
    ("asset_flow_factor_batch", "10 22 * * *", "asset_flow_factor.py", ["--batch"],
     "资金流因子批量物化（每日 22:10，P1.8 → biz.asset_flow_factor）", "core"),
    # L5-B 收入估值层（SOP v0.2 · fix_117，2026-10-27 补注册）：DeFiLlama 三口径
    #   fees / revenue / holders_revenue → src_dl.protocol_fees + biz.asset_revenue_snapshot。
    #   为什么必须日更：L5「贵不贵」的 P/S、P/持有者收入分母全来自它，且源站只给
    #   「当日快照 + 历史日线」，断更即数据腐化（与 catalyst_outcome 停摆同类事故）。
    #   实测 3 个 overview 端点共 7,059 行、耗时约 4s（免费、无 key），故放 22:20——
    #   在三条 --batch 之后、MV 刷新之前，与 L5 其它数据同批就绪，次日选币直接可读。
    ("dl_fees_daily", "20 22 * * *", "ingest_dl_fees.py", [],
     "DeFiLlama 费用/收入入库（每日 22:20，L5-B → src_dl.protocol_fees + biz.asset_revenue_snapshot）", "core"),
    # 物化视图刷新必须排在三条 --batch 之后（22:30）；CONCURRENTLY 不阻塞看板读。
    ("asset_screen_mv_refresh", "30 22 * * *", "refresh_asset_screen_mv.py", [],
     "多维筛选物化视图刷新（每日 22:30，P1.9 biz.mv_asset_screen，跟三条 batch 之后）", "core"),
    # 事件级受益人下沉（P1.7 补齐）：从 app.tokenomics.com 解锁页 hero 抓「下一次解锁」
    #   的类别构成（tokenomist.ai 被 Cloudflare 拦，不可用）。~470 币 × ~1s + 限速 ≈ 15 min。
    #   源站按「下一期」渲染，故每天跑才跟得上解锁日推进；幂等 upsert + 只覆盖
    #   beneficiary_source='tokenomics_unlock_hero' 的行（不回写历史事件）。
    ("unlock_recipients_backfill", "40 22 * * *", "backfill_unlock_recipients.py", ["--sleep", "0.4"],
     "解锁事件级受益人抓取（每日 22:40 → biz.asset_unlock_recipient_mix + 回填事件行）", "core"),

    # ═══ CCKLINE-DEPTH-20261229 · BTC 单点免费公开盘口深度 + 清算双轨 ═══
    # 全免费公开 REST 轮询快照（无 key / 无代理 / 无 WS），先跑只读探针按可达所降级；
    # 5min 高频只采盘口墙 + OKX 已发生强平（HL 200 地址慢频独立任务，避免每 5min 200 次请求）。
    ("depth_liquidation_snapshot", "*/5 * * * *", "collect_depth_snapshot.py",
     ["--probe-gate", "--no-hl"],
     "BTC 盘口深度墙 + OKX 已发生强平（每5min，免费公开 REST，探针闸门按所降级）", "core"),
    ("hl_position_liquidation", "*/30 * * * *", "collect_depth_snapshot.py",
     ["--hl-only", "--top-n", "200"],
     "Hyperliquid 大户仓位清算价（每30min，Top200 流式地址池，账户级组合等效价）", "core"),
    ("depth_outcome_collect", "10 */4 * * *", "collect_depth_outcome.py", [],
     "盘口墙/清算簇触及后价格反应结算（每4h，now 到期闸门，复用 asset_klines）", "core"),
]

# 注：一次性「国庆后待办·评估 volume_surge_24h 加回 Tier 2 白名单（R3-1）」提醒
# 已于 2026-09-28 随决策落地而退役（R3-1 拍板 = 维持排除；R3-2 总开关复用
# `diff_streak_threshold: 0`；R3-3 阈值维持 3）。原 `remind_tier2_revisit.py` 一并删除。
# 决策留档：`决策_R3产出策略_2026-09-28.md`。


def _build_cmd(script: str, args: list[str]) -> list[str]:
    script_path = str(WORKER_SCRIPTS_DIR / script)
    return [sys.executable, "-u", script_path] + list(args)


def _has_active_task(name_prefix: str) -> bool:
    """检查是否已有同名调度任务在 running/pending 状态（防重叠）。"""
    name_like = f"[调度] {name_prefix}%"
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM sys.task
                    WHERE status IN ('running', 'pending')
                      AND name LIKE %s
                    LIMIT 1
                    """,
                    (name_like,),
                )
                return cur.fetchone() is not None
    except Exception as e:
        print(f"[调度] _has_active_task 出错: {e}", file=sys.stderr)
        return False  # 出错时放行，避免调度器彻底停摆


def submit_scheduled_task(key: str, script: str, args: list[str], desc: str, category: str = "core") -> str | None:
    """提交一个调度任务到 TaskManager 队列。返回 task_id 或 None（被去重跳过）。"""
    name = f"[调度] {key} - {desc}"

    # 防重叠：已有同名任务在跑就跳过
    if _has_active_task(key):
        print(f"[调度] {key} 已有任务在执行，跳过本次触发")
        return None

    task_id = uuid.uuid4().hex[:12]
    cmd = _build_cmd(script, args)
    now = time.time()

    task = {
        "task_id": task_id,
        "name": name,
        "status": "pending",
        "cmd": cmd,
        "started_at": now,
        "ended_at": None,
        "stats": {"scheduler_key": key},
        "error": None,
        "category": category,
    }
    try:
        _insert_task(task)
    except Exception as e:
        print(f"[调度] 提交任务失败 {key}: {e}", file=sys.stderr)
        return None

    _append_log(task_id, f"[TASK] 调度触发: {key}")
    _append_log(task_id, f"[TASK] CMD: {' '.join(cmd)}")
    print(f"[调度] 已提交 {key} -> task_id={task_id}")
    return task_id


def _send_alert_email(subject: str, body_text: str) -> bool:
    """失败告警邮件（自包含 smtplib）。仅发管理员（ADMIN_EMAIL），未配置时回退 SMTP_TO。"""
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    pwd = os.getenv("SMTP_PASS", "")
    to = os.getenv("ADMIN_EMAIL", "").strip() or os.getenv("SMTP_TO", "").strip()
    if not (host and user and pwd and to):
        return False

    import smtplib
    from email.header import Header
    from email.mime.text import MIMEText
    from email.utils import formataddr

    port = int(os.getenv("SMTP_PORT", "465") or 465)
    from_addr = os.getenv("SMTP_FROM", "").strip() or user
    to_addrs = [a.strip() for a in to.split(",") if a.strip()]

    msg = MIMEText(body_text, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("调度器告警", "utf-8")), from_addr))
    msg["To"] = ", ".join(to_addrs)

    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls()
        server.login(user, pwd)
        server.sendmail(from_addr, to_addrs, msg.as_string())
        server.quit()
        print(f"[调度] 失败告警邮件已发送: {subject}")
        return True
    except Exception as e:
        print(f"[调度] 告警邮件发送失败: {e}")
        return False


def _scheduler_job(key: str, script: str, args: list[str], desc: str, category: str = "core") -> None:
    """APScheduler 回调：提交任务 + 异步等待完成 + 失败发邮件。"""
    try:
        task_id = submit_scheduled_task(key, script, args, desc, category=category)
    except Exception as e:
        print(f"[调度] 提交任务异常 {key}: {e}", file=sys.stderr)
        return
    if not task_id:
        return

    # 轮询等待任务完成（非阻塞调度器线程池，用独立线程等）
    def _wait_and_alert():
        # 最多等 24 小时，超时就不管了
        poll_interval = 10  # 每 10 秒查一次，避免 DB 压力过大
        max_checks = (24 * 3600) // poll_interval
        for _ in range(max_checks):
            time.sleep(poll_interval)
            try:
                task = _load_task(task_id)
            except Exception:
                continue
            if not task:
                return
            status = task.get("status")
            if status in ("done", "failed", "stopped"):
                if status == "failed":
                    err = task.get("error") or ""
                    # 2026-12-11：部署重启时的启动清扫会把遗留 running 行标成
                    # failed（ORPHAN_ON_RESTART_ERROR）。那不是任务自身跑失败，
                    # 而是基础设施侧重启的预期产物，不该发信——否则每次部署
                    # 都会给管理员发一封假告警。
                    if err.startswith(ORPHAN_ON_RESTART_ERROR):
                        print(
                            f"[调度] 跳过重启清扫告警 {key} ({task_id}): {err[:40]}",
                            file=sys.stderr,
                        )
                        return
                    # 读最后 50 行日志
                    from task_manager import _read_log
                    try:
                        logs = _read_log(task_id, 50)
                    except Exception:
                        logs = ["(读取日志失败)"]
                    body = (
                        f"任务：{key}\n"
                        f"task_id：{task_id}\n"
                        f"状态：{status}\n"
                        f"错误：{task.get('error') or '未知'}\n\n"
                        f"最后 50 行日志：\n" + "\n".join(logs)
                    )
                    _send_alert_email(
                        f"⚠️ [调度] {key} 执行失败",
                        body,
                    )
                return

    import threading
    threading.Thread(target=_wait_and_alert, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="定时调度器（任务提交到 TaskManager）")
    parser.add_argument("--list", action="store_true", help="打印调度表")
    parser.add_argument("--run-once", metavar="KEY", help="立即提交某个任务一次")
    args = parser.parse_args()

    if args.list:
        print(f"{'key':<32} {'cron':<18} {'script':<48} 说明")
        print("-" * 120)
        for key, cron, script, _a, desc, _cat in SCHEDULE:
            print(f"{key:<32} {cron:<18} {script:<48} {desc}")
        print(f"\n状态文件: {STATE_FILE}")
        print(f"日志目录: {LOG_DIR}")
        return 0

    if args.run_once:
        for key, _cron, script, a, desc, cat in SCHEDULE:
            if key == args.run_once:
                task_id = submit_scheduled_task(key, script, a, desc, category=cat)
                if task_id:
                    print(f"已提交: task_id={task_id}")
                return 0
        print(f"未知任务 key: {args.run_once}（可用 --list 查看）")
        return 1

    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(TZ)
    enabled = [x.strip() for x in os.getenv("SCHEDULER_ENABLED", "").split(",") if x.strip()]

    scheduler = BlockingScheduler(timezone=tz)
    for key, cron, script, a, desc, cat in SCHEDULE:
        if enabled and key not in enabled:
            print(f"[调度] 跳过（未启用） {key}")
            continue
        scheduler.add_job(
            _scheduler_job,
            CronTrigger.from_crontab(cron, timezone=tz),
            args=[key, script, a, desc, cat],
            id=key,
            name=desc,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=int(os.getenv("SCHEDULER_MISFIRE_GRACE", "21600")),
            replace_existing=True,
        )
        print(f"[调度] 注册 {key:<32} {cron:<18} {script}  ({desc})")

    print(f"[调度] 启动完成，状态文件: {STATE_FILE}")
    print(f"[调度] 任务提交到 TaskManager pending 队列，由 Flask 进程的 runner 执行")
    print("[调度] Ctrl+C 退出")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        # 收到停止信号（supervisord stop / Ctrl+C）→ 正常退出
        print("[调度] 收到停止信号，正常退出")
        return 0
    except Exception as e:
        # 调度器崩溃 → 非 0 退出，触发 supervisord/Zeabur 重启
        print(f"[调度] 调度器崩溃: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
