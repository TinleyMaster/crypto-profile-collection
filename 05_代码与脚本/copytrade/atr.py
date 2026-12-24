"""按品种近期波动定保本损触发线（2026-12-24）。

为什么：固定的 +2.5% 是按 ETH 的 4h ATR(14)≈2.48% 定的。同一时间
ZECUSDT 的 ATR 是 6.3%、NVDA 是 2.0%——固定线对高波动品种太早（噪声就打掉），
对低波动品种太晚（等不到触发）。改为 trigger = multiplier × ATR%(4h)，按品种自适应。

取数走币安公开 klines（与 market_price 同源、免鉴权），只读、缓存 30 分钟。
任何失败返回 None，由调用方回退到固定的 CT_BREAKEVEN_TRIGGER_PCT——
绝不让取数失败变成「没有保本损」或「乱算一个线」。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

import market_price

_URL = "https://fapi.binance.com/fapi/v1/klines?symbol={}&interval=4h&limit=100"
CACHE_TTL = 1800.0   # ATR 变化慢，30 分钟足够
TIMEOUT = 4.0
UA = market_price.UA

_lock = threading.Lock()
_cache: dict[str, tuple[float | None, float]] = {}  # symbol -> (atr_pct|None, ts)


def compute_atr_pct(klines: list, period: int = 14) -> float | None:
    """从 4h K 线算 ATR(period) 占现价的比例（0.025 = 2.5%）。

    klines 为币安格式 [openTime, open, high, low, close, ...]；
    数据不足 period+1 根返回 None（不编造数值）。
    """
    if not klines or len(klines) < period + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(klines)):
        try:
            h = float(klines[i][2])
            l = float(klines[i][3])
            pc = float(klines[i - 1][4])
        except (IndexError, TypeError, ValueError):
            return None
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return None
    atr = sum(trs[-period:]) / period
    try:
        last = float(klines[-1][4])
    except (IndexError, TypeError, ValueError):
        return None
    if last <= 0 or atr <= 0:
        return None
    return atr / last


def _fetch_atr_pct(symbol: str, timeout: float = TIMEOUT) -> float | None:
    try:
        req = urllib.request.Request(_URL.format(symbol), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        return compute_atr_pct(data)
    except Exception:  # noqa: BLE001 网络/解析失败一律 None，调用方回退
        return None


def get_atr_pct(symbol: str, ttl: float = CACHE_TTL) -> float | None:
    """带 TTL 缓存的 ATR%；CT_LIVE_PRICE=0（离线/单测）时直接 None。"""
    if not symbol or not market_price.enabled():
        return None
    now = time.monotonic()
    with _lock:
        hit = _cache.get(symbol)
        if hit is not None and now - hit[1] < ttl:
            return hit[0]
    pct = _fetch_atr_pct(symbol)
    # 失败也缓存：daemon 每 15s 调一次，取不到时不要每轮都打外网
    with _lock:
        _cache[symbol] = (pct, now)
    return pct


def trigger_pct(symbol: str, cfg) -> float:
    """该品种的保本触发线：multiplier × ATR%，夹在 [min, max] 内。

    multiplier<=0 → 用固定 CT_BREAKEVEN_TRIGGER_PCT（旧行为）；
    ATR 取不到 → 同样回退固定值。
    """
    fixed = float(getattr(cfg, "breakeven_trigger_pct", 0) or 0)
    mult = float(getattr(cfg, "breakeven_atr_mult", 0) or 0)
    if mult <= 0:
        return fixed
    atr = get_atr_pct(symbol)
    if atr is None or atr <= 0:
        return fixed
    lo = float(getattr(cfg, "breakeven_trigger_min", 0.01) or 0.01)
    hi = float(getattr(cfg, "breakeven_trigger_max", 0.08) or 0.08)
    return max(lo, min(hi, mult * atr))


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def effective_trigger_pct(symbol: str, cfg) -> float:
    """保本触发线（0 = 关闭）。mult>0 用 ATR 自适应；否则固定值；取不到 ATR 回退固定值。"""
    fixed = float(getattr(cfg, "breakeven_trigger_pct", 0) or 0)
    mult = float(getattr(cfg, "breakeven_atr_mult", 0) or 0)
    if mult <= 0:
        return fixed
    trig = trigger_pct(symbol, cfg)
    return max(0.0, trig)
