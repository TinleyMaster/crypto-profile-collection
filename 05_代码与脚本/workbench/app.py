"""
加密货币投研资料采集系统 — Web 工作台
提供仪表盘、任务管理、日志查看等可视化操作界面。
"""

from __future__ import annotations

import os
import re
import sys
import gzip
import hmac
import json
import time
import fcntl
import subprocess
import threading
from functools import wraps
from pathlib import Path
from flask import Flask, render_template, jsonify, request, send_from_directory

# Docker 环境：/app/scripts/... ；本地：05_代码与脚本/scripts/...
if os.path.exists("/app/scripts/src"):
    SCRIPTS_SRC = Path("/app/scripts/src")
    SCRIPTS_BIN = Path("/app/scripts/bin")
    SQL_DIR = Path("/app/scripts/sql")
    TOKENOMICS_IMAGES_ROOT = Path("/app/data/tokenomics_images")
    DOCS_STORAGE_ROOT = Path(os.getenv("DOCS_STORAGE_ROOT", "/app/docs_storage"))
else:
    WORKSPACE_ROOT = Path(__file__).resolve().parent  # workbench/
    CODE_ROOT = WORKSPACE_ROOT.parent  # 05_代码与脚本/
    PROJECT_ROOT = CODE_ROOT.parent  # 项目根目录
    SCRIPTS_SRC = CODE_ROOT / "scripts" / "src"
    SCRIPTS_BIN = CODE_ROOT / "scripts" / "bin"
    SQL_DIR = CODE_ROOT / "scripts" / "sql"
    TOKENOMICS_IMAGES_ROOT = CODE_ROOT / "data" / "tokenomics_images"
    DOCS_STORAGE_ROOT = Path(os.getenv("DOCS_STORAGE_ROOT", str(PROJECT_ROOT / "docs_storage")))

if str(SCRIPTS_SRC) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_SRC))

app = Flask(__name__)

# ── 运维端点鉴权（CCKLINE-P1-2 / P0 安全）──────────────────────────────
# 公网任何人不得枚举/启动/停止运维任务或执行 SQL 文件。
# 配置 OPS_API_TOKEN 后，前端须在 X-Ops-Token 头携带该 token（存 sessionStorage）。
# 未配置 token 时 fail-closed：仅容器/本机回环地址放行，公网一律 403。
OPS_API_TOKEN = os.environ.get("OPS_API_TOKEN", "").strip()
OPS_ALLOW_LOOPBACK = os.environ.get("OPS_ALLOW_LOOPBACK", "1") != "0"
_OPS_LOOPBACK_ADDRS = {"127.0.0.1", "::1"}
# 危险 CLI 开关：即便任务未被 hidden，也不允许通过面板 custom_args 提权
_OPS_DANGEROUS_ARG_FLAGS = {
    "--apply", "--live", "--real", "--trade", "--execute", "--yes", "-y",
}
_OPS_SAFE_FLAG_RE = re.compile(r"^--?[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_OPS_SAFE_VALUE_RE = re.compile(r"^[a-zA-Z0-9_./:-]+$")


def _ops_authorized() -> bool:
    presented = (
        request.headers.get("X-Ops-Token")
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    )
    if OPS_API_TOKEN:
        return bool(presented) and hmac.compare_digest(presented, OPS_API_TOKEN)
    return OPS_ALLOW_LOOPBACK and (request.remote_addr or "") in _OPS_LOOPBACK_ADDRS


def ops_auth_required(fn):
    @wraps(fn)
    def _wrapped(*args, **kwargs):
        if not _ops_authorized():
            return jsonify({
                "ok": False,
                "error": "运维接口未授权：请在运维区输入 OPS_API_TOKEN",
                "code": "OPS_AUTH_REQUIRED",
            }), 403
        return fn(*args, **kwargs)
    return _wrapped


def _validate_custom_args(args) -> tuple[bool, str]:
    """面板传入的自定义参数只允许安全 flag / 简单值，严禁危险下单开关。"""
    if args is None:
        return True, ""
    if not isinstance(args, list) or len(args) > 20:
        return False, "参数格式不合法（须为最多 20 项的数组）"
    for raw in args:
        s = str(raw)
        if len(s) > 120 or not (_OPS_SAFE_FLAG_RE.match(s) or _OPS_SAFE_VALUE_RE.match(s)):
            return False, f"参数含非法字符: {s[:40]}"
        if s.lower() in _OPS_DANGEROUS_ARG_FLAGS:
            return False, f"禁止通过面板传入危险开关: {s}"
    return True, ""


from task_manager import TaskManager, _get_db, AsyncTaskState  # noqa: E402
import psycopg.rows  # noqa: E402

task_mgr = TaskManager(max_concurrent=int(os.environ.get("TASK_MAX_CONCURRENT", "4")))

# KOL 监控模块（可选，导入失败不影响主服务）
try:
    from kol.routes import kol_bp  # noqa: E402
    app.register_blueprint(kol_bp)
    _kol_loaded = True
except Exception as _e:
    _kol_loaded = False
    print(f"[WARN] KOL 模块加载失败，功能将不可用: {_e}")

# 催化剂决策管道模块（CAT-REG-LOST 修复：恢复 /api/catalyst/* 蓝图注册）
try:
    from catalyst.routes import catalyst_bp  # noqa: E402
    app.register_blueprint(catalyst_bp)
except Exception as _e:
    print(f"[WARN] catalyst blueprint 挂载失败，催化剂板块将不可用: {_e}")

# 链上异动告警模块（CoinGlass On-Chain Alert 风格：跨资产大额转账流 + 24h 统计）
try:
    from onchain_alert import onchain_alert_bp  # noqa: E402
    app.register_blueprint(onchain_alert_bp)
    print("[OK] onchain_alert blueprint 已挂载：/onchain-alert")
except Exception as _e:
    print(f"[WARN] onchain_alert blueprint 挂载失败: {_e}")

# 组合风控体检模块（滚动 90d 相关矩阵 → ENB / 预测波动 / 风险贡献 / 集中度告警）
try:
    from portfolio_risk import portfolio_risk_bp  # noqa: E402
    app.register_blueprint(portfolio_risk_bp)
    print("[OK] portfolio_risk blueprint 已挂载：/portfolio-risk")
except Exception as _e:
    print(f"[WARN] portfolio_risk blueprint 挂载失败: {_e}")

# CCKLINE-DEPTH-20261229 · BTC 单点盘口深度 + 清算双轨（全免费公开 REST）
try:
    from depth.routes import depth_bp  # noqa: E402
    app.register_blueprint(depth_bp)
    print("[OK] depth blueprint 已挂载：/api/depth/overview")
except Exception as _e:
    print(f"[WARN] depth blueprint 挂载失败: {_e}")

# 解锁数据异步拉取状态（已迁移到 task_manager 的 TaskManager，走 sys.task 表）。
# 以下为遗留死代码，仅作注释保留供参考。
# 原 key 格式: f"{asset_id}:{force}"
# 原文件: task_state/unlock_state.json
# 迁移时间: 2026-09-11

# 重新爬取异步任务状态
# 迁移到 sys.async_task_state 表（AsyncTaskState 统一管理），替代文件+fcntl方案。
# task_type = "recrawl", entity_key = str(asset_id)
# 迁移时间: 2026-09-11


# /api/scheduler/feed 全量查询限流（每 5 秒最多 1 次全量查询）
# 文件持久化，兼容 gunicorn 多 worker
# 注：这是个简单的限流计数器，收益低暂不迁移到数据库
_FEED_STATE_DIR = (
    Path("/app/task_state")
    if os.path.exists("/app/scripts/bin")
    else Path(__file__).resolve().parent / "task_state"
)
_FEED_STATE_DIR.mkdir(parents=True, exist_ok=True)
_FEED_FULL_TS_FILE = _FEED_STATE_DIR / "feed_full_ts.json"
_FEED_FULL_TS_LOCK = _FEED_STATE_DIR / "feed_full_ts.lock"


def _load_feed_full_ts() -> float:
    if not _FEED_FULL_TS_FILE.exists():
        return 0.0
    try:
        with open(_FEED_FULL_TS_FILE, "r", encoding="utf-8") as f:
            return float(json.load(f).get("ts", 0.0))
    except (json.JSONDecodeError, IOError, OSError, ValueError):
        return 0.0


def _save_feed_full_ts(ts: float) -> None:
    tmp = _FEED_FULL_TS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": ts}, f)
    os.replace(tmp, _FEED_FULL_TS_FILE)


class _FileLock:
    """基于 fcntl 的跨进程文件锁（仅 feed 限流等边缘场景使用；核心状态已走 DB）。"""

    def __init__(self, path: Path):
        self.path = path
        self._fd = None

    def __enter__(self):
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *args):
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

# db_stats 延迟导入（启动时不立即连数据库，避免启动即崩溃）
_db_stats_module = None


def _get_db_stats():
    global _db_stats_module
    if _db_stats_module is None:
        import db_stats  # noqa: E402
        _db_stats_module = db_stats
    return _db_stats_module

# ── 任务定义 ──
# 顺序 = 流水线执行顺序：B1 数据源拉取 → B1 文档入口补充 → B2/B3 文档爬取 → B4 噪声清理 → 链上 → 诊断 → 维护
TASK_DEFS = {
    # ═══ B1: 数据源拉取 ═══
    "cg_pipeline": {
        "name": "CG 一键流水线",
        "description": "按依赖顺序自动执行：①拉全量列表 → ②拉币种详情(循环) → ③新增币种入库(循环) → ④补充文档入口，失败即停",
        "script": "run_cg_pipeline.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "cg_bootstrap_assets": {
        "name": "CG 新增币种入库",
        "description": "将 CG 独有的币种补充到 core.asset（按 symbol 匹配），应先于拉取详情执行",
        "script": "bootstrap_cg_assets_from_list.py",
        "default_args": ["--limit", "500"],
        "category": "数据源采集",
        "hidden": True,
    },
    "cg_coin_info": {
        "name": "CG 拉取币种详情",
        "description": "从 CoinGecko 拉取 coin_info，补充官网/文档/GitHub 链接（Demo 月配额 10k）",
        "script": "ingest_cg_coin_info.py",
        "default_args": ["--from-list-missing", "--limit", "200", "--max-calls", "5000", "--calls-per-minute", "60"],
        "category": "数据源采集",
        "hidden": True,
    },
    "cg_coin_info_auto": {
        "name": "CG 拉取币种详情（自动循环）",
        "description": "自动循环拉取 coin_info，直到全部完成或月配额用完（上限 8000 次）",
        "script": "ingest_cg_coin_info_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_pipeline": {
        "name": "CMC 一键流水线",
        "description": "按依赖顺序自动执行：①拉全量列表 → ②拉币种详情(循环) → ③资产全量入库 → ④补充文档入口，失败即停",
        "script": "run_cmc_pipeline.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "cmc_ingest_map": {
        "name": "CMC 拉取全量币种列表",
        "description": "从 CMC API 拉取全量币种列表（listing/map），写入 src_cmc.cmc_asset_map。这是所有 CMC 后续步骤的前置步骤",
        "script": "ingest_cmc_map.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_ingest_info": {
        "name": "CMC 拉取币种详情",
        "description": "从 CoinMarketCap 拉取 asset_info（urls/描述/标签等），写入 src_cmc.cmc_asset_info",
        "script": "ingest_cmc_info.py",
        "default_args": ["--from-map-missing", "--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },
    "dl_pipeline": {
        "name": "DL 一键流水线",
        "description": "按依赖顺序自动执行：①拉协议列表 → ②资产入库(循环) → ③补充文档入口，失败即停",
        "script": "run_dl_pipeline.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "dl_ingest_protocols": {
        "name": "DL 拉取协议列表",
        "description": "从 DefiLlama 拉取全量协议列表，写入 src_dl.protocol_list",
        "script": "ingest_dl_protocols.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "stablecoin_supply": {
        "name": "稳定币总供给数据采集",
        "description": "从 DeFi Llama 拉取稳定币总供给历史，写入 biz.stablecoin_supply_daily（用于大盘净流入计算，加速大盘接口）",
        "script": "ingest_stablecoin_supply.py",
        "default_args": [],
        "category": "数据源采集",
    },

    # ═══ B1: 文档入口补充 ═══
    "cg_refresh_docs": {
        "name": "CG 补充文档入口",
        "description": "从 coin_info 的 links 中提取官网/文档/GitHub，写入 doc_source_entry",
        "script": "refresh_doc_source_entries_from_cg.py",
        "default_args": ["--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },
    "cg_refresh_docs_auto": {
        "name": "CG 补充文档入口（自动循环）",
        "description": "自动循环，每批200资产，直到全部处理完",
        "script": "refresh_doc_source_entries_from_cg_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_refresh_docs": {
        "name": "CMC 补充文档入口",
        "description": "从 cmc_asset_info 的 urls 中提取官网/文档/GitHub/Twitter/Telegram 等，写入 doc_source_entry",
        "script": "refresh_doc_source_entries_from_cmc.py",
        "default_args": ["--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_refresh_docs_auto": {
        "name": "CMC 补充文档入口（自动循环）",
        "description": "自动循环，每批200资产，直到全部处理完",
        "script": "refresh_doc_source_entries_from_cmc_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_backfill_assets": {
        "name": "CMC 资产全量入库",
        "description": "从 src_cmc.cmc_asset_map 单次批量写入 core.asset（未映射的资产）",
        "script": "refresh_core_assets_from_cmc.py",
        "default_args": ["--limit", "500"],
        "category": "数据源采集",
        "hidden": True,
    },
    "cmc_backfill_historical": {
        "name": "CMC 历史行情回填",
        "description": "从 CMC 历史行情 API 回填日级行情数据到 biz.asset_market_daily，解决 market-history 仅 3 天问题。默认回填 top 500 币种最近 90 天",
        "script": "ingest_cmc_historical_quotes.py",
        "default_args": ["--days", "90", "--top", "500"],
        "category": "数据源采集",
    },
    "cmc_backfill_assets_auto": {
        "name": "CMC 资产全量入库（自动循环）",
        "description": "自动循环，每批500资产，直到所有 CMC 资产都写入 core.asset",
        "script": "backfill_core_assets_from_cmc_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "dl_refresh_docs": {
        "name": "DL 补充文档入口",
        "description": "从 DefiLlama protocol_list 的 url/twitter 提取官网链接，写入 doc_source_entry",
        "script": "refresh_doc_source_entries_from_dl.py",
        "default_args": ["--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },
    "dl_refresh_docs_auto": {
        "name": "DL 补充文档入口（自动循环）",
        "description": "自动循环，每批200资产，直到全部处理完",
        "script": "refresh_doc_source_entries_from_dl_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "dexscreener_supplement": {
        "name": "DexScreener 补充文档入口",
        "description": "对无文档入口的资产，通过 DexScreener API 搜索官网/社交链接",
        "script": "supplement_doc_entries_from_dexscreener.py",
        "default_args": ["--limit", "50"],
        "category": "数据源采集",
        "hidden": True,
    },
    "dexscreener_supplement_auto": {
        "name": "DexScreener 补充文档入口（自动循环）",
        "description": "自动循环，每批50资产，通过 DexScreener 补充无文档入口资产",
        "script": "supplement_doc_entries_from_dexscreener_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "binance_supplement": {
        "name": "Binance 补充文档入口",
        "description": "对无文档入口的资产，通过 Binance Web3 API 搜索官网/社交链接",
        "script": "supplement_doc_entries_from_binance.py",
        "default_args": ["--limit", "50"],
        "category": "数据源采集",
        "hidden": True,
    },
    "binance_supplement_auto": {
        "name": "Binance 补充文档入口（自动循环）",
        "description": "自动循环，每批50资产，通过 Binance Web3 搜索补充无文档入口资产",
        "script": "supplement_doc_entries_from_binance_auto.py",
        "default_args": [],
        "category": "数据源采集",
        "hidden": True,
    },
    "dual_supplement": {
        "name": "双源补充文档入口",
        "description": "对无文档入口的资产，同时搜索 DexScreener + Binance 补充官网/社交链接",
        "script": "supplement_doc_entries_dual.py",
        "default_args": ["--limit", "50"],
        "category": "数据源采集",
        "hidden": True,
    },
    "dual_supplement_auto": {
        "name": "双源补充文档入口（自动循环）",
        "description": "自动循环，每批50资产，双源(DexScreener+Binance)补充无文档入口资产",
        "script": "supplement_doc_entries_dual_auto.py",
        "default_args": [],
        "category": "数据源采集",
    },

    # ═══ 第三方专项（DefiLlama 评级/审计 + TGE/融资 + 链上异常）═══
    "third_party_auto": {
        "name": "第三方评级/审计回填（自动循环）",
        "description": "拉取 DefiLlama 协议详情，提取审计链接与评级页写入 doc_source_entry，直到全部处理完（rating 缺失标记断点续跑）",
        "script": "phase_b2_third_party_auto.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "third_party_hacks": {
        "name": "链上异常事件采集（hacks）",
        "description": "拉取 DefiLlama /hacks 全量异常事件，按 defillamaId 映射资产，写入 biz.asset_hacks（结构化表）",
        "script": "phase_b2_third_party_hacks.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "third_party_raises_auto": {
        "name": "TGE/融资轮次采集（自动循环）",
        "description": "拉取 DefiLlama 协议详情 raises 字段，写入 biz.asset_raises（结构化表），直到全部处理完（dl_protocol_checked 标记断点续跑）",
        "script": "phase_b2_third_party_raises_auto.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "third_party": {
        "name": "第三方评级/审计回填（单批）",
        "description": "单批回填 DefiLlama 评级页与审计链接",
        "script": "phase_b2_third_party.py",
        "default_args": ["--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },
    "third_party_raises": {
        "name": "TGE/融资轮次采集（单批）",
        "description": "单批回填 TGE/融资轮次",
        "script": "phase_b2_third_party_raises.py",
        "default_args": ["--limit", "200"],
        "category": "数据源采集",
        "hidden": True,
    },

    # ═══ B2/B3: 文档爬取 ═══
    "b2_auto_loop": {
        "name": "B2 深度文档发现（自动循环）",
        "description": "从官网 HTML 抓取嵌入的 PDF/白皮书链接，含 SPA 检测",
        "script": "phase_b2_auto_loop.py",
        "default_args": [],
        "category": "文档采集",
    },
    "spa_browser_crawl": {
        "name": "B3 SPA 无头浏览器爬取",
        "description": "单次：用 Playwright 渲染 JS 页面，提取 B2 静态爬取无法处理的 SPA 网站文档链接",
        "script": "phase_b2_spa_browser_crawl.py",
        "default_args": ["--limit", "20", "--concurrency", "4"],
        "category": "数据源采集",
        "hidden": True,
    },
    "spa_browser_crawl_auto": {
        "name": "B3 SPA 无头浏览器爬取（自动循环）",
        "description": "自动循环，Playwright 渲染 JS 页面，批量处理 needs_browser=TRUE 的 SPA 网站",
        "script": "phase_b2_spa_browser_crawl_auto.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "github_activity": {
        "name": "GitHub 开发活跃度采集",
        "description": "从 doc_source_entry 提取 GitHub 仓库，拉取开发活跃度数据",
        "script": "collect_github_activity.py",
        "default_args": ["--limit", "50"],
        "category": "数据源采集",
        "hidden": True,
    },

    # ═══ B4: AI 噪声清理 ═══
    "b2_ai_noise_clean_auto": {
        "name": "B4 AI 噪声清理（自动循环）",
        "description": "自动循环，每轮2000条，规则秒删+AI高速筛，总上限10万条",
        "script": "phase_b2_ai_noise_clean_auto.py",
        "default_args": [],
        "category": "AI 筛选",
        "hidden": True,
    },
    "b2_ai_noise_clean_by_asset": {
        "name": "B4 AI 噪声清理（按资产分组）",
        "description": "按资产聚合域名，AI 一次判断该资产所有域名是否噪声",
        "script": "phase_b2_ai_noise_clean_by_asset.py",
        "default_args": ["--execute"],
        "category": "AI 筛选",
        "hidden": True,
    },
    "b2_ai_noise_clean_by_asset_auto": {
        "name": "B4 AI 噪声清理（按资产·自动循环）",
        "description": "智能聚合：每轮20个资产，AI 按域名粒度批量判断，效率远超逐条模式",
        "script": "phase_b2_ai_noise_clean_by_asset_auto.py",
        "default_args": [],
        "category": "AI 筛选",
    },

    # ═══ C: 投研分析 ═══
    "c_extract_tokenomics": {
        "name": "C 代币经济学提取",
        "description": "多源聚合（官网/白皮书/Docs + API）→ LLM 提取结构化 tokenomics 数据",
        "script": "phase_c_extract_tokenomics.py",
        "default_args": [],
        "category": "投研分析",
        "requires_asset_id": True,
        "arg_label": "asset-id",
        "force_arg": "--force",  # 单币调用始终强制覆盖
        "hidden": True,  # 主任务面板不显示，通过投研分析面板调用
    },
    # 盘面衍生品因子相关性投研（CVD/多空比/OI/基差/爆仓 ↔ 价格，Coinglass 全年历史）
    # 容器内执行（DB 内网访问，避开本地→云数据库跨公网带宽瓶颈）
    "cg_factor_corr_4h": {
        "name": "盘面因子相关性投研 4h（180天）",
        "description": "CVD/多空比/OI/基差/爆仓不对称 ↔ 价格 桶级相关性（@4h，180 天样本）",
        "script": "research_cg_factor_corr.py",
        "default_args": ["--interval", "4h", "--ratio-type", "top_position"],
        "category": "投研分析",
    },
    "cg_factor_corr_12h": {
        "name": "盘面因子相关性投研 12h（360天）",
        "description": "CVD/多空比/OI/基差/爆仓不对称 ↔ 价格 桶级相关性（@12h，全年样本）",
        "script": "research_cg_factor_corr.py",
        "default_args": ["--interval", "12h", "--ratio-type", "top_position"],
        "category": "投研分析",
    },
    # S1-S8 盘面八象限场景回测（P×OI×CVD×VOL，Coinglass 全年历史）
    "cg_s1s8_4h": {
        "name": "S1-S8 八象限场景回测 4h（180天）",
        "description": "P×OI×CVD×VOL 八场景后续价格表现回测（@4h，180 天样本）",
        "script": "research_cg_s1s8_backtest.py",
        "default_args": ["--interval", "4h"],
        "category": "投研分析",
    },
    "cg_s1s8_12h": {
        "name": "S1-S8 八象限场景回测 12h（360天）",
        "description": "P×OI×CVD×VOL 八场景后续价格表现回测（@12h，全年样本）",
        "script": "research_cg_s1s8_backtest.py",
        "default_args": ["--interval", "12h"],
        "category": "投研分析",
    },
    # S3/S4 × OI 增幅强度分档回测（检验拥挤回落是否集中在极端桶，含成本线）
    "cg_s1s8_strength_4h": {
        "name": "S3/S4 × OI 强度分档回测 4h",
        "description": "S3 做空 / S4 做多按 OI 增幅分 5 档 + 0.3% 成本线（@4h）",
        "script": "research_cg_s1s8_strength.py",
        "default_args": ["--interval", "4h"],
        "category": "投研分析",
    },
    "cg_s1s8_strength_12h": {
        "name": "S3/S4 × OI 强度分档回测 12h",
        "description": "S3 做空 / S4 做多按 OI 增幅分 5 档 + 0.3% 成本线（@12h 全年）",
        "script": "research_cg_s1s8_strength.py",
        "default_args": ["--interval", "12h"],
        "category": "投研分析",
    },
    # 深度缩量 × OI × 价格方向 组合回测
    "cg_vol_deep_combo_4h": {
        "name": "深度缩量×OI×价格方向 组合回测 4h",
        "description": "深缩(VR<0.3) × OI增/降 × 涨后/跌后 三维 8 组（@4h）",
        "script": "research_cg_vol_deep_combo.py",
        "default_args": ["--interval", "4h"],
        "category": "投研分析",
    },
    "cg_vol_deep_combo_12h": {
        "name": "深度缩量×OI×价格方向 组合回测 12h",
        "description": "深缩(VR<0.3) × OI增/降 × 涨后/跌后 三维 8 组（@12h 全年）",
        "script": "research_cg_vol_deep_combo.py",
        "default_args": ["--interval", "12h"],
        "category": "投研分析",
    },
    # 盘面因子组合净值回测（深缩做多 + S3 放量做空）
    "cg_combo_equity_12h": {
        "name": "盘面因子组合净值回测 12h",
        "description": "深缩做多 + S3放量做空 多币等权组合，净值/年化/回撤/夏普（@12h 全年）",
        "script": "research_cg_combo_equity.py",
        "default_args": ["--interval", "12h", "--max-pos", "8"],
        "category": "投研分析",
    },
    "cg_combo_equity_4h": {
        "name": "盘面因子组合净值回测 4h",
        "description": "深缩做多 + S3放量做空 多币等权组合，净值/年化/回撤/夏普（@4h）",
        "script": "research_cg_combo_equity.py",
        "default_args": ["--interval", "4h", "--max-pos", "12"],
        "category": "投研分析",
    },
    # 涨幅榜 × 深缩排序 分档回测（24h 涨幅>0 池内按缩量分 5 档）
    "cg_gainer_deepvol_4h": {
        "name": "涨幅榜×深缩排序 分档回测 4h",
        "description": "24h涨幅>0 候选池内按 VOL_ratio 分 5 档，看 H4/H8/H12/H24 单调性（@4h）",
        "script": "research_cg_gainer_deepvol_quintile.py",
        "default_args": ["--interval", "4h"],
        "category": "投研分析",
    },
    "cg_gainer_deepvol_12h": {
        "name": "涨幅榜×深缩排序 分档回测 12h",
        "description": "24h涨幅>0 候选池内按 VOL_ratio 分 5 档，看 H12/H24/H48/H72 单调性（@12h）",
        "script": "research_cg_gainer_deepvol_quintile.py",
        "default_args": ["--interval", "12h"],
        "category": "投研分析",
    },
    # VOL 量能强度分档回测（缩量要多缩才有效？）
    "cg_vol_buckets_4h": {
        "name": "VOL 量能强度分档回测 4h",
        "description": "VOL_ratio 深度缩量→深度放量分档 + S1-S8×四大类（@4h）",
        "script": "research_cg_vol_buckets.py",
        "default_args": ["--interval", "4h"],
        "category": "投研分析",
    },
    "cg_vol_buckets_12h": {
        "name": "VOL 量能强度分档回测 12h",
        "description": "VOL_ratio 深度缩量→深度放量分档 + S1-S8×四大类（@12h 全年）",
        "script": "research_cg_vol_buckets.py",
        "default_args": ["--interval", "12h"],
        "category": "投研分析",
    },
    # ═══ 链上数据 ═══
    "chain_holder_snapshot": {
        "name": "链上持仓快照采集",
        "description": "从 Etherscan/BSCScan 拉取代币 Top 持有者，计算持仓集中度",
        "script": "phase_chain_holder_batch.py",
        "default_args": ["--all-chains", "--limit", "50"],
        "category": "链上数据",
        "hidden": True,
    },
    "chain_holder_snapshot_auto": {
        "name": "链上持仓快照采集（每日单次）",
        "description": "每天运行一次，拉取全部有合约地址资产的 Top 持有者数据",
        "script": "phase_chain_holder_snapshot_auto.py",
        "default_args": [],
        "category": "链上数据",
    },
    "chain_transfer_monitor": {
        "name": "大额转账监控",
        "description": "从 Etherscan/BSCScan 拉取大额转账，标记转入交易所的潜在砸盘信号",
        "script": "phase_chain_transfer_monitor.py",
        "default_args": ["--limit", "50"],
        "category": "链上数据",
        "hidden": True,
    },
    "chain_transfer_monitor_auto": {
        "name": "大额转账监控（告警模式·自动循环）",
        "description": "后台轮询增量大额转账，只标记转入交易所的告警，不存所有明细",
        "script": "phase_chain_transfer_monitor_auto.py",
        "default_args": [],
        "category": "链上数据",
        "hidden": True,
    },
    "collect_exchange_wallets": {
        "name": "CEX 地址自动收集",
        "description": "社区公开地址库+快照标签反查，分级入库（high/medium/low），默认 dry-run 需 --apply",
        "script": "collect_exchange_wallets.py",
        "default_args": ["--chains", "eth,bsc", "--sources", "community,ethplorer"],
        "category": "链上数据",
    },
    # ═══ 诊断 ═══
    "diag_noise": {
        "name": "噪声诊断报告",
        "description": "查看今日新增文档链接的噪声情况（域名分布、噪声占比、采样）",
        "script": "diag_noise_report.py",
        "default_args": [],
        "category": "诊断",
    },
    "diag_pipeline": {
        "name": "数据链路诊断",
        "description": "全链路检查：数据源→doc_source_entry→deep_crawl→AI检查，各环节健康度",
        "script": "diag_data_pipeline.py",
        "default_args": [],
        "category": "诊断",
    },
    "diag_high_entry": {
        "name": "高条目资产污染溯源",
        "description": "分析文档链接>500的代币，定位污染链路（种子→域名→噪声量）",
        "script": "diag_high_entry_assets.py",
        "default_args": [],
        "category": "诊断",
    },

    # ═══ 维护 ═══
    "cleanup_pollution": {
        "name": "清理 GitHub 跨仓库污染",
        "description": "删除 github.com deep_crawl 条目并重置爬取状态，修复 asset_id 大规模污染",
        "script": "diag_cleanup_pollution.py",
        "default_args": [],
        "category": "维护",
        "hidden": True,
    },
    "reset_high_entry": {
        "name": "重置高条目资产（>500条）",
        "description": "删除 >500条 deep_crawl 的资产的全部 deep_crawl 链接，重置 deep_crawled_at",
        "script": "reset_high_entry_assets.py",
        "default_args": ["--execute"],
        "category": "维护",
    },
    "cmc_backfill_missing_urls": {
        "name": "CMC 补缺缺失链接",
        "description": "回填 CMC urls 中存在但 doc_source_entry 缺失的链接（如官网/文档，曾被 B2 覆盖 provenance 后误删）。每批200资产自动循环，直到补完，可与 AI 分类错峰执行避免争锁",
        "script": "backfill_doc_source_entries_from_cmc.py",
        "default_args": ["--batch-size", "200", "--max-batches", "100"],
        "category": "维护",
    },
    "backfill_ai_classify_official": {
        "name": "官网内容主题 AI 补分类",
        "description": "对 official_website 入口抓正文，用 LLM 补 content_topics（白皮书/文档/代币经济学/审计等），供投研资料完整性清单使用。已做 PG 重启自动重连，可断点续跑",
        "script": "backfill_ai_classify_links.py",
        "default_args": ["--entry-types", "official_website"],
        "category": "维护",
    },
    "backfill_ai_classify_retry_failed": {
        "name": "官网补分类失败重试",
        "description": "重跑官网内容主题 AI 补分类的失败项（classify_method='ai_failed' 的 official_website），多为临时网络/限速/LLM 抖动，可安全重试",
        "script": "backfill_ai_classify_links.py",
        "default_args": ["--method", "ai_failed", "--entry-types", "official_website"],
        "category": "维护",
    },
    "relabel_entry_types": {
        "name": "链接类型批量重标",
        "description": "按标准分类器（taxonomy/classify_link）重标 entry_type：修复 github.com 漏标、回滚 github.io 误标、把 whitepaper/litepaper URL 标为 whitepaper_page",
        "script": "backfill_classify_links.py",
        "default_args": ["--relabel-entry-types", "--upgrade-whitepaper"],
        "category": "维护",
        "hidden": True,
    },
    "cleanup_thesis_duplicates": {
        "name": "清理 thesis 重复行",
        "description": "删除 biz.research_thesis 中按 (asset_id, source_notebook_id) 重复的较旧记录，并补唯一约束",
        "script": "cleanup_research_thesis_duplicates.py",
        "default_args": [],
        "category": "维护",
        "hidden": True,
    },
    "data_sync_daily": {
        "name": "每日数据同步/矫正总调度",
        "description": "按依赖顺序串起所有同步/对齐/去重/兜底任务：赛道→去重→文档入口→第三方→supply对齐→diff→链接重标→解锁→KOL回测",
        "script": "run_data_sync_daily.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "asset_dedup": {
        "name": "资产同名重复合并",
        "description": "合并 core.asset 中 symbol+name 完全相同的真重复记录（如 CG 空壳 + CMC 有合约），迁移所有关联数据后删除冗余",
        "script": "dedup_assets.py",
        "default_args": ["--apply"],
        "category": "维护",
        "hidden": True,
    },
    "sync_core_supply": {
        "name": "主表 supply/市值对齐 CMC",
        "description": "以 CMC 最新快照为权威源，同步 core.asset 的 circulating_supply/total_supply/market_cap/rank 字段，消除跨源不一致与长尾缩放脏数据",
        "script": "sync_core_supply_from_cmc.py",
        "default_args": ["--sync"],
        "category": "维护",
        "hidden": True,
    },
    "ingest_dl_tvl_daily": {
        "name": "TVL 每日聚合",
        "description": "将 src_dl.protocol_list 的最新 TVL 快照聚合到 biz.protocol_metric_daily（幂等写入）",
        "script": "ingest_dl_tvl_daily.py",
        "default_args": [],
        "category": "数据源采集",
    },
    "kol_backtest_batch": {
        "name": "KOL 信号回测",
        "description": "对未回测的 KOL prediction 信号用日频行情做简化回测（默认止损10%/止盈20%/持仓30天），结果写回 kol_signal.backtest_* 并更新博主胜率",
        "script": "kol_backtest_batch.py",
        "default_args": [],
        "category": "KOL",
    },
    "catalyst_run_all": {
        "name": "催化剂全链路（摄入→AI→thesis）",
        "description": "催化剂完整 runbook：全源增量摄入 → AI 预处理(批量200) → 游标模式 thesis 重生。合并自原 ingest_all / ai_process / thesis_regen 三子任务，单次运行完成整条管道；原 cursor 验证子任务并入单次重生（游标模式每次运行自然推进，无需独立任务）。",
        "script": "catalyst_run_all.py",
        "default_args": [],
        "category": "催化剂",
    },
    "social_heat_batch": {
        "name": "社交热度批量采集",
        "description": "按市值降序批量采集社交热度（跳过稳定币），每日 500 币",
        "script": "phase_c_social_heat_batch.py",
        "default_args": ["--limit", "500", "--delay", "0.5", "--timeout", "60"],
        "category": "投研数据提取",
    },
    "token_unlocks_batch": {
        "name": "代币解锁批量爬取",
        "description": "批量爬取代币解锁时间表（tokenomics.com 优先 / tokenomist.ai 兜底）。默认处理 300 个待采集资产；含 not_found 墓碑 + 30 天冷却，避免重复爬取",
        "script": "phase_chain_token_unlocks_batch.py",
        "default_args": ["--limit", "300", "--delay", "1", "--timeout", "60"],
        "category": "投研数据提取",
    },
    "sync_unlock_events": {
        "name": "解锁事件结构化同步",
        "description": "将 asset_token_unlocks 的 JSON 解锁事件全量同步到 asset_unlock_event 结构化表（解锁榜/监控消费）",
        "script": "sync_unlock_events_from_json.py",
        "default_args": [],
        "category": "投研数据提取",
    },
    "rescan_low_conf_no_content": {
        "name": "历史无正文回扫",
        "description": "回扫低置信度 ai_content（conf≤0.6）链接，重新抓正文确认：抓不到则标 needs_browser 交 SPA 重抓，抓到则保留",
        "script": "rescan_low_conf_no_content.py",
        "default_args": [],
        "category": "维护",
    },
    "probe_no_content_execute": {
        "name": "无正文链接甄别（删死链）",
        "description": "探测无正文链接并删除真死链（404/域名失效），保留反爬/JS渲染链接供重抓",
        "script": "probe_no_content_links.py",
        "default_args": ["--execute"],
        "category": "维护",
    },

    # ═══ CM 链上指标：日常增量与验证 ═══
    "cm_validate_onchain": {
        "name": "CM 验证链上指标",
        "description": "验证入库结果：row count、MVRV 极值抽查、空值处理",
        "script": "validate_cm_onchain.py",
        "default_args": [],
        "category": "CM 链上指标",
    },
    "cm_incremental": {
        "name": "CM 增量拉取 T-1",
        "description": "增量模式：仅拉取昨日完整日数据，保持链上指标持续更新",
        "script": "backfill_cm_onchain.py",
        "default_args": ["--incremental"],
        "category": "CM 链上指标",
    },
    # ═══ OBM 链上指标 ═══
    "obm_download": {
        "name": "OBM 从 GitHub 下载数据",
        "description": "从 GitHub 下载 23 项 BTC 链上指标 CSV 到 /app/data_external/obm",
        "script": "download_obm_data.py",
        "default_args": ["--out", "/app/data_external/obm"],
        "category": "OBM 链上指标",
    },
    "obm_ingest": {
        "name": "OBM BTC 链上指标入库",
        "description": "从 data_external/obm/*.csv 读取 Open Bitcoin Metrics 23 项 BTC 链上指标，upsert 到 biz.obm_btc_daily（长表）",
        "script": "ingest_obm_btc_daily.py",
        "default_args": [],
        "category": "OBM 链上指标",
    },

    # ═══ 盘面异动扫描：数据回填 / 流式采集（P1/P0 补全）═══
    "scan_klines_backfill_2022": {
        "name": "盘面扫描·K 线历史回填至 2022-11",
        "description": "1h K 线 --fill-earlier 补 2022-11-09 起的更早缺口（2022-12-27 之前，按各币实际上线时间截断；幂等不重写已有）",
        "script": "phase_scan_klines.py",
        "default_args": ["--intervals", "1h", "--fill-earlier", "--backfill-days", "1440"],
        "category": "盘面扫描",
    },
    "backtest_anov": {
        "name": "回测·AnoV 异常变化强度因子 × A/B 信号",
        "description": "AnoV（量变化率 top30% 均值，quote_vol 近似）对 A/B 信号分桶+过滤规则回测。容器内网跑全量快；可加 --start 2026-01-01 等缩样本",
        "script": "backtest_anov.py",
        "default_args": [],
        "category": "回测",
    },
    "backtest_divergence": {
        "name": "回测·顶背离（价格新高×RSI/量未新高）× A/B 做多信号",
        "description": "顶背离负向过滤器回测：信号 bar 收盘判定（价格创新高但 RSI/成交量未创新高），看「有背离」子集期望是否显著低于全池。可加 --start 2026-01-01 缩样本",
        "script": "backtest_divergence.py",
        "default_args": [],
        "category": "回测",
    },
    "backtest_cooldown": {
        "name": "回测·冷却时间扫描（同币同类型去重）× A/B 做多信号",
        "description": "扫描信号发射层冷却 C∈{0..168}h：保留笔数/剔除率/总PnL/单笔/PF，判断更长冷却的 trade-off。复刻 scan_gainers_v2 的 COOLDOWN_H 口径。可加 --start 2026-01-01",
        "script": "backtest_cooldown.py",
        "default_args": [],
        "category": "回测",
    },
    "binance_api_probe": {
        "name": "实盘·币安子账户 API 探针",
        "description": "容器内验证 papi 网络 + Key 签名 + PM 账户余额/下单。必须在容器跑（本地 IP 被币安拦截）",
        "script": "binance_api_probe.py",
        "default_args": [],
        "category": "实盘",
    },
    "pm_client_verify": {
        "name": "实盘·PM 客户端直接验证",
        "description": "绕过 SIGNAL_TRADE_ENABLED，直接调 BinanceFuturesClient 的 get_balance/set_leverage/open_position 完整验证 PM 下单链路",
        "script": "_pm_client_verify.py",
        "default_args": [],
        "category": "实盘",
    },
    "check_wallet": {
        "name": "实盘·查 API Key 权限 + 资金/PM 账户余额",
        "description": "查 api.binance.com/sapi/v1/account/apiRestrictions + 资金账户 USDT 余额 + PM 账户余额",
        "script": "_check_wallet.py",
        "default_args": [],
        "category": "实盘",
    },
    "realtime_preflight": {
        "name": "实盘·上线前预检（fapi 域名+余额+持仓+开关）",
        "description": "确认客户端走 fapi + 账户余额/持仓/挂单 + SIGNAL_TRADE_ENABLED 开关。上线前必跑",
        "script": "realtime_preflight.py",
        "default_args": [],
        "category": "实盘",
    },
    "execute_gainers_v2": {
        "name": "实盘·盘面信号执行器（dry-run）",
        "description": "读取 scan_gainer_signal 白名单信号→风控→下单准备。默认 dry-run（真实下单需 SIGNAL_TRADE_ENABLED=1 + --apply）",
        "script": "execute_gainers_v2.py",
        "default_args": [],
        "category": "实盘",
    },
    "execute_gainers_v2_apply": {
        "name": "实盘·盘面信号执行器（真实下单）",
        "description": "⚠️ 真实下单！需要 Zeabur 环境变量 SIGNAL_TRADE_ENABLED=1。3x/60U 做多（SHORT_LONG）+ 1x/20U 中线（MID_LONG 仅 B右上角）",
        "script": "execute_gainers_v2.py",
        "default_args": ["--apply"],
        "category": "实盘",
        "hidden": True,
    },
    "scan_oi_backfill": {
        "name": "盘面扫描·OI 历史回填",
        "description": "Binance openInterestHist 免费回填最近 ~30 天 1h OI 到 oi_cvd_snapshot（断点续跑，跳过已覆盖；回测前置数据）",
        "script": "phase_backfill_oi_history.py",
        "default_args": [],
        "category": "盘面扫描",
    },
    "scan_funding_backfill": {
        "name": "盘面扫描·funding 历史回填",
        "description": "Binance fundingRate 免费回填 ~333 天 8h 资金费率到 funding_rate_hist（回测 funding 消融 + 拥挤度标签历史序列）",
        "script": "phase_backfill_funding_history.py",
        "default_args": ["--full"],
        "category": "盘面扫描",
    },
    "scan_cvd_ws_collector": {
        "name": "盘面扫描·CVD 流式采集（常驻）",
        "description": "WebSocket aggTrade 全市场精确 CVD 流式采集 → oi_cvd_snapshot 5m 桶（评审 §5.1 官方路径；常驻进程，可在任务列表停止）",
        "script": "phase_cvd_ws_collector.py",
        "default_args": [],
        "category": "盘面扫描",
    },
    "scan_execute_signal": {
        "name": "盘面扫描·P4 执行层（dry-run）",
        "description": "主池 high 置信 P↑OI↑ 多头信号 → 风控（ATR 底线+AI 止损+2% 硬顶）→ dry-run 打印意图 + 审计落库（--live 需 SIGNAL_TRADE_ENABLED=1）",
        "script": "phase_execute_scan_signal.py",
        "default_args": [],
        "category": "盘面扫描",
    },
    "scan_cvd_ready_check": {
        "name": "盘面扫描·CVD 数据就绪检查",
        "description": "检查精确 CVD 积累天数，达到 14 天阈值后自动发邮件提醒跑维度回测（拆 S1/S2、S7/S8）",
        "script": "phase_check_cvd_ready.py",
        "default_args": [],
        "category": "盘面扫描",
    },
    # ═══ 涨幅榜周期回测：1h K 线历史回填到 2020（测 ≥2 轮周期）═══
    "backfill_cycle_2020": {
        "name": "涨幅榜周期回测·1h K线回填到2020",
        "description": "把 525 个 USDT 永续 1h K线 + 资金费率回填到 2020-01-01（覆盖 ≥2 轮周期：2020减半牛→21-22熊→23-26周期；1 worker + 0.8s 间隔防 429；断点续跑，预计 2~5h，后台运行勿重复提交）",
        "script": "backfill_cycle_history.py",
        "default_args": ["--start-date", "2020-01-01", "--workers", "1", "--gap", "0.8"],
        "category": "维护",
    },
}


# ── 页面路由 ──

@app.route("/healthz")
def healthz():
    """健康检查：Zeabur 用来判断服务是否就绪"""
    return jsonify({"ok": True, "status": "alive"})

@app.route("/")
def index():
    # 运维任务定义不再随首页 HTML 下发，须鉴权后通过 /api/task_defs 获取
    return render_template("index.html")


@app.route("/depth")
def depth_page():
    """CCKLINE-DEPTH-20261229 · BTC 盘口深度 + 清算双轨独立页（不拖首页首屏）。"""
    return render_template("depth.html")


@app.route("/changelog")
def changelog_page():
    """P2 刀 4 / C3：公开更新日志（单一真相 workbench/CHANGELOG.md，随 bind-mount 生效）。"""
    from changelog_view import render_markdown
    md_file = Path(__file__).resolve().parent / "CHANGELOG.md"
    try:
        md = md_file.read_text(encoding="utf-8")
    except OSError:
        md = "# 更新日志\n\n暂无日志内容。"
    return render_template(
        "changelog.html",
        content=render_markdown(
            md,
            deploy_commit=os.environ.get("APP_COMMIT") or os.environ.get("DEPLOY_COMMIT") or "",
            deployed_at=os.environ.get("APP_DEPLOYED_AT") or "",
        ),
    )


@app.route("/kol")
def kol_monitor():
    """KOL 信号监控面板。"""
    if not _kol_loaded:
        return "KOL 模块未加载（启动时导入失败），请检查日志。", 503
    return render_template("kol.html", active="kol")


# ── 催化剂逐步追溯（子页面） ──
# trace 日志目录与 catalyst.catalyst_trace 模块保持一致（支持 CATALYST_TRACE_DIR 覆盖）
TRACE_DIR = Path(os.environ.get(
    "CATALYST_TRACE_DIR",
    str(Path(__file__).resolve().parent / "output" / "catalyst_trace"),
))

# 追溯页的纯逻辑（阶段顺序 / 字段图例 / 视图分层 / 通过原因 / 标题回填）集中在
# catalyst.catalyst_trace 模块，app.py 只保留 HTTP 层，便于离线单测。
try:
    from catalyst.catalyst_trace import (  # noqa: E402
        TRACE_STAGE_ORDER,
        TRACE_METRIC_LEGEND,
        USER_DICT_CN,
        trace_stage_sort_key,
        trace_is_key_row,
        trace_derive_pass_reason,
        trace_enrich_from_db,
    )
except Exception as _e:  # pragma: no cover - 导入失败时页面降级（不应发生在正常部署）
    print(f"[WARN] catalyst_trace 展示辅助导入失败，追溯页功能降级: {_e}")

    TRACE_STAGE_ORDER = []
    TRACE_METRIC_LEGEND = {}
    USER_DICT_CN = {}

    def trace_stage_sort_key(item):
        return 0

    def trace_is_key_row(rec):
        return True

    def trace_derive_pass_reason(rec):
        return rec.get("reason")

    def trace_enrich_from_db(entries, conn):
        return entries


@app.route("/catalyst")
def catalyst_dashboard_page():
    """催化剂决策台：面向投研决策的可动作信号 / 观察池 / 事件流。"""
    return render_template("catalyst.html", active="catalyst")


@app.route("/catalyst/trace")
def catalyst_trace_page():
    """催化剂管道逐步追溯子页面（审计/调参用）：每步筛选的通过/被拦 + 原因 + 数值。"""
    return render_template("catalyst_trace.html")


@app.route("/api/catalyst/trace")
def api_catalyst_trace():
    """催化剂管道逐步追溯日志（读 trace JSONL，按天分文件）。

    Query params:
        date:        YYYY-MM-DD，默认最新有数据的日期
        stage:       步骤过滤（L1_classify / G1_grade / G2_resonance / G6_signal /
                     SO_second_order / SO_resonance_refresh / G3G5_recalc），
                     支持逗号分隔多阶段
        catalyst_id: 催化剂 ID 过滤
        asset_id:    资产 ID 过滤
        passed:      '1'=仅通过 / '0'=仅被拦
        q:           标题/币种/催化剂 ID 模糊搜索
        view:        'key'=关键决策视图（折叠 G6 通过洪水，默认不折叠）
        limit:       最多返回条数，默认 200，最大 1000
    """
    try:
        from collections import defaultdict

        date_str = request.args.get("date") or ""
        stage = request.args.get("stage") or ""
        stage_set = {s.strip() for s in stage.split(",") if s.strip()}
        catalyst_id = request.args.get("catalyst_id", type=int)
        asset_id = request.args.get("asset_id", type=int)
        passed_arg = request.args.get("passed")
        view = (request.args.get("view") or "").strip()
        q = (request.args.get("q") or "").strip()
        try:
            limit = max(1, min(int(request.args.get("limit", 200)), 1000))
        except (TypeError, ValueError):
            limit = 200

        # 可用日志文件：明文 .jsonl 与压缩 .jsonl.gz 都要算。
        # 2026-12-05 保留策略上线后，7 天前的日志会被压成 .gz；
        # 若只认 *.jsonl，历史日期会在页面上凭空消失（回归）。
        trace_files = {}  # date -> path
        if TRACE_DIR.is_dir():
            for p in TRACE_DIR.glob("*.jsonl*"):
                name = p.name
                if name.endswith(".jsonl.gz"):
                    d = name[: -len(".jsonl.gz")]
                elif name.endswith(".jsonl"):
                    d = name[: -len(".jsonl")]
                else:
                    continue
                prev = trace_files.get(d)
                # 同一天明文与 .gz 并存（压缩后未删原文件）时取明文
                if prev is None or prev.name.endswith(".jsonl.gz"):
                    trace_files[d] = p
        dates = sorted(trace_files, reverse=True)

        # 选择要读取的文件：指定日期 → 该日期；否则最新有数据的
        selected = []
        if date_str:
            if date_str in trace_files:
                selected = [trace_files[date_str]]
        elif dates:
            date_str = dates[0]
            selected = [trace_files[date_str]]

        # 读取 + 过滤（q 延后到回填 title/symbol 之后再过滤）
        entries = []
        for f in selected:
            try:
                opener = gzip.open if f.name.endswith(".gz") else open
                with opener(f, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if stage_set and rec.get("stage") not in stage_set:
                            continue
                        if catalyst_id is not None and rec.get("catalyst_id") != catalyst_id:
                            continue
                        if asset_id is not None and rec.get("asset_id") != asset_id:
                            continue
                        if passed_arg in ("1", "0"):
                            if bool(rec.get("passed")) != (passed_arg == "1"):
                                continue
                        entries.append(rec)
            except OSError:
                continue

        # 读取层回填 title/symbol（P0-1）；DB 不可用时保持原样，页面仍可用
        if entries:
            try:
                from crypto_research.config import get_settings
                from crypto_research.db.conn import get_connection

                settings = get_settings(require_database=True)
                with get_connection(settings.database_url) as conn:
                    trace_enrich_from_db(entries, conn)
            except Exception as _e:
                print(f"[WARN] catalyst trace 标题/币种回填失败（页面仍可用）: {_e}")

        # q 搜索（标题 / 币种 / 催化剂 ID）
        if q:
            ql = q.lower()
            entries = [
                r for r in entries
                if ql in str(r.get("title") or "").lower()
                or ql in str(r.get("symbol") or "").lower()
                or q in str(r.get("catalyst_id") or "")
            ]

        # 分步统计（基于显式过滤后的全量，不受 view/limit 影响）
        stage_stats = defaultdict(lambda: {"passed": 0, "dropped": 0})
        for r in entries:
            s = stage_stats.setdefault(r.get("stage") or "?", {"passed": 0, "dropped": 0})
            if r.get("passed"):
                s["passed"] += 1
            else:
                s["dropped"] += 1

        # 视图分层：key = 折叠 G6 通过洪水（只影响列表，不影响上方统计卡）
        if view == "key":
            entries = [r for r in entries if trace_is_key_row(r)]

        # 通过原因回填（P1-3）
        for r in entries:
            if r.get("passed") and not r.get("reason"):
                r["reason"] = trace_derive_pass_reason(r)

        total = len(entries)
        # 时间倒序 + 截断
        entries.sort(key=lambda r: r.get("ts", ""), reverse=True)
        entries = entries[:limit]

        summary = [
            {"stage": k, "passed": v["passed"], "dropped": v["dropped"]}
            for k, v in stage_stats.items()
        ]
        summary.sort(key=trace_stage_sort_key)

        return jsonify({
            "ok": True,
            "date": date_str,
            "dates": dates,
            "total": total,
            "entries": entries,
            "summary": summary,
            "legend": TRACE_METRIC_LEGEND,
            "view": view,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── API 路由 ──


@app.route("/api/depth/probe")
@ops_auth_required
def api_depth_probe():
    """刀 0 生产出口只读探针闸门：在容器内实测各免费公开 API 可达性/档位/限频。

    受 OPS_API_TOKEN fail-closed 保护；只读，不写库、不执行任务、不接交易。
    """
    from depth.probe import run_probe
    try:
        return jsonify(run_probe(with_ip=True))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"探针异常：{type(e).__name__}: {str(e)[:160]}"}), 503


@app.route("/api/version")
def api_version():
    """只读部署版本标识（CCKLINE-P1R 挂起项 1）：供 main 与线上两端对账。

    优先级：环境变量 APP_COMMIT（update.sh 写入 scripts/.env）→ 部署标记文件 → .git。
    同时返回静态资源 md5 指纹，区分「代码已合入 main」与「容器已重建生效」。
    """
    import hashlib
    from pathlib import Path as _Path

    commit = (os.environ.get("APP_COMMIT") or os.environ.get("DEPLOY_COMMIT") or "").strip()
    deployed_at = (os.environ.get("APP_DEPLOYED_AT") or "").strip()
    if not commit:
        for marker in (_Path("/app/scripts/.deploy_commit"), _Path(__file__).parent.parent / ".deploy_commit"):
            try:
                if marker.exists():
                    commit = marker.read_text(encoding="utf-8").strip()
                    break
            except OSError:
                pass
    if not commit:
        try:
            import subprocess
            out = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(Path(__file__).resolve().parent),
                stderr=subprocess.DEVNULL, timeout=2,
            )
            commit = out.decode("utf-8", "replace").strip()
        except Exception:
            pass

    def _md5(fname):
        try:
            p = Path(__file__).resolve().parent / "static" / fname
            return hashlib.md5(p.read_bytes()).hexdigest()[:8] if p.exists() else None
        except OSError:
            return None

    return jsonify({
        "ok": True,
        "commit": commit or None,
        "commit_short": commit[:8] if commit else None,
        "deployed_at": deployed_at or None,
        "static_js_md5": _md5("workbench.js"),
        "static_css_md5": _md5("workbench.css"),
        "source": "env" if os.environ.get("APP_COMMIT") else "fallback",
    })


_BRIEF_CACHE_TTL = 20.0
_BRIEF_CACHE: dict = {"ts": 0.0, "payload": None}


@app.route("/api/overview-brief")
def api_overview_brief():
    """P2 刀 1 / C1：访客首屏一句话概况（轻量，复用早报快照 + canonical 视图）。"""
    try:
        if request.args.get("refresh") != "1" and _BRIEF_CACHE["payload"] is not None:
            if time.time() - _BRIEF_CACHE["ts"] < _BRIEF_CACHE_TTL:
                return jsonify(_BRIEF_CACHE["payload"])
        from overview_brief import build_overview_brief_from_pool
        try:
            from catalyst.routes import get_cached_overview
        except Exception:
            get_cached_overview = lambda: None

        data = build_overview_brief_from_pool(overview_cache=get_cached_overview())
        _BRIEF_CACHE["ts"] = time.time()
        _BRIEF_CACHE["payload"] = data
        return jsonify(data)
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e),
            "headline": None,
            "metrics": [],
            "generated_at": None,
        }), 500


@app.route("/api/snapshot", methods=["POST"])
def api_snapshot_create():
    """P2 刀 3 / C2：保存一次读取的展示快照，供「复制此刻链接」真回看（90 天保留）。"""
    try:
        from display_snapshot import create_snapshot
        from catalyst import db as _catalyst_db
        body = request.get_json(silent=True) or {}
        scope = str(body.get("scope") or "").strip()
        payload = body.get("payload")
        if not isinstance(payload, (dict, list)):
            return jsonify({"ok": False, "error": "payload 必须为展示对象或数组"}), 400
        with _catalyst_db.get_conn() as conn:
            rec = create_snapshot(
                conn, scope, payload,
                source_urls=body.get("source_urls"),
                caliber_note=body.get("caliber_note"),
                as_of=body.get("as_of"),
            )
        rec["ok"] = True
        rec["share_path"] = f"/{ 'catalyst' if scope == 'catalyst' else 'onchain-alert' if scope == 'onchain' else '' }?snap={rec['snap_id']}"
        return jsonify(rec), 201
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/snapshot/<int:snap_id>")
def api_snapshot_get(snap_id):
    """读取展示快照；过期/不存在一律 410/404 + 明确提示，绝不回退显示当前数值。"""
    try:
        from display_snapshot import get_snapshot
        from catalyst import db as _catalyst_db
        scope = request.args.get("scope")
        with _catalyst_db.get_conn() as conn:
            rec, status = get_snapshot(conn, snap_id, scope=scope)
        if status == "expired":
            return jsonify({"ok": False, "expired": True, **rec}), 410
        if status != "ok":
            return jsonify({
                "ok": False, "expired": False, "snap_id": snap_id,
                "message": "未找到该展示快照链接（可能从未生成或已被清理），不会显示当前数值。",
            }), 404
        return jsonify({"ok": True, **rec})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/dashboard")
def api_dashboard():
    try:
        stats = _get_db_stats().get_dashboard_stats()
        return jsonify({"ok": True, "data": stats})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/catalysts")
def api_catalysts():
    """最新催化剂事件列表（轻量版，首屏快速加载）。

    Query params:
        limit: 返回条数，默认 8
        window_days: 时间窗口（天），默认 14
    """
    try:
        limit = min(int(request.args.get("limit", 8)), 50)
        window_days = min(int(request.args.get("window_days", 14)), 90)
        # 去重前多取候选，避免跨媒体转载聚簇后不足 limit 条
        candidate_limit = min(limit * 6, 200)

        from crypto_research.config import get_settings
        from crypto_research.db.conn import get_connection
        from catalyst.asset_class import ASSET_CLASS_SQL
        from catalyst.direction_guard import (
            dedup_events, guard_event_direction, is_displayable_title,
            is_meaningful_event_title,
        )
        # 展示层与写入口共用同一份非代币缩写黑名单，防止历史错连行（BRCA/DEX 等）漏出
        from catalyst.linker import _NON_TOKEN_ABBREVIATIONS as NON_TOKEN_SYMBOLS
        import psycopg.rows

        settings = get_settings(require_database=True)
        with get_connection(settings.database_url) as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 先取最新的事件（按发布时间倒序）
                cur.execute("""
                    SELECT
                        ac.catalyst_id,
                        ac.asset_id AS primary_asset_id,
                        ac.title,
                        ac.title_cn,
                        ac.published_at,
                        COALESCE(NULLIF(lower(btrim(ac.ai_event_type)), ''), 'other') AS category,
                        ac.rule_event_type,
                        ac.ai_sentiment,
                        ac.source_code AS source,
                        ac.source_url,
                        COALESCE(ac.ai_summary, '') AS summary,
                        -- 主方向
                        (
                            SELECT ci2.impact_direction
                            FROM biz.catalyst_impact ci2
                            WHERE ci2.catalyst_id = ac.catalyst_id
                            GROUP BY ci2.impact_direction
                            ORDER BY COUNT(*) DESC
                            LIMIT 1
                        ) AS direction,
                        -- 主强度
                        (
                            SELECT ci2.impact_strength
                            FROM biz.catalyst_impact ci2
                            WHERE ci2.catalyst_id = ac.catalyst_id
                            ORDER BY
                                CASE ci2.impact_strength
                                    WHEN 'strong' THEN 3
                                    WHEN 'medium' THEN 2
                                    ELSE 1
                                END DESC
                            LIMIT 1
                        ) AS strength,
                        -- 关联资产数
                        (SELECT COUNT(*) FROM biz.catalyst_impact ci WHERE ci.catalyst_id = ac.catalyst_id) AS n_assets
                    FROM biz.asset_catalyst ac
                    WHERE ac.published_at >= NOW() - INTERVAL '1 day' * %s
                      AND ac.title IS NOT NULL
                      AND char_length(btrim(ac.title)) >= 8
                      AND lower(btrim(ac.title)) NOT IN ('null', 'tl;dr', 'tldr')
                      AND ac.title !~* '^(作者|编译|来源|快讯|转载)[:：]?'
                    ORDER BY ac.published_at DESC
                    LIMIT %s
                """, (window_days, candidate_limit))
                events = [dict(r) for r in cur.fetchall()
                          if is_meaningful_event_title(r["title"])]

                # 批量查每个事件的关联资产
                if events:
                    cat_ids = [e["catalyst_id"] for e in events]
                    cur.execute(f"""
                        SELECT
                            ci.catalyst_id,
                            ci.asset_id,
                            a.canonical_symbol AS symbol,
                            a.canonical_name AS asset_name,
                            {ASSET_CLASS_SQL} AS asset_class,
                            ci.impact_strength,
                            ci.impact_direction
                        FROM biz.catalyst_impact ci
                        JOIN core.asset a ON a.asset_id = ci.asset_id
                        WHERE ci.catalyst_id = ANY(%s)
                          AND UPPER(COALESCE(a.canonical_symbol, '')) <> ALL(%s)
                        ORDER BY ci.catalyst_id,
                                 CASE ci.impact_strength
                                     WHEN 'strong' THEN 3
                                     WHEN 'medium' THEN 2
                                     ELSE 1
                                 END DESC
                    """, (cat_ids, list(NON_TOKEN_SYMBOLS)))
                    assets_by_cat = {}
                    for row in cur.fetchall():
                        cid = row["catalyst_id"]
                        assets_by_cat.setdefault(cid, []).append({
                            "symbol": row["symbol"],
                            "asset_name": row["asset_name"],
                            "asset_class": row["asset_class"],
                            "asset_id": row["asset_id"],
                            "impact_strength": row["impact_strength"],
                            "impact_direction": row["impact_direction"],
                        })

                    # 主资产兜底：部分人工/研究来源事件只有 asset_catalyst.asset_id，
                    # 没有 catalyst_impact 行（如 cid 46888「2027-01-20 解锁 1218 万枚」→ AIOZ），
                    # 仅查 impact 会导致「关联标的 0 个 / 无代币名」。
                    primary_ids = sorted({
                        e["primary_asset_id"] for e in events
                        if e.get("primary_asset_id") and not assets_by_cat.get(e["catalyst_id"])
                    })
                    primary_symbols = {}
                    if primary_ids:
                        cur.execute(
                            f"""SELECT asset_id, canonical_symbol, canonical_name,
                                       {ASSET_CLASS_SQL} AS asset_class
                                FROM core.asset a WHERE asset_id = ANY(%s)""",
                            (primary_ids,),
                        )
                        primary_symbols = {
                            r["asset_id"]: r for r in cur.fetchall()
                            if str(r["canonical_symbol"] or "").upper() not in NON_TOKEN_SYMBOLS
                        }
                    for e in events:
                        if not assets_by_cat.get(e["catalyst_id"]) and e.get("primary_asset_id") in primary_symbols:
                            p = primary_symbols[e["primary_asset_id"]]
                            assets_by_cat[e["catalyst_id"]] = [{
                                "symbol": p["canonical_symbol"],
                                "asset_name": p["canonical_name"],
                                "asset_class": p["asset_class"],
                                "asset_id": e["primary_asset_id"],
                                "impact_strength": "weak",
                                "impact_direction": None,
                                "asset_source": "primary_asset",
                            }]
                        e.pop("primary_asset_id", None)

                    # CCKLINE-P1R-B6：日历中的解锁事件关联 canonical 数值 + 全名，
                    # 与解锁追踪页 / 高危保持单一真相（AEON 类同日冲突取 canonical 单值）
                    import re as _re
                    unlock_asset_ids = sorted({
                        a["asset_id"]
                        for e in events
                        if (e.get("category") == "unlock" or "解锁" in str(e.get("title") or ""))
                        for a in assets_by_cat.get(e["catalyst_id"], [])
                    })
                    canonical_by_asset: dict = {}
                    if unlock_asset_ids:
                        cur.execute("""
                            SELECT u.asset_id, u.unlock_date, u.unlock_value_usd,
                                   u.unlock_ratio_mcap, u.source_code,
                                   a.canonical_symbol, a.canonical_name
                            FROM biz.v_unlock_event_canonical u
                            JOIN core.asset a ON a.asset_id = u.asset_id
                            WHERE u.asset_id = ANY(%s)
                              AND u.unlock_date BETWEEN CURRENT_DATE - 7 AND CURRENT_DATE + INTERVAL '90 days'
                            ORDER BY u.unlock_date
                        """, (unlock_asset_ids,))
                        for r in cur.fetchall():
                            canonical_by_asset.setdefault(r["asset_id"], []).append(dict(r))

                    for e in events:
                        # CCKLINE-P1R-B4：字面 "null"/占位标题在 API 层不得外泄
                        for fld in ("title", "title_cn"):
                            if e.get(fld) is not None and not is_displayable_title(str(e[fld])):
                                e[fld] = None
                        e["related_assets"] = assets_by_cat.get(e["catalyst_id"], [])
                        # 解锁事件补 canonical 数值/全名同源对照
                        if e.get("category") == "unlock" or "解锁" in str(e.get("title") or ""):
                            refs = [
                                c for a in e["related_assets"]
                                for c in canonical_by_asset.get(a["asset_id"], [])
                            ]
                            iso_dates = _re.findall(
                                r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})",
                                str(e.get("title") or ""),
                            )
                            hit = None
                            if iso_dates and refs:
                                y, mo, dd = iso_dates[0]
                                want = f"{y}-{int(mo):02d}-{int(dd):02d}"
                                hit = next(
                                    (c for c in refs if str(c["unlock_date"])[:10] == want), None
                                )
                            if refs:
                                e["unlock_canonical"] = hit or refs[0]
                                e["unlock_caliber"] = "biz.v_unlock_event_canonical 单值（与解锁追踪页/高危同源）"
                            else:
                                e["unlock_caliber"] = "文本来源事件：未入 canonical 数值表，不与追踪页/高危共用金额"
                                e["unlock_canonical"] = None
                        # 方向守卫：security/delisting 规则层优先于 AI 情绪；
                        # 转入交易所/安全事件标题覆盖 AI 的 bullish 误判
                        direction, reason = guard_event_direction(
                            title=e.get("title"),
                            rule_event_type=e.get("rule_event_type"),
                            ai_event_type=e.get("category"),
                            ai_sentiment=e.get("ai_sentiment"),
                            direction=e.get("direction"),
                        )
                        if reason:
                            e["direction_raw"] = e.get("direction")
                            e["direction"] = direction
                            e["direction_guard_reason"] = reason
                            rule = (e.get("rule_event_type") or "").lower()
                            if rule in ("security", "delisting"):
                                e["category"] = rule
                        # 格式化日期
                        if e.get("published_at"):
                            e["published_at"] = str(e["published_at"])

                    # 事件流跨媒体去重：同一新闻多家转载按归一化标题聚类，
                    # 合并簇内全部关联标的，保留最新一条为展示主卡
                    events, dedup_removed = dedup_events(events)
                    events = events[:limit]
                else:
                    dedup_removed = 0

                # 总数
                cur.execute("""
                    SELECT COUNT(*) AS cnt
                    FROM biz.asset_catalyst ac
                    WHERE ac.published_at >= NOW() - INTERVAL '1 day' * %s
                      AND ac.title IS NOT NULL
                      AND char_length(btrim(ac.title)) >= 8
                      AND lower(btrim(ac.title)) NOT IN ('null', 'tl;dr', 'tldr')
                      AND ac.title !~* '^(作者|编译|来源|快讯|转载)[:：]?'
                """, (window_days,))
                total = cur.fetchone()["cnt"]

        return jsonify({
            "ok": True,
            "data": {
                "events": events,
                "total": total,
                "window_days": window_days,
                "dedup_removed": dedup_removed,
            }
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/ai-trace")
def api_ai_trace():
    """AI 追溯日志列表（V2 信号分析）。

    Query params:
        tag: 日志标签，默认 signal_v2
        date: YYYY-MM-DD，默认今天
        limit: 最多返回条数，默认 50
        asset_id: 按资产 ID 过滤（可选）
        symbol: 按代币符号过滤（可选，模糊匹配）
    """
    try:
        tag = request.args.get("tag", "signal_v2")
        date_str = request.args.get("date")
        limit = min(int(request.args.get("limit", 50)), 200)
        asset_id = request.args.get("asset_id", type=int)
        symbol_q = request.args.get("symbol")

        if not date_str:
            import datetime
            date_str = datetime.datetime.now().strftime("%Y-%m-%d")

        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 构建 WHERE 条件
                where_clauses = ["tag = %s", "ts::date = %s::date"]
                params: list = [tag, date_str]

                if asset_id is not None:
                    where_clauses.append("asset_id = %s")
                    params.append(asset_id)
                if symbol_q:
                    where_clauses.append("symbol ILIKE %s")
                    params.append(f"%{symbol_q}%")

                where_sql = " AND ".join(where_clauses)

                # 查总数
                cur.execute(
                    f"SELECT COUNT(*) AS cnt FROM sys.ai_trace WHERE {where_sql}",
                    params,
                )
                total = cur.fetchone()["cnt"]

                # 查数据（按时间倒序，返回完整字段，列表也带详情方便前端点开展示）
                cur.execute(
                    f"""
                    SELECT id, ts, tag, asset_id, symbol, signal_types,
                           provider, model,
                           system_prompt, user_prompt, raw_response, thinking_content,
                           created_at
                    FROM sys.ai_trace
                    WHERE {where_sql}
                    ORDER BY ts DESC
                    LIMIT %s
                    """,
                    params + [limit],
                )
                rows = cur.fetchall()

        entries = []
        for row in rows:
            thinking = row.get("thinking_content") or ""
            raw_resp = row.get("raw_response") or ""
            # 复验盲区 2（方案 B）：查看器展示用 sanitize+normalize 后的口径，
            # 坏 JSON 能显示、判定与系统一致（override 标记可辨）；raw 保留 AI 原话。
            parsed = None
            try:
                from ai_signal_analyzer import parse_and_normalize_trace
                parsed = parse_and_normalize_trace(raw_resp)
            except Exception:
                parsed = None
            entry = {
                "id": row["id"],
                "ts": row["ts"].isoformat() if row.get("ts") else None,
                "tag": row["tag"],
                "asset_id": row.get("asset_id"),
                "symbol": row.get("symbol"),
                "signal_types": list(row.get("signal_types") or []),
                "provider": row.get("provider") or "",
                "model": row.get("model") or "",
                "has_thinking": bool(thinking),
                "thinking_len": len(thinking),
                "response_len": len(raw_resp),
                "system_prompt": row.get("system_prompt") or "",
                "user_prompt": row.get("user_prompt") or "",
                "raw_response": raw_resp,
                "parsed_response": parsed,
                "thinking_content": thinking,
            }
            entries.append(entry)

        return jsonify({"ok": True, "data": entries, "total": total, "date": date_str})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/coverage-by-tier")
def api_coverage_by_tier():
    """按市值分层统计各维度数据覆盖率。"""
    try:
        result = _get_db_stats().get_coverage_by_tier()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/chain-coverage")
def api_chain_coverage():
    """链覆盖状态：已覆盖 vs 降级（动态检测）。"""
    try:
        from db_stats import get_db
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT chain, coverage_status, has_native_snapshot, asset_count, note, updated_at FROM biz.chain_coverage ORDER BY coverage_status DESC, chain")
                rows = cur.fetchall()
        covered = []
        degraded = []
        updated_at = None
        for r in rows:
            item = {"chain": r[0], "asset_count": r[3], "note": r[4]}
            if r[5]:
                updated_at = r[5].isoformat() if hasattr(r[5], 'isoformat') else str(r[5])
            if r[1] == "covered":
                covered.append(item)
            else:
                degraded.append(item)
        return jsonify({"ok": True, "covered": covered, "degraded": degraded, "updated_at": updated_at})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/pending")
def api_pending():
    try:
        data = _get_db_stats().get_pending_b2()
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── 交易所地址验证 ──────────────────────────────────────

@app.route("/api/exchange-wallets/pending")
@ops_auth_required
def api_exchange_wallets_pending():
    """获取待验证的交易所地址列表（medium 置信度）+ 统计数据。
    一次查询返回列表 + 各链统计 + 总数，减少往返。
    """
    try:
        chain = request.args.get("chain", "").strip()
        limit = int(request.args.get("limit", 50))
        offset = int(request.args.get("offset", 0))
        from db_stats import get_db
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                where = "WHERE confidence = 'medium'"
                params = []
                if chain:
                    where += " AND chain = %s"
                    params.append(chain)
                # 总数
                cur.execute(f"SELECT count(*) as cnt FROM biz.onchain_exchange_wallet {where}", params)
                total = cur.fetchone()["cnt"]
                # 列表：按链 + 交易所排序，优先头部交易所
                cur.execute(f"""
                    SELECT wallet_id, address, exchange_name, chain, confidence, source, added_at, display_name
                    FROM biz.onchain_exchange_wallet
                    {where}
                    ORDER BY
                        CASE exchange_name
                            WHEN 'Binance' THEN 1
                            WHEN 'Coinbase' THEN 2
                            WHEN 'OKX' THEN 3
                            WHEN 'Kraken' THEN 4
                            WHEN 'Bybit' THEN 5
                            WHEN 'KuCoin' THEN 6
                            WHEN 'Gate.io' THEN 7
                            WHEN 'Bitget' THEN 8
                            WHEN 'Huobi' THEN 9
                            WHEN 'MEXC' THEN 10
                            ELSE 99
                        END,
                        chain, exchange_name, wallet_id
                    LIMIT %s OFFSET %s
                """, params + [limit, offset])
                rows = cur.fetchall()

                # 统计：各链 medium 数量 + 全局 high/medium 总数
                cur.execute("""
                    SELECT chain, confidence, count(*) as cnt
                    FROM biz.onchain_exchange_wallet
                    GROUP BY chain, confidence
                    ORDER BY chain, confidence
                """)
                stat_rows = cur.fetchall()

        # 格式化列表
        items = []
        for r in rows:
            items.append({
                "wallet_id": r["wallet_id"],
                "address": r["address"],
                "exchange_name": r["exchange_name"],
                "chain": r["chain"],
                "confidence": r["confidence"],
                "source": r["source"],
                "display_name": r["display_name"],
                "added_at": r["added_at"].isoformat() if r["added_at"] else None,
            })

        # 格式化统计
        by_chain = {}
        total_high = 0
        total_medium = 0
        total_low = 0
        for r in stat_rows:
            c = r["chain"]
            conf = r["confidence"]
            cnt = r["cnt"]
            by_chain.setdefault(c, {"high": 0, "medium": 0, "low": 0})
            by_chain[c][conf] = cnt
            if conf == "high":
                total_high += cnt
            elif conf == "medium":
                total_medium += cnt
            else:
                total_low += cnt

        return jsonify({
            "ok": True,
            "data": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "stats": {
                "by_chain": by_chain,
                "totals": {
                    "high": total_high,
                    "medium": total_medium,
                    "low": total_low,
                    "all": total_high + total_medium + total_low,
                }
            }
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/exchange-wallets/verify", methods=["POST"])
@ops_auth_required
def api_exchange_wallets_verify():
    """提交验证结果：
    action: 'approve' (验证通过→high) / 'reject' (非交易所→删除或标为invalid)
    可选参数: exchange_name（修改交易所名称）、label（修改标签）
    """
    try:
        data = request.get_json() or {}
        wallet_id = data.get("wallet_id")
        action = data.get("action", "").strip().lower()
        new_exchange_name = (data.get("exchange_name") or "").strip() or None
        new_label = (data.get("label") or "").strip() or None
        if not wallet_id:
            return jsonify({"ok": False, "error": "缺少 wallet_id"}), 400
        if action not in ("approve", "reject"):
            return jsonify({"ok": False, "error": "action 必须是 approve 或 reject"}), 400

        from db_stats import get_db
        with get_db() as conn:
            with conn.cursor() as cur:
                if action == "approve":
                    # 验证通过：置为 high + 自动生成昵称（{交易所名} {链大写} 钱包 {序号}）
                    # 序号 = 该交易所+该链下已验证(high)的数量 + 1
                    # 如果传了 new_exchange_name，则先更新 exchange_name，再用新名称生成昵称
                    cur.execute("""
                        UPDATE biz.onchain_exchange_wallet w
                        SET confidence = 'high',
                            exchange_name = COALESCE(%s, w.exchange_name),
                            label = COALESCE(%s, w.label),
                            source = COALESCE(NULLIF(w.source, ''), '') || ';manual_verified',
                            display_name = COALESCE(
                                NULLIF(w.display_name, ''),
                                COALESCE(%s, w.exchange_name) || ' ' || UPPER(w.chain) || ' 钱包 ' || (
                                    SELECT COALESCE(COUNT(*), 0) + 1
                                    FROM biz.onchain_exchange_wallet w2
                                    WHERE w2.exchange_name = COALESCE(%s, w.exchange_name)
                                      AND w2.chain = w.chain
                                      AND w2.confidence = 'high'
                                      AND w2.wallet_id <> w.wallet_id
                                )::text
                            )
                        WHERE w.wallet_id = %s AND w.confidence = 'medium'
                    """, (new_exchange_name, new_label, new_exchange_name, new_exchange_name, wallet_id))
                else:  # reject: 非交易所地址，直接删除（不管 confidence）
                    cur.execute("""
                        DELETE FROM biz.onchain_exchange_wallet
                        WHERE wallet_id = %s
                    """, (wallet_id,))
                changed = cur.rowcount > 0
                # 如果是 approve 且成功了，返回更新后的钱包信息（含昵称）
                wallet_info = None
                if changed and action == "approve":
                    cur.execute("""
                        SELECT wallet_id, address, exchange_name, chain,
                               confidence, display_name, source, label
                        FROM biz.onchain_exchange_wallet
                        WHERE wallet_id = %s
                    """, (wallet_id,))
                    wr = cur.fetchone()
                    if wr:
                        wallet_info = {
                            "wallet_id": wr[0],
                            "address": wr[1],
                            "exchange_name": wr[2],
                            "chain": wr[3],
                            "confidence": wr[4],
                            "display_name": wr[5],
                            "source": wr[6],
                            "label": wr[7],
                        }
            # EVM 跨链传播：approve 成功后，自动传播到其他 EVM 链（medium 级别）
            propagate_stats = None
            if changed and action == "approve":
                try:
                    # 动态导入避免循环依赖
                    sys.path.insert(0, str(SCRIPTS_SRC))
                    from crypto_research.clients.evm_propagate import EVMAddressPropagator
                    prop = EVMAddressPropagator(conn)
                    ps = prop.propagate_wallet(wallet_id=wallet_id)
                    propagate_stats = {
                        "wallets_inserted": ps.wallets_inserted,
                        "labels_inserted": ps.labels_inserted,
                        "skipped_existing_wallet": ps.skipped_existing_wallet,
                        "skipped_existing_label": ps.skipped_existing_label,
                        "target_chains": ps.target_chains,
                    }
                except Exception as pe:
                    logger.warning("EVM propagate failed for wallet_id=%s: %s",
                                   wallet_id, pe)
            conn.commit()
        return jsonify({"ok": True, "changed": changed, "wallet": wallet_info,
                        "propagate_stats": propagate_stats})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/exchange-wallets/stats")
@ops_auth_required
def api_exchange_wallets_stats():
    """交易所地址统计：各链 + 各置信度的数量。"""
    try:
        from db_stats import get_db
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT chain, confidence, count(*) as cnt
                    FROM biz.onchain_exchange_wallet
                    GROUP BY chain, confidence
                    ORDER BY chain, confidence
                """)
                rows = cur.fetchall()
        # 整理成 { chain: { high: n, medium: n, low: n } }
        stats = {}
        total_high = 0
        total_medium = 0
        total_low = 0
        for r in rows:
            chain = r["chain"]
            conf = r["confidence"]
            cnt = r["cnt"]
            stats.setdefault(chain, {"high": 0, "medium": 0, "low": 0})
            stats[chain][conf] = cnt
            if conf == "high":
                total_high += cnt
            elif conf == "medium":
                total_medium += cnt
            else:
                total_low += cnt
        return jsonify({
            "ok": True,
            "by_chain": stats,
            "totals": {"high": total_high, "medium": total_medium, "low": total_low,
                       "all": total_high + total_medium + total_low}
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/tasks", methods=["GET"])
@ops_auth_required
def api_list_tasks():
    limit = int(request.args.get("limit", 20))
    tasks = task_mgr.list_tasks(limit=limit)
    return jsonify({"ok": True, "tasks": tasks})


@app.route("/api/tasks/start", methods=["POST"])
@ops_auth_required
def api_start_task():
    data = request.get_json() or {}
    task_key = data.get("task_key", "")
    custom_args = data.get("args", [])

    if task_key not in TASK_DEFS:
        return jsonify({"ok": False, "error": f"未知任务: {task_key}"}), 400

    tdef = TASK_DEFS[task_key]
    # P0 安全：hidden 任务一律禁止通过面板启动（不再因 requires_asset_id 豁免）
    if tdef.get("hidden"):
        return jsonify({"ok": False, "error": "该任务已隐藏"}), 400
    ok_args, err_args = _validate_custom_args(custom_args)
    if not ok_args:
        return jsonify({"ok": False, "error": err_args}), 400
    # 防御：默认参数本身也不得含危险开关
    ok_default, err_default = _validate_custom_args(tdef.get("default_args", []))
    if not ok_default:
        return jsonify({"ok": False, "error": f"任务默认参数被拦截: {err_default}"}), 400
    args = custom_args if custom_args else tdef["default_args"]
    # 如果任务需要 asset_id 参数，从请求中获取
    if tdef.get("requires_asset_id"):
        asset_id = data.get("asset_id")
        if not asset_id:
            return jsonify({"ok": False, "error": "缺少 asset_id 参数"}), 400
        arg_label = tdef.get("arg_label", "asset_id")
        args = [f"--{arg_label}", str(asset_id)] + args
        # 单币调用默认强制覆盖已有数据
        force_arg = tdef.get("force_arg")
        if force_arg and force_arg not in args:
            args.append(force_arg)
    cmd = [sys.executable, "-u", str(SCRIPTS_BIN / tdef["script"])] + args

    task_id = task_mgr.submit_task(tdef["name"], cmd)
    return jsonify({"ok": True, "task_id": task_id})


@app.route("/api/tasks/<task_id>/stop", methods=["POST"])
@ops_auth_required
def api_stop_task(task_id):
    ok = task_mgr.stop_task(task_id)
    return jsonify({"ok": ok})


@app.route("/api/tasks/<task_id>")
def api_task_detail(task_id):
    task = task_mgr.get_task(task_id)
    if not task:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    return jsonify({"ok": True, "task": task})


@app.route("/api/tasks/<task_id>/log")
def api_task_log(task_id):
    limit = int(request.args.get("limit", 200))
    logs = task_mgr.get_task_log(task_id, limit=limit)
    if logs is None:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    return jsonify({"ok": True, "logs": logs})


@app.route("/api/tasks/<task_id>/result")
def api_task_result(task_id):
    """读取函数式后台任务的最终结果（submit_func_task 存入）。"""
    task = task_mgr.get_task(task_id)
    if not task:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    if task.get("status") in ("pending", "running"):
        return jsonify({"ok": True, "pending": True})
    result = task_mgr.get_task_result(task_id)
    if task.get("status") == "failed":
        return jsonify({"ok": False, "pending": False, "error": task.get("error") or "任务失败"})
    return jsonify({"ok": True, "pending": False, "result": result})


@app.route("/api/scheduler/feed")
@ops_auth_required
def api_scheduler_feed():
    """聚合 sys.task_log 中最近的任务日志，用于前端实时日志侧栏。

    查询参数：
      - limit: int，默认 200，最大 500
      - since_ts: float，可选，epoch 秒，只返回大于该时间的新日志（增量拉取）
    """
    global _feed_full_last_ts

    # 解析 limit
    try:
        limit = int(request.args.get("limit", 200))
    except (ValueError, TypeError):
        limit = 200
    limit = max(1, min(limit, 500))

    # 解析 since_ts
    since_ts = request.args.get("since_ts")
    since_ts_val = None
    if since_ts is not None:
        try:
            since_ts_val = float(since_ts)
        except (ValueError, TypeError):
            since_ts_val = None

    # 全量查询（无 since_ts）限流：每 5 秒最多 1 次，文件锁跨 worker 共享
    if since_ts_val is None:
        now = time.time()
        with _FileLock(_FEED_FULL_TS_LOCK):
            last_ts = _load_feed_full_ts()
            if now - last_ts < 5.0:
                return jsonify({
                    "ok": False,
                    "error": "rate limited: 全量查询每 5 秒最多 1 次",
                    "retry_after": round(5.0 - (now - last_ts), 1),
                }), 429
            _save_feed_full_ts(now)

    try:
        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                if since_ts_val is not None:
                    cur.execute(
                        """
                        SELECT tl.task_id,
                               t.name AS task_name,
                               t.status,
                               tl.line_no,
                               tl.content,
                               EXTRACT(EPOCH FROM tl.created_at) AS created_at
                        FROM sys.task_log tl
                        JOIN sys.task t USING (task_id)
                        WHERE tl.created_at >= to_timestamp(%s)
                        ORDER BY tl.created_at DESC
                        LIMIT %s
                        """,
                        (since_ts_val, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT tl.task_id,
                               t.name AS task_name,
                               t.status,
                               tl.line_no,
                               tl.content,
                               EXTRACT(EPOCH FROM tl.created_at) AS created_at
                        FROM sys.task_log tl
                        JOIN sys.task t USING (task_id)
                        ORDER BY tl.created_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()

        logs = []
        latest_ts = since_ts_val or 0.0
        for row in rows:
            ts = float(row["created_at"])
            logs.append({
                "task_id": row["task_id"],
                "task_name": row["task_name"],
                "status": row["status"],
                "line_no": row["line_no"],
                "content": row["content"],
                "created_at": ts,
            })
            if ts > latest_ts:
                latest_ts = ts

        return jsonify({
            "ok": True,
            "logs": logs,
            "latest_ts": latest_ts,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── 代币搜索与资料查询 ──


@app.route("/api/assets/<int:asset_id>/signal-detail")
def api_asset_signal_detail(asset_id: int):
    """FEAT-AI-HIGHLIGHT: 获取代币信号详情（全维度数据 + AI分析）。

    返回该代币的：
    - 基础信息（价格、市值、赛道等）
    - 各维度信号列表
    - 链上数据摘要
    - 解锁数据摘要
    - 近期催化剂
    - AI 综合分析与推荐理由
    """
    force_ai = request.args.get("force_ai") == "1"
    try:
        from crypto_research.config import get_settings
        from crypto_research.db.conn import get_connection
        import psycopg.rows

        settings = get_settings(require_database=True)
        with get_connection(settings.database_url) as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 基础信息
                cur.execute("""
                    SELECT a.asset_id, a.canonical_symbol as symbol,
                           a.canonical_name as name, a.primary_sector as sector,
                           cb.price_usd as price, cb.market_cap_usd as market_cap,
                           cb.fully_diluted_valuation as fdv,
                           cb.price_change_percentage_24h as change_24h,
                           cb.price_change_percentage_7d as change_7d,
                           cb.volume_24h
                    FROM core.asset a
                    LEFT JOIN biz.coin_basic cb ON cb.asset_id = a.asset_id
                    WHERE a.asset_id = %s
                """, (asset_id,))
                basic = cur.fetchone()
                if not basic:
                    return jsonify({"ok": False, "error": "资产不存在"}), 404

                # 链上持仓数据
                cur.execute("""
                    SELECT holder_count, top_10_pct, top_25_pct, top_5_pct
                    FROM biz.asset_token_holders
                    WHERE asset_id = %s
                    ORDER BY snapshot_date DESC
                    LIMIT 1
                """, (asset_id,))
                holders = cur.fetchone()

                # 解锁数据
                cur.execute("""
                    SELECT unlock_events_json, data_source, confidence
                    FROM biz.asset_token_unlocks
                    WHERE asset_id = %s
                    LIMIT 1
                """, (asset_id,))
                unlocks = cur.fetchone()

                # 近期催化剂
                cur.execute("""
                    SELECT ac.catalyst_id, ac.title, ac.event_date,
                           ac.event_type as category, ac.direction, ac.strength, ac.summary
                    FROM biz.asset_catalyst ac
                    WHERE ac.asset_id = %s
                      AND ac.event_date >= NOW() - INTERVAL '30 days'
                    ORDER BY ac.event_date DESC
                    LIMIT 10
                """, (asset_id,))
                catalysts = [dict(r) for r in cur.fetchall()]

                # KOL 链上信号
                cur.execute("""
                    SELECT k.signal_id, k.signal_subtype, k.event_direction,
                           k.event_usd_value, k.address_label, k.event_exchange,
                           k.event_time, k.confidence, p.nickname as kol_name
                    FROM biz.kol_signal k
                    JOIN biz.kol_profile p ON p.profile_id = k.profile_id
                    WHERE k.asset_id = %s
                      AND k.signal_category = 'onchain'
                      AND k.created_at >= NOW() - INTERVAL '7 days'
                    ORDER BY k.event_usd_value DESC NULLS LAST
                    LIMIT 10
                """, (asset_id,))
                kol_onchain = [dict(r) for r in cur.fetchall()]

                # 社交热度
                cur.execute("""
                    SELECT sh.social_volume_24h, sh.sentiment_score,
                           sh.twitter_followers, sh.telegram_members
                    FROM biz.asset_social_heat sh
                    WHERE sh.asset_id = %s
                    ORDER BY sh.snapshot_date DESC
                    LIMIT 1
                """, (asset_id,))
                social = cur.fetchone()

                # ATH/ATL 表现（CMC price-performance 汇总，按日快照）
                cur.execute("""
                    SELECT ath_price, ath_timestamp, atl_price, atl_timestamp,
                           drawdown_from_ath
                    FROM biz.asset_perf_daily
                    WHERE asset_id = %s
                      AND source_code = 'cmc'
                    ORDER BY perf_date DESC
                    LIMIT 1
                """, (asset_id,))
                perf = cur.fetchone()

        # 组装 asset_basic
        asset_basic = {
            "asset_id": basic["asset_id"],
            "symbol": str(basic["symbol"] or "?"),
            "name": str(basic["name"] or ""),
            "sector": str(basic["sector"] or "未知"),
            "price": float(basic["price"]) if basic.get("price") is not None else None,
            "market_cap": float(basic["market_cap"]) if basic.get("market_cap") is not None else None,
            "fdv": float(basic["fdv"]) if basic.get("fdv") is not None else None,
            "change_24h": float(basic["change_24h"]) if basic.get("change_24h") is not None else None,
            "change_7d": float(basic["change_7d"]) if basic.get("change_7d") is not None else None,
            "volume_24h": float(basic["volume_24h"]) if basic.get("volume_24h") is not None else None,
            "ath_price": float(perf["ath_price"]) if perf and perf.get("ath_price") is not None else None,
            "ath_timestamp": str(perf["ath_timestamp"]) if perf and perf.get("ath_timestamp") else None,
            "atl_price": float(perf["atl_price"]) if perf and perf.get("atl_price") is not None else None,
            "atl_timestamp": str(perf["atl_timestamp"]) if perf and perf.get("atl_timestamp") else None,
            "drawdown_from_ath": float(perf["drawdown_from_ath"]) if perf and perf.get("drawdown_from_ath") is not None else None,
        }

        # 组装 extra data
        asset_extra = {
            "onchain": {},
            "unlocks": {},
            "social": {},
            "catalysts": [
                {
                    "title": c.get("title", ""),
                    "event_date": str(c.get("event_date", "")),
                    "strength": c.get("strength", ""),
                    "category": c.get("category", ""),
                    "direction": c.get("direction", ""),
                }
                for c in catalysts
            ],
        }
        if holders:
            if holders.get("top_10_pct") is not None:
                asset_extra["onchain"]["holder_concentration_top10"] = float(holders["top_10_pct"])
        if kol_onchain:
            total_inflow = sum(
                float(k["event_usd_value"] or 0)
                for k in kol_onchain
                if k.get("event_direction") and "in" in str(k["event_direction"]).lower()
            )
            total_outflow = sum(
                float(k["event_usd_value"] or 0)
                for k in kol_onchain
                if k.get("event_direction") and "out" in str(k["event_direction"]).lower()
            )
            net = total_inflow - total_outflow
            if abs(net) > 0:
                asset_extra["onchain"]["whale_flow_7d"] = f"{'流入' if net > 0 else '流出'} ${abs(net)/1e6:.1f}M"
        if unlocks and unlocks.get("unlock_events_json"):
            # 解析最近一次解锁
            events = unlocks["unlock_events_json"] if isinstance(unlocks["unlock_events_json"], list) else []
            if events:
                next_event = events[0]
                asset_extra["unlocks"]["next_unlock_date"] = str(next_event.get("date", ""))
                if next_event.get("unlock_percentage") is not None:
                    asset_extra["unlocks"]["next_unlock_pct"] = float(next_event["unlock_percentage"])
            asset_extra["unlocks"]["data_source"] = unlocks.get("data_source", "")
            asset_extra["unlocks"]["confidence"] = unlocks.get("confidence", "")
        if social:
            if social.get("twitter_followers"):
                asset_extra["social"]["twitter_followers"] = str(social["twitter_followers"])
            if social.get("social_volume_24h"):
                asset_extra["social"]["social_volume_24h"] = str(social["social_volume_24h"])
            if social.get("sentiment_score") is not None:
                asset_extra["social"]["sentiment"] = f"{float(social['sentiment_score']):.2f}"

        # 从各数据中提取信号列表
        asset_signals = _build_signals_from_detail_data(
            basic=asset_basic,
            holders=holders,
            unlocks=unlocks,
            catalysts=catalysts,
            kol_onchain=kol_onchain,
            social=social,
        )

        # 调用 AI 分析（V1 + V2 并行，V2 优先展示）
        ai_analysis = None
        ai_analysis_v2 = None
        try:
            from ai_signal_analyzer import analyze_asset_signals, analyze_asset_v2
            # V1（保留作 fallback）
            ai_analysis = analyze_asset_signals(
                asset_basic, asset_signals, asset_extra,
                force_refresh=force_ai,
            )
            # V2：全量画像 + 六维评分卡
            try:
                ai_analysis_v2 = analyze_asset_v2(
                    asset_id, asset_signals,
                    force_refresh=force_ai,
                )
            except Exception as e2:
                ai_analysis_v2 = {"error": str(e2)}
        except Exception as e:
            ai_analysis = {"error": str(e)}

        return jsonify({
            "ok": True,
            "data": {
                "basic": asset_basic,
                "signals": asset_signals,
                "holders": dict(holders) if holders else None,
                "unlocks_summary": {
                    "data_source": unlocks.get("data_source") if unlocks else None,
                    "confidence": unlocks.get("confidence") if unlocks else None,
                    "events_count": len(unlocks["unlock_events_json"]) if unlocks and unlocks.get("unlock_events_json") and isinstance(unlocks["unlock_events_json"], list) else 0,
                } if unlocks else None,
                "catalysts": catalysts,
                "kol_onchain": kol_onchain,
                "social": dict(social) if social else None,
                "ai_analysis": ai_analysis,
                "ai_analysis_v2": ai_analysis_v2,
            },
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _build_signals_from_detail_data(basic: dict, holders, unlocks, catalysts,
                                     kol_onchain: list, social) -> list[dict]:
    """从详情数据中构建信号列表（用于 AI 分析的输入）。"""
    signals = []

    # KOL 链上信号
    for k in kol_onchain[:8]:
        direction = ""
        ev_dir = str(k.get("event_direction", "")).lower()
        if "in" in ev_dir or "accum" in ev_dir:
            direction = "long"
        elif "out" in ev_dir or "distrib" in ev_dir:
            direction = "short"
        usd_val = float(k.get("event_usd_value") or 0)
        score = min(95, 40 + usd_val / 500000)  # 50万起步，上限95
        tier = "HIGH" if score >= 70 else "MED" if score >= 50 else "LOW"
        signals.append({
            "signal_type": "kol_onchain",
            "direction": direction,
            "conviction_score": score,
            "conviction_tier": tier,
            "title": f"{k.get('kol_name', 'KOL')}: {k.get('signal_subtype', '')}",
            "trigger_logic": f"{k.get('address_label', '')} {k.get('event_direction', '')} ${usd_val/1e6:.2f}M",
            "usd_value": usd_val,
            "address_label": k.get("address_label", ""),
        })

    # 解锁信号
    if unlocks and unlocks.get("unlock_events_json"):
        events = unlocks["unlock_events_json"] if isinstance(unlocks["unlock_events_json"], list) else []
        if events:
            next_evt = events[0]
            pct = float(next_evt.get("unlock_percentage") or 0)
            if pct >= 1:
                score = min(95, 50 + pct * 5)
                signals.append({
                    "signal_type": "token_unlock",
                    "direction": "short",
                    "conviction_score": score,
                    "conviction_tier": "HIGH" if pct >= 5 else "MED",
                    "title": f"代币解锁 {pct:.2f}%",
                    "trigger_logic": f"{next_evt.get('date', '未知时间')} 解锁 {pct:.2f}%",
                    "unlock_pct": pct,
                    "unlock_date": str(next_evt.get("date", "")),
                })

    # 催化剂信号
    for c in catalysts[:5]:
        direction = "long" if c.get("direction") == "bullish" else "short" if c.get("direction") == "bearish" else "neutral"
        strength = c.get("strength") or "low"
        score = 60 if strength == "high" else 45 if strength == "medium" else 30
        signals.append({
            "signal_type": "catalyst",
            "direction": direction,
            "conviction_score": score,
            "conviction_tier": "MED" if score >= 50 else "LOW",
            "title": c.get("title", ""),
            "trigger_logic": f"{c.get('event_date', '')} [{c.get('category', '')}]",
            "event_date": str(c.get("event_date", "")),
            "strength": strength,
        })

    # 价格异动信号（从基础数据推导）
    chg24h = basic.get("change_24h")
    if chg24h is not None:
        if chg24h >= 10:
            signals.append({
                "signal_type": "price_surge",
                "direction": "long",
                "conviction_score": min(80, 50 + chg24h),
                "conviction_tier": "HIGH" if chg24h >= 20 else "MED",
                "title": f"24h 暴涨 {chg24h:.1f}%",
                "trigger_logic": f"24小时涨幅 {chg24h:.1f}%",
            })
        elif chg24h <= -10:
            signals.append({
                "signal_type": "price_crash",
                "direction": "short",
                "conviction_score": min(80, 50 + abs(chg24h)),
                "conviction_tier": "HIGH" if chg24h <= -20 else "MED",
                "title": f"24h 暴跌 {chg24h:.1f}%",
                "trigger_logic": f"24小时跌幅 {abs(chg24h):.1f}%",
            })

    # 持仓集中度信号
    if holders and holders.get("top_10_pct") is not None:
        top10 = float(holders["top_10_pct"])
        if top10 >= 70:
            signals.append({
                "signal_type": "holder_concentration",
                "direction": "short",
                "conviction_score": min(85, 40 + top10 * 0.5),
                "conviction_tier": "HIGH" if top10 >= 85 else "MED",
                "title": f"前10持仓 {top10:.1f}%",
                "trigger_logic": f"持仓高度集中，前10地址占 {top10:.1f}%",
            })

    return signals


@app.route("/api/assets/search")
def api_search_assets():
    q = (request.args.get("q", "") or "").strip()
    tier = request.args.get("tier") or None
    if not q or len(q) < 1:
        return jsonify({"ok": True, "assets": []})
    try:
        try:
            limit = int(request.args.get("limit", 20))
        except (ValueError, TypeError):
            limit = 20
        limit = max(1, min(limit, 200))
        assets = _get_db_stats().search_assets(q, limit=limit, tier=tier)
        return jsonify({"ok": True, "assets": assets})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/<int:asset_id>/materials")
def api_asset_materials(asset_id: int):
    try:
        data = _get_db_stats().get_asset_materials(asset_id)
        if not data:
            return jsonify({"ok": False, "error": "资产不存在"}), 404
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/<int:asset_id>/tokenomics")
def api_asset_tokenomics(asset_id: int):
    try:
        stats = _get_db_stats()
        data = stats.get_asset_tokenomics(asset_id)
        # meta：基本面唯一事实源的字段信封（来源/时点/置信度/缺失原因），供页面「有值才渲染 + 缺失留痕」
        # 消费。data 结构保持不变，老前端不受影响（工单 SSOT-001）。
        try:
            meta = stats.get_asset_fundamentals(asset_id)
        except Exception:
            meta = None
        return jsonify({"ok": True, "data": data, "meta": meta})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/<int:asset_id>/whitepaper-summary")
def api_asset_whitepaper_summary(asset_id: int):
    """获取资产的白皮书结构化摘要。"""
    try:
        data = _get_db_stats().get_whitepaper_summary(asset_id)
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/whitepaper/extract/<int:asset_id>", methods=["POST"])
def api_whitepaper_extract(asset_id: int):
    """按需提取白皮书摘要。"""
    force = (request.get_json(silent=True) or {}).get("force") == 1

    def _worker(log):
        import subprocess
        cmd = [
            sys.executable,
            str(SCRIPTS_BIN / "extract_whitepaper_summary.py"),
            "--asset_id", str(asset_id),
        ]
        if force:
            cmd.append("--force")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr[-500:]}
        return {"ok": True, "data": _get_db_stats().get_whitepaper_summary(asset_id)}

    task_id = task_mgr.submit_func_task(f"白皮书摘要: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/tokenomics/query/<int:asset_id>", methods=["POST"])
def api_tokenomics_query(asset_id: int):
    """按需提取代币经济学数据（tokenomics.com 优先，未命中返回 needs_url 供前端弹框）。"""
    force = (request.get_json(silent=True) or {}).get("force") == 1

    def _worker(log):
        return _get_db_stats().query_tokenomics(asset_id, force=force, log=log)

    task_id = task_mgr.submit_func_task(f"代币经济学: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/tokenomics/scrape-url/<int:asset_id>", methods=["POST"])
def api_tokenomics_scrape_url(asset_id: int):
    """按用户提供的网址抓取代币经济学数据（LLM 提取）。"""
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify({"ok": False, "error": "缺少网址"}), 400

    def _worker(log):
        return _get_db_stats().query_tokenomics_by_url(asset_id, url, log=log)

    task_id = task_mgr.submit_func_task(f"代币经济学(网址): asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/tokenomics/ai/<int:asset_id>", methods=["POST"])
def api_tokenomics_ai(asset_id: int):
    """用户未提供网址时，直接触发 AI 测算代币经济学（文档 + LLM）。"""
    def _worker(log):
        return _get_db_stats().query_tokenomics_ai(asset_id, log=log)

    task_id = task_mgr.submit_func_task(f"代币经济学(AI测算): asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/tokenomics-images/<int:asset_id>/<path:filename>")
def api_tokenomics_image(asset_id: int, filename: str):
    """提供代币经济学提取保存的图片（分配图/排放曲线等）。"""
    directory = TOKENOMICS_IMAGES_ROOT / str(asset_id)
    if not directory.is_dir():
        return jsonify({"ok": False, "error": "图片目录不存在"}), 404
    return send_from_directory(directory, filename)


@app.route("/api/docs/<path:rel_path>")
def api_docs_file(rel_path: str):
    """提供文档存储中的文件（白皮书、审计报告等）。

    storage_path 为相对路径，相对于 DOCS_STORAGE_ROOT。
    路由格式：/api/docs/btc_2/whitepapers/bitcoin.pdf
    """
    # 安全检查：防止路径穿越
    safe_path = (DOCS_STORAGE_ROOT / rel_path).resolve()
    try:
        safe_path.relative_to(DOCS_STORAGE_ROOT.resolve())
    except ValueError:
        return jsonify({"ok": False, "error": "非法路径"}), 400

    if not safe_path.is_file():
        return jsonify({"ok": False, "error": "文件不存在"}), 404

    return send_from_directory(DOCS_STORAGE_ROOT, rel_path)


@app.route("/api/assets/<int:asset_id>/reset-deep-crawl", methods=["POST"])
def api_reset_deep_crawl(asset_id: int):
    """重置 deep_crawled_at，允许 B2 重新爬取该资产。"""
    try:
        result = _get_db_stats().reset_deep_crawl(asset_id)
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _parse_discovered(output: str) -> int:
    """从 B2/B3 脚本输出中解析本轮新发现的文档链接数（discovered）。

    B2/B3 结束时都会输出一行 JSON：{"status": "complete", ..., "discovered": N}。
    优先解析该 JSON；失败时回退匹配摘要行 "+N docs"。
    """
    if not output:
        return 0
    for line in reversed(output.splitlines()):
        line = line.strip()
        if '"discovered"' in line and '"status"' in line:
            try:
                data = json.loads(line)
                return int(data.get("discovered") or 0)
            except (json.JSONDecodeError, ValueError, TypeError):
                pass
    m = re.search(r"\+(\d+)\s+docs", output)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return 0


def _run_re_crawl_full(asset_id: int) -> dict:
    """执行完整重新爬取（清理爬取产物 → 逐层 B2/B3 爬取，最多 8 层）。"""
    b2_script = str(SCRIPTS_BIN / "phase_b2_deep_doc_discovery.py")
    b3_script = str(SCRIPTS_BIN / "phase_b2_spa_browser_crawl.py")

    if not os.path.exists(b2_script):
        return {"ok": False, "error": f"B2 脚本不存在: {b2_script}"}
    if not os.path.exists(b3_script):
        return {"ok": False, "error": f"B3 脚本不存在: {b3_script}"}

    rounds = []
    MAX_ROUNDS = 8  # 最多爬 8 层
    MAX_DOCS = 100  # 累计文档链接上限，超过即停止
    total_timeout = 900  # 单次脚本超时兜底（秒）

    try:
        reset_result = _get_db_stats().reset_full_crawl(asset_id)

        total_discovered = 0
        stopped_by_doc_limit = False

        for round_num in range(1, MAX_ROUNDS + 1):
            # B2 深度爬取（limit 调大，确保一次运行完整处理当前层）
            b2_result = subprocess.run(
                [sys.executable, "-u", b2_script, "--asset-id", str(asset_id),
                 "--limit", "1000", "--workers", "10"],
                cwd=str(SCRIPTS_BIN), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=min(600, total_timeout),
            )
            b2_ok = b2_result.returncode == 0
            b2_output = b2_result.stdout[-2000:] if b2_result.stdout else ""
            b2_new_docs = _parse_discovered(b2_output)
            total_discovered += b2_new_docs

            rounds.append({
                "round": round_num,
                "b2": {"ok": b2_ok, "new_docs": b2_new_docs, "output": b2_output},
                "b3": None,
            })

            # B3 SPA 爬取
            b3_result = subprocess.run(
                [sys.executable, "-u", b3_script, "--asset-id", str(asset_id),
                 "--limit", "100", "--concurrency", "4"],
                cwd=str(SCRIPTS_BIN), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=min(300, total_timeout),
            )
            b3_ok = b3_result.returncode == 0
            b3_output = b3_result.stdout[-2000:] if b3_result.stdout else ""
            b3_new_docs = _parse_discovered(b3_output)
            total_discovered += b3_new_docs

            rounds[-1]["b3"] = {"ok": b3_ok, "new_docs": b3_new_docs, "output": b3_output}

            # 收敛判断：B2 与 B3 本轮都未发现新链接 → 停止
            if b2_new_docs == 0 and b3_new_docs == 0:
                break

            # 累计文档链接超过 100 条 → 停止继续爬取
            if total_discovered >= MAX_DOCS:
                stopped_by_doc_limit = True
                break

        return {
            "ok": True,
            "data": {
                "reset": reset_result,
                "rounds": rounds,
                "total_rounds": len(rounds),
                "total_discovered": total_discovered,
                "stopped_by_doc_limit": stopped_by_doc_limit,
            },
        }
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "error": f"爬取超时: {e}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.route("/api/assets/<int:asset_id>/re-crawl-full", methods=["POST"])
def api_re_crawl_full(asset_id: int):
    """完整重新爬取（异步后台执行，避免长请求导致网关超时）。

    启动后前端应轮询 /api/assets/<asset_id>/re-crawl-full/status 获取结果。
    """
    state = AsyncTaskState("recrawl", str(asset_id))
    # 原子尝试启动：已在 running 则返回 pending（幂等去重）
    if not state.try_start({"result": None}):
        return jsonify({"ok": True, "pending": True})

    def _worker():
        try:
            result = _run_re_crawl_full(asset_id)
        except Exception as e:
            result = {"ok": False, "error": str(e) or e.__class__.__name__}
            state.set_failed(str(e) or e.__class__.__name__, {"result": result})
            return
        state.set_done({"result": result})

    threading.Thread(target=_worker, daemon=True).start()
    return jsonify({"ok": True, "pending": True})


@app.route("/api/assets/<int:asset_id>/re-crawl-full/status")
def api_re_crawl_full_status(asset_id: int):
    """查询重新爬取异步任务状态。"""
    state = AsyncTaskState("recrawl", str(asset_id))
    item = state.get()
    status = item.get("status", "idle")
    if status == "idle":
        return jsonify({"ok": True, "pending": False, "not_started": True})
    if status == "running":
        return jsonify({"ok": True, "pending": True})
    # done / failed 都返回结果
    payload = item.get("payload") or {}
    return jsonify({"ok": True, "pending": False, "result": payload.get("result")})


@app.route("/api/assets/<int:asset_id>/add_entry", methods=["POST"])
def api_add_manual_entry(asset_id: int):
    """手动为资产添加官网链接。"""
    try:
        data = request.get_json(silent=True) or {}
        url = (data.get("url") or data.get("entry_url") or "").strip()
        if not url:
            return jsonify({"ok": False, "error": "缺少 url 参数"}), 400
        if not url.startswith("http"):
            return jsonify({"ok": False, "error": "URL 必须以 http 开头"}), 400
        result = _get_db_stats().add_manual_entry(asset_id, url)
        return jsonify({"ok": True, "data": result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/entries/<int:entry_id>/entry-type", methods=["POST"])
def api_update_entry_type(entry_id: int):
    """修改某条 doc_source_entry 的来源类型（entry_type）。"""
    try:
        data = request.get_json(silent=True) or {}
        entry_type = (data.get("entry_type") or "").strip()
        if not entry_type:
            return jsonify({"ok": False, "error": "缺少 entry_type 参数"}), 400
        result = _get_db_stats().update_entry_type(entry_id, entry_type)
        if not result.get("ok"):
            return jsonify({"ok": False, "error": result.get("error")}), 400
        return jsonify({"ok": True, "data": result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/<int:asset_id>/ai-classify", methods=["POST"])
def api_ai_classify(asset_id: int):
    """对单个资产的未精确分类链接做 AI 内容主题分类（后台任务 + 实时日志）。"""

    def _worker(log):
        return _get_db_stats().ai_classify_asset(asset_id, log=log)

    task_id = task_mgr.submit_func_task(f"AI精确分类: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/assets/<int:asset_id>/ai-noise-clean", methods=["POST"])
def api_ai_noise_clean(asset_id: int):
    """对指定资产执行 AI 噪声清理。"""
    script = str(SCRIPTS_BIN / "phase_b2_ai_noise_clean_by_asset.py")
    if not os.path.exists(script):
        return jsonify({"ok": False, "error": f"脚本不存在: {script}"}), 500
    try:
        result = subprocess.run(
            [sys.executable, "-u", script, "--asset-id", str(asset_id), "--execute"],
            cwd=str(SCRIPTS_BIN), capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()[-1000:]
            return jsonify({"ok": False, "error": "AI 噪声清理失败", "stderr": err}), 500

        stdout = result.stdout or ""
        summary: dict = {}
        for line in stdout.splitlines():
            line = line.strip()
            m = re.match(
                r"^(处理资产|判断域名|噪声域名|噪声链接|保留链接|总检查数):\s*([\d,]+)",
                line,
            )
            if m:
                key_map = {
                    "处理资产": "assets",
                    "判断域名": "domains",
                    "噪声域名": "noise_domains",
                    "噪声链接": "noise_links",
                    "保留链接": "kept_links",
                    "总检查数": "checked",
                }
                summary[key_map[m.group(1)]] = int(m.group(2).replace(",", ""))

        return jsonify({
            "ok": True,
            "data": {
                "asset_id": asset_id,
                "summary": summary,
                "log": stdout[-4000:],
            },
        })
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "AI 噪声清理超时（300秒）"}), 504
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/task_defs")
@ops_auth_required
def api_task_defs():
    defs = {}
    for k, v in TASK_DEFS.items():
        if v.get("hidden"):
            continue
        defs[k] = {
            "name": v["name"],
            "description": v["description"],
            "category": v["category"],
            "default_args": v["default_args"],
        }
    return jsonify({"ok": True, "defs": defs})


@app.route("/api/task_progress")
@ops_auth_required
def api_task_progress():
    try:
        data = _get_db_stats().get_task_progress()
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── DexScreener 辅助添加 ──


@app.route("/api/dexscreener/search")
def api_dexscreener_search():
    """搜索 DexScreener 获取代币信息。"""
    q = (request.args.get("q", "") or "").strip()
    if not q or len(q) < 1:
        return jsonify({"ok": True, "tokens": []})
    try:
        tokens = _get_db_stats().search_dexscreener(q)
        return jsonify({"ok": True, "tokens": tokens})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/create", methods=["POST"])
def api_create_asset():
    """从 DexScreener 数据或手动输入创建资产。"""
    try:
        data = request.get_json(silent=True) or {}
        symbol = (data.get("symbol") or "").strip()
        name = (data.get("name") or "").strip()
        asset_type = (data.get("asset_type") or "token").strip()
        links = data.get("links") or []

        if not symbol:
            return jsonify({"ok": False, "error": "缺少 symbol 参数"}), 400
        if not name:
            return jsonify({"ok": False, "error": "缺少 name 参数"}), 400

        result = _get_db_stats().create_asset_with_links(
            symbol=symbol,
            name=name,
            asset_type=asset_type,
            links=links,
        )
        return jsonify({"ok": True, "data": result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assets/<int:asset_id>/deep_crawl", methods=["POST"])
def api_trigger_deep_crawl(asset_id: int):
    """立即触发指定资产的 B2 深度文档爬取。"""
    try:
        script = str(SCRIPTS_BIN / "phase_b2_deep_doc_discovery.py")
        cmd = [
            sys.executable, "-u", script,
            "--asset-id", str(asset_id),
            "--limit", "100",
            "--workers", "10",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(SCRIPTS_BIN),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return jsonify({
            "ok": True,
            "data": {
                "asset_id": asset_id,
                "pid": proc.pid,
                "message": "B2 深度爬取已触发，正在后台运行",
            },
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── NotebookLM 投研精选 ──


@app.route("/api/notebooklm/links/<int:asset_id>")
def api_notebooklm_links(asset_id: int):
    """获取已缓存的 NotebookLM 精选链接。"""
    try:
        data = _get_db_stats().get_notebooklm_links(asset_id)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/notebooklm/curate/<int:asset_id>", methods=["POST"])
def api_notebooklm_curate(asset_id: int):
    """触发 NotebookLM 精选生成（配额粗筛 + AI 排序）。后台任务 + 实时日志，返回 task_id 供前端轮询。"""
    force = request.args.get("force", "0") == "1"

    def _worker(log):
        return _get_db_stats().curate_notebooklm(asset_id, force=force, log=log)

    task_id = task_mgr.submit_func_task(f"NotebookLM 精选: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


# ── 一键投研（NotebookLM 风格） ──


@app.route("/api/research/list")
def api_research_list():
    """投研过的代币列表（含概况）。支持 ?limit=50&offset=0&q=关键词筛选。"""
    try:
        limit = min(request.args.get("limit", default=50, type=int), 200)
        offset = request.args.get("offset", default=0, type=int)
        q = (request.args.get("q", "") or "").strip()
        data = _get_db_stats().list_research_notebooks(limit=limit, offset=offset, q=q)
        return jsonify({"ok": True, **data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/notebook")
def api_research_notebook(asset_id: int):
    """打开（不存在则创建）一个代币对应的一键投研笔记本。支持 ?refresh=1 强制重采快照。"""
    force_refresh = (request.args.get("refresh", "") or "").strip() == "1"
    try:
        data = _get_db_stats().get_or_create_research_notebook(asset_id, force_refresh=force_refresh)
        if data.get("ok"):
            return jsonify(data)
        return jsonify(data), 404 if "不存在" in (data.get("error") or "") else 500
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/fill-missing", methods=["POST"])
def api_research_fill_missing(asset_id: int):
    """一键补齐单个代币缺失的投研资料（后台任务 + 实时日志）。"""
    def _worker(log):
        return _get_db_stats().fill_missing_materials(asset_id, log=log)

    task_id = task_mgr.submit_func_task(f"补齐缺失: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/research/<int:asset_id>/thesis", methods=["POST"])
def api_research_thesis(asset_id: int):
    """生成结构化研究结论（后台任务 + 实时日志）。"""
    def _worker(log):
        return _get_db_stats().generate_research_thesis(asset_id, log=log)

    task_id = task_mgr.submit_func_task(f"生成研究结论: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/research/<int:asset_id>/tokenomics")
def api_research_tokenomics(asset_id: int):
    """代币经济学结构化数据。"""
    try:
        stats = _get_db_stats()
        data = stats.get_asset_tokenomics(asset_id)
        # meta 见 /api/assets/<id>/tokenomics 同源说明（工单 SSOT-001）
        try:
            meta = stats.get_asset_fundamentals(asset_id)
        except Exception:
            meta = None
        return jsonify({"ok": True, "data": data or {}, "meta": meta})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/competitors")
def api_research_competitors(asset_id: int):
    """同赛道竞品结构化对比。"""
    try:
        limit = int(request.args.get("limit", "8"))
        result = _get_db_stats().get_sector_competitors(asset_id, limit)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/divergence")
def api_research_divergence(asset_id: int):
    """情绪 × 价格 × 链上 背离检测。"""
    try:
        result = _get_db_stats().get_divergence_signals(asset_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/derivatives")
def api_research_derivatives(asset_id: int):
    """衍生品资金面数据（多交易所聚合：资金费率/OI/CVD）。"""
    try:
        force = request.args.get("refresh", "").lower() in ("1", "true", "yes")
        result = _get_db_stats().get_asset_derivatives(asset_id, force_refresh=force)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/market-history")
def api_research_market_history(asset_id: int):
    """行情历史时间序列（日级，价格/市值/成交量等）。"""
    try:
        days = int(request.args.get("days", 30))
        source = request.args.get("source", "cmc")
        result = _get_db_stats().get_asset_market_history(asset_id, days=days, source_code=source)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/signals")
def api_research_signals(asset_id: int):
    """单资产异动信号检测（价格/成交量/OI/资金费率/解锁等 diff）。"""
    try:
        result = _get_db_stats().detect_asset_signals(asset_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/correlation-matrix")
def api_research_correlation_matrix():
    """资产间价格收益相关性矩阵（Pearson）。

    支持两种模式：
      - tier + top_n：按市值分层取 top N
      - asset_ids：指定资产 ID 列表（逗号分隔）
    """
    try:
        tier = request.args.get("tier", "top100")
        top_n = request.args.get("top_n", default=30, type=int)
        days = request.args.get("days", default=90, type=int)
        metric = request.args.get("metric", "price")
        asset_ids_str = request.args.get("asset_ids", "")

        asset_ids = None
        if asset_ids_str:
            asset_ids = [int(x) for x in asset_ids_str.split(",") if x.strip()]

        result = _get_db_stats().compute_correlation_matrix(
            asset_ids=asset_ids,
            tier=tier,
            top_n=top_n,
            days=days,
            metric=metric,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/cex-netflow")
def api_research_cex_netflow(asset_id: int):
    """链上 CEX 净流入/流出（基于交易所钱包标签 + 大额转账日志）。"""
    try:
        hours = request.args.get("hours", default=24, type=int)
        result = _get_db_stats().get_cex_netflow(asset_id, hours)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/whale-flow")
def api_research_whale_flow(asset_id: int):
    """鲸鱼/聪明钱行为流分析（持仓变化 + 大额转账流向）。"""
    try:
        result = _get_db_stats().get_whale_flow(asset_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/<int:asset_id>/onchain-extremes")
def api_research_onchain_extremes(asset_id: int):
    """链上历史极值卡片：MVRV / 活跃地址 / 交易数 / ROI 等全历史百分位。"""
    try:
        result = _get_db_stats().get_onchain_extremes(asset_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/research/notebook/<int:notebook_id>/ask", methods=["POST"])
def api_research_ask(notebook_id: int):
    """基于笔记本资料库进行 AI 问答（后台任务 + 实时日志）。"""
    question = (request.get_json(silent=True) or {}).get("question", "").strip()
    if not question:
        return jsonify({"ok": False, "error": "缺少 question 参数"}), 400

    def _worker(log):
        return _get_db_stats().ask_research_notebook(notebook_id, question, log=log)

    task_id = task_mgr.submit_func_task(f"一键投研问答: notebook {notebook_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/research/<int:asset_id>")
def research_page(asset_id: int):
    """一键投研独立页面（新标签页打开）。"""
    return render_template("research.html", asset_id=asset_id)


@app.route("/api/research/source/content")
def api_research_source_content():
    """抓取单个来源 URL 的正文（HTML/PDF），供投研页按文件类型展开查看资料内容。"""
    url = (request.args.get("url", "") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "缺少 url 参数"}), 400
    try:
        content = _get_db_stats().fetch_research_source_content(url)
        return jsonify({"ok": True, "content": content})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── 链上数据监控 ──


@app.route("/api/onchain/holder/<int:asset_id>")
def api_onchain_holder(asset_id: int):
    """获取指定资产的最新持仓快照。"""
    try:
        data = _get_db_stats().get_onchain_holder_snapshot(asset_id)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/onchain/holder/<int:asset_id>/trend")
def api_onchain_holder_trend(asset_id: int):
    """链上持仓趋势（时间序列）。"""
    try:
        days = request.args.get("days", default=30, type=int)
        data = _get_db_stats().get_onchain_holder_trend(asset_id, days)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/onchain/transfers")
def api_onchain_transfers():
    """获取大额转账记录。"""
    try:
        asset_id = request.args.get("asset_id", type=int)
        is_to_exchange = request.args.get("to_exchange")
        if is_to_exchange is not None:
            is_to_exchange = is_to_exchange.lower() in ("true", "1", "yes")
        limit = min(int(request.args.get("limit", 50)), 200)
        data = _get_db_stats().get_onchain_transfers(
            asset_id=asset_id,
            is_to_exchange=is_to_exchange,
            limit=limit,
        )
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/onchain/alerts")
def api_onchain_alerts():
    """获取链上告警摘要：24h 转入交易所大额转账。"""
    try:
        data = _get_db_stats().get_onchain_alert_summary()
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/onchain/query/<int:asset_id>", methods=["GET", "POST"])
def api_onchain_query(asset_id: int):
    """按需查询指定资产的链上数据（后台任务 + 实时日志）。返回 task_id 供前端轮询。"""
    if request.method == "POST":
        force = (request.get_json(silent=True) or {}).get("force") == 1
    else:
        force = request.args.get("force", "0") == "1"

    def _worker(log):
        return _get_db_stats().query_onchain_data(asset_id, force=force, log=log)

    task_id = task_mgr.submit_func_task(f"链上数据: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/unlocks/<int:asset_id>")
def api_unlocks_get(asset_id: int):
    """读取已缓存的代币解锁数据（只读，不触发爬取）。"""
    try:
        data = _get_db_stats().get_asset_unlocks(asset_id)
        if data:
            return jsonify({"ok": True, "has_unlock_data": True, "data": data})
        # 无缓存数据：返回 200 + 明确语义，而非 404 错误。
        # 该接口只读、不触发爬取，无法区分「从未抓取」与「已确认无解锁计划」，
        # 因此统一提示「暂无已知解锁计划（或尚未抓取）」，前端据此展示友好状态。
        return jsonify({
            "ok": True,
            "has_unlock_data": False,
            "data": None,
            "message": "该资产暂无已知解锁计划（或尚未抓取 tokenomics.com 数据），可点击拉取。",
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/unlocks/query/<int:asset_id>", methods=["GET", "POST"])
def api_unlocks_query(asset_id: int):
    """按需拉取指定资产的代币解锁数据（后台任务 + 实时日志）。返回 task_id 供前端轮询。"""
    if request.method == "POST":
        force = (request.get_json(silent=True) or {}).get("force") == 1
    else:
        force = request.args.get("force", "0") == "1"

    def _worker(log):
        return _get_db_stats().query_token_unlocks(asset_id, force=force, log=log)

    task_id = task_mgr.submit_func_task(f"解锁数据: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/unlocks/scrape-url/<int:asset_id>", methods=["POST"])
def api_unlocks_scrape_url(asset_id: int):
    """按用户提供的 tokenomics 网址抓取解锁数据（后台任务 + 实时日志）。"""
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify({"ok": False, "error": "缺少网址"}), 400

    def _worker(log):
        return _get_db_stats().query_unlocks_by_url(asset_id, url, log=log)

    task_id = task_mgr.submit_func_task(f"解锁数据(网址): asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/unlocks/ai-estimate/<int:asset_id>", methods=["POST"])
def api_unlocks_ai_estimate(asset_id: int):
    """用户未提供网址时，直接触发 AI 测算解锁数据（后台任务 + 实时日志）。"""
    def _worker(log):
        return _get_db_stats().query_unlocks_ai(asset_id, log=log)

    task_id = task_mgr.submit_func_task(f"解锁数据(AI测算): asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/unlocks/event-impact/<int:asset_id>")
def api_unlocks_event_impact(asset_id: int):
    """解锁事件研究：分析历史解锁事件前后的价格走势。"""
    try:
        window = int(request.args.get("window", 14))
        data = _get_db_stats().analyze_unlock_event_impact(asset_id, window_days=window)
        return jsonify({"ok": True, "data": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/social/<int:asset_id>")
def api_social_get(asset_id: int):
    """读取已缓存的社交热度数据（只读，不触发拉取）。"""
    try:
        data = _get_db_stats().get_asset_social_heat(asset_id)
        if data:
            return jsonify({"ok": True, "data": data})
        return jsonify({"ok": False, "error": "无缓存数据"}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/social/query/<int:asset_id>", methods=["GET", "POST"])
def api_social_query(asset_id: int):
    """按需拉取指定资产的社交热度数据（后台任务 + 实时日志）。"""
    if request.method == "POST":
        force = (request.get_json(silent=True) or {}).get("force") == 1
    else:
        force = request.args.get("force", "0") == "1"

    def _worker(log):
        return _get_db_stats().query_social_heat(asset_id, force=force, log=log)

    task_id = task_mgr.submit_func_task(f"社交热度: asset {asset_id}", _worker)
    return jsonify({"ok": True, "pending": True, "task_id": task_id})


@app.route("/api/social/leaderboard")
def api_social_leaderboard():
    """社交热度排行榜：按市值分层展示社交热度最高的资产 + 情绪分布。"""
    try:
        tier = request.args.get("tier", "all")
        limit = request.args.get("limit", default=20, type=int)
        sort_by = request.args.get("sort_by", "score")
        result = _get_db_stats().get_social_heat_leaderboard(
            tier=tier if tier != "all" else None,
            limit=limit,
            sort_by=sort_by,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/holders/query/<int:asset_id>")
def api_holders_query(asset_id: int):
    """按需拉取指定资产的持仓分布快照（从区块浏览器爬取）。"""
    chain = request.args.get("chain", "bsc")
    try:
        data = _get_db_stats().query_holder_snapshot(asset_id, chain=chain)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/holders/<int:asset_id>")
def api_holders_get(asset_id: int):
    """读取已保存的持仓分布数据。"""
    try:
        data = _get_db_stats().get_token_holders(asset_id)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/hot")
def api_market_hot():
    """每日投研推荐：多源交叉验证（Binance + CMC），按综合评分排序。"""
    try:
        from cross_market import get_cross_validated
        limit = int(request.args.get("limit", "30"))
        tier = request.args.get("tier") or None
        result = get_cross_validated(limit, tier=tier)
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/long-tail")
def api_market_long_tail():
    """P2-① 长尾轻量初筛结果（全市场 7000+ 资产 holder/social/momentum 三轴评分）。"""
    try:
        limit = int(request.args.get("limit", "50"))
        min_score = float(request.args.get("min_score", "0"))
        result = _get_db_stats().get_long_tail_screen(limit=limit, min_score=min_score)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/gainers")
def api_market_gainers():
    """24h 涨幅榜：多源交叉验证。"""
    try:
        from cross_market import get_consensus_gainers
        limit = int(request.args.get("limit", "30"))
        tier = request.args.get("tier") or None
        result = get_consensus_gainers(limit, tier=tier)
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/volume")
def api_market_volume():
    """24h 交易量榜：多源交叉验证。"""
    try:
        from cross_market import get_consensus_volume
        limit = int(request.args.get("limit", "30"))
        tier = request.args.get("tier") or None
        result = get_consensus_volume(limit, tier=tier)
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/sector-heatmap")
def api_market_sector_heatmap():
    """赛道轮动热力图：按赛道聚合多源交叉验证结果。"""
    try:
        from cross_market import get_sector_heatmap
        limit = int(request.args.get("limit", "20"))
        result = get_sector_heatmap(limit)
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/overview")
def api_market_overview():
    """六维大盘分析总览：体量/盘面/衍生品情绪/宏观机构/板块/事件 + ETHBTC 风险偏好。"""
    try:
        from macro_market import get_market_overview
        from ethbtc_market import get_ethbtc_overview
        # 注意：必须传原始字符串，不能先转 bool——macro_market 内部按 "1"/"true" 判定，
        # 曾因传 bool True 与 "1" 比较恒不相等，导致 force_refresh 永久失效（55b7f8d 起）。
        # blocking=False：全量刷新实测 148~281 秒，远超前端 30 秒超时，
        # 故 Web 侧只触发后台单飞刷新并立即返回旧数据/占位骨架（stale=true 前端会轮询）。
        force = request.args.get("force_refresh", "0")
        result = get_market_overview(force_refresh=force, blocking=False)

        # 将 ethbtc 风险偏好开关注入维度2「2盘面」的 data（盘面）
        ethbtc = get_ethbtc_overview()
        if "dimensions" in result and "2盘面" in result["dimensions"]:
            result["dimensions"]["2盘面"].setdefault("data", {})["ethbtc"] = ethbtc

        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/signal-filter-log")
def api_signal_filter_log():
    """P0-3 信号入列前过滤审计日志：条数 + 原因分布 + 最近明细。

    Query params: limit(1-200, 默认50), days(默认7)
    """
    try:
        from signal_filter_guard import get_filter_log_summary
        limit = request.args.get("limit", 50, type=int) or 50
        days = request.args.get("days", 7, type=int) or 7
        return jsonify(get_filter_log_summary(limit=limit, days=days))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "total": 0,
                        "recent_total": 0, "by_reason": [], "rows": []}), 500


@app.route("/api/market/onchain-thermometer")
def api_onchain_thermometer():
    """主流币链上估值温度计：MVRV + ROI + 活跃地址 + 交易数 综合百分位。"""
    try:
        # 注意：默认值必须是 int 10，不能是字符串 "10"。
        # Flask 的 request.args.get(k, default, type=int) 仅在参数「存在」时应用 type；
        # 参数缺失时直接返回 default 本身（不转换），故 "10" 会以 str 落到 min(30, limit)
        # → TypeError: '<' not supported between instances of 'str' and 'int'（裸调用必 500）。
        limit = request.args.get("limit", 10, type=int)
        limit = max(3, min(30, limit))
        result = _get_db_stats().get_onchain_thermometer(limit=limit)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/daily-diff")
def api_daily_diff():
    """每日 diff 变化榜：涨跌幅/成交量异动/量价齐升/解锁抛压等。

    Query params:
        date: 指定日期（YYYY-MM-DD）
        categories: 逗号分隔的类型列表，如 price_change_24h,volume_surge_24h
        sectors: 逗号分隔的赛道列表，如 ai,l2,defi
        mcap_tiers: 逗号分隔的市值分层，如 top10,top100
    """
    try:
        diff_date = request.args.get("date")
        categories = request.args.get("categories")
        sectors = request.args.get("sectors")
        mcap_tiers = request.args.get("mcap_tiers")
        date_offset = request.args.get("date_offset", default=0, type=int)
        watchlist_only = request.args.get("watchlist_only", default=0, type=int) == 1
        filter_noise = request.args.get("filter_noise", default=0, type=int) == 1
        cat_list = categories.split(",") if categories else None
        sector_list = sectors.split(",") if sectors else None
        tier_list = mcap_tiers.split(",") if mcap_tiers else None
        result = _get_db_stats().get_daily_diff_summary(
            diff_date=diff_date, categories=cat_list,
            sectors=sector_list, mcap_tiers=tier_list,
            date_offset=max(0, min(30, date_offset)),
            watchlist_only=watchlist_only,
            filter_noise=filter_noise,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/daily-diff/fund-flow")
def api_daily_diff_fund_flow():
    """资金流向榜：赛道级 + 币种级两层。

    Query params:
        date: 指定日期（YYYY-MM-DD）
        limit: 每侧返回数量，默认 10
    """
    try:
        diff_date = request.args.get("date")
        limit = request.args.get("limit", default=10, type=int)
        date_offset = request.args.get("date_offset", default=0, type=int)
        watchlist_only = request.args.get("watchlist_only", default=0, type=int) == 1
        filter_noise = request.args.get("filter_noise", default=0, type=int) == 1
        limit = max(3, min(30, limit))
        result = _get_db_stats().get_fund_flow_rank(
            diff_date=diff_date, limit=limit,
            date_offset=max(0, min(30, date_offset)),
            watchlist_only=watchlist_only,
            filter_noise=filter_noise,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/market/backtest")
def api_market_backtest():
    """每日推荐质量回测。"""
    try:
        days = request.args.get("days", default=30, type=int)
        top_n = request.args.get("top_n", default=10, type=int)
        result = _get_db_stats().get_recommendation_backtest(days, top_n)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── 异动归因 ──

@app.route("/api/daily-diff/attribution", methods=["GET"])
def api_diff_attribution():
    """异动归因：给定 asset_id 和日期，返回可能的异动原因。

    Query params:
        asset_id: 资产 ID
        date: 异动日期（YYYY-MM-DD），默认最新
        date_offset: 相对最新日期的偏移天数，默认 0
    """
    try:
        asset_id = request.args.get("asset_id", type=int)
        diff_date = request.args.get("date")
        date_offset = request.args.get("date_offset", default=0, type=int)
        if not asset_id:
            return jsonify({"ok": False, "error": "缺少 asset_id"}), 400
        result = _get_db_stats().get_diff_attribution(
            asset_id=asset_id, diff_date=diff_date,
            date_offset=max(0, min(30, date_offset)),
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── P1 机会观察列表（opportunity_watchlist） ──

@app.route("/api/opportunity/watchlist", methods=["GET"])
def api_opportunity_watchlist_list():
    """机会观察列表。"""
    try:
        data = _get_db_stats().list_opportunity_watchlist()
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/opportunity/watchlist", methods=["POST"])
def api_opportunity_watchlist_toggle():
    """切换机会观察状态。body: {asset_id, symbol?}"""
    try:
        body = request.get_json(silent=True) or {}
        asset_id = body.get("asset_id")
        if not asset_id:
            return jsonify({"ok": False, "error": "缺少 asset_id"}), 400
        data = _get_db_stats().toggle_opportunity_watch(
            asset_id=int(asset_id),
            symbol=body.get("symbol") or "",
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── 解锁追踪列表（watchlist） ──

@app.route("/api/watchlist", methods=["GET"])
def api_watchlist_list():
    """解锁追踪列表：默认全站近期解锁（canonical 同源），watchlist_only=1 仅手工追踪。"""
    try:
        days = request.args.get("days", 60, type=int) or 60
        watchlist_only = request.args.get("watchlist_only", "0") in ("1", "true", "True")
        data = _get_db_stats().list_watchlist(days=days, watchlist_only=watchlist_only)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/watchlist", methods=["POST"])
def api_watchlist_add():
    """加入解锁追踪列表。body: {asset_id, short_plan_note, target_unlock_date, target_unlock_pct}"""
    try:
        body = request.get_json(silent=True) or {}
        asset_id = body.get("asset_id")
        if not asset_id:
            return jsonify({"ok": False, "error": "缺少 asset_id"}), 400
        data = _get_db_stats().add_watchlist(
            asset_id=int(asset_id),
            short_plan_note=body.get("short_plan_note", "") or "",
            target_unlock_date=body.get("target_unlock_date"),
            target_unlock_pct=body.get("target_unlock_pct"),
        )
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/watchlist/<int:watch_id>", methods=["DELETE"])
def api_watchlist_remove(watch_id: int):
    """从解锁追踪列表移除。"""
    try:
        data = _get_db_stats().remove_watchlist(watch_id)
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── CM 链上指标：SQL 执行 ──

@app.route("/api/cm/exec_sql", methods=["POST"])
@ops_auth_required
def api_cm_exec_sql():
    """执行 CM 相关 SQL 文件（建表/视图）。body: {sql_file: 'biz/cm_asset_onchain_daily.sql'}"""
    try:
        body = request.get_json(silent=True) or {}
        sql_file = body.get("sql_file", "")
        if not sql_file:
            return jsonify({"ok": False, "error": "缺少 sql_file 参数"}), 400

        sql_path = SQL_DIR / sql_file
        if not sql_path.exists():
            return jsonify({"ok": False, "error": f"SQL 文件不存在: {sql_file}"}), 400

        sql_content = sql_path.read_text(encoding="utf-8")
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(sql_content)

        return jsonify({"ok": True, "message": f"执行成功: {sql_file}"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cm/mvrv")
def api_cm_mvrv():
    """CM MVRV 多币分位仪表盘。"""
    try:
        data = _get_db_stats().get_cm_mvrv_dashboard()
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cm/activity")
def api_cm_activity():
    """CM 链上活跃度仪表盘。"""
    try:
        data = _get_db_stats().get_cm_activity_dashboard()
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cm/valuation")
def api_cm_valuation():
    """CM 估值锚仪表盘（市值/供应/价格 + 一致性校验）。"""
    try:
        data = _get_db_stats().get_cm_valuation_dashboard()
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/hack/feed")
def api_hack_feed():
    """近期黑客/安全事件列表。"""
    try:
        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT h.id, h.name, h.technique, h.amount, h.returned_funds,
                           h.chain, h.hack_date, h.classification, h.bridge_hack,
                           a.canonical_symbol AS symbol, a.canonical_name AS asset_name
                    FROM biz.asset_hacks h
                    LEFT JOIN core.asset a ON a.asset_id = h.asset_id
                    ORDER BY h.hack_date DESC NULLS LAST
                    LIMIT 50
                """)
                rows = cur.fetchall()

            events = []
            for r in rows:
                amt = r["amount"]
                ret = r["returned_funds"]
                events.append({
                    "id": r["id"],
                    "name": r["name"],
                    "technique": r["technique"],
                    "amount_usd": float(amt) if amt else None,
                    "returned_usd": float(ret) if ret else None,
                    "chain": r["chain"],
                    "hack_date": str(r["hack_date"]) if r["hack_date"] else None,
                    "classification": r["classification"],
                    "bridge_hack": r["bridge_hack"],
                    "symbol": r["symbol"],
                    "asset_name": r["asset_name"],
                })

            return jsonify({"ok": True, "events": events, "total": len(events)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/funding/rounds")
def api_funding_rounds():
    """近期融资轮次列表。"""
    try:
        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT r.id, r.protocol_name, r.round, r.raise_date,
                           r.amount, r.sector, r.category,
                           r.lead_investors, r.other_investors, r.valuation,
                           a.canonical_symbol AS symbol, a.canonical_name AS asset_name
                    FROM biz.asset_raises r
                    LEFT JOIN core.asset a ON a.asset_id = r.asset_id
                    ORDER BY r.raise_date DESC NULLS LAST
                    LIMIT 50
                """)
                rows = cur.fetchall()

            rounds = []
            for r in rows:
                amt = r["amount"]
                val = r["valuation"]
                rounds.append({
                    "id": r["id"],
                    "protocol": r["protocol_name"],
                    "round": r["round"],
                    "raise_date": str(r["raise_date"]) if r["raise_date"] else None,
                    "amount_millions": float(amt) if amt else None,
                    "sector": r["sector"],
                    "category": r["category"],
                    "lead_investors": r["lead_investors"],
                    "other_investors": r["other_investors"],
                    "valuation_millions": float(val) if val else None,
                    "symbol": r["symbol"],
                    "asset_name": r["asset_name"],
                })

            # 数据截止日期
            cutoff = None
            if rounds and rounds[0].get("raise_date"):
                cutoff = max(r["raise_date"] for r in rounds if r.get("raise_date"))

            return jsonify({"ok": True, "rounds": rounds, "total": len(rounds), "data_cutoff": cutoff})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/github/overview")
def api_github_overview():
    """GitHub 活跃度总览：Top-N 活跃 repo + 僵尸 repo 预警。"""
    try:
        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT owner_login, repo_name, stars_count, forks_count,
                           total_commits_52w, contributor_count_52w,
                           pushed_at, language, archived,
                           weekly_commit_counts
                    FROM biz.github_repo_activity
                    ORDER BY pushed_at DESC NULLS LAST
                    LIMIT 100
                """)
                rows = cur.fetchall()

            repos = []
            for r in rows:
                pushed = r["pushed_at"]
                is_stale = False
                if pushed:
                    from datetime import datetime, timezone, timedelta
                    now = datetime.now(timezone.utc)
                    if hasattr(pushed, 'tzinfo') and pushed.tzinfo is None:
                        pushed = pushed.replace(tzinfo=timezone.utc)
                    days_since = (now - pushed).days
                    is_stale = days_since > 90
                else:
                    days_since = None

                repos.append({
                    "owner": r["owner_login"],
                    "repo": r["repo_name"],
                    "stars": r["stars_count"],
                    "forks": r["forks_count"],
                    "commits_52w": r["total_commits_52w"],
                    "contributors": r["contributor_count_52w"],
                    "pushed_at": str(pushed) if pushed else None,
                    "days_since_push": days_since,
                    "is_stale": is_stale,
                    "language": r["language"],
                    "archived": r["archived"],
                })

            active = [r for r in repos if not r["is_stale"] and not r["archived"]]
            stale = [r for r in repos if r["is_stale"] and not r["archived"]]
            archived_repos = [r for r in repos if r["archived"]]

            return jsonify({
                "ok": True,
                "total": len(repos),
                "active_count": len(active),
                "stale_count": len(stale),
                "archived_count": len(archived_repos),
                "active_top10": active[:10],
                "stale_top10": stale[:10],
            })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
