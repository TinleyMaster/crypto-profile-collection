"""止损判价必须用实时行情，不能拿交易员的陈旧成交价。

2026-12-09 实测漏洞（比显示错更严重）：
  NVDA 多头成本 132.7498，交易员已 11.13 小时未交易。
  `_stop_loss_price` 在 paper 模式下取「该品种最新一笔成交价」= 132.9380，
  相对成本仅 +0.14%，距 5% 止损线还有 4.86%；
  而真实行情 129.96 = -2.10%，实际只差 2.90%。

后果：只要交易员不再交易，这个价就永久冻结 —— 价格跌到 110 止损也不会触发。
`last_stop_loss_at` 显示「从未触发」，与该漏洞吻合。

这组用例锁住：paper 模式判价必须优先用公开行情实时价，
只有实时价取不到才回退成交价。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import market_price  # noqa: E402
from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402

STALE_PX = 132.9380   # 交易员 11h 前的成交价（错把现价冻在这）
LIVE_PX = 129.96      # 当时真实行情价


def _daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("CT_LIVE_PRICE", "1")
    market_price.reset_for_tests()
    d = CopyTradeDaemon(Config(mode="paper"), log=lambda m: None, base_dir=tmp_path)
    return d


def _stale_rows(symbol="NVDAUSDT"):
    """模拟交易员 11 小时前的那笔成交（orderTime 很旧）。"""
    return [{"symbol": symbol, "orderTime": 1796740655917, "price": STALE_PX}]


def test_paper_stop_loss_uses_live_price(tmp_path, monkeypatch):
    """paper 模式：有实时价就必须用它判价，而不是旧成交价。"""
    d = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(market_price, "fetch_price",
                        lambda s, timeout=3.0: LIVE_PX)

    px = d._stop_loss_price("sub1", "NVDAUSDT", _stale_rows())
    assert px == pytest.approx(LIVE_PX), (
        f"止损判价必须用实时价 {LIVE_PX}，实际 {px}（用了陈旧成交价 {STALE_PX}？）"
    )


def test_paper_falls_back_to_fill_price_when_live_unavailable(tmp_path, monkeypatch):
    """实时价取不到：回退旧成交价总好过不判价（保留原行为）。"""
    d = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(market_price, "fetch_price", lambda s, timeout=3.0: None)

    px = d._stop_loss_price("sub1", "NVDAUSDT", _stale_rows())
    assert px == pytest.approx(STALE_PX)


def test_live_price_direction_changes_stop_distance(tmp_path, monkeypatch):
    """核心断言：用错价源会把「该止损」判成「远远没到」。"""
    from stoploss import Position, StopLossGuard

    d = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(market_price, "fetch_price",
                        lambda s, timeout=3.0: LIVE_PX)

    entry = 132.7498
    threshold = 0.05
    guard = StopLossGuard(threshold, log=lambda m: None)

    # 用实时价：-2.10%，未达 5%，不触发 —— 正确
    live_events = guard.scan(
        [Position("NVDAUSDT", "LONG", 22.5989, entry)],
        lambda sym: d._stop_loss_price("sub1", sym, _stale_rows()),
    )
    assert live_events == [], "实时价 -2.1% 未达 5%，不应触发"

    # 演示旧行为：若用陈旧成交价判断，计算结果会是 +0.14%（离止损更远）
    from stoploss import pnl_pct
    stale_pct = pnl_pct(entry, STALE_PX, "LONG")
    live_pct = pnl_pct(entry, LIVE_PX, "LONG")
    assert stale_pct > 0, f"陈旧价口径应算成浮盈，实际 {stale_pct}"
    assert live_pct < 0, f"实时价口径应算成浮亏，实际 {live_pct}"
    assert abs(live_pct) > abs(stale_pct), (
        f"实时价距离止损线（{abs(live_pct):.4%}）应比陈旧价（{abs(stale_pct):.4%}）更近"
    )


def test_paper_stop_loss_triggers_at_threshold(tmp_path, monkeypatch):
    """跌到 -5% 必须真的触发，证明改价源后止损仍然有效。"""
    from stoploss import Position, StopLossGuard

    d = _daemon(tmp_path, monkeypatch)
    entry = 132.7498
    crash_px = entry * 0.94  # -6%
    monkeypatch.setattr(market_price, "fetch_price",
                        lambda s, timeout=3.0: crash_px)

    guard = StopLossGuard(0.05, log=lambda m: None)
    events = guard.scan(
        [Position("NVDAUSDT", "LONG", 22.5989, entry)],
        lambda sym: d._stop_loss_price("sub1", sym, _stale_rows()),
    )
    assert len(events) == 1, f"-6% 应触发止损，实际 {events}"
    assert events[0].side == "LONG"
    assert events[0].current_price == pytest.approx(crash_px)
