#!/usr/bin/env python3
"""
盘面异动扫描守护进程（scan_daemon）。

将原先由 scheduler 每 5/15/30 分钟调度的多个扫描脚本合并为单进程常驻，
共享 DB 连接池、Binance API session 和币对列表，显著降低内存和启动开销。

包含任务（按调度周期）：
  - [5min]   scan_klines       — Binance USDT 永续 K 线增量（5m/15m/1h）
  - [5min]   scan_oi_cvd       — OI/CVD 5 分钟采样（错峰 +2min）
  - [5min]   scan_liquidation  — CoinGlass 爆仓滚动窗口快照（错峰 +4min）
  - [5min]   scan_alert        — 高置信信号告警（错峰 +3min）
  - [5min]   scan_squeeze      — 轧空 扫描/跟踪/判定（错峰 +7min，仅告警不下单）
  - [15min]  scan_main_pool    — 主池扫描 L0+L1+L2
  - [30min]  scan_accumulation — 蓄势池 ACC/BRK
  - [30min]  watchlist_monitor — 解锁/空头/大户监控
  - [30min]  expire_signals    — 信号生命周期巡检（active/confirmed → expired）
  - [30min]  confirm_signals   — 延续确认巡检（active → confirmed，越过 breakout_px）
  - [24h]    prune_scan_data   — 采集数据保留期清理（保留 30 天）

设计原则：
  - 单进程，多线程调度（每个任务独立线程，内部循环）
  - SkipIfRunning：上一轮未结束则跳过本轮（防堆积）
  - 共享 DB 连接池（psycopg_pool）和 requests Session
  - 单任务崩溃不影响其他任务（try/except 包裹每轮）
  - 内存占用 ≈ 100-150MB（对比 7 个独立进程的 ~700MB）

用法：
    python scan_daemon.py                    # 启动全部任务
    python scan_daemon.py --run-once expire_signals  # 只跑一次指定任务（调试；需先停常驻实例，同样取单实例锁）
    python scan_daemon.py --only klines,oi   # 只启动指定任务
    python scan_daemon.py --min-vol-usd 5000000  # 过滤低流动性合约
"""
from __future__ import annotations

import argparse
import difflib
import html
import json
import math
import os
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

# workbench 路径候选（候选探测，勿单点硬编码）：`db_stats` 在 workbench 根 / 容器 `/app`
# —— 容器内 `workbench/*` 被 Dockerfile 扁平拷到 `/app`，单写 `<root>/workbench` 会失效。
_CODE_ROOT = SCRIPT_DIR.parent.parent
for _cand in (str(_CODE_ROOT / "workbench"), "/app", str(_CODE_ROOT)):
    if os.path.isdir(_cand) and _cand not in sys.path:
        sys.path.insert(0, _cand)

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import psycopg.rows  # noqa: E402
import psycopg_pool  # noqa: E402

# 变化榜（L0 融合，工单_L0告警邮件融合变化榜_2026-09-29）：**裸** `import db_stats`（该模块名
# 即 `db_stats`，位于 workbench 根 / 容器 /app；不得写 `from crypto_research.db import db_stats`
# —— 该模块不存在，U-B 已踩坑）。导入失败不阻断守护进程 ⇒ 降级为「不标注变化榜」。
try:
    import db_stats  # noqa: E402
except Exception as _db_exc:  # pragma: no cover - 部署形态兜底
    db_stats = None
    print(f"[scan_daemon] db_stats 不可用，变化榜标注降级: {_db_exc}", file=sys.stderr)

from crypto_research.analysis import squeeze as sqz  # noqa: E402
from crypto_research.analysis import squeeze_fuel as sqz_fuel  # noqa: E402
from crypto_research.clients.binance_http import fapi_get, set_min_request_gap  # noqa: E402
from crypto_research.clients.coinglass_client import CoinGlassClient  # noqa: E402
from crypto_research.config import get_settings  # noqa: E402
from crypto_research.utils.time_utils import fmt_bj, to_bj  # noqa: E402

# 催化剂归因（伪领先识别，工单：代币联动研究 → 告警归因）。与 db_stats 同款降级策略：
# 模块缺失/异常只去掉归因标注，绝不阻断告警发送（归因是上下文，不是闸门）。
try:
    import catalyst_attribution  # noqa: E402  同目录模块（scripts/bin）
except Exception as _cat_exc:  # pragma: no cover - 部署形态兜底
    catalyst_attribution = None
    print(f"[scan_daemon] catalyst_attribution 不可用，归因标注降级: {_cat_exc}",
          file=sys.stderr)

# ── 日志流韧性（审计 P0-A 根因修复） ────────────────────────────


class _ResilientStream:
    """stdout/stderr 代理：底层流被关闭/断开时吞掉写入错误。

    容器日志设施（Zeabur 日志管道）断开会把子进程的 stdout 变成「已关闭文件」，
    此后任何 ``print`` 都抛 ``ValueError: I/O operation on closed file.``。
    原实现把每轮第一行 print 放在 ``try`` 内、``func()`` 之前，于是「打印失败」
    被 ``except`` 吞成「单轮失败」，``func()`` 从未执行 → K线/OI/信号全线静默停产，
    而心跳（只走 DB）照常推进（2026-09-21 停摆 48 分钟，审计 P0-A）。

    此代理让日志故障与业务彻底解耦：写失败静默丢弃，绝不向上抛异常。
    """

    def __init__(self, inner):
        self._inner = inner

    def write(self, s):
        try:
            return self._inner.write(s)
        except Exception:  # noqa: BLE001
            return len(s)

    def flush(self):
        try:
            self._inner.flush()
        except Exception:  # noqa: BLE001
            pass

    def isatty(self) -> bool:
        return False

    def reconfigure(self, **kwargs):
        """就地重配置底层流；失败即忽略。

        `__getattr__` 会把 `reconfigure` 转发给底层流，而底层流若已被关闭，
        该调用抛 `ValueError: I/O operation on closed file.` —— 这正是 2026-09-21
        停摆的引信之一（`_wait_until_ban_expires()` 里的 `_log` 走 print 抛错，
        使 `_get_usdt_perpetuals()` 这类**不在 try 内**的调用直接判整轮失败）。
        显式定义并吞掉异常，代理才真正「写失败即丢弃」。
        """
        try:
            return self._inner.reconfigure(**kwargs)
        except Exception:  # noqa: BLE001
            return None

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    @property
    def closed(self) -> bool:
        # 恒为 False：底层流即便被关闭，本代理仍可安全 write（写入被丢弃）
        return False

    def __getattr__(self, name):
        # fileno / reconfigure / encoding / errors 等一律转发给底层流
        return getattr(self._inner, name)


def _harden_streams() -> None:
    """把 stdout/stderr 换成韧性代理（幂等，重复调用无副作用）。"""
    if not isinstance(sys.stdout, _ResilientStream):
        sys.stdout = _ResilientStream(sys.stdout)
    if not isinstance(sys.stderr, _ResilientStream):
        sys.stderr = _ResilientStream(sys.stderr)


# ── 全局共享资源 ────────────────────────────────────────────────

_SETTINGS = None
_DB_POOL: psycopg_pool.ConnectionPool | None = None
_MIN_HTTP_GAP = 0.0  # 全局 Binance API 请求最小间隔（秒），0=不限速，默认关闭（适配美国独立IP节点）

FAPI_BASE = "https://fapi.binance.com"
DEFAULT_INTERVALS = ("5m", "15m", "1h")
INCREMENTAL_LIMIT = 10
BUCKET_SECONDS = 300  # 5m OI/CVD 桶
# 判定窗口连续性闸门的阈值与实现统一收在 `squeeze.MAX_MID_GAP_BUCKETS` /
# `squeeze.window_gate()`（纯函数，可离线注入单测，见 workbench/test_squeeze_battle.py）。
# 此处只保留引用，避免两处实现漂移。

# ── 初始化 ──────────────────────────────────────────────────────


def _init():
    """惰性初始化全局资源（DB 连接池）。HTTP 请求统一走 binance_http.fapi_get。"""
    global _SETTINGS, _DB_POOL
    if _SETTINGS is None:
        _SETTINGS = get_settings(require_database=True)
    if _DB_POOL is None:
        _DB_POOL = psycopg_pool.ConnectionPool(
            _SETTINGS.database_url,
            min_size=2,
            max_size=6,
            open=True,
            timeout=30,
            kwargs={"connect_timeout": 30, "options": "-c lock_timeout=30000"},
        )
    return _SETTINGS, _DB_POOL


def _db():
    """从连接池取一个连接（上下文管理器风格）。"""
    if _DB_POOL is None:
        _init()
    return _DB_POOL.connection()  # type: ignore


# ── 跨表符号归一（唯一入口，禁止各查各的） ──────────────────────

def _symbol_candidates(symbol: str) -> list[str]:
    """Binance 永续合约符号 → 本库可能使用的符号候选（由最贴切到最宽松）。

    扫描侧一律用合约符号（'B2USDT'），而 DB 侧关联表一律存裸符号：
    core.asset / biz.event_watchlist / biz.asset_derivatives 全部如此。
    不做归一化会让事件/催化剂/KOL/资金费率四条关联链**恒空**（2026-09-21 审计 P0-1）。

    两类后缀/前缀必须处理：
      - 结算后缀 'USDT'：'B2USDT' → 'B2'；
      - Binance 的 1000X / 1000000X 合约代表裸币 X（'1000FLOKIUSDT' → 'FLOKI'），
        本库关联表存的是裸 X（实测 asset_derivatives / event_watchlist 里
        一个 1000 前缀符号都没有），而 core.asset 对 1000FLOKI/1000PEPE
        根本没有对应行 → 只剥 USDT 时这两条链依然全断（审计 P1-N2）。
    """
    s = (symbol or "").upper()
    base = s[:-4] if s.endswith("USDT") and len(s) > 4 else s
    out = [s, base]                          # 原样 → 去结算后缀
    for pre in ("1000000", "1000"):          # 倍数前缀只从裸形态剥离
        if base.startswith(pre) and len(base) > len(pre):
            out.append(base[len(pre):])
            break
    return list(dict.fromkeys(out))


def _lookup_funding(funding_map: dict[str, float], symbol: str) -> float | None:
    """按候选序列在资金费率表里取值（未命中返回 None，不写 0）。"""
    for cand in _symbol_candidates(symbol):
        if cand in funding_map:
            return funding_map[cand]
    return None


def _load_funding_map(conn) -> dict[str, float]:
    """资金费率表：裸符号 → 费率。

    - biz.asset_derivatives.symbol 存裸符号（'B2'），故 key 归一为裸符号；
      同时把候选别名一并注册（'BTCUSDT' 行也注册 'BTC'），使查询侧只需遍历候选；
    - 同符号存在多行历史快照（BTC 12 行），无 ORDER BY 时取到哪条不确定，
      故用 DISTINCT ON 取 fetched_at 最新的一条（审计 P2-4）。
    - 同时限制快照年龄 `FUNDING_STALE_H`（审计 NEW-B）：源库未覆盖的币会留下很旧的
      最后一条快照（LSK 12 天），原实现照取 ⇒ 把陈旧费率当期值渲染。超窗直接不供值。
    """
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT DISTINCT ON (symbol) symbol, funding_rate "
            "FROM biz.asset_derivatives WHERE funding_rate IS NOT NULL "
            "AND fetched_at > NOW() - make_interval(hours => %s) "
            "ORDER BY symbol, fetched_at DESC",
            (FUNDING_STALE_H,),
        )
        out: dict[str, float] = {}
        for r in cur.fetchall():
            rate = float(r["funding_rate"])
            for cand in _symbol_candidates(r["symbol"]):
                out[cand] = rate
        return out


# 结算间隔缺省值（小时）：Binance U 本位永续的主流口径，也是本项修复前的硬编码值。
FUNDING_INTERVAL_DEFAULT_H = 8.0


def _funding_annualize_mult(interval_h) -> float:
    """资金费率年化倍率 = (24 / 结算间隔小时) × 365。

    审计 NEW-C：原实现写死 ×3×365（=8h 结算），实测 Binance 存在 4h 结算品种
    （LSK/ZRO/PAXG/ASTER/GRAM/LA/MOODENG 等）⇒ 对它们年化被低估一半（应 ×6×365）。
    间隔缺失/非法（None 或 ≤0）→ 回退 8h（保持旧口径，不劣化）。
    """
    try:
        iv = float(interval_h)
    except (TypeError, ValueError):
        iv = 0.0
    if iv <= 0:
        iv = FUNDING_INTERVAL_DEFAULT_H
    return (24.0 / iv) * 365.0


def _load_funding_interval_map(conn) -> dict[str, float]:
    """资金费率结算间隔表：裸符号 → 间隔（小时，审计 NEW-C）。

    与 `_load_funding_map` 同源同新鲜度口径（DISTINCT ON 取 `fetched_at` 最新、
    限制 `FUNDING_STALE_H`），保证「费率有值」与「间隔有值」取自同一行快照。
    未命中 → 消费侧回退 8h（`_funding_annualize_mult`）。
    """
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT DISTINCT ON (symbol) symbol, funding_interval_h "
            "FROM biz.asset_derivatives WHERE funding_interval_h IS NOT NULL "
            "AND fetched_at > NOW() - make_interval(hours => %s) "
            "ORDER BY symbol, fetched_at DESC",
            (FUNDING_STALE_H,),
        )
        out: dict[str, float] = {}
        for r in cur.fetchall():
            iv = float(r["funding_interval_h"])
            for cand in _symbol_candidates(r["symbol"]):
                out[cand] = iv
        return out


def _http_get(url: str, params: dict | None = None, timeout: int = 20) -> dict | list:
    """Binance API GET：委托 binance_http.fapi_get（全局限频 + 429/418 指数退避 + 全局封禁闸门）。"""
    return fapi_get(url, params, timeout=timeout)


# ═══════════════════════════════════════════════════════════════
#  任务 1：K 线增量采集（5 分钟）
# ═══════════════════════════════════════════════════════════════

def _get_usdt_perpetuals() -> list[str]:
    """获取全部 USDT 永续合约列表（缓存 1 小时）。"""
    cache_key = "_usdt_perps_cache"
    cache_ts_key = "_usdt_perps_cache_ts"
    now = time.time()
    if (getattr(_get_usdt_perpetuals, cache_ts_key, 0) + 3600) > now:
        return getattr(_get_usdt_perpetuals, cache_key, [])
    data = _http_get(f"{FAPI_BASE}/fapi/v1/exchangeInfo")
    syms = sorted(
        s["symbol"] for s in data["symbols"]
        if s["quoteAsset"] == "USDT" and s["status"] == "TRADING"
        and s["contractType"] == "PERPETUAL"
    )
    setattr(_get_usdt_perpetuals, cache_key, syms)
    setattr(_get_usdt_perpetuals, cache_ts_key, now)
    return syms


def _get_24h_quote_volume() -> dict[str, float]:
    """获取 24h 成交额（USDT），用于过滤低流动性合约。"""
    data = _http_get(f"{FAPI_BASE}/fapi/v1/ticker/24hr")
    return {row["symbol"]: float(row.get("quoteVolume") or 0) for row in data}


def _fetch_klines_incremental(symbol: str, interval: str) -> list[tuple]:
    """拉取单个币单个周期的最近 N 根 K 线，并校验数据新鲜度。"""
    raw = _http_get(
        f"{FAPI_BASE}/fapi/v1/klines",
        {"symbol": symbol, "interval": interval, "limit": INCREMENTAL_LIMIT},
    )
    rows = []
    for k in raw:
        open_time = datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc)
        rows.append((
            symbol, interval, open_time,
            float(k[1]), float(k[2]), float(k[3]), float(k[4]),
            float(k[5]), float(k[7]), int(k[8]),
        ))
    # 新鲜度校验：最新一根 K 线不应早于「2×周期 + 5 分钟」（防写陈旧/异常数据，
    # 如交易所返回旧缓存或该币已停牌）。不新鲜则整批跳过，宁缺毋错。
    if rows:
        latest_ot = rows[-1][2]
        max_age_sec = INTERVAL_SECONDS[interval] * 2 + 300
        if (datetime.now(timezone.utc) - latest_ot).total_seconds() > max_age_sec:
            return []
    return rows


INTERVAL_SECONDS = {"5m": 300, "15m": 900, "1h": 3600}


def task_scan_klines(min_vol_usd: float = 0, intervals: tuple = DEFAULT_INTERVALS,
                     workers: int = 8) -> dict:
    """K 线增量采集（单轮）。返回统计 dict。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    symbols = _get_usdt_perpetuals()
    if min_vol_usd:
        vol_map = _get_24h_quote_volume()
        symbols = [s for s in symbols if vol_map.get(s, 0) >= min_vol_usd]

    all_rows: list[tuple] = []
    errors = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for sym in symbols:
            for iv in intervals:
                futures.append(pool.submit(_fetch_klines_incremental, sym, iv))
        for fut in as_completed(futures):
            try:
                all_rows.extend(fut.result())
            except Exception:
                errors += 1

    upsert_sql = """
        INSERT INTO biz.asset_klines
            (symbol, interval, open_time, open_px, high_px, low_px, close_px,
             base_vol, quote_vol, trade_count, fetched_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
        ON CONFLICT (symbol, interval, open_time) DO UPDATE SET
            open_px=EXCLUDED.open_px, high_px=EXCLUDED.high_px, low_px=EXCLUDED.low_px,
            close_px=EXCLUDED.close_px, base_vol=EXCLUDED.base_vol,
            quote_vol=EXCLUDED.quote_vol, trade_count=EXCLUDED.trade_count,
            fetched_at=NOW()
    """
    if all_rows:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.executemany(upsert_sql, all_rows)
            conn.commit()

    return {"symbols": len(symbols), "rows": len(all_rows), "errors": errors}


# ═══════════════════════════════════════════════════════════════
#  任务 2：OI/CVD 采样（5 分钟，错峰 +2min）
# ═══════════════════════════════════════════════════════════════

def _load_cursors(conn) -> dict[str, int]:
    cur = conn.cursor()
    cur.execute("SELECT symbol, last_trade_id FROM biz.scan_sampler_state")
    return {row[0]: int(row[1] or 0) for row in cur.fetchall()}


def _fetch_agg_trades(symbol: str, last_trade_id: int) -> list:
    """拉取增量 aggTrades；游标失效时回退为「最新 1000 笔」重同步。

    Binance aggTrades 只保留近期成交，采样中断超过保留窗口后，用过期 fromId 请求
    会返回 400（参数非法）。此时不带 fromId 拉最新 1000 笔，让游标跳到当前值，
    下一轮起恢复增量。注意：该次重同步桶的 cvd_5m_usd / vol_5m_usd 只覆盖部分
    窗口（偏小），属一次性重同步产物。
    """
    params = {"symbol": symbol, "limit": 1000}
    if last_trade_id:
        try:
            return _http_get(f"{FAPI_BASE}/fapi/v1/aggTrades",
                             {**params, "fromId": last_trade_id + 1})
        except Exception as e:
            print(f"[scan_daemon][oi_cvd] {symbol} aggTrades 游标 {last_trade_id} 失效"
                  f"（{type(e).__name__}），回退最新成交重同步", file=sys.stderr)
    return _http_get(f"{FAPI_BASE}/fapi/v1/aggTrades", params)


def _sample_symbol(symbol: str, last_trade_id: int) -> dict:
    """采样单个币：OI（张数×标记价，USD）+ 增量 CVD。"""
    # OI 价值 = openInterest qty × markPrice（与 phase_oi_cvd_sampler 口径一致，
    # 不可直接用张数当 USD——历史曾因此写入量级错误数据）
    oi_data = _http_get(f"{FAPI_BASE}/fapi/v1/openInterest", {"symbol": symbol})
    try:
        mark = _http_get(f"{FAPI_BASE}/fapi/v1/premiumIndex", {"symbol": symbol})
        oi_usd = float(oi_data["openInterest"]) * float(mark["markPrice"])
    except (KeyError, TypeError, ValueError):
        oi_usd = None  # 标记价拉取失败 → OI 缺失（宁缺毋错，不写张数当美元）

    # aggTrades（增量 CVD）
    trades = _fetch_agg_trades(symbol, last_trade_id)

    cvd = 0.0
    vol = 0.0
    max_id = last_trade_id
    for t in trades:
        qty = float(t["q"])
        price = float(t["p"])
        notional = qty * price
        is_buyer_maker = t["m"]  # True=卖主动（主动卖），False=买主动（主动买）
        cvd += notional if not is_buyer_maker else -notional
        vol += notional
        if t["a"] > max_id:
            max_id = t["a"]

    return {
        "symbol": symbol,
        "oi_usd": oi_usd,
        "cvd_5m": cvd,
        "vol_5m": vol,
        "last_trade_id": max_id,
    }


def _bucket_5m(dt: datetime) -> datetime:
    epoch = dt.timestamp()
    return datetime.fromtimestamp(epoch - epoch % BUCKET_SECONDS, tz=timezone.utc)


def task_scan_oi_cvd(min_vol_usd: float = 0, workers: int = 8) -> dict:
    """OI/CVD 5 分钟采样（单轮）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    symbols = _get_usdt_perpetuals()
    if min_vol_usd:
        vol_map = _get_24h_quote_volume()
        symbols = [s for s in symbols if vol_map.get(s, 0) >= min_vol_usd]

    with _db() as conn:
        cursors = _load_cursors(conn)
        conn.commit()

    ts = _bucket_5m(datetime.now(timezone.utc))
    results: list[dict] = []
    errors = 0
    err_samples: list[str] = []  # 保留前几条错误原文，避免异常被静默吞掉无法定位
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_sample_symbol, s, cursors.get(s, 0)): s for s in symbols}
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                errors += 1
                if len(err_samples) < 5:
                    err_samples.append(f"{futures[fut]}: {type(e).__name__}: {str(e)[:160]}")

    if results:
        rows = [(r["symbol"], ts, "binance", r["oi_usd"], r["cvd_5m"], None, r["vol_5m"])
                for r in results]
        state_rows = [(r["symbol"], r["last_trade_id"], datetime.now(timezone.utc))
                      for r in results]
        with _db() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO biz.oi_cvd_snapshot
                        (symbol, ts, exchange, oi_usd, cvd_5m_usd, cvd_1h_usd, vol_5m_usd)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (symbol, exchange, ts) DO UPDATE SET
                        oi_usd=EXCLUDED.oi_usd, cvd_5m_usd=EXCLUDED.cvd_5m_usd,
                        vol_5m_usd=EXCLUDED.vol_5m_usd
                    """,
                    rows,
                )
                cur.executemany(
                    """
                    INSERT INTO biz.scan_sampler_state (symbol, last_trade_id, updated_at)
                    VALUES (%s,%s,%s)
                    ON CONFLICT (symbol) DO UPDATE SET
                        last_trade_id=EXCLUDED.last_trade_id, updated_at=EXCLUDED.updated_at
                    """,
                    state_rows,
                )
                # 回填近 1h 的 cvd_1h
                cur.execute(
                    """
                    UPDATE biz.oi_cvd_snapshot s SET cvd_1h_usd = w.c1h
                    FROM (
                        SELECT symbol, ts,
                               SUM(cvd_5m_usd) OVER (
                                   PARTITION BY symbol ORDER BY ts
                                   ROWS BETWEEN 11 PRECEDING AND CURRENT ROW) AS c1h
                        FROM biz.oi_cvd_snapshot
                        WHERE ts >= NOW() - INTERVAL '2 hours'
                    ) w
                    WHERE s.symbol = w.symbol AND s.ts = w.ts
                      AND s.ts >= NOW() - INTERVAL '1 hour'
                    """,
                )
            conn.commit()

    if err_samples:
        print(f"[scan_daemon][oi_cvd] {errors}/{len(symbols)} 个币采样失败，样例："
              + " | ".join(err_samples), file=sys.stderr)

    return {"symbols": len(symbols), "results": len(results), "errors": errors,
            "bucket": ts.isoformat(), "error_samples": err_samples}


# ═══════════════════════════════════════════════════════════════
#  任务 3：主池扫描（15 分钟）
# ═══════════════════════════════════════════════════════════════

# 三周期各自独立成通道（_l1_screen 取 level 最高者，level < 2 才被丢弃）。
# 每周期的触发根**优先取最近一根已收盘条**、不合格才回退未收盘条（2026-09-22 修 P1
# 漏检，见 `_l1_screen` docstring）；入场/失效位锚定被判定的那一根。
# ⚠️ 1h 的 3.0 是**线上口径，刻意不改**（2026-09-21 决策，见设计文档 §4.2 / §12.1-14）：
#   回测 backtest_scan_scenarios.py 的 PRICE_THR_1H=4.0 是「单周期 1h 单根」口径（无 5m/15m 通道），
#   与这里「三周期并列、15m 2.0% 也能独立入池」不是同一个量。把本值改成 4.0 属伪对齐——
#   回测里被 4.0 滤掉的「1h 涨 3~4%」样本，在线上多数已被 15m 通道先捕获，改了并不削减那批样本。
PRICE_THR = {"5m": 1.5, "15m": 2.0, "1h": 3.0}
VOL_RATIO_THR = 2.0
LOOKBACK_BARS_MAIN = 20
OI_RISE_BARS = 2
LEVEL_RANK = {"5m": 1, "15m": 2, "1h": 3}
# 失效位幅度（工单 P2-4）：原用「触发周期近 21 根反向极值」，实测幅度**不可用** ——
# XMR -11.97% / EPIC -8.02% / 1000BONK -8.13% / APT -6.90%，一个自身涨幅仅 +4.69%
# 的多头信号配 -11.97% 止损 ⇒ 风险回报倒挂；而窄幅盘整时 21 根极值可能只 0.3%
# ⇒ 被噪音打掉。改用 2×ATR(14) 并夹在 [STOP_PCT_MIN, STOP_PCT_MAX] 带内：与波动率
# 挂钩（自适应），且两端有界（幅度可用）。主池与 BRK 共用（P2-9）。
#
# 倍数与夹带标定（2026-09-22，离线回放 131 条已满 24h 的主池信号 / 1h K 线；
# 入场 = 触发根收盘价，离场 = signal_ts+24h，方向对齐；窗口内先触失效位记 -stop）：
#   · **纯 24h 持有基线**：均 +1.44% / 中 +0.32% / 胜 53.4% —— 任何 ≤5% 的失效位
#     都把期望做差（m=1.5 夹[3,12] 均 +0.58%、固定 3% 均 +1.28% 但止损率 68.7%）。
#   · **固定百分比扫描在 8% 见顶**（唯一呈「内部极值」而非单调）：3%→+1.28%/止损68.7%
#     、5%→+1.29%/52.7%、6%→+1.58%/42.7%、**8%→+1.69%/32.8%**、10%→+1.29%/26.7%、
#     12%→+1.04%、20%→+0.84%。即「宽到躲开噪音、窄到能截掉尾部」的位置在 8%。
#   · 带内扫描同向收敛：m=2.0 带[3,12] 均 +0.53%/止损 57.3% → 带[6,15] +1.05%/38.9%
#     → **带[8,20] +1.60%/31.3%**（与固定 8% 同量级，但 ATR 会给高波动币放宽）。
#   ⇒ 取 STOP_PCT_MIN=8.0 使得**多数信号落在 8% 下限**（m=2.0 的 ATR 幅度中位 3.56%、
#     p75 6.14%，仅约 1/4 越过 8%），ATR 只在波动显著更大时放宽；上限 20% 覆盖
#     p90(9.48%)~极值(48%) 的尾部，避免旧口径那种 48%~88% 的荒谬失效位。
#   ⚠️ 样本 131 条 / 约 6 天 / 单边上涨为主（90 多 : 41 空）⇒ 统计力有限，勿据此微调；
#     且失效位当前**仅作风险披露渲染**，未接任何自动平仓（数据证明止损会削期望）。
STOP_ATR_MULT = 2.0
STOP_ATR_PERIOD = 14
STOP_PCT_MIN = 8.0
STOP_PCT_MAX = 20.0
# 渲染/日志用的带内文案**由常量派生**：2026-09-22 重标定 [3%,12%]→[8%,20%] 时，
# 邮件正文与图例里三处硬编码的 `[3%,12%]` 漏改，用户看到的仍是旧带 ⇒ 加此常量
# 让文案随常量走，杜绝同类漂移（改带只需改上面两行）。
STOP_BAND_TXT = f"{STOP_PCT_MIN:.0f}%~{STOP_PCT_MAX:.0f}%"

# ── 数据新鲜度护栏 ──────────────────────────────────────────────
# 各周期最新 K 线 open_time 距今最大分钟数（采集每 5min、扫描每 15min，留足余量；
# 超过即视为数据陈旧，跳过该币，避免采集停摆时用旧数据出假信号——见 2026-09-18 USELESS 事件）
MAX_KLINE_AGE_MIN = {"5m": 15, "15m": 35, "1h": 80}
# 最新 OI 桶 ts 距今最大分钟数（采样每 5min、错峰 +2min）
MAX_OI_BUCKET_AGE_MIN = 20
# 蓄势池：按小时聚合的 OI 桶允许的最大年龄（分钟）
MAX_OI_ACC_AGE_MIN = 90
# 资金费率快照允许的最大年龄（小时）。审计_9币盘面告警邮件_2026-09-27 §二.NEW-B：
# `_load_funding_map` 原先取每符号 `fetched_at` 最新一条却**不限年龄** ⇒ 源库未覆盖的
# 币会把陈旧费率当作当期值渲染（邮件 LSK -0.4781% 实为 09-14 的快照、陈旧 12 天；
# 同批 GALA 9 天 / LA 4 天 / MOODENG 3 天）。采集 `derivatives_batch` 每 6h 一轮、
# 覆盖 top200 + 近 7 天信号币，正常应 ≤6h ⇒ 超窗（留足 4 轮余量）视为陈旧，不供值。
FUNDING_STALE_H = 24

# ── 主池入池流动性闸门（工单 SCAN-LIQ-FILTER-001，2026-09-30）──────────────
# **第三类改动**：不是预测（会不会赚），而是**可执行性约束**（进不进得去、出不出得来）。
# 「一波流小币」在任何行情里都交易不了 ⇒ regime 无关 ⇒ 不受阈值 sweep（34a4297）
# 与 regime 闸门（SCAN-REGIME-GATE-001）两个判决覆盖。归属设计文档 §12.1-A4
# （成本模型缺费率/滑点）——修补已知欠账，非新增 alpha 旋钮。
#
# 门槛由**执行经济性先验**反推，**不由回测收益挑选**（否则退化成第 16 个过拟合旋钮）：
#   单笔计划仓位 X = LIQ_PLAN_NOTIONAL_USD（与 SIGNAL_MAX_NOTIONAL_USDT 同量级）
#   要求单笔占比 ≤ LIQ_MAX_PARTICIPATION（1 bp = 0.01%）的「24h 成交额」/「OI 名义价值」
#   ⇒ 最小门槛 = X / 1e-4 = 3,000,000 USD（1 bp 是「下单不显著扰动盘口」的保守先验）。
#
# ⚠️ 工单 §2.2 写的源列 `biz.oi_cvd_snapshot.h_quote_volume` / `.oi_cum` **不存在**
#   （实测该表仅列 symbol/ts/exchange/oi_usd/cvd_5m_usd/cvd_1h_usd/vol_5m_usd/source），
#   已按实测校正为：24h 成交额 = `biz.asset_klines` 1h `quote_vol` 求和（主池已加载，
#   零新查询）；OI 名义价值 = `biz.oi_cvd_snapshot.oi_usd`（**采集侧已是「张数×标记价」
#   的 USD 名义价值**，无需再乘当前价）。详见工单落地回写。
# ⚠️ 判定口径已于 2026-09-30 从「当前 24h」改为「过去 7 天常态日均」——
#   看当前 24h 双向都错（工单 §9.8(5)-4）：
#     · 一波流小币在爆发当天**反而通过**：常态 <300 万的 21 个币里 13 个（61.9%）
#       靠当日放量冲过门槛（CELO 45.5万 → 8138万，178.9x）；
#     · 正常大币在清淡日**反被误杀**：常态 ≥300 万的 218 个里 24 个（11.0%）跌破门槛。
#   故门槛对「常态流动性」判定，`vol24`（当前 24h）降级为**仅记录**字段。
LIQ_FILTER_ENABLED = False                # 阶段 A：影子（只记录、不拦截）；阶段 B 待授权
LIQ_PLAN_NOTIONAL_USD = 100.0             # 单笔计划仓位（USDT）— PO 拍板 2026-09-30（先小仓验证胜率赔率）
LIQ_MAX_PARTICIPATION = 0.0001            # 单笔占日成交额/OI 上限（1 bp）
LIQ_MIN_QUOTE_VOL_7D_USD = LIQ_PLAN_NOTIONAL_USD / LIQ_MAX_PARTICIPATION    # 1,000,000（常态日均）
LIQ_MIN_OI_USD = LIQ_PLAN_NOTIONAL_USD / LIQ_MAX_PARTICIPATION              # 1,000,000
LIQ_VOL7D_DAYS = 7                        # 常态窗口（天）
LIQ_VOL7D_CACHE_TTL_MIN = 60              # 进程内缓存：常态值变化慢，无需每轮重聚合
# 快照超龄（与 `MAX_OI_BUCKET_AGE_MIN` 同口径）：超龄视为 `liq_unknown`（默认放行+打标）。
LIQ_OI_MAX_AGE_MIN = MAX_OI_BUCKET_AGE_MIN
# 惰性建表 DDL（工单 §4 只列 scan_daemon.py 一个生产文件 ⇒ 不另编迁移，靠本 DDL 自愈；
# 阶段 A 影子期只落 `verdict='low'`（被过滤桶），`unknown`/`pass` 只进日志统计）。
LIQ_FILTER_DDL = """
CREATE TABLE IF NOT EXISTS biz.scan_liq_filter_log (
    id            bigserial PRIMARY KEY,
    filtered_at   timestamptz NOT NULL,
    symbol        text        NOT NULL,
    pool          text        NOT NULL DEFAULT 'main',
    timeframe     text,
    direction     text,
    scenario      text,
    price_chg_pct numeric(12,4),
    vol_ratio     numeric(12,4),
    l1_level      integer,
    vol24_usd     numeric(22,2),
    vol7d_usd     numeric(22,2),
    oi_usd        numeric(22,2),
    oi_age_min    numeric(10,2),
    verdict       text        NOT NULL,
    reason        text,
    enforced      boolean     NOT NULL DEFAULT false
)"""
LIQ_FILTER_INDEX_DDL = ("CREATE INDEX IF NOT EXISTS idx_scan_liq_filter_at "
                        "ON biz.scan_liq_filter_log (filtered_at DESC)")
# 2026-09-30 口径升级补列（幂等）：`CREATE TABLE IF NOT EXISTS` 不会给**已存在**的旧表加列，
# 影子期若已建过表则必须有这条 ALTER，否则写入会因缺列整轮失败。
LIQ_FILTER_ALTER_VOL7D_DDL = ("ALTER TABLE biz.scan_liq_filter_log "
                              "ADD COLUMN IF NOT EXISTS vol7d_usd numeric(22,2)")

# ── 盘口深度采集（工单 SCAN-LIQ-DEPTH-001 阶段 D，2026-09-30 PO 拍板方案 A）──
# **纯影子**：对「本轮被流动性闸门评估过的触发信号」在信号时刻拉 Binance fapi
# `/fapi/v1/depth`（limit=50，weight=2），聚合 ±1% 单侧挂单 USD + 价差，
# 落 `biz.scan_depth_log`。**不拦截、不降权、不影响信号主链路**——攒
# 「异动瞬间深度 vs 常态深度」的实测分布，回答静态 4h 快照回答不了的问题。
# 失败一律记 status='error' 行（不吞异常进主循环；无数据 ≥ 缺数据）。
# 与 CG 4h 快照（biz.orderbook_depth_history）的关系：互补而非替代——
# 本表是「事件时刻实测」，CG 表是「常态基线」；对照口径见工单 §9。
DEPTH_CAPTURE_ENABLED = True              # 纯记录无开关必要，留作 kill switch
DEPTH_RANGE_PCT = 0.01                    # 聚合半径 ±1%（与 CG 快照 range=1 对齐，便于对照）
DEPTH_LIMIT = 500                         # fapi depth 档位数（weight=10）。
# ⚠️ 实测坑（2026-09-30）：REST depth 单次最多 1000 档，**大币 ±1% 远超档位可达范围**
#   （BTC 50 档只覆盖 ±0.0x%，500 档也不到 ±1%）⇒ d_ask/d_bid 是「±1% 内、且仅到
#   档位可达处」的累计值，必须配 cov_ask_pct/cov_bid_pct（实际覆盖半径%）一起读，
#   否则把「没采到」当「深度薄」。CG 快照的 ±1% 是全簿聚合，两者不可直接对比。
DEPTH_LOG_DDL = """
CREATE TABLE IF NOT EXISTS biz.scan_depth_log (
    id            bigserial PRIMARY KEY,
    captured_at   timestamptz  NOT NULL,
    symbol        text         NOT NULL,
    trigger_count integer      NOT NULL DEFAULT 1,
    pool          text         NOT NULL DEFAULT 'main',
    mid_price     numeric(20,8),
    spread_bp     numeric(12,3),
    d_ask_1pct    numeric(22,2),
    d_bid_1pct    numeric(22,2),
    cov_ask_pct   numeric(10,4),
    cov_bid_pct   numeric(10,4),
    levels        integer,
    status        text         NOT NULL,
    err           text
)"""
DEPTH_LOG_INDEX_DDL = ("CREATE INDEX IF NOT EXISTS idx_scan_depth_log_at "
                       "ON biz.scan_depth_log (captured_at DESC)")
# 同 vol7d 之课：预建过的旧表补覆盖半径列（幂等 ALTER）
DEPTH_LOG_ALTER_COV_DDL = (
    "ALTER TABLE biz.scan_depth_log "
    "ADD COLUMN IF NOT EXISTS cov_ask_pct numeric(10,4), "
    "ADD COLUMN IF NOT EXISTS cov_bid_pct numeric(10,4)")
# ── L0 市场环境阈值（审计 P1-2 标定）─────────────────────────────
# 原值 `btc_1h ±1.0` / `fgi 25·75` / `cap_trend ±1.0` 里两个近乎死条件。用近 7 天
# 「up + OI↑」触发子集（context_tags 回放，n=98）复算：原阈值下唯一真正降级的维度
# 是 `cap_trend`，`btc_1h` 从未越过 ±1.0、`fgi` 从未越过 75 ⇒ `confidence='high'`
# 的实际含义退化成「涨 + OI 涨」，regime 只当摆设。按「与触发条件同构的尺度」收紧：
# 单币触发阈值是 1.5%~3%（PRICE_THR），BTC 1h 取 0.5% 作方向性门槛。
# ⚠️ 收紧后同一份回放里 high 条数不变（60/98）——该子集的 btc_1h 全在 ±0.5% 内、
# fgi 最低 63，故无回归风险；改动的作用是让下一次真实回调/贪婪时能提前否决。
REGIME_BTC_1H_THR = 0.5
REGIME_FGI_GREED = 72
REGIME_FGI_FEAR = 28
REGIME_CAP_TREND_THR = 0.5

# 采集停摆告警：数据年龄超过该分钟数即视为停摆；同一告警最短重发间隔（小时）
STALL_ALERT_AGE_MIN = 30
STALL_ALERT_MIN_INTERVAL_H = 6
# 任务心跳停摆：心跳年龄 > N × 任务周期 即视为该任务停产（与外部看门狗
# check_scan_freshness.py 的 HEARTBEAT_MAX_AGE_MIN 保持同一口径：3× 周期）
STALL_HEARTBEAT_GRACE = 3
# 「某任务在本实例内尚未跑完首轮」这一状态的宽限上限（分钟）。该状态的等待时间应由
# **该任务的 offset** 决定（首轮最早可能的时刻），而不是 3×周期：周期 1800s / 86400s
# 的任务会得到 90 / 4320 分钟，远大于容器重启周期（实测约 15 分钟）⇒ 每次重启都刷新
# 宽限，「线程从未启动」被无限期掩盖（工单 P0-1 根因②：4 次查询、跨 2 个实例，
# expire_signals 始终无心跳行而两条监控同时静默）。
# ⚠️ 必须 > TASK_DEFS 中最大 offset（现为 `prune_scan_data` 的 600s；改 offset 时同步复核）
#    + 首轮函数自身耗时；
#    且必须与 check_scan_freshness.FIRST_ROUND_GRACE_MAX_MIN 同值。
FIRST_ROUND_GRACE_MAX_MIN = 30.0
# 参与心跳检查的任务（审计 P0-B：原先漏了 squeeze/liquidation/watchlist，
# 而 2026-09-21 停摆中唯一留下物证的恰恰是盲区里的 scan_squeeze）。必须与
# TASK_DEFS 全覆盖（阈值由各自周期 ×STALL_HEARTBEAT_GRACE 自动推导）。
STALL_HEARTBEAT_TASKS = ("scan_klines", "scan_oi_cvd", "scan_liquidation", "scan_alert",
                         "scan_squeeze", "scan_main_pool", "scan_accumulation",
                         "watchlist_monitor", "expire_signals", "confirm_signals",
                         "prune_scan_data")
# 连续失败自杀：同一任务连续 N 轮**连心跳都写不进 DB** 即退出进程，交 supervisord
# 拉起（审计 P1-4）。半死进程（stdout 关闭/线程卡死）会一直占着单实例锁，新实例
# 永远起不来 —— 这是 2026-09-18 63h、2026-09-21 48min 两次停摆的共同放大器。
# ⚠️ 判据是「进程级故障」而不是「任务失败」（审计复验 P1-1）：外部依赖抖动
# （Binance/CoinGlass 限频、超时）只记 last_error，绝不重启进程，否则会把一次
# API 抖动放大成全局停产（见 _run_task_loop 注释）。
MAX_CONSEC_FAILURES = 3
# 进程级「无产出」看护（2026-09-21 停摆 14h+ 的直接补救）。
# 背景：任务线程可能**静默死亡**（异常发生在 try 之外的每轮首行 print）或**永久卡住**
# （外部 API 无界退避），而主线程只是 sleep ⇒ 进程活着、持着单实例锁、
# supervisord 因「进程未退出」永不重启 ⇒ 无限期停摆，只有人工干预才能恢复。
# 判据取「全进程最近一次『有任务跑完一轮』距今的分钟数」：最频繁的任务周期 300s，
# 故 30 分钟 ≈ 6 个周期都没跑完一轮，此时进程已确定无产出，退出交 supervisord 重启。
# ⚠️ 必须远大于最大 offset（现为 `prune_scan_data` 的 600s）+ 单轮耗时，否则会把正常的慢轮误判成卡死。
HANG_EXIT_MIN = 30.0
# 主线程看护的检查周期（秒）。取 60s：相对 30 分钟阈值足够密（最多晚 1 分钟发现），
# 又不会让主线程成为负担。
WATCHDOG_TICK_SEC = 60.0
# 全进程最近一次「有任务完成一轮（无论成败）」的单调时钟时刻（_run_task_loop 维护）。
# ⚠️ 哨兵用 None 而非 0.0：`time.monotonic()` 的起点是**系统/容器启动时刻**，在刚启动
# 不久的机器上「当前时刻 − 30 分钟」是负数，用 0.0 当哨兵会与合法值混淆、把卡死判成
# 正常（本机实测 uptime 21 分钟时 monotonic()=1276s，31 分钟前 = −584s）。
_LAST_ANY_ROUND_TS: float | None = None
# 单实例锁取锁重试（审计复验 P1-3）：os._exit(1) 后 supervisord 立即拉起新实例，
# 旧实例的锁连接 TCP 释放通常 <1s，但撞上窗口就取不到锁 → main() 返回 1 且耗时
# < startsecs=10 → supervisord 计为「启动失败」，连续 3 次即 FATAL 且不再拉起
# （autorestart 对 FATAL 无效）。故取锁失败先等一会儿重试。
LOCK_ACQUIRE_RETRIES = 3
LOCK_ACQUIRE_RETRY_WAIT_SEC = 2.0
# 取锁失败后，进程必须至少运行到 STARTUP_MIN_SEC 秒才退出（审计复验 FIX-061）。
# 仅靠「重试次数 × 间隔」不足以保证越过 startsecs ——
# 当前 3×2s 实测退出耗时 4.00s（端到端 6.66s）< supervisord 的 startsecs=10，
# 仍会被计为「启动失败」，耗尽 startretries 后进入 FATAL（autorestart 无效）。
# ⚠️ 本值必须 **严格大于** workbench/supervisord.conf 中
#    [program:scan_daemon].startsecs（当前 10s）；改任一值须同步核对另一个。
STARTUP_MIN_SEC = 12.0
# 与 supervisord.conf 的 startsecs 耦合，改一个必须改另一个（见上）。
# 若配置被调大而未同步本值，这里会立刻暴露而不是在部署窗口静默 FATAL。
assert STARTUP_MIN_SEC > 10, "STARTUP_MIN_SEC 必须 > supervisord startsecs"
# 僵尸实例判定：锁被占用但心跳已停止推进超过该分钟数
SINGLETON_ZOMBIE_GRACE_MIN = 10
# 进程启动标记：main() 取得单实例锁后写一条 last_run_at=进程启动时刻的心跳，
# 供停摆检测区分「线程从未启动」与「本实例刚重启、首轮还没跑完」——
# 后者若按普通心跳判据会在每次部署后误报一次停摆告警。
DAEMON_START_TASK = "__daemon__"

# 本进程实际调度的任务名（main() 启动时填充，停摆检测只检查这些任务）
_SCHEDULED_TASKS: set[str] = set()


def _build_regime(conn) -> dict:
    """L0 市场环境。返回 {tags: [...], long_fav: bool, short_fav: bool}。

    阈值见 REGIME_* 常量。被否决时把**原因**写进 tags（审计 P1-2）：否则
    `confidence='high'` 无从解释 —— 邮件里三个 regime 标签看不出是谁在否决、
    甚至看不出发生过否决。
    """
    tags: list[str] = []
    long_fav = short_fav = True
    long_block: list[str] = []
    short_block: list[str] = []

    # BTC 1h 方向
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT close_px, open_time FROM biz.asset_klines "
                "WHERE symbol='BTCUSDT' AND interval='1h' "
                "ORDER BY open_time DESC LIMIT 5"
            )
            rows = list(reversed(cur.fetchall()))  # 升序，供 _last_closed_idx 使用
        # 只用**已收盘** 1h 条（与 BRK 同原则，见 `_last_closed_idx`）：库里最新一根
        # 常是**未收盘**的当前小时（`scan_klines` 每 5min UPSERT 覆盖），其 `close_px`
        # 是 live 价 ⇒ 同一时刻不同分钟读到不同值、**不可复现**，且与图例「btc_1h =
        # BTC 最近两根 1h **收盘**涨跌」措辞不符（审计 N-pure3-1：live +0.16% vs 已
        # 收盘棒 +0.09%）。改为取最近一根**已收盘**条与其前一根。
        idx = _last_closed_idx(rows, "1h", datetime.now(timezone.utc))
        if idx is not None and idx >= 1:
            prev = float(rows[idx - 1]["close_px"])
            last = float(rows[idx]["close_px"])
            if prev:
                btc_1h = (last - prev) / prev * 100
                tags.append(f"btc_1h={'up' if btc_1h >= 0 else 'down'}({btc_1h:+.2f}%)")
                if btc_1h < -REGIME_BTC_1H_THR:
                    long_fav = False
                    long_block.append(f"BTC1h{btc_1h:+.2f}%")
                elif btc_1h > REGIME_BTC_1H_THR:
                    short_fav = False
                    short_block.append(f"BTC1h{btc_1h:+.2f}%")
    except Exception:
        pass

    # 恐慌贪婪
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT value, value_classification FROM biz.fear_greed_daily "
                "ORDER BY metric_date DESC LIMIT 1"
            )
            row = cur.fetchone()
        if row:
            fgi = float(row["value"])
            tags.append(f"fgi={fgi:.0f}({row['value_classification'] or '?'})")
            if fgi < REGIME_FGI_FEAR:
                long_fav = False
                long_block.append(f"FGI{fgi:.0f}")
            elif fgi > REGIME_FGI_GREED:
                short_fav = False
                short_block.append(f"FGI{fgi:.0f}")
    except Exception:
        pass

    # 总市值趋势
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT metric_date, total_market_cap FROM biz.global_metric_daily "
                "ORDER BY metric_date DESC LIMIT 2"
            )
            rows = cur.fetchall()
        if len(rows) >= 2 and rows[0]["total_market_cap"] and rows[1]["total_market_cap"]:
            trend = (float(rows[0]["total_market_cap"]) - float(rows[1]["total_market_cap"])) / float(rows[1]["total_market_cap"]) * 100
            tags.append(f"cap_trend={trend:+.2f}%")
            if trend < -REGIME_CAP_TREND_THR:
                long_fav = False
                long_block.append(f"市值{trend:+.2f}%")
            elif trend > REGIME_CAP_TREND_THR:
                short_fav = False
                short_block.append(f"市值{trend:+.2f}%")
    except Exception:
        pass

    # 爆仓极值日窗口（M2_liq_regime 覆盖层，2026-10-03 新增）——**只读标注，不进闸门**。
    # 数据源 biz.liq_daily_regime（build_liq_daily_regime.py 日频维护）。仅把 BTC 的
    # 空爆窗口/双爆窗口写进 tags 供告警环境段展示；**不改 long_fav/short_fav**（日频粒度
    # 不匹配 5m 判定窗口，铁律禁止接入实时判定）。表缺失/异常 ⇒ 静默无标注。
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT bucket, long_window, capitulation_window "
                "FROM biz.liq_daily_regime WHERE symbol='BTCUSDT' "
                "ORDER BY ts DESC LIMIT 1"
            )
            r = cur.fetchone()
        if r:
            if r.get("long_window"):
                tags.append("爆仓:空爆窗口（轧空后上涨窗口）")
            elif r.get("capitulation_window"):
                tags.append("爆仓:双爆窗口（恐慌顶点观察）")
            elif r.get("bucket"):
                tags.append(f"爆仓:{r['bucket']}")
    except Exception:
        pass

    if not long_fav:
        tags.append(f"多头环境受限（{'/'.join(long_block) or '原因未知'}）")
    if not short_fav:
        tags.append(f"空头环境受限（{'/'.join(short_block) or '原因未知'}）")
    # 分方向原因随包返回（审计_告警邮件开仓依据缺失 §三.4）：页头需按**本批方向**表述
    # 「环境 ✓ 未受限（受限的是空头方向：…）」——只靠 tags 里的合并串无法拆出
    # 「受限的是哪个方向、原因是什么」。这两个键是**新增**的，tags/long_fav/short_fav
    # 语义不变（`phase_scan_accumulation_pool` 等调用方不受影响）。
    return {"tags": tags, "long_fav": long_fav, "short_fav": short_fav,
            "long_block": long_block, "short_block": short_block}


def _last_closed_idx(rows: list[dict], iv: str, now: datetime) -> int | None:
    """最近一根**已收盘**条的索引（`open_time + 周期时长 <= now`），全未收盘返回 None。"""
    dur = INTERVAL_SECONDS[iv]
    for i in range(len(rows) - 1, -1, -1):
        if (now - rows[i]["open_time"]).total_seconds() >= dur:
            return i
    return None


def _l1_eval(rows: list[dict], idx: int, iv: str) -> dict | None:
    """对 `rows[idx]` 做单周期价量粗筛：达标返回 {dir, chg_pct, vol_ratio}，否则 None。

    口径：`|chg| >= PRICE_THR[iv]`（收盘价 vs 前一根收盘价）且 `vol_ratio >= VOL_RATIO_THR`
    （成交额 vs 前 `LOOKBACK_BARS_MAIN` 根均值）。与 `backtest_scan_scenarios.py`
    的 `scan_symbol` 逐根判定同口径（该回测只在已收盘历史条上迭代）。
    """
    if idx < LOOKBACK_BARS_MAIN:
        return None
    closes = [float(r["close_px"]) for r in rows]
    vols = [float(r["quote_vol"]) for r in rows]
    prev_close = closes[idx - 1]
    if not prev_close:
        return None
    chg = (closes[idx] - prev_close) / prev_close * 100
    vol_mean = sum(vols[idx - LOOKBACK_BARS_MAIN:idx]) / LOOKBACK_BARS_MAIN
    vol_ratio = vols[idx] / vol_mean if vol_mean else 0.0
    if abs(chg) < PRICE_THR[iv] or vol_ratio < VOL_RATIO_THR:
        return None
    return {"dir": "up" if chg > 0 else "down", "chg_pct": chg, "vol_ratio": vol_ratio}


def _l1_screen(klines_by_iv: dict[str, list[dict]], now: datetime) -> dict | None:
    """L1 粗筛：单周期异动 + 多周期共振升级。

    新鲜度护栏：最新 K 线 open_time 距今超过 MAX_KLINE_AGE_MIN[iv] 则跳过该周期，
    避免采集停摆时用陈旧数据出假信号。

    **触发根选择（2026-09-22 修 P1 系统性漏检）**：优先最近一根**已收盘**条
    （值稳定 ⇒ 判定可复现），不合格再回退最新（未收盘）条以保持及时性。
    原实现只取 `closes[-1]`，而 `scan_klines` 每 5min 把未收盘条 UPSERT 覆盖
    （同一行 `close_px`/`quote_vol` 随时间内变）⇒ 一根条的「终值可用且仍是最新根」
    窗口仅约 2~5 分钟，而扫描每 15min 一轮、容器重启又不断打乱相位 ⇒ 能否看到
    收盘终值取决于相位。离线量化（6 天 / 280 币）：真异动条 1719 根中 **53.5%
    只有收盘才越阈**，故旧实现存在三到四成的漏检。

    返回 dict 额外带 `bar_idx`（被判定那一根的索引），供调用侧锚定入场/失效位。
    """
    best = None
    best_level = 0
    for iv in ("1h", "15m", "5m"):
        rows = klines_by_iv.get(iv, [])
        if len(rows) < LOOKBACK_BARS_MAIN + 1:
            continue
        if (now - rows[-1]["open_time"]).total_seconds() / 60 > MAX_KLINE_AGE_MIN[iv]:
            continue  # 该周期数据陈旧，不参与判定
        last_closed = _last_closed_idx(rows, iv, now)
        # 候选顺序：已收盘条 → 未收盘条（后者仅在前者未越阈时兜底）
        candidates = [i for i in (last_closed, len(rows) - 1) if i is not None]
        if len(candidates) == 2 and candidates[0] == candidates[1]:
            candidates = candidates[:1]
        for idx in candidates:
            hit = _l1_eval(rows, idx, iv)
            if hit is None:
                continue
            level = LEVEL_RANK[iv]
            if level > best_level:
                best_level = level
                best = {**hit, "iv": iv, "level": level, "bar_idx": idx}
            break
    return best


def _compute_l2(symbol: str, oi_rows: list[dict], funding_map: dict[str, float],
                direction: str, now: datetime) -> dict | None:
    """L2 校验：OI 方向 + 资金费率拥挤度 → 场景判定。

    新鲜度护栏：最新 OI 桶 ts 距今超过 MAX_OI_BUCKET_AGE_MIN 则返回 None（数据陈旧）。
    """
    if len(oi_rows) < OI_RISE_BARS + 1:
        return None
    if (now - oi_rows[-1]["ts"]).total_seconds() / 60 > MAX_OI_BUCKET_AGE_MIN:
        return None  # OI 数据陈旧，不参与判定
    ois = [float(r["oi_usd"]) for r in oi_rows if r.get("oi_usd")]
    if len(ois) < OI_RISE_BARS + 1:
        return None
    oi_chg = (ois[-1] - ois[-1 - OI_RISE_BARS]) / ois[-1 - OI_RISE_BARS] * 100
    # 方向保持二值（与 backtest_scan_scenarios.py 的 oi_dir 口径一致，2026-09-21 已核对），
    # 不引入幅度阈值——否则线上与「P↑OI↑ 唯一稳定正期望」的回测分组口径不一致。
    oi_dir = "up" if oi_chg > 0 else "down"

    # CVD：无数据时写 NULL（未知），**不得** fallback 成某个方向（审计 P1-2：
    # 09-19/09-20 cvd 全为 NULL 时被误判成 'down'，把「无数据」当成了「空头方向」）
    # 审计 P1-3：原实现只把和的**符号**落库（`cvd_dir`），金额从未入库 ⇒ 渲染层
    # 不可能显示幅度，也无法区分「杠杆推涨（OI↑+价↑+现货主动卖）」。
    # 现同时落 `cvd_usd`（净额）与 `cvd_ratio`（净额 / 同窗口成交额）。
    win = oi_rows[-OI_RISE_BARS:] if len(oi_rows) >= OI_RISE_BARS else oi_rows
    cvd_vals = [float(r["cvd_5m_usd"]) for r in win if r.get("cvd_5m_usd") is not None]
    vol_vals = [float(r["vol_5m_usd"]) for r in win if r.get("vol_5m_usd") is not None]
    cvd_sum = sum(cvd_vals) if cvd_vals else None
    if cvd_sum is None:
        cvd_dir = None
    else:
        cvd_dir = "up" if cvd_sum > 0 else "down" if cvd_sum < 0 else None
    vol_sum = sum(vol_vals) if vol_vals else None
    cvd_ratio = (cvd_sum / vol_sum) if (cvd_sum is not None and vol_sum) else None

    fr = _lookup_funding(funding_map, symbol)
    scenario = f"S{1 if oi_dir=='up' and direction=='up' else 2 if oi_dir=='up' and direction=='down' else 3 if oi_dir=='down' and direction=='up' else 4}"
    return {
        "oi_dir": oi_dir,
        "oi_chg_pct": oi_chg,
        "cvd_dir": cvd_dir,
        "cvd_usd": cvd_sum,
        "cvd_ratio": cvd_ratio,
        "funding_rate": fr,
        "scenario": scenario,
    }


def _symbol_fresh(sym: str, klines_by_iv: dict[str, list[dict]],
                  oi_rows: list[dict], now: datetime) -> bool:
    """该币数据新鲜度总检：任一周期最新 K 线或最新 OI 桶陈旧即视为不新鲜。

    供主池扫描做陈旧统计与提前跳过（L1/L2 内还有各自的兜底护栏）。
    """
    for iv, max_age in MAX_KLINE_AGE_MIN.items():
        rows = klines_by_iv.get(iv, [])
        if rows and (now - rows[-1]["open_time"]).total_seconds() / 60 > max_age:
            return False
    if oi_rows and (now - oi_rows[-1]["ts"]).total_seconds() / 60 > MAX_OI_BUCKET_AGE_MIN:
        return False
    return True


def _in_cooldown_main(conn, symbol: str, cooldown_h: float) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM biz.scan_signal WHERE symbol=%s AND pool='main' "
            "AND created_at > NOW() - make_interval(hours => (%s)::int) LIMIT 1",
            (symbol, cooldown_h),
        )
        return cur.fetchone() is not None


def _atr_stop_pct(bars: list[dict], ref_px: float) -> float | None:
    """失效位幅度（%）：`STOP_ATR_MULT × ATR(STOP_ATR_PERIOD)` / 参考价，夹在带内。

    `bars` 需含 `high_px` / `low_px` / `close_px`（按时间升序，最后一根为触发条）。
    数据不足 `STOP_ATR_PERIOD + 1` 根时返回 None —— **不落库也不兜底**，渲染层
    按「无失效位」显示（与费率/共振的 n/a 口径一致：不知道就别说）。
    """
    if ref_px <= 0 or len(bars) < STOP_ATR_PERIOD + 1:
        return None
    win = bars[-(STOP_ATR_PERIOD + 1):]
    trs = []
    for prev, cur in zip(win, win[1:]):
        h, l, pc = float(cur["high_px"]), float(cur["low_px"]), float(prev["close_px"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs) / len(trs)
    pct = STOP_ATR_MULT * atr / ref_px * 100
    return max(STOP_PCT_MIN, min(STOP_PCT_MAX, pct))


# ── 流动性闸门（工单 SCAN-LIQ-FILTER-001）──────────────────────────
_LIQ_TABLE_READY = False


def _ensure_liq_filter_table(conn) -> None:
    """惰性建 `biz.scan_liq_filter_log`（幂等；进程内只建一次）。

    工单 §4 只列 `scan_daemon.py` 一个生产文件 ⇒ 不另编迁移，靠本函数自愈建表
    （与 `db_stats._ensure_research_tables` 同模式）。DDL 后立即 commit，避免
    `AccessExclusiveLock` 挂到主池后续写事务上。
    """
    global _LIQ_TABLE_READY
    if _LIQ_TABLE_READY:
        return
    with conn.cursor() as cur:
        cur.execute(LIQ_FILTER_DDL)
        cur.execute(LIQ_FILTER_INDEX_DDL)
        cur.execute(LIQ_FILTER_ALTER_VOL7D_DDL)   # 旧表补 vol7d_usd 列（幂等）
        cur.execute(DEPTH_LOG_DDL)                # 阶段 D：深度采集影子表（幂等）
        cur.execute(DEPTH_LOG_INDEX_DDL)
        cur.execute(DEPTH_LOG_ALTER_COV_DDL)      # 旧表补覆盖半径列（幂等）
    conn.commit()
    _LIQ_TABLE_READY = True


def _aggregate_depth(data: dict, pct: float = DEPTH_RANGE_PCT) -> dict | None:
    """把 Binance `/fapi/v1/depth` 响应聚合为 ±pct 单侧挂单 USD（纯函数，可离线单测）。

    * mid = (best_bid + best_ask) / 2；spread_bp = (ask−bid)/mid × 1e4（B8 价差
      半边在**实时侧**顺手补上——CG 快照无 best bid/ask）；
    * d_ask = price ≤ mid×(1+pct) 的 asks 的 price×qty 之和；d_bid 对称（≥，含边界）；
    * cov_ask_pct / cov_bid_pct = 最远档位距 mid 的百分比——**实际覆盖半径**。
      REST depth 档位有限，大币 ±1% 根本采不满 ⇒ 深度值必须配覆盖半径一起读
      （cov < pct 时 d 是「到可达处为止」的累计，不是真 ±pct 全量）；
    * 档位缺失 / best 价非正 / ask ≤ bid（交叉盘口）⇒ None（数据不可信，宁缺毋假）。
    """
    try:
        bids = [(float(p), float(q)) for p, q in (data.get("bids") or [])]
        asks = [(float(p), float(q)) for p, q in (data.get("asks") or [])]
    except (TypeError, ValueError):
        return None
    if not bids or not asks:
        return None
    best_bid, best_ask = bids[0][0], asks[0][0]
    if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
        return None
    mid = (best_bid + best_ask) / 2
    return {
        "mid": mid,
        "spread_bp": (best_ask - best_bid) / mid * 1e4,
        "d_ask": sum(p * q for p, q in asks if p <= mid * (1 + pct)),
        "d_bid": sum(p * q for p, q in bids if p >= mid * (1 - pct)),
        "cov_ask_pct": (asks[-1][0] - mid) / mid * 100,
        "cov_bid_pct": (mid - bids[-1][0]) / mid * 100,
        "levels": len(bids) + len(asks),
    }


def _capture_depths(conn, symbols: list[str], now: datetime, pool: str = "main") -> int:
    """信号时刻逐币拉盘口并落 `biz.scan_depth_log`（纯影子，异常绝不外抛）。

    返回成功写入的行数。单个币失败记 status='error' 行（err 摘要），
    全局失败（如网络不可达）记 stderr 后放弃本轮——采集永不拖垮扫描。
    """
    if not symbols:
        return 0
    rows: list[tuple] = []
    for sym in symbols:
        try:
            raw = _http_get(f"{FAPI_BASE}/fapi/v1/depth",
                            {"symbol": sym, "limit": DEPTH_LIMIT})
            agg = _aggregate_depth(raw) if isinstance(raw, dict) else None
            if agg is None:
                rows.append((now, sym, pool, None, None, None, None, None, None,
                             None, "empty", None))
            else:
                rows.append((now, sym, pool,
                             round(agg["mid"], 8), round(agg["spread_bp"], 3),
                             round(agg["d_ask"], 2), round(agg["d_bid"], 2),
                             round(agg["cov_ask_pct"], 4), round(agg["cov_bid_pct"], 4),
                             agg["levels"], "ok", None))
        except Exception as e:  # noqa: BLE001 —— 采集失败只记录，绝不外抛
            rows.append((now, sym, pool, None, None, None, None, None, None,
                         None, "error", str(e)[:200]))
    written = 0
    try:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO biz.scan_depth_log "
                "(captured_at, symbol, pool, mid_price, spread_bp, "
                " d_ask_1pct, d_bid_1pct, cov_ask_pct, cov_bid_pct, levels, "
                " status, err) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                rows,
            )
        conn.commit()
        written = len(rows)
    except Exception as e:  # noqa: BLE001 —— 写库失败放弃本轮采集（已 rollback）
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        print(f"[scan_daemon][depth_capture] 落库失败放弃本轮（{len(rows)} 条）：{e}",
              file=sys.stderr)
    return written


def _sum_vol24_from_klines(by_iv: dict[str, list[dict]]) -> float | None:
    """近 24h USD 成交额 = 近 1 天 1h 条 `quote_vol` 求和。

    主池已加载近 1 天全周期 K 线（`by_sym_k`）⇒ 零新查询。无 1h 条 → None。

    ⚠️ 2026-09-30 起**本值仅作记录，不参与判定**（见 `LIQ_MIN_QUOTE_VOL_7D_USD`
    注释）：当前 24h 含脉冲，会被一波流当天放量骗过，也会在清淡日误杀大币。
    """
    bars = by_iv.get("1h") or []
    if not bars:
        return None
    return sum(float(b.get("quote_vol") or 0) for b in bars)


def _oi_notional(oi_rows: list[dict], now: datetime) -> tuple[float | None, float | None]:
    """OI 名义价值（USD）与最新桶年龄（分钟）。

    `oi_rows` 已按 ts 升序（`task_scan_main_pool` 的查询 `ORDER BY symbol, ts`）。
    采集侧 `oi_usd` **已是「张数 × 标记价」的 USD 名义价值**；无有效值 → (None, None)。
    """
    if not oi_rows:
        return None, None
    latest = oi_rows[-1]
    oi = latest.get("oi_usd")
    if oi is None:
        return None, None
    ts = latest.get("ts")
    age = (now - ts).total_seconds() / 60 if ts is not None else None
    return float(oi), age


# 常态成交额缓存（进程内 TTL）：`{ts: datetime, map: {symbol: vol7d_avg}}`
_VOL7D_CACHE: dict = {"ts": None, "map": {}}


def _load_vol7d_avg(conn, symbols: list[str], ttl_min: float = LIQ_VOL7D_CACHE_TTL_MIN,
                    days: int = LIQ_VOL7D_DAYS) -> dict[str, float]:
    """池内各币「过去 N 天日均成交额」（USD/天），带进程内 TTL 缓存。

    与 `_sum_vol24_from_klines` 的分工：本值**用于判定**（常态流动性），后者仅记录。
    成本：主池只加载近 1 天 K 线，N 天须另行聚合；常态值变化慢 ⇒ TTL 缓存避免每轮
    重扫 49k+ 行。缓存 miss 时一次 GROUP BY 拿全池，非逐币查询。
    """
    now = datetime.now(timezone.utc)
    ts = _VOL7D_CACHE.get("ts")
    if ts is not None and (now - ts).total_seconds() / 60 < ttl_min:
        return _VOL7D_CACHE["map"]
    out: dict[str, float] = {}
    if symbols:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT symbol, SUM(quote_vol) / %s AS vol_avg "
                "FROM biz.asset_klines "
                "WHERE interval = '1h' AND open_time >= now() - (%s * interval '1 day') "
                "  AND symbol = ANY(%s) "
                "GROUP BY symbol",
                (days, days, list(symbols)),
            )
            for r in cur.fetchall():
                if r.get("vol_avg") is not None:
                    out[r["symbol"]] = float(r["vol_avg"])
    _VOL7D_CACHE["ts"] = now
    _VOL7D_CACHE["map"] = out
    return out


def _liq_verdict(vol7d_usd: float | None, oi_usd: float | None,
                 oi_age_min: float | None) -> tuple[str, str]:
    """流动性闸门判定（纯函数，可离线单测）。返回 `(verdict, reason)`。

    * `unknown` —— 常态成交额缺失 / OI 快照缺失或超龄（与 `LIQ_OI_MAX_AGE_MIN` 同口径）
      ⇒ **默认放行**并打标（避免系统未成熟时误杀、避免静默吞信号）；
    * `low`     —— **7 天常态日均**成交额 `< LIQ_MIN_QUOTE_VOL_7D_USD` **或** OI 名义价值
      `< LIQ_MIN_OI_USD`（二元剔除；不加权、不降权）；
    * `pass`    —— 两口径均达标。
    """
    if vol7d_usd is None:
        return "unknown", "vol7d_missing"
    if oi_usd is None or oi_age_min is None:
        return "unknown", "oi_missing"
    if oi_age_min > LIQ_OI_MAX_AGE_MIN:
        return "unknown", "oi_stale"
    if vol7d_usd < LIQ_MIN_QUOTE_VOL_7D_USD:
        return "low", "vol7d_below"
    if oi_usd < LIQ_MIN_OI_USD:
        return "low", "oi_below"
    return "pass", "ok"


def _pctl(vals: list[float], q: float) -> float | None:
    """线性插值分位数（q∈[0,1]）；空样本 → None（影子期分位分布用）。"""
    v = sorted(float(x) for x in vals if x is not None)
    if not v:
        return None
    if len(v) == 1:
        return v[0]
    pos = (len(v) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def task_scan_main_pool(cooldown_h: float = 6.0) -> dict:
    """主池扫描（单轮）。"""
    with _db() as conn:
        regime = _build_regime(conn)

        # 最近 1 天 K 线
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT symbol, interval, open_time, high_px, low_px, close_px, quote_vol "
                "FROM biz.asset_klines WHERE open_time >= NOW() - INTERVAL '1 day' "
                "ORDER BY symbol, interval, open_time"
            )
            k_rows = cur.fetchall()

        by_sym_k: dict[str, dict[str, list[dict]]] = {}
        for r in k_rows:
            by_sym_k.setdefault(r["symbol"], {}).setdefault(r["interval"], []).append(r)

        # OI/CVD 近 3h（只取实时 5m 采样：1h 历史回填行会污染「近 2 桶 OI 变化」的计算）
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT symbol, ts, oi_usd, cvd_5m_usd, vol_5m_usd FROM biz.oi_cvd_snapshot "
                "WHERE source='realtime' AND ts >= NOW() - INTERVAL '3 hours' "
                "ORDER BY symbol, ts"
            )
            oi_rows = cur.fetchall()
        by_sym_oi: dict[str, list[dict]] = {}
        for r in oi_rows:
            by_sym_oi.setdefault(r["symbol"], []).append(r)

        funding_map = _load_funding_map(conn)
        _ensure_liq_filter_table(conn)

        now = datetime.now(timezone.utc)
        signals: list[tuple] = []
        filtered_rows: list[tuple] = []
        liq_stats = {"pass": 0, "low": 0, "unknown": 0}
        vol7d_samples: list[float] = []
        depth_syms: set[str] = set()
        # 常态成交额：整池一次聚合 + TTL 缓存（逐币查会把主池轮次拖垮）
        vol7d_map = _load_vol7d_avg(conn, list(by_sym_k.keys()))
        stale_symbols = 0
        for sym in sorted(by_sym_k):
            # 新鲜度护栏：数据陈旧直接跳过（防采集停摆时用旧数据出假信号）
            if not _symbol_fresh(sym, by_sym_k[sym], by_sym_oi.get(sym, []), now):
                stale_symbols += 1
                continue
            l1 = _l1_screen(by_sym_k[sym], now)
            if not l1 or l1["level"] < 2:
                continue
            if cooldown_h > 0 and _in_cooldown_main(conn, sym, cooldown_h):
                continue
            l2 = _compute_l2(sym, by_sym_oi.get(sym, []), funding_map, l1["dir"], now)
            if not l2:
                continue

            direction = l1["dir"]
            # 多空**对称**通道（审计 P1-1）：原实现 down 最高只能到 medium，而
            # `_load_alert_candidates` 只要 high ⇒ 做空通道数学上不可达、下跌行情
            # 一封邮件都收不到。S3（价跌 + OI 增 = 空头扎实）与 S1 同构，同样可达 high。
            if direction == "up" and l2["oi_dir"] == "up":
                confidence = "high" if regime["long_fav"] else "medium"
            elif direction == "up":
                confidence = "medium"
            elif l2["oi_dir"] == "up":
                confidence = "high" if regime["short_fav"] else "medium"
            else:
                confidence = "medium" if regime["short_fav"] else "low"

            # ── 流动性闸门（工单 SCAN-LIQ-FILTER-001，阶段 A 影子）──
            # 位置：L1+L2 通过、写 `scan_signal` 之前 ⇒ 影子统计的分母 = 「本会入池的
            # 信号」。**不放在字面的 801-815 行（`_l1_eval` 价量判定）之前**：那会把
            # 大量永不触发的币、以及冷却跳过的币一并计入，令「剔除比例」失真（工单
            # §2.1 的落点按意图理解为「入池前」，非 `_l1_eval` 之内）。
            # 阶段 A：`LIQ_FILTER_ENABLED=False` ⇒ 只记录不拦截；阶段 B 才 `continue`。
            vol24 = _sum_vol24_from_klines(by_sym_k[sym])   # 仅记录（含脉冲）
            vol7d = vol7d_map.get(sym)                      # 判定用（常态）
            oi_usd, oi_age = _oi_notional(by_sym_oi.get(sym, []), now)
            liq_v, liq_reason = _liq_verdict(vol7d, oi_usd, oi_age)
            liq_stats[liq_v] += 1
            depth_syms.add(sym)      # 阶段 D：被评估过的触发币 ⇒ 信号时刻盘口采集对象
            if vol7d is not None:
                vol7d_samples.append(vol7d)
            if liq_v == "low":
                filtered_rows.append((
                    now, sym, l1["iv"], direction, l2["scenario"],
                    round(l1["chg_pct"], 4), round(l1["vol_ratio"], 4), l1["level"],
                    None if vol24 is None else round(vol24, 2),
                    None if vol7d is None else round(vol7d, 2),
                    None if oi_usd is None else round(oi_usd, 2),
                    None if oi_age is None else round(oi_age, 2),
                    liq_v, liq_reason, LIQ_FILTER_ENABLED,
                ))
                if LIQ_FILTER_ENABLED:
                    continue

            ctx_tags = regime["tags"] + [f"lv{l1['level']}_{l1['iv']}"]
            # 入场/失效位（审计 P2-4：表里有 trigger_price / stop_loss_pct，但主池
            # 52 条告警 100% 为空 —— 属**生产者从未计算**）。
            # 入场 = **被 L1 判定那一根**的收盘价（`l1["bar_idx"]`，多为已收盘条；
            # 见 `_l1_screen` 的触发根选择注释）；失效 = 2×ATR(STOP_ATR_PERIOD) 夹在
            # [STOP_PCT_MIN, STOP_PCT_MAX] 带内（值见常量注释，文案用 STOP_BAND_TXT）
            # （工单 P2-4：原「近 21 根反向极值」幅度不可用，实测 -11.97% 配 +4.69%
            #  涨幅 ⇒ 风险回报倒挂；窄幅盘整时又会紧到 0.3% 被噪音打掉）。
            # ⚠️ ATR 窗口必须截断到该根（`bars[:bar_idx+1]`），否则「判定的根」与
            #    「算 ATR 的根」不一致（原实现两者都写死 `bars[-1]` 才侥幸自洽）。
            trig_px = brk_px = stop_pct = None
            bars = by_sym_k[sym].get(l1["iv"]) or []
            if l1.get("bar_idx") is not None and l1["bar_idx"] < len(bars):
                bar = bars[l1["bar_idx"]]
                trig_px = float(bar["close_px"])
                stop_pct = _atr_stop_pct(bars[:l1["bar_idx"] + 1], trig_px)
                # 延续确认位（迁移 fix_061）：触发根的**方向侧极值**，与 trigger_price
                # 取同一根。该根可能是未收盘条（回退分支）⇒ 极值是「截至信号时刻」的
                # 运行极值，无未来信息；又因 high ≥ close ≥ low，该位恒在入场价的正确
                # 一侧（做多在价上、做空在价下）⇒ 不会出现「一建仓就已确认」。
                brk_px = float(bar["high_px"] if direction == "up" else bar["low_px"])
            signals.append((
                now, sym, l2["scenario"], l1["iv"], direction, round(l1["chg_pct"], 2),
                "up" if l1["vol_ratio"] >= VOL_RATIO_THR else "flat",
                round(l1["vol_ratio"], 2), l2["oi_dir"], round(l2["oi_chg_pct"], 2),
                l2["cvd_dir"], l2["funding_rate"], confidence, ctx_tags,
                None if l2["cvd_usd"] is None else round(l2["cvd_usd"], 2),
                None if l2["cvd_ratio"] is None else round(l2["cvd_ratio"], 6),
                None if trig_px is None else round(trig_px, 8),
                None if stop_pct is None else round(stop_pct, 3),
                None if brk_px is None else round(brk_px, 8),
            ))

        if signals:
            insert_sql = """
                INSERT INTO biz.scan_signal
                    (signal_ts, symbol, pool, scenario, timeframe, p_dir, price_chg_pct,
                     vol_state, vol_ratio, oi_dir, oi_chg_pct, cvd_dir, funding_rate,
                     confidence, context_tags, cvd_usd, cvd_ratio, trigger_price,
                     stop_loss_pct, breakout_px, status)
                VALUES (%s,%s,'main',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active')
            """
            with conn.cursor() as cur:
                cur.executemany(insert_sql, signals)
        if filtered_rows:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO biz.scan_liq_filter_log "
                    "(filtered_at, symbol, timeframe, direction, scenario, price_chg_pct, "
                    " vol_ratio, l1_level, vol24_usd, vol7d_usd, oi_usd, oi_age_min, "
                    " verdict, reason, enforced) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    filtered_rows,
                )
        conn.commit()

        # ── 盘口深度采集（SCAN-LIQ-DEPTH-001 阶段 D，纯影子）──
        # 位置：信号/过滤日志 commit **之后** ⇒ 采集失败/延迟零影响主链路；
        # 对象 = 本轮全部被评估币（含 low 被剔的）⇒ 攒「low 组 vs pass 组」的
        # 异动时刻深度对照。去重 set，逐币一次 fapi 调用（weight=2，全局限频兜底）。
        if DEPTH_CAPTURE_ENABLED and depth_syms:
            n_depth = _capture_depths(conn, sorted(depth_syms), now)
            if n_depth:
                print(f"[scan_daemon][depth_capture] 采集 {n_depth} 币盘口（±1% 单侧 + 价差）")

    total = len(by_sym_k)
    if total and stale_symbols / total > 0.2:
        print(f"[scan_daemon][main_pool] ⚠️ {stale_symbols}/{total} 币数据陈旧，"
              f"疑似采集停摆，本轮信号不完整", file=sys.stderr)

    # 影子期统计（工单 §3 IN-2 / §5②）：被剔除比例 / unknown 占比 / vol24 分位分布。
    # 走现有日志通道，不加新面板。阶段 A 只记录，不改信号产生与推送行为。
    evaluated = sum(liq_stats.values())
    if evaluated:
        low_pct = liq_stats["low"] / evaluated * 100
        unk_pct = liq_stats["unknown"] / evaluated * 100
        p10 = _pctl(vol7d_samples, 0.10)
        p50 = _pctl(vol7d_samples, 0.50)
        p90 = _pctl(vol7d_samples, 0.90)
        print(f"[scan_daemon][liq_filter] {'拦截' if LIQ_FILTER_ENABLED else '影子'}"
              f"：评估 {evaluated} 条 · low {liq_stats['low']}（{low_pct:.1f}%）· "
              f"unknown {liq_stats['unknown']}（{unk_pct:.1f}%）· pass {liq_stats['pass']} · "
              f"落桶 {len(filtered_rows)} 条 · vol7d 常态日均分位 "
              f"p10/p50/p90 = {_fmt_usd_abs(p10)}/{_fmt_usd_abs(p50)}/{_fmt_usd_abs(p90)}")

    return {"regime_tags": regime["tags"], "symbols_checked": total,
            "stale_skipped": stale_symbols, "signals": len(signals),
            "liq_evaluated": evaluated, "liq_low": liq_stats["low"],
            "liq_unknown": liq_stats["unknown"], "liq_filtered": len(filtered_rows)}


# ═══════════════════════════════════════════════════════════════
#  任务 4：蓄势池扫描（30 分钟）
# ═══════════════════════════════════════════════════════════════

PRICE_QUIET_THR = 1.5
VOL_CAP_RATIO = 1.5
OI_HOURS = 12
OI_RISE_RATIO = 0.7
OI_CUM_CHG_PCT = 5.0
BRK_VOL_RATIO = 3.0
LOOKBACK_BARS_ACC = 20
# ACC 冷却小时：同币已有 active ACC 信号且在冷却期内则不再重复入池。
# 审计 §12.1-5：原先每轮无条件 INSERT，实测 807 行只有 123 个不同币（6.6× 重复，
# JUPUSDT×26 / BNBUSDT×20），既稀释统计又让「蓄势中」的币被反复推送。
ACC_COOLDOWN_H = 24
# BRK 候选窗口：近 N 天内 active 的 ACC 信号才有资格升级突破
ACC_BRK_CANDIDATE_DAYS = 7


def _detect_acc(symbol: str, oi_hourly: list[dict], k1h: list[dict],
                funding_map: dict[str, float], now: datetime) -> dict | None:
    if len(oi_hourly) < OI_HOURS:
        return None
    # 新鲜度护栏：1h K 线或小时聚合 OI 陈旧则跳过
    if k1h and (now - k1h[-1]["open_time"]).total_seconds() / 60 > MAX_KLINE_AGE_MIN["1h"]:
        return None
    if oi_hourly and (now - oi_hourly[-1]["h"]).total_seconds() / 60 > MAX_OI_ACC_AGE_MIN:
        return None
    if len(k1h) >= 2:
        chg1h = (k1h[-1]["close_px"] - k1h[-2]["close_px"]) / k1h[-2]["close_px"] * 100
        if abs(chg1h) >= PRICE_QUIET_THR:
            return None
    else:
        chg1h = None

    vols = [float(k["quote_vol"] or 0) for k in k1h]
    if len(vols) >= LOOKBACK_BARS_ACC + 1:
        vol_mean = sum(vols[-(LOOKBACK_BARS_ACC + 1):-1]) / LOOKBACK_BARS_ACC
        vol_ratio = vols[-1] / vol_mean if vol_mean else 0.0
        if vol_mean and vol_ratio >= VOL_CAP_RATIO:
            return None
    else:
        vol_ratio = None

    ois = [float(o["oi"]) for o in oi_hourly if o.get("oi") is not None]
    if len(ois) < OI_HOURS:
        return None
    rising = sum(1 for i in range(1, len(ois)) if ois[i] > ois[i - 1]) / (len(ois) - 1)
    cum_chg = (ois[-1] - ois[0]) / ois[0] * 100 if ois[0] else 0.0
    if rising < OI_RISE_RATIO or cum_chg <= OI_CUM_CHG_PCT:
        return None

    fr = _lookup_funding(funding_map, symbol)
    if fr is not None:
        if fr <= 0.0001:
            fund_label = "OI↑+费率偏低/负：偏逼空潜力"
        elif fr >= 0.0005:
            fund_label = "OI↑+费率偏高：警惕多头派发"
        else:
            fund_label = "OI↑+费率中性：多空均衡吸筹"
    else:
        fund_label = "费率无数据"
    return {"chg1h": chg1h, "vol_ratio": vol_ratio,
            "oi_rise_ratio": rising * 100, "oi_cum_chg": cum_chg, "fund_label": fund_label}


def _detect_brk(k1h: list[dict], acc_range: tuple[float, float], now: datetime,
                max_age_min: float | None = None) -> dict | None:
    if len(k1h) < LOOKBACK_BARS_ACC + 1:
        return None
    # 传进来的必须是**已收盘**的 1h 条（见 task_scan_accumulation），其年龄天然比
    # 未收盘条多 0~60 分钟 ⇒ 阈值放宽一个周期，否则每小时前 40 分钟会误判「陈旧」。
    age_limit = MAX_KLINE_AGE_MIN["1h"] if max_age_min is None else max_age_min
    if (now - k1h[-1]["open_time"]).total_seconds() / 60 > age_limit:
        return None  # 数据陈旧，不参与突破判定
    vols = [float(k["quote_vol"] or 0) for k in k1h]
    vol_mean = sum(vols[-(LOOKBACK_BARS_ACC + 1):-1]) / LOOKBACK_BARS_ACC
    if not vol_mean:
        return None
    vol_ratio = vols[-1] / vol_mean
    if vol_ratio < BRK_VOL_RATIO:
        return None
    lo, hi = acc_range
    close = float(k1h[-1]["close_px"])
    if close > hi:
        return {"dir": "up", "vol_ratio": vol_ratio, "break_px": close}
    if close < lo:
        return {"dir": "down", "vol_ratio": vol_ratio, "break_px": close}
    return None


def task_scan_accumulation() -> dict:
    """蓄势池 ACC/BRK 扫描（单轮）。"""
    with _db() as conn:
        # NEW-A（审计_9币盘面告警邮件_2026-09-27 §二）：BRK 需与主池同口径接入 L0 市场
        # 环境（原实现硬编码 `"high"` 绕过 regime，见下方 BRK 分支注释）。
        regime = _build_regime(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 此处**刻意不过滤 source**（与新鲜度判断、主池 OI 变化不同）：
            # 蓄势池 ACC 需要「连续 ≥12 个小时桶」，而实时 5m 采样在停摆/部署窗口
            # 会断行，1h 回填行正好补上这些小时桶（同一小时两者 OI 值相近，
            # AVG 混合误差可接受）。过滤掉 backfill 会让停摆后 ACC 长时间凑不满桶。
            cur.execute(
                "SELECT symbol, date_trunc('hour', ts) AS h, AVG(oi_usd) AS oi "
                "FROM biz.oi_cvd_snapshot WHERE ts >= NOW() - INTERVAL '13 hours' "
                "GROUP BY symbol, date_trunc('hour', ts) ORDER BY symbol, h"
            )
            oi_rows = cur.fetchall()
        by_sym_oi: dict[str, list[dict]] = {}
        for r in oi_rows:
            by_sym_oi.setdefault(r["symbol"], []).append(r)

        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT symbol, open_time, high_px, low_px, close_px, quote_vol "
                "FROM biz.asset_klines "
                "WHERE interval='1h' AND open_time >= NOW() - INTERVAL '1 day' "
                "ORDER BY symbol, open_time"
            )
            k_rows = cur.fetchall()
        by_sym_k: dict[str, list[dict]] = {}
        for r in k_rows:
            by_sym_k.setdefault(r["symbol"], []).append(r)

        funding_map = _load_funding_map(conn)

        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # BRK 候选：近 ACC_BRK_CANDIDATE_DAYS 天内 active 的 ACC 信号
            cur.execute(
                "SELECT symbol FROM biz.scan_signal WHERE pool='accumulation' "
                "AND scenario='ACC' AND status='active' "
                "AND created_at > NOW() - make_interval(days => (%s)::int)",
                (ACC_BRK_CANDIDATE_DAYS,),
            )
            acc_symbols = {r["symbol"] for r in cur.fetchall()}
            # ACC 冷却：冷却期内已有 active ACC 的币不再重复入池（审计 §12.1-5）
            cur.execute(
                "SELECT DISTINCT symbol FROM biz.scan_signal WHERE pool='accumulation' "
                "AND scenario='ACC' AND status='active' "
                "AND created_at > NOW() - make_interval(hours => (%s)::int)",
                (ACC_COOLDOWN_H,),
            )
            acc_cooldown = {r["symbol"] for r in cur.fetchall()}
            # BRK 已判决过的（symbol, 触发条 open_time）（工单 P2-7）：周期 1800s 而
            # 「已收盘条」从收盘到不再是 closed[-1] 的窗口是 3600s ⇒ 同一根条会被
            # 连续两轮判定（09:00 轮与 09:30 轮都以 08:00 根为 closed[-1]），
            # biz.scan_signal 对 BRK 无唯一约束 ⇒ 同一突破插 2 行（告警层 12h 冷却
            # 兜底不会重复发信，但库与统计重复）。用 context_tags 里的
            # `bar=<open_time>` 标签做**精确**去重（不按时间窗近似）。
            cur.execute(
                "SELECT symbol, tag FROM biz.scan_signal s, "
                "LATERAL unnest(s.context_tags) AS tag "
                "WHERE s.scenario='BRK' AND s.signal_ts > NOW() - INTERVAL '3 hours' "
                "AND left(tag, 4) = 'bar='"
            )
            brk_done: dict[str, set[str]] = {}
            for r in cur.fetchall():
                brk_done.setdefault(r["symbol"], set()).add(r["tag"])

        now = datetime.now(timezone.utc)
        signals: list[tuple] = []
        acc_skipped_cooldown = 0
        brk_dup_skipped = 0
        for sym in sorted(by_sym_oi):
            if sym in acc_cooldown:
                acc_skipped_cooldown += 1
                continue
            acc = _detect_acc(sym, by_sym_oi[sym], by_sym_k.get(sym, []), funding_map, now)
            if not acc:
                continue
            tags = [f"oi_rise={acc['oi_rise_ratio']:.0f}%", f"oi_cum={acc['oi_cum_chg']:.1f}%",
                    acc["fund_label"]]
            # ⚠️ 占位符数量必须与下面 accumulation 的 INSERT 严格一致（AST 已核对）：
            # 末三位依次是 trigger_price / stop_loss_pct / breakout_px，ACC 三者皆 None
            # —— ACC 是「区间内蓄势、无方向」，既无入场位也无延续确认位（不进
            # confirm_signals 的样本集）。此前 tuple 少一个元素（15 vs 16），
            # 只要有一轮同时出现 ACC 候选，executemany 就会抛「占位符不匹配」而整批失败。
            signals.append((now, sym, "accumulation", "ACC", "1h", "flat",
                            acc["chg1h"] or 0, "flat", acc["vol_ratio"] or 0.0,
                            "up", acc["oi_cum_chg"], _lookup_funding(funding_map, sym), "medium",
                            tags, None, None, None, "active"))

        for sym in sorted(acc_symbols):
            k1h = by_sym_k.get(sym, [])
            # 审计 P1-4：BRK 通道从未产出（全表 `scenario='BRK'` 0 行）源于两处**不可达**：
            #   ① 区间极值原先把触发条本身也算进去（`k1h[-(OI_HOURS+1):]`），于是
            #      `close > hi` / `close < lo` 数学上恒假 —— close 正是取极值的同一集合成员；
            #   ② 库里的最后一根 1h 是**未收盘的当前小时**（实测 08:09 时 open_time=08:00）。
            #      其 quote_vol 只累积了该小时的一部分 ⇒ 同一根 K 线在不同时刻判定结果
            #      不同、**不可复现**（实测未收盘条 vol_ratio 随采样分钟漂移：min 0.194 /
            #      中位 0.789 / max 8.263，既有 < 1 也有 > 3）。工单 DOC-1 更正：此前
            #      「125 币最高 0.93 ⇒ BRK_VOL_RATIO=3.0 永不可达」是在 08:09（整点后
            #      9 分钟）采样的快照，值随分钟漂移，该论证不成立；正确理由是「不可复现」。
            # 故：只用**已收盘**条，且区间取触发条**之前**的 OI_HOURS 根。
            closed = [k for k in k1h
                      if (now - k["open_time"]).total_seconds() >= INTERVAL_SECONDS["1h"]]
            if len(closed) < OI_HOURS + 1:
                continue
            win = closed[-(OI_HOURS + 1):-1]
            lo = min(float(k["close_px"]) for k in win)
            hi = max(float(k["close_px"]) for k in win)
            brk = _detect_brk(closed, (lo, hi), now,
                              max_age_min=MAX_KLINE_AGE_MIN["1h"] + INTERVAL_SECONDS["1h"] / 60)
            if not brk:
                continue
            brk_stop = _atr_stop_pct(closed, float(brk["break_px"]))
            # P2-7：同一根已收盘条（= closed[-1]）只判决一次
            bar_tag = f"bar={closed[-1]['open_time']:%Y-%m-%dT%H}"
            if bar_tag in brk_done.get(sym, set()):
                brk_dup_skipped += 1
                continue
            # P1-2 复发（审计_9币盘面告警邮件_2026-09-27 §二）：BRK 原先落
            # `price_chg_pct=None` ⇒ 卡片涨幅渲染成 `-`，与失效位并列时「风险回报」无从
            # 评估（本封 9 币里 6 个 BRK 皆如此）。取触发根（已收盘条 closed[-1]）相对
            # 前一根的涨跌幅，与主池「触发根涨跌幅」同口径。
            _prev_c = float(closed[-2]["close_px"]) if len(closed) >= 2 else 0.0
            brk_chg = ((float(closed[-1]["close_px"]) - _prev_c) / _prev_c * 100
                       if _prev_c else None)
            # NEW-A（同审计 §二）：BRK 原先硬编码 `"high"` ⇒ 完全绕过 L0 市场环境，而
            # `_load_alert_candidates` 无条件收 BRK ⇒ 图例「受限方向信号被降级
            # high→medium、告警只取 high ⇒ 该方向本轮不发信」对 BRK 变成假声明（本封
            # 9 币里 6 个 BRK，页头却写「空头环境受限」）。改为与主池同口径：按突破方向
            # 是否顺 regime 决定 high/medium。
            brk_conf = ("high"
                        if (brk["dir"] == "up" and regime["long_fav"])
                        or (brk["dir"] == "down" and regime["short_fav"])
                        else "medium")
            tags = [f"brk_{brk['dir']}", f"vol_x={brk['vol_ratio']:.1f}", bar_tag]
            signals.append((now, sym, "accumulation", "BRK", "1h", brk["dir"],
                            None if brk_chg is None else round(brk_chg, 2),
                            "up" if brk["vol_ratio"] >= VOL_CAP_RATIO else "flat",
                            round(brk["vol_ratio"], 2), None, None,
                            _lookup_funding(funding_map, sym), brk_conf, tags,
                            round(brk["break_px"], 8),
                            # P2-9：BRK 原先只落 trigger_price、不落 stop_loss_pct
                            # ⇒ 卡片有入场价、无失效位。与主池同口径（2×ATR 夹带）。
                            None if brk_stop is None else round(brk_stop, 3),
                            # 延续确认（fix_061）：BRK **本身就是突破事件** —— 它要求
                            # 一根**已收盘** 1h 条的收盘价对前 OI_HOURS 根区间极值
                            # 越位、且量比 ≥ BRK_VOL_RATIO。故不写 active 等确认，
                            # 直接落 confirmed（= 延续已被市场跟随），breakout_px 记
                            # 突破位。若走 confirm_signals，需等**下一根** 1h 收盘越过
                            # 本根突破价，语义上多了 1h 无谓滞后。
                            round(brk["break_px"], 8), "confirmed"))

        if signals:
            insert_sql = """
                INSERT INTO biz.scan_signal
                    (signal_ts, symbol, pool, scenario, timeframe, p_dir, price_chg_pct,
                     vol_state, vol_ratio, oi_dir, oi_chg_pct, funding_rate, confidence,
                     context_tags, trigger_price, stop_loss_pct, breakout_px, status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """
            with conn.cursor() as cur:
                cur.executemany(insert_sql, signals)
        conn.commit()

    acc_count = sum(1 for s in signals if s[2] == 'accumulation' and s[3] == 'ACC')
    brk_count = sum(1 for s in signals if s[2] == 'accumulation' and s[3] == 'BRK')
    return {"oi_symbols": len(by_sym_oi), "ACC": acc_count, "BRK": brk_count,
            "acc_skipped_cooldown": acc_skipped_cooldown,
            "brk_dup_skipped": brk_dup_skipped}


# ═══════════════════════════════════════════════════════════════
#  任务 5：告警监控（5 分钟，错峰 +3min）
# ═══════════════════════════════════════════════════════════════

NEW_WINDOW_MIN = 20
COOLDOWN_H = 12
CATALYST_DAYS = 7
# 催化剂「陈旧」阈值（天，审计 N1）：7 天窗口会把已过期/上周的催化剂也计入共振，
# 稀释新鲜度（实测 BTWUSDT 5 条中 1 条为 09-16、且已 expired）。渲染层对超过本
# 阈值的条数显式标注「含 N 条 >X 天」，让收件人自行打折；**不改窗口本身**
# （窗口语义与 catalyst_signal 对齐，缩短会改变共振口径）。
CATALYST_STALE_DAYS = 3
KOL_DAYS = 7
# 共振消息明细（事件/催化剂/KOL）在卡片内展开的条数上限与单条字符上限。
# 卡片主数字「催化剂N」是**去重后全量**（≤20），明细只留最新 N 条 ⇒ 超出时必须
# 显式标注「共 M 条，仅列最新 N 条」，否则计数与明细不符会被读成漏渲染。
RESONANCE_MSG_MAX = 4
# 单条摘要截断长度：`ai_summary` 实测常有 100~200 字，全量渲染会让多币批次邮件
# 过长（8 币批最多 32 行）。截断而非省略，保证每币都有可判读的实质内容。
RESONANCE_MSG_CHARS = 90
# 「丢信号」检测回溯上限（小时）。**必须有界**：库里存在历史遗留的
# `alerted_at IS NULL` 的 high 行（如 09-16 那次停摆的 8 条），无界查询会让
# 停摆告警被这批陈年行永久钉住 —— 每 6h 去重期一过就再发一封，而当时并没有停摆。
LOST_SIGNAL_LOOKBACK_H = 6
# 跨池互斥窗口（分钟，审计 P1-5）：同币在 main 与 squeeze 两个通道各发一封、口径相反
# （实测 XMR 39min / 龙虾 41min，间隔都 < 60min）。窗口内只发**先到**的那封，后者标
# `alert_suppressed_at` 留痕（**不能**只跳过 —— 主池候选集按 `alerted_at IS NULL` 取，
# 不留下标记的话它会在 20 分钟窗口内反复重试、随后又被「丢信号检测」当异常计数）。
CROSS_POOL_MUTE_MIN = 60
# ── BRK 空头停推（工单 SCAN-BRK-SHORT-OFF-001，2026-10-01）────────────────────
# 依据（设计方案 §8.1.10 只读追查）：BRK 空头已结算 130 笔、24h 净 **−3.353%**、
# 胜率 26.9%，按日聚类 **t=−2.06**（7 个独立日），且**剔最大小时批次（n=38，−2.205%）
# 与同 bar 去重（n=28 bar，−2.535%）后仍为负** —— 本项目迄今唯一 |t|>2 的负面结论。
# 三条结构性缺陷：① `detect_brk` 只有「量比≥3.0 + 破 12h 区间沿」，`oi_dir`/`cvd_dir`
# 恒为 None（246 条 BRK 全为空）；② L0 闸门 `short_fav` 默认 True，**顺周期**放行追跌
# （BTC 跌>0.5% 时 n=94 −3.987%/胜率 18.1%，而唯一不亏的一组 n=20 +0.557% 恰被降级拦掉）；
# ③ 09-23T14 一根 1h K 线 99 币同时破位（占 76%），冷却按符号 ⇒ 全部放行。
#
# 处置 = **影子抑制**（非删除信号、非改判据）：信号照常落库、留痕，只是不进告警邮件，
# 使前向样本继续积累以便复评（解禁判据见工单 §5：≥30 独立日且 ≥50 笔后，
# 须按日 t>0 且净>+0.20% 且剔最大批次仍为正，三条同时满足）。
# **不得**改为任何阈值型修补（如「BTC 跌 >0.5% 就不发空头」）——那是 A3 / regime /
# 方向闸门三次样本内选参翻车的同型（§8.1.10 行动项①）。
# 回滚：本常量置 False 即恢复发信，无 DB 变更、无数据补写。
SUPPRESS_BRK_SHORT = True
# 抑制原因（写入 `alert_suppressed_reason`，供线上核验与复评查询按前缀匹配）。
SUPPRESS_BRK_SHORT_REASON = "BRK空头停推(SCAN-BRK-SHORT-OFF-001)：§8.1.10 负期望证据"
# ── 同质信号合并（工单 SCAN-MERGE-001，2026-10-02）───────────────────────────
# 一次市场级事件被渲染成 N 张独立卡片（实物 09-23T14 一根 1h K 线 92 个 BRK 币同时向下
# 破位 ⇒ 92 张卡片各渲「共振/CVD/OI/开仓依据」）。合并口径（预登记，工单 §2）：
#   * 合并键 = `(bar= 标签, p_dir)`，且 `pool='accumulation' AND scenario='BRK'`
#     （`bar=` 是生产去重已用的同根键，P2-7；方向不同是不同事件；主池无 `bar=` 不合并）；
#   * 阈值 ≥5：线上只读实证 BRK 同根组规模分布**双峰**（n≤4 共 96 组为常态巧合区，
#     n≥5 共 7 组 / 171 行 = 全量告警 20% 为稀有市场事件区），自然断点恰在 5；
#   * **只改渲染层**：`alerted_at`/`detail` 快照/冷却/去重/outcome 全部按币逐条不变，
#     标题与批级摘要仍按币数计数，仅把正文 N 张卡片压成 1 张「市场级事件」卡。
# 回滚：本常量置 0 即恢复逐卡渲染，无 DB 变更、无数据补写。
MERGE_BRK_MIN = 5
# 事件卡内直接列出（按强度降序取前 N）的币数，其余折叠为「+N 币」。
MERGE_BRK_CHIPS = 12
# 历史先验（审计 P2-5）：同场景已告警信号的方向对齐后验。用**中位数 + 胜率 + 样本量**
# 呈现（均值会被 AKEUSDT +147.99% 这类离群值绑架，实测 +24h 均值 +8.79% vs 中位 +3.60%）。
PRIOR_HORIZON_H = 12
PRIOR_LOOKBACK_DAYS = 30
PRIOR_MIN_N = 10
# ── 开仓依据（审计_告警邮件开仓依据缺失_2026-09-28 §三/§四）──────────────────
# 卡片新增「🎯 开仓依据」段：把库里**已有**的条件期望（`biz.scan_edge_bucket` /
# `biz.scan_edge_daily`）搬到读者眼前。根因是邮件只印分布的左半边（中位 + 胜率），
# 右半边（均值 / MFE / 赔率 / 止损率）全藏在库里 ⇒ 理性读者只能读出「别开」。
# 🔴 铁律（§四）：渲染层**不得内置任何统计数字**，只做「按本卡数值查桶 + 印表里的数」。
#    `+6.57%` / P75 这类数字一旦硬编码，市场一变就成谎言且无人发现。
# 桶样本门槛与 `build_scan_edge_report.MIN_BUCKET_N` **同源**（惰性导入校验，见
# `_reason_min_n()`）：低于门槛不出依据行，且**禁止回落全局均值**（那正是「跨币种
# 共享先验」的老毛病）。日报新鲜度：只用最近 N 天内的 `scan_edge_daily` 行。
REASON_LOOKBACK_DAYS = 3
# 参考目标位（同档历史 MFE P75）对应的最小盈亏比：低于它即判「观望」。
# ⚠️ 这是**判定门槛**（非统计数值），随 §3.3「顺风 ≥2 且 RR ≥1.5」口径。
REASON_RR_MIN = 1.5
# 批级「告警量暴增」警示倍数（§八.7：09-23 告警 176 条 = 均值 5.0 倍，当日 avg_24h
# -5.75%、PF 0.26）。⚠️ 真源是 `build_scan_edge_report.ALERT_SURGE_X`，本常量只是
# **模块不可导入时的回退**（渲染层经 `_reason_mod()` 优先取真源，见 _render_batch_summary）。
# 复验 N-8702-F 亦提醒：该警示比的是「日报日」的告警量（最多 3 天前），不是本封批次
# ⇒ 文案显式标「（日报日 YYYY-MM-DD）」，不得让读者读成「本封暴增」。
REASON_ALERT_SURGE_X = 1.5
# 「开仓依据」上下文降级心跳（复验 N-8702-E）：`_load_reason_context` 任何异常/无日报
# 都会使整段静默消失（且图例原先仍宣称有该段）。写一条心跳让降级可观测。
# 该 task 键**不在** STALL_HEARTBEAT_TASKS / HEARTBEAT_MAX_AGE_MIN 内，不会被停摆检测
# 误当任务（同 SHADOW_MARKER_TASK 的处理）。
REASON_HEARTBEAT_TASK = "scan_alert_reason"


def _load_alert_candidates(conn, window_min: int) -> list[dict]:
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            """
            SELECT id, signal_ts, symbol, pool, scenario, timeframe, p_dir, price_chg_pct,
                   vol_ratio, oi_dir, oi_chg_pct, cvd_dir, funding_rate, context_tags,
                   cvd_usd, cvd_ratio, trigger_price, stop_loss_pct, breakout_px, status,
                   -- 复验 P2-N12：渲染层用 `sig.get('confidence').upper()` 出卡片徽章，
                   -- 但本查询原先**没选该列** ⇒ `None` ⇒ 每张卡片渲染出一个**空的红/绿
                   -- 药丸**（实物：09-22 06:46 那封，`<span style='background:#fee2e2…'>
                   -- </span>` 无文本），读者无从判断那是什么。补上该列即恢复原设计文案。
                   confidence
            FROM biz.scan_signal
            WHERE confidence = 'high'
              AND (pool = 'main' OR (pool = 'accumulation' AND scenario = 'BRK'))
              -- ⚠️ 必须含 confirmed（fix_061）：主池/BRK 的 confirmed 是**升格**
              -- （延续已被市场跟随），仍属可动作集合。若这里只筛 active，确认一落地
              -- 这些信号就静默掉出告警 —— 与「突破=质量升格」的语义正好相反。
              AND status IN ('active', 'confirmed')
              AND alerted_at IS NULL
              AND signal_ts > NOW() - make_interval(mins => %s)
            ORDER BY signal_ts DESC
            """,
            (window_min,),
        )
        return cur.fetchall()


def _in_cooldown_alert(conn, symbol: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM biz.scan_signal "
            "WHERE symbol=%s AND confidence='high' AND alerted_at IS NOT NULL "
            "AND alerted_at > NOW() - make_interval(hours => %s) LIMIT 1",
            (symbol, COOLDOWN_H),
        )
        return cur.fetchone() is not None


def _cross_pool_recent(conn, symbols: list[str], pools: tuple[str, ...]) -> set[str]:
    """指定池在跨池互斥窗口内**已告警**的符号集合（审计 P1-5）。

    两个通道的告警都落在 `biz.scan_signal.alerted_at`（squeeze 池判定成功后同样回写），
    故互斥判据单点可查、无需新表。
    """
    if not symbols:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT symbol FROM biz.scan_signal "
            "WHERE symbol = ANY(%s) AND pool = ANY(%s) AND alerted_at IS NOT NULL "
            "AND alerted_at > NOW() - make_interval(mins => %s)",
            (symbols, list(pools), CROSS_POOL_MUTE_MIN))
        return {r[0] for r in cur.fetchall()}


def _is_brk_short(c: dict) -> bool:
    """BRK 空头停推的判定谓词（工单 SCAN-BRK-SHORT-OFF-001）。

    抽成纯函数（不碰 DB / 全局状态）只为满足工单 §4 通道③ 的注入测试，
    并使「单点判定」可被 grep 核验：全仓仅 `task_scan_alert` 一处调用。
    """
    return bool(SUPPRESS_BRK_SHORT
                and c.get("pool") == "accumulation"
                and c.get("scenario") == "BRK"
                and c.get("p_dir") == "down")


def _mark_alert_suppressed(conn, ids: list[int], reason: str) -> None:
    """跨池互斥的**留痕**（不能只跳过）。

    `alert_suppressed_at` 有两个消费点，作用域不同：
      - 「丢信号检测」（`_stall_parts`）用它排除**主池/BRK** 的 high 行；该检测的候选集
        是 `pool='main' OR (pool='accumulation' AND scenario='BRK')`，**不含 squeeze 池**
        ⇒ 对 squeeze 行本就不适用（诊断 §3.2 的口径澄清）。
      - 输出面静默检测（`check_scan_freshness._collect_squeeze_health`）用它把「跨池互斥
        刻意抑制」与「发信分支坏了」区分开 —— 这是它当前更关键的用途。
    """
    if not ids:
        return
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.scan_signal SET alert_suppressed_at = NOW(), "
            "alert_suppressed_reason = %s WHERE id = ANY(%s)", (reason, ids))
    conn.commit()


def _scenario_priors(conn, quadrants: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """同象限（价格方向 × OI 方向）「已告警」信号的方向对齐后验。

    按 (p_dir, oi_dir) 分组而非按 `scenario` 编号：库内混有两套 `scenario` 编码
    （见 `_scenario_label`），同一编号在两套里语义相反，按编号分组会把两类行混进同一桶。

    口径：
      - 样本 = 近 `PRIOR_LOOKBACK_DAYS` 天、`alerted_at IS NOT NULL`、非 invalid 的
        主池信号，且 `signal_ts + 12h` 已过（**不混入未到期行**，同 catalyst_outcome 的教训）；
      - 基线 = `signal_ts` 当时最后一根 1h 收盘价，终点 = `signal_ts+12h` 当时最后一根；
      - 方向对齐收益 = `+pct`（做多）/ `-pct`（做空），胜率 = 对齐收益 > 0 的占比。
    用中位数不用均值：+24h 均值被单点 +147.99% 拉高到 +8.79%，而中位仅 +3.60%。

    ⚠️ 选择偏置：样本限 `alerted_at IS NOT NULL` ⇒ 只覆盖**告警期**，而告警本身依赖
    regime 顺风（实测 P↑OI↑ 象限 31/67 被覆盖，其余象限 0/50）⇒ 正期望是该口径的
    **必然**结果。故渲染层必须显式标注「仅含已告警样本，非无偏基准」，不得当作
    信号质量证据。
    """
    if not quadrants:
        return {}
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            """
            WITH s AS (
                SELECT sg.p_dir, sg.oi_dir,
                       (SELECT k.close_px FROM biz.asset_klines k
                         WHERE k.symbol = sg.symbol AND k.interval = '1h'
                           AND k.open_time <= sg.signal_ts
                         ORDER BY k.open_time DESC LIMIT 1) AS px0,
                       (SELECT k.close_px FROM biz.asset_klines k
                         WHERE k.symbol = sg.symbol AND k.interval = '1h'
                           AND k.open_time <= sg.signal_ts + make_interval(hours => %s)
                         ORDER BY k.open_time DESC LIMIT 1) AS px1
                FROM biz.scan_signal sg
                WHERE sg.pool = 'main' AND sg.alerted_at IS NOT NULL
                  AND sg.status <> 'invalid' AND sg.p_dir IS NOT NULL
                  AND sg.oi_dir IS NOT NULL
                  AND sg.signal_ts > NOW() - make_interval(days => %s)
                  AND sg.signal_ts < NOW() - make_interval(hours => %s)
            )
            SELECT p_dir, oi_dir, px0, px1 FROM s
            WHERE px0 IS NOT NULL AND px1 IS NOT NULL AND px0 <> 0
            """,
            (PRIOR_HORIZON_H, PRIOR_LOOKBACK_DAYS, PRIOR_HORIZON_H))
        rows = cur.fetchall()

    wanted = set(quadrants)
    buckets: dict[tuple[str, str], list[float]] = {}
    for r in rows:
        key = (r["p_dir"], r["oi_dir"])
        if key not in wanted:
            continue
        raw = (float(r["px1"]) - float(r["px0"])) / float(r["px0"]) * 100
        aligned = raw if r["p_dir"] == "up" else -raw
        buckets.setdefault(key, []).append(aligned)

    out: dict[tuple[str, str], dict] = {}
    for key, vals in buckets.items():
        if len(vals) < PRIOR_MIN_N:
            continue
        vals.sort()
        n = len(vals)
        median = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        win = sum(1 for v in vals if v > 0) / n * 100
        out[key] = {"n": n, "median": median, "win": win, "horizon": PRIOR_HORIZON_H}
    return out


# ═══════════════════════════════════════════════════════════════
#  开仓依据（审计_告警邮件开仓依据缺失_2026-09-28 §三/§四）
# ═══════════════════════════════════════════════════════════════

_REASON_MOD: object = None


def _reason_mod():
    """惰性导入同目录的 `build_scan_edge_report`（取桶边界、门槛、暴增倍数）。

    只为复用**单一真源**：`bucket_of`（桶边界）、`MIN_BUCKET_N`（桶样本门槛）、
    `ALERT_SURGE_X`（告警量暴增倍数，N-8702-F/自述③ —— 曾在此复制字面量）。
    若在渲染层复制这些定义，数据层改动时邮件会静默失联 —— 这是本项目高频复发项
    （派生字段与单一真源失联）。导入失败（部署只拷了 daemon）⇒ 返回 None，
    依据段整体降级不渲染（宁缺勿错）。
    """
    global _REASON_MOD
    if _REASON_MOD is None:
        try:
            if str(SCRIPT_DIR) not in sys.path:
                sys.path.insert(0, str(SCRIPT_DIR))
            import build_scan_edge_report as _m
            _REASON_MOD = _m
        except Exception as exc:              # pragma: no cover - 部署形态兜底
            print(f"[reason] build_scan_edge_report 不可用，依据段降级: {exc}")
            _REASON_MOD = False
    return _REASON_MOD or None


def _diff_board_map(diff_data: dict | None) -> tuple[dict, object]:
    """变化榜 → `{asset_id: [上榜记录]}` 反查 map + 数据日期（工单_L0 融合）。

    `db_stats.get_daily_diff_summary()` 的 `categories[cat][direction] = [item...]`，每条
    item 自带 `asset_id`/`rank`/`metric_value`/`streak_days`。**纯展示上下文** ——
    不参与 `_build_reason` 判读、不抬 conviction、不绕门槛（守 N-11A4-G 定调）。
    纯函数（离线可测）：喂 raw dict 即得 map，不连库。
    """
    m: dict = {}
    if not isinstance(diff_data, dict):
        return m, None
    for cat, sides in (diff_data.get("categories") or {}).items():
        if not isinstance(sides, dict):
            continue
        for direction, items in sides.items():
            for it in (items or []):
                a = it.get("asset_id") if isinstance(it, dict) else None
                if a is None:
                    continue
                m.setdefault(a, []).append({
                    "category": cat, "direction": direction,
                    "rank": it.get("rank"),
                    "metric_value": it.get("metric_value"),
                    "streak_days": it.get("streak_days"),
                })
    return m, diff_data.get("diff_date")


def _load_reason_context(conn) -> dict | None:
    """「开仓依据」的数据上下文（§四：数字必须来自表，模板零常数）。

    取最近 `REASON_LOOKBACK_DAYS` 天内最新的 `biz.scan_edge_daily` 一行、同日
    `biz.scan_edge_bucket` 全部桶（键 = (dim, bucket)）、以及该日之前 7 个「有告警日」
    的均量（暴增警示基线，与日报规则 A 同口径：≥3 个有效日才给基线）。

    任何异常（表未建 / 列缺失 / 无数据）⇒ 返回 None，依据段整体不渲染；并写一条
    `REASON_HEARTBEAT_TASK` 心跳（`last_error` 记原因）使降级可观测（N-8702-E）。
    """
    cutoff = to_bj(datetime.now(timezone.utc)).date() - timedelta(days=REASON_LOOKBACK_DAYS)
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT report_date, alerts_n, win_1h, be_1h, pf_1h, win_24h, be_24h, "
                "       avg_24h, odds_24h, roll3_win_1h, roll3_be_1h, roll3_pf_1h, "
                "       top_share_bucket "
                "  FROM biz.scan_edge_daily WHERE report_date >= %s "
                " ORDER BY report_date DESC LIMIT 1", (cutoff,))
            daily = cur.fetchone()
            if not daily:
                _write_heartbeat(REASON_HEARTBEAT_TASK, False,
                                 f"近 {REASON_LOOKBACK_DAYS} 天无 scan_edge_daily 日报")
                return None
            # n_24h 由 fix_079 提供；旧行/未回填时为 NULL（消费侧回退 1h n）。
            cur.execute(
                "SELECT dim, bucket, n, n_24h, win_1h, be_1h, avg_24h, share, edge, "
                "       sl_rate, ret_p75, mfe_p75 "
                "  FROM biz.scan_edge_bucket WHERE report_date = %s",
                (daily["report_date"],))
            buckets = {(r["dim"], r["bucket"]): r for r in cur.fetchall()}
            cur.execute(
                "SELECT alerts_n FROM biz.scan_edge_daily "
                " WHERE report_date < %s AND alerts_n > 0 "
                " ORDER BY report_date DESC LIMIT 7", (daily["report_date"],))
            prev = [int(r["alerts_n"]) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[reason] 依据上下文不可用，依据段降级: {exc}")
        _write_heartbeat(REASON_HEARTBEAT_TASK, False,
                         f"{type(exc).__name__}: {exc}"[:300])
        return None
    _write_heartbeat(REASON_HEARTBEAT_TASK, True)
    prev_avg = (sum(prev) / len(prev)) if len(prev) >= 3 else None
    return {"report_date": daily["report_date"], "daily": daily, "buckets": buckets,
            "prev_alert_avg": prev_avg}


def _build_reason(sig: dict, ctx: dict | None) -> dict | None:
    """按 §三.2 组装「开仓依据」五槽 + 判读（①②③⑤ 数据现成，④ 目标位由同档 MFE P75 派生）。

    🔴 所有数字取自 `ctx`（= 表），渲染层零常数。任一项桶样本 < `MIN_BUCKET_N` ⇒ 该项
    降级为「该档样本不足」提示，**不回落全局均值**（§四.3：那正是「跨币种共享先验」的
    老毛病）。`ctx` 缺失或模块不可导入 ⇒ 返回 None（整段不渲染）。
    """
    mod = _reason_mod()
    if not ctx or not mod:
        return None
    buckets = ctx.get("buckets") or {}
    if not buckets:
        return None
    min_n = int(getattr(mod, "MIN_BUCKET_N", 5))
    top_vol_label = mod.BUCKETS["vol_ratio"][-1][1]

    up = sig.get("p_dir") == "up"
    is_brk = (sig.get("pool") == "accumulation" or sig.get("scenario") == "BRK")
    slots: list[dict] = []
    flags: dict = {"funding_tailwind": None, "vol_label": None,
                   "vol_top": False, "vol_p75_neg": False}

    def _n24(r) -> int:
        """24h 条件统计的真实分母（fix_079 的 `n_24h`）。

        N-8702-A：桶 `n` 是 **1h** 口径，而 `avg_24h/sl_rate/ret_p75/mfe_p75` 全在 24h
        子集上 ⇒ 用 `n` 会虚报分母。旧快照/未回填行 `n_24h` 为 NULL 时回退 `n`（不劣化）。
        """
        v = r.get("n_24h")
        return int(v if v is not None else (r.get("n") or 0))

    def _row(dim, label):
        r = buckets.get((dim, label))
        if not r:
            return None
        # 门槛对 24h 统计**单独生效**（否则「1h n=10 过关、24h 只看 4 行」）。
        if _n24(r) < min_n:
            return None
        return r

    def _stat(r) -> str:
        avg, sl = r.get("avg_24h"), r.get("sl_rate")
        avg_txt = f"{float(avg):+.2f}%" if avg is not None else "n/a"
        sl_txt = f"{float(sl) * 100:.1f}%" if sl is not None else "n/a"
        return f"同档 n={_n24(r)} · 24h 均值 {avg_txt} · 止损率 {sl_txt}"

    def _add(kind, text, grp, coin=True):
        # `grp` = 独立维度（判读按维度计数，N-0928-1：③④ 同属量比档，合并为 1 维）；
        # `coin` = 是否币级（False = 批级共享槽，不计入顺/逆风，N-0928-5）。
        slots.append({"kind": kind, "text": text, "grp": grp, "coin": coin})

    # ① 资金一致（CVD 与价方向）
    cvd = sig.get("cvd_dir")
    align = mod.cvd_align_of(sig.get("p_dir"), cvd)
    if align is None:
        _add("info", "资金一致：无价格方向，无从判定", "cvd")
    else:
        row = _row("cvd_align", align)
        if align == "同向":
            _add("good" if row else "info",
                 (f"资金一致：CVD {cvd} 与价同向〔{_stat(row)}〕" if row
                  else "资金一致：CVD 与价同向（该档样本不足，无历史依据）"), "cvd")
        elif cvd is None:
            _add("info", "资金一致：CVD n/a（该档含反向/缺失样本"
                         + (f"〔{_stat(row)}〕" if row else "，且样本不足）"), "cvd")
        else:
            _add("bad" if row else "info",
                 (f"资金背离：CVD {cvd} 与价反向〔{_stat(row)}〕" if row
                  else "资金背离：CVD 与价反向（该档样本不足，无历史依据）"), "cvd")

    # ② 顺/逆风费率
    fund = sig.get("funding_rate")
    fsign = mod.funding_sign_of(fund)
    if fsign is None:
        _add("info", "费率：未覆盖（n/a），无历史依据", "funding")
    else:
        flags["funding_tailwind"] = (fsign == "<=0")
        row = _row("funding_sign", fsign)
        f_pct = float(fund) * 100
        if fsign == "<=0":
            _add("good" if row else "info",
                 (f"顺风费率：费率 {f_pct:+.4f}%（空头付费）〔{_stat(row)}〕" if row
                  else "顺风费率：费率 ≤0（该档样本不足，无历史依据）"), "funding")
        else:
            # ⚠️ 口径（审计 §2.3 限定①）：`>0` 组多为 Binance 默认档（中性），
            #    文案必须写「无空头付费顺风」，不得写成「多头拥挤」。
            _add("bad" if row else "info",
                 (f"无费率顺风：费率 {f_pct:+.4f}%（无空头付费顺风）〔{_stat(row)}〕"
                  if row else "无费率顺风：费率 >0（该档样本不足，无历史依据）"), "funding")

    # ③ 量比档 + 该档 24h P75（④ 的目标位与 RR 复用本档）
    # N-0928-1：档位统计是**跨币共享经验值**（非本币特异性），显式标注。
    vr = sig.get("vol_ratio")
    vlabel = mod.bucket_of("vol_ratio", vr) if vr is not None else None
    vrow = _row("vol_ratio", vlabel) if vlabel else None
    flags["vol_label"] = vlabel
    flags["vol_top"] = bool(vlabel and vlabel == top_vol_label)
    if vrow is not None and vrow.get("ret_p75") is not None:
        p75 = float(vrow["ret_p75"])
        flags["vol_p75_neg"] = p75 < 0
        _add("bad" if p75 < 0 else "good",
             f"{'逆风' if p75 < 0 else ''}量比：{float(vr):.2f}x 落 {vlabel} 档"
             f"（档位经验值·跨币共享）〔{_stat(vrow)} · 该档 24h 收益 P75 {p75:+.2f}%〕", "vol")
    else:
        if vr is None:
            _add("info", "量比：n/a", "vol")
        else:
            _add("info", f"量比：{float(vr):.2f}x 落 {vlabel} 档"
                         "（该档样本不足，无历史依据）", "vol")

    # ④ 风险结构：参考目标位 = 同档（量比档）历史 MFE P75（与 ③ 同属量比维 ⇒ 判读只计 1 维）
    trig, sp = sig.get("trigger_price"), sig.get("stop_loss_pct")
    mfe75 = float(vrow["mfe_p75"]) if (vrow is not None and vrow.get("mfe_p75") is not None) else None
    ret_p75 = float(vrow["ret_p75"]) if (vrow is not None and vrow.get("ret_p75") is not None) else None
    rr = None
    if trig is not None and sp is not None and float(sp) > 0 and mfe75 is not None:
        entry, stop = float(trig), float(sp)
        target = entry * (1 + mfe75 / 100) if up else entry * (1 - mfe75 / 100)
        barrier = entry * (1 - stop / 100) if up else entry * (1 + stop / 100)
        rr = mfe75 / stop          # 做多/做空同式（分子分母同取对齐方向）
        _add("good" if rr >= REASON_RR_MIN else "bad",
             f"风险结构：入场 {_fmt_num(entry, 6)} · 失效 {_fmt_num(barrier, 6)}"
             f"（{'-' if up else '+'}{stop:.2f}%）· 参考目标 {_fmt_num(target, 6)}"
             f"（同档历史最大有利偏移 P75 {mfe75:+.2f}%，为乐观上界、非保证能到；"
             f"档位经验值·跨币共享；{_stat(vrow)}）⇒ RR {rr:.2f}", "vol")
    else:
        _add("info", "风险结构：无同档目标位（该档样本不足或无失效位），RR 不可算", "vol")

    # ⑤ 窗口（批级：**与批级摘要同源**取近 3 日滚动 1h 胜率 vs 盈亏平衡）
    # N-8702-B：原用当日 `win_1h/be_1h`，而批级摘要用 `roll3_*` ⇒ 同一封邮件里
    # 「批级窗口为负」与「批级环境为正」双口径互斥、每张卡被扣一个 ✗。缺 roll3 时
    # 才回退当日，并在文案里显式标出口径（当日 / 近 3 日滚动）。
    # N-0928-5：本槽是**批级共享**（同批所有币同值）⇒ 不计入顺/逆风计数，单列展示。
    # N-0928-4：`24h 均值` 取的是**单日**（日报日）`avg_24h`（表无 roll3 版），
    # 与「近 3 日滚动」的 1h 口径不同 ⇒ 显式标注日报日。
    d = ctx.get("daily") or {}
    w1, b1 = d.get("roll3_win_1h"), d.get("roll3_be_1h")
    wlabel = "近 3 日滚动"
    if w1 is None or b1 is None:
        w1, b1 = d.get("win_1h"), d.get("be_1h")
        wlabel = f"{d.get('report_date')} 当日"
    a24 = d.get("avg_24h")
    if w1 is not None and b1 is not None:
        ok = float(w1) >= float(b1)
        _add("good" if ok else "bad",
             f"窗口（批级 {wlabel}）：1h 胜率 {float(w1) * 100:.1f}% "
             f"{'≥' if ok else '<'} 盈亏平衡 {float(b1) * 100:.1f}%"
             f"（短窗{'为正' if ok else '为负'}）"
             + (f" · 24h 均值（日报日 {d.get('report_date')}） {float(a24):+.2f}%"
                if a24 is not None else ""), "batch", coin=False)
    else:
        _add("info", "窗口：当日日报无 1h 胜率/盈亏平衡数据", "batch", coin=False)

    # 判读计数（N-0928-1/5）：**只计币级独立维度**（①②③④，其中 ③④ 同属量比档合并为 1 维）；
    # 批级窗口（⑤）全批共享、对具体币零信息 ⇒ 单列不计。某维度同时出现顺/逆 ⇒ 记逆（保守）。
    coin_slots = [s for s in slots if s.get("coin", True)]
    good_g = {s["grp"] for s in coin_slots if s["kind"] == "good"}
    bad_g = {s["grp"] for s in coin_slots if s["kind"] == "bad"}
    goods = len(good_g - bad_g)
    bads = len(bad_g)
    if is_brk:
        tone = "observe"
        note = ("蓄势池突破（BRK）独立观察档：判定只用价+量，无 OI/CVD/先验，"
                "不参与本批可开性统计")
    elif (goods >= 2 and bads <= 1 and rr is not None and rr >= REASON_RR_MIN
          and ret_p75 is not None and ret_p75 > 0):
        # N-8702-C：顺风下限之外**必须**有逆风上限。N-0928-2：RR 基于**最大有利偏移**
        # （乐观上界），再加一道 `ret_p75 > 0`（该档真实收益中位以上分位为正）必要条件
        # —— 否则会「P75 亏 2.44% 却因 mfe 高而 RR 过线」自证高估。
        tone = "pass"
        note = (f"顺风 {goods} 维、逆风 {bads} 维、RR {rr:.2f} ≥ {REASON_RR_MIN:g} "
                "⇒ 【可开】")
    elif goods == 0 and bads == 0:
        # N-11A4-L：四槽全 info（无价方向 + 费率未覆盖 + 量比档样本不足）⇒ 无可用维度。
        # 原文案「0 维逆风、无顺风项 ⇒ 【不建议新开】」自相矛盾（0 逆风却「不建议」）且
        # 零理由 ⇒ 改「观望」+ 明示数据缺失。
        # 频率（复验 N-A6-A 更正）：**在会渲染开仓依据的 high 置信主池告警中近 7 天 0 命中**
        # （属实；`_build_reason` 唯一调用点在 `task_scan_alert`，候选硬过滤 confidence='high'）；
        # **全库**近 7 天有 7 例（均为 low 置信的 squeeze/SQZ_CHURN，走独立渲染器、不渲染本段）。
        tone = "watch"
        note = "无可用维度（数据缺失）⇒ 【观望】"
    elif goods == 0:
        tone = "avoid"
        note = f"{bads} 维逆风、无顺风项 ⇒ 【不建议新开】"
    else:
        # 复验 N-11A4-C/M：拒绝时**必须披露未达条件**。原 `rr < 1` 单列支只印 RR、不披露
        # P75/维数（口径不一致）⇒ 合并进本支，统一由 unmet 列表披露（含 RR<1 的情形）。
        tone = "watch"
        unmet: list[str] = []
        if rr is None:
            unmet.append("RR 不可算（该档样本不足或无失效位）")
        elif rr < REASON_RR_MIN:
            unmet.append(f"RR {rr:.2f} < {REASON_RR_MIN:g}")
        if ret_p75 is None:
            unmet.append("该档 24h 收益 P75 不可得")
        elif ret_p75 <= 0:
            unmet.append(f"该档 24h 收益 P75 {ret_p75:+.2f}% ≤ 0")
        if goods < 2:
            unmet.append(f"顺风维数 {goods} < 2")
        if bads > 1:
            unmet.append(f"逆风维数 {bads} > 1")
        note = (f"{goods} 顺 {bads} 逆 ⇒ 【观望】"
                + (f"（可开未达：{'；'.join(unmet)}）" if unmet else ""))
    return {"slots": slots, "rr": rr, "ret_p75": ret_p75, "goods": goods, "bads": bads,
            "tone": tone, "note": note, "is_brk": is_brk, "flags": flags}


_REASON_ICON = {"good": "✓", "bad": "✗", "info": "·"}
_REASON_COLOR = {"good": "#15803d", "bad": "#b91c1c", "info": "#6b7280"}
_REASON_TONE_COLOR = {"pass": "#15803d", "watch": "#b45309",
                      "avoid": "#b91c1c", "observe": "#6b7280"}


def _render_reason(reason: dict | None) -> str:
    """渲染「🎯 开仓依据」段（无 reason ⇒ 空串，旧调用方行为不变）。"""
    if not reason:
        return ""

    def _line(s):
        return (f"<br><span style='color:{_REASON_COLOR[s['kind']]}'>"
                f"{_REASON_ICON[s['kind']]} {s['text']}</span>")

    coin_slots = [s for s in (reason.get("slots") or []) if s.get("coin", True)]
    batch_slots = [s for s in (reason.get("slots") or []) if not s.get("coin", True)]
    rows = "".join(_line(s) for s in coin_slots)
    if batch_slots:
        # N-0928-5：批级槽（全批共享，对具体币零信息）单列，不与币级槽混计顺/逆风。
        rows += ("<br><span style='color:#9ca3af;font-size:11px'>"
                 "—— 以下为批级（全批共享，不计入上列顺/逆风计数）——</span>")
        rows += "".join(_line(s) for s in batch_slots)
    tone_color = _REASON_TONE_COLOR.get(reason.get("tone"), "#374151")
    title = "🎯 开仓依据（观察档）" if reason.get("is_brk") else "🎯 开仓依据"
    return ("<div style='margin:4px 0;padding:6px 8px;background:#fff;"
            "border:1px dashed #d1d5db;border-radius:4px;font-size:11.5px;"
            "line-height:1.55;color:#111'>"
            f"<b>{title}</b>{rows}"
            f"<br><b style='color:{tone_color}'>⇒ 判读：{reason['note']}</b></div>")


def _is_brk_sig(sig: dict) -> bool:
    return sig.get("pool") == "accumulation" or sig.get("scenario") == "BRK"


def _brk_bar_root(sig: dict) -> str | None:
    """从 `context_tags` 抽 BRK 同根 `bar=` 标签（UTC 字符串，如 `2026-09-23T14`）。

    `bar=` 是蓄势池生产去重已用的同根键（P2-7，格式 `bar=%Y-%m-%dT%H`）。无标签或
    非 BRK 返回 None ⇒ 不参与合并。纯函数（不碰 DB / 全局），可注入测试。
    """
    if not (sig.get("pool") == "accumulation" and sig.get("scenario") == "BRK"):
        return None
    for t in sig.get("context_tags") or []:
        s = str(t)
        if s.startswith("bar=") and len(s) >= 17:
            return s[4:]
    return None


def _brk_merge_plan(items: list[dict], min_n: int) -> dict[int, list[int]]:
    """同质信号合并的分组计划（工单 SCAN-MERGE-001）。

    输入 **已按强度降序** 的 items；按 `(bar_root, p_dir)` 分组，仅保留组规模 ≥ min_n
    的 BRK 组。返回 `{代表下标: [成员下标...]}`：代表 = 组内**最强**（降序输入下即组内
    首个出现的下标），成员 = 其余下标（仍按强度降序）。

    纯函数：不碰 DB / 全局，只读入参。语义保证：
      - 非 BRK（主池 / 无 `bar=` 标签）恒不合并；
      - 同根但 `p_dir` 不同 → 不同组；
      - 组规模 < min_n → 不合并（各自成卡）。
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for i, it in enumerate(items):
        sig = it.get("signal") or {}
        br = _brk_bar_root(sig)
        if br is None:
            continue
        groups.setdefault((br, sig.get("p_dir")), []).append(i)
    plan: dict[int, list[int]] = {}
    for members in groups.values():
        if len(members) >= min_n:
            plan[members[0]] = members[1:]
    return plan


def _render_diff_boards(it: dict) -> str:
    """「📌 同源变化榜」标注（L0 融合，工单_L0告警邮件融合变化榜_2026-09-29）。

    纯展示上下文：只把变化榜上榜信息标在卡片上，**绝不**写入 `it["reason"]`、
    不参与 `_build_reason` 的 goods/bads/RR、不抬 conviction、不绕门槛
    （守 N-11A4-G「维持门槛」定调）。Q4：BRK（蓄势池）不标 —— 变化榜是「已发生异动」，
    与蓄势池语义不同。Q3：无 `diff_date` 时省略日期后缀（诚实，不臆造当日）。
    """
    boards = it.get("diff_boards") or []
    if not boards or _is_brk_sig(it.get("signal") or {}):
        return ""
    tags: list[str] = []
    for b in boards:
        cat, dr = b.get("category"), b.get("direction")
        rk, sd = b.get("rank"), b.get("streak_days") or 1
        rk_txt = f"Top{rk}" if rk is not None else "上榜"
        if cat == "price_change_24h" and dr == "up":
            tags.append(f"🔥 连续{sd}天登涨幅榜 {rk_txt}" if sd >= 3 else f"📈 登涨幅榜 {rk_txt}")
        elif cat == "price_change_24h" and dr == "down":
            tags.append(f"🔻 连续{sd}天登跌幅榜 {rk_txt}" if sd >= 3 else f"📉 登跌幅榜 {rk_txt}")
        elif cat == "volume_surge_24h":
            tags.append(f"📊 登放量榜 {rk_txt}")
        elif cat == "price_volume_surge" and dr == "up":
            tags.append(f"⚡ 量价齐升榜 {rk_txt}")
        elif cat == "unlock_7d" and dr == "down":
            tags.append(f"🔓 登即将解锁榜 {rk_txt}")
        elif cat == "market_cap_mover" and dr == "up":
            tags.append(f"💰 登市值变动榜 {rk_txt}")
        elif cat == "sector_rotation" and dr == "up":
            tags.append(f"🧭 登板块轮动榜 {rk_txt}")
    if not tags:
        return ""
    ddate = it.get("diff_date")
    suffix = f"（最近可用变化榜 {ddate}）" if ddate else ""
    return ("<p style='margin:0 0 6px;color:#6b7280;font-size:11px'>"
            "📌 同源变化榜：" + " · ".join(tags) + suffix + "</p>")


def _batch_direction_line(items: list[dict], regime: dict | None) -> str:
    """页头「本批方向」行（审计 §三.4：修根因⑤ 语义反转）。

    现状只列**受限方向**（本批全做多却写「空头环境受限」）⇒ 读者读成「环境受限，
    别开」。改为按本批方向表述：「环境 ✓ 未受限（受限的是空头方向：…原因…）」。
    """
    ups = sum(1 for it in items if it["signal"].get("p_dir") == "up")
    downs = sum(1 for it in items if it["signal"].get("p_dir") == "down")
    if ups and not downs:
        dirlab, key, my_word, opp_word = "做多", "up", "多头", "空头"
    elif downs and not ups:
        dirlab, key, my_word, opp_word = "做空", "down", "空头", "多头"
    elif ups and downs:
        dirlab, key, my_word, opp_word = f"混合（多 {ups} / 空 {downs}）", None, "", ""
    else:
        return ""
    if not regime:
        return f"本批方向「{dirlab}」"
    if key is None:
        # N-8702-D：混合批次原直接 return，丢失「环境受限」披露（show_tags 无条件剔除
        # 受限 tag + 本分支不补）⇒ 整封邮件再也看不到哪个方向受限。此处逐方向补。
        blocks = []
        if not bool(regime.get("long_fav")):
            blocks.append(f"多头受限：{' / '.join(regime.get('long_block') or []) or '原因未知'}")
        if not bool(regime.get("short_fav")):
            blocks.append(f"空头受限：{' / '.join(regime.get('short_block') or []) or '原因未知'}")
        if blocks:
            return f"本批方向「{dirlab}」：{'；'.join(blocks)}"
        return f"本批方向「{dirlab}」：环境 ✓ 双方均未受限"
    fav = bool(regime.get("long_fav") if key == "up" else regime.get("short_fav"))
    opp_fav = bool(regime.get("short_fav") if key == "up" else regime.get("long_fav"))
    my_block = (regime.get("long_block") if key == "up" else regime.get("short_block")) or []
    opp_block = (regime.get("short_block") if key == "up" else regime.get("long_block")) or []
    if not fav:
        txt = f"本批方向「{dirlab}」：环境 ⚠ 受限（{my_word}方向：{' / '.join(my_block) or '原因未知'}）"
    else:
        txt = f"本批方向「{dirlab}」：环境 ✓ 未受限"
        if not opp_fav and opp_block:
            txt += f"（受限的是{opp_word}方向：{' / '.join(opp_block)}）"
    return txt


def _render_batch_summary(items: list[dict], batch: dict | None,
                          out: dict | None = None) -> str:
    """批级可开性摘要（审计 §三.3）+ 告警量暴增警示（§八.7）。

    §三.3 的心理作用远大于单卡细节：读者第一眼就知道「今天该不该动手」，而不是逐张
    卡片自己猜。计数取自各卡 `reason.tone`（同一真源），BRK 单列为「观察档」。

    `out`（可选，N-0928-6）：回填 `{"surge_shown": bool}` —— 供图例判断是否挂「⚠️ 告警量
    暴增」锚点（原图例无条件输出该锚点，正文 0 条暴增时也印 ⇒ 图例多报）。
    """
    if out is not None:
        out["surge_shown"] = False
        out["summary_head_shown"] = False
        out["batch_rows_shown"] = False
    if not batch:
        return ""
    ctx = batch.get("ctx") or {}
    daily = ctx.get("daily") or {}
    have = [(it, it.get("reason")) for it in items if it.get("reason")]
    if not have:
        return ""
    main = [(it, r) for it, r in have if not r.get("is_brk")]
    brk_n = sum(1 for it in items if _is_brk_sig(it["signal"]))
    lines: list[str] = []

    if main:
        pass_n = sum(1 for _, r in main if r["tone"] == "pass")
        watch_n = sum(1 for _, r in main if r["tone"] == "watch")
        avoid_n = sum(1 for _, r in main if r["tone"] == "avoid")
        head = (f"📊 本批可开性：主池 {len(main)} 币中 {pass_n} 币通过"
                f"（顺风 ≥2 维、逆风 ≤1 维、RR ≥{REASON_RR_MIN:g} 且该档 24h 收益 P75 > 0，"
                f"按币级独立维度计）"
                f" · {watch_n} 币观望"
                f" · {avoid_n} 币不建议")
        if brk_n:
            head += f" · BRK 观察 {brk_n} 币"
        lines.append(head)
        if out is not None:
            out["summary_head_shown"] = True
        no_tail = sum(1 for _, r in main if r["flags"].get("funding_tailwind") is False)
        # N-8702-H：此计数只覆盖**主池**（`main`），本批 14 币里 11 币是 BRK 时，写「本批」
        # 会让「3/3」被读成全体 ⇒ 文案改「主池」。
        tail = f"主池共性逆风：{no_tail}/{len(main)} 无空头付费顺风"
        top = [r for _, r in main if r["flags"].get("vol_top")]
        if top:
            neg = sum(1 for r in top if r["flags"].get("vol_p75_neg"))
            tail += f" · 主池 {len(top)} 币量比落最高档"
            tail += "（该档历史 24h P75 为负）" if neg else "（该档历史 24h P75 非负）"
        lines.append(tail)

    # 批级环境（近 3 日滚动优先，缺则退当日）
    w1, b1, pf1 = (daily.get("roll3_win_1h"), daily.get("roll3_be_1h"),
                   daily.get("roll3_pf_1h"))
    label = "近 3 日滚动"
    if w1 is None or b1 is None:
        w1, b1, pf1 = daily.get("win_1h"), daily.get("be_1h"), daily.get("pf_1h")
        label = f"{daily.get('report_date')} 当日"
    if w1 is not None and b1 is not None:
        env = (f"当前批级环境：{label} 1h 胜率 {float(w1) * 100:.1f}% "
               f"{'≥' if float(w1) >= float(b1) else '<'} 盈亏平衡 "
               f"{float(b1) * 100:.1f}%")
        if pf1 is not None:
            env += f"（PF {float(pf1):.2f}）"
        top_b = daily.get("top_share_bucket")
        if isinstance(top_b, dict) and top_b.get("dim"):
            env += f" · {daily.get('report_date')} 边缘桶 {top_b['dim']}={top_b['bucket']}"
        lines.append(env)

    # 告警量暴增警示（§八.7：09-23 公告 176 条 = 均值 5.0 倍，当日 avg_24h -5.75%）。
    # N-8702-F：比的是**日报日**（最多 3 天前）的告警量，不是本封批次 ⇒ 文案标出日报日；
    # 自述③：倍数真源 `build_scan_edge_report.ALERT_SURGE_X`（`_reason_mod()` 复用），
    # 常量仅作模块不可导入时的回退。
    mod = _reason_mod()
    surge_x = (float(getattr(mod, "ALERT_SURGE_X", REASON_ALERT_SURGE_X))
               if mod else REASON_ALERT_SURGE_X)
    prev_avg, alerts_n = ctx.get("prev_alert_avg"), daily.get("alerts_n")
    if prev_avg and alerts_n and float(alerts_n) > float(prev_avg) * surge_x:
        lines.append(f"⚠️ 告警量暴增（日报日 {daily.get('report_date')}）：当日 "
                     f"{int(alerts_n)} 条 ≈ 最近有告警日均值 "
                     f"{float(prev_avg):.1f} 的 {float(alerts_n) / float(prev_avg):.1f} 倍"
                     "（历史该形态当日 avg_24h 显著为负，属系统性质量下降）")
        if out is not None:
            out["surge_shown"] = True
    if not lines:
        return ""
    if out is not None:
        out["batch_rows_shown"] = True
    return ("<p style='margin:0 0 8px;color:#374151;font-size:13px'>"
            + "<br>".join(lines) + "</p>")


def _get_asset_id(conn, symbol: str) -> int | None:
    """合约符号 → asset_id。按候选序列逐个查（原样 → 去 USDT → 去倍数前缀）。

    core.asset.canonical_symbol 存裸符号（'B2'/'FLOKI'），而扫描侧传的是
    'B2USDT'/'1000FLOKIUSDT' —— 不归一化会返回 None，使催化剂/KOL 两段
    共振被短路（审计 P0-1 / P1-N2）。

    ⚠️ canonical_symbol **不唯一**（1,866 个符号有重复，单符号最多 18 行，
    PEPE/BTC/ETH 等热门币全在列），不加定序的 fetchone() 可能取到**别的币**
    → 催化剂/KOL 共振张冠李戴（审计 P1-N3），比"无共振"更危险。
    故按 market_cap_rank 升序取主流那条（实测 PEPE→3978 / BTC→2 / FLOKI→2553）。
    注意候选序列是「原样优先」：'1000SHIBUSDT' 会先命中 core.asset 里的 1000SHIB
    孤条目（12559），而非裸币 SHIB(1886) —— 该条 1000SHIB 行在关联表里无数据，
    会退回"无共振"，不会串到裸币 SHIB 的共振上，属可接受行为。
    """
    with conn.cursor() as cur:
        for cand in _symbol_candidates(symbol):
            cur.execute(
                "SELECT asset_id FROM core.asset WHERE canonical_symbol = %s "
                "ORDER BY market_cap_rank NULLS LAST, asset_id LIMIT 1", (cand,))
            r = cur.fetchone()
            if r:
                return r[0]
    return None


# 源名白名单与元数据前缀（复验 P1-N1 附注：原实现只看「分隔符前 ≤16 字符」就剥离，
# **不看内容**，会把「BTC 上涨 5%，原因如下」这类正文当源前缀剥掉）。
# 实测近 30 天 1907 条带前缀标题的片段分布：1431 条以「消息」结尾、16「快讯」、
# 16「讯」、4「报道」、1「日报」，其余为源名（火星财经/ChainCatcher/BlockBeats/
# PANews/动察 Beating）与元数据前缀（作者/撰文/原文标题/On Sep 18）。
# 实测旧口径在近 30 天有 108 个片段属**正文**却被剥掉（如「A whale address，」
# 「Strategy，」），新判据一律不剥。
_SRC_NAMES_LOW = ("火星财经", "chaincatcher", "blockbeats", "panews", "金色财经", "动察",
                  "beating", "吴说", "odaily", "律动", "jin10", "wallstreetcn",
                  "华尔街见闻", "binance", "币安", "coindesk", "cointelegraph",
                  "theblock", "blockworks", "decrypt", "cryptoslate", "foresight",
                  # 复验 P2-N11：行情数据类源名（「据 HTX 行情数据，…」）。原先只在
                  # 标题**首段**起作用，现同时供「正文内嵌源名」剥离使用（见 _norm_title）。
                  "htx", "okx", "火币")
_SRC_MARKERS = ("消息", "快讯", "讯", "报道", "日报", "公告", "news", "report")
_META_HEADS = ("作者", "撰文", "原文标题", "原标题", "来源", "编译")
_EN_DATE_RE = re.compile(r"^on\s+[a-z]{3,9}\.?\s+\d{1,2}", re.IGNORECASE)


def _is_source_prefix(seg: str) -> bool:
    """分隔符前的片段是「源前缀」（可剥）还是「正文」（不可剥）。"""
    low = seg.lower().strip()
    if not low:
        return False
    if seg.startswith(_META_HEADS) or _EN_DATE_RE.match(seg):
        return True          # 「作者」「原文标题」「On Sep 18」
    if low in _SRC_NAMES_LOW:
        return True          # 片段本身就是源名（「BlockBeats」）
    has_marker = any(m in low for m in _SRC_MARKERS)
    has_name = any(n in low for n in _SRC_NAMES_LOW)
    # 有源名 + 消息类标记（「火星财经消息 9月18日」「PANews 9月18日消息」
    # 「动察 Beating AI 快讯」）；无源名但极短（「快讯」「消息」）同样视为前缀。
    return (has_marker and (has_name or len(seg) <= 6))


def _norm_title(title) -> str:
    """标题归一（共振去重用）：去「来源：」前缀 + 仅留字母/数字/汉字。

    审计 P0-2：同一条新闻常被多源转载（原文 / 火星财经 / ChainCatcher），标题仅
    源前缀不同 ⇒ 精确字符串去重会漏。归一到「内容骨架」再比（近似事件聚类；
    仍无法处理真正的同形异义误标，那需在 classify 侧消歧）。

    复验 P1-N1：剥离判据由「纯长度启发式」改为 `_is_source_prefix()` 内容判据，
    避免把正文当源前缀剥掉。

    复验 P2-N11：源名还可能出现在**正文里**（「9 月 18 日，据 HTX 行情数据，…」），
    首段前缀剥离够不着 ⇒ 同一条新闻的「据 HTX 行情数据」版与「据 行情数据」版
    归一后只差一个 `htx`，精确键判等漏合并（实物：AVAUSDT 利多那对，同一事件被
    火星财经/BlockBeats 各记一条）。只删**紧跟在「据」之后**的源名（引用来源的固定
    句式），不全局删 —— 全局删会吃掉「币安将上线…」这类正文里的源名，把无关新闻并掉。
    """
    s = (title or "").strip()
    # 源前缀结尾可能是全/半角冒号或逗号（「火星财经消息，」「ChainCatcher 消息，」
    # 「PANews 9月18日消息，」）→ 取最早出现的分隔符。
    idx = [i for i in (s.find("："), s.find(":"), s.find("，"), s.find(","))
           if 0 < i <= 16]
    if idx and _is_source_prefix(s[:min(idx)]):
        s = s[min(idx) + 1:].strip()
    s = "".join(ch for ch in s.lower() if ch.isalnum())
    for n in _SRC_NAMES_LOW:
        s = s.replace("据" + n, "据")
    return s


# 复验 P2-N8：上游把「标题缺失」落成字面量占位符（prod `biz.asset_catalyst` 实测
# 177 条 `title = 'null'`），这些条目**无任何可用信息**却带着 bullish/bearish 方向
# 参与计数 ⇒ 把方向构成抬高一格（实物：ENAUSDT 快照「10多」里有 1 条 title='null'），
# 且一旦落进明细前 4 条会直接渲染出「null（bullish/weak，2026-09-20）」。
# 无标题 = 无可用信息，按「不知道就别说」丢弃（不改判 neutral：那会把噪声计进总数）。
_TITLE_PLACEHOLDERS = {"null", "none", "nan", "undefined", "n/a", "na", "-", "--"}


def _is_placeholder_title(title) -> bool:
    """标题为缺失占位符（`null`/`none`/`n/a`… 或纯空白）⇒ 该催化剂无可用信息。"""
    s = str(title or "").strip().lower()
    return (not s) or s in _TITLE_PLACEHOLDERS


# 复验 P2-N11：源库对同一条新闻有时落**截断版**（原文以 `...`/`…` 收尾）⇒ 归一后的
# 短键是长键的**前缀**而非相等，精确键判等漏合并（实物：AVAUSDT 利空那对，键长
# 46 vs 52，短键正是长键前缀 —— 主题因此把 2 条新闻算成 4 条，与图例「已合并多源
# 转载」相反）。
# ⚠️ 只在短的一侧**带截断标记**时才合并：曾考虑「短原文是长原文的纯前缀」也合并，
# 但英文新闻模板（"According to the announcement from Binance, the following
# tokens will be listed on …" 前 69 字符全同）会因此把**不同公告**并掉 —— 正是
# P1-N1 踩过的坑（误合并 208 组 / 吞掉 249 条）。截断标记是可证证据，纯前缀不是。
_TRUNC_TAILS = ("...", "…", "..")
MIN_TRUNC_DEDUP_LEN = 24


def _is_repost_of_truncated(key: str, raw: str, seen_raw: list) -> bool:
    """`key` 是否为已见条目的**截断转载**（同一条新闻被源库截短后重复入库）。

    判据 = 两键互为前缀 **且** 短的一侧原文以 `...`/`…` 收尾（截断可证）。
    """
    for k, rt in seen_raw:
        if len(k) < len(key):
            if (len(k) >= MIN_TRUNC_DEDUP_LEN and key.startswith(k)
                    and rt.endswith(_TRUNC_TAILS)):
                return True
        elif len(key) < len(k):
            if (len(key) >= MIN_TRUNC_DEDUP_LEN and k.startswith(key)
                    and raw.endswith(_TRUNC_TAILS)):
                return True
    return False


# 审计 N-0928-3（审计_告警邮件_6413c1f上线首封_2026-09-28 §四）：**跨语言转载**未合并
# —— 同一条 Bonk Guy 新闻被「火星财经（中）/ BlockBeats（英）」各记一条，标题语言不同
# 致 `_norm_title` 判等失败 ⇒ 名片「净空 1」实为净 0；明细两条利空经 `ai_summary` 后
# 近乎逐字相同（物证：signal 3075 的 `detail.resonance_snapshot`）。
# 标题归一够不着（跨语言），但 `ai_summary` 恒为**中文摘要**（实测 3775/3775），故补一层
# 摘要骨架去重：归一（仅留字母/数字/汉字、小写、去标点空白）后做模糊相似 + **同 UTC 日**
# 双条件。阈值取高（0.9）以极小化误合并（P1-N1 误合并 208 组的教训：纯前缀/宽松判据会
# 把不同公告并掉）。空摘要/过短不进此层（无从比较）。
SUMMARY_DEDUP_MIN_LEN = 20
SUMMARY_DEDUP_RATIO = 0.9


def _norm_summary(s) -> str:
    """摘要归一（跨语言转载去重用）：小写 + 仅留字母/数字/汉字，去标点空白。"""
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _is_similar_summary(key: str, day: str | None, seen_sum: list[tuple[str, str | None]]) -> bool:
    """`key` 是否与已见条目的摘要骨架高度相似且同日（跨语言同事件转载）。

    判据 = `difflib` 相似度 ≥ `SUMMARY_DEDUP_RATIO` **且** 同一 UTC 日；任一缺失 ⇒ 不合并。
    """
    if not key or len(key) < SUMMARY_DEDUP_MIN_LEN or day is None:
        return False
    for k, d in seen_sum:
        if d != day or abs(len(k) - len(key)) > max(4, len(key) // 4):
            continue
        if difflib.SequenceMatcher(None, key, k).ratio() >= SUMMARY_DEDUP_RATIO:
            return True
    return False


# 审计 P0-3（审计_盘面异动告警邮件_3封_2026-09-26）：新鲜度原先**只看** `published_at`。
# 对「发布即预告未来动作」的新闻（下架/移除/上线/解锁/升级/减产…），发布时间**必然**
# 早于生效时间 —— 3 天阈值在这类事件上是系统性误杀。实物：ENJ 的 3 条催化剂内容 =
# 币安 09-25 11:00 移除 ENJ/USDC 等现货交易对并停止交易；告警 09-26 16:56 发出时下架
# 已生效约 29 小时（该币当周最硬的实体利空），却因 `published_at = 09-22`（4 天）被判
# 「>3 天陈旧」⇒「不计方向」⇒ 仍发出 S1 多头进攻 HIGH 做多。
# `biz.asset_catalyst` 无生效日列（`event_date` 只在 `biz.event_watchlist`，币安下架不
# 在其中），故按审计「最低限度」方案落地：命中**预定动作语义**者不参与陈旧剔除
# （7 天查询窗内始终计入方向）。窗口本身不变，不会造成无限新鲜。
_SCHEDULED_ACTION_RE = re.compile(
    r"移除|下架|停止交易|上线|上市|新增.{0,8}交易对|解锁|升级|减产|减半|硬分叉"
    r"|\b(?:delist|remove|removal|removed|listing|listed|list)\w*\b"
    r"|\b(?:unlock|upgrade|halving|hard\s*fork|migrat)\w*\b",
    re.IGNORECASE,
)

# 复验 NEW-1（核验_盘面告警邮件修复_d442bd6_2026-09-26 §三，P1）：`_SCHEDULED_ACTION_RE`
# 只是「动作**词**」表，而这些词在加密新闻里**极高频**（upgrade/list/上线/解锁…）。仅凭
# 词形判豁免，等于把「The network upgrade improves throughput」「Top 100 holders list
# published」这类**陈旧评论/汇总**也判成「发布即预告未来动作」⇒ 7 天查询窗内恒新鲜，
# 重新驱动 ⚠️ 相悖警告与 ×0.75 —— 正是 P0-1/P0-2 要消灭的「旧闻驱动判定」成规模回归
# （复验报告 11 条探针中 7 条被误豁免）。
# 故收紧为：动作词 **∧** 具备「具体性证据」之一：
#   ① **实体**（`_catalyst_entity` 非 None）= 交易所 + 动作 + 交易对清单，即真实的
#      上下架/公告（「币安将于 9 月 25 日移除 ENJ/USDC」这类）；
#   ② **将来语义**（下表）= 明确指向「将要发生」而非「刚刚发生/回顾」。
# ⚠️ 刻意**不**接受「裸日期」作为证据：中文稿的发稿戳（「PANews 9月22日消息」）必带
#    `X月X日`，用日期当证据等于没收紧（prod 实测同一 263 条：裸日期版仍豁免 108 条；
#    且正文版更宽 —— 100 条里 34 条是「今日要闻提示」这类资讯汇总）。
# prod 实测（近 7 天查询窗内、已 >3 天的 263 条现行豁免）：收紧后豁免 263 → 57（清掉
# 78%），保留的 57 条为「解锁预告（将于…解锁 / will unlock / is scheduled to unlock）」
# 「交易所上下架公告（实体）」「将于/将某时上线或关闭」等真·预定动作；ENJ 的 4 版转载
# （3 中文 + 1 英文）全部仍豁免 —— 复验报告担心的「英文截断版（无交易对、无日期）」回退
# **未出现**（该版正文含「will remove and cease trading」⇒ 命中 ②）。
# 复验收口（核验_NEW-1_NEW-2修复_e917e61 §八「英文 will see token unlocks」残留）：原判
# 「英文解锁预告句式不在 ② 表内」经 prod 只读量化后**修正** —— 真缺口其实是**两条**：
#   ① 中文「将迎来…」：原表只有「将于」，`将迎来大额解锁`（cid 8327 等）一条也不命中；
#   ② 英文 `will see <动作词>`：原 `will` 分支要求动词**紧跟** `will`，`will see` 落空。
# ⚠️ 英文这条**在 prod 上净增豁免 = 0**：源库把该标题截断在 83 字符（`…and MBG wil...`），
#    `will see` 根本没落进 `title + ai_summary`；近 60 天全库仅 2 行含 `will see`，均不在
#    7 天窗内。故 ② 属**防御性**（防未截断的英文源），真正修好 7760/8774 的是 ①。
# 量化（7 天窗、>3 天陈旧候选 2321 条、现行豁免 60 条）：两条合起来净增豁免 **5** 行 ——
# asset 7760 / 8774（cid 8072 英文截断版，靠其中文 `ai_summary` 的「将迎来」复活）、
# 8774 / 8801（cid 8327「本周 H、SOSO 及 STBL 等将迎来代币一次性大额解锁」）、
# 3994（「B.AI 热门模型权益将迎来新一轮升级」）；全为真·解锁/升级预告，无加密外误伤。
_SCHEDULED_FUTURE_RE = re.compile(
    r"将于|将要|即将|届时|倒计时|时间确定|定于|拟于|计划于"
    r"|将(?:于|在)?\s*(?:上线|上市|下架|移除|停止交易|解锁|升级|减产|减半|硬分叉"
    r"|开启|关闭|支持|调整|迁移|新增|推出|执行)"
    r"|将\s*迎来"
    r"|\b(?:scheduled|set)\s+to\b|\bupcoming\b|\bnext\s+week\b"
    r"|\bwill\s+(?:be\s+)?(?:delist|list|remov|upgrad|unlock|halt|suspend|migrat|launch)\w*"
    r"|\bwill\s+see\s+(?:\w+\s+){0,3}"
    r"(?:delist|list|remov|upgrad|unlock|halt|suspend|migrat|launch)\w*"
    r"|\bto\s+be\s+(?:delisted|listed|removed|upgraded|unlocked)",
    re.IGNORECASE,
)


def _is_scheduled_action(text) -> bool:
    """催化剂是否属「发布即预告未来动作」（生效时间必晚于发布时间）。

    见 `_SCHEDULED_ACTION_RE` / `_SCHEDULED_FUTURE_RE` 注释：这类事件的 `published_at`
    新鲜度判据系统性失真，故不参与「>N 天陈旧」剔除 —— 否则会像 ENJ 那样把**已生效**的
    硬利空丢掉。但判据必须**动作词 + 具体性证据**两条齐备（复验 NEW-1），否则退化为
    「凡是含 upgrade/list/上线 字样的旧闻都恒新鲜」。
    """
    s = str(text or "")
    if not s or not _SCHEDULED_ACTION_RE.search(s):
        return False
    return (_catalyst_entity(s) is not None
            or bool(_SCHEDULED_FUTURE_RE.search(s)))


# 审计 P1-1（审计_盘面异动告警邮件_3封_2026-09-26 §四.P1-1）：跨语种转载未去重。
# 实测为 **4** 条：火星财经·中 / PANews·中 / ChainCatcher·中 / 英文原文。一条新闻计成 4 条，
# 「净空 4」虚高四倍，并放大 P0-1/P0-2 的污染幅度。
# 该去重的作用域是**单个 asset**（查询已按 `ci.asset_id` 过滤），故按「交易所 + 动作 +
# 币种清单」的**实体**做二次合并 —— 跨语种、跨截断长度均可归一。
# ⚠️ 判据刻意**要求三项齐全**（缺一返回 None 即回退精确标题键），且「清单互为前缀」只在
#    **交易所+动作相同**时才生效：历史上「短标题是长标题纯前缀」的合并策略曾把不同公告
#    并成一条（误合并 208 组 / 吞掉 249 条），故此处只认「币种/交易对」形态的 token，
#    不从自由文本里抓任意大写词。
_FP_EXCHANGES = (
    ("binance", re.compile(r"币安|binance", re.IGNORECASE)),
    ("okx", re.compile(r"欧易|okx", re.IGNORECASE)),
    ("htx", re.compile(r"火币|huobi|htx", re.IGNORECASE)),
    ("upbit", re.compile(r"upbit", re.IGNORECASE)),
    ("bithumb", re.compile(r"bithumb", re.IGNORECASE)),
    ("coinbase", re.compile(r"coinbase", re.IGNORECASE)),
    ("bybit", re.compile(r"bybit", re.IGNORECASE)),
    ("kraken", re.compile(r"kraken", re.IGNORECASE)),
    ("bitget", re.compile(r"bitget", re.IGNORECASE)),
    ("mexc", re.compile(r"mexc", re.IGNORECASE)),
    ("kucoin", re.compile(r"库币|kucoin", re.IGNORECASE)),
    ("gate", re.compile(r"gate\.io|\bgate\b", re.IGNORECASE)),
    ("poloniex", re.compile(r"poloniex", re.IGNORECASE)),
)
_FP_ACTIONS = (
    ("delist", re.compile(r"移除|下架|停止交易|delist|remov", re.IGNORECASE)),
    ("list", re.compile(r"上线|上市|新增.{0,8}交易对|list", re.IGNORECASE)),
    ("unlock", re.compile(r"解锁|unlock", re.IGNORECASE)),
    ("upgrade", re.compile(r"升级|硬分叉|upgrade|hard\s*fork", re.IGNORECASE)),
    ("halving", re.compile(r"减半|减产|halving", re.IGNORECASE)),
    ("migrate", re.compile(r"迁移|swap\s+and\s+rename|migrat", re.IGNORECASE)),
    ("halt", re.compile(r"暂停|halt|suspend", re.IGNORECASE)),
)
# 币种成分只认**交易对/cashtag 形态**（`ENJ/USDC`、`ENJUSDT`、`$ENJ`），不认自由文本里的
# 大写词 —— 后者在中英混排/机构缩写（NYC、KYC…）下会把同一事件的指纹拆开或拉近。
_FP_QUOTES = "USDT|USDC|BUSD|FDUSD|TUSD|USDP|BTC|ETH|BNB|TRY|EUR|BRL"
# 结尾用 `(?![A-Za-z0-9])` 而**不是** `\b`：`\b` 走 Unicode 词字符判定，中文也是词字符，
# 于是 `TNSR/USDC及 TURTLE/USDC`（prod 实测的 PANews 版正文）里 `…USDC及` 判不出边界
# ⇒ 漏掉 TNSR、清单与其它版错位一位，前缀判等随之失败（一条也合并不了）。
_FP_PAIR_RE = re.compile(
    rf"\$([A-Za-z0-9]{{2,15}})(?![A-Za-z0-9])"
    rf"|\b([A-Z0-9]{{2,15}})(?:/|-)(?:{_FP_QUOTES})(?![A-Za-z0-9])"
    rf"|\b([A-Z0-9]{{2,15}})(?:USDT|USDC|FDUSD)(?![A-Za-z0-9])"
)


def _catalyst_entity(text) -> tuple[str, tuple[str, ...]] | None:
    """催化剂**实体**：(交易所|动作, 币种清单·按正文出现顺序)。

    三项中任一缺失即返回 None（调用方回退精确标题键）—— 见上方注释对误合并的约束。

    ⚠️ 传参必须是**相对完整**的正文（`asset_catalyst.body_text`），**不能**用
    `title`/`ai_summary`：实测 ENJ 的四版转载标题被源站截到 83 字，币种清单在
    「…AIXBT/USDC、DOLO/US…」处断掉（英文版整段清单都没进标题）⇒ 用标题算指纹
    时四版会得到 4 个互不相等的清单，一条也合并不了。

    清单**不排序**、也不要求两版完全相等：源站对同一公告的截断长度各不相同（实测
    ENJ 四版正文分别含 7/6/7/7 个交易对，短的那版正是长版的前缀）⇒ 判等下沉为
    「同交易所+同动作，且两份清单互为前缀」（见 `_same_catalyst_batch`）。
    """
    s = str(text or "")
    exchange = next((name for name, rx in _FP_EXCHANGES if rx.search(s)), None)
    if not exchange:
        return None
    action = next((name for name, rx in _FP_ACTIONS if rx.search(s)), None)
    if not action:
        return None
    syms: list[str] = []
    for m in _FP_PAIR_RE.finditer(s):
        tok = (m.group(1) or m.group(2) or m.group(3) or "").upper()
        if tok and tok not in syms:
            syms.append(tok)
    if not syms:
        return None
    return (f"{exchange}|{action}", tuple(syms))


def _same_catalyst_batch(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """两份币种清单是否属**同一条公告**的两次截断（同交易所+同动作已在上层判过）。

    清单按正文出现顺序截断 ⇒ 短者必为长者的**前缀**（实测 ENJ 的 7 vs 6）。
    用顺序比较而非集合相等：集合相等会把「7 个 vs 6 个」这种同源截断判成两条公告。

    单元素清单不具备判别力（不同批次也可能只截到一个交易对），故只有**两版都列出
    ≥ 2 个交易对**时才接受前缀式合并；长度为 1 的要求完全相等。
    """
    if a == b:
        return True
    n = min(len(a), len(b))
    return n >= 2 and a[:n] == b[:n]


def _get_resonance(conn, symbol: str, asset_id: int | None) -> dict:
    """返回 {event: [...], catalyst: [...], catalyst_dir: {...}, kol: [...]} 三段共振。

    biz.event_watchlist.symbol 同样存裸符号，故事件段也必须用候选序列查询
    （原样查询在本库「数学上恒 0」）。
    催化剂**去重后**计数，并给出方向构成（审计 P0-2：原实现只 `len()`、不看
    `impact_direction` 也不去重，把转载与利空都算成「共振」）。
    """
    out: dict = {"event": [], "catalyst": [], "kol": [],
                 # KOL 明细只留 `RESONANCE_MSG_MAX` 条，`kol_total` 是**截断前**总数
                 # （`count(*) OVER ()`）—— 未关联币在第 3 段前就 return，故此处必须
                 # 预置 0，否则渲染层读不到该键。
                 "kol_total": 0,
                 "catalyst_dir": {"bullish": 0, "bearish": 0, "neutral": 0},
                 # 审计 OPT-2：**新鲜**（published_at ≥ fresh_cut）方向构成 —— 陈旧
                 # 旧闻不应推高方向 conviction（ARB 实测 17 条里 10 条 >3 天）。
                 "catalyst_dir_fresh": {"bullish": 0, "bearish": 0, "neutral": 0},
                 "catalyst_raw": 0,
                 # 审计 N1：最新一条催化剂的 published_at 与「>CATALYST_STALE_DAYS 天」的
                 # 条数，供渲染层披露新鲜度（7 天窗口会把上周/已过期催化剂也算进共振）。
                 "catalyst_latest": None, "catalyst_stale": 0,
                 # 审计 O6：全量（去重后）结构化明细，仅供告警落 `detail` 快照回放用，
                 # **不参与渲染** —— 渲染取 `catalyst`（≤RESONANCE_MSG_MAX 条，见下）
                 # 与方向构成计数（`catalyst_dir`）。
                 "catalyst_all": [],
                 # 是否关联到 core.asset。未关联 ⇒ 催化剂/KOL 两段**无从查询**，
                 # 渲染时必须是 n/a 而不是 0（审计 P2-3：0 与「没这个数据」不可辨）。
                 "asset_linked": bool(asset_id)}
    # 1) 事件预置（领先型）。`ORDER BY` 让「仅列最新 N 条」的「最新」成立（此前无序，
    # 展示顺序随物理行序漂移）；`event` 的**长度**即计数，与排序无关 ⇒ 口径不变。
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT event_type, event_date, event_pct, detail, source_ref "
            "FROM biz.event_watchlist "
            "WHERE symbol = ANY(%s) ORDER BY event_date DESC NULLS LAST, id DESC",
            (_symbol_candidates(symbol),))
        for r in cur.fetchall():
            is_unlock = r["event_type"] == "unlock"
            ev = {
                # 解锁 = 新增流通（抛压）⇒ 利空；链上转账方向不明 ⇒ 中性，不臆断
                "dir": "bearish" if is_unlock else "neutral",
                "kind": "🔓 解锁" if is_unlock else "🔄 链上转账",
                "text": str(r["detail"] or "").strip(),
                "date": str(r["event_date"])[:10] if r["event_date"] else None,
            }
            # 审计 N-A56-1/地址显示：链上转账「最大一笔」的链/地址来自
            # `source_ref.max_tx`（生产者用 LATERAL + ORDER BY value_usd DESC 取真实
            # 最大笔，**非**三个独立 MAX() 的混搭元组）。此处置入 `addr` 键，
            # 渲染层另起一行完整展示（豁免摘要 90 字截断）—— 只透传，不做取舍。
            _src = r.get("source_ref")
            if isinstance(_src, str):
                try:
                    _src = json.loads(_src)
                except Exception:
                    _src = None
            _max_tx = (_src or {}).get("max_tx") if isinstance(_src, dict) else None
            if isinstance(_max_tx, dict) and (
                    _max_tx.get("from_address") or _max_tx.get("to_address")):
                ev["addr"] = {
                    "chain": _max_tx.get("chain"),
                    "from": _max_tx.get("from_address"),
                    "to": _max_tx.get("to_address"),
                    # 复验 N-567-3：tx_hash 生产者已采集但此前被丢弃 ⇒ 透传供
                    # 渲染层展示（完整哈希，供复制到区块浏览器核对）。
                    "tx": _max_tx.get("tx_hash"),
                }
            out["event"].append(ev)

    if not asset_id:
        return out
    # 2) 催化剂（已发布，确认型）：多取候选以便「归一标题」去重后仍有 4 条可展示
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            """
            SELECT ac.title, ac.ai_summary, ac.body_text, ac.published_at,
                   ci.impact_direction, ci.impact_strength
            FROM biz.catalyst_impact ci
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = ci.catalyst_id
            WHERE ci.asset_id = %s AND ac.published_at > NOW() - make_interval(days => %s)
            ORDER BY ac.published_at DESC LIMIT 20
            """,
            (asset_id, CATALYST_DAYS),
        )
        rows = cur.fetchall()
    out["catalyst_raw"] = len(rows)
    seen: set[str] = set()
    seen_raw: list[tuple[str, str]] = []   # (归一键, 原始标题) —— 截断转载判等用（P2-N11）
    seen_fp: list[tuple[str, tuple[str, ...]]] = []   # 实体（交易所|动作 + 有序币种清单）
    seen_sum: list[tuple[str, str | None]] = []   # (摘要骨架, UTC 日) —— 跨语言转载（N-0928-3）
    fresh_cut = datetime.now(timezone.utc) - timedelta(days=CATALYST_STALE_DAYS)
    for r in rows:
        # 复验 P2-N8：占位符标题（title='null' 等）无可用信息，丢弃后再去重
        # —— 否则它会占掉一个方向名额、并可能与真实标题争同一去重键。
        if _is_placeholder_title(r["title"]):
            continue
        # 去重键长度 40 → 80（复验 P1-N1）：英文新闻大量以固定模板开头
        # （"According to the announcement from Binance, the …"），前 40 个字母数字
        # 字符全是模板，真正内容在第 40 之后 ⇒ 截断会**把不同公告并成一条**。
        # 近 30 天实测（`catalyst_impact ⋈ asset_catalyst`，4,394 行）：旧口径
        # 误合并 208 组 / 吞掉 249 条独立新闻、77/642=12.0% 资产的条数被低估，
        # 并让「利空为主」的红色警示漏报；改为 80 后误合并 1 组（唯一 key 2856，
        # 完整归一 2857，几乎无损）。
        key = _norm_title(r["title"])[:80]
        raw = str(r["title"] or "").strip()
        if not key or key in seen or _is_repost_of_truncated(key, raw, seen_raw):
            continue
        # N-0928-3：跨语言/跨源**同事件**（标题语言不同 ⇒ 标题归一够不着，但 ai_summary
        # 恒为中文摘要且近乎逐字相同）⇒ 按摘要骨架 + 同日二次合并。
        pub_d0 = str(r["published_at"])[:10] if r["published_at"] is not None else None
        sum_key = _norm_summary(r.get("ai_summary"))
        if _is_similar_summary(sum_key, pub_d0, seen_sum):
            continue
        seen.add(key)
        seen_raw.append((key, raw))
        if sum_key:
            seen_sum.append((sum_key, pub_d0))
        # 审计 P1-1：跨语种转载的**实体**二次合并（见 `_catalyst_entity`）。
        # 实体为 None（三项不齐）时不做二次合并，保持原精确标题键行为。
        # 取 `body_text`（相对完整正文）—— 标题被源站截到 83 字，币种清单会在
        # 「…AIXBT/USDC、DOLO/US…」处断掉，用标题算指纹一条也合并不了。
        ent = _catalyst_entity(
            r.get("body_text") or f"{r['title']} {r['ai_summary'] or ''}")
        if ent is not None:
            ekey, syms = ent
            # 同交易所+同动作，且清单属同一条公告的两次截断 ⇒ 判为转载
            if any(k == ekey and _same_catalyst_batch(s, syms) for k, s in seen_fp):
                continue
            seen_fp.append(ent)
        d = str(r["impact_direction"] or "neutral").lower()
        d = d if d in out["catalyst_dir"] else "neutral"
        out["catalyst_dir"][d] += 1
        pub = r["published_at"]
        if pub is not None:
            if out["catalyst_latest"] is None or pub > out["catalyst_latest"]:
                out["catalyst_latest"] = pub
            # 审计 P0-3：预定动作类（下架/移除/上线/解锁/升级…）发布时间必然早于
            # 生效时间 ⇒ 不按 published_at 判陈旧（见 `_is_scheduled_action` 注释）。
            # 复验 NEW-1：判据输入**刻意**用 `title + ai_summary`（标题/摘要）而**不是**
            # `body_text` —— 与 P1-1 的取数不同源是**有意的**：P1-1 需要**完整**正文才能
            # 拿到币种清单做转载合并，而本判据只问「标题是否在预告一个将来的动作」，正文
            # 越长越会引入无关的日期/动词（prod 实测同一 263 条：摘要版留 57 条、正文版
            # 留 86 条，多出的 29 条集中在「今日要闻提示」「要闻预告」这类资讯汇总）。
            sched = _is_scheduled_action(f"{r['title']} {r['ai_summary'] or ''}")
            if pub < fresh_cut and not sched:
                out["catalyst_stale"] += 1
            else:
                out["catalyst_dir_fresh"][d] += 1  # OPT-2：新鲜方向构成
        # O6 回放用全量结构化明细（渲染层不读此键）
        out["catalyst_all"].append({
            "title": r["title"], "dir": d,
            "strength": r["impact_strength"],
            "published_at": pub,
        })
        if len(out["catalyst"]) < RESONANCE_MSG_MAX:
            # 展示文案优先取 `ai_summary`（实测近 7 天 3775/3775 填充且为中文），回退
            # 原文标题（英文为主）。`title_cn` 实测 0/3775 填充 ⇒ 不可作为展示来源。
            # 顺序 = published_at DESC ⇒ 前 N 条即「最新 N 条」，与括注方向合计同源。
            out["catalyst"].append({
                "dir": d, "strength": r["impact_strength"],
                "text": (str(r["ai_summary"] or "").strip()
                         or str(r["title"] or "").strip()),
                "date": str(pub)[:10] if pub is not None else None,
            })
    # 3) KOL 预测（滞后确认型）。`count(*) OVER ()` 取**截断前**的总数（窗口函数在
    # LIMIT 之前求值）—— 明细只留 `RESONANCE_MSG_MAX` 条，没有总数就无法披露
    # 「共 M 条，仅列最新 N 条」，读者会把截断读成漏渲染。
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            """
            SELECT direction, symbol, confidence, created_at,
                   count(*) OVER () AS total
            FROM biz.kol_signal
            WHERE asset_id = %s AND post_type = 'prediction'
              AND created_at > NOW() - make_interval(days => %s)
            ORDER BY created_at DESC LIMIT %s
            """,
            (asset_id, KOL_DAYS, RESONANCE_MSG_MAX),
        )
        rows = cur.fetchall()
    out["kol_total"] = int(rows[0]["total"]) if rows else 0
    # `biz.kol_signal.direction` 的 CHECK 约束只允许 `long`/`short`/`neutral`（NULL），
    # **不是** `up`/`down` —— 实测近 7 天 prediction 行 direction ∈ {long, neutral}。
    # 按 up/down 判会把全部 KOL 误判成中性（徽章恒灰），故此处按 long/short 映射。
    for r in rows:
        d = str(r["direction"] or "").lower()
        out["kol"].append({
            "dir": {"long": "bullish", "short": "bearish"}.get(d, "neutral"),
            # 摘要用中文方向词；徽章已表方向，此处补可读的「原话」以免整行只有徽章。
            "text": f"KOL 看{'涨' if d == 'long' else '跌' if d == 'short' else '观望'}"
                    f"（{r['symbol']}）",
            "conf": r["confidence"], "date": str(r["created_at"])[:10],
        })
    return out


# ── 场景编号口径（两套编码共用 S1..S8 编号空间，同编号语义相反）──
# 库内混有两种来源的 `scenario`：
#   · 生产口径（本 daemon `_compute_l2`）：只用 (p_dir, oi_dir) 两维 → S1..S4
#   · 设计口径（`phase_scan_main_pool.py`，未被 daemon 调度）：含 cvd_dir 三维 → S1..S8
# 生产行**也落 `cvd_dir`**（供渲染），故不能靠「有无 CVD 维」判别来源；
# 判据是 `PROD_SCENARIO_BY_DIMS[(p_dir, oi_dir)]` 是否等于行内 `scenario`。
PROD_SCENARIO_BY_DIMS = {
    ("up", "up"): "S1", ("down", "up"): "S2",
    ("up", "down"): "S3", ("down", "down"): "S4",
}
PROD_SCENARIO_DESC = {
    "S1": "多头进攻", "S2": "空头扎实", "S3": "多头减仓", "S4": "空头兑现",
}
DESIGN_SCENARIO_BY_DIMS = {
    ("up", "up", "up"): "S1", ("up", "up", "down"): "S2",
    ("down", "up", "down"): "S3", ("down", "up", "up"): "S4",
    ("up", "down", "up"): "S5", ("up", "down", "down"): "S6",
    ("down", "down", "down"): "S7", ("down", "down", "up"): "S8",
}
DESIGN_SCENARIO_DESC = {
    "S1": "多头进攻", "S2": "诱多", "S3": "空头扎实", "S4": "诱空",
    "S5": "多头兑现", "S6": "修复反弹", "S7": "跌势衰竭", "S8": "见底反弹",
}
POOL_SCENARIO_DESC = {"ACC": "蓄势(吸筹?)", "BRK": "蓄势突破"}


def _scenario_label(sig: dict) -> str:
    """按行自身维度重算「编号 + 文案」，不信任列内 `scenario` 的编码来源。

    直接用设计口径文案表渲染生产行，会把生产 S2（价↓+OI↑，真实空头）标成
    「诱多」——语义相反。故先按 (p_dir, oi_dir) 反查生产编号做来源比对，命中即
    按生产文案表渲染，否则按设计口径的 (p_dir, oi_dir, cvd_dir) 重算编号。
    """
    sc = (sig.get("scenario") or "").strip()
    if sc in POOL_SCENARIO_DESC:
        return f"{sc} {POOL_SCENARIO_DESC[sc]}"
    if sc.startswith("SQZ"):
        return sc
    p_dir, oi_dir = sig.get("p_dir"), sig.get("oi_dir")
    if p_dir in ("up", "down") and oi_dir in ("up", "down"):
        if sc == PROD_SCENARIO_BY_DIMS[(p_dir, oi_dir)]:
            return f"{sc} {PROD_SCENARIO_DESC[sc]}"
        cvd_dir = sig.get("cvd_dir")
        if cvd_dir in ("up", "down"):
            sc8 = DESIGN_SCENARIO_BY_DIMS[(p_dir, oi_dir, cvd_dir)]
            return f"{sc8} {DESIGN_SCENARIO_DESC[sc8]}"
    return sc or "-"


def _fmt_num(v, digits: int = 2, suffix: str = "", signed: bool = False) -> str:
    """容错数值格式化：None / 非数值 → '-'。

    审计 P2-2：原实现直接 `{v:+.2f}` 且 `dict.get(k, 0)`（键存在但值为 None 时
    不返回默认值），遇 NULL 会抛 TypeError 让**整封邮件**渲染失败。
    """
    if v is None:
        return "-"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "-"
    return f"{f:+.{digits}f}{suffix}" if signed else f"{f:.{digits}f}{suffix}"


def _fmt_usd(v: float) -> str:
    """美元金额缩写：-1.2M / +340K（审计 P1-3 的 CVD 幅度渲染）。"""
    a = abs(v)
    if a >= 1e6:
        return f"{v / 1e6:+.2f}M"
    if a >= 1e3:
        return f"{v / 1e3:+.1f}K"
    return f"{v:+.0f}"


def _catalyst_total(cd: dict) -> int:
    """催化剂「归一标题去重后」的全量条数 = 方向构成三项之和（≤20）。

    复验 P1-N2：卡片里的 `N` 原取明细列表长度（只留前 4 条），与括注方向合计
    （≤20）不是同一集合 —— 实测会渲染出「催化剂 4（9多/1空/9中）」这种自相矛盾的
    结果（全库 282 币中 35 个、12.4% 命中）。两处统一用本函数。
    """
    return sum(int(cd.get(k, 0)) for k in ("bullish", "bearish", "neutral"))


def _others_clause(kinds: list[str], *exclude: str) -> str:
    """标题「另有币…」并列子句（N-62B-1）。

    排除已由主句陈述的形态（`exclude`），避免同一批单币时出现「无催化剂条目，另有币无催化剂」
    这类同义重复 —— 主句与并列句必须描述**不同**的币。
    """
    rest = [k for k in kinds if k not in exclude]
    return f"，另有币{'、'.join(rest)}" if rest else ""


def _alert_title(items: list[dict]) -> str:
    """邮件标题按**实际**共振条数生成，并给出催化剂方向构成。

    审计 P1-1：原为硬编码「含共振」，与内容相反。
    复验 P2-N6：只报总数会把利空也算成「多重共振支持」——实测「含共振 8 条」里
    6 条是利空/中性，故补方向构成。
    复验 P1-N2：条数必须取**去重后的全量**（`catalyst_dir` 合计；明细列表只留前 4 条，
    直接 `len()` 会与括注合计口径不同源）。
    复验 N-786-1/N-786-2（2026-09-23）：标题是**列表页唯一可见**处，陈旧催化剂在此
    同样必须剔除（原实现只在卡片剔除）——否则「净多11（新鲜净多2）」仍会推高
    direction conviction。故标题方向段改用 `catalyst_dir_fresh`，覆盖币数亦按**新鲜**
    催化剂计（与 OPT-2「陈旧不算数」口径统一）；`event`/`kol` 遵循各自窗口（随新鲜并存）。
    """
    n_res = 0        # 新鲜口径的共振条数（覆盖币数 / 密封边界用）
    n_res_all = 0    # 全量口径（标题「含共振 N 条」，与卡片「催化剂 N」一致）
    all_coins = 0  # 审计 N-416-3：有全量共振的**币数**（与 `n_res_all` 同窗，作覆盖分母）
    has_stale = False  # 全量催化剂 >0 但新鲜为 0（N-786-2 密封边界）
    has_zero_cat = False  # **已关联**且催化剂真为 0 条（N-786-4：不得误述「全部 >3 天」）
    has_unlinked = False  # N-62B-1：资产未关联 ⇒ 催化剂/KOL 段**无从查询**（n/a ≠ 0）
    fresh_bull = fresh_bear = fresh_neut = 0
    for it in items:
        res = it["resonance"]
        cd = res.get("catalyst_dir") or {}
        cdf = res.get("catalyst_dir_fresh") or {}
        ctot = _catalyst_total(cd)
        f_coin = (int(cdf.get("bullish", 0)) + int(cdf.get("bearish", 0))
                  + int(cdf.get("neutral", 0)))
        # N-786-1：标题方向段用**新鲜**口径（陈旧旧闻不推高 conviction）
        fresh_bull += int(cdf.get("bullish", 0))
        fresh_bear += int(cdf.get("bearish", 0))
        fresh_neut += int(cdf.get("neutral", 0))
        # N-786-2：覆盖币数按**新鲜**计（只有陈旧催化剂的币不算「有共振」）
        coin_n = len(res["event"]) + f_coin + len(res["kol"])
        coin_n_all = len(res["event"]) + ctot + len(res["kol"])
        n_res += coin_n
        n_res_all += coin_n_all
        if coin_n_all:
            all_coins += 1
        if ctot > 0 and f_coin == 0:
            has_stale = True
        # N-62B-1：卡片侧已确立「0 ≠ n/a」（L2006/L2048 对未关联渲染 n/a）⇒ 标题侧
        # 也必须区分：未关联既不算「有陈旧催化剂」，也不算「催化剂真为 0 条」。
        if not res.get("asset_linked", True):
            has_unlinked = True
        elif ctot == 0:
            has_zero_cat = True
    # N-62B-1：本批并存的「非新鲜方向」形态（零催化剂 / 未关联），两条返回路径共用
    # —— 旧实现只看 `has_zero_cat`，混合批次会把未关联币一起说成「无催化剂条目」。
    kinds = []
    if has_zero_cat:
        kinds.append("无催化剂")
    if has_unlinked:
        kinds.append("未关联资产")
    if not n_res:
        # N-786-2：密封边界——整批共振全为 0 时，若存在「有催化剂但全 >3 天」的币，
        # **不得**印「纯盘面信号，无共振」（那是事实错误：有催化剂，只是陈旧）⇒ 改口径披露。
        # N-90EC-1：**密封边界同样必须三态化**——旧实现用单一 `has_stale` 布尔，判不出
        # 「本批还同时含零催化剂币」；实测近 7 天 6 批真实触发（最强 `09-23 00:32:30`
        # 的 4 币批里 3 币零催化剂，标题却断言「催化剂**全部** >3 天」）⇒ 与非密封侧同族措辞。
        # N-2B4D-1：本支文案核与图例、非密封侧**逐字一致**（「含仅陈旧条目，另有币无催化剂」）。
        if has_stale:
            if kinds:
                return (f"🚨 盘面异动告警：{len(items)} 币高置信信号"
                        f"（无新鲜共振；含仅陈旧条目{_others_clause(kinds)}）")
            return (f"🚨 盘面异动告警：{len(items)} 币高置信信号"
                    f"（无新鲜共振；催化剂全部 >{CATALYST_STALE_DAYS} 天，不计方向）")
        if has_unlinked:
            # N-62B-1（弱形式，线上 4/123 批可达）：未关联币的催化剂/KOL 栏渲染 n/a ⇒
            # 标题不得断言「无共振」（对它是无从查询，不是事实为空）。已关联且确为 0 条
            # 的币不在此列（那仍是事实空集）⇒ 保持 S1 原文案，把改动面压到最小。
            return (f"🚨 盘面异动告警：{len(items)} 币高置信信号"
                    f"（纯盘面信号；未关联资产，催化剂 n/a"
                    f"{_others_clause(kinds, '未关联资产')}）")
        return f"🚨 盘面异动告警：{len(items)} 币高置信信号（纯盘面信号，无共振）"
    # 审计 OPT-1：原「含共振 N 条」为全批累加，多币批次易被误读为「整批都有共振」
    # （实测「5 币…11 条」实为 5 币里只有 1 币有）⇒ 并列覆盖币数。
    # 审计 N-416-3：条数（全量窗）与覆盖币数必须**同窗**；新鲜窗只在方向段出现。
    # 审计 N-923-1：单币批次的「（1/1 币）」与条数重复 ⇒ 仅多币时渲染，且方向段用
    # 「新鲜」**前缀**而非「（已剔除陈旧）」**后缀** —— 后者在无陈旧可剔时（实测
    # 46% 共振币）是虚假暗示，且「新鲜」二字与图例「方向段用新鲜口径」天然一致。
    cover_txt = (f"（{all_coins}/{len(items)} 币）" if len(items) > 1 else "")
    dir_txt = ""
    # N-0F7-1：本支原为**唯一**不读 has_zero_cat / has_unlinked 的返回路径 —— 同封邮件里
    # 卡片对未关联币渲「催化剂n/a」、对已关联真 0 条币渲「催化剂0」，标题却把两者一并并进
    # 单向度计数串（实测 09-22 11:47 的 4 币批：1 新鲜 + 1 未关联 + 2 真 0 ⇒ 标题只印
    # 「催化剂新鲜 0多/0空/1中」，读者会把 4 币全读成已覆盖）⇒ 与其余五支同族补并列子句。
    if fresh_bull or fresh_bear or fresh_neut:
        dir_txt = f"，催化剂新鲜 {fresh_bull}多/{fresh_bear}空/{fresh_neut}中"
        # 审计 O2：中性条不计入方向。只报「多/空/中」时，扫读者会把「4多/0空/2中」
        # 读成强多；补「净多 = 多−空」，让中性不增强 direction conviction。
        if fresh_bull != fresh_bear:
            dir_txt += (f"，净{'多' if fresh_bull > fresh_bear else '空'}"
                        f"{abs(fresh_bull - fresh_bear)}")
        dir_txt += _others_clause(kinds)
    # N-416-1：非「有新鲜方向」时按**逐币事实**三分支——旧实现用全局布尔优先级，
    # 混合批次（既有零催化剂币、又有全陈旧币）会二选一而把另一侧说错
    #（`has_zero_cat` 抢先 ⇒ 全陈旧币被误述「无催化剂条目」，反之同理）。
    # N-62B-1：补第 4 分支（未关联）——未关联币的催化剂/KOL 栏渲染 n/a，若此处无分支
    # 会**落空档**（n_res 由事件段供、催化剂无从查询，标题既不报口径也不报 n/a）。
    elif has_stale and has_zero_cat:
        dir_txt = f"，催化剂新鲜条目 0（含仅陈旧条目{_others_clause(kinds)}）"
    elif has_stale:
        # N-786-3：全陈旧 ⇒ 新鲜方向根本不存在，不得说成「多空持平」（含义相反）。
        # N-62B-1：若同批另有未关联币，「全部 >X 天」对它不成立 ⇒ 退一级用「含」措辞。
        _base = (f"全部 >{CATALYST_STALE_DAYS} 天，不计方向" if not has_unlinked
                 else "含仅陈旧条目")
        dir_txt = f"，催化剂新鲜条目 0（{_base}{_others_clause(kinds)}）"
    elif has_zero_cat:
        # N-786-4：本批存在「催化剂真为 0 条」的币（n_res 由 event/KOL 贡献）——不得
        # 断言「全部 >3 天」（卡片会显示「催化剂0」，同封邮件自相矛盾）。
        dir_txt = f"，催化剂新鲜条目 0（无催化剂条目{_others_clause(kinds, '无催化剂')}）"
    elif has_unlinked:
        # N-62B-1：该仓位未关联 core.asset ⇒ 卡片为「催化剂n/a · KOL n/a」，标题不得
        # 断言「无催化剂条目」（那是 0，与 n/a 语义相反）。
        dir_txt = "，催化剂 n/a（未关联资产，非 0）"
    # N-786-5：**报告口径**（「含共振 N 条」= 全量，与卡片主数字「催化剂 N」一致）；
    # 方向段才用新鲜口径。原实现把 N 也改成新鲜，导致标题「含共振 6 条」与卡片
    #「催化剂 17」两个数字打架、且图例未声明。
    return (f"🚨 盘面异动告警：{len(items)} 币高置信信号"
            f"（含共振 {n_res_all} 条{cover_txt}{dir_txt}）")


# ── 卡片相对强度（仅用于排序与强度条，审计 §三.6） ────────────────
# 原实现按 signal_ts 平铺、同色卡片：量比 8.55x / OI +7.97% 的币与 2.69x / +2.67%
# 的在视觉上完全等价。这里给一个**可解释**的相对量：
#   基量 = 量比 × |OI 增速|
#   共振方向与结论一致 ×1.15，相悖 ×0.75，无方向数据不加不扣
#   （共振方向取 `catalyst_dir_fresh` 新鲜口径，陈旧旧闻不加不扣 —— 审计 P0-2）
#   CVD 与结论同向 ×1.05
# 只做本封邮件内的相对强弱（绝对阈值无基准；审计 P2-5 亦警示均值会被离群值绑架），
# 故图例明确写「非胜率」，不对外宣称命中率。
STRENGTH_BONUS_ALIGNED = 1.15
STRENGTH_PENALTY_CONFLICT = 0.75
STRENGTH_BONUS_CVD = 1.05
STRENGTH_BAR_CELLS = 5
# BRK 的 oi_chg_pct 为 None（突破判定只用价+量，生产者刻意不落 OI 增速）
# ⇒ 基量 |vol_ratio × 0| = 0 ⇒ 强度条整体不渲染、混排时**永远垫底**，哪怕
# vol_ratio = 4.05x（工单 P2-5，实物复现 id=1159 LAUSDT）。
# 缺 OI 增速时以「等当量」代替单因子，使 BRK 与主池强度可比。
# ⚠️ 3.0 是**临时等当量**（BRK 门槛即 BRK_VOL_RATIO=3.0），待 BRK 样本积累后按
#    实际分布标定；勿据单样本调整。
BRK_STRENGTH_OI_EQUIV = 3.0
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"


def _alert_strength(it: dict) -> float:
    sig, res = it["signal"], it["resonance"]
    oi_chg = sig.get("oi_chg_pct")
    if oi_chg is None and sig.get("scenario") == "BRK":
        oi_chg = BRK_STRENGTH_OI_EQUIV  # 见常量注释（P2-5）
    base = abs(float(sig.get("vol_ratio") or 0) * float(oi_chg or 0))
    up = sig.get("p_dir") == "up"
    # 审计 P0-2（审计_盘面异动告警邮件_3封_2026-09-26）：共振方向读**新鲜**口径。
    # 原读 `catalyst_dir`（7 天全量窗）⇒ 一条陈旧旧闻把强度压低 25%（实测 DASH
    # 11.28×5.42=61.2 → ×0.75 = 45.9，邮件印 46.0；ENJ 26.6 → 19.9），而同一封
    # 邮件的标题/卡片已声明该批旧闻「不计方向」。该分数同时驱动卡片排序。
    cd = res.get("catalyst_dir_fresh") or {}
    bull, bear = int(cd.get("bullish", 0)), int(cd.get("bearish", 0))
    if bull != bear:
        aligned = (up and bull > bear) or (not up and bear > bull)
        base *= STRENGTH_BONUS_ALIGNED if aligned else STRENGTH_PENALTY_CONFLICT
    if sig.get("cvd_dir") and sig.get("cvd_dir") == sig.get("p_dir"):
        base *= STRENGTH_BONUS_CVD
    return base


def _strength_bar(score: float, top: float, color: str) -> str:
    """五格强度条（▉ 实 / ░ 虚）+ 原始分数，按本封邮件最高分**对数**归一。

    复验 P2-N5：线性归一时第 2/3 名常被压成同一格（实测 EPIC 7.26 与 APT 8.81
    同为 1 格，相对强弱被抹平）；对数域下二者分列为 2 / 3 格。条后附原始分数，
    保证量化信息零丢失（口径仍是本封邮件内相对值，见图例，非胜率）。
    """
    if top <= 0 or score <= 0:
        return ""
    n = max(1, min(STRENGTH_BAR_CELLS,
                   int(round(math.log1p(score) / math.log1p(top) * STRENGTH_BAR_CELLS))))
    return (f"<span style='color:{color};letter-spacing:1px'>{'▉' * n}</span>"
            f"<span style='color:#d1d5db;letter-spacing:1px'>"
            f"{'░' * (STRENGTH_BAR_CELLS - n)}</span>"
            f"<span style='color:#6b7280;font-size:11px'> {score:.1f}</span>")


# 复验 P2-N9 / P2-N11：**OI 物性阈值**（%）。`oi_dir` 由 `oi_chg > 0` 二值化 ⇒ OI 只动
# +0.2% 也判 `up`。该阈值有两个消费方：
#   ① 卡片 OI 段：`|oi_chg| < 阈值` 时渲染「OI 持平 ±X%」而非「OI up ±X%」——否则读者
#      看到「OI up」会以为 OI 明显扩张，进而无法解释强度条为何只有 0.5 分（强度 =
#      量比 × |OI 增速|，OI 持平则分数必然贴地。实物 id=1303 AVAUSDT）；
#   ② CVD 机制断言（「杠杆驱动」/「空头回补」）：扩张不足该幅度时只描述现货侧、
#      不下机制结论（实物 id=1286 ENAUSDT：OI +0.04% 却断言「杠杆驱动（OI 增）」）。
# `oi_dir` 本身仍用于 S1~S4 场景分类与 regime 判定，不受影响。
OI_FLAT_PCT = 0.5


# 共振消息明细的方向徽章配色：沿用文件内既有中文惯例（多头=红 / 空头=绿），
# 与卡片左框、`↑做多` 用色同源，避免同一封邮件里两套方向配色。
_DIR_CN = {"bullish": ("利多", "#ef4444", "#fee2e2"),
           "bearish": ("利空", "#22c55e", "#dcfce7"),
           "neutral": ("中性", "#6b7280", "#f1f5f9")}


def _render_resonance_msgs(res: dict) -> str:
    """卡片内「共振消息」明细块：事件预置 / 催化剂 / KOL 三段**逐条展开**。

    此前三段只渲染 `len()`（「事件2 · 催化剂5（…） · KOL 1」），消息本体
    （`res['event']/['catalyst']/['kol']`）全仓从未被渲染 —— 收件人看得到「有几条」
    却看不到「是什么」，催化剂段真正可读的内容（`ai_summary` 中文摘要）完全不可见。

    截断口径：每段最多 `RESONANCE_MSG_MAX` 条，超出时以「共 M 条，仅列最新 N 条」
    显式披露 —— 卡片主数字「催化剂 N」是去重后**全量**（≤20），不披露会被读成漏渲染。
    `total` 必须与主数字**同源**（催化剂取 `_catalyst_total`，KOL 取截断前的
    `kol_total`），否则披露本身会变成新的口径不一致。

    兼容：`_get_resonance` 现返回 dict 元素，但历史落库的 `resonance_snapshot` 里是
    字符串（旧版 `f"{title}（{dir}/{strength}，{date}）"`）⇒ 非 dict 时按纯文本渲染。
    """
    groups = (
        ("📅 事件预置", res.get("event") or [], len(res.get("event") or [])),
        ("📰 催化剂", res.get("catalyst") or [],
         _catalyst_total(res.get("catalyst_dir") or {})),
        ("🗣 KOL 预测", res.get("kol") or [], int(res.get("kol_total") or 0)),
    )
    blocks = []
    for label, msgs, total in groups:
        if not msgs:
            continue
        rows = []
        for m in msgs[:RESONANCE_MSG_MAX]:
            if not isinstance(m, dict):
                m = {"text": str(m)}
            txt = str(m.get("text") or "").strip() or "（无摘要）"
            if len(txt) > RESONANCE_MSG_CHARS:
                txt = txt[:RESONANCE_MSG_CHARS - 1] + "…"
            name, fg, bg = _DIR_CN.get(str(m.get("dir")), _DIR_CN["neutral"])
            # 2026-10-03 审计③：催化剂只罗列、无「权重」展示 ⇒ 按 impact_strength 补强弱标签。
            _st_cn = {"strong": "强", "medium": "中", "weak": "弱"}.get(
                str(m.get("strength") or "").lower(), "")
            strength = (f"<span style='color:#9ca3af;font-size:10px'>权重{_st_cn}</span> "
                        if _st_cn else "")
            kind = (f"<span style='color:#6b7280'>{html.escape(str(m['kind']))}</span> "
                    if m.get("kind") else "")
            conf = (f" <span style='color:#9ca3af'>conf {float(m['conf']):.2f}</span>"
                    if m.get("conf") is not None else "")
            date = (f" <span style='color:#9ca3af'>{html.escape(str(m['date']))}</span>"
                    if m.get("date") else "")
            # 地址明细（审计「大额转账显示地址」诉求）：完整地址**另起一行**，monospace
            # + word-break:break-all（手机端不溢出），且**豁免**上方摘要的
            # RESONANCE_MSG_CHARS 截断 —— 否则 42 字地址会被拦腰砍断成残缺串，
            # 复制出来无法查标签（恰好废掉展示地址的用途）。
            addr_html = ""
            _a = m.get("addr")
            if isinstance(_a, dict) and (_a.get("from") or _a.get("to")):
                _chain = html.escape(str(_a.get("chain") or "?"))
                _fr = html.escape(str(_a.get("from") or "?"))
                _to = html.escape(str(_a.get("to") or "?"))
                _tx = str(_a.get("tx") or "").strip()
                # tx_hash 另起一行（完整、可复制到区块浏览器）；仅在有值时渲染。
                _tx_html = (
                    "<div style='font-family:ui-monospace,Consolas,Menlo,monospace;"
                    "font-size:10px;word-break:break-all;color:#6b7280'>"
                    f"tx {html.escape(_tx)}</div>") if _tx else ""
                addr_html = (
                    "<div style='font-family:ui-monospace,Consolas,Menlo,monospace;"
                    "font-size:10px;word-break:break-all;color:#374151;margin-top:1px'>"
                    f"最大一笔 · {_chain} · {_fr} → {_to}</div>"
                    f"{_tx_html}")
            rows.append(
                f"<div style='margin-top:3px'>"
                f"<span style='background:{bg};color:{fg};font-size:10px;padding:0 4px;"
                f"border-radius:2px;font-weight:700'>{name}</span> {strength}{kind}"
                f"<span style='color:#111'>{html.escape(txt)}</span>{conf}{date}</div>"
                f"{addr_html}")
        tail = (f" <span style='color:#9ca3af'>（共 {total} 条，仅列最新 {len(rows)} 条）</span>"
                if total > len(rows) else "")
        blocks.append(f"<div style='margin-top:4px'>"
                      f"<span style='color:#374151;font-weight:600'>{label}</span>"
                      f"{tail}{''.join(rows)}</div>")
    if not blocks:
        return ""
    return ("<div style='margin:4px 0 0;padding:6px 8px;background:#fff;"
            "border:1px solid #e5e7eb;border-radius:4px;font-size:11.5px;line-height:1.5'>"
            + "".join(blocks) + "</div>")


def _median(vals: list[float]) -> float | None:
    """简易中位数（纯本地，避免为一次调用引入 statistics 依赖）。"""
    if not vals:
        return None
    vs = sorted(vals)
    n = len(vs)
    mid = n // 2
    return vs[mid] if n % 2 else (vs[mid - 1] + vs[mid]) / 2


def _render_market_event_card(card_no: int, rep: dict, members: list[dict],
                              arrow_color: str, dir_label: str, up: bool) -> str:
    """同根破位合并后的「市场级事件」卡（工单 SCAN-MERGE-001）。

    `rep` = 组内最强信号（`it` 结构），`members` = 其余成员（按强度降序，均含
    `signal`）。一张卡回答「市场做了什么」：方向 + 币数 + 触发根 + 量比/涨跌幅区间 +
    前 `MERGE_BRK_CHIPS` 币清单。**不含**逐币共振/CVD/OI/开仓依据（事件卡的本质是
    同根，逐币属性属第二层信息）。纯本地 HTML 组装，无 DB / 无全局。
    """
    rank = _CIRCLED[card_no] if card_no < len(_CIRCLED) else f"{card_no + 1}."
    n = 1 + len(members)                     # 组规模（代表 + 成员）
    sig = rep.get("signal") or {}
    bar_root = _brk_bar_root(sig) or ""
    bar_txt = f" · 触发根 {fmt_bj(bar_root, '%m/%d %H:%M')}" if bar_root else ""
    # 量比中位（组内全部）、涨跌幅区间（组内全部，按方向读）
    vrs = [float(it["signal"].get("vol_ratio")) for it in [rep] + members
           if it["signal"].get("vol_ratio") is not None]
    vr_mid = _median(vrs)
    vr_txt = f"量比中位 {vr_mid:.1f}x" if vr_mid is not None else "量比 n/a"
    chgs = [float(it["signal"].get("price_chg_pct")) for it in [rep] + members
            if it["signal"].get("price_chg_pct") is not None]
    chg_txt = ""
    if chgs:
        lo, hi = min(chgs), max(chgs)
        chg_txt = (f" · 涨幅 {lo:+.2f}% ~ {hi:+.2f}%" if up
                   else f" · 跌幅 {lo:+.2f}% ~ {hi:+.2f}%")
    # 前 N 币 chips（组内按强度降序 = rep 先、members 依序）
    chips_all = [rep] + members
    shown = chips_all[:MERGE_BRK_CHIPS]
    chips = "".join(
        f"<span style='display:inline-block;margin:2px 4px 0 0;padding:1px 6px;"
        f"background:#eef2ff;border:1px solid #c7d2fe;border-radius:3px;"
        f"font-size:11.5px;color:#3730a3'>{it['signal']['symbol']}</span>"
        for it in shown)
    more = n - len(shown)
    more_txt = (f"<span style='display:inline-block;margin:2px 4px 0 0;padding:1px 6px;"
                f"background:#f3f4f6;border:1px solid #d1d5db;border-radius:3px;"
                f"font-size:11.5px;color:#6b7280'>+{more} 币</span>" if more > 0 else "")
    return (
        f"<div style='margin:8px 0;padding:10px 12px;border-left:4px solid "
        f"{arrow_color};background:#fefce8;color:#111'>"
        f"<div style='font-size:15px'>{rank} <b>市场级事件</b> "
        f"<span style='background:#fef3c7;color:#92400e;padding:1px 5px;"
        f"border-radius:3px;font-size:11px'>{n} 币</span>"
        f"<span style='color:#6b7280;font-size:12px'>蓄势池BRK{bar_txt}</span></div>"
        f"<div style='margin:2px 0 4px'><b>同根 · {dir_label}</b> "
        f"<span style='color:#374151'>{vr_txt}{chg_txt}</span></div>"
        f"<div>{chips}{more_txt}</div>"
        f"<div style='margin-top:4px'><small style='color:#6b7280'>"
        f"同 1h 根同向破位 {n} 币，视为单次市场事件；各币仍单独计入告警与冷却。</small></div>"
        f"</div>"
    )


def _render_attribution(it: dict) -> str:
    """卡片归因行（伪领先识别）。无归因数据返回空串，不打扰既有布局。"""
    attr = it.get("attribution")
    if not attr or catalyst_attribution is None:
        return ""
    try:
        return catalyst_attribution.render_attribution_html(attr)
    except Exception:  # noqa: BLE001 - 渲染失败降级为空串
        return ""


# ═══════════════════════════════════════════════════════════════
# 摘要层（2026-10-03 审计「盘面异动告警邮件」改造，方案A·对内自用版）
# 审计结论：原邮件是机器原始 dump —— 可读性差（术语无释义、结论埋在段落末尾）、
# 共振只给总数（黑盒）、「S2 空头扎实」与「不建议新开」无醒目冲突标记、
# 免责声明藏在文末图例。本层做**纯增量**改造：顶部免责前置 + 速读面板 +
# 共振分布披露 + 术语速查 + 卡片判定高亮带；既有文案与探针断言逐字保留。
# 所有函数为纯函数（只读入参，不碰 DB / 全局），可离线测试。
# ═══════════════════════════════════════════════════════════════
VERDICT_CN = {
    "pass":    ("✅ 可开",        "#15803d", "#dcfce7"),
    "watch":   ("⏸ 观望",        "#b45309", "#fef3c7"),
    "avoid":   ("⛔ 不建议新开",  "#b91c1c", "#fee2e2"),
    "observe": ("👀 观察档",      "#6b7280", "#f1f5f9"),
}


def _card_verdict(it: dict) -> tuple[str, str, str] | None:
    """卡片判定结论（可开/观望/不建议新开/观察档）+ 配色。

    真源 = `it["reason"]["tone"]`（与「🎯 开仓依据」段、批级摘要同源），避免三处
    各说各话；无 reason（离线探针/旧调用方）返回 None ⇒ 不渲染高亮带，行为不变。
    """
    reason = it.get("reason") or {}
    tone = reason.get("tone")
    if tone in VERDICT_CN:
        return VERDICT_CN[tone]
    return None


def _card_lv_txt(sig: dict) -> str:
    """卡片级别可读文案（`lv2_15m` → 「15m 级异动」；无则用 timeframe）。"""
    for t in (sig.get("context_tags") or []):
        if str(t).startswith("lv") and "_" in str(t):
            return f"{str(t).split('_')[-1]} 级异动"
    return str(sig.get("timeframe") or "-")


def _card_invalid_short(sig: dict) -> str | None:
    """失效位速览（做多「跌破」/做空「升破」+ 价格 + 幅度），与卡片主行同口径。"""
    trig, sp = sig.get("trigger_price"), sig.get("stop_loss_pct")
    if trig is None or sp is None:
        return None
    sp = float(sp)
    up = sig.get("p_dir") == "up"
    barrier = float(trig) * (1 - sp / 100) if up else float(trig) * (1 + sp / 100)
    return (f"{'跌破' if up else '升破'} {_fmt_num(barrier, 6)}"
            f"（{'-' if up else '+'}{sp:.2f}%）")


def _card_flaw_txt(it: dict) -> str:
    """一句话「核心矛盾/缺陷」：币级逆风槽 + 样本不足 + 新鲜共振相悖。

    只取币级槽（`coin=True`），批级窗口（全批共享）不混入；短句化，避免与主卡片
    完整表述重复。审计要求：矛盾必须与信号方向同屏，防止读者断章取义。
    """
    parts: list[str] = []
    reason = it.get("reason") or {}
    for s in reason.get("slots") or []:
        if not s.get("coin", True):
            continue
        txt = str(s.get("text") or "")
        if s.get("kind") == "bad":
            short = re.split(r"[〔（]", txt)[0].strip().rstrip("：:")
            if short:
                parts.append(short)
        elif s.get("kind") == "info" and "样本不足" in txt:
            parts.append("样本有限，历史参考弱")
    sig = it.get("signal") or {}
    res = it.get("resonance") or {}
    up = sig.get("p_dir") == "up"
    cdf = res.get("catalyst_dir_fresh") or {}
    f_bull, f_bear = int(cdf.get("bullish", 0)), int(cdf.get("bearish", 0))
    if up and f_bear > f_bull:
        parts.append("新鲜共振以利空为主，与做多相悖")
    elif (not up) and f_bull > f_bear:
        parts.append("新鲜共振以利多为主，与做空相悖")
    return "；".join(dict.fromkeys(parts))


def _card_logic_txt(it: dict) -> str:
    """一句话核心逻辑：场景 + 级别 + 方向涨跌 + 资金/费率/催化剂构成。"""
    sig = it["signal"]
    res = it.get("resonance") or {}
    sc = _scenario_label(sig)
    lv = _card_lv_txt(sig)
    dir_cn = "做空" if sig.get("p_dir") == "down" else "做多"
    chg = _fmt_num(sig.get("price_chg_pct"), 2, "%", signed=True)
    cvd = str(sig.get("cvd_dir") or "n/a")
    vr = _fmt_num(sig.get("vol_ratio"), 2, "x")
    fund = sig.get("funding_rate")
    fund_txt = "费率 n/a" if fund is None else f"费率 {float(fund) * 100:+.4f}%"
    cd = res.get("catalyst_dir") or {}
    cat_n = _catalyst_total(cd)
    if cat_n:
        cat_txt = (f"{int(cd.get('bullish', 0))}多/{int(cd.get('bearish', 0))}空/"
                   f"{int(cd.get('neutral', 0))}中")
    elif res.get("asset_linked", True):
        cat_txt = "无催化剂"
    else:
        cat_txt = "催化剂 n/a"
    return (f"{sc} · {lv} · {dir_cn} {chg}；CVD {cvd} · 量比 {vr} · "
            f"{fund_txt}；催化剂 {cat_txt}")


def _card_sample_weak(it: dict) -> bool:
    """卡片是否带「样本不足」披露（该档无历史依据 ⇒ 挂「样本有限」徽章）。"""
    reason = it.get("reason") or {}
    return any("样本不足" in str(s.get("text") or "")
               for s in (reason.get("slots") or []))


def _card_linkage_txt(it: dict) -> str:
    """催化剂×盘面联动的一句话解读（审计③：催化剂只罗列、不解释与信号的联动）。

    由「信号方向 × 新鲜催化剂方向」派生，回答「为什么这些消息会与信号同框」——
    例：空头信号 + 利多催化剂 = 「利好兑现 / 追高防反抽」结构，利多消息不构成空头
    反证。纯展示层解读，不改变判读；无新鲜催化剂时返回空串。
    """
    sig = it.get("signal") or {}
    res = it.get("resonance") or {}
    up = sig.get("p_dir") == "up"
    cdf = res.get("catalyst_dir_fresh") or {}
    f_bull = int(cdf.get("bullish", 0))
    f_bear = int(cdf.get("bearish", 0))
    f_neut = int(cdf.get("neutral", 0))
    if f_bull + f_bear + f_neut == 0:
        return ""
    if up:
        if f_bear > f_bull:
            return "利空催化剂与做多同框：多头缺基本面背书，警惕逆势反弹中的利空兑现"
        return "新鲜催化剂以利多为主，与做多形成基本面+盘面共振"
    if f_bull > f_bear:
        return "利多催化剂与做空同框：属「利好兑现 / 追高防反抽」结构，利多消息不构成空头反证"
    return "催化剂中性，未提供多头基本面支撑：空头结论仍由盘面（价×OI）独立驱动"


def _render_disclaimer() -> str:
    """免责/使用边界（审计：从文末图例前置到邮件最顶，醒目化）。"""
    return ("<div style='margin:0 0 8px;padding:8px 10px;background:#fff7ed;"
            "border:1px solid #fdba74;border-left:4px solid #f97316;"
            "border-radius:4px;font-size:12.5px;color:#7c2d12;line-height:1.55'>"
            "<b>⚠️ 使用边界（先读）：</b>本邮件为盘面数据分析参考，"
            "<b>不构成投资建议</b>。「高置信 / HIGH」指<b>盘面形态置信</b>"
            "（价×OI 组合达标），<b>不等于盈利概率</b>；样本不足处仅作披露、"
            "不抬高可信度。执行层仅做多，<b>空头通道仅作状态提示</b>。</div>")


def _render_quick_summary(items: list[dict]) -> str:
    """顶部「速读面板」：每币一句话结论（审计：摘要优先，明细仍在卡片）。

    机器原始 dump 缺「面向人」的摘要层：结论埋在段落末尾、读者要先读完一整张卡。
    本面板把每币的 判定 / 核心逻辑 / 风险 / 关键数据 压成数行置顶。
    """
    if not items:
        return ""
    rows = []
    for it in items:
        sig = it["signal"]
        sym = str(sig.get("symbol") or "?")
        up = sig.get("p_dir") == "up"
        arrow = "#ef4444" if up else "#22c55e"
        dir_cn = "做多" if up else "做空"
        chg = _fmt_num(sig.get("price_chg_pct"), 2, "%", signed=True)
        v = _card_verdict(it)
        v_txt_html = (f" 判定：<b style='color:{v[1]}'>[{v[0]}]</b>" if v else "")
        logic = html.escape(_card_logic_txt(it))
        flaw = html.escape(_card_flaw_txt(it))
        fund = sig.get("funding_rate")
        fund_txt = "费率 n/a" if fund is None else f"费率 {float(fund) * 100:+.4f}%"
        vr = _fmt_num(sig.get("vol_ratio"), 2, "x")
        inv = _card_invalid_short(sig)
        inv_txt = f" · 失效位 {inv}" if inv else ""
        flaw_txt = (f"<div style='color:#b91c1c'>⚠️ 风险：{flaw}</div>" if flaw else "")
        # 2026-10-03 审计③：催化剂只罗列、不解释与信号的联动 ⇒ 补一句话联动解读。
        linkage = html.escape(_card_linkage_txt(it))
        linkage_txt = (f"<div style='color:#0369a1'>🔗 联动解读：{linkage}</div>"
                       if linkage else "")
        rows.append(
            f"<div style='margin:6px 0;padding:7px 10px;background:#fff;"
            f"border:1px solid #e5e7eb;border-left:4px solid {arrow};border-radius:4px;"
            f"font-size:12.5px;line-height:1.55'>"
            f"<div><b style='color:{arrow}'>{'🟥' if up else '🟩'} {sym}</b>"
            f"<span style='color:#374151'>｜{_scenario_label(sig)} · "
            f"{_card_lv_txt(sig)} · {dir_cn} {chg}</span>{v_txt_html}</div>"
            f"<div style='color:#374151'>核心逻辑：{logic}</div>"
            f"{flaw_txt}"
            f"{linkage_txt}"
            f"<div style='color:#6b7280'>关键数据：量比 {vr} · {fund_txt}{inv_txt}</div>"
            f"</div>")
    return ("<div style='margin:8px 0 0'><div style='font-size:13px;font-weight:700;"
            "color:#0f172a'>📌 一句话速读</div>" + "".join(rows) + "</div>")


def _render_resonance_distribution(items: list[dict]) -> str:
    """共振总数逐币摊开（审计：标题只给「含共振 N 条」是黑盒，无法核验）。

    逐币列出 事件/催化剂/KOL 三段计数，小计之和 = 标题「含共振 N 条」（同源），
    明细仍由各币卡片的「共振消息明细」块展开。
    """
    if not items:
        return ""
    rows = []
    total = 0
    for it in items:
        sig = it["signal"]
        res = it.get("resonance") or {}
        linked = res.get("asset_linked", True)
        cd = res.get("catalyst_dir") or {}
        cat_n = _catalyst_total(cd)
        if linked and cat_n:
            cat_txt = (f"{cat_n} 条（{int(cd.get('bullish', 0))}多/"
                       f"{int(cd.get('bearish', 0))}空/{int(cd.get('neutral', 0))}中）")
        elif linked:
            cat_txt = "0 条"
        else:
            cat_txt = "n/a（未关联资产）"
        ev = len(res.get("event") or [])
        kol = len(res.get("kol") or []) if linked else 0
        sub = ev + (cat_n if linked else 0) + kol
        total += sub
        rows.append(
            f"<div style='font-size:12px;color:#334155'>· {sig.get('symbol')}："
            f"事件 {ev} · 催化剂 {cat_txt} · KOL {kol}（小计 {sub}）</div>")
    return ("<div style='margin:6px 0 0;padding:8px 10px;background:#f8fafc;"
            "border:1px solid #e5e7eb;border-radius:4px'>"
            "<div style='font-size:12.5px;color:#0f172a'><b>共振分布</b>"
            f"<span style='color:#6b7280;font-size:11px'>"
            + ("（合计 0 条，本批为纯盘面信号；明细见各币卡片）" if total == 0
               else f"（合计 {total} 条，与标题「含共振 N 条」同源；明细见各币卡片）")
            + "</span></div>"
            + "".join(rows) + "</div>")


def _render_glossary() -> str:
    """术语快速释义 + 数据口径（审计：FGI/CVD/OI/RR/S1~S4 等缩写须邮件内可读）。"""
    return ("<div style='margin:6px 0 0;padding:6px 8px;background:#f8fafc;"
            "border:1px solid #e5e7eb;border-radius:4px;font-size:11.5px;"
            "color:#475569;line-height:1.6'>"
            "<b>术语速查：</b>HIGH/高置信 = 盘面形态置信（价×OI 组合），≠ 盈利概率；"
            "S1~S4 = 价×OI 场景（S2=空头扎实）；CVD = 主动买/卖方向；"
            "OI = 未平仓合约量；费率 = 资金费率（正=多头付空头）；"
            "量比 = 放量倍数；RR = 盈亏比；失效位 = 触发 2×ATR 的止损价；"
            "FGI = 恐慌贪婪指数；PF = 利润因子；盈亏平衡 = 由赔率推出的胜率门槛。<br>"
            "<b>数据口径：</b>OI/CVD/费率取 Binance U 本位永续；信号 = 近 20 分钟新触发；"
            "催化剂窗 = 7 天（&gt;3 天计陈旧、不推高判定）；胜率窗 = 近 3 日滚动。</div>")


def _render_alert_email(items: list[dict],
                        regime_tags: list[str] | None = None,
                        batch: dict | None = None) -> str:
    """渲染告警邮件。

    `batch`（可选，审计_告警邮件开仓依据缺失 §三.3/§3.4）：
      `{"regime": _build_regime 的返回, "ctx": _load_reason_context 的返回}`。
      传入时页头改「按本批方向」表述（受限方向从「市场环境」行挪到方向行），并追加
      批级可开性摘要 + 告警量暴增警示。**不传 ⇒ 除下方摘要层外与旧行为一致**。

    2026-10-03 审计优化（方案A·对内自用版）：免责/使用边界前置 + 顶部速读面板
    （每币一句话结论 / 共振分布 / 术语速查）+ 卡片判定高亮带为**无条件纯增量**
    —— 2 参/3 参调用都会渲染，既有文案与探针断言逐字保留。
    """
    # 统一标注北京时间（东八区）：数据存储与判定口径仍是 UTC，仅展示层转换。
    now = fmt_bj(datetime.now(timezone.utc), "%Y-%m-%d %H:%M") + "（北京时间）"
    # 卡片按相对强度降序（审计 §三.6：原按 signal_ts 平铺同色，量比 8.55x 与 2.69x
    # 视觉权重完全相同）。排序在渲染层单点完成，保证标题计数与正文一致。
    items = sorted(items, key=_alert_strength, reverse=True)
    top = _alert_strength(items[0]) if items else 0.0
    # 市场环境 = **批次级全局 L0 regime**（审计 B1）。**不得**取 items[0] 的
    # context_tags：排序后 items[0] 可能是蓄势池 BRK 信号，其 context_tags 是
    # ["brk_down","vol_x=29.9","bar=2026-09-22T06"] 原始调试 token ⇒ 头部会泄漏
    # `市场环境 brk_down | vol_x=29.9 | bar=…`，而真正的 L0 regime（btc_1h/fgi/
    # cap_trend）整段丢失，与图例「市场环境 = 全局 regime」自相矛盾（用户「不知所云」）。
    # 现由调用方传入 `_build_regime(conn)["tags"]`；未传时只从 items 抽 L0 形态标签兜底。
    if regime_tags is None:
        regime_tags = []
        for t in ((items[0]["signal"].get("context_tags") or []) if items else []):
            s = str(t)
            if s.startswith(("btc_1h=", "fgi=", "cap_trend=")) or "环境受限" in s:
                regime_tags.append(s)
    # 审计 §3.4（根因⑤：页头「空头环境受限」在全是做多的一封里语义反转）：有 batch 时
    # 把「环境受限」从「市场环境」行挪到「本批方向」行，避免读者把「受限的是空头」读成
    # 「环境受限、别开」。无 batch（旧调用方）⇒ 保持原样，逐字不变。
    show_tags = ([t for t in regime_tags if "环境受限" not in str(t)]
                 if batch is not None else regime_tags)
    env_line = ""
    if show_tags:
        env_line = ("<p style='margin:0 0 8px;color:#374151;font-size:13px'>"
                    "市场环境 " + " | ".join(show_tags) + "</p>")
    # 本批方向（按方向的顺/逆风判读，需 `_build_regime` 的 long_fav/short_fav 与分向原因）
    dir_line = ""
    if batch:
        d_txt = _batch_direction_line(items, batch.get("regime"))
        if d_txt:
            dir_line = ("<p style='margin:0 0 8px;color:#374151;font-size:13px'>"
                        + d_txt + "</p>")
    # BRK 状态人文化后**并列**展示（不替换 regime）：批次级只报条数，明细见卡片。
    brk_n = sum(1 for it in items if it["signal"].get("scenario") == "BRK")
    brk_line = ""
    if brk_n:
        brk_line = ("<p style='margin:0 0 8px;color:#374151;font-size:13px'>"
                    f"本批含蓄势池突破（BRK）{brk_n} 条</p>")
    # 空头通道披露（工单 SCAN-SHORT-DISCLOSE-001，§12.1-B19 治理·选项 1）：
    # 告警层推空头 high（当前为主池 S2 down），执行层却只做多 ⇒ 读者每周收到「↓ 做空」
    # 卡片而系统永不下空单。本行为**纯披露**：当批含空头时在头部明示「执行层仅做多、
    # 空头通道仅作状态提示」——不改判据/阈值/置信度，不停推（S2 全历史仅 36 封、
    # 未达停推判据，另列观察）。BRK down 已停推，当前空头卡恒为主池单卡（无合并）。
    short_n = sum(1 for it in items if it["signal"].get("p_dir") == "down")
    short_line = ""
    if short_n:
        short_line = ("<p style='margin:0 0 8px;color:#92400e;font-size:13px'>"
                      f"本批含空头 {short_n} 条 —— 执行层仅做多，空头通道仅作状态提示、"
                      "不构成交易建议</p>")
    _summary_out: dict = {}
    summary = _render_batch_summary(items, batch, _summary_out)
    # 同质信号合并（工单 SCAN-MERGE-001）：**只压正文卡片**，标题/摘要仍按币数计数。
    # 计划在排序后算（输入已按强度降序 ⇒ 组内首个下标 = 最强代表）。
    merge_plan = _brk_merge_plan(items, MERGE_BRK_MIN)
    _merged_idx: set[int] = set()
    _card_no = 0          # 渲染卡号：合并批中事件卡占一张，成员跳过 ⇒ 编号连续
    body_parts = []
    for idx, it in enumerate(items):
        if idx in _merged_idx:      # 已并入事件卡的成员，跳过（不单独渲染）
            continue
        sig = it["signal"]
        res = it["resonance"]
        pool_label = "蓄势池BRK" if sig["pool"] == "accumulation" else "主池"
        is_brk_card = _is_brk_sig(sig)
        up = sig["p_dir"] == "up"
        arrow_color = "#ef4444" if up else "#22c55e"   # 中文惯例：多头=红 / 空头=绿
        dir_label = "↑ 做多" if up else "↓ 做空"
        sc = sig.get("scenario") or "-"
        # 同质信号合并（工单 SCAN-MERGE-001）：代表下标 → 渲染单张「市场级事件」卡，
        # 其余成员标记跳过。事件卡用不到逐币的共振/CVD/OI/开仓依据等重计算，提前分支出。
        if idx in merge_plan:
            members = [items[i] for i in merge_plan[idx]]
            _merged_idx.update(merge_plan[idx])
            body_parts.append(_render_market_event_card(
                _card_no, it, members, arrow_color, dir_label, up))
            _card_no += 1
            continue
        # 编号 + 文案由行自身维度重算（两套 scenario 编码共用编号空间，见 _scenario_label）
        sc_label = _scenario_label(sig)
        # lv 代号 → 可读级别（审计 P2-2：原样渲染 lv3_1h 对收件人不可自解释）
        lv_txt = ""
        for t in (sig.get("context_tags") or []):
            if str(t).startswith("lv") and "_" in str(t):
                lv_txt = f"{str(t).split('_')[-1]} 级异动"
                break
        # 蓄势池 BRK：`bar=` 标签原仅用于同根去重（P2-7），审计 B1 要求人文化展示
        # 触发根（此前该 token 只会泄漏进头部）。`bar=2026-09-22T06`（UTC 根）
        # → 「触发根 09/22 14:00」（+8 转北京时间；`bar=` 本身仍是 UTC 去重键，不改）。
        brk_bar = ""
        if sc == "BRK":
            for t in (sig.get("context_tags") or []):
                s = str(t)
                if s.startswith("bar=") and len(s) >= 17:
                    brk_bar = f" · 触发根 {fmt_bj(s[4:], '%m/%d %H:%M')}"
                    break
        fund = sig.get("funding_rate")
        # 资金费率原值存的是小数比例（0.00005 = 0.005%），且**不兜底 0**；
        # 补年化：审计 NEW-C 前为硬编码 ×3×365（假设 8h 结算），实测存在 4h 结算品种
        # （LSK/ZRO/PAXG 等）会被低估一半 ⇒ 改为按品种实际结算间隔 ×(24/间隔)×365，
        # 间隔由生产者落库（biz.asset_derivatives.funding_interval_h），缺失回退 8h。
        # 费率：无数据时区分「未覆盖」与「0」（审计 P2-3：实测告警币只有 40/53 在
        # 费率源内，绝大多数 `-` 的含义是「我们没这个数据」而非「费率为 0」）。
        if fund is None:
            fund_str = "n/a（未覆盖）"
        else:
            f_pct = float(fund) * 100
            ann_mult = _funding_annualize_mult(it.get("funding_interval_h"))
            fund_str = f"{f_pct:+.4f}%（年化 {f_pct * ann_mult:+.1f}%）"
        # CVD 幅度（审计 P1-3：`cvd_usd` / `cvd_ratio` 已随生产者落库）
        cvd_usd, cvd_ratio = sig.get("cvd_usd"), sig.get("cvd_ratio")
        cvd_amt = ""
        if cvd_usd is not None:
            cvd_amt = f" {_fmt_usd(float(cvd_usd))}"
            if cvd_ratio is not None:
                cvd_amt += f"（占比 {float(cvd_ratio) * 100:+.1f}%）"
        # OI 段（复验 P2-N10 / P2-N11）：BRK 生产者刻意不落 OI（`oi_dir`/`oi_chg_pct`
        # 皆 NULL）⇒ 显式渲染 `OI n/a`（原 `OI - -`，与图例「n/a = 该维度无从查询」口径
        # 一致）。`|oi_chg| < OI_FLAT_PCT` 时改渲染「OI 持平 ±X%」：`oi_dir` 由
        # `oi_chg > 0` 二值化，+0.2% 也判 up，直译会误导读者以为 OI 明显扩张。
        _oi_chg = sig.get("oi_chg_pct")
        if sig.get("oi_dir") is None and _oi_chg is None:
            oi_txt = "OI n/a"
        elif _oi_chg is not None and abs(float(_oi_chg)) < OI_FLAT_PCT:
            oi_txt = f"OI 持平 {_fmt_num(_oi_chg, 1, '%', signed=True)}"
        else:
            oi_txt = (f"OI {sig.get('oi_dir') or '-'} "
                      f"{_fmt_num(_oi_chg, 1, '%', signed=True)}")
        # 审计 B3：强度条基量 = 量比 × |OI 增速|（OI 是乘性因子）⇒ OI 持平时分数必然
        # 贴地，却与标题「高置信」同框，读者困惑「为何高置信只有 0.6 分」。此处明示。
        flat_note = ""
        if _oi_chg is not None and abs(float(_oi_chg)) < OI_FLAT_PCT:
            flat_note = ("<span style='color:#6b7280;font-size:11px'>"
                         "（OI 持平，强度条偏低）</span>")
        # 共振方向构成 + 与结论相悖警示（审计 P0-2）
        cd = res.get("catalyst_dir") or {}
        bull, bear = int(cd.get("bullish", 0)), int(cd.get("bearish", 0))
        # 审计 P0-1（审计_盘面异动告警邮件_3封_2026-09-26）：**相悖判定必须与标题、
        # 卡片方向段同用「新鲜」口径**。原用 `catalyst_dir`（7 天全量窗），会把系统
        # 刚刚判定「不计方向」的陈旧旧闻又拿来下「与结论相悖」的红字结论 —— 同一张
        # 卡片自相矛盾（B/DASH 与 C/ENJ 两封 `catalyst_dir_fresh` 实测 {0,0,0}，
        # bear 100% 来自 2026-09-22 那条陈旧条目）。OPT-2「陈旧不推高 conviction」
        # 在披露侧已落地，判定侧此前漏改。
        cdf = res.get("catalyst_dir_fresh") or {}
        f_bull, f_bear = int(cdf.get("bullish", 0)), int(cdf.get("bearish", 0))
        f_total = f_bull + f_bear + int(cdf.get("neutral", 0))
        linked = res.get("asset_linked", True)
        # 复验 P1-N2：条数与括注方向合计必须同源 —— 原 N 取明细长度（≤4）、括注取
        # 去重全量（≤20），会渲染出「催化剂 4（9多/1空/9中）」这种自相矛盾的结果。
        cat_n = _catalyst_total(cd)
        neut = int(cd.get("neutral", 0))
        cat_dir_txt = f"{bull}多/{bear}空/{neut}中" if cat_n else ""
        # 审计 O2：中性不计方向 —— 补「净多/净空 = 多−空」，避免「4多/0空/2中」被扫读为强多。
        if cat_n and bull != bear:
            cat_dir_txt += f"，净{'多' if bull > bear else '空'}{abs(bull - bear)}"
        # 审计 N1：披露催化剂新鲜度（7 天窗口会把上周/已过期催化剂也计入共振）。
        if cat_n:
            latest = res.get("catalyst_latest")
            if latest is not None:
                cat_dir_txt += f"，最新 {str(latest)[:10]}"
            stale_n = int(res.get("catalyst_stale") or 0)
            if stale_n:
                cat_dir_txt += f"，含 {stale_n} 条 >{CATALYST_STALE_DAYS} 天"
                # 审计 OPT-2：陈旧旧闻不应推高「净多」conviction ⇒ 并列「剔除陈旧后净X」
                fresh = res.get("catalyst_dir_fresh") or {}
                if fresh:
                    fb = int(fresh.get("bullish", 0))
                    fbear = int(fresh.get("bearish", 0))
                    fneut = int(fresh.get("neutral", 0))
                    if fb == 0 and fbear == 0:
                        # N-786-3：全陈旧 ⇒ 新鲜方向不存在，不得说成「多空持平」
                        #（那读作「新鲜的多空均衡」，含义与「一条新的都没有」相反）。
                        # 复验 NEW-2：判据**只看方向**（`fb`/`fbear`），不再要求 `fneut`
                        # 也 >0 —— 新鲜条目**只有中性**时，方向同样不存在，而旧写法会落到
                        # else 分支印出「多空持平」（复验报告合成场景「新鲜 {0多,0空,2中}」
                        # 实测印出「（剔除陈旧后多空持平）」，且因 `f_total=2≠0` 连
                        # ℹ️「未参与结论」也不印 ⇒ 读者只看到「净空3 + 多空持平」，无警告
                        # 也无说明）。中性条数非零时如实披露，避免「无新鲜条目」失真。
                        cat_dir_txt += ("（剔除陈旧后无新鲜方向，仅 "
                                        f"{fneut} 条中性）" if fneut
                                        else "（剔除陈旧后无新鲜条目）")
                    else:
                        fn = fb - fbear
                        fn_txt = (f"净多{fn}" if fn > 0 else
                                  f"净空{-fn}" if fn < 0 else "多空持平")
                        cat_dir_txt += f"（剔除陈旧后{fn_txt}）"
        res_txt = (f"事件{len(res['event'])} · 催化剂{cat_n if linked else 'n/a'}"
                   + (f"（{cat_dir_txt}）" if cat_dir_txt else "")
                   + f" · KOL {len(res['kol']) if linked else 'n/a'}")
        conflict = ""
        # 审计 P0-1：相悖判定读**新鲜**口径（`f_bull/f_bear`），且新鲜三项全为 0 时
        # 不渲该警告 —— 改印中性说明，明确「这批旧闻未参与结论」，与标题「不计方向」
        # 口径一致（原实现是「标题说不计方向、卡片说与结论相悖」的自相矛盾）。
        if up and f_bear > f_bull:
            conflict = ("<br><span style='color:#dc2626;font-weight:bold'>"
                        "⚠️ 共振方向以利空为主，与做多结论相悖，请复核</span>")
        elif (not up) and f_bull > f_bear:
            conflict = ("<br><span style='color:#dc2626;font-weight:bold'>"
                        "⚠️ 共振方向以利多为主，与做空结论相悖，请复核</span>")
        elif cat_n and not f_total:
            conflict = ("<br><span style='color:#6b7280'>"
                        "ℹ️ 共振方向无新鲜条目，未参与结论</span>")
        # CVD 机制标签（审计 P1-3 的可做部分：金额列缺失 ⇒ 不做幅度，只做机制判读）
        # 复验 P2-N3：「价涨 + 现货主动卖」有两种**相反**机制，原文案一律断言「OI 增」
        # ⇒ 空头回补（OI 降）场景说反。改为按 oi_dir 分两支，方向未知时不作机制断言。
        # 复验 P2-N9：`oi_dir` 由 `oi_chg > 0` **二值化**（见 L790），噪声级微增也判 up
        # ⇒ OI 仅 +0.04%（渲染成 `OI up +0.0%`）时仍断言「杠杆驱动（OI 增）」，机制
        # 结论无物性支撑（实物 id=1286 ENAUSDT）。加物性阈值：扩张不到该幅度就归
        # 「未同步扩张」，只描述现货侧、不下机制结论。
        cvd = sig.get("cvd_dir")
        oi_dir_v = sig.get("oi_dir")
        oi_chg_v = sig.get("oi_chg_pct")
        oi_expanding = (oi_chg_v is not None
                        and abs(float(oi_chg_v)) >= OI_FLAT_PCT)
        cvd_flag = ""
        if cvd and cvd != sig.get("p_dir"):
            if up:
                if oi_dir_v == "down" and oi_expanding:
                    cvd_flag = (f"<br><span style='color:#b45309'>⚠️ CVD {cvd} 与做多结论相反 → "
                                "空头回补/多头离场推涨（OI 降），持续性存疑</span>")
                elif oi_dir_v == "up" and oi_expanding:
                    cvd_flag = (f"<br><span style='color:#b45309'>⚠️ CVD {cvd} 与做多结论相反 → "
                                "杠杆驱动（OI 增而现货主动卖），无现货承接</span>")
                else:
                    cvd_flag = (f"<br><span style='color:#b45309'>⚠️ CVD {cvd} 与做多结论相反 → "
                                f"现货主动卖且无现货承接，但 OI 未见同步扩张"
                                f"（不足 ±{OI_FLAT_PCT:g}%），机制待判</span>")
            else:
                cvd_flag = (f"<br><span style='color:#0369a1'>ℹ️ CVD {cvd} 与做空结论相反 → "
                            "跌势中有现货承接，防反抽</span>")
        # 审计 O4：高置信池内质量离散（EPIC 零催化 + 费率未覆盖 + CVD 反向，却与 BTW
        # 同列 HIGH）。对「纯技术面」信号显式淡提示，避免与基本面强的信号视觉等价。
        # 仅当**资产已关联且催化剂确为 0**时判「无催化」——未关联是「无从查询」而非 0。
        tech_note = ""
        if linked and cat_n == 0 and fund is None:
            tech_note = ("<br><span style='color:#6b7280'>ℹ️ 纯技术面信号"
                         "（无催化剂、费率未覆盖），缺基本面确认</span>")
        # 复验 P2-N12：`confidence` 缺失时**不渲染空药丸** —— 原实现无条件输出
        # `<span style='background:#fee2e2…'></span>`，无文本、读者无从判断（根因是
        # `_load_alert_candidates` 漏选该列，已同时修）。渲染层对多个调用方共用，
        # 故这里也做一次兜底，避免同类空壳再次静默上线。
        conf_txt = str(sig.get("confidence") or "").strip().upper()
        badge = ""
        if conf_txt:
            badge = (f"<span style='background:{'#fee2e2' if up else '#dcfce7'};"
                     f"color:{'#b91c1c' if up else '#15803d'};padding:1px 5px;"
                     f"border-radius:3px;font-size:11px'>{conf_txt}</span>")
        # 延续确认徽章（fix_061）：主池信号在 signal_ts 后 6h 内越过 breakout_px
        # ⇒ status='confirmed'。它表示「延续已被市场跟随」，是**质量升格**而非
        # 入场门槛（回放：等确认再入场会把期望做低），故只作信息展示。
        # ⚠️ 只对主池渲染 —— 轧空池的 confirmed 是「已判定事件」，同值不同源。
        if sig.get("status") == "confirmed" and sig.get("pool") == "main":
            badge += (f" <span style='background:#dbeafe;color:#1d4ed8;padding:1px 5px;"
                      f"border-radius:3px;font-size:11px'>已确认</span>")
        # 2026-10-03 审计优化：样本不足却标 HIGH 的「矛盾」在此明示 —— HIGH 是盘面形态
        # 置信（价×OI 组合），非历史样本胜率；「样本有限」徽章提醒勿据此加码。
        if _card_sample_weak(it):
            badge += (" <span style='background:#fef3c7;color:#92400e;padding:1px 5px;"
                      "border-radius:3px;font-size:11px'>样本有限</span>")
        bar = _strength_bar(_alert_strength(it), top, arrow_color) if top > 0 else ""
        rank = _CIRCLED[_card_no] if _card_no < len(_CIRCLED) else f"{_card_no + 1}."
        _card_no += 1
        # 失效位（审计 P2-4）：生产者已落 trigger_price / stop_loss_pct ⇒ 渲染价格与幅度
        trig_px, stop_pct = sig.get("trigger_price"), sig.get("stop_loss_pct")
        invalid_txt = ""
        if trig_px is not None and stop_pct is not None:
            sp = float(stop_pct)
            barrier = (float(trig_px) * (1 - sp / 100) if up
                       else float(trig_px) * (1 + sp / 100))
            # 审计 O3：stop 触夹带上下限时（实测 57% 的 S1 信号落 8% 下限），前缀仍写
            # 「2×ATR(14)」会让风控读者误判波动幅度 —— 触限时显式标注真实 2×ATR 的方向。
            if sp <= STOP_PCT_MIN + 1e-9:
                atr_note = f"已触下限 {STOP_PCT_MIN:.0f}%（真实 2×ATR 更窄）"
            elif sp >= STOP_PCT_MAX - 1e-9:
                atr_note = f"已触上限 {STOP_PCT_MAX:.0f}%（真实 2×ATR 更宽）"
            else:
                atr_note = f"2×ATR({STOP_ATR_PERIOD}) 夹 [{STOP_BAND_TXT}]"
            # 复验 P2-N7：幅度符号必须随方向 —— 做多「跌破」在入场下方（负），做空
            # 「升破」在入场上方（正）。原实现硬编码 `-`，做空时渲染出「升破
            # 0.215981（-16.35%）」这种方向词与符号**自相矛盾**的失效位（实物
            # id=1292 龙虾USDT，全库首条「做空 + 带失效位」的已告警信号；BRK 做空
            # 全库仅此 1 条，故此前从未显形）。风控读者按 -16.35% 会以为失效位在
            # 下方，而真实止损在上方 16.35%。
            invalid_txt = (f"<br><small style='color:#6b7280'>失效位 "
                           f"{'跌破' if up else '升破'} {_fmt_num(barrier, 6)}"
                           f"（{'-' if up else '+'}{sp:.2f}%，{atr_note}，入场 "
                           f"{_fmt_num(trig_px, 6)}）</small>")
        # 历史先验（审计 P2-5）：中位/胜率/样本量，**不用均值**（会被离群值绑架）
        # 工单 P2-6：样本限定 `alerted_at IS NOT NULL`（近 30 天、且已到期）⇒ 只覆盖
        # 「告警期」，而告警本身依赖 regime 顺风（S1 = 价↑+OI↑ 正是顺风场景）⇒
        # 正期望是该口径**必然**结果，不是信号质量证据。此处显式披露偏置来源，
        # 不把它包装成无偏基准（分层基准需更长样本，见 AGENTS.md 待办）。
        prior = it.get("prior")
        prior_txt = ""
        if prior:
            # 审计 §八.6：本行由「卡片主证据位」**降级为亚行**（置于「开仓依据」段之后）
            # ——它是跨币种共享的常量且历史恒负，占主证据位是负收益。补「跨币种共享」
            # 以免读者仍把它当本币专属依据。
            prior_txt = (f"<br><small style='color:#6b7280'>历史同象限（价/OI 方向）"
                         f"{prior['horizon']}h 方向对齐 中位 {prior['median']:+.2f}% / "
                         f"胜率 {prior['win']:.0f}%（n={prior['n']}，跨币种共享，"
                         f"仅含已告警样本，非无偏基准）</small>")
        elif sc == "BRK":
            # 审计 OPT-3：`_scenario_priors` 样本池只取主池 ⇒ BRK 恒无先验。原实现
            # `if prior:` 静默省略该行，读者分不清「无样本」还是「漏渲染」⇒ 显式标注。
            prior_txt = ("<br><small style='color:#6b7280'>历史同象限：BRK 暂无历史先验"
                         "（先验样本池仅含主池信号）</small>")
        # 开仓依据（审计_告警邮件开仓依据缺失 §3.1）：插在「共振」行之后、「失效位」
        # 行之前 —— 即读者形成判断的那一刻。数据由 task_scan_alert 预先挂在
        # `it["reason"]`（旧调用方不提供 ⇒ 空串，行为逐字不变）。
        reason_txt = _render_reason(it.get("reason"))
        # L0 变化榜标注（工单_L0）：纯展示、不污染判读；无上榜/BRK ⇒ 空串。
        diff_txt = _render_diff_boards(it)
        # 2026-10-03 审计优化：判定结论与信号方向**同屏高亮**（防「只看空头扎实、
        # 忽略不建议新开」的断章取义）。一句话逻辑 + 核心矛盾前置；有 reason 才渲染。
        verdict_banner = ""
        _v = _card_verdict(it)
        if _v:
            _logic = html.escape(_card_logic_txt(it))
            _flaw = html.escape(_card_flaw_txt(it))
            verdict_banner = (
                f"<div style='margin:4px 0;padding:5px 8px;background:{_v[2]};"
                f"border-left:3px solid {_v[1]};border-radius:4px;font-size:12.5px;"
                f"line-height:1.5'>"
                f"<b style='color:{_v[1]};font-size:13px'>判定结论：{_v[0]}</b>"
                f"<span style='color:#111'>｜{_logic}</span>"
                + (f"<div style='color:#b91c1c;font-size:12px'>⚠️ {_flaw}</div>"
                   if _flaw else "")
                + "</div>")
        body_parts.append(
            f"<div style='margin:8px 0;padding:10px 12px;border-left:4px solid "
            f"{arrow_color};background:#f9fafb;color:#111'>"
            f"<div style='font-size:15px'>{rank} <b>{sig['symbol']}</b> {badge} {bar} "
            f"<span style='color:#6b7280;font-size:12px'>{pool_label}"
            f"{'（观察档）' if is_brk_card else ''} · "
            f"{lv_txt or (sig.get('timeframe') or '-')}{brk_bar}</span> {flat_note}</div>"
            f"{verdict_banner}"
            f"<div style='margin:2px 0 4px'><b>{sc_label}</b> "
            f"<b style='color:{arrow_color}'>{dir_label}</b> "
            f"<span style='color:#374151'>{_fmt_num(sig.get('price_chg_pct'), 2, '%', signed=True)}</span>"
            f"</div>"
            f"{diff_txt}"
            f"<small style='color:#111'>量比 {_fmt_num(sig.get('vol_ratio'), 2, 'x')} | "
            f"{oi_txt} | "
            f"CVD {cvd or 'n/a'}{cvd_amt} | 费率 {fund_str}</small>"
            f"{cvd_flag}{tech_note}"
            f"<br><small style='color:#111'>共振：{res_txt}{conflict}</small>"
            f"{_render_attribution(it)}"
            f"{reason_txt}{invalid_txt}{prior_txt}"
            f"{_render_resonance_msgs(res)}"
            f"</div>"
        )
    body = "".join(body_parts)
    # N-8702-E：图例的新增锚点只在对应段落实际渲染时出现（否则降级时图例撒谎）。
    has_reason = any(it.get("reason") for it in items)
    # L0 变化榜标注同法：仅当本封确有非 BRK 卡片渲染了上榜标注时才挂图例锚点。
    has_diff = any((it.get("diff_boards") and not _is_brk_sig(it.get("signal") or {}))
                   for it in items)
    # 2026-10-03 审计优化：图例由单段巨墙拆为带小标题的分段（审计①：几乎无法阅读）。
    # 全部口径文案**逐字保留**（探针按子串断言），仅按语义拆段 + 加粗节标题。
    _leg_p = lambda s: f"<p style='color:#6b7280;font-size:12px'>{s}</p>"
    legend_parts = [
        _leg_p(
            "图例：<b>场景与市场环境。</b>场景编号按行自身维度重算 —— "
            "生产扫描只用「价方向 × OI 方向」两维（S1 多头进攻 / S2 空头扎实 / "
            "S3 多头减仓 / S4 空头兑现），回测口径另含 CVD 维（S1..S8，其中 S5..S8 为"
            "兑现与反转）；「N 级异动」= 触发周期；"
              f"「市场环境」= 全局 regime（btc_1h = BTC 最近两根已收盘 1h 的收盘涨跌；"
              f"fgi = 恐慌贪婪指数；cap_trend = 总市值日环比）；任一越过门槛"
              f"（BTC ±{REGIME_BTC_1H_THR:g}% / FGI {REGIME_FGI_FEAR:g}·"
              f"{REGIME_FGI_GREED:g} / 市值 ±{REGIME_CAP_TREND_THR:g}%）即标注"
              "「多头/空头环境受限」= 该方向信号在当轮被降级（high→medium），"
              "而告警只取 high ⇒ 该方向本轮不发信（非否决该方向本身）；"
              "「本批含蓄势池突破（BRK）N 条」= 本封含蓄势池突破信号数，"
              "其卡片另标「触发根」= 该突破判定的已收盘 1h 根；"
              "BRK 判定只用价+量，不落 OI/CVD ⇒ BRK 卡片 OI/CVD 恒为 n/a（设计，非缺失）。"),
        _leg_p(
            "<b>指标口径。</b>CVD up/down = 主动买/卖占比方向，其后为净额与占同窗口成交额的比；"
              "费率年化 = 当期 ×(24/结算间隔)×365（Binance U 本位多为 8h、部分品种 4h；"
              "间隔缺失按 8h），正 = 多头付空头（多头拥挤）、"
              "负 = 空头付多头（对做多顺风）；"
              f"「失效位」= 2×ATR({STOP_ATR_PERIOD}) "
              f"幅度夹在 [{STOP_BAND_TXT}] "
              "带内（工单 P2-4：原 21 根反向极值实测幅度不可用，-11.97% 配 +4.69% 涨幅 "
              "⇒ 风险回报倒挂）；"
              f"「已触下限/上限」= 失效位被夹到 [{STOP_BAND_TXT}] 边界，真实 2×ATR 在"
              "该边界之外（更窄/更宽），非「2×ATR 恰等于该值」。"),
        _leg_p(
            "<b>催化剂与共振。</b>「催化剂」括注的「净多/净空」= 利多−利空条数（中性不计方向），"
              "「最新/含 N 条 >X 天/剔除陈旧后净X/无新鲜条目」= 催化剂新鲜度（7 天窗口"
              "含陈旧条目；「剔除陈旧后净X」= 去掉 >X 天条目后的方向净值，陈旧旧闻不推高"
              "conviction；「无新鲜条目」= 全部 >X 天）；标题「含共振 N 条（k/M 币）」为全量口径"
              "（与卡片「催化剂 N」同一口径；单币批次省略「（k/M 币）」——「1/1 币」与条数"
              "重复），其方向段以「催化剂新鲜 X多/…」标口径"
              "（陈旧不计；避免无陈旧可剔时仍印「已剔除陈旧」的虚假暗示；该段与其余各段一样"
              "可并列「另有币…」子句，见下）、"
              "方向段「无催化剂条目」= 该仓位无任何催化剂（n_res 由事件/KOL 贡献）、"
              "「全部 >X 天」= 催化剂全部陈旧、「含仅陈旧条目，另有币无催化剂」= 本批两者皆有、"
              "「未关联资产」= 该币未关联 core.asset（催化剂/KOL 栏为 n/a，无从查询 ≠ 0）；"
              "整批共振为 0 时标题取「纯盘面信号」或「无新鲜共振」前缀"
              "（前者 = 各币共振段皆空、后者 = 存在催化剂仅陈旧的币），"
              "并按「另有币无催化剂」「另有币未关联资产」「另有币无催化剂、未关联资产」"
              "三种字面串并列本批并存的形态（顿号 = 两者并存）；"
              "「共振」= 事件预置 + 催化剂 + KOL 三段聚合（渲染时实时查询），"
              "非 biz.catalyst_resonance 表的超额收益方向匹配评分；"
              f"「共振」行下方的消息明细块 = 上述三段逐条展开"
              f"（📅 事件预置 / 📰 催化剂 / 🗣 KOL 预测），每段最多 {RESONANCE_MSG_MAX} 条、"
              f"单条摘要截断至 {RESONANCE_MSG_CHARS} 字；超出该上限时标"
              f"「共 M 条，仅列最新 {RESONANCE_MSG_MAX} 条」（M 与「共振」行的计数同源，"
              "非明细条数）；方向徽章按中文惯例（利多=红 / 利空=绿 / 中性=灰），"
              "催化剂徽章取 impact_direction、摘要取 ai_summary（空则回退原文标题）、"
              "解锁事件记利空（新增流通 = 抛压）、链上转账方向不明记中性（不臆断）、"
              "链上转账明细在摘要行下另起一行以 monospace 展示「最大一笔」的链与完整收发地址"
              "（`最大一笔 · 链 · from → to`，其下若最大笔带 tx_hash 则再列 `tx 0x…`"
              "（完整、可复制到区块浏览器）——两行均豁免单条 90 字截断；摘要中的"
              "「其中 N/M 笔流向交易所」= 流入交易所（潜在抛压）的笔数）、"
              "KOL 取 direction 的 long/short；未关联资产的催化剂/KOL 两段不渲染明细"
              "（无从查询 ≠ 0，与「共振」行的 n/a 一致）。"),
        _leg_p(
            "<b>后验、强度与提示。</b>「历史同象限」= 同象限（价方向 × OI 方向）已告警信号的方向对齐后验（中位/胜率/样本量；"
              "「按象限跨币种聚合」，同一象限的所有币共用同一组数字，与具体币无关；"
              "样本仅覆盖告警期、含顺风期选择偏置，非无偏基准）；"
              "强度条 = 本封邮件内「相对」强弱（量比 × |OI 增速|，BRK 无 OI 增速时取 "
              "3.0 等当量；新鲜共振方向与结论一致 ×1.15 / 相悖 ×0.75，CVD 同向 ×1.05），"
              "按最高分对数归一，条后数字为原始分数，非胜率；「不含涨幅」、也不含催化剂"
              "强度（催化剂仅以新鲜方向 ×1.15/×0.75 修正，与体量无关），且 OI 为"
              "乘性因子 ⇒ OI 近乎持平时分数必然贴地（此时 OI 段会显示「OI 持平」）；"
              "「已确认」徽章 = 信号发出后 6 小时内出现一根已收盘 1h K 线的收盘价越过"
              "「触发根极值」⇒ 延续已被市场跟随（质量升格，非入场门槛：实测等确认再"
              "入场会把入场价抬高，故不改变执行口径）；"
              # NEW-F（审计_盘面告警邮件4封_2026-09-27 §六）：卡片内联的三类 ℹ️ 原先
              # 无任何图例锚点，读者无从区分语义 —— 此处补齐。
              "ℹ️ = 提示性说明（非风险警告，不改变信号），本封出现三类："
              "①「纯技术面信号…缺基本面确认」= 该币无催化剂且费率未覆盖，结论仅基于盘面；"
              "②「共振方向无新鲜条目，未参与结论」= 共振条目全为陈旧（>X 天），不计入多空结论；"
              "③「CVD … 与做空结论相反」= 主动买卖方向与做空相悖，仅提示、不改变信号。"),
    ]
    # 审计_告警邮件开仓依据缺失 §三：新段落的口径锚点。N-8702-E / 自述②：这些锚点
    # **只在本封实际渲染了对应段落时**加入 —— 否则依据段降级（reason_ctx 为空）时
    # 图例仍宣称有该段，与正文不一致；且原实现无条件输出，2 参旧调用方也凭空多出
    # 463 字符（「与旧行为逐字一致」不成立）。本批方向锚点跟随 `dir_line`。
    legend_dir = ("「本批方向」= 按本批做多/做空方向重述环境是否受限"
                  "（受限方向若与本批方向相反，则本批实际不受限；混合批次逐方向披露受限情况）；")
    legend_reason = ("「🎯 开仓依据」= 本币顺/逆风逐槽陈列（① CVD 一致性 ② 费率符号 "
                     "③ 量比档位 ④ 风险结构；⑤ 批级窗口单列、全批共享不计入计数），"
                     "槽内括注均为同档历史样本"
                     "（n / 均值 / 止损率，来自当日分桶表；n 为该统计自己的 24h 分母，"
                     "样本不足时标「样本不足」）；判读按「币级独立维度」计数"
                     "（③④ 同属量比档，合并为 1 维；档位经验值为跨币共享、非本币特异性）；"
                     "「RR」= 参考目标位 ÷ 失效位幅度，参考目标位取同量比档 24h 最大有利偏移"
                     "（mfe_24h）P75（乐观上界、非保证能到；判「可开」还须该档 24h 收益 "
                     "P75 > 0）；"
                     "「⇒ 判读」= 由槽位派生的开仓建议"
                     f"（顺风 ≥2 维、逆风 ≤1 维、RR ≥{REASON_RR_MIN:g} 且该档 24h 收益 "
                     f"P75 > 0 判"
                     "「可开」，RR <1 判「观望」，零顺风判「不建议」，BRK 因维度缺失统一进"
                     "「观察档」；判「观望」时以「（可开未达：…）」逐项列出未达条件；"
                     # N-11A4-G（产品决策，2026-09-28）：门槛**有意不因「可开信号少」而放宽**
                     # —— `RR≥1.5` / `P75>0` 均为经验值、**未做样本外校准**（见待办 A1/A3：
                     # 当前仅 5 天/单一 regime 样本，按它调门槛即数据窥探）。故「可开」稀少
                     # 是系统对该门槛的**诚实体现**，此处显式披露未校准性质。
                     "⚠️ 该判读门槛（RR / P75 / 维数）均为经验值、未做样本外校准，"
                     "「可开」稀少属门槛偏严的诚实体现，勿据此加杠杆）；")
    # N-11A4-F：本批可开性锚点只在正文实际渲染该行时挂（原随 has_reason 无条件输出 ⇒
    # 整批全 BRK（main 为空）时正文无该行、图例却印，与 N-0928-6 同类多报）。
    legend_summary = ("「📊 本批可开性」= 本封全批汇总；"
                      "「主池共性逆风」= 主池中无空头付费顺风（费率>0 或缺失）的币数/主池币数；")
    # N-EML-2：批级行的图例锚点（原先正文出现、图例零解释）。
    legend_batch = ("「当前批级环境」= 近 3 日滚动（缺则当日）的 1h 胜率 vs 盈亏平衡、PF 与"
                    "当日边缘桶；「边缘桶」= 当日占比高、胜率低于盈亏平衡的桶；"
                    "「近 3 日滚动」= 含当日的近 3 个有告警日均值；"
                    "「盈亏平衡」= 由赔率推出的胜率门槛 1/(1+赔率)。")
    legend_surge = ("「⚠️ 告警量暴增」= 当日告警数 ≥ 近 7 个有告警日均值 ×1.5"
                    "（「当日」为日报日、非本封批次；历史此类批次平均收益显著为负，"
                    "属批级风险提示）。")
    # L0 变化榜标注锚点（仅当本封确有非 BRK 卡片渲染了该标注时挂，避免图例多报）。
    legend_diff = ("「📌 同源变化榜」= 本币在「每日变化榜」的上榜标注（连板 ≥3 天用 🔥）；"
                   "纯展示上下文，不改判读 / 不抬 conviction / 不绕门槛；"
                   "括号内为变化榜数据日期（生产可能滞后，非当日即诚实披露）。")
    if dir_line:
        legend_parts.append(_leg_p(legend_dir))
    if has_reason:
        legend_parts.append(_leg_p(legend_reason))
        if _summary_out.get("summary_head_shown"):
            legend_parts.append(_leg_p(legend_summary))
        if _summary_out.get("batch_rows_shown"):
            legend_parts.append(_leg_p(legend_batch))
        if _summary_out.get("surge_shown"):
            legend_parts.append(_leg_p(legend_surge))
    if has_diff:
        legend_parts.append(_leg_p(legend_diff))
    legend = "".join(legend_parts)
    footnote = ("<p style='color:#999;font-size:12px'>"
                "n/a = 该维度无从查询（资产未关联 / 不在数据源内），≠ 数值为 0；"
                "共振各段 n/a = 本库未关联该资产；催化剂 N 与括注方向合计同源"
                f"（=「归一标题去重后」的全量条数，已合并多源转载，含源库截断版与"
                f"「据 XX 行情数据」内嵌源名）；「OI 持平 ±X%」= |OI 增速| < "
                f"{OI_FLAT_PCT:g}%（`oi_dir` 仍按符号二值化，但幅度属噪声级）。<br>"
                "同一币在 60 分钟内若已在另一通道（轧空/主池）告警过，本通道只留痕不发信。<br>"
                "本邮件为盘面数据分析参考，不构成投资建议。</p>")
    # 可访问性（审计 P2-6）：显式 charset/lang/color-scheme；所有文本节点给 color，
    # 防深色模式客户端下浅底 + 继承浅色字导致不可读。
    # 2026-10-03 审计优化（方案A·对内自用版）：免责/使用边界前置到最顶；
    # 顶部速读面板 = 每币一句话结论 + 共振分布 + 术语速查（摘要优先，明细仍在卡片）。
    disclaimer = _render_disclaimer()
    quick = _render_quick_summary(items)
    res_dist = _render_resonance_distribution(items)
    glossary = _render_glossary()
    return ("<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='color-scheme' content='light'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'></head>"
            "<body style='font-family:Arial,\"Microsoft YaHei\",sans-serif;"
            "-webkit-text-size-adjust:100%;color:#111;background:#ffffff'>"
            f"<h2 style='margin:0 0 6px;color:#111'>🚨 盘面异动告警</h2>"
            f"<p style='margin:0 0 6px;color:#374151;font-size:13px'>"
            f"生成于 {now} · 共 {len(items)} 个币</p>"
            f"{disclaimer}"
            f"{env_line}{dir_line}{brk_line}{short_line}"
            f"{quick}{res_dist}{glossary}"
            f"{summary}{body}{legend}{footnote}"
            "</body></html>")


def _stall_parts(conn, now: datetime) -> list[str]:
    """收集停摆项描述（空列表 = 一切正常）。

    判据（2026-09-21 审计 P0-2 修订）：
      1) 15m K 线 / OI **实时**采样 MAX(ts) 年龄 —— OI 只看 source='realtime'，
         否则历史回填写入的 1h 行会冒充心跳把停摆「骗过去」；
      2) 任务心跳（biz.scan_heartbeat）—— 覆盖「采集正常但扫描线程卡死」这一整类
         此前完全无感的故障（原实现只看数据 MAX(ts)，不看任务是否真的在跑）。
    """
    parts: list[str] = []
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute("SELECT MAX(open_time) AS mx FROM biz.asset_klines WHERE interval='15m'")
        mx_k = cur.fetchone()["mx"]
        cur.execute(
            "SELECT MAX(ts) AS mx FROM biz.oi_cvd_snapshot "
            "WHERE exchange='binance' AND source='realtime'")
        mx_oi = cur.fetchone()["mx"]

    for label, mx in (("15m K线", mx_k), ("OI 实时采样", mx_oi)):
        if mx is None:
            continue
        age_min = (now - mx).total_seconds() / 60
        if age_min > STALL_ALERT_AGE_MIN:
            parts.append(f"{label} 停在 {fmt_bj(mx)}（北京时间，约 {age_min:.0f} 分钟前）")

    # 任务心跳（表不存在时跳过，兼容迁移未执行的部署）
    try:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT task, last_run_at, last_ok_at, last_error FROM biz.scan_heartbeat")
            hb = {r["task"]: r for r in cur.fetchall()}
        scheduled = _SCHEDULED_TASKS or {t[0] for t in TASK_DEFS}
        start_row = hb.get(DAEMON_START_TASK)
        daemon_start = start_row["last_run_at"] if start_row else None
        for name in STALL_HEARTBEAT_TASKS:
            if name not in scheduled:
                continue
            iv = next((t[1] for t in TASK_DEFS if t[0] == name), 0)
            limit_min = iv * STALL_HEARTBEAT_GRACE / 60.0
            row = hb.get(name)
            last_run = row["last_run_at"] if row else None
            # 本实例尚未跑完首轮（无心跳，或心跳来自上一次进程）→ 给一段宽限，
            # 避免每次部署后立刻误报「线程从未启动」（宽限上限见下）。
            if row is None or (daemon_start is not None and last_run < daemon_start):
                if daemon_start is None:
                    parts.append(f"任务 {name} 无心跳记录（该线程可能从未启动）")
                else:
                    gap_min = (now - daemon_start).total_seconds() / 60
                    # 首轮宽限取 min(3×周期, FIRST_ROUND_GRACE_MAX_MIN)：3×周期对
                    # 长周期任务（1800s/86400s）会得到 90/4320 分钟，而容器重启周期
                    # 约 15 分钟 ⇒ 每次重启都把宽限重置，「线程从未启动」永远判不出来
                    # （工单 P0-1 根因②，与 check_scan_freshness 同口径）。
                    first_limit_min = min(limit_min, FIRST_ROUND_GRACE_MAX_MIN)
                    if gap_min > first_limit_min:
                        parts.append(
                            f"任务 {name} 本实例已启动 {gap_min:.0f} 分钟仍无首轮心跳"
                            f"（阈值 {first_limit_min:.0f} 分钟）")
                continue
            # 判据用 last_ok_at（最近一次**成功**）而非 last_run_at：stdout/日志
            # 设施故障时每轮都在 print 处抛异常，func() 从未执行，而 last_run_at
            # 照常推进 —— 只看 last_run_at 会把这类「静默失败」判为正常
            # （审计 P0-B，2026-09-21 数据停摆 50 分钟而任务行全绿）。
            # 未成功过（last_ok_at IS NULL）→ 以进程启动时刻起算宽限。
            base = row["last_ok_at"] or daemon_start
            if base is None:
                parts.append(f"任务 {name} 从未成功执行（无成功记录）")
                continue
            age_min = (now - base).total_seconds() / 60
            if age_min > limit_min:
                err = row["last_error"]
                detail = f"，最近一轮报错 {err}" if err else ""
                parts.append(
                    f"任务 {name} 最近一次成功停在 {fmt_bj(base)}（北京时间）"
                    f"（约 {age_min:.0f} 分钟前，阈值 {limit_min:.0f} 分钟）{detail}")
    except Exception as e:  # noqa: BLE001
        print(f"[scan_daemon][stall] 心跳检查跳过（{e}）", file=sys.stderr)

    # 丢信号检测（审计 P0-1）：alert 任务停摆 > 窗口(20min)+宽限(10min) 时，窗口内
    # 未告警的 high 信号会被 `signal_ts > NOW()-20min` 永久滤掉、`alerted_at` 恒 NULL，
    # 且与「超窗作废」在库里不可区分。这里把它显式并入停摆告警。
    #
    # 三个边界（否则本检测自身就会变成永久误报源）：
    #   ① 回溯**有界**（LOST_SIGNAL_LOOKBACK_H）—— 否则 09-16 那批陈年行会让告警
    #      每 6h 去重期一过就重发一次；
    #   ② 排除**冷却跳过**的行 —— 同币 12h 内已告警时 `task_scan_alert` 是**刻意**
    #      跳过且不写 `alerted_at` 的，那属于设计行为，不是丢失；
    #   ③ 排除**跨池互斥留痕**的行（`alert_suppressed_at`）—— 同币另一池已在窗口内
    #      告警过，属 P1-5 的刻意抑制。
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM biz.scan_signal s "
                "WHERE s.confidence = 'high' AND s.alerted_at IS NULL "
                "AND s.alert_suppressed_at IS NULL "
                "AND (s.pool = 'main' OR (s.pool = 'accumulation' AND s.scenario = 'BRK')) "
                "AND s.signal_ts < NOW() - INTERVAL '30 minutes' "
                "AND s.signal_ts > NOW() - make_interval(hours => %s) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM biz.scan_signal a "
                "   WHERE a.symbol = s.symbol AND a.alerted_at IS NOT NULL "
                "     AND a.alerted_at > s.signal_ts - make_interval(hours => %s) "
                "     AND a.alerted_at < s.signal_ts + INTERVAL '10 minutes')",
                (LOST_SIGNAL_LOOKBACK_H, COOLDOWN_H))
            lost = int(cur.fetchone()[0] or 0)
        if lost:
            parts.append(
                f"近 {LOST_SIGNAL_LOOKBACK_H}h 内未告警即超窗的 high 信号 {lost} 条"
                f"（alert 任务疑似停摆 >30 分钟，这批信号已永久作废、不会补发）")
    except Exception as e:  # noqa: BLE001
        print(f"[scan_daemon][stall] 丢信号检查跳过（{e}）", file=sys.stderr)
    return parts


def _check_and_alert_stall(conn) -> bool:
    """采集/扫描停摆检测：数据年龄或任务心跳超阈值 → 发告警邮件。

    去重：同一告警 STALL_ALERT_MIN_INTERVAL_H 小时内不重发（biz.scan_stall_alert，
    与外部看门狗 check_scan_freshness.py 共用 task='scan_stall' 这一去重键，
    避免同一停摆事件被两条路径各发一封邮件）。
    返回 True 表示当前处于（或刚触发）停摆状态。
    """
    try:
        now = datetime.now(timezone.utc)
        parts = _stall_parts(conn, now)
        if not parts:
            return False

        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT last_email_ts FROM biz.scan_stall_alert WHERE task='scan_stall'")
            row = cur.fetchone()
        last = row["last_email_ts"] if row else None
        if last and (now - last).total_seconds() < STALL_ALERT_MIN_INTERVAL_H * 3600:
            return True  # 仍处于停摆，但刚告警过（去重）

        settings = _SETTINGS or get_settings(require_database=True)
        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[WARN] SMTP 未配置，跳过采集停摆告警邮件")
            return True

        body = (
            "<h2 style='margin:0'>⚠️ 盘面扫描停摆告警</h2>"
            f"<p>以下数据/任务已超过阈值未更新，主池/蓄势池扫描可能已停止产出：</p>"
            f"<p>{'<br>'.join(parts)}</p>"
            "<p><b>两类成因怎么区分</b>（审计 P2-5/P2-7）：<br>"
            "① 任务项写「最近一次成功停在 …」⇒ <b>线程在跑但每轮都失败</b>（静默失败），"
            "最常见是容器日志设施断开后 print 抛 <code>ValueError: I/O operation on "
            "closed file.</code>，任务函数从未执行，而心跳照常推进；<br>"
            "② 任务项写「无心跳 / 从未启动」⇒ 进程或线程确实没起来。<br>"
            "两者也可能是 Binance IP 限频、部署被移除（<b>文件更新 ≠ 进程重启</b>）。</p>"
            f"<p style='color:#999'>任务连续 ≥{MAX_CONSEC_FAILURES} 轮连心跳都写不进 DB"
            "（进程级故障）时 scan_daemon 会自行退出，交 supervisord 拉起（自愈）；"
            "业务层失败（Binance/CoinGlass 限频等）只记 last_error、不重启进程。"
            "数据恢复后本告警自动解除。</p>"
        )
        ok, msg = notifier.send(
            "⚠️ 盘面扫描停摆告警", body, from_name="盘面信号扫描",
            # 只发系统管理员（ADMIN_EMAIL），未配置时回退 SMTP_TO：运维告警不该
            # 推给全部订阅者（与外部看门狗 check_scan_freshness._send_mail 同口径）。
            to=settings.admin_email or settings.smtp_to)
        if ok:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO biz.scan_stall_alert (task, last_email_ts, updated_at) "
                    "VALUES ('scan_stall', NOW(), NOW()) "
                    "ON CONFLICT (task) DO UPDATE SET "
                    "last_email_ts=EXCLUDED.last_email_ts, updated_at=EXCLUDED.updated_at")
            conn.commit()
            print("[scan_daemon][stall] 已发送采集停摆告警邮件")
        else:
            print(f"[scan_daemon][stall] 停摆告警邮件发送失败: {msg}", file=sys.stderr)
        return True
    except Exception as e:
        print(f"[scan_daemon][stall] 停摆检测异常: {e}", file=sys.stderr)
        return False


def task_scan_alert(window_min: int = NEW_WINDOW_MIN) -> dict:
    """告警监控（单轮）。"""
    with _db() as conn:
        _check_and_alert_stall(conn)
        candidates = _load_alert_candidates(conn, window_min)
        # 跨池互斥（审计 P1-5）：先取 squeeze 池在互斥窗口内已告警的符号（一次查询），
        # 命中的主池候选只留痕、不进本封邮件。
        muted = _cross_pool_recent(conn, sorted({c["symbol"] for c in candidates}),
                                   ("squeeze",))
        seen: set[str] = set()
        to_alert: list[dict] = []
        suppressed = 0
        suppressed_brk_short = 0
        for c in candidates:
            if c["symbol"] in seen or _in_cooldown_alert(conn, c["symbol"]):
                continue
            seen.add(c["symbol"])
            # BRK 空头停推（工单 SCAN-BRK-SHORT-OFF-001，依据见 SUPPRESS_BRK_SHORT 常量处）：
            # 结构性抑制，**单点**落在此处（发信组装层），不改 `detect_brk` 判据、不动落库。
            # 置于跨池互斥之前：本抑制是无条件的，与另一池是否告警无关。
            if _is_brk_short(c):
                _mark_alert_suppressed(conn, [c["id"]], SUPPRESS_BRK_SHORT_REASON)
                suppressed_brk_short += 1
                continue
            if c["symbol"] in muted:
                _mark_alert_suppressed(
                    conn, [c["id"]],
                    f"跨池互斥：squeeze 池已在 {CROSS_POOL_MUTE_MIN} 分钟内告警")
                suppressed += 1
                continue
            aid = _get_asset_id(conn, c["symbol"])   # 复用（_get_resonance 内原本也需查一次）
            to_alert.append({
                "signal": c,
                "resonance": _get_resonance(conn, c["symbol"], aid),
                "asset_id": aid,
            })

        if not to_alert:
            return {"candidates": len(candidates), "alerts": 0,
                    "suppressed_cross_pool": suppressed,
                    "suppressed_brk_short": suppressed_brk_short}

        # 变化榜（L0 融合，工单_L0告警邮件融合变化榜_2026-09-29）：预查一次、建
        # `asset_id → [上榜记录]` 反查 map（`get_daily_diff_summary` 自开连接池、不接 conn）。
        # **纯文案上下文**：只标注、不改判读/不抬 conviction/不绕门槛（守 N-11A4-G 定调）。
        diff_map, diff_date = {}, None
        if db_stats is not None:
            try:
                diff_map, diff_date = _diff_board_map(db_stats.get_daily_diff_summary())
            except Exception as exc:                # noqa: BLE001 - 变化榜失败不阻断告警
                print(f"[diff] 变化榜不可用，跳过标注: {exc}")

        # 历史先验：只对本封出现的 (价方向, OI 方向) 象限取一次
        quadrants = sorted({(it["signal"].get("p_dir"), it["signal"].get("oi_dir"))
                            for it in to_alert
                            if it["signal"].get("p_dir") and it["signal"].get("oi_dir")})
        priors = _scenario_priors(conn, quadrants)
        # 审计 NEW-C：结算间隔（小时）随信号带入渲染层，年化按品种实算（缺失回退 8h）。
        interval_map = _load_funding_interval_map(conn)
        # 开仓依据（审计_告警邮件开仓依据缺失 §三）：批级上下文（当日分桶 + 批级窗口
        # + 近 7 个有告警日的量能）只查一次，逐信号据此组装顺/逆风槽位。
        reason_ctx = _load_reason_context(conn)
        # 催化剂归因（伪领先识别）：自身/同赛道催化剂 → independent / sector_narrative
        # / pure_move。失败只降级标注、不阻断告警（归因是上下文，不是闸门）。
        # P0 审计 C1：原逐条串行 ~10 次远程往返 ≈4s/条，批量告警一次几十条会显著拉长
        # 发信延迟 → 改 attribution_for_many 整批集合查询（整批 ~7 次往返），并记录
        # 批次耗时便于观察。
        _attr_map: dict = {}
        if catalyst_attribution is not None and to_alert:
            try:
                _t0 = time.monotonic()
                _attr_map = catalyst_attribution.attribution_for_many(
                    conn, [(it["signal"].get("symbol") or "", it.get("asset_id"))
                           for it in to_alert])
                _dt = time.monotonic() - _t0
                print(f"[alert] 归因批次 {len(to_alert)} 条 · 总耗时 {_dt * 1000:.0f}ms · "
                      f"均耗 {_dt / len(to_alert) * 1000:.0f}ms")
            except Exception as exc:  # noqa: BLE001 - 归因失败不阻断告警
                print(f"[alert] 归因批处理失败，本批降级为空标注: {exc}")
        for it in to_alert:
            sig = it["signal"]
            it["prior"] = priors.get((sig.get("p_dir"), sig.get("oi_dir")))
            it["funding_interval_h"] = _lookup_funding(interval_map, sig.get("symbol") or "")
            it["reason"] = _build_reason(sig, reason_ctx)
            it["diff_date"] = diff_date
            it["diff_boards"] = diff_map.get(it.get("asset_id"), [])
            it["attribution"] = _attr_map.get(sig.get("symbol") or "", {})

        # 审计 B1：头部市场环境必须是**批次级全局 L0 regime**，与逐信号 context_tags
        # 解耦（BRK 信号的 context_tags 是 brk_*/vol_x=/bar= 原始 token，会污染头部）。
        regime = _build_regime(conn)
        regime_tags = regime["tags"]
        batch = {"regime": regime, "ctx": reason_ctx}
        html = _render_alert_email(to_alert, regime_tags, batch)
        from crypto_research.clients.notifier import EmailNotifier
        settings = _SETTINGS or get_settings(require_database=True)
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[WARN] SMTP 未配置，跳过发送")
            return {"candidates": len(candidates), "alerts": 0, "note": "smtp_not_configured"}

        ok, msg = notifier.send(
            _alert_title(to_alert),
            html,
            from_name="盘面信号扫描",
        )
        if ok:
            ids = [it["signal"]["id"] for it in to_alert]
            # 审计 O6（沿用 PROC-1 精神）：共振是渲染时实时查三张动态表算的，发信后
            # 因催化剂 7 天窗口漂移而**不可字节级回放**。把三段明细连同方向构成落
            # `detail`（jsonb，主池此前恒 NULL）作为快照，使历史邮件可独立复核。
            captured = datetime.now(timezone.utc).isoformat()
            snapshots = [
                (json.dumps({"resonance_snapshot": it["resonance"],
                             "attribution_snapshot": it.get("attribution"),
                             "captured_at": captured},
                            ensure_ascii=False, default=str),
                 it["signal"]["id"])
                for it in to_alert
            ]
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE biz.scan_signal SET alerted_at = NOW() WHERE id = ANY(%s)",
                    (ids,),
                )
                cur.executemany(
                    "UPDATE biz.scan_signal SET detail = COALESCE(detail, '{}'::jsonb) "
                    "|| %s::jsonb WHERE id = %s",
                    snapshots,
                )
            conn.commit()
            return {"candidates": len(candidates), "alerts": len(ids),
                    "suppressed_cross_pool": suppressed,
                    "suppressed_brk_short": suppressed_brk_short}
        else:
            print(f"[alert] 发送失败: {msg}")
            return {"candidates": len(candidates), "alerts": 0, "error": msg}


# ═══════════════════════════════════════════════════════════════
#  任务 6：Watchlist 监控（30 分钟）
# ═══════════════════════════════════════════════════════════════

def task_watchlist_monitor() -> dict:
    """解锁/空头/大户监控（单轮）。
    
    为减少重复实现，直接调用原脚本的 run_once 函数。
    """
    # 动态导入原脚本的 run_once
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "watchlist_mod", SCRIPT_DIR / "phase_watchlist_monitor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore

    settings = _SETTINGS or get_settings(require_database=True)
    mod.run_once(settings)
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════
#  任务 7：爆仓快照采集（5 分钟，CoinGlass coin-list）
# ═══════════════════════════════════════════════════════════════

CG_MIN_GAP = 0.3          # CoinGlass 请求最小间隔（实测 1.3 req/s 无 429，保守取 0.3）
_CG_CLIENT = None


def _coinglass():
    """惰性初始化 CoinGlass 客户端（单例，避免每轮新建 session）。"""
    global _CG_CLIENT
    if _CG_CLIENT is None:
        settings = _SETTINGS or get_settings(require_database=True)
        if not settings.coinglass_api_key:
            raise RuntimeError("COINGLASS_API_KEY 未配置，跳过爆仓采集")
        _CG_CLIENT = CoinGlassClient(
            settings.coinglass_api_key,
            base_url=settings.coinglass_base_url,
            min_request_gap=CG_MIN_GAP,
        )
    return _CG_CLIENT


def _perp_alias_map(symbols: list[str]) -> dict[str, str]:
    """CoinGlass 币种码 → 本库合约符号。

    精确码优先：CoinGlass 同时存在 PEPE 与 1000PEPE，不要让 1000PEPEUSDT 抢到 PEPE。
    """
    alias: dict[str, str] = {}
    for sym in symbols:
        for a in sqz.alias_bases(sym):
            alias.setdefault(a.upper(), sym)
    return alias


def task_scan_liquidation() -> dict:
    """刷 CoinGlass coin-list 滚动爆仓窗口 → biz.liquidation_snapshot（单轮）。

    HOBBYIST 套餐爆仓最小粒度 4h，拿不到细粒度历史序列，只能高频轮询落库。
    ⚠️ 口径（2026-09-21 审计 P1-1 更正）：`*_liq_usd_1h` 是 CoinGlass 的
    **滚动 1 小时窗口快照**，不是「某个整点的累计」。因此**相邻两次快照相减
    不等于该间隔内新增的爆仓额**——数学上是「新滚入窗口的量 − 滚出窗口的量」，
    在爆仓平稳时近似 0、在回落时恒为负（再被 max(…,0) 截断就是假 0）。
    消费侧必须直接使用该字段的**绝对值**（= 最近 1 小时爆仓额），严禁跨桶差分
    （见 `task_scan_squeeze` / `_latest_liq_snapshot`）。
    实测 coin-list 刷新约 20~40s 一次，5min 轮询不会漏采。
    24h 多空分列（`long/short_liq_usd_24h`，fix_068 补列）：同为**滚动窗口**，
    口径 = CoinGlass 全交易所；旧行无法回补 ⇒ NULL 保持 NULL，消费侧不得补 0。
    """
    client = _coinglass()
    rows = client.liquidation_coin_list()
    if not rows:
        return {"coin_list": 0, "mapped": 0}

    symbols = _get_usdt_perpetuals()
    alias = _perp_alias_map(symbols)
    ts = _bucket_5m(datetime.now(timezone.utc))

    payload = []
    for r in rows:
        sym = alias.get(str(r.get("symbol") or "").upper())
        if not sym:
            continue
        payload.append((
            sym, ts, "coinglass",
            r.get("liquidation_usd_1h"), r.get("liquidation_usd_4h"),
            r.get("liquidation_usd_12h"), r.get("liquidation_usd_24h"),
            r.get("long_liquidation_usd_1h"), r.get("short_liquidation_usd_1h"),
            r.get("long_liquidation_usd_4h"), r.get("short_liquidation_usd_4h"),
            # 24h 多空分列（fix_068 补列，早报 P0-D 方向行依赖）：
            # 接口历史上已返回这两个键（coinglass_client.liquidation_coin_list 文档串示例），
            # 只是写入端原先丢弃。键名不存在时 `.get` 返回 None ⇒ 落 NULL，**绝不填 0**（缺失≠0）。
            r.get("long_liquidation_usd_24h"), r.get("short_liquidation_usd_24h"),
        ))

    if payload:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO biz.liquidation_snapshot
                        (symbol, ts, source, liq_usd_1h, liq_usd_4h, liq_usd_12h, liq_usd_24h,
                         long_liq_usd_1h, short_liq_usd_1h, long_liq_usd_4h, short_liq_usd_4h,
                         long_liq_usd_24h, short_liq_usd_24h,
                         fetched_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                    ON CONFLICT (symbol, ts) DO UPDATE SET
                        liq_usd_1h=EXCLUDED.liq_usd_1h, liq_usd_4h=EXCLUDED.liq_usd_4h,
                        liq_usd_12h=EXCLUDED.liq_usd_12h, liq_usd_24h=EXCLUDED.liq_usd_24h,
                        long_liq_usd_1h=EXCLUDED.long_liq_usd_1h,
                        short_liq_usd_1h=EXCLUDED.short_liq_usd_1h,
                        long_liq_usd_4h=EXCLUDED.long_liq_usd_4h,
                        short_liq_usd_4h=EXCLUDED.short_liq_usd_4h,
                        long_liq_usd_24h=EXCLUDED.long_liq_usd_24h,
                        short_liq_usd_24h=EXCLUDED.short_liq_usd_24h,
                        fetched_at=NOW()
                    """,
                    payload,
                )
            conn.commit()
    return {"coin_list": len(rows), "mapped": len(payload),
            "universe": len(symbols), "bucket": ts.isoformat()}


# ═══════════════════════════════════════════════════════════════
#  任务 8：轧空 扫描 / 跟踪 / 判定（5 分钟）
# ═══════════════════════════════════════════════════════════════

LSR_ENDPOINTS = {
    "top_position_ratio": "/futures/data/topLongShortPositionRatio",
    "top_account_ratio": "/futures/data/topLongShortAccountRatio",
    "global_ratio": "/futures/data/globalLongShortAccountRatio",
    "taker_ratio": "/futures/data/takerlongshortRatio",
}


def _fetch_long_short_ratio(symbol: str, period: str = "5m", limit: int = 100) -> dict:
    """拉单币多空比：4 个免费端点合并为 {ts: {key: value}}，单端点失败不影响其余。

    `limit=100`（5m × 100 ≈ 8h）而非原 20（≈100min）：拉升期结构分解（§10.10）的窗口是
    `[surge_start_ts, now]`（跟踪期上限 180min），且首个 LSR 点的**基准桶**需要落到窗口
    左端之外，20 个点会取错基准桶（§12.1 / §10.10.7-①）。占比不落库——
    `longShare = r/(1+r)` 可由比值反推，故 `fix_056` 表结构无需变更。
    """
    merged: dict = {}
    for key, path in LSR_ENDPOINTS.items():
        try:
            data = _http_get(f"{FAPI_BASE}{path}",
                             {"symbol": symbol, "period": period, "limit": limit})
        except Exception as e:
            print(f"[scan_daemon][squeeze] {symbol} {key} 拉取失败: {type(e).__name__}",
                  file=sys.stderr)
            continue
        for row in data or []:
            try:
                ts = datetime.fromtimestamp(int(row["timestamp"]) / 1000, tz=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            val = row.get("buySellRatio") if key == "taker_ratio" else row.get("longShortRatio")
            if val is None:
                continue
            merged.setdefault(ts, {})[key] = float(val)
    return merged


def _live_price(symbol: str) -> float | None:
    """最新标记价（跟踪期峰值以实时价为准，避免 5min K 线粒度掩盖瞬时高点）。"""
    try:
        d = _http_get(f"{FAPI_BASE}/fapi/v1/ticker/price", {"symbol": symbol})
        return float(d["price"])
    except Exception:
        return None


def _chg_pct(rows: list[dict], back: int = 1) -> float | None:
    """最近一根收盘价相对 back 根之前的涨跌幅（%）。"""
    if len(rows) < back + 1:
        return None
    closes = [float(r["close_px"]) for r in rows]
    if not closes[-1 - back]:
        return None
    return (closes[-1] - closes[-1 - back]) / closes[-1 - back] * 100


def _vol_ratio(rows: list[dict], lookback: int = 20) -> float | None:
    """最新一根成交额 / 前 lookback 根均量。"""
    if len(rows) < lookback + 1:
        return None
    vols = [float(r["quote_vol"] or 0) for r in rows]
    mean = sum(vols[-(lookback + 1):-1]) / lookback
    return vols[-1] / mean if mean else None


def _last_at_or_before(rows: list[dict], when: datetime) -> dict | None:
    """取 ts ≤ when 的最后一条（rows 按 ts 升序）。"""
    hit = None
    for r in rows:
        if r["ts"] <= when:
            hit = r
        else:
            break
    return hit


LIQ_SNAPSHOT_MAX_AGE_MIN = 15   # 爆仓快照新鲜度上限（分钟，=3 个 5m 桶）；超龄视为缺失


def _latest_liq_snapshot(rows: list[dict], now: datetime) -> dict | None:
    """取最近一条**新鲜**的爆仓快照（CoinGlass 滚动 1h 窗口）。

    审计 P1-1：滚动窗口值不能跨桶相减（差值 = 新滚入 − 滚出，常为负 → 假 0），
    只能直接取绝对值，语义 = 「最近 1 小时的（多/空）爆仓额」。
    快照超过 `LIQ_SNAPSHOT_MAX_AGE_MIN` 分钟未更新则视为缺失（返回 None），
    绝不用 0 兜底。
    """
    if not rows:
        return None
    last = rows[-1]
    if (now - last["ts"]).total_seconds() / 60 > LIQ_SNAPSHOT_MAX_AGE_MIN:
        return None
    return last


def _fmt(v, digits: int = 2, suffix: str = "") -> str:
    if v is None:
        return "—"
    return f"{float(v):+.{digits}f}{suffix}"


def _fmt_ratio(v, digits: int = 1) -> str:
    """比例值（0.0123）→ '+1.23%'；None → '—'（与真值 0.0 必须可区分）。"""
    if v is None:
        return "—"
    return f"{float(v) * 100:+.{digits}f}%"


def _fmt_usd_abs(v) -> str:
    """**绝对**美元额 → '$1.23M' / '$345.6K'；None → '—'。

    ⚠️ 不加正负号（金额不是变化量），且 `None` 必须与真值 `0` 可区分：爆仓维的
    「没数据」与「确实没爆仓」是两件事（§3.3-1 缺失≠0）。
    """
    if v is None:
        return "—"
    x = float(v)
    if abs(x) >= 1e9:
        return f"${x / 1e9:.2f}B"
    if abs(x) >= 1e6:
        return f"${x / 1e6:.2f}M"
    if abs(x) >= 1e3:
        return f"${x / 1e3:.1f}K"
    return f"${x:.0f}"


def _liq_col(row, col: str):
    """从爆仓行安全取列（P0-A §4.1 消费点①②）：行缺失 / 列 NULL ⇒ None。

    ⚠️ **缺失 ≠ 0**：旧行没有 24h 分列、快照超龄时行本身为 None —— 两种情况都必须
    输出 None（展示成「—」），**不得**补 0 冒充「该窗口无爆仓」。
    """
    if not row:
        return None
    v = row.get(col)
    return None if v is None else float(v)


def _hhmm_bj(v) -> str:
    """时间（datetime / ISO 字符串）→ 'HH:MM'（北京时间）；无效值 → '—'。"""
    bj = to_bj(v)
    return bj.strftime("%H:%M") if bj is not None else "—"


def _entry_timeframe(track: dict) -> str:
    """入队时的初筛周期（5m/15m）；entry metrics 丢失时退化为 '短时'。"""
    m = track.get("metrics")
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:  # noqa: BLE001
            m = None
    if isinstance(m, dict) and m.get("timeframe"):
        return str(m["timeframe"])
    return "短时"


def _render_squeeze_alert(items: list[dict]) -> str:
    now_dt = datetime.now(timezone.utc)
    now = fmt_bj(now_dt, "%Y-%m-%d %H:%M") + "（北京时间）"
    # 配色按中文用户惯例（红涨绿跌）：多头胜=红、空头胜=绿
    colors = {sqz.LONG_WIN: "#ef4444", sqz.SHORT_WIN: "#22c55e",
              sqz.PROFIT_TAKE: "#f59e0b", sqz.CHURN: "#6b7280"}
    parts = []
    for it in items:
        v, m, t = it["verdict"], it["metrics"], it["track"]
        color = colors.get(v["conclusion"], "#6b7280")
        tf = m.get("surge_timeframe") or _entry_timeframe(t)
        timeline = (f"入队 {_hhmm_bj(t.get('started_at'))} → "
                    f"峰值 {_hhmm_bj(m.get('peak_ts'))} → 判定 {fmt_bj(now_dt, '%H:%M')}")
        cover = m.get("oi_cover")
        cover_txt = ""
        if isinstance(cover, dict) and cover.get("have") is not None \
                and cover["have"] < cover.get("expect", cover["have"]):
            cover_txt = f" · 数据覆盖 {cover['have']}/{cover['expect']} 桶"
        if m.get("data_missing"):
            cover_txt += f" · 缺失维度 {', '.join(m['data_missing'])}"
        if m.get("oi_lag_sec") is not None:
            cover_txt += f" · OI滞后 {int(m['oi_lag_sec'])}s"
        if m.get("top_ratio_base") is not None and m.get("top_ratio_now") is not None:
            top_txt = (f"{float(m['top_ratio_base']):.4f} → {float(m['top_ratio_now']):.4f}"
                       f"（Δ{_fmt(m.get('top_ratio_chg'), 3)}）")
        else:
            top_txt = f"Δ {_fmt(m.get('top_ratio_chg'), 3)}"
        taker_txt = _fmt(m.get("taker_ratio"), 2)
        if m.get("taker_ts"):
            taker_txt += f"（{_hhmm_bj(m['taker_ts'])}）"
        # ── P0-A §4.1 消费点①/②：24h 规模背景（**只展示，不进判定**）──────────────
        # 值来自 `metrics.fuel.liq_bg_*`（`squeeze_fuel.liq_background()`，滚动 **24h**
        # 窗口绝对值）。与上行的 `*_liq_usd_1h` **口径不同、窗口不同** ⇒ 只作规模参照，
        # 严禁换算 / 相除 / 跨桶差分（脚注同步披露）。1h 快照断裂时此处**仍可能**有值，
        # 正是「缺口存在性标注」的用途：区分「该币确实没爆仓」与「1h 快照断了」。
        _bg = m.get("fuel") if isinstance(m.get("fuel"), dict) else {}
        bg_long = _liq_col(_bg, "liq_bg_24h_long_usd")
        bg_short = _liq_col(_bg, "liq_bg_24h_usd")
        if bg_long is None and bg_short is None:
            bg_txt = " · 24h 累计 多 — / 空 —（该窗口无数据，非 0）"
        else:
            bg_txt = f" · 24h 累计 多 {_fmt_usd_abs(bg_long)} / 空 {_fmt_usd_abs(bg_short)}"
        parts.append(
            f"<div style='margin:8px 0;padding:10px;border-left:4px solid {color};background:#f9fafb'>"
            f"<b>{t['symbol']}</b> "
            f"<span style='color:{color};font-weight:bold'>{sqz.CONCLUSION_LABEL[v['conclusion']]}</span>"
            f" <small>（置信度 {v['confidence']}）</small><br>"
            f"<small>{tf}涨幅 {_fmt(m['surge_pct'], 2, '%')} · 峰值 {m['peak_px']} → 现价 {m['last_px']}"
            f"（回撤 {m['retrace_pct']:.2f}%）</small><br>"
            f"<small style='color:#666'>{timeline}{cover_txt}</small><br>"
            f"<small>ΔOI {_fmt(m['d_oi_pct'], 2, '%')} | "
            f"CVD占比 {_fmt_ratio(m.get('cvd_ratio'), 1)} | "
            f"最近1h多单爆仓/成交额 {_fmt_ratio(m.get('long_liq_ratio'), 3)} | "
            f"最近1h空单爆仓/成交额 {_fmt_ratio(m.get('short_liq_ratio'), 3)}{bg_txt} | "
            f"大户持仓多空比 {top_txt} | "
            f"主动买卖比 {taker_txt}</small><br>"
            f"<small style='color:#444'>判定依据：{v['reason']}</small>"
            f"</div>")
    return (f"<html><body style='font-family:Arial,\"Microsoft YaHei\",sans-serif'>"
            f"<h2 style='margin:0'>🎯 轧空行情胜负判定</h2>"
            f"<p style='margin:0 0 8px;color:#666;font-size:13px'>生成于 {now} · "
            f"共 {len(items)} 个币（冲高回撤后判定，仅数据监控）</p>"
            f"{''.join(parts)}"
            f"<p style='color:#999;font-size:12px'>口径：爆仓＝CoinGlass 全交易所滚动 1 小时"
            f"（多空分列），分母为币安 24h 成交额，两者非同一交易所口径，比例仅作横向比较；"
            f"「24h 累计」＝同一来源的<b>滚动 24h 窗口绝对值</b>（口径标签 `liq_bg_scope="
            f"{sqz_fuel.LIQ_BG_SCOPE}`），与上表 1h 比率<b>窗口不同、不可换算、不可相除</b>；"
            f"两者均为滚动窗口累计额，<b>严禁跨桶差分</b>（相邻快照相减＝「新滚入−滚出」，"
            f"平稳时≈0、回落时为负），也<b>严禁</b>用 `24h ÷ 24` 当 1h —— 故只并列展示、不合并成一个数；"
            f"「—」＝该维度数据缺失，非 0。</p>"
            f"<p style='color:#999;font-size:12px'>本邮件为合约盘面数据分析参考，不构成投资建议。</p>"
            f"</body></html>")


# 轧空池实时告警开关：`True` = 影子模式（照常判定落库，但不发邮件）。
# 降为影子的原因：判定阈值标定在极小且单一 regime 的样本上，样本内选参、无 holdout
# 验证（见设计方案 §12.1-A1/A2）。影子期继续积累判定记录供回放，口径通过验证后再恢复发送。
SQUEEZE_ALERT_SHADOW = True
# 影子模式可观测标记（诊断_轧空邮件断流_2026-09-23 §6.2，P0）：
# 影子分支每吞掉一批判定就写一条心跳行（task=SHADOW_MARKER_TASK）。没有它时，
# 「有意不发信」与「发信分支坏了」在库里都是 `alerted_at IS NULL`，不可区分 ——
# 正是 2026-09-23 轧空邮件静默断流而两层看门狗全部无感的原因。
# 外部看门狗据此区分两类静默（见 check_scan_freshness._squeeze_silence_note）。
# ⚠️ 必须与 check_scan_freshness.SHADOW_MARKER_TASK 同值（有单测守卫）。
SHADOW_MARKER_TASK = "squeeze_shadow"


def task_scan_squeeze(min_vol_usd: float = 5_000_000) -> dict:
    """轧空扫描（单轮）：① 拉升初筛+轧空确认入队 ② 队列跟踪峰值 ③ 回撤后判定胜负。

    数据口径：
      - 价格/涨幅/放量：biz.asset_klines 5m/15m（scan_klines 采集）
      - OI / CVD：biz.oi_cvd_snapshot 5m（scan_oi_cvd 采集）
      - 爆仓：biz.liquidation_snapshot（CoinGlass coin-list **滚动 1h 窗口绝对值**，见任务 7；
        严禁跨桶差分——滚动窗口相减不等于窗口内新增，见 `_latest_liq_snapshot`）
      - 多空比：biz.long_short_ratio（Binance /futures/data/*，仅对跟踪中币按需拉取）
    判定口径修正与阈值定义见 crypto_research.analysis.squeeze 模块文档。
    **只输出信号与告警，不做任何下单。**
    """
    now = datetime.now(timezone.utc)
    vol24 = _get_24h_quote_volume()
    symbols = [s for s in _get_usdt_perpetuals() if vol24.get(s, 0) >= min_vol_usd]
    stats = {"universe": len(symbols), "scanned": 0, "surge": 0, "enqueued": 0,
             "tracked": 0, "judged": 0, "expired": 0, "skipped": 0,
             "insufficient_coverage": 0, "alerts": 0, "shadow": 0}
    if not symbols:
        return stats

    # ── HTTP 先行（审计 P2-2）：先取跟踪币的实时价与多空比，再进 DB，
    # 让网络 I/O 完全不落在数据库连接/事务上 ─────────────────────────
    with _db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT symbol FROM biz.squeeze_track WHERE status='tracking'")
            pre_syms = [r[0] for r in cur.fetchall()]
        conn.commit()
    px_map: dict[str, float | None] = {}
    lsr_map: dict[str, dict] = {}
    for sym in pre_syms:
        px_map[sym] = _live_price(sym)
        lsr_map[sym] = _fetch_long_short_ratio(sym)

    with _db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT symbol, interval, open_time, close_px, quote_vol "
                "FROM biz.asset_klines WHERE interval IN ('5m','15m') "
                "AND open_time >= NOW() - INTERVAL '3 hours' "
                "ORDER BY symbol, interval, open_time")
            k_rows = cur.fetchall()
            cur.execute(
                "SELECT symbol, ts, oi_usd, cvd_5m_usd, vol_5m_usd "
                "FROM biz.oi_cvd_snapshot WHERE source='realtime' "
                "AND ts >= NOW() - INTERVAL '4 hours' "
                "ORDER BY symbol, ts")
            oi_rows = cur.fetchall()
            cur.execute(
                # P0-A §4.1 消费点①②：除判定侧的 `*_liq_usd_1h` 外，另取**滚动 24h 分列**
                # （fix_068 补列）作**规模背景**。⚠️ 两列口径不同（1h vs 24h 滚动窗口）：
                # 只作展示，严禁换算/相除/跨桶差分（见 `_render_squeeze_email` 脚注）。
                "SELECT symbol, ts, long_liq_usd_1h, short_liq_usd_1h, "
                "       long_liq_usd_24h, short_liq_usd_24h "
                "FROM biz.liquidation_snapshot WHERE ts >= NOW() - INTERVAL '4 hours' "
                "ORDER BY symbol, ts")
            liq_rows = cur.fetchall()
            cur.execute("SELECT * FROM biz.squeeze_track WHERE status='tracking'")
            tracks = cur.fetchall()
            cur.execute(
                "SELECT DISTINCT symbol FROM biz.squeeze_track "
                "WHERE status IN ('judged','expired') "
                "AND updated_at > NOW() - make_interval(hours => %s)",
                (sqz.SQUEEZE_COOLDOWN_H,))
            cooldown = {r["symbol"] for r in cur.fetchall()}
        conn.commit()

        by_k: dict[str, dict[str, list[dict]]] = {}
        for r in k_rows:
            by_k.setdefault(r["symbol"], {}).setdefault(r["interval"], []).append(r)
        by_oi: dict[str, list[dict]] = {}
        for r in oi_rows:
            by_oi.setdefault(r["symbol"], []).append(r)
        by_liq: dict[str, list[dict]] = {}
        for r in liq_rows:
            by_liq.setdefault(r["symbol"], []).append(r)

        tracking = {t["symbol"] for t in tracks}
        stats["tracked"] = len(tracking)

        # ── 阶段 1：拉升初筛 + 轧空确认 → 入队 ────────────────────
        new_tracks: list[tuple] = []
        for sym in symbols:
            if sym in tracking or sym in cooldown:
                continue
            kk = by_k.get(sym) or {}
            k5, k15 = kk.get("5m", []), kk.get("15m", [])
            if not k5:
                continue
            if (now - k5[-1]["open_time"]).total_seconds() / 60 > MAX_KLINE_AGE_MIN["5m"]:
                continue  # K 线陈旧，不用旧数据出假信号
            stats["scanned"] += 1

            sur = sqz.screen_surge(_chg_pct(k5), _chg_pct(k15), _vol_ratio(k5))
            if not sur:
                continue
            stats["surge"] += 1

            oi = by_oi.get(sym, [])
            oi_chg = None
            if len(oi) >= 3 and oi[-3]["oi_usd"]:
                oi_chg = ((float(oi[-1]["oi_usd"]) - float(oi[-3]["oi_usd"]))
                          / float(oi[-3]["oi_usd"]) * 100)
            lq_now = _latest_liq_snapshot(by_liq.get(sym) or [], now)
            short_liq_ratio = None
            if lq_now and vol24.get(sym) and lq_now["short_liq_usd_1h"] is not None:
                # 滚动 1h 窗口取绝对值（不跨桶差分，不做 max(…,0) 截断）
                short_liq_ratio = float(lq_now["short_liq_usd_1h"]) / vol24[sym]
            cvd_ratio = None
            if len(oi) >= 2:
                v = sum(float(r["vol_5m_usd"] or 0) for r in oi[-2:])
                cvd_ratio = sum(float(r["cvd_5m_usd"] or 0) for r in oi[-2:]) / v if v else None

            ok, why = sqz.confirm_squeeze(oi_chg, short_liq_ratio, cvd_ratio)
            if not ok:
                continue
            if len(tracking) + len(new_tracks) >= sqz.TRACK_QUEUE_MAX:
                stats["skipped"] += 1
                continue
            entry_metrics = {
                "confirm": why, "timeframe": sur["timeframe"],
                "oi_chg_pct": None if oi_chg is None else round(oi_chg, 3),
                "short_liq_ratio": None if short_liq_ratio is None else round(short_liq_ratio, 6),
                "cvd_ratio": None if cvd_ratio is None else round(cvd_ratio, 4),
                "liq_ts": lq_now["ts"].isoformat() if lq_now else None,
                "liq_scope": "coinglass_rolling_1h",
            }
            new_tracks.append((
                sym, now, k5[-1]["open_time"], float(k5[-2]["close_px"]),
                round(sur["chg_pct"], 2), float(k5[-1]["close_px"]), now,
                float(k5[-1]["close_px"]), now, 0.0,
                now + timedelta(minutes=sqz.TRACK_EXPIRE_MIN),
                json.dumps(entry_metrics, ensure_ascii=False),
            ))

        # ── 阶段 2/3：跟踪峰值 → 回撤判定 ──────────────────────────
        ratio_upserts: list[tuple] = []
        track_updates: list[tuple] = []
        judged_items: list[dict] = []
        for t in tracks:
            sym = t["symbol"]
            px = px_map.get(sym)   # HTTP 已在进 DB 前取好（审计 P2-2）
            if px is None:
                continue
            peak_px = float(t["peak_px"] or px)
            peak_ts = t["peak_ts"] or t["started_at"]
            if px > peak_px:
                peak_px, peak_ts = px, now
            retrace = (peak_px - px) / peak_px * 100 if peak_px else 0.0

            # ── 拉升期结构分解（§10.10，**影子模式**：只落 `metrics.fuel`，不发信）──
            # 窗口 W = [surge_start_ts, now]（**与 §10.6 判定窗口 [peak_ts, now] 不同，
            # 勿混用**）。每轮跟踪都算（时效性即价值：行情还在拉升/刚见顶就要能提示）；
            # 判定阈值为未标定初值、dL/dS 与买平/卖平均为**代理口径**，故先只落库观察，
            # 待样本积累后再决定开信与定阈值（§10.10.7-③ / §10.10.8）。
            fuel = sqz_fuel.evaluate_fuel(
                oi_rows=by_oi.get(sym, []),
                lsr_points=[(ts, vals.get("top_position_ratio"))
                            for ts, vals in (lsr_map.get(sym) or {}).items()],
                liq_rows=by_liq.get(sym, []),
                k_rows=(by_k.get(sym) or {}).get("5m", []),
                vol24_usd=vol24.get(sym),
                surge_start_ts=t["surge_start_ts"] or t["started_at"],
                now=now)
            fuel_json = json.dumps({"fuel": fuel}, ensure_ascii=False)

            if sqz.is_expired(t["started_at"], now):
                track_updates.append((
                    "expired", peak_px, peak_ts, px, now, round(retrace, 2), None,
                    f"跟踪 {sqz.TRACK_EXPIRE_MIN} 分钟未触发回撤判定", fuel_json, None,
                    t["id"]))
                stats["expired"] += 1
                continue

            fire, why = sqz.should_judge(retrace, peak_ts, now)
            if not fire:
                track_updates.append((
                    "tracking", peak_px, peak_ts, px, now, round(retrace, 2), None,
                    None, fuel_json, None, t["id"]))
                continue

            # 回撤窗口 [peak_ts, now] 指标
            oi_sym = by_oi.get(sym, [])
            win_oi = [r for r in oi_sym if r["ts"] >= peak_ts]
            # 覆盖率闸门（审计 P1-2）：快照型数据停机即永久丢失，窗口残缺时
            # 任何「窗口指标」都名不副实 → 拒绝判定，宁缺毋错。
            # 期望桶数按 5m 对齐边界计（含 peak 所在桶），避免把部分桶算进去。
            first_bucket = -(-int(peak_ts.timestamp()) // BUCKET_SECONDS)
            last_bucket = int(now.timestamp()) // BUCKET_SECONDS
            expect_buckets = max(1, last_bucket - first_bucket + 1)
            coverage = len(win_oi) / expect_buckets
            # 尾部连续性（SQZ-03）：覆盖率只看「数量」，前段齐、尾部断照样骗过闸门。
            # 实测 OI 与 squeeze 同相位（offset 差 = 整周期），正常数据年龄 ≈170s；
            # >2×BUCKET(600s) 说明最近桶迟迟没落库，窗口右端已失真。
            oi_ts_max = oi_sym[-1]["ts"] if oi_sym else None
            oi_lag_sec = None if oi_ts_max is None else (now - oi_ts_max).total_seconds()
            tail_gap = oi_lag_sec is not None and oi_lag_sec > 2 * BUCKET_SECONDS
            # 中段/左端连续性（复验 P2-d / P3）：覆盖率与 tail_gap 都不拦「前段齐、
            # 中段缺桶、尾部齐」，而重启丢的恰是中间桶（快照不可回补）⇒ 窗口指标被
            # 悄悄污染。判定区间 `[first_bucket, last_bucket)`（右端正在采集的桶归
            # tail_gap 管）；左端缺桶单列（head_gap）——`base_oi` 会落到窗口之外。
            present = {int(r["ts"].timestamp()) // BUCKET_SECONDS for r in win_oi}
            gap_ok, head_gap, mid_gap = sqz.window_gate(
                present, first_bucket, last_bucket)
            if coverage < sqz.MIN_WINDOW_COVERAGE or tail_gap or not gap_ok:
                stats["insufficient_coverage"] += 1
                if coverage < sqz.MIN_WINDOW_COVERAGE:
                    reason = (f"判定窗口数据覆盖不足 {len(win_oi)}/{expect_buckets} 桶，暂不判定")
                elif tail_gap:
                    reason = "判定窗口尾部 OI 桶缺失，暂不判定"
                else:
                    # 文案由 squeeze.gap_reason() 统一产出（复验 D6）——前缀「判定窗口」是
                    # check_scan_freshness `reason LIKE '判定窗口%'` 的耦合点，勿就地拼接。
                    reason = sqz.gap_reason(head_gap, mid_gap, len(win_oi), expect_buckets)
                if oi_lag_sec is not None:
                    reason += f"（OI 最新桶滞后 {oi_lag_sec:.0f}s）"
                print(f"[scan_daemon][squeeze] {sym} {reason}", file=sys.stderr)
                # 复验 F5：SQL 侧必须是**合并**语义（`metrics || %s`）而不是覆盖——
                # `COALESCE(%s::jsonb, metrics)` 是整对象替换，而 tracking 行的 metrics
                # 还承载**入场指标**（`confirm`/`oi_chg_pct`/`short_liq_ratio`/`cvd_ratio`）；
                # 拒判路径写整对象会把入场依据永久覆盖掉（该行仍是 tracking ⇔ 未判定，
                # 后续分析再也还原不了入场依据）⇒ 为改善可观测性反而毁掉另一类可观测性。
                # `COALESCE(%s::jsonb,'{}')` 保住「%s 为 NULL 时不改动」的原语义。
                track_updates.append((
                    "tracking", peak_px, peak_ts, px, now, round(retrace, 2), None,
                    reason, json.dumps({
                        "gap_metric_ver": sqz.GAP_METRIC_VER,
                        "head_gap_buckets": head_gap,
                        "mid_gap_buckets": mid_gap,
                        "oi_cover": {"have": len(win_oi), "expect": expect_buckets},
                        "oi_lag_sec": None if oi_lag_sec is None else round(oi_lag_sec),
                        # 复验 F6f：judged 必经闸门 ⇒ 其 head/mid_gap 数学上恒 0/1，看不出
                        # 病例分布；补一个布尔位，两次路径都落，才能直接数通过/拒绝。
                        "gate_ok": False,
                        # 燃料评估与判定闸门**各自独立**（窗口不同、口径不同）：
                        # 判定窗口残缺不阻碍燃料评估，反之亦然 ⇒ 两条路径都落 `fuel`。
                        "fuel": fuel,
                    }, ensure_ascii=False), None, t["id"]))
                continue
            # 基准取「峰值时刻或之前最近一条」；峰值早于所有可用桶时退化为窗口首条
            base_oi = _last_at_or_before(oi_sym, peak_ts) or (win_oi[0] if win_oi else None)
            d_oi = None
            if win_oi and base_oi and base_oi["oi_usd"] and win_oi[-1]["oi_usd"]:
                d_oi = ((float(win_oi[-1]["oi_usd"]) - float(base_oi["oi_usd"]))
                        / float(base_oi["oi_usd"]) * 100)
            cvd_ratio = None
            if win_oi:
                v = sum(float(r["vol_5m_usd"] or 0) for r in win_oi)
                cvd_ratio = (sum(float(r["cvd_5m_usd"] or 0) for r in win_oi) / v) if v else None

            # 爆仓取「最近 1h 滚动窗口」绝对值（不跨桶差分、不 max(…,0) 截断）
            lq_now = _latest_liq_snapshot(by_liq.get(sym) or [], now)
            long_liq_ratio = short_liq_ratio = None
            liq_ts = None
            if lq_now and vol24.get(sym):
                liq_ts = lq_now["ts"].isoformat()
                if lq_now["long_liq_usd_1h"] is not None:
                    long_liq_ratio = float(lq_now["long_liq_usd_1h"]) / vol24[sym]
                if lq_now["short_liq_usd_1h"] is not None:
                    short_liq_ratio = float(lq_now["short_liq_usd_1h"]) / vol24[sym]

            merged = lsr_map.get(sym) or {}
            for r_ts, vals in merged.items():
                ratio_upserts.append((
                    sym, "5m", r_ts, vals.get("top_position_ratio"),
                    vals.get("top_account_ratio"), vals.get("global_ratio"),
                    vals.get("taker_ratio")))
            top_chg = top_base = top_now = taker_now = taker_ts = None
            if merged:
                taker_ts, taker_now = sqz.latest_ratio_ts(merged, "taker_ratio")
                top_base = sqz.latest_ratio(merged, "top_position_ratio", peak_ts)
                top_now = sqz.latest_ratio(merged, "top_position_ratio")
                if top_base is not None and top_now is not None:
                    top_chg = top_now - top_base

            verdict = sqz.evaluate_battle(
                d_oi_pct=d_oi, cvd_ratio=cvd_ratio, long_liq_ratio=long_liq_ratio,
                top_ratio_chg=top_chg, taker_ratio=taker_now)
            metrics = dict(verdict["metrics"])
            metrics.update({
                "peak_px": peak_px, "peak_ts": peak_ts.isoformat(),
                "last_px": px, "retrace_pct": round(retrace, 2),
                "surge_pct": float(t["surge_pct"] or 0),
                "surge_timeframe": _entry_timeframe(t),
                "short_liq_ratio": None if short_liq_ratio is None else round(short_liq_ratio, 6),
                "liq_ts": liq_ts, "liq_scope": "coinglass_rolling_1h",
                "top_ratio_base": top_base, "top_ratio_now": top_now,
                "taker_ts": taker_ts.isoformat() if taker_ts else None,
                "oi_cover": {"have": len(win_oi), "expect": expect_buckets},
                "oi_lag_sec": None if oi_lag_sec is None else round(oi_lag_sec),
                # 窗口内连续缺桶（复验 P2-d / P3）：仅作观测，不参与判定（判定已在闸门处完成）；
                # `head_gap_buckets` 单列——左端缺桶会让 base_oi 落到窗口之外，语义更重。
                # `gap_metric_ver`（复验 D5）：v1 的 `mid_gap_buckets` 含左端起，v2 不含 ⇒
                # 跨版本回看该字段必须先看版本位，否则误读历史行。
                "gap_metric_ver": sqz.GAP_METRIC_VER,
                "head_gap_buckets": head_gap,
                "mid_gap_buckets": mid_gap,
                # 复验 F6f：与拒判路径同键的布尔位（此处恒 True）——judged 必经闸门 ⇒
                # head/mid_gap 恒 0/1，只有这个位能直接数出「通过 vs 拒绝」的分布。
                "gate_ok": True,
                "trigger": why,
                # 拉升期结构分解（§10.10，影子模式）：与判定指标**同一行**并存，
                # 键名分开（判定用顶层键，燃料在 `fuel` 下），便于回放时对照两个窗口。
                "fuel": fuel,
            })
            track_updates.append((
                "judged", peak_px, peak_ts, px, now, round(retrace, 2),
                verdict["conclusion"], verdict["reason"],
                json.dumps(metrics, ensure_ascii=False), now, t["id"]))
            judged_items.append({"track": t, "verdict": verdict, "metrics": metrics})
            stats["judged"] += 1

        # ── 落库 ────────────────────────────────────────────────
        # 至此才开启**写事务**：读阶段已 commit、HTTP 已在进块前取完、中间为纯内存
        # 计算（不 execute），故本事务不含网络 I/O（审计 P2-2 / 工单 SQZ-05）。
        id_by_symbol: dict[str, int] = {}
        with conn.cursor() as cur:
            if new_tracks:
                cur.executemany(
                    """
                    INSERT INTO biz.squeeze_track
                        (symbol, status, started_at, surge_start_ts, surge_start_px,
                         surge_pct, peak_px, peak_ts, last_px, last_ts, retrace_pct,
                         expires_at, metrics, updated_at)
                    VALUES (%s,'tracking',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
                    ON CONFLICT (symbol) WHERE status='tracking' DO NOTHING
                    """,
                    new_tracks)
                stats["enqueued"] = len(new_tracks)
            if track_updates:
                cur.executemany(
                    """
                    UPDATE biz.squeeze_track SET
                        status=%s, peak_px=%s, peak_ts=%s, last_px=%s, last_ts=%s,
                        retrace_pct=%s, conclusion=%s, reason=%s,
                        metrics=COALESCE(metrics || COALESCE(%s::jsonb, '{}'::jsonb), metrics),
                        judged_at=%s, updated_at=NOW()
                    WHERE id=%s
                    """,
                    track_updates)
            if ratio_upserts:
                cur.executemany(
                    """
                    INSERT INTO biz.long_short_ratio
                        (symbol, period, ts, top_position_ratio, top_account_ratio,
                         global_ratio, taker_ratio, fetched_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
                    ON CONFLICT (symbol, period, ts) DO UPDATE SET
                        top_position_ratio=EXCLUDED.top_position_ratio,
                        top_account_ratio=EXCLUDED.top_account_ratio,
                        global_ratio=EXCLUDED.global_ratio,
                        taker_ratio=EXCLUDED.taker_ratio,
                        fetched_at=NOW()
                    """,
                    ratio_upserts)
            for it in judged_items:
                v, m, t = it["verdict"], it["metrics"], it["track"]
                p_dir = {sqz.LONG_WIN: "up", sqz.SHORT_WIN: "down",
                         sqz.PROFIT_TAKE: "down"}.get(v["conclusion"])
                cvd = m.get("cvd_ratio")
                cvd_dir = None if cvd is None else ("down" if cvd < 0 else "up")
                cur.execute(
                    """
                    INSERT INTO biz.scan_signal
                        (signal_ts, symbol, pool, scenario, timeframe, p_dir, price_chg_pct,
                         oi_chg_pct, cvd_dir, confidence, context_tags, trigger_price,
                         detail, status)
                    VALUES (%s,%s,'squeeze',%s,'5m',%s,%s,%s,%s,%s,%s,%s,%s::jsonb,'confirmed')
                    RETURNING id
                    """,
                    (now, t["symbol"], f"SQZ_{v['conclusion'].upper()}", p_dir,
                     round(float(t["surge_pct"] or 0), 2), m["d_oi_pct"],
                     cvd_dir, v["confidence"],
                     [sqz.CONCLUSION_LABEL[v["conclusion"]],
                      f"retrace={m['retrace_pct']}%", m["trigger"]],
                     m["peak_px"], json.dumps(m, ensure_ascii=False)))
                sid = cur.fetchone()[0]
                id_by_symbol[t["symbol"]] = sid
            conn.commit()

    # ── 跨池互斥（审计 P1-5）────────────────────────────────────
    # 同币若在互斥窗口内已被主池告警过（实测 XMR 39min / 龙虾 41min），本封只留痕不发信：
    # 两侧口径相反的告警（主池「多头进攻做多」vs 轧空「多空平局 churn」）会直接互相打架。
    muted: set[str] = set()
    if judged_items:
        with _db() as conn:
            muted = _cross_pool_recent(
                conn, sorted({it["track"]["symbol"] for it in judged_items}), ("main",))
            _mark_alert_suppressed(
                conn, [id_by_symbol[s] for s in muted if s in id_by_symbol],
                f"跨池互斥：主池已在 {CROSS_POOL_MUTE_MIN} 分钟内告警")
    send_items = [it for it in judged_items if it["track"]["symbol"] not in muted]
    stats["suppressed_cross_pool"] = len(judged_items) - len(send_items)

    # ── 判定成功 → 发告警（只发一次，不做 12h 冷却）──────────────
    if send_items:
        send_ids = [id_by_symbol[it["track"]["symbol"]] for it in send_items]
        if SQUEEZE_ALERT_SHADOW:
            # 影子模式：判定照常入队/跟踪/落库（上面已 INSERT status='confirmed'），
            # 只是不发邮件，供回放取数与口径验证。
            # 不写 `alerted_at` —— 它同时是主池「跨池互斥」的判据，影子期既然不发信，
            # 就不该让主池因一封并不存在的邮件被静音。
            print(f"[scan_daemon][squeeze][shadow] 判定 {len(send_items)} 币，影子模式不发信："
                  f"{', '.join(it['track']['symbol'] for it in send_items)}")
            stats["shadow"] = len(send_items)
            # 可观测标记（诊断 §6.2）：让「有意不发信」从不可观测变成可观测量。
            # 外部看门狗读到该行新鲜 ⇒ 把「判定成立却未发信」判为**主动静默（非故障）**；
            # 读不到 ⇒ 判为**疑似故障静默**并告警。
            _write_heartbeat(SHADOW_MARKER_TASK, True)
        else:
            settings = _SETTINGS or get_settings(require_database=True)
            from crypto_research.clients.notifier import EmailNotifier
            notifier = EmailNotifier(settings)
            if not notifier.configured:
                print("[WARN] SMTP 未配置，跳过轧空判定告警")
            else:
                ok, msg = notifier.send(
                    f"🎯 轧空胜负判定：{len(send_items)} 币",
                    _render_squeeze_alert(send_items), from_name="轧空扫描")
                if ok:
                    with _db() as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE biz.scan_signal SET alerted_at=NOW() WHERE id = ANY(%s)",
                                (send_ids,))
                        conn.commit()
                    stats["alerts"] = len(send_ids)
                else:
                    print(f"[scan_daemon][squeeze] 告警发送失败: {msg}", file=sys.stderr)

    return stats


# ═══════════════════════════════════════════════════════════════
#  任务 9：采集数据保留期清理（每日，按表分档）
# ═══════════════════════════════════════════════════════════════

LIQ_RETENTION_DAYS = 30   # biz.liquidation_snapshot 保留天数（约 15 万行/天）
# 审计 §12.1-1：原先只清 liquidation_snapshot，oi_cvd_snapshot / asset_klines 只增不减。
# oi_cvd_snapshot 约 15 万行/天（288 桶 × 528 币），90 天 ≈ 1350 万行。
OI_CVD_RETENTION_DAYS = 90
# asset_klines 按周期分档：5m 量最大、只留够回测的窗口。
# 1h **不再设保留期**（不入档 = 永不清理）：它是回测的最长参考周期，原先的 730 天
# 会把「全周期 2023~2026」回测窗口裁到近 2 年（详见设计方案 §10.5.5）。
KLINE_RETENTION_DAYS = {"5m": 90, "15m": 180}
# sys.task_log 是工作台任务输出日志（task_manager.py 逐行写入），原先零清理、永久增长。
# 2026-12-05 实测 298 万行 / 560MB，其中 60 天以上 150 万行且无回读价值。
# 取 60 天：足够复盘近两个月任务，又不让日志表无限膨胀。
TASK_LOG_RETENTION_DAYS = 60


def task_prune_scan_data(retention_days: int = LIQ_RETENTION_DAYS) -> dict:
    """清理超出保留期的高频采集数据（每日一次）。

    覆盖三张高频时序表（审计 §12.1-1：原先只清 liquidation_snapshot）：

      - `biz.liquidation_snapshot`：`LIQ_RETENTION_DAYS`（30 天，稳态约 450 万行）
      - `biz.oi_cvd_snapshot`：`OI_CVD_RETENTION_DAYS`（90 天）
      - `biz.asset_klines`：按周期分档 `KLINE_RETENTION_DAYS`（5m/15m；1h 不清理）

    两条 DELETE 都命中现有索引（`idx_oi_cvd_snapshot_ts`、
    `idx_asset_klines_interval_ot`），不会退化成全表扫描。
    `biz.squeeze_track` 终态行与 `biz.scan_signal` 体量小且有回溯价值，刻意不清理。
    """
    with _db() as conn:
        stats: dict[str, int] = {}
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM biz.liquidation_snapshot "
                "WHERE ts < NOW() - make_interval(days => %s)",
                (int(retention_days),))
            stats["liquidation_snapshot"] = cur.rowcount

            cur.execute(
                "DELETE FROM biz.oi_cvd_snapshot "
                "WHERE ts < NOW() - make_interval(days => (%s)::int)",
                (int(OI_CVD_RETENTION_DAYS),))
            stats["oi_cvd_snapshot"] = cur.rowcount

            kline_deleted = 0
            for iv, days in KLINE_RETENTION_DAYS.items():
                cur.execute(
                    "DELETE FROM biz.asset_klines "
                    "WHERE interval = %s AND open_time < NOW() - make_interval(days => (%s)::int)",
                    (iv, int(days)))
                kline_deleted += cur.rowcount
            stats["asset_klines"] = kline_deleted

            # sys.task_log：按 created_at 删（该列 2026-12-05 补了
            # idx_task_log_created_at，DELETE 不会退化成全表扫描）。
            cur.execute(
                "DELETE FROM sys.task_log "
                "WHERE created_at < NOW() - make_interval(days => (%s)::int)",
                (int(TASK_LOG_RETENTION_DAYS),))
            stats["task_log"] = cur.rowcount
        conn.commit()
    return {"retention_days": int(retention_days),
            "oi_cvd_retention_days": int(OI_CVD_RETENTION_DAYS),
            "kline_retention_days": dict(KLINE_RETENTION_DAYS),
            "task_log_retention_days": int(TASK_LOG_RETENTION_DAYS),
            **stats}


# ═══════════════════════════════════════════════════════════════
#  任务 10：信号生命周期巡检（30 分钟）
# ═══════════════════════════════════════════════════════════════

# 信号有效期（设计文档 §6.3 / §12.1-4）。各池语义不同，取值依据：
#   - 主池 / 蓄势池 BRK：24h —— §8 结论 3「1h 窗口全档位期望 <0.6%（成本吃光），
#     24h 为主窗口 → 警报语义为『24h 持有观察』」，超过 24h 的信号不再具参考性。
#   - 蓄势池 ACC：7 天 —— 与 ACC_BRK_CANDIDATE_DAYS 对齐：BRK 升级候选集要求
#     「近 7 天内 active 的 ACC 信号」，ACC 若提前过期，这批币就永远等不到突破判定。
SIGNAL_TTL_MAIN_H = 24
SIGNAL_TTL_ACC_DAYS = 7


def task_expire_signals() -> dict:
    """信号生命周期巡检：把超期的 active/confirmed 信号置 expired 并写 expired_at（每 30 分钟）。

    实现设计文档 §6.3 的「超时退出」一段（§12.1-4 缺口）。原状：`biz.scan_signal`
    只有写入没有退出，`status` 恒为 active、`expired_at` 无人写 —— 观察名单没有
    退出机制，告警冷却、执行层冷却（查 created_at 窗口）与后续统计都会越来越脏。

    有效期语义见 SIGNAL_TTL_* 常量（主池/BRK 24h、ACC 7 天）。

    两个实现选择：
      - `expired_at` 写**确定性截止时刻**（`signal_ts + TTL`）而非 `NOW()`：本任务
        每 30 分钟才跑一轮，写 NOW() 会让实际有效期随巡检相位漂移最多 30 分钟。
        这一列同时被 `phase_execute_scan_signal.load_candidates` 用作在窗前筛。
      - 只更新 `status IN ('active','confirmed')` 的行 ⇒ 幂等，可重复执行。
        **confirmed 必须覆盖**（fix_061）：主池的 confirmed 是「延续已被市场跟随」
        的**升格**（仍是观察名单成员），若只收 active，一旦升格就永不失效。
        轧空池写入的 confirmed **同值不同源**（那里是「已判定事件」，有自己的
        `biz.squeeze_track` 状态机）⇒ 靠 `pool` 条件天然排除，不受本处影响。
    """
    with _db() as conn:
        stats: dict[str, int] = {}
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE biz.scan_signal
                   SET status = 'expired',
                       expired_at = signal_ts + make_interval(hours => (%s)::int)
                 WHERE status IN ('active', 'confirmed')
                   AND ((pool = 'main')
                        OR (pool = 'accumulation' AND scenario = 'BRK'))
                   AND signal_ts < NOW() - make_interval(hours => (%s)::int)
                """,
                (SIGNAL_TTL_MAIN_H, SIGNAL_TTL_MAIN_H))
            stats["main_brk"] = cur.rowcount

            cur.execute(
                """
                UPDATE biz.scan_signal
                   SET status = 'expired',
                       expired_at = signal_ts + make_interval(days => (%s)::int)
                 WHERE status IN ('active', 'confirmed')
                   AND pool = 'accumulation' AND scenario = 'ACC'
                   AND signal_ts < NOW() - make_interval(days => (%s)::int)
                """,
                (SIGNAL_TTL_ACC_DAYS, SIGNAL_TTL_ACC_DAYS))
            stats["acc"] = cur.rowcount
        conn.commit()
    return {"signal_ttl_main_h": SIGNAL_TTL_MAIN_H,
            "signal_ttl_acc_days": SIGNAL_TTL_ACC_DAYS, **stats}


# ═══════════════════════════════════════════════════════════════
#  任务 11：延续确认（30 分钟）
# ═══════════════════════════════════════════════════════════════
# 确认窗口（小时）：signal_ts 后多久之内出现「越位」才算延续已被跟随。
#
# 标定依据（2026-09-22 离线回放：90 条前向可结算多头主池信号、1h K 线；
# 入场价固定为 signal_ts 收盘价、离场固定 signal_ts+24h、方向对齐）：
#   W=2h → 越位 n=24 均 +10.95% 胜 83.3%  | 未越位 n=66 均 +2.72% 胜 63.6%
#   W=4h → 越位 n=30 均 +10.00% 胜 83.3%  | 未越位 n=60 均 +2.38% 胜 61.7%
#   W=6h → 越位 n=40 均  +9.04% 胜 85.0%  | 未越位 n=50 均 +1.62% 胜 56.0%
#   W=8h → 越位 n=49 均  +8.56% 胜 81.6%  | 未越位 n=41 均 +0.57% 胜 53.7%
# 取 6h：区分度与 4h 相当而保留率高近一倍（44% vs 33%），保住样本量。
#
# ⚠️ 区分器 ≠ 门槛 —— 实测「等越位再入场」会把期望**做低**：越位位离入场价
# 中位 2.31%、p75 4.01%，以越位根收盘价入场时 24h 期望 +1.36% < 基线 +1.56%
# （这与催化层 d3 的教训同源：等价格确认 = 追高）。故本任务只**升格状态**，
# 绝不改入场时点 —— 消费侧仍按 signal_ts 价格口径执行。
# ⚠️ 未越位**不提前作废**：W=6h 未越位组 24h 仍 +1.62% 正期望（只有「24h 全程
# 未越位」的 21 条才是 -4.41%），提前 expired 会主动丢掉一半正期望样本。
# ⚠️ 样本仅 90 条 / 3 个交易日 / 单边上涨 regime ⇒ 统计力有限，待积累复校。
BREAKOUT_WINDOW_H = 6
# 追补余量（小时）：巡检 30min 一轮，而容器重启周期实测约 15min ⇒ 确认窗口
# 边缘错过一次就永久丢失（K 线已落库、可追补）。故扫描回溯放宽到
# BREAKOUT_WINDOW_H + BREAKOUT_CATCHUP_H；**越位判据仍严格限定 6h 窗口内**的
# K 线（见 SQL 的 k.open_time <= signal_ts + 6h）。
BREAKOUT_CATCHUP_H = 2


def task_confirm_signals() -> dict:
    """延续确认巡检：把「突破位已被越过」的 active 主池信号升格为 confirmed（每 30 分钟）。

    落地设计文档 §6.3 的 `active → confirmed（突破触发价）` 一段（§12.1-4 原先
    记的是「卡在语义分歧」）。**语义澄清（v0.6）**：
      - `trigger_price` 保持「入场位 = 触发根收盘价」不变（执行层与渲染层都在消费）；
      - 「待突破价位」**独立成列** `breakout_px`（迁移 fix_061）= 触发根方向侧极值；
      - `confirmed` = 该位已被市场跟随，属**质量升格**而非入场门槛（依据见上方常量注释）。

    判据：`signal_ts` 后 `BREAKOUT_WINDOW_H` 小时内，存在一根**已收盘**的 1h K 线，
    其收盘价越过 `breakout_px`（up→高于 / down→低于）。

    三个实现选择：
      - **只用已收盘条**（`open_time + 1h <= NOW()`）：未收盘条的 close 是滚动现价，
        同一根在不同时刻判定结果不同、不可复现（工单 P1-4 的教训）。
      - 只处理 `status='active'` ⇒ 幂等可重复执行；`expired` 不被复活。
      - `breakout_px IS NULL`（存量行 / 生产者无 K 线）跳过 —— 不猜、不兜底。

    注：轧空池的 `confirmed` 与本列同值但**不同源**（它记「已判定事件」，有独立的
    `biz.squeeze_track` 状态机），本任务按 `pool='main'` 严格限定，不会互相污染。
    """
    with _db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE biz.scan_signal s
                   SET status = 'confirmed'
                 WHERE s.pool = 'main'
                   AND s.status = 'active'
                   AND s.breakout_px IS NOT NULL
                   AND s.signal_ts > NOW() - make_interval(hours => (%s)::int)
                   AND EXISTS (
                       SELECT 1 FROM biz.asset_klines k
                        WHERE k.symbol = s.symbol
                          AND k.interval = '1h'
                          AND k.open_time > s.signal_ts
                          AND k.open_time <= s.signal_ts
                              + make_interval(hours => (%s)::int)
                          AND k.open_time + INTERVAL '1 hour' <= NOW()
                          AND ((s.p_dir = 'up'   AND k.close_px > s.breakout_px)
                            OR (s.p_dir = 'down' AND k.close_px < s.breakout_px))
                   )
                """,
                (BREAKOUT_WINDOW_H + BREAKOUT_CATCHUP_H, BREAKOUT_WINDOW_H))
            confirmed = cur.rowcount
        conn.commit()
    return {"breakout_window_h": BREAKOUT_WINDOW_H, "confirmed": confirmed}


# ═══════════════════════════════════════════════════════════════
#  守护进程调度框架
# ═══════════════════════════════════════════════════════════════

SCAN_SINGLETON_LOCK_KEY = 0x5CA9DAE1   # scan_daemon 单实例 advisory lock（固定 key）
_SINGLETON_CONN = None                 # 持有该锁的连接，进程存活期间不归还连接池


def _try_advisory_lock(conn) -> bool:
    """申请会话级单实例锁，返回是否拿到。

    必须提交：会话级 advisory lock 本身不需要事务，但 psycopg3 默认
    autocommit=False，不提交会让这条常驻连接以「idle in transaction」
    状态挂住整个进程生命周期，长期阻挡 autovacuum 回收死元组
    （对一个高频写库的常驻连接是真实副作用，审计 P2-N5）。
    """
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (SCAN_SINGLETON_LOCK_KEY,))
        got = bool(cur.fetchone()[0])
    conn.commit()
    return got


def _heartbeat_stalled() -> bool:
    """全局心跳是否已停止推进（僵尸实例判定用）。查询异常时保守返回 False。"""
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(last_run_at) FROM biz.scan_heartbeat")
                mx = cur.fetchone()[0]
        if mx is None:
            return False
        age_min = (datetime.now(timezone.utc) - mx).total_seconds() / 60
        return age_min > SINGLETON_ZOMBIE_GRACE_MIN
    except Exception as e:  # noqa: BLE001
        print(f"[scan_daemon] 僵尸实例判定跳过（{e}）", file=sys.stderr)
        return False


def _evict_zombie_lock_holder(conn) -> int | None:
    """锁被占用且心跳已停滞 → 判持有者为僵尸实例并终止其连接，返回被终止的 pid。

    半死实例（平台关掉了它的 stdout、线程卡死等）会一直占着单实例锁，让新实例
    永远起不来 —— 2026-09-18 63h、2026-09-21 48min 两次停摆都由这条链路放大
    （审计 P0-A）。终止的对象是**空闲的会话连接**，不涉及任何数据写操作；僵尸
    进程下次写库会自行发现连接断开，新实例随即接管。

    ⚠️ 必须限定当前库（审计复验 P1-2）：pg_locks 是**集群级视图**，不是当前库
    视图。不加 database 条件时，同集群其它库若有进程持有同一 key，会被跨库误杀。
    """
    key = SCAN_SINGLETON_LOCK_KEY
    hi, lo = (key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pid FROM pg_locks WHERE locktype='advisory' AND objsubid=1 "
            "AND classid::bigint = %s AND objid::bigint = %s "
            "AND database = (SELECT oid FROM pg_database "
            "                WHERE datname = current_database()) "
            "AND pid <> pg_backend_pid()",
            (hi, lo))
        row = cur.fetchone()
        if not row:
            return None
        pid = row[0]
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        conn.commit()
    return pid


def _acquire_singleton_lock(db_pool) -> bool:
    """申请单实例锁（审计 P0-3），成功则独占该连接直到进程退出。

    锁必须在**独立且常驻**的连接上持有：连接池连接被回收/重置时会话级锁随之释放。
    申请本身异常时**放行**（fail-open）——宁可冒双实例风险，也不能让守护进程起不来，
    因为「守护进程完全没运行」正是 2026-09-18 那次 63h 静默停摆的根因。

    锁被占用时若心跳已停滞（>SINGLETON_ZOMBIE_GRACE_MIN 分钟无推进），说明持有者
    是僵尸实例（进程活着、业务已死），先驱逐再重试 —— 否则新实例永远起不来，
    形成无限停摆（审计 P0-A）。

    取锁失败不立即放弃，而是按 LOCK_ACQUIRE_RETRIES 重试（审计复验 P1-3）：
    os._exit(1) 后 supervisord 会在旧实例锁连接尚未完全释放时就拉起新实例，
    若因此返回 1 且耗时 < startsecs，会被计为「启动失败」并可能耗尽 startretries
    进入 FATAL（autorestart 对 FATAL 无效，需人工 restart）。
    """
    global _SINGLETON_CONN
    # 记录进入时刻：退出前需保证总耗时 > STARTUP_MIN_SEC（见常量注释）
    _t0 = time.monotonic()
    try:
        conn = db_pool.getconn()
        got = False
        for attempt in range(1, LOCK_ACQUIRE_RETRIES + 1):
            if _try_advisory_lock(conn):
                got = True
                break
            # 锁被占用：若持有者心跳已停滞，判为僵尸实例并驱逐，再立刻重试一次
            if _heartbeat_stalled():
                pid = _evict_zombie_lock_holder(conn)
                if pid:
                    print(f"[scan_daemon] 单实例锁持有者(pid={pid})心跳已停滞超过 "
                          f"{SINGLETON_ZOMBIE_GRACE_MIN} 分钟，判定为僵尸实例并终止其连接，重试取锁")
                    if _try_advisory_lock(conn):
                        got = True
                        break
            if attempt < LOCK_ACQUIRE_RETRIES:
                print(f"[scan_daemon] 单实例锁被占用，{LOCK_ACQUIRE_RETRY_WAIT_SEC:.0f}s 后重试"
                      f"（{attempt}/{LOCK_ACQUIRE_RETRIES}）", file=sys.stderr)
                time.sleep(LOCK_ACQUIRE_RETRY_WAIT_SEC)
        if not got:
            db_pool.putconn(conn)
            # 审计复验 FIX-061：退出耗时必须越过 startsecs，否则 supervisord 记
            # 「Exited too quickly」→ 消耗 startretries（3 次）→ FATAL 且不再拉起。
            # 该 sleep 只在【取锁失败】分支执行，正常启动路径零影响。
            _elapsed = time.monotonic() - _t0
            if _elapsed < STARTUP_MIN_SEC:
                print(f"[scan_daemon] 单实例锁取锁失败，为使 supervisord 计为"
                      f"『已启动后正常退出』而非『启动失败』，等待 "
                      f"{STARTUP_MIN_SEC - _elapsed:.1f}s 后退出（审计 FIX-061）",
                      file=sys.stderr)
                time.sleep(STARTUP_MIN_SEC - _elapsed)
            return False
        _SINGLETON_CONN = conn
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[scan_daemon] 单实例锁申请异常（按放行处理）: {e}", file=sys.stderr)
        return True


def _write_heartbeat(name: str, ok: bool, err: str | None = None) -> bool:
    """写任务心跳（每轮都写，与是否产出信号无关）。

    biz.scan_heartbeat 让停摆检测能区分「采集正常但扫描线程卡死」——
    只看数据 MAX(ts) 无法发现这一类故障（2026-09-21 审计 P0-2）。
    心跳写失败只告警，不影响任务本身。

    返回是否写入成功：调用方据此判定「进程自身已不可用」并决定是否自杀重启
    （审计复验 P1-1 —— 只有连心跳都写不进去才说明是进程级故障）。
    """
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO biz.scan_heartbeat "
                    "(task, last_run_at, last_ok_at, last_error, round_count, updated_at) "
                    "VALUES (%s, NOW(), CASE WHEN %s THEN NOW() ELSE NULL END, %s, 1, NOW()) "
                    "ON CONFLICT (task) DO UPDATE SET "
                    "last_run_at=NOW(), "
                    "last_ok_at=CASE WHEN %s THEN NOW() "
                    "                ELSE biz.scan_heartbeat.last_ok_at END, "
                    "last_error=%s, round_count=biz.scan_heartbeat.round_count+1, updated_at=NOW()",
                    (name, ok, err, ok, err))
            conn.commit()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[scan_daemon][{name}] 心跳写入失败: {e}", file=sys.stderr)
        return False


def _run_task_loop(name: str, interval_sec: int, func, offset_sec: int = 0,
                   func_kwargs: dict | None = None):
    """单个任务的常驻循环。
    
    - 首次等待 offset_sec 秒（错峰）
    - 每 interval_sec 执行一次
    - SkipIfRunning：上一轮未结束则跳过
    - 单轮异常不影响下一轮
    - 每轮写一次心跳（供停摆检测使用）
    """
    func_kwargs = func_kwargs or {}
    global _LAST_ANY_ROUND_TS
    time.sleep(offset_sec)  # 初始错峰

    running = False
    round_count = 0
    fail_streak = 0
    while True:
        round_count += 1
        start_ts = time.time()

        # 每轮重新加固日志流（幂等、零成本）：被本进程 exec/import 的第三方模块
        # 可能把 `sys.stdout` 换成**非代理**对象（如 `phase_watchlist_monitor.py`
        # 原来的 `sys.stdout = io.TextIOWrapper(sys.stdout.buffer, ...)`），一旦换掉，
        # `_harden_streams` 的保护就被静默摘除，此后底层流一断，下面这条 print 抛
        # `ValueError` 而它在 try 之外 ⇒ **整个任务线程静默死亡、心跳不再更新**，
        # 而主线程仍在 sleep ⇒ 进程活着持锁、supervisord 永不重启（2026-09-21 停摆 14h+）。
        _harden_streams()

        if running:
            print(f"[scan_daemon][{name}] 跳过第 {round_count} 轮（上一轮仍在运行）")
            time.sleep(interval_sec)
            continue

        # 日志放在 try 之外、func() 之前（审计 P0-A 修复）：原实现把这条 print
        # 放在 try 内，stdout 失效时「打印失败」被 except 吞成「单轮失败」，
        # func() 从未执行。_harden_streams() 已让 print 不再抛异常，此处再加一层。
        print(f"[scan_daemon][{name}] 第 {round_count} 轮开始")

        running = True
        ok = False
        err: str | None = None
        hb_ok = True
        try:
            result = func(**func_kwargs)
            elapsed = time.time() - start_ts
            print(f"[scan_daemon][{name}] 第 {round_count} 轮完成，耗时 {elapsed:.1f}s，结果: {result}")
            ok = True
        except Exception as e:
            elapsed = time.time() - start_ts
            err = f"{type(e).__name__}: {e}"[:500]
            print(f"[scan_daemon][{name}] 第 {round_count} 轮异常 ({elapsed:.1f}s): {e}",
                  file=sys.stderr)
            traceback.print_exc()
        finally:
            running = False
            hb_ok = _write_heartbeat(name, ok, err)
            # 供 main() 的「无产出看护」判断进程是否还有产出（成败都算产出：
            # 失败会写 last_error 并触发数据新鲜度告警，不会静默）。
            _LAST_ANY_ROUND_TS = time.monotonic()

        # 连续失败自杀（审计 P1-4），但判据收紧为**进程级故障**（审计复验 P1-1）：
        # 只有「连心跳都写不进 DB」才说明本进程自身已不可用（DB/连接池/日志设施坏），
        # 此时进程级重启才有意义。外部依赖抖动（Binance/CoinGlass 限频、超时、解析
        # 失败）只记 last_error、绝不自杀 —— 本机出口 IP 已被 Binance 判 418，一次
        # API 抖动若升级成进程重启，会连带打断全部 9 个任务、重置所有错峰 offset，
        # 还会打出 OI 采样桶缺口（复验 P2-1），把局部故障放大成全局停产。外部依赖
        # 故障由数据新鲜度 + last_ok_at 告警负责暴露，不需要重启。
        if hb_ok:
            fail_streak = 0
        else:
            fail_streak += 1
        if fail_streak >= MAX_CONSEC_FAILURES:
            print(f"[scan_daemon][{name}] 连续 {fail_streak} 轮连心跳都写不进 DB"
                  f"（最近: {err}），判定进程级故障，主动退出交 supervisord 重启",
                  file=sys.stderr)
            os._exit(1)

        # 计算下一轮等待时间（扣除本轮耗时，保持固定节奏）
        elapsed = time.time() - start_ts
        sleep_time = max(1.0, interval_sec - elapsed)
        time.sleep(sleep_time)


# 任务定义：(name, interval_sec, offset_sec, func, kwargs)
def task_refresh_stable_groups() -> dict:
    """周任务：重跑组内联动回测，刷新稳定联动组名单（扫描归因数据源）。

    内部以子进程跑 workbench/backtest_group_linkage.py（约 2-3 分钟），
    只把两段样本均超基线的组写入 biz.stable_linkage_group。失败不阻断
    守护进程：异常交给 _run_task_loop 记录，下一轮（7 天后）重试。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "refresh_stable_groups", SCRIPT_DIR / "refresh_stable_groups.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # run()（非 run_once）：失败会发运维告警邮件（P0 审计 C3）
    return mod.run()


TASK_DEFS = [
    ("scan_klines",       300,  0,  task_scan_klines,       {"min_vol_usd": 5_000_000}),
    ("scan_oi_cvd",       300,  120, task_scan_oi_cvd,      {"min_vol_usd": 5_000_000}),
    ("scan_liquidation",  300,  240, task_scan_liquidation,  {}),
    ("scan_alert",        300,  180, task_scan_alert,       {}),
    ("scan_main_pool",    900,  60,  task_scan_main_pool,    {}),
    ("scan_accumulation", 1800, 0,  task_scan_accumulation, {}),
    ("scan_squeeze",      300,  420, task_scan_squeeze,     {"min_vol_usd": 5_000_000}),
    ("watchlist_monitor", 1800, 300, task_watchlist_monitor, {}),
    # expire_signals 的 offset 由 900 改 90（工单 P0-1）：offset 是 `_run_task_loop`
    # 启动时的初始错峰 sleep，而容器重启周期实测约 15 分钟（493/593/719/911 秒），
    # offset=900s 与进程存活时长**同量级** ⇒ 常驻模式下首轮几乎永不触发，信号生命
    # 周期「超时退出」实际停摆（`status='active'` 一度积到 845 行），库里 132 行
    # `expired` 全部来自手工 `--run-once`。90s 保证每次重启后都能跑完首轮。
    ("expire_signals",    1800,   90, task_expire_signals,    {}),
    # 延续确认巡检（fix_061）：offset 480 与 expire_signals(90) 拉开，避免两者同轮
    # 抢同一批行（确认写 confirmed、失效写 expired，同一行不该在同一时刻被两处写）。
    # 按 signal_ts 降序语义上「先确认后失效」更自然：确认窗口 6h ≪ TTL 24h，故
    # offset 大小不影响正确性，仅取 480s 做错峰。
    ("confirm_signals",   1800,  480, task_confirm_signals,   {}),
    ("prune_scan_data",   86400, 600, task_prune_scan_data, {}),
    # 稳定联动组周刷新（扫描归因「同稳定组可能联动」数据源，工单：代币联动研究）：
    # 7 天一轮；offset 600 错峰避开告警(180)/主池(60) 发送高峰。
    ("refresh_stable_groups", 604800, 600, task_refresh_stable_groups, {}),
]
# 耦合校验（工单 P0-1）：首轮宽限上限必须大于最大 offset + 首轮余量，否则「本实例
# 尚未跑完首轮」的宽限会把正常的慢启动误报成「线程从未启动」。改 TASK_DEFS 的
# offset 时必须同步复核 FIRST_ROUND_GRACE_MAX_MIN。
assert FIRST_ROUND_GRACE_MAX_MIN > max(t[2] for t in TASK_DEFS) / 60.0 + 5, \
    "FIRST_ROUND_GRACE_MAX_MIN 必须 > 最大 offset + 5 分钟"


def _watchdog_reason(threads: list) -> str | None:
    """主线程「无产出看护」的判据：返回退出原因，正常则返回 None。

    两个判据（对应 2026-09-21 停摆 14h+ 的两种成因）：

    1. **任务线程已退出**：线程是 daemon 线程，异常逃出 `_run_task_loop` 后它
       就永久消失，心跳不再更新，而进程仍在持锁 ⇒ supervisord 不重启。
       本进程里真实发生过：`phase_watchlist_monitor.py` 每轮换掉 `sys.stdout`
       关掉底层流后，各线程在「每轮首行 print」（在 try 之外）抛 ValueError
       逐个死亡。线程名（`scan_<task>`）直接带出来便于定位。
    2. **全进程无产出**：线程都活着但都没跑完一轮（卡在外部 API 的无界等待、
       或卡在锁/DB 上）⇒ 数据零写入、心跳不推进，同样是静默停摆。

    ⚠️ 判据必须只看「有没有产出」，不能看「有没有失败」：失败会写 last_error
    并触发数据新鲜度告警，属可见状态，重启只会放大故障（见 MAX_CONSEC_FAILURES
    与 binance_http.BAN_WAIT_MAX_S 的注释）。
    """
    dead = [t.name for t in threads if not t.is_alive()]
    if dead:
        return (f"任务线程已退出: {', '.join(dead)}"
                f"（心跳不再更新、进程仍在持单实例锁）")
    if _LAST_ANY_ROUND_TS is None:
        # main() 启动时即置位，理论上不会走到；兜底为「不判卡死」。
        return None
    idle_min = (time.monotonic() - _LAST_ANY_ROUND_TS) / 60.0
    if idle_min >= HANG_EXIT_MIN:
        return (f"全进程已 {idle_min:.0f} 分钟无任何任务跑完一轮"
                f"（≥{HANG_EXIT_MIN:.0f} 分钟阈值，最频繁任务周期仅 "
                f"{min(t[1] for t in TASK_DEFS)}s），判定进程无产出")
    return None


def main() -> int:
    # 立即加固 stdout/stderr：容器日志设施断开后任何 print 都会抛
    # ValueError 并（在旧实现里）被吞成「单轮失败」，导致业务函数永不执行
    # （审计 P0-A）。此后所有日志（含 binance_http 的内部日志）写失败即丢弃。
    _harden_streams()

    parser = argparse.ArgumentParser(description="盘面异动扫描守护进程（多任务单进程）")
    parser.add_argument("--run-once", metavar="TASK",
                        help="只跑一次指定任务（调试；需常驻实例已停，同样取单实例锁）")
    parser.add_argument("--only", default="",
                        help="只启动指定任务（逗号分隔，如 klines,oi）")
    parser.add_argument("--min-vol-usd", type=float, default=5_000_000,
                        help="仅采集 24h 成交额 ≥ 该值的合约（默认 500 万 USDT）")
    parser.add_argument("--rate-limit", type=float, default=0.0,
                        help="全局 Binance API 请求最小间隔秒（默认 0=不限速，"
                             "共享 IP 环境建议设 0.2-0.5）")
    args = parser.parse_args()

    # 全局限速配置（转发到 binance_http 公共模块）
    global _MIN_HTTP_GAP
    _MIN_HTTP_GAP = args.rate_limit
    set_min_request_gap(args.rate_limit)

    # 初始化共享资源
    settings, db_pool = _init()
    print(f"[scan_daemon] 初始化完成，DB 池大小={db_pool.max_size}，"
          f"min_vol_usd={args.min_vol_usd:,}，"
          f"rate_limit={args.rate_limit or 'unlimited'}")

    # 更新采集类任务的过滤参数
    for _name, _iv, _off, _func, kwargs in TASK_DEFS:
        if _name in ("scan_klines", "scan_oi_cvd", "scan_squeeze") and "min_vol_usd" in kwargs:
            kwargs["min_vol_usd"] = args.min_vol_usd

    # 过滤任务
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    tasks_to_run = [t for t in TASK_DEFS if not only or t[0] in only]
    if not tasks_to_run:
        print("没有可运行的任务")
        return 1

    # 单实例闸门（审计 P0-3）：旧码实例与新码实例并行会重复采集、
    # 重复告警去重键并存，并抬高 Binance 出口 IP 被封概率。
    # 用会话级 advisory lock 保证同一时刻只有一个本进程在跑，并持有到进程退出。
    if not _acquire_singleton_lock(db_pool):
        print("[scan_daemon] ⚠️ 已有 scan_daemon 实例在运行（advisory lock 被占用），本次退出",
              file=sys.stderr)
        return 1

    # 单跑模式（复验 P2-N4）。原实现把它放在**取锁之前**并直接 `func()`，两个后果：
    #   ① 绕锁 —— 手工 `--run-once` 可与常驻实例并行跑同一任务，对 scan_alert
    #      （发信 + 回写 alerted_at）会造成**重复发信**；
    #   ② 不留痕 —— 不走 `_run_task_loop` 故不写心跳，「部署/采集是否跑过」与
    #      `biz.scan_heartbeat` 脱节（复验即因此拿到过「未部署」的假信号）。
    # 现移到取锁之后，并在成功后补写一条任务心跳。
    if args.run_once:
        for name, _iv, _off, func, kwargs in TASK_DEFS:
            if name == args.run_once:
                start = time.time()
                result = func(**kwargs)
                _write_heartbeat(name, True)
                print(f"[scan_daemon][{name}] 单次运行完成，耗时 {time.time()-start:.1f}s，结果: {result}")
                return 0
        print(f"未知任务: {args.run_once}（可用: {', '.join(t[0] for t in TASK_DEFS)}）")
        return 1

    _SCHEDULED_TASKS.update(t[0] for t in tasks_to_run)

    # 进程启动标记（须在各任务线程启动前写）：停摆检测据此判断「某任务在本实例
    # 里是首轮还没跑完（宽限）」还是「从未启动（真故障）」，否则每次部署后
    # 都会因首轮未完成而误报一次停摆告警（2026-09-21 实测触发）。
    _write_heartbeat(DAEMON_START_TASK, True)

    print(f"[scan_daemon] 启动 {len(tasks_to_run)} 个任务: {', '.join(t[0] for t in tasks_to_run)}")

    # 每个任务一个线程
    threads: list[threading.Thread] = []
    for name, interval, offset, func, kwargs in tasks_to_run:
        t = threading.Thread(
            target=_run_task_loop,
            args=(name, interval, func, offset, kwargs),
            daemon=True,
            name=f"scan_{name}",
        )
        t.start()
        threads.append(t)
        print(f"[scan_daemon] 启动任务 {name}（间隔 {interval}s，错峰 {offset}s）")

    # 主线程：等待 + 进程级「无产出」看护（HANG_EXIT_MIN 常量处有完整背景）。
    # 原实现只 sleep，故「线程全死 / 全卡住而进程活着」这一类故障无人收口：
    # supervisord 只在进程**退出**时重启，进程活着 ⇒ 永不重启 ⇒ 无限期停摆。
    global _LAST_ANY_ROUND_TS
    _LAST_ANY_ROUND_TS = time.monotonic()
    try:
        while True:
            time.sleep(WATCHDOG_TICK_SEC)
            reason = _watchdog_reason(threads)
            if reason:
                print(f"[scan_daemon] ⚠️ {reason}，主动退出交 supervisord 重启",
                      file=sys.stderr)
                os._exit(1)
    except KeyboardInterrupt:
        print("\n[scan_daemon] 收到退出信号，正在停止...")
        return 0


if __name__ == "__main__":
    sys.exit(main())
