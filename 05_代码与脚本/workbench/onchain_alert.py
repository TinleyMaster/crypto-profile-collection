"""
链上异动告警（CoinGlass On-Chain Alert 风格）蓝图。

功能：
  - GET /onchain-alert                 渲染独立页面
  - GET /api/onchain-alert/ranking     代币级净流榜单（视图 tab × 时间窗 × 链/交易所筛选）
  - GET /api/onchain-alert/token       选中代币的流入流出统计序列 + 转账流水明细
  - GET /api/onchain-alert/meta        筛选项（链 + 交易所家族名）

设计要点（与既有管道的边界）：
  - 复用 biz.onchain_transfer_log（chain_transfer_monitor 守护进程已生产级写入），不新增采集、不新增表。
  - 归因采用「读侧 union」：同时匹配 biz.onchain_exchange_wallet(confidence='high')
    与 biz.onchain_address_label(label_type='exchange')，在查询层实时重新判定
    from/to 是否为交易所钱包。这样不改动写入 daemon、不引入误标风险。
  - 方向语义对齐 CoinGlass：Inflow = 转入交易所（潜在抛压）；Outflow = 从交易所转出（提币）。
  - 视图口径：net_inflow = inflow - outflow（正=净充提至交易所）；
              net_outflow = outflow - inflow（正=净提币离场）。
"""

from __future__ import annotations

import logging
import os
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlencode
from flask import Blueprint, render_template, jsonify, request

try:
    from task_manager import _get_web_db as _get_db  # 独立 Web 池：长窗 API 不抢后台任务连接
except Exception:  # 兜底：直接走环境变量
    from psycopg import connect as _pg_connect
    from contextlib import contextmanager

    @contextmanager
    def _get_db():
        c = _pg_connect(os.environ["DATABASE_URL"], connect_timeout=30)
        try:
            yield c
        finally:
            c.close()

import psycopg.rows

onchain_alert_bp = Blueprint("onchain_alert", __name__)

logger = logging.getLogger(__name__)

# ── 可调参数区（阈值可用环境变量覆盖，调参不用改业务逻辑）──
# 低流动性：24h 成交额 < 阈值 或 |资金流/成交额| > 阈值，vol_ratio 参考性差
LOW_LIQ_VOLUME_USD = float(os.environ.get("ONCHAIN_LOW_LIQ_VOLUME_USD", "500000"))
LOW_LIQ_VOL_RATIO = float(os.environ.get("ONCHAIN_LOW_LIQ_VOL_RATIO", "5.0"))
# 滚动聚合的「脉冲」定义：单笔流水 ≥ 该美元金额
ROLLING_PULSE_USD = float(os.environ.get("ONCHAIN_ROLLING_PULSE_USD", "1000000"))
# 滚动聚合窗口（小时）
ROLLING_WINDOWS = (4, 12, 24)
# 脉冲阈值模式：fixed=固定金额（默认）/ mcap=相对 24h 市值比例；缺市值时回退 fixed
PULSE_MODES = ("fixed", "mcap")
DEFAULT_PULSE_MODE = os.environ.get("ONCHAIN_ROLLING_PULSE_MODE", "fixed").strip().lower()
if DEFAULT_PULSE_MODE not in PULSE_MODES:
    DEFAULT_PULSE_MODE = "fixed"
ROLLING_PULSE_MCAP_RATIO = float(
    os.environ.get("ONCHAIN_ROLLING_PULSE_MCAP_RATIO", "0.005"))

# ── 短 TTL 响应缓存 ────────────────────────────────────────────────────
# 链上数据本身 5 分钟粒度，页面又 45s 自动刷新；长窗（30d/全历史）单次要
# 扫 37 万~136 万行，重复刷新纯属白烧 DB。对成功响应按完整 query 缓存，
# TTL 按窗口分档（短窗 20s / 长窗 60s / 全历史 120s），只缓存内存、不跨 worker。
_RESP_CACHE: dict[str, tuple[float, dict]] = {}
_RESP_CACHE_LOCK = threading.Lock()
_RESP_CACHE_MAX = 128


def _cache_ttl() -> int:
    raw = request.args.get("hours", "24")
    try:
        hours = 0 if str(raw).lower() == "all" else int(raw)
    except (TypeError, ValueError):
        hours = 24
    return 120 if hours == 0 else (60 if hours >= 72 else 20)


def _cached_response(fn):
    """按完整 query string 缓存成功响应；命中直接返回，不再查库。"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        key = request.path + "?" + urlencode(sorted(request.args.items()))
        ttl = _cache_ttl()
        now = _time.monotonic()
        with _RESP_CACHE_LOCK:
            hit = _RESP_CACHE.get(key)
            if hit and now - hit[0] < ttl:
                logger.info("onchain cache hit path=%s age=%.1fs ttl=%ss",
                            request.path, now - hit[0], ttl)
                return jsonify(hit[1])
        resp = fn(*args, **kwargs)
        try:
            payload = resp.get_json(silent=True)
            if isinstance(payload, dict) and payload.get("ok"):
                with _RESP_CACHE_LOCK:
                    if len(_RESP_CACHE) >= _RESP_CACHE_MAX:
                        for k in sorted(_RESP_CACHE, key=lambda k: _RESP_CACHE[k][0])[:_RESP_CACHE_MAX // 4]:
                            _RESP_CACHE.pop(k, None)
                    _RESP_CACHE[key] = (now, payload)
        except Exception:
            pass  # 缓存失败不影响主链路
        return resp
    return wrapper

# 链 -> 区块浏览器交易 URL 模板（用于前端跳转核实）
_EXPLORER_TX = {
    "eth": "https://etherscan.io/tx/{tx}",
    "ethereum": "https://etherscan.io/tx/{tx}",
    "bsc": "https://bscscan.com/tx/{tx}",
    "bnb": "https://bscscan.com/tx/{tx}",
    "arbitrum": "https://arbiscan.io/tx/{tx}",
    "base": "https://basescan.org/tx/{tx}",
    "optimism": "https://optimistic.etherscan.io/tx/{tx}",
    "polygon": "https://polygonscan.com/tx/{tx}",
    "avax": "https://snowtrace.io/tx/{tx}",
    "avalanche": "https://snowtrace.io/tx/{tx}",
    "solana": "https://solscan.io/tx/{tx}",
    "tron": "https://tronscan.org/#/transaction/{tx}",
    "ton": "https://tonscan.org/tx/{tx}",
    "sui": "https://suiscan.xyz/mainnet/tx/{tx}",
    "aptos": "https://explorer.aptoslabs.com/txn/{tx}",
}

# 链展示名（给筛选用）
_CHAIN_LABEL = {
    "eth": "Ethereum", "ethereum": "Ethereum",
    "bsc": "BSC", "bnb": "BSC",
    "arbitrum": "Arbitrum", "base": "Base", "optimism": "Optimism",
    "polygon": "Polygon", "avax": "Avalanche", "avalanche": "Avalanche",
    "solana": "Solana", "tron": "Tron", "ton": "TON", "sui": "Sui", "aptos": "Aptos",
}

# 视图 -> 展示名
VIEW_LABELS = {
    "net_inflow": "净流入",
    "inflow": "流入",
    "net_outflow": "净流出",
    "outflow": "流出",
}

# 交易哈希的测试数据前缀（参数化传入，避免裸 % 被当成占位符）
_TEST_TX_PREFIX = "0xtest%"

# 交易所家族判定：先按冒号拆（Binance: Hot Wallet 20 → Binance），再按空格拆（Binance 14 → Binance）
_FAMILY_SQL = "split_part(split_part({col}, ':', 1), ' ', 1)"

# ── 榜单噪音过滤 ──
# 默认剔除稳定币（core.asset.asset_type='stablecoin'，不受 symbol 重名污染，
# 且不误杀名字带 USDT/USDC 的 meme 币）。可选额外剔除封装/质押/LP/合成资产。
_STABLE_ASSET_TYPE = "stablecoin"
_NOISE_SECTORS = {"wrapped", "lp_token", "synthetic"}
# 质押/封装/RWA 衍生品噪音（流动性往返无交易信号，且不在 asset_type='stablecoin' 覆盖内）。
# 全部存大写，与 SQL 侧 UPPER(canonical_symbol) 比较保持一致。
_NOISE_SYMBOLS = {
    "STETH", "WSTETH", "CBETH", "CBBTC", "BBSOL", "SOLVBTC", "XAUT", "PAXG",
    "SNDKB", "SNDK", "BTCB", "WBTC", "WETH", "USDB", "EURT",
}

# 时间窗档位（小时）：短窗看异动、长窗看趋势；桶粒度随窗口自适应（见 _bucket_span）
WINDOW_HOURS = (0, 1, 4, 12, 24, 72, 168, 720)  # 0=全历史 / 1h / 4h / 12h / 24h / 3d / 7d / 30d
MAX_WINDOW_HOURS = max(h for h in WINDOW_HOURS if h > 0)
# 盘面信号共振窗口（小时）：榜单/详情展示近 N 小时内 scan_signal 的高置信异动
SIGNAL_LOOKBACK_HOURS = 24
# 链上大额单笔高亮阈值（美元）：超过则流水明细打「大额」徽标
LARGE_TRANSFER_USD = 5_000_000

# ── 流水明细地址角色标签 ──
# 非交易所地址按 biz.onchain_address_label 的 label_type 归类（只读 high/medium）。
_ROLE_LABELS = {
    "dex": "DEX",
    "market_maker": "做市商",
    "bridge": "跨桥",
    "mev_bot": "MEV",
    "relay_solver": "中继",
    "whale": "巨鲸",
    "smart_money": "聪明钱",
    "project_team": "项目方",
    "token": "代币合约",
    "burn": "销毁",
    "other": "其他",
}
# 同一地址命中多类标签时的展示优先级（越靠前越优先）
_ROLE_PRIORITY = [
    "market_maker", "mev_bot", "bridge", "relay_solver", "dex",
    "project_team", "smart_money", "whale", "token", "burn", "other",
]
_ROLE_ORDER = {t: i for i, t in enumerate(_ROLE_PRIORITY)}
# 榜单排序口径：amount=金额降序（默认）/ mcap=资金流占市值 / vol=资金流占 24h 成交额
RANK_SORTS = ("amount", "mcap", "vol")

# 流水噪音枚举：角色噪音（做市商/MEV/中继/跨桥）优先，其次交易所跨家族互转=内部调拨
_NOISE_ROLE_MAP = {
    "market_maker": "market_maker",
    "mev_bot": "mev",
    "relay_solver": "relay",
    "bridge": "bridge",
}
_NOISE_TYPE_LABELS = {
    "internal_transfer": "内部调拨",
    "market_maker": "做市商",
    "mev": "MEV",
    "relay": "中继",
    "bridge": "跨桥",
}
# 角色噪音对应的 label_type 白名单（由 _NOISE_ROLE_MAP 派生，避免两处漏改）
_NOISE_ROLE_LABEL_SQL = "(" + ", ".join(f"'{k}'" for k in _NOISE_ROLE_MAP) + ")"

# 标签新鲜度阈值（小时）：本地热跑每 30min 一次，故 >2h 视为偏旧；>26h 表示漏掉
# 一整轮每日全量（生产上真实发生过 11 天断供，见 scheduler.py 的 enrich_reminder 注释）。
LABEL_AGING_HOURS = 2.0
LABEL_STALE_HOURS = 26.0

# 催化剂标题脏值过滤：上游 kol_news_media_binance_square_11 有 508 条把字面量
# 'null' 写进 title（原帖本身无标题），其中 419 条已被 catalyst_impact 关联。
# 这些记录的方向计数与「最新一条标题」都是噪音，展示层统一剔除。
# 依赖 ac 别名——只用于 JOIN biz.asset_catalyst ac 的查询。
_CATALYST_TITLE_OK = (
    "ac.title IS NOT NULL AND btrim(ac.title) <> '' "
    "AND lower(btrim(ac.title)) <> 'null'"
)


def _explorer_url(chain: str, tx_hash: str) -> str | None:
    tpl = _EXPLORER_TX.get((chain or "").lower())
    if not tpl or not tx_hash:
        return None
    return tpl.format(tx=tx_hash)


def _chain_disp(chain: str) -> str:
    return _CHAIN_LABEL.get((chain or "").lower(), (chain or "?").upper())


def _short_addr(addr: str | None) -> str:
    """地址缩写展示（对齐 CoinGlass 的 0xa8c_20b 风格）。"""
    if not addr:
        return "—"
    a = str(addr)
    if len(a) <= 14:
        return a
    return f"{a[:6]}_{a[-4:]}"


def _pick_label(exchange: str | None, names, address: str | None) -> str:
    """From/To 展示优先级：交易所名 > 首个标签名 > 缩写地址。"""
    if exchange:
        return exchange
    if names:
        for n in names:
            if n:
                return str(n)
    return _short_addr(address)


def _exch_cte() -> str:
    """交易所地址集合：high 置信度钱包库 + exchange 标签地址库（high/medium）。

    读侧 union，不写入任何表。
    外层按 (address, chain) 收敛为一行——若同一地址同时存在于两张表、或带两个
    不同 exchange_name，UNION 的三元组去重不成立，LEFT JOIN 会让行数翻倍、
    使 per-asset 的 SUM(value_usd) 放大。
    """
    return """
        WITH exch_raw AS (
            SELECT address, chain, exchange_name
            FROM biz.onchain_exchange_wallet
            WHERE confidence = 'high'
            UNION
            SELECT address, chain, label_name
            FROM biz.onchain_address_label
            WHERE label_type = 'exchange'
              AND confidence IN ('high', 'medium')
        ),
        exch AS (
            SELECT address, chain, min(exchange_name) AS exchange_name
            FROM exch_raw
            GROUP BY address, chain
        )
    """


def _window_conds(hours, chain, *, asset_id=None, alias="src"):
    """窗口 / 链 / 脏数据过滤条件，ranking、chart、history、漏报量共用。

    返回 (条件列表, 参数列表)——条件顺序即占位符顺序，调用方按序拼接不得重排。
    """
    conds = [
        f"{alias}.asset_id IS NOT NULL",
        f"{alias}.value_usd IS NOT NULL AND {alias}.value_usd > 0",
        f"{alias}.is_suspect IS NOT TRUE",
        f"{alias}.tx_hash NOT LIKE %s",
    ]
    params: list = [_TEST_TX_PREFIX]
    # hours <= 0 = 全历史：不加时间下限（条件顺序须与 params 顺序一一对应）
    if hours > 0:
        conds.insert(0, f"{alias}.block_timestamp >= NOW() - (%s * INTERVAL '1 hour')")
        params.insert(0, hours)
    if chain:
        conds.append(f"{alias}.chain = %s")
        params.append(chain)
    if asset_id is not None:
        conds.append(f"{alias}.asset_id = %s")
        params.append(asset_id)
    return conds, params


def _base_cte(hours, chain, exchange, *, asset_id=None):
    """四层 CTE：tl（窗口/链/脏数据）→ j（JOIN exch）→ clean（剔同所互转）
    → flagged（算 is_in / is_out）。ranking / chart / history 共用。

    返回 (sql 片段, 参数列表)。筛选条件按需拼接，不做 `%s IS NULL OR ...` 的参数体操。
    """
    conds, params = _window_conds(hours, chain, asset_id=asset_id, alias="src")

    # j 层已把 exchange_name 投影为 f_ex / t_ex，家族投影为 f_fam / t_fam；
    # clean / flagged 层只能引用这些投影列，不能再写 f.xxx / t.xxx（会丢 FROM 别名）。
    # 同所家族互转剔除：必须保留 NULL 守卫（NOT(f=t) 会因 NULL 比较误杀单端命中的正常流入流出）
    clean_conds = [
        "(f_ex IS NOT NULL OR t_ex IS NOT NULL)",
        "(f_ex IS NULL OR t_ex IS NULL OR f_fam <> t_fam)",
    ]

    # 交易所筛选：按家族等值匹配；选 E 时 inflow 只认「转入 E」，outflow 只认「转出 E」
    if exchange:
        in_flag = "(t_ex IS NOT NULL AND t_fam = %s)"
        out_flag = "(f_ex IS NOT NULL AND f_fam = %s)"
        clean_conds.append("(f_fam = %s OR t_fam = %s)")
        flag_params = [exchange, exchange, exchange, exchange]
    else:
        in_flag = "(t_ex IS NOT NULL)"
        out_flag = "(f_ex IS NOT NULL)"
        flag_params = []

    sql = f"""
        {_exch_cte()},
        tl AS (
            SELECT src.asset_id, src.chain, src.block_timestamp, src.value, src.value_usd,
                   src.from_address, src.to_address, src.tx_hash,
                   src.from_label_names, src.to_label_names
            FROM biz.onchain_transfer_log src
            WHERE {' AND '.join(conds)}
        ),
        j AS (
            SELECT tl.*,
                   f.exchange_name AS f_ex,
                   t.exchange_name AS t_ex,
                   {_FAMILY_SQL.format(col='f.exchange_name')} AS f_fam,
                   {_FAMILY_SQL.format(col='t.exchange_name')} AS t_fam
            FROM tl
            LEFT JOIN exch f ON f.address = tl.from_address AND f.chain = tl.chain
            LEFT JOIN exch t ON t.address = tl.to_address   AND t.chain = tl.chain
        ),
        clean AS (
            SELECT * FROM j
            WHERE {' AND '.join(clean_conds)}
        ),
        flagged AS (
            SELECT clean.*, {in_flag} AS is_in, {out_flag} AS is_out
            FROM clean
        )
    """
    return sql, params + flag_params


def _view_metric(view, inflow_usd, outflow_usd, inflow_qty, outflow_qty):
    """按视图派生 (美元指标, 数量指标)。"""
    if view == "inflow":
        return inflow_usd, inflow_qty
    if view == "outflow":
        return outflow_usd, outflow_qty
    if view == "net_outflow":
        return outflow_usd - inflow_usd, outflow_qty - inflow_qty
    # net_inflow（默认）
    return inflow_usd - outflow_usd, inflow_qty - outflow_qty


def _parse_common_args():
    """解析 ranking / token 的公共查询参数。"""
    raw_hours = str(request.args.get("hours", 24)).strip().lower()
    if raw_hours in ("all", "full", "0"):
        hours = 0                       # 全历史哨兵：SQL 不加时间下限
    else:
        try:
            hours = int(raw_hours)
        except (TypeError, ValueError):
            hours = 24
        # 时间窗档位：短窗看异动、长窗看趋势（最长 30 天）
        hours = min(MAX_WINDOW_HOURS, max(1, hours))
        if hours not in WINDOW_HOURS:
            hours = 24

    view = (request.args.get("view") or "net_inflow").strip().lower()
    if view not in VIEW_LABELS:
        view = "net_inflow"

    chain = (request.args.get("chain") or "").strip() or None
    exchange = (request.args.get("exchange") or "").strip() or None

    # 稳定币/封装噪音过滤：默认剔除（榜单只留交易型代币）
    exclude_stable = request.args.get("exclude_stable", "1") not in ("0", "false", "False")

    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = min(200, max(1, limit))
    return hours, view, chain, exchange, limit, exclude_stable


def _parse_positive_float(raw) -> float | None:
    """解析正数过滤参数；空串/非法/<=0 一律视为未设置。"""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _bucket_span(hours: int) -> int:
    """自适应桶粒度（秒）：把每个窗口控制在 12~30 根柱，长窗不挤成面条。

    1h→12×5min / 4h→16×15min / 12h→24×30min / 24h→24×1h /
    3d→24×3h / 7d→28×6h / 30d→30×1d
    """
    return {
        0: 86400, 1: 300, 4: 900, 12: 1800, 24: 3600,
        72: 10800, 168: 21600, 720: 86400,
    }.get(hours, 86400)


def _bucket_label(span: int) -> str:
    # 全历史时 span 会按实际数据跨度放大到 N 天（见 onchain_alert_token）
    if span >= 86400:
        d = span // 86400
        return "1 天" if d == 1 else f"{d} 天"
    return {
        300: "5 分钟", 900: "15 分钟", 1800: "30 分钟", 3600: "1 小时",
        10800: "3 小时", 21600: "6 小时",
    }.get(span, "1 小时")


def _unlabeled_stats(cur, hours, chain, *, asset_id=None):
    """本窗口内「两端都没命中交易所标签」的可交易代币转账（去重后）笔数与金额。

    这些行被 clean 层整行剔除 ⇒ 在榜单/流水里完全不可见。标签富化只能在本机跑
    （服务器 IP 被 Cloudflare 拦），一旦本地任务断供，表现就是「榜单静默变空」
    而不是报错。把缺口量显式暴露，让静默缺口可被察觉。

    口径必须与榜单对齐，否则这个数字会被两类噪音放大成假信号：
      - 剔除稳定币与封装/质押类噪音资产。这类资产靠封装/解封往返搬量，与榜单要表达的
        「可交易标的资金流」不是一回事；实测 CBBTC/WBTC 一类占未标注量的 98%。
      - 按 (tx_hash, asset_id) 去重取 MAX(value_usd)。同一笔交易内的多跳 Transfer
        （套利/闪电贷/bridge 路由）会把同一笔钱按跳数重复计入，实测虚增约 50%。

    注意：不受 exchange 筛选影响——它描述的是「完全没有交易所身份」的那部分转账。
    """
    conds, params = _window_conds(hours, chain, asset_id=asset_id, alias="tl")
    cur.execute(f"""
        {_exch_cte()},
        unl AS (
            SELECT tl.asset_id, tl.tx_hash, tl.value_usd
            FROM biz.onchain_transfer_log tl
            JOIN core.asset a ON a.asset_id = tl.asset_id
            LEFT JOIN exch f ON f.address = tl.from_address AND f.chain = tl.chain
            LEFT JOIN exch t ON t.address = tl.to_address   AND t.chain = tl.chain
            WHERE {' AND '.join(conds)}
              AND a.asset_type <> '{_STABLE_ASSET_TYPE}'
              AND UPPER(a.canonical_symbol) <> ALL(%s)
              AND f.exchange_name IS NULL AND t.exchange_name IS NULL
        ),
        one AS (
            SELECT tx_hash, asset_id, MAX(value_usd) AS value_usd
            FROM unl GROUP BY tx_hash, asset_id
        )
        SELECT COUNT(*) AS cnt, COALESCE(SUM(value_usd), 0) AS usd
        FROM one
    """, params + [list(_NOISE_SYMBOLS)])
    r = cur.fetchone()
    return {"count": int(r["cnt"] or 0), "value_usd": float(r["usd"] or 0)}


def _label_freshness(cur):
    """标签库命中新鲜度 + 爬取管道活跃度（P0-4 可信口径）。

    旧口径只看 onchain_address_label.updated_at / onchain_exchange_wallet.added_at 的
    MAX，把「爬取管道在跑但近期零命中标签」误报成「标签库停更」。实测 2026-12-26：
    标签命中停在 12-24 01:39 UTC（55.7h），但 biz.onchain_label_fetch_attempt
    的 last_attempt_at 当日仍在推进（近 3 天 78 次尝试）。
    现同时返回命中时间与爬取时间，二者分开呈现，页首以「已打标金额占比」为主口径。
    """
    cur.execute("SELECT MAX(updated_at) AS ts, COUNT(*) AS n FROM biz.onchain_address_label")
    ra = cur.fetchone()
    a, n_labels = ra["ts"], int(ra["n"] or 0)
    cur.execute("SELECT MAX(added_at) AS ts FROM biz.onchain_exchange_wallet")
    b = cur.fetchone()["ts"]
    cur.execute("SELECT MAX(last_attempt_at) AS ts FROM biz.onchain_label_fetch_attempt")
    att = cur.fetchone()["ts"]
    now = datetime.now(timezone.utc)

    attempt_age_hours = round((now - att).total_seconds() / 3600.0, 2) if att else None

    latest = max([t for t in (a, b) if t is not None], default=None)
    if latest is None:
        return {
            "updated_at": None, "age_hours": None, "level": "unknown",
            "aging_hours": LABEL_AGING_HOURS, "stale_hours": LABEL_STALE_HOURS,
            "labeled_addresses": n_labels,
            "last_attempt_at": att.isoformat() if att else None,
            "attempt_age_hours": attempt_age_hours,
            "crawler_active": bool(attempt_age_hours is not None
                                   and attempt_age_hours < LABEL_STALE_HOURS),
        }

    age_hours = (now - latest).total_seconds() / 3600.0
    if age_hours >= LABEL_STALE_HOURS:
        level = "stale"
    elif age_hours >= LABEL_AGING_HOURS:
        level = "aging"
    else:
        level = "fresh"
    return {
        "updated_at": latest.isoformat(),
        "age_hours": round(age_hours, 2),
        "level": level,
        "aging_hours": LABEL_AGING_HOURS,
        "stale_hours": LABEL_STALE_HOURS,
        "labeled_addresses": n_labels,
        "last_attempt_at": att.isoformat() if att else None,
        "attempt_age_hours": attempt_age_hours,
        "crawler_active": bool(attempt_age_hours is not None
                               and attempt_age_hours < LABEL_STALE_HOURS),
    }


def _contract_symbol_candidates(symbol: str) -> list[str]:
    """裸符号 → 合约符号候选（scan_signal.symbol 存 Binance 永续合约名，如
    'B2USDT' / '1000FLOKIUSDT'；core.asset 存裸符号 'B2' / 'FLOKI'）。

    与 scan_daemon._symbol_candidates 反向：从裸符号生成「最贴切→最宽松」候选，
    供页面共振标注跨表匹配（不做归一化会让盘面信号恒空，见审计 P0-1）。
    """
    s = (symbol or "").upper().strip()
    if not s:
        return []
    cands = [s, s + "USDT"]
    if s not in ("BTC", "ETH", "XRP", "DOGE"):
        cands.append("1000" + s + "USDT")
    return cands


def _fetch_scan_signals(cur, asset_ids: list[int], hours: int = SIGNAL_LOOKBACK_HOURS) -> dict[int, list[dict]]:
    """批量取近 N 小时盘面信号（high/medium），按 asset_id 归组。

    返回 {asset_id: [{pool, scenario, confidence, signal_ts, p_dir, oi_dir}]}，
    只保留每条 symbol 的**最新**一条信号（同币 12h 告警冷却，避免卡片刷屏）。
    """
    if not asset_ids:
        return {}
    # 先取裸符号，再生成合约候选
    cur.execute(
        "SELECT asset_id, canonical_symbol FROM core.asset WHERE asset_id = ANY(%s)",
        (asset_ids,))
    sym_map = {r["asset_id"]: r["canonical_symbol"] for r in cur.fetchall()}
    cand_map: dict[str, int] = {}      # 合约候选符号 -> asset_id
    for aid, sym in sym_map.items():
        for c in _contract_symbol_candidates(sym):
            cand_map.setdefault(c, aid)
    if not cand_map:
        return {}

    # hours <= 0 = 全历史：不加时间条件（每符号仍只取最新一条，不会刷屏）
    time_cond = "" if hours <= 0 else "AND signal_ts > NOW() - make_interval(hours => %s)"
    sig_params = [list(cand_map.keys())] + ([] if hours <= 0 else [hours])
    cur.execute(f"""
        SELECT symbol, pool, scenario, confidence, signal_ts, p_dir, oi_dir
        FROM (
            SELECT symbol, pool, scenario, confidence, signal_ts, p_dir, oi_dir,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY signal_ts DESC) AS rn
            FROM biz.scan_signal
            WHERE symbol = ANY(%s)
              AND confidence IN ('high', 'medium')
              {time_cond}
        ) s
        WHERE rn = 1
    """, sig_params)
    out: dict[int, list[dict]] = {}
    for r in cur.fetchall():
        aid = cand_map.get(r["symbol"])
        if aid is None:
            continue
        out.setdefault(aid, []).append({
            "pool": r["pool"], "scenario": r["scenario"],
            "confidence": r["confidence"],
            "signal_ts": r["signal_ts"].isoformat() if r["signal_ts"] else None,
            "p_dir": r["p_dir"], "oi_dir": r["oi_dir"],
        })
    return out


def _fetch_event_watchlist(cur, symbol: str, limit: int = 100) -> list[dict]:
    """事件预置层共振：解锁 / 链上大额转账观察名单（与 scan_daemon 同口径）。

    biz.event_watchlist.symbol 存裸符号（含少数合约符号残留），候选展开匹配；
    事件本身**方向**：解锁=新增流通（抛压）⇒ 利空；链上转账方向不明 ⇒ 中性。
    """
    if not symbol:
        return []
    cands = _contract_symbol_candidates(symbol)
    cur.execute("""
        SELECT event_type, event_date, event_pct, detail, updated_at
        FROM biz.event_watchlist
        WHERE symbol = ANY(%s)
        ORDER BY event_date DESC NULLS LAST, id DESC
        LIMIT %s
    """, (cands, limit))
    out = []
    for r in cur.fetchall():
        out.append({
            "type": r["event_type"],               # unlock / onchain_transfer
            "date": str(r["event_date"])[:10] if r["event_date"] else None,
            "event_pct": float(r["event_pct"]) if r["event_pct"] is not None else None,
            "detail": str(r["detail"] or "").strip(),
            "direction": "bearish" if r["event_type"] == "unlock" else "neutral",
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
        })
    return out


def _stable_flow_summary(cur, hours, chain, exchange, limit: int = 5) -> dict | None:
    """稳定币大额转账汇总：即使榜单默认剔除稳定币，也把「稳定币↔交易所」
    的净流入作为独立信号返回（资金入所待命 = 潜在买盘，链上活跃度前置指标）。

    与 ranking 同口径（_base_cte），只对 core.asset.asset_type='stablecoin'
    的资产聚合；返回 {net_inflow_usd, per: [{symbol, inflow_usd, outflow_usd, net}]}。
    全部稳定币净流出时仍返回（net 为负），供前端提示「提币离场」。
    """
    cte, params = _base_cte(hours, chain, exchange)
    cur.execute(f"""
        {cte}
        SELECT a.canonical_symbol,
               COALESCE(SUM(value_usd) FILTER (WHERE is_in), 0)  AS inflow_usd,
               COALESCE(SUM(value_usd) FILTER (WHERE is_out), 0) AS outflow_usd,
               COUNT(*) FILTER (WHERE is_in OR is_out)           AS cnt
        FROM flagged
        JOIN core.asset a ON a.asset_id = flagged.asset_id
        WHERE a.asset_type = '{_STABLE_ASSET_TYPE}'
        GROUP BY a.asset_id, a.canonical_symbol
        HAVING COUNT(*) FILTER (WHERE is_in OR is_out) > 0
        ORDER BY (COALESCE(SUM(value_usd) FILTER (WHERE is_in), 0)
                - COALESCE(SUM(value_usd) FILTER (WHERE is_out), 0)) DESC
        LIMIT %s
    """, params + [limit])
    rows = cur.fetchall()
    if not rows:
        return None
    per = []
    net_total = 0.0
    for r in rows:
        inf = float(r["inflow_usd"] or 0)
        outf = float(r["outflow_usd"] or 0)
        net_total += inf - outf
        per.append({
            "symbol": r["canonical_symbol"],
            "inflow_usd": inf, "outflow_usd": outf, "net_usd": inf - outf,
            "count": int(r["cnt"] or 0),
        })
    return {"net_inflow_usd": net_total, "per": per}


def _fetch_ranking_bundle(cur, hours, chain, exchange, *, exclude_stable: bool):
    """一次全窗扫描同时产出：榜单聚合 / 未标注缺口 / 稳定币汇总。

    原 ranking 串行跑 3 次 `_base_cte`（主聚合 + _unlabeled_stats + _stable_flow_summary），
    30d/全历史下单次 3~20s，三连扫把 Web 池连接占满 → checkout timeout。
    这里把三份派生挂在同一个 CTE 上，用 JSONB 聚合一次返回。

    ⚠️ 关键性能点（2026-12-11 实测）：**不能复用 `_base_cte`**——它的 tl 用 `src.*`
    投影出 279 字节/行的宽行（含 from/to_label_names 等 JSONB），PG 物化 j 后
    agg/unl/stable 三处各扫一遍 37 万×279B ≈ 100MB，30d 实测 >180s 超时。
    此处自建窄 CTE（只留 7 个必要列，90 字节/行），30d 实测 ~36s。

    口径与原三函数逐字对齐：
      - unl 取 j 层两端未命中（不受 clean/exchange 影响），按 (tx_hash, asset_id) 去重取 MAX；
      - agg 沿用 noise_filter（稳定币 + 噪音符号）；
      - stable 沿用 asset_type='stablecoin' 与 net 降序 LIMIT 5。
    """
    conds, params = _window_conds(hours, chain, alias="src")
    if exchange:
        in_flag = "(t_ex IS NOT NULL AND t_fam = %s)"
        out_flag = "(f_ex IS NOT NULL AND f_fam = %s)"
        clean_conds = [
            "(f_ex IS NOT NULL OR t_ex IS NOT NULL)",
            "(f_ex IS NULL OR t_ex IS NULL OR f_fam <> t_fam)",
            "(f_fam = %s OR t_fam = %s)",
        ]
        params = params + [exchange] * 4
    else:
        in_flag = "(t_ex IS NOT NULL)"
        out_flag = "(f_ex IS NOT NULL)"
        clean_conds = [
            "(f_ex IS NOT NULL OR t_ex IS NOT NULL)",
            "(f_ex IS NULL OR t_ex IS NULL OR f_fam <> t_fam)",
        ]
    # 占位符顺序按 SQL 文本：tl(conds) → unl(noise) → agg(noise) → stable(LIMIT)
    params = params + [list(_NOISE_SYMBOLS)]
    noise_filter = ""
    if exclude_stable:
        noise_filter = (
            "AND asset_id NOT IN (SELECT asset_id FROM core.asset "
            f"WHERE asset_type = '{_STABLE_ASSET_TYPE}')"
            " AND asset_id NOT IN (SELECT asset_id FROM core.asset"
            " WHERE UPPER(canonical_symbol) = ANY(%s))"
        )
        params = params + [list(_NOISE_SYMBOLS)]
    params = params + [5]

    cur.execute(f"""
        {_exch_cte()},
        tl AS (
            SELECT src.asset_id, src.chain, src.value, src.value_usd,
                   src.from_address, src.to_address, src.tx_hash
            FROM biz.onchain_transfer_log src
            WHERE {' AND '.join(conds)}
        ),
        j AS (
            SELECT tl.*,
                   f.exchange_name AS f_ex, t.exchange_name AS t_ex,
                   {_FAMILY_SQL.format(col='f.exchange_name')} AS f_fam,
                   {_FAMILY_SQL.format(col='t.exchange_name')} AS t_fam
            FROM tl
            LEFT JOIN exch f ON f.address = tl.from_address AND f.chain = tl.chain
            LEFT JOIN exch t ON t.address = tl.to_address   AND t.chain = tl.chain
        ),
        clean AS (SELECT * FROM j WHERE {' AND '.join(clean_conds)}),
        flagged AS (SELECT clean.*, {in_flag} AS is_in, {out_flag} AS is_out FROM clean),
        unl AS (
            SELECT j.asset_id, j.tx_hash, j.value_usd
            FROM j
            JOIN core.asset a ON a.asset_id = j.asset_id
            WHERE j.f_ex IS NULL AND j.t_ex IS NULL
              AND a.asset_type <> '{_STABLE_ASSET_TYPE}'
              AND UPPER(a.canonical_symbol) <> ALL(%s)
        ),
        unl_one AS (
            SELECT tx_hash, asset_id, MAX(value_usd) AS value_usd
            FROM unl GROUP BY tx_hash, asset_id
        ),
        agg AS (
            SELECT asset_id,
                   COALESCE(SUM(value_usd) FILTER (WHERE is_in), 0)  AS inflow_usd,
                   COALESCE(SUM(value)     FILTER (WHERE is_in), 0)  AS inflow_qty,
                   COALESCE(SUM(value_usd) FILTER (WHERE is_out), 0) AS outflow_usd,
                   COALESCE(SUM(value)     FILTER (WHERE is_out), 0) AS outflow_qty,
                   COUNT(*) FILTER (WHERE is_in OR is_out)          AS cnt
            FROM flagged
            WHERE asset_id IS NOT NULL {noise_filter}
            GROUP BY asset_id
            HAVING COUNT(*) FILTER (WHERE is_in OR is_out) > 0
        ),
        stable_agg AS (
            SELECT a.asset_id, a.canonical_symbol,
                   COALESCE(SUM(flagged.value_usd) FILTER (WHERE is_in), 0)  AS inflow_usd,
                   COALESCE(SUM(flagged.value_usd) FILTER (WHERE is_out), 0) AS outflow_usd,
                   COUNT(*) FILTER (WHERE is_in OR is_out)                   AS cnt
            FROM flagged
            JOIN core.asset a ON a.asset_id = flagged.asset_id
            WHERE a.asset_type = '{_STABLE_ASSET_TYPE}'
            GROUP BY a.asset_id, a.canonical_symbol
            HAVING COUNT(*) FILTER (WHERE is_in OR is_out) > 0
            ORDER BY (COALESCE(SUM(flagged.value_usd) FILTER (WHERE is_in), 0)
                      - COALESCE(SUM(flagged.value_usd) FILTER (WHERE is_out), 0)) DESC
            LIMIT %s
        )
        SELECT
          (SELECT COALESCE(jsonb_agg(to_jsonb(x)), '[]'::jsonb) FROM agg x) AS agg_rows,
          (SELECT to_jsonb(y) FROM (
              SELECT COUNT(*) AS cnt, COALESCE(SUM(value_usd), 0) AS usd FROM unl_one
           ) y) AS unl,
          (SELECT COALESCE(jsonb_agg(to_jsonb(z)), '[]'::jsonb) FROM stable_agg z) AS stable_rows,
          (SELECT COALESCE(SUM(w.inflow_usd + w.outflow_usd), 0) FROM agg w) AS labeled_usd
    """, params)
    r = cur.fetchone()
    rows = r["agg_rows"] or []
    unl = r["unl"] or {}
    stable_rows = r["stable_rows"] or []
    labeled_usd = float(r["labeled_usd"] or 0)
    stable_summary = None
    if stable_rows:
        net_total = 0.0
        per = []
        for s in stable_rows:
            inf = float(s["inflow_usd"] or 0)
            outf = float(s["outflow_usd"] or 0)
            net_total += inf - outf
            per.append({
                "symbol": s["canonical_symbol"],
                "inflow_usd": inf, "outflow_usd": outf, "net_usd": inf - outf,
                "count": int(s["cnt"] or 0),
            })
        stable_summary = {"net_inflow_usd": net_total, "per": per}
    return rows, {"count": int(unl.get("cnt") or 0),
                  "value_usd": float(unl.get("usd") or 0)}, stable_summary, labeled_usd


def _coverage_stats(labeled_usd: float, unlabeled: dict, ranked: list[dict]) -> dict:
    """P0-4 可信覆盖率口径：已打标金额占比 + 不可信判定。

    不可信判据（任一成立）：
      - 已打标金额占比 < 50%；
      - 未打标漏报金额 > 榜单全部净流绝对值之和（漏报大于榜单本身）。
    """
    unl_usd = float((unlabeled or {}).get("value_usd") or 0)
    unl_cnt = int((unlabeled or {}).get("count") or 0)
    total_usd = float(labeled_usd or 0) + unl_usd
    coverage_pct = round(100.0 * float(labeled_usd or 0) / total_usd, 2) if total_usd > 0 else None
    ranking_abs_usd = sum(abs(float(r.get("netflow_usd") or 0)) for r in (ranked or []))
    reasons = []
    if coverage_pct is not None and coverage_pct < 50.0:
        reasons.append(f"已打标金额占比仅 {coverage_pct:.1f}%")
    if unl_usd > ranking_abs_usd:
        reasons.append(f"未打标漏报 {unl_usd / 1e6:.2f}M > 榜单净流合计 {ranking_abs_usd / 1e6:.2f}M")
    return {
        "labeled_usd": float(labeled_usd or 0),
        "unlabeled_usd": unl_usd,
        "unlabeled_count": unl_cnt,
        "total_usd": total_usd,
        "coverage_pct": coverage_pct,
        "ranking_abs_usd": ranking_abs_usd,
        "untrustworthy": bool(reasons),
        "reasons": reasons,
    }


def _fetch_catalyst_direction(cur, asset_id: int, days: int = 7,
                              limit: int = 500) -> dict:
    """近 N 天催化剂方向构成 + 全部条目（共振上下文完整展示用）。

    旧字段 days/dirs/latest 保留兼容；新增 items 按发布时间倒序列出该资产窗口内
    所有有方向判定的催化剂（含标题 / 时间 / 方向 / 原文链接），不再只给 1 条。
    同一 catalyst_id 可能在 catalyst_impact 有多行（多模型/多次判定），用
    DISTINCT ON 去重，避免页面重复刷屏；排序在子查询外按发布时间重排。
    剔除 title 为 NULL/空/字面量 'null' 的脏记录（见 _CATALYST_TITLE_OK），
    否则「利好/利空」计数会被无标题帖的方向判定污染、卡片标题会显示成 "null"。
    """
    # days <= 0 = 全历史：两条查询都不加发布时间下限
    time_cond = "" if days <= 0 else "AND ac.published_at > NOW() - make_interval(days => %s)"
    base_params = [asset_id] + ([] if days <= 0 else [days])
    cur.execute(f"""
        SELECT ci.impact_direction AS d, COUNT(*) AS cnt
        FROM biz.catalyst_impact ci
        JOIN biz.asset_catalyst ac ON ac.catalyst_id = ci.catalyst_id
        WHERE ci.asset_id = %s
          {time_cond}
          AND {_CATALYST_TITLE_OK}
        GROUP BY 1
    """, base_params)
    dirs = {"bullish": 0, "bearish": 0, "neutral": 0}
    for r in cur.fetchall():
        d = (r["d"] or "neutral").lower()
        if d in dirs:
            dirs[d] = int(r["cnt"] or 0)
    cur.execute(f"""
        SELECT catalyst_id, title, published_at, direction, source_url, body_text
        FROM (
            SELECT DISTINCT ON (ac.catalyst_id)
                   ac.catalyst_id, ac.title, ac.published_at,
                   ci.impact_direction AS direction, ac.source_url, ac.body_text
            FROM biz.catalyst_impact ci
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = ci.catalyst_id
            WHERE ci.asset_id = %s
              {time_cond}
              AND {_CATALYST_TITLE_OK}
            ORDER BY ac.catalyst_id, ac.published_at DESC NULLS LAST
        ) x
        ORDER BY published_at DESC NULLS LAST, catalyst_id DESC
        LIMIT %s
    """, base_params + [limit])
    items = [{
        "catalyst_id": r["catalyst_id"],
        "title": r["title"],
        "published_at": (r["published_at"].isoformat()
                         if r["published_at"] else None),
        "direction": ((r["direction"] or "neutral").lower()
                      if (r["direction"] or "neutral").lower() in dirs else "neutral"),
        "source_url": r["source_url"],
        # 标题可能被上游采集截断（截图中的 "U..."），正文保留在库里供展开查看
        "body_text": r["body_text"],
    } for r in cur.fetchall()]
    latest = items[0] if items else None
    return {
        "days": days,
        "dirs": dirs,
        "latest": {
            "title": latest["title"],
            "published_at": latest["published_at"],
        } if latest else None,
        "items": items,
    }


def _fetch_latest_market(cur, ids: list[int]) -> dict[int, dict]:
    """批量取最近一天行情（change_24h / market_cap / volume_24h）。

    必须走 biz.v_asset_market_daily_primary：同资产同日最多 3 个数据源行
    （fix_050，价格差可达百倍），直读基表会行膨胀并让标准化分母抖动。
    """
    if not ids:
        return {}
    cur.execute("""
        SELECT DISTINCT ON (asset_id)
               asset_id, change_24h, market_cap, volume_24h, market_date
        FROM biz.v_asset_market_daily_primary
        WHERE asset_id = ANY(%s) AND market_date <= CURRENT_DATE
        ORDER BY asset_id, market_date DESC
    """, (list(ids),))
    return {a["asset_id"]: a for a in cur.fetchall()}


def _attach_market(rows: list[dict], mkt: dict[int, dict]) -> None:
    """把行情与标准化冲击指标挂到榜单行上（mcap_ratio / vol_ratio）。"""
    for x in rows:
        m = mkt.get(x["asset_id"]) or {}
        market_cap = float(m["market_cap"]) if m.get("market_cap") is not None else None
        volume = float(m["volume_24h"]) if m.get("volume_24h") is not None else None
        x["change_24h"] = (float(m["change_24h"])
                           if m.get("change_24h") is not None else None)
        x["market_cap"] = market_cap
        x["volume_24h"] = volume
        x["mcap_ratio"] = (x["value_usd"] / market_cap
                           if market_cap and market_cap > 0 else None)
        x["vol_ratio"] = (x["value_usd"] / volume
                          if volume and volume > 0 else None)
        # 低流动性：成交额过小或占额比率过大，vol_ratio 参考性差
        x["low_liq"] = bool(
            (volume is not None and volume < LOW_LIQ_VOLUME_USD)
            or (x["vol_ratio"] is not None and abs(x["vol_ratio"]) > LOW_LIQ_VOL_RATIO)
        )
        # 行情数据缺失（市值或 24h 成交额为空）：与 low_liq 区分，避免在排序里「隐身」
        x["no_market_data"] = market_cap is None or volume is None


def _fetch_address_roles(cur, addrs: list[str]) -> dict[tuple[str, str], dict]:
    """批量查非交易所地址角色标签，返回 {(address, chain): {type,label,name}}。"""
    uniq = sorted({a for a in addrs if a})
    if not uniq:
        return {}
    cur.execute("""
        SELECT address, chain, label_type, label_name, display_name
        FROM biz.onchain_address_label
        WHERE address = ANY(%s)
          AND label_type <> 'exchange'
          AND confidence IN ('high', 'medium')
    """, (uniq,))
    best = {}
    for r in cur.fetchall():
        t = r["label_type"]
        if t not in _ROLE_LABELS:
            continue
        key = (r["address"], (r["chain"] or "").lower())
        pri = _ROLE_ORDER.get(t, 99)
        prev = best.get(key)
        if prev is None or pri < prev[0]:
            best[key] = (pri, {
                "type": t,
                "label": _ROLE_LABELS[t],
                "name": r["display_name"] or r["label_name"] or _ROLE_LABELS[t],
            })
    return {k: v[1] for k, v in best.items()}


@onchain_alert_bp.route("/onchain-alert")
def onchain_alert_page():
    return render_template("onchain_alert.html", active="onchain")


@onchain_alert_bp.route("/api/onchain-alert/ranking")
@_cached_response
def onchain_alert_ranking():
    """代币级净流榜单：支持按金额 / 占市值 / 占 24h 成交额排序。"""
    try:
        t_start = _time.monotonic()
        hours, view, chain, exchange, limit, exclude_stable = _parse_common_args()
        sort = (request.args.get("sort") or "amount").strip().lower()
        if sort not in RANK_SORTS:
            sort = "amount"
        min_mcap = _parse_positive_float(request.args.get("min_mcap"))
        min_vol = _parse_positive_float(request.args.get("min_vol"))
        sink_low_liq = request.args.get("sink_low_liq", "0") not in ("0", "false", "False", "")
        exclude_no_mkt = request.args.get("exclude_no_mkt", "0") not in ("0", "false", "False", "")

        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("SET TIME ZONE 'UTC'")
                # 单次全窗扫描产出三份数据（原 3 次 CTE 三连扫把 Web 池占满）
                rows, unlabeled, stable_summary, labeled_usd = _fetch_ranking_bundle(
                    cur, hours, chain, exchange, exclude_stable=exclude_stable)

                # 按视图派生指标并排序
                ranked = []
                for r in rows:
                    inflow_usd = float(r["inflow_usd"] or 0)
                    outflow_usd = float(r["outflow_usd"] or 0)
                    inflow_qty = float(r["inflow_qty"] or 0)
                    outflow_qty = float(r["outflow_qty"] or 0)
                    metric_usd, metric_qty = _view_metric(
                        view, inflow_usd, outflow_usd, inflow_qty, outflow_qty)
                    ranked.append({
                        "asset_id": r["asset_id"],
                        "inflow_usd": inflow_usd,
                        "outflow_usd": outflow_usd,
                        "netflow_usd": inflow_usd - outflow_usd,
                        "value_usd": metric_usd,
                        "quantity": metric_qty,
                        "count": int(r["cnt"] or 0),
                    })
                ranked = [x for x in ranked if x["value_usd"] != 0]

                # 默认按金额且无门槛过滤：先截断再补行情，避免为全量候选多查一次行情；
                # 按标准化指标排序 / 有市值或成交额门槛 / 低流动沉底：必须先给全部候选
                # 补行情分母，才能跨币种公平比较与过滤。
                has_mkt_filter = min_mcap is not None or min_vol is not None
                fast_path = (sort == "amount" and not has_mkt_filter
                             and not sink_low_liq and not exclude_no_mkt)
                candidate_cnt = len(ranked)
                mkt = {}
                if fast_path:
                    # 先按金额排序截断再补行情（性能路径）；无市值代币沉底由下方统一重排
                    ranked.sort(key=lambda x: x["value_usd"], reverse=True)
                    ranked = ranked[:max(limit * 3, 60)]
                    mkt = _fetch_latest_market(cur, [x["asset_id"] for x in ranked])
                    _attach_market(ranked, mkt)
                    # P1-9：TMX 等无市值资产不得凭绝对金额排到榜首，沉底展示
                    ranked.sort(key=lambda x: (not x["no_market_data"], x["value_usd"]),
                                reverse=True)
                    ranked = ranked[:limit]
                else:
                    mkt = _fetch_latest_market(cur, [x["asset_id"] for x in ranked])
                    _attach_market(ranked, mkt)
                    if min_mcap is not None:
                        ranked = [x for x in ranked
                                  if x["market_cap"] is not None
                                  and x["market_cap"] >= min_mcap]
                    if min_vol is not None:
                        ranked = [x for x in ranked
                                  if x["volume_24h"] is not None
                                  and x["volume_24h"] >= min_vol]
                    if exclude_no_mkt:
                        ranked = [x for x in ranked if not x["no_market_data"]]
                    rkey = {"mcap": "mcap_ratio", "vol": "vol_ratio"}.get(sort)
                    if rkey is None:
                        ranked.sort(
                            key=lambda x: (not x["no_market_data"],
                                           not (sink_low_liq and x["low_liq"]),
                                           x["value_usd"]),
                            reverse=True)
                    else:
                        # 缺分母（无市值/无成交额）的排最后；低流动沉底时排在更后
                        ranked.sort(
                            key=lambda x: (not x["no_market_data"],
                                           not (sink_low_liq and x["low_liq"]),
                                           x[rkey] is not None, x[rkey] or 0.0,
                                           x["value_usd"]),
                            reverse=True)
                    ranked = ranked[:limit]
                elapsed = _time.monotonic() - t_start
                logger.info(
                    "onchain ranking sort=%s hours=%s path=%s candidates=%d result=%d elapsed=%.2fs",
                    sort, hours, "fast" if fast_path else "full",
                    candidate_cnt, len(ranked), elapsed)

                # 补 symbol / name
                ids = [x["asset_id"] for x in ranked]
                meta = {}
                if ids:
                    # P2R-R3：与每日变化榜/决策闸门同源 ASSET_CLASS_SQL，禁止代币化股票以加密面貌混排
                    from catalyst.asset_class import ASSET_CLASS_SQL
                    cur.execute(
                        f"SELECT asset_id, canonical_symbol, canonical_name, {ASSET_CLASS_SQL} AS asset_class"
                        " FROM core.asset a WHERE asset_id = ANY(%s)", (ids,))
                    for a in cur.fetchall():
                        meta[a["asset_id"]] = a
                # 盘面信号共振（跟随所选时间窗，high/medium；每符号仍只取最新一条）
                sig_map = _fetch_scan_signals(cur, ids, hours=hours)
                for i, x in enumerate(ranked, 1):
                    a = meta.get(x["asset_id"]) or {}
                    x["rank"] = i
                    x["symbol"] = a.get("canonical_symbol") or f"#{x['asset_id']}"
                    x["name"] = a.get("canonical_name") or ""
                    x["asset_class"] = a.get("asset_class") or "crypto_native"
                    x["signals"] = sig_map.get(x["asset_id"], [])

        return jsonify({
            "ok": True,
            "view": view,
            "view_label": VIEW_LABELS[view],
            "hours": hours,
            "sort": sort,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "filters": {"chain": chain, "exchange": exchange, "limit": limit,
                        "exclude_stable": exclude_stable, "sort": sort,
                        "min_mcap": min_mcap, "min_vol": min_vol,
                        "sink_low_liq": sink_low_liq,
                        "exclude_no_mkt": exclude_no_mkt},
            "total_count": len(ranked),
            "unlabeled": unlabeled,
            "coverage": _coverage_stats(labeled_usd, unlabeled, ranked),
            "stable_summary": stable_summary,
            "ranking": ranked,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _fetch_price_series(cur, asset_id: int, chart: list[dict], span: int) -> tuple[list[float | None], str]:
    """为图表时间桶补一条 as-of 价格序列（与 chart 等长，缺价处为 None）。

    数据源优先级：
      1) src_cmc.cmc_asset_quote_snapshot（约 8h 一次，走 (cmc_id, quote_time) 主键）
         asset_id → cmc_id 经 core.asset_source_map(source_code='cmc', is_primary)。
      2) biz.asset_market_daily 日线价兜底（覆盖更全但只有日粒度）。

    as-of 语义：每个桶取其起点时刻「之前最近一条」快照价；更早无价时取之后最近一条
    （保证长窗头部也有线）。这样价格曲线与资金柱在图上是同一时间轴，便于对照。
    注意：价格线只是图上对照的兜底数据源，不参与榜单标准化指标（mcap_ratio /
    vol_ratio）计算，后者只走 biz.v_asset_market_daily_primary。
    返回 (prices, source_label)；source_label 供前端图例标注数据粒度。
    """
    if not chart:
        return [], "none"

    bucket_times = [datetime.fromisoformat(b["bucket"].replace("Z", "+00:00")) for b in chart]
    t_lo = bucket_times[0] - timedelta(days=2)   # 多取 2 天，供头部桶 as-of 回看
    t_hi = bucket_times[-1] + timedelta(seconds=span)

    points: list[tuple[datetime, float]] = []
    source = "none"

    # ① CMC 快照（细粒度优先）
    cur.execute("""
        SELECT q.quote_time AS t, q.price_usd AS p
        FROM src_cmc.cmc_asset_quote_snapshot q
        JOIN core.asset_source_map m
          ON m.source_code = 'cmc' AND m.is_primary
         AND m.source_asset_key = q.cmc_id::text
        WHERE m.asset_id = %s
          AND q.quote_time BETWEEN %s AND %s
          AND q.price_usd IS NOT NULL AND q.price_usd > 0
          AND COALESCE(q.is_anomaly, FALSE) = FALSE
        ORDER BY q.quote_time
    """, (asset_id, t_lo, t_hi))
    rows = cur.fetchall()
    if rows:
        points = [(r["t"], float(r["p"])) for r in rows]
        source = "cmc_quote"

    # ② 日线兜底（快照缺失或过稀，< 桶数 1/3 时用日线覆盖更稳）
    if len(points) < max(2, len(chart) // 3):
        cur.execute("""
            SELECT market_date AS d, price_usd AS p
            FROM biz.asset_market_daily
            WHERE asset_id = %s AND market_date BETWEEN %s AND %s
              AND price_usd IS NOT NULL AND price_usd > 0
              AND COALESCE(is_anomaly, FALSE) = FALSE
            ORDER BY market_date
        """, (asset_id, t_lo.date(), t_hi.date()))
        daily = []
        for r in cur.fetchall():
            d = datetime(r["d"].year, r["d"].month, r["d"].day, tzinfo=timezone.utc)
            daily.append((d, float(r["p"])))
        # 日线与快照合并：同日以快照为准，日线只补空缺时间点
        if len(daily) > len(points):
            points, source = daily, "market_daily"

    if not points:
        return [None] * len(chart), "none"

    import bisect
    ts = [p[0] for p in points]
    prices: list[float | None] = []
    for bt in bucket_times:
        i = bisect.bisect_right(ts, bt) - 1   # 最近一条 <= 桶起点
        if i < 0:
            i = 0                              # 头部无更早价：取之后最近一条
        prices.append(round(points[i][1], 8))
    return prices, source


@onchain_alert_bp.route("/api/onchain-alert/token")
@_cached_response
def onchain_alert_token():
    """选中代币：流入流出统计序列（发散柱图）+ 转账流水明细 + 共振上下文。"""
    try:
        hours, view, chain, exchange, limit, _ = _parse_common_args()
        try:
            asset_id = int(request.args.get("asset_id", 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "asset_id 参数无效"}), 400
        if asset_id <= 0:
            return jsonify({"ok": False, "error": "asset_id 必填"}), 400

        span = _bucket_span(hours)   # 基准粒度；全历史会在下面按实际数据跨度放大
        total_sec, first_ts = 0, None

        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("SET TIME ZONE 'UTC'")
                cte, params = _base_cte(hours, chain, exchange, asset_id=asset_id)

                # 全历史：按最早一笔数据跨度自适应桶宽，最多 60 根柱（否则几年数据会画出上万根）
                if hours == 0:
                    cur.execute(f"{cte} SELECT MIN(block_timestamp) AS first_ts FROM flagged", params)
                    first_ts = (cur.fetchone() or {}).get("first_ts")
                    if first_ts is not None:
                        now_epoch = int(datetime.now(timezone.utc).timestamp())
                        total_sec = max(0, now_epoch - int(first_ts.timestamp()))
                        target_sec = total_sec // 60 + 1        # 目标 ≤60 根柱
                        span = max(86400, ((target_sec + 86399) // 86400) * 86400)

                # ── 统计序列（chart）──
                cur.execute(f"""
                    {cte}
                    SELECT to_timestamp(
                               floor(extract(epoch FROM block_timestamp)::double precision / %s) * %s
                           ) AS bucket,
                           COALESCE(SUM(value_usd) FILTER (WHERE is_in), 0)  AS inflow_usd,
                           COALESCE(SUM(value_usd) FILTER (WHERE is_out), 0) AS outflow_usd
                    FROM flagged
                    GROUP BY 1
                    ORDER BY 1
                """, params + [span, span])
                raw = {r["bucket"]: r for r in cur.fetchall()}

                # ── 零填充（UTC 对齐，保证柱图连续）──
                now_epoch = int(datetime.now(timezone.utc).timestamp())
                cur_bucket = now_epoch - now_epoch % span          # 当前（进行中）桶的起点
                if hours > 0:
                    n_buckets = (hours * 3600) // span             # 固定窗 12~30 根柱
                else:
                    n_buckets = max(1, min(60, total_sec // span + 1)) if first_ts else 1
                start_epoch = cur_bucket - (n_buckets - 1) * span

                chart = []
                for i in range(n_buckets):
                    b = datetime.fromtimestamp(start_epoch + i * span, tz=timezone.utc)
                    rec = raw.get(b)
                    chart.append({
                        "bucket": b.isoformat().replace("+00:00", "Z"),
                        "inflow_usd": float(rec["inflow_usd"]) if rec else 0.0,
                        "outflow_usd": float(rec["outflow_usd"]) if rec else 0.0,
                    })

                # ── 价格曲线（as-of 对齐到同一时间轴，供图上对照）──
                prices, price_source = _fetch_price_series(cur, asset_id, chart, span)
                for i, p in enumerate(prices):
                    chart[i]["price_usd"] = p

                # ── 流水明细（history）──
                cur.execute(f"""
                    {cte}
                    SELECT block_timestamp, chain, tx_hash,
                           from_address, to_address, value, value_usd,
                           f_ex, t_ex, is_in, is_out,
                           from_label_names, to_label_names
                    FROM flagged
                    WHERE (is_in OR is_out)
                    ORDER BY block_timestamp DESC
                    LIMIT %s
                """, params + [limit])
                hist_rows = cur.fetchall()

                # ── 滚动聚合（4h/12h/24h）：净流入、最大单笔、脉冲计数 ──
                # 与图表同口径（同 _base_cte 清洗规则、不受所选时间窗限制），用于区分
                # 一次性大单脉冲与持续资金流入；同时算出剔除噪音后的净流。
                raw_pulse_mode = (request.args.get("pulse_mode") or DEFAULT_PULSE_MODE).strip().lower()
                if raw_pulse_mode not in PULSE_MODES:
                    raw_pulse_mode = DEFAULT_PULSE_MODE
                pulse_mode = raw_pulse_mode
                pulse_threshold = ROLLING_PULSE_USD
                pulse_fallback = False
                if pulse_mode == "mcap":
                    mk = _fetch_latest_market(cur, [asset_id]).get(asset_id) or {}
                    mcap_val = (float(mk["market_cap"])
                                if mk.get("market_cap") is not None else None)
                    if mcap_val and mcap_val > 0:
                        pulse_threshold = mcap_val * ROLLING_PULSE_MCAP_RATIO
                    else:
                        pulse_mode = "fixed"      # 缺市值回退固定阈值，响应里显式标记
                        pulse_fallback = True

                roll_cte, roll_params = _base_cte(24, chain, exchange, asset_id=asset_id)
                win_cols, pulse_params = [], []
                for w in ROLLING_WINDOWS:
                    cond = f"block_timestamp >= NOW() - INTERVAL '{w} hours'"
                    win_cols.append(f"""
                        COALESCE(SUM(value_usd) FILTER (WHERE is_in AND {cond}), 0) AS inflow_{w},
                        COALESCE(SUM(value_usd) FILTER (WHERE is_out AND {cond}), 0) AS outflow_{w},
                        COUNT(*) FILTER (WHERE (is_in OR is_out) AND {cond}) AS cnt_{w},
                        MAX(value_usd) FILTER (WHERE (is_in OR is_out) AND {cond}) AS max_{w},
                        COUNT(*) FILTER (WHERE (is_in OR is_out) AND {cond}
                                          AND value_usd >= %s) AS pulse_{w},
                        COALESCE(SUM(value_usd) FILTER (
                            WHERE is_in AND NOT is_noise AND {cond}), 0) AS clean_inflow_{w},
                        COALESCE(SUM(value_usd) FILTER (
                            WHERE is_out AND NOT is_noise AND {cond}), 0) AS clean_outflow_{w},
                        COUNT(*) FILTER (
                            WHERE (is_in OR is_out) AND NOT is_noise AND {cond}) AS clean_cnt_{w},
                        MAX(value_usd) FILTER (
                            WHERE (is_in OR is_out) AND NOT is_noise AND {cond}) AS clean_max_{w},
                        COUNT(*) FILTER (WHERE (is_in OR is_out) AND NOT is_noise AND {cond}
                                          AND value_usd >= %s) AS clean_pulse_{w}
                    """)
                    pulse_params.extend([pulse_threshold, pulse_threshold])
                # 噪音判定与流水明细同口径：角色标签（做市商/MEV/中继/跨桥，high/medium）
                # 优先，其次交易所跨家族互转（is_in AND is_out = 内部调拨）。
                noise_sql = f"""
                    SELECT fl.*,
                           (
                               (fl.is_in AND fl.is_out)
                               OR (fl.f_ex IS NULL AND EXISTS (
                                   SELECT 1 FROM biz.onchain_address_label l
                                   WHERE l.address = fl.from_address
                                     AND lower(coalesce(l.chain, '')) = lower(coalesce(fl.chain, ''))
                                     AND l.label_type IN {_NOISE_ROLE_LABEL_SQL}
                                     AND l.confidence IN ('high', 'medium')))
                               OR (fl.t_ex IS NULL AND EXISTS (
                                   SELECT 1 FROM biz.onchain_address_label l
                                   WHERE l.address = fl.to_address
                                     AND lower(coalesce(l.chain, '')) = lower(coalesce(fl.chain, ''))
                                     AND l.label_type IN {_NOISE_ROLE_LABEL_SQL}
                                     AND l.confidence IN ('high', 'medium')))
                           ) AS is_noise
                    FROM flagged fl
                """
                cur.execute(
                    f"{roll_cte} SELECT {', '.join(win_cols)} FROM ({noise_sql}) f",
                    roll_params + pulse_params)
                roll_row = cur.fetchone() or {}

                # ── 地址角色标签（做市商/跨桥/MEV/DEX 等，只读 onchain_address_label）──
                role_keys = []
                for r in hist_rows:
                    if r["f_ex"] is None and r["from_address"]:
                        role_keys.append(r["from_address"])
                    if r["t_ex"] is None and r["to_address"]:
                        role_keys.append(r["to_address"])
                roles = _fetch_address_roles(cur, role_keys)

                # ── 代币基础信息 ──
                from catalyst.asset_class import ASSET_CLASS_SQL
                cur.execute(
                    f"SELECT canonical_symbol, canonical_name, {ASSET_CLASS_SQL} AS asset_class"
                    " FROM core.asset a WHERE asset_id = %s",
                    (asset_id,))
                a = cur.fetchone() or {}
                symbol = a.get("canonical_symbol") or f"#{asset_id}"
                name = a.get("canonical_name") or ""
                asset_class = a.get("asset_class") or "crypto_native"

                # ── 共振上下文：盘面信号 + 事件预置（解锁/链上大额）+ 催化剂方向 ──
                # 信号/催化剂跟随所选时间窗；短窗不足 1 天时催化剂至少看 1 天
                catalyst_days = 0 if hours == 0 else max(1, (hours + 23) // 24)
                signals = _fetch_scan_signals(cur, [asset_id], hours=hours).get(asset_id, [])
                events = _fetch_event_watchlist(cur, symbol)
                catalysts = _fetch_catalyst_direction(cur, asset_id, days=catalyst_days)

        history = []
        for r in hist_rows:
            direction = "inflow" if (r["is_in"] and not r["is_out"]) else (
                "outflow" if (r["is_out"] and not r["is_in"]) else "internal")
            value_usd = float(r["value_usd"]) if r["value_usd"] is not None else 0.0
            chain_key = (r["chain"] or "").lower()
            f_role = (None if r["f_ex"] is not None
                      else roles.get((r["from_address"], chain_key)))
            t_role = (None if r["t_ex"] is not None
                      else roles.get((r["to_address"], chain_key)))
            noise_types = [_NOISE_ROLE_MAP[x["type"]]
                           for x in (f_role, t_role)
                           if x and x["type"] in _NOISE_ROLE_MAP]
            if noise_types:
                noise_type = noise_types[0]
            elif direction == "internal":
                noise_type = "internal_transfer"   # 交易所跨家族互转=内部调拨
            else:
                noise_type = None
            history.append({
                "ts": r["block_timestamp"].isoformat(),
                "symbol": symbol,
                "asset_class": asset_class,
                "from": _pick_label(r["f_ex"], r["from_label_names"], r["from_address"]),
                "to": _pick_label(r["t_ex"], r["to_label_names"], r["to_address"]),
                "from_is_exchange": r["f_ex"] is not None,
                "to_is_exchange": r["t_ex"] is not None,
                "from_role": f_role,
                "to_role": t_role,
                "is_noise": noise_type is not None,
                "noise_type": noise_type,
                "noise_label": _NOISE_TYPE_LABELS.get(noise_type) if noise_type else None,
                "quantity": float(r["value"]) if r["value"] is not None else 0.0,
                "value_usd": value_usd,
                "is_large": value_usd >= LARGE_TRANSFER_USD,
                "direction": direction,
                "chain_disp": _chain_disp(r["chain"]),
                "tx_hash": r["tx_hash"],
                "explorer_url": _explorer_url(r["chain"], r["tx_hash"]),
            })

        rolling = []
        for w in ROLLING_WINDOWS:
            in_w = float(roll_row.get(f"inflow_{w}") or 0)
            out_w = float(roll_row.get(f"outflow_{w}") or 0)
            net_w = in_w - out_w
            max_w = roll_row.get(f"max_{w}")
            cnt_w = int(roll_row.get(f"cnt_{w}") or 0)
            c_in = float(roll_row.get(f"clean_inflow_{w}") or 0)
            c_out = float(roll_row.get(f"clean_outflow_{w}") or 0)
            c_net = c_in - c_out
            c_max = roll_row.get(f"clean_max_{w}")
            c_cnt = int(roll_row.get(f"clean_cnt_{w}") or 0)
            rolling.append({
                "hours": w,
                "inflow_usd": in_w,
                "outflow_usd": out_w,
                "netflow_usd": net_w,
                "netflow_per_hour_usd": round(net_w / w, 2),
                "count": cnt_w,
                "max_transfer_usd": float(max_w) if max_w is not None else None,
                "pulse_count": int(roll_row.get(f"pulse_{w}") or 0),
                "clean_inflow_usd": c_in,
                "clean_outflow_usd": c_out,
                "clean_netflow_usd": c_net,
                "clean_netflow_per_hour_usd": round(c_net / w, 2),
                "clean_count": c_cnt,
                "clean_max_transfer_usd": float(c_max) if c_max is not None else None,
                "clean_pulse_count": int(roll_row.get(f"clean_pulse_{w}") or 0),
                "noise_count": cnt_w - c_cnt,
                "noise_ratio": round((cnt_w - c_cnt) / cnt_w, 4) if cnt_w else 0.0,
            })

        totals_in = sum(b["inflow_usd"] for b in chart)
        totals_out = sum(b["outflow_usd"] for b in chart)
        return jsonify({
            "ok": True,
            "asset_id": asset_id,
            "symbol": symbol,
            "name": name,
            "asset_class": asset_class,
            "view": view,
            "view_label": VIEW_LABELS[view],
            "hours": hours,
            "bucket_span_sec": span,
            "bucket_label": _bucket_label(span),
            "price_source": price_source,
            "totals": {
                "inflow_usd": totals_in,
                "outflow_usd": totals_out,
                "netflow_usd": totals_in - totals_out,
                "count": len(history),
            },
            "resonance": {
                "signals": signals,
                "events": events,
                "catalysts": catalysts,
            },
            "chart": chart,
            "history": history,
            "rolling": rolling,
            "rolling_pulse_usd": round(pulse_threshold, 2),
            "rolling_pulse_mode": pulse_mode,
            "rolling_pulse_mode_requested": raw_pulse_mode,
            "rolling_pulse_fallback": pulse_fallback,
            "rolling_pulse_fixed_usd": ROLLING_PULSE_USD,
            "rolling_pulse_mcap_ratio": ROLLING_PULSE_MCAP_RATIO,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@onchain_alert_bp.route("/api/onchain-alert/holders")
def onchain_alert_holders():
    """某币持仓大户趋势：最近 N 个快照的 top 持仓变化（地址级）。

    数据源 biz.onchain_holder_snapshot（每日调度采集，见 scheduler.py 的
    chain_holder_snapshot_* 任务）：每 (asset_id, chain, snapshot_date) 一条，
    top_holders_json 为 [{rank, address, label, amount, pct}] 地址级明细。

    相邻快照对比口径：
      - 新进 top10：最新快照有、上一个快照无（首次进入榜单）
      - 增持/减持：最新 vs 上一个快照的 pct 差
    取链规则：不传 chain 时自动选「快照最新」的链（同一资产多链分别快照）。
    """
    try:
        try:
            asset_id = int(request.args.get("asset_id", 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "asset_id 参数无效"}), 400
        if asset_id <= 0:
            return jsonify({"ok": False, "error": "asset_id 必填"}), 400
        chain = (request.args.get("chain") or "").strip() or None
        try:
            days = int(request.args.get("days", 14))
        except (TypeError, ValueError):
            days = 14
        days = min(60, max(3, days))
        top_n = 10

        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 资产基础信息
                from catalyst.asset_class import ASSET_CLASS_SQL
                cur.execute(
                    f"SELECT canonical_symbol, canonical_name, {ASSET_CLASS_SQL} AS asset_class"
                    " FROM core.asset a WHERE asset_id = %s",
                    (asset_id,))
                a = cur.fetchone() or {}
                symbol = a.get("canonical_symbol") or f"#{asset_id}"
                name = a.get("canonical_name") or ""
                asset_class = a.get("asset_class") or "crypto_native"

                # 未指定链 → 取快照最新的一条链（同资产多链分别快照）
                if not chain:
                    cur.execute("""
                        SELECT chain FROM biz.onchain_holder_snapshot
                        WHERE asset_id = %s
                        ORDER BY snapshot_date DESC, fetched_at DESC LIMIT 1
                    """, (asset_id,))
                    r = cur.fetchone()
                    if not r:
                        return jsonify({
                            "ok": True, "asset_id": asset_id, "symbol": symbol,
                            "name": name, "asset_class": asset_class, "chain": None, "snapshots": [], "top": [],
                        })
                    chain = r["chain"]

                # 最近 N 个快照（快照非每日连续，按日期倒序取 N 条）
                cur.execute("""
                    SELECT snapshot_date, total_holders, top10_concentration,
                           whale_balance_change_7d_pct, whale_balance_change_30d_pct,
                           top_holders_json
                    FROM biz.onchain_holder_snapshot
                    WHERE asset_id = %s AND chain = %s
                    ORDER BY snapshot_date DESC
                    LIMIT %s
                """, (asset_id, chain, days))
                snaps = cur.fetchall()
                if not snaps:
                    return jsonify({
                        "ok": True, "asset_id": asset_id, "symbol": symbol,
                        "name": name, "chain": chain, "snapshots": [], "top": [],
                    })
                snaps = list(reversed(snaps))  # 时间升序

                snapshots = []
                for s in snaps:
                    top = s["top_holders_json"] or []
                    snapshots.append({
                        "date": str(s["snapshot_date"]),
                        "total_holders": s["total_holders"],
                        "top10_concentration": (float(s["top10_concentration"])
                                                if s["top10_concentration"] is not None else None),
                        "whale_7d_pct": (float(s["whale_balance_change_7d_pct"])
                                         if s["whale_balance_change_7d_pct"] is not None else None),
                        "whale_30d_pct": (float(s["whale_balance_change_30d_pct"])
                                          if s["whale_balance_change_30d_pct"] is not None else None),
                        "top_n": len(top),
                    })

                # 相邻对比：最新 vs 上一个快照
                latest_top = snaps[-1]["top_holders_json"] or []
                prev_top_map = {}
                if len(snaps) >= 2:
                    for h in (snaps[-2]["top_holders_json"] or []):
                        prev_top_map[str(h.get("address") or "").lower()] = h

                top = []
                seen_addrs = set()
                for h in latest_top[:top_n]:
                    addr_raw = str(h.get("address") or "").strip()
                    addr_key = addr_raw.lower()
                    if not addr_key or addr_key in seen_addrs:
                        continue
                    seen_addrs.add(addr_key)
                    prev = prev_top_map.get(addr_key)
                    cur_pct = float(h.get("pct") or 0)
                    prev_pct = float(prev.get("pct") or 0) if prev else None
                    top.append({
                        "rank": int(h.get("rank") or 0),
                        "address": addr_raw,
                        "amount": str(h.get("amount") or ""),
                        "pct": cur_pct,
                        "delta_pct": round(cur_pct - prev_pct, 4) if prev_pct is not None else None,
                        "is_new": prev is None,          # 上一快照无此地址 = 新进 top
                    })

                # 批量补地址身份（exchange > market_maker > dex > 其它，按置信度取优）
                if top:
                    addrs = [t["address"].lower() for t in top]
                    cur.execute("""
                        SELECT address, label_type, label_name, confidence
                        FROM biz.onchain_address_label
                        WHERE address = ANY(%s)
                          AND label_type IN ('exchange', 'market_maker', 'dex', 'whale', 'mev_bot')
                          AND confidence IN ('high', 'medium')
                        ORDER BY CASE label_type
                            WHEN 'exchange' THEN 0 WHEN 'market_maker' THEN 1
                            WHEN 'dex' THEN 2 ELSE 3 END,
                            confidence DESC
                    """, (addrs,))
                    labels = {}
                    for r in cur.fetchall():
                        labels.setdefault(str(r["address"]).lower(), r)
                    for t in top:
                        lb = labels.get(t["address"].lower())
                        t["label"] = (lb["label_name"] if lb and lb["label_name"] else
                                      lb["label_type"] if lb else None)
                        t["label_type"] = lb["label_type"] if lb else None

        return jsonify({
            "ok": True,
            "asset_id": asset_id,
            "symbol": symbol,
            "name": name,
            "asset_class": asset_class,
            "chain": chain,
            "snapshots": snapshots,
            "top": top,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@onchain_alert_bp.route("/api/onchain-alert/meta")
def onchain_alert_meta():
    """下拉筛选用：可用链 + 交易所家族名（读侧 union 的投影）。"""
    try:
        with _get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT DISTINCT chain FROM (
                        SELECT chain FROM biz.onchain_exchange_wallet WHERE confidence='high'
                        UNION
                        SELECT chain FROM biz.onchain_address_label
                        WHERE label_type='exchange' AND confidence IN ('high','medium')
                    ) s ORDER BY 1
                """)
                chains = [r["chain"] for r in cur.fetchall()]
                # 返回家族名：与查询层的家族等值匹配保持一致
                # （下拉若是 "Binance 14"/"Binance: Hot Wallet 20" 这类子钱包名，匹配会对不上）
                cur.execute(f"""
                    SELECT DISTINCT {_FAMILY_SQL.format(col='exchange_name')} AS family
                    FROM (
                        SELECT exchange_name FROM biz.onchain_exchange_wallet WHERE confidence='high'
                        UNION
                        SELECT label_name AS exchange_name FROM biz.onchain_address_label
                        WHERE label_type='exchange' AND confidence IN ('high','medium')
                    ) s
                    WHERE exchange_name IS NOT NULL
                    ORDER BY 1
                """)
                raw_exchanges = [r["family"] for r in cur.fetchall() if r["family"]]
                # P1-9：去重大小写别名（ACE/Ace、ByBit/Bybit），剔除已关停交易所
                _DEFUNCT_EXCHANGES = {
                    "ftx", "ftx.us", "bittrex", "cryptopia", "liquid",
                    "huobi", "poloniex", "blockfolio",
                }
                _ex_map: dict[str, str] = {}
                for _name in raw_exchanges:
                    _k = str(_name).strip().casefold()
                    if not _k or _k in _DEFUNCT_EXCHANGES:
                        continue
                    _ex_map.setdefault(_k, str(_name).strip())
                exchanges = sorted(_ex_map.values(), key=str.casefold)
                freshness = _label_freshness(cur)
        return jsonify({
            "ok": True, "chains": chains, "exchanges": exchanges,
            "label_freshness": freshness,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500