"""按品种 4h ATR 定保本触发线（2026-12-24）。

固定 +2.5% 是按 ETH 的 4h ATR≈2.48% 定的；同时间 ZEC ATR 6.3%、NVDA 2.0%。
固定线对高波动太早（噪声打掉）、对低波动太晚（等不到）。改为
trigger = mult × ATR%，夹在 [min,max]，失败回退固定 CT_BREAKEVEN_TRIGGER_PCT。

锁住：
  A. compute_atr_pct 与手工计算一致，数据不足返回 None（不编造）
  B. trigger_pct 夹取 min/max
  C. mult<=0 用固定值；ATR 取不到回退固定值（绝不变 0=关闭保本）
  D. market_price 关闭（离线）时 get_atr_pct 返回 None
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import atr  # noqa: E402
from config import Config  # noqa: E402


def _klines(hilo_pairs):
    """构造币安格式 K 线：[openTime, open, high, low, close]。"""
    out = []
    for i, (h, l) in enumerate(hilo_pairs):
        out.append([i, str(l), str(h), str(l), str((h + l) / 2)])
    return out


def test_compute_atr_pct_simple():
    # 15 根 → 14 个 TR，每个 10；最后收盘价 100 → ATR% = 10/100 = 0.10
    ks = _klines([(105, 95)] * 15)
    # 手工：首根 close 是 100，TR = max(10, |105-100|, |95-100|) = 10
    pct = atr.compute_atr_pct(ks, 14)
    assert pct is not None
    assert abs(pct - 0.10) < 1e-6


def test_compute_atr_pct_insufficient_data():
    assert atr.compute_atr_pct([], 14) is None
    assert atr.compute_atr_pct(_klines([(105, 95)] * 5), 14) is None


def test_compute_atr_pct_bad_data():
    assert atr.compute_atr_pct([[1, "x", "y", "z", "w"]], 1) is None


def test_trigger_pct_clamped_bounds(monkeypatch):
    cfg = Config(breakeven_trigger_pct=0.025, breakeven_atr_mult=1.0,
                 breakeven_trigger_min=0.01, breakeven_trigger_max=0.05)
    # ATR 太小 → 夹到 min
    monkeypatch.setattr(atr, "get_atr_pct", lambda s: 0.005)
    assert abs(atr.trigger_pct("X", cfg) - 0.01) < 1e-9
    # ATR 太大 → 夹到 max
    monkeypatch.setattr(atr, "get_atr_pct", lambda s: 0.30)
    assert abs(atr.trigger_pct("X", cfg) - 0.05) < 1e-9
    # 中间 → mult × ATR
    monkeypatch.setattr(atr, "get_atr_pct", lambda s: 0.03)
    assert abs(atr.trigger_pct("X", cfg) - 0.03) < 1e-9


def test_trigger_falls_back_to_fixed_when_atr_missing(monkeypatch):
    cfg = Config(breakeven_trigger_pct=0.025, breakeven_atr_mult=1.0)
    monkeypatch.setattr(atr, "get_atr_pct", lambda s: None)
    assert abs(atr.effective_trigger_pct("X", cfg) - 0.025) < 1e-9


def test_trigger_fixed_when_mult_zero(monkeypatch):
    cfg = Config(breakeven_trigger_pct=0.025, breakeven_atr_mult=0.0)
    monkeypatch.setattr(atr, "get_atr_pct", lambda s: 0.99)
    assert abs(atr.effective_trigger_pct("X", cfg) - 0.025) < 1e-9


def test_trigger_zero_stays_disabled():
    cfg = Config(breakeven_trigger_pct=0.0, breakeven_atr_mult=1.0)
    assert atr.effective_trigger_pct("X", cfg) == 0.0


def test_offline_returns_none(monkeypatch):
    import market_price
    monkeypatch.setattr(market_price, "enabled", lambda: False)
    atr.clear_cache()
    assert atr.get_atr_pct("BTCUSDT") is None


def test_cache_avoids_refetch(monkeypatch):
    monkeypatch.setattr(atr, "fetch_calls", 0, raising=False)
    calls = {"n": 0}
    monkeypatch.setattr(atr, "_fetch_atr_pct", lambda s: (calls.__setitem__("n", calls["n"] + 1) or 0.03))
    import market_price
    monkeypatch.setattr(market_price, "enabled", lambda: True)
    atr.clear_cache()
    assert atr.get_atr_pct("BTCUSDT") == 0.03
    assert atr.get_atr_pct("BTCUSDT") == 0.03
    assert calls["n"] == 1


def test_loaded_config_enables_atr_mult():
    """dataclass 默认 0 仅用于单测隔离；部署默认（Config.load）为 1.0。"""
    cfg = Config.load()
    assert cfg.breakeven_atr_mult == 1.0
    assert cfg.breakeven_trigger_min == 0.01
    assert cfg.breakeven_trigger_max == 0.08
    assert cfg.breakeven_trigger_pct == 0.025
    assert cfg.breakeven_buffer_pct == 0.002
