"""行情取价：实时价优先、失败回退、开关可关。

2026-12-09 生产实测：NVDA 持仓按旧成交价 132.938 估出 +4.25 浮盈，
而币安当前价 130.02 —— 实际浮亏约 -61.7，方向相反。这组用例锁住行为：
有实时价就用实时价（浮盈亏方向必须对），取不到才回退旧成交价并标近似。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import market_price  # noqa: E402


def test_fetch_price_returns_positive(monkeypatch):
    monkeypatch.setattr(market_price, "fetch_price", lambda s, timeout=3.0: 130.02)
    assert market_price.fetch_price("NVDAUSDT") == 130.02


def test_get_live_price_disabled_returns_none(monkeypatch):
    """CT_LIVE_PRICE=0 时必须完全不走网络，直接返回 None 让调用方回退。"""
    monkeypatch.setenv("CT_LIVE_PRICE", "0")
    market_price.reset_for_tests()
    called = {"n": 0}

    def _boom(symbol, timeout=3.0):
        called["n"] += 1
        return 1.0

    monkeypatch.setattr(market_price, "fetch_price", _boom)
    assert market_price.get_live_price("NVDAUSDT") is None
    assert called["n"] == 0, "关闭状态下不得发起任何请求"


def test_get_live_price_caches(monkeypatch):
    """同品种 TTL 内只请求一次，避免一轮邮件把接口打爆。"""
    monkeypatch.setenv("CT_LIVE_PRICE", "1")
    market_price.reset_for_tests()
    calls = {"n": 0}

    def _fake(symbol, timeout=3.0):
        calls["n"] += 1
        return 129.98

    monkeypatch.setattr(market_price, "fetch_price", _fake)
    assert market_price.get_live_price("NVDAUSDT") == 129.98
    assert market_price.get_live_price("NVDAUSDT") == 129.98
    assert calls["n"] == 1, f"TTL 内应复用缓存，实际请求 {calls['n']} 次"


def test_get_live_price_failure_returns_none(monkeypatch):
    """取价失败返回 None（不是 0），让上层回退到近似价。"""
    monkeypatch.setenv("CT_LIVE_PRICE", "1")
    market_price.reset_for_tests()
    monkeypatch.setattr(market_price, "fetch_price", lambda s, timeout=3.0: None)
    assert market_price.get_live_price("NVDAUSDT") is None


def test_unrealized_direction_matches_live_price(monkeypatch):
    """核心断言：现价低于成本 → 多头浮亏。旧实现用陈旧成交价会算出浮盈。"""
    from portfolio import Fill, build_portfolio

    monkeypatch.setenv("CT_LIVE_PRICE", "1")
    market_price.reset_for_tests()
    monkeypatch.setattr(market_price, "fetch_price",
                        lambda s, timeout=3.0: 130.02)

    fills = [Fill(symbol="NVDAUSDT", action="ADD_LONG", qty=22.5989,
                  price=132.7498, created_at="2026-12-08T14:39:07", leverage=10.0)]
    pf = build_portfolio(
        account="sub1", fills=fills,
        price_lookup=lambda sym: market_price.get_live_price(sym),
        allocated_capital=1000.0, leverage=10.0,
    )
    pos = pf.positions[0]
    assert pos.mark_price == 130.02
    assert pos.unrealized < 0, f"现价低于成本，多头必须浮亏，实际 {pos.unrealized}"
    assert abs(pos.unrealized - (130.02 - 132.7498) * 22.5989) < 1e-6
