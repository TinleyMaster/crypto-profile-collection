"""交易所侧保护止损单测（2026-12-08）。

覆盖点全是「写错就会在实盘亏钱」的地方：
  - 触发价方向（多头在下方、空头在上方）弄反 = 一开仓就止损
  - 已越位仍挂单 = 币安 -2021 拒单，仓位裸奔
  - 单向模式 positionSide=BOTH 被过滤掉 = 永远查不到持仓、永远不挂单
  - 清仓不撤保护单 = 下次开仓被残留单立刻平掉
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import protective  # noqa: E402
from config import Config  # noqa: E402
from decision import Decision  # noqa: E402
from executor import LiveExecutor  # noqa: E402
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402
from store import Store  # noqa: E402


def test_trigger_price_long_below_entry():
    assert protective.trigger_price(100.0, "LONG", 0.05) == 95.0


def test_trigger_price_short_above_entry():
    assert protective.trigger_price(100.0, "SHORT", 0.05) == 105.0


def test_trigger_price_rejects_bad_input():
    for bad_side in ("", "BOTH", "FLAT"):
        try:
            protective.trigger_price(100, bad_side, 0.05)
            raise AssertionError(f"{bad_side} 应被拒绝")
        except ValueError:
            pass
    try:
        protective.trigger_price(0, "LONG", 0.05)
        raise AssertionError("entry=0 应被拒绝")
    except ValueError:
        pass


def test_close_side_inverts():
    assert protective.close_side("LONG") == "SELL"
    assert protective.close_side("SHORT") == "BUY"


def test_would_trigger_immediately():
    # 多仓：现价已经跌破止损位 → 挂上就触发
    assert protective.would_trigger_immediately(95, 94, "LONG") is True
    assert protective.would_trigger_immediately(95, 96, "LONG") is False
    # 空仓：现价已经涨破止损位
    assert protective.would_trigger_immediately(105, 106, "SHORT") is True
    assert protective.would_trigger_immediately(105, 104, "SHORT") is False


def test_client_algo_id_is_stable_and_short():
    a = protective.client_algo_id("sub1", "BTCUSDT", "LONG")
    b = protective.client_algo_id("sub1", "BTCUSDT", "LONG")
    assert a == b, "同一持仓必须得到同一个幂等键，否则会重复挂单"
    assert len(a) <= 36, f"币安 clientAlgoId 上限 36 字符，实际 {len(a)}"
    # 方向不同必须不同键（多空两张保护单并存）
    assert a != protective.client_algo_id("sub1", "BTCUSDT", "SHORT")
    # 超长 symbol 也要压进 36
    long_id = protective.client_algo_id("sub1", "A" * 60, "SHORT")
    assert len(long_id) <= 36


# ─────────────────── LiveExecutor 挂单行为（mock client）───────────────────

class FakeClient:
    """只实现保护单路径用到的接口，记录调用轨迹。"""

    def __init__(self, amt=1.0, entry=100.0, price=100.0, dual=False,
                 cancel_raises: Exception | None = None,
                 place_raises: list[Exception] | None = None):
        self.amt = amt
        self.entry = entry
        self.price = price
        self.dual = dual
        self.cancel_raises = cancel_raises
        self.place_raises = place_raises or []
        self.placed: list[dict] = []
        self.cancelled: list[str] = []

    def get_position_risk(self, symbol=None):
        return [{"symbol": symbol,
                 "positionSide": "LONG" if self.dual else "BOTH",
                 "positionAmt": str(self.amt), "entryPrice": str(self.entry)}]

    def get_price(self, symbol):
        return self.price

    def get_position_mode(self):
        return "dual" if self.dual else "oneway"

    def place_algo_order(self, **kw):
        if self.place_raises:
            raise self.place_raises.pop(0)
        self.placed.append(kw)
        return {"algoId": 12345}

    def cancel_algo_order(self, algo_id=None, client_algo_id=None):
        if self.cancel_raises:
            raise self.cancel_raises
        self.cancelled.append(client_algo_id)
        return {"code": 200}


def _live_exec(client, stop_loss_pct=0.05):
    st = Store(base_dir=Path(tempfile.mkdtemp()))
    cfg = Config(mode="live", allocated_capital=1000, stop_loss_pct=stop_loss_pct)
    ex = LiveExecutor(cfg, st, logger=lambda m: None, account="sub1", client=client)
    return ex


def test_sync_places_stop_market_with_correct_price():
    c = FakeClient(amt=1.0, entry=100.0, price=100.0)
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is True
    assert len(c.placed) == 1
    kw = c.placed[0]
    assert kw["order_type"] == "STOP_MARKET"
    assert kw["side"] == "SELL", "多仓止损必须是卖出平仓"
    assert kw["close_position"] is True
    assert kw["stop_price"] == 95.0
    assert kw["position_side"] is None, "单向模式不能传 positionSide"


def test_sync_short_stop_is_buy_above_entry():
    c = FakeClient(amt=-2.0, entry=100.0, price=100.0)
    ex = _live_exec(c)
    assert ex._sync_protective_stop("ETHUSDT", "SHORT") is True
    kw = c.placed[0]
    assert kw["side"] == "BUY"
    assert kw["stop_price"] == 105.0


def test_dual_mode_passes_position_side():
    c = FakeClient(amt=1.0, entry=100.0, price=100.0, dual=True)
    ex = _live_exec(c)
    ex._sync_protective_stop("BTCUSDT", "LONG")
    assert c.placed[0]["position_side"] == "LONG"


def test_no_position_cancels_instead_of_placing():
    c = FakeClient(amt=0.0)
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is True
    assert c.placed == []
    assert c.cancelled, "无持仓时必须尝试撤掉残留保护单"


def test_already_beyond_trigger_does_not_place():
    """现价已跌破止损位时挂单会被 -2021 拒，必须跳过交给进程内止损。"""
    c = FakeClient(amt=1.0, entry=100.0, price=90.0)
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is False
    assert c.placed == []


def test_stop_loss_disabled_places_nothing():
    c = FakeClient(amt=1.0, entry=100.0, price=100.0)
    ex = _live_exec(c, stop_loss_pct=0.0)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is True
    assert c.placed == []


def test_cancel_failure_blocks_new_order():
    """撤旧失败时旧单可能还在，不能挂新（否则 -4130 冲突且可能双保护）。"""
    c = FakeClient(amt=1.0, entry=100.0, price=100.0,
                   cancel_raises=RuntimeError("-1001 网络超时"))
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is False
    assert c.placed == []


def test_place_retries_once_then_succeeds():
    c = FakeClient(amt=1.0, entry=100.0, price=100.0,
                   place_raises=[RuntimeError("临时错误")])
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is True
    assert len(c.placed) == 1


def test_cancel_treats_unknown_order_as_success():
    """-2013/-2011 = 本就没有这张单，视为已撤，不该阻塞挂新。"""
    c = FakeClient(amt=1.0, entry=100.0, price=100.0,
                   cancel_raises=RuntimeError("-2013 Order does not exist"))
    ex = _live_exec(c)
    assert ex._sync_protective_stop("BTCUSDT", "LONG") is True
    assert len(c.placed) == 1
