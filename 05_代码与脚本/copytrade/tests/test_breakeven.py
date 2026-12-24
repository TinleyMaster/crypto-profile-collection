"""保本损回归测试（2026-12-24）。

用户要求：仓位盈利时把止损移到保本。参数由 ETH 4h ATR 推得：
  - 价格 +2.5% 触发（≈1 倍 ATR，5x 下约保证金 +12.5%）
  - 保本止损挂在成本 ±0.2%（覆盖双边 taker 手续费 ~0.1%）

锁住：
  A. 触发价/保本价方向正确（多上、空下），未触发时与原止损完全一致
  B. arm 状态持久化：达到过触发线后价格回落仍保持 armed（只升不降）
  C. 加仓改变成本 → 旧 arm 作废（否则新成本下的保本价是错的）
  D. 已 arm 时，交易所保护单与进程内止损都按保本价
  E. trigger=0 关闭 → 行为与旧版一致
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import breakeven  # noqa: E402
from config import Config  # noqa: E402
from executor import LiveExecutor  # noqa: E402
from stoploss import Position, StopLossGuard  # noqa: E402
from store import Store  # noqa: E402


# ─────────────────── A 纯计算 ───────────────────

def test_trigger_level_directions():
    assert abs(breakeven.trigger_level(100.0, "LONG", 0.025) - 102.5) < 1e-9
    assert abs(breakeven.trigger_level(100.0, "SHORT", 0.025) - 97.5) < 1e-9


def test_stop_level_directions():
    assert breakeven.stop_level(100.0, "LONG", 0.002) == 100.2
    assert breakeven.stop_level(100.0, "SHORT", 0.002) == 99.8


def test_unarmed_stop_equals_original():
    assert breakeven.effective_stop(100.0, "LONG", 0.05, False, 0.002) == 95.0
    assert breakeven.effective_stop(100.0, "SHORT", 0.05, False, 0.002) == 105.0


def test_armed_stop_is_breakeven_and_never_worse():
    assert breakeven.effective_stop(100.0, "LONG", 0.05, True, 0.002) == 100.2
    assert breakeven.effective_stop(100.0, "SHORT", 0.05, True, 0.002) == 99.8
    # 原止损比保本价更靠近现价时不得放宽（例如 stop_pct 极小）
    assert breakeven.effective_stop(100.0, "LONG", 0.0001, True, 0.002) == 100.2


# ─────────────────── B arm 状态 ───────────────────

def _store():
    return Store(base_dir=Path(tempfile.mkdtemp()))


def test_arm_at_trigger_then_persists_after_pullback():
    st = _store()
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 1530.0, 0.025) is False
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 1538.0, 0.025) is True
    # 价格回落不再解除
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 1505.0, 0.025) is True
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1500.0) is True


def test_short_arms_on_fall():
    st = _store()
    assert breakeven.update(st, "sub1", "BTCUSDT", "SHORT", 100.0, 98.0, 0.025) is False
    assert breakeven.update(st, "sub1", "BTCUSDT", "SHORT", 100.0, 97.4, 0.025) is True


def test_cost_change_voids_arm():
    st = _store()
    breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 1540.0, 0.025)
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1500.0) is True
    # 加仓后成本抬到 1510：旧 arm 作废；1540 未达新触发线 1510×1.025=1547.75
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1510.0, 1540.0, 0.025) is False
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1500.0) is False
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1510.0) is False
    # 价格继续涨到新触发线之上 → 按新成本重新 arm
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1510.0, 1550.0, 0.025) is True
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1510.0) is True


def test_clear_removes_arm():
    st = _store()
    breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 1540.0, 0.025)
    breakeven.clear(st, "sub1", "ETHUSDT", "LONG")
    assert breakeven.is_armed(st, "sub1", "ETHUSDT", "LONG", 1500.0) is False


def test_trigger_zero_disables():
    st = _store()
    assert breakeven.update(st, "sub1", "ETHUSDT", "LONG", 1500.0, 9999.0, 0.0) is False


# ─────────────────── C 进程内止损按保本价 ───────────────────

def test_stoploss_guard_uses_breakeven_stop():
    g = StopLossGuard(0.05)
    pos = [Position("ETHUSDT", "LONG", 1.0, 1500.0, stop_price=1503.0)]
    assert g.scan(pos, lambda s: 1510.0) == []
    evs = g.scan(pos, lambda s: 1502.0)
    assert len(evs) == 1
    assert "保本" in evs[0].reason


def test_stoploss_guard_without_override_unchanged():
    g = StopLossGuard(0.05)
    pos = [Position("ETHUSDT", "LONG", 1.0, 1500.0)]
    assert g.scan(pos, lambda s: 1430.0) == []
    assert len(g.scan(pos, lambda s: 1420.0)) == 1


# ─────────────────── D 交易所保护单 ───────────────────

class FakeClient:
    def __init__(self, entry=1500.0, price=1500.0):
        self.entry = entry
        self.price = price
        self.placed: list[dict] = []

    def get_position_risk(self, symbol=None):
        return [{"symbol": symbol, "positionSide": "LONG",
                 "positionAmt": "1.0", "entryPrice": str(self.entry)}]

    def get_price(self, symbol):
        return self.price

    def get_position_mode(self):
        return "dual"

    def place_algo_order(self, **kw):
        self.placed.append(kw)
        return {"algoId": 1}

    def cancel_algo_order(self, algo_id=None, client_algo_id=None):
        return {"code": "200", "msg": "success"}


def _exec(client, trigger=0.025, buf=0.002, stop=0.05):
    st = Store(base_dir=Path(tempfile.mkdtemp()))
    cfg = Config(mode="live", stop_loss_pct=stop, breakeven_trigger_pct=trigger,
                 breakeven_buffer_pct=buf)
    return LiveExecutor(cfg, st, logger=lambda m: None, account="sub1", client=client)


def test_protective_stop_moves_to_breakeven_after_trigger():
    c = FakeClient(entry=1500.0, price=1500.0)
    ex = _exec(c)
    # 未触发：原止损 1425
    ex._sync_protective_stop("ETHUSDT", "LONG")
    assert abs(c.placed[-1]["stop_price"] - 1425.0) < 1e-6
    # 价格到 1538（+2.53%）→ 触发 → 止损抬到 1500*1.002
    c.price = 1538.0
    ex._sync_protective_stop("ETHUSDT", "LONG")
    assert abs(c.placed[-1]["stop_price"] - 1503.0) < 1e-6
    # 回落到 1510 仍保持保本价
    c.price = 1510.0
    ex._sync_protective_stop("ETHUSDT", "LONG")
    assert abs(c.placed[-1]["stop_price"] - 1503.0) < 1e-6


def test_protective_stop_disabled_breakeven_keeps_original():
    c = FakeClient(entry=1500.0, price=1600.0)
    ex = _exec(c, trigger=0.0)
    ex._sync_protective_stop("ETHUSDT", "LONG")
    assert abs(c.placed[-1]["stop_price"] - 1425.0) < 1e-6


def test_protective_stop_short_breakeven_above_entry():
    class ShortClient(FakeClient):
        def get_position_risk(self, symbol=None):
            return [{"symbol": symbol, "positionSide": "SHORT",
                     "positionAmt": "-1.0", "entryPrice": str(self.entry)}]

    c = ShortClient(entry=1500.0, price=1500.0)
    ex = _exec(c)
    c.price = 1462.0  # -2.53%
    ex._sync_protective_stop("ETHUSDT", "SHORT")
    assert abs(c.placed[-1]["stop_price"] - 1497.0) < 1e-6
