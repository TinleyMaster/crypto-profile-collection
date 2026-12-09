"""公开行情取价：持仓浮盈必须按当前价算，不能拿陈旧成交价冒充现价。

背景（2026-12-09 实测）：NVDAUSDT 持仓按最近一笔成交价 132.938 估出
+4.25 USDT 浮盈，而币安当前价 130.02 —— 实际是浮亏约 -61.7，方向都反了。
paper 模式本来没有行情源，只能拿成交价近似；但 U 本位合约的公开 ticker
不需要鉴权、容器内直连可达，没有理由继续用旧价当现价。

只读：只取价，不下单、不碰交易状态。任何失败都返回 None，
由调用方回退到「近似价」并明确标注，绝不用 0 或旧价冒充实时价。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request

# 一轮邮件可能对同一品种问很多次，缓存避免打爆接口；30s 足够新鲜。
DEFAULT_TTL = 30.0
TIMEOUT = 3.0
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# U 本位优先（跟单品种都在这边），现货兜底
_BASES = (
    "https://fapi.binance.com/fapi/v1/ticker/price?symbol=",
    "https://api.binance.com/api/v3/ticker/price?symbol=",
)

_lock = threading.Lock()
_cache: dict[str, tuple[float, float]] = {}  # symbol -> (price, monotonic_ts)
_enabled: bool | None = None


def enabled() -> bool:
    """CT_LIVE_PRICE=0 可整体关闭，回退到旧的「成交价近似」行为。"""
    global _enabled
    if _enabled is None:
        raw = os.environ.get("CT_LIVE_PRICE", "1").strip().lower()
        _enabled = raw not in {"0", "false", "no", "off"}
    return _enabled


def fetch_price(symbol: str, timeout: float = TIMEOUT) -> float | None:
    """单次取价，不做缓存。失败返回 None，绝不抛异常。"""
    for base in _BASES:
        try:
            req = urllib.request.Request(base + symbol, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
            px = float(data.get("price") or 0)
            if px > 0:
                return px
        except Exception:  # noqa: BLE001 网络/解析失败都回退下一个接口
            continue
    return None


def get_live_price(symbol: str, ttl: float = DEFAULT_TTL) -> float | None:
    """带 TTL 缓存的实时价。取不到返回 None，调用方负责回退。"""
    if not enabled() or not symbol:
        return None
    now = time.monotonic()
    with _lock:
        hit = _cache.get(symbol)
        if hit is not None and now - hit[1] < ttl:
            return hit[0]
    px = fetch_price(symbol)
    if px is None:
        return None
    with _lock:
        _cache[symbol] = (px, now)
    return px


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def reset_for_tests() -> None:
    """测试改环境变量后需要重新读开关。"""
    global _enabled
    with _lock:
        _cache.clear()
        _enabled = None
