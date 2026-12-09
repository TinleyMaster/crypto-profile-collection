"""止损价展示 + live 开仓即挂保护单（2026-12-09）。

用户原话：「不能在开仓的时候直接挂止损价吗？」
答案：live 模式本来就在开仓成交后立刻挂 STOP_MARKET（executor.py 的
_sync_protective_stop），但一直没有端到端测试证明「开仓 → 挂单」这条链真的走通，
邮件里也从来不显示止损价，用户只看得到浮亏 -2%，不知道跌到哪里会被平仓。

本组用例锁三件事：
  1. 止损价按成本 ±stop_loss_pct 算（多下空上），与 protective.trigger_price 同口径；
  2. 邮件持仓表必须有「止损价」列且显示距触发距离；
  3. live 开仓成交后必须真的调用 place_algo_order（否则等于没挂）。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from config import Config  # noqa: E402
from decision import Decision  # noqa: E402
from executor import LiveExecutor  # noqa: E402
from notifier import _portfolio_html  # noqa: E402
from portfolio import Fill, build_portfolio  # noqa: E402
from state_machine import (  # noqa: E402
    FollowSignal, Confidence, SignalStatus,
)
from store import Store  # noqa: E402


# ─────────────── 1. 止损价计算 ───────────────

def _pf(side="LONG", entry=132.7498, qty=22.5989, mark=130.01, pct=0.05):
    action = "OPEN_LONG" if side == "LONG" else "OPEN_SHORT"
    return build_portfolio(
        account="sub1",
        fills=[Fill(symbol="NVDAUSDT", action=action, qty=qty, price=entry,
                    created_at="2026-12-08T14:39:07", leverage=10.0)],
        price_lookup=lambda s: mark,
        allocated_capital=1000.0,
        leverage=10.0,
        stop_loss_pct=pct,
    )


def test_stop_price_long_is_below_entry():
    pf = _pf(side="LONG", entry=132.7498, pct=0.05)
    p = pf.positions[0]
    assert p.stop_price == pytest.approx(132.7498 * 0.95)
    assert p.stop_price < p.avg_entry, "多头止损必须在成本下方"
    assert p.stop_pct == pytest.approx(0.05)


def test_stop_price_short_is_above_entry():
    pf = _pf(side="SHORT", entry=132.7498, pct=0.05)
    p = pf.positions[0]
    assert p.stop_price == pytest.approx(132.7498 * 1.05)
    assert p.stop_price > p.avg_entry, "空头止损必须在成本上方"


def test_stop_price_none_when_disabled():
    pf = _pf(pct=0.0)
    assert pf.positions[0].stop_price is None, "stop_loss_pct<=0 必须显示未启用，不能编一个价"


def test_stop_price_matches_protective_module():
    """与交易所侧挂单用同一个算法，避免两处口径分叉。"""
    from protective import trigger_price
    pf = _pf(side="LONG", entry=100.0, pct=0.05)
    assert pf.positions[0].stop_price == pytest.approx(
        trigger_price(100.0, "LONG", 0.05))


# ─────────────── 2. 邮件展示止损价 ───────────────

def test_email_shows_stop_price_column():
    pf = _pf(side="LONG", entry=132.7498, mark=130.01, pct=0.05)
    html = _portfolio_html([pf], "paper")
    assert "止损价" in html, "邮件持仓表必须有止损价列"
    assert "126.1" in html, f"应显示止损价 126.11，实际 HTML 未包含"


def test_email_shows_distance_to_stop():
    """现价 130.01、止损 126.11 → 还应能看出「距 2.99%」。"""
    pf = _pf(side="LONG", entry=132.7498, mark=130.01, pct=0.05)
    html = _portfolio_html([pf], "paper")
    assert "距" in html, "必须显示距触发距离，否则用户仍不知道还有多远"


def test_email_stop_column_says_disabled_when_off():
    pf = _pf(pct=0.0)
    html = _portfolio_html([pf], "paper")
    assert "未启用" in html


# ─────────────── 3. live 开仓即挂保护单（端到端）───────────────

class ExchangeStub:
    """模拟币安：开仓成交后 _sync_protective_stop 应立刻挂 STOP_MARKET。"""

    def __init__(self, entry=100.0, price=100.0, dual=False):
        self.entry = entry
        self.price = price
        self.dual = dual
        self.placed: list[dict] = []
        self.algo: list[dict] = []
        self.amt = 0.0

    def set_leverage(self, symbol, lev):
        return {"leverage": lev}

    def get_exchange_info(self, symbol):
        return {"min_notional": 5.0, "step_size": 0.001}

    def get_price(self, symbol):
        return self.price

    def place_order(self, **kw):
        self.amt = float(kw.get("quantity") or 0)
        return {"orderId": 999}

    def get_order(self, symbol, oid):
        return {"avgPrice": str(self.entry), "executedQty": str(self.amt)}

    def get_position_risk(self, symbol=None):
        return [{"symbol": symbol,
                 "positionSide": "LONG" if self.dual else "BOTH",
                 "positionAmt": str(self.amt), "entryPrice": str(self.entry)}]

    def get_position_mode(self):
        return "dual" if self.dual else "oneway"

    def place_algo_order(self, **kw):
        self.algo.append(kw)
        return {"algoId": 777}

    def cancel_algo_order(self, algo_id=None, client_algo_id=None):
        return {"code": 200}


def _live(client):
    st = Store(base_dir=Path(tempfile.mkdtemp()))
    cfg = Config(mode="live", allocated_capital=1000.0, stop_loss_pct=0.05)
    return LiveExecutor(cfg, st, logger=lambda m: None, account="sub1", client=client)


def _open_sig(symbol="BTCUSDT", qty=1.0, price=100.0):
    return FollowSignal(
        symbol=symbol, position_side="LONG", action="OPEN_LONG", qty=qty,
        direction=1, price=price, order_time=1700000000000,
        confidence=Confidence.HIGH, status=SignalStatus.READY,
        reason="test", rule="test", dedup_key="k1",
    )


def test_live_open_places_protective_stop_immediately():
    """核心断言：开仓成交必须立刻产生一张 STOP_MARKET 全平保护单。"""
    c = ExchangeStub(entry=100.0, price=100.0)
    ex = _live(c)
    dec = Decision(True, _open_sig(qty=1.0, price=100.0), qty=1.0, leverage=1.0)
    res = ex.execute(dec)

    assert res.ok, f"开仓应成功，实际 {res.status}: {res.reason}"
    assert len(c.algo) == 1, (
        f"开仓成交后必须立刻挂保护止损，实际挂单 {len(c.algo)} 张"
    )
    kw = c.algo[0]
    assert kw["order_type"] == "STOP_MARKET"
    assert kw["close_position"] is True, "保护单必须全平，才能适配加减仓"
    assert kw["side"] == "SELL", "多仓止损是卖出"
    assert kw["stop_price"] == pytest.approx(95.0), "5% 止损 = 成本 100 × 0.95"


def test_live_add_position_refreshes_stop_to_new_cost():
    """加仓后成本变了，止损触发价必须跟着重挂，不能停在旧价。"""
    c = ExchangeStub(entry=100.0, price=100.0)
    ex = _live(c)
    sig = _open_sig(qty=1.0, price=100.0)
    ex.execute(Decision(True, sig, qty=1.0, leverage=1.0))

    c.entry = 110.0  # 加仓后均价抬到 110
    c.price = 110.0  # 现价同步抬到 110；若仍停 100 则已越过新止损 104.5，按设计不挂
    ex.execute(Decision(True, sig, qty=1.0, leverage=1.0))

    assert len(c.algo) == 2, "加仓应重挂保护单"
    assert c.algo[-1]["stop_price"] == pytest.approx(110.0 * 0.95), (
        "止损价必须按新成本 110 重算，而不是停在 100 对应的 95"
    )


def test_live_open_without_stop_loss_places_nothing():
    """stop_loss_pct<=0（关闭）时不得挂任何保护单。"""
    st = Store(base_dir=Path(tempfile.mkdtemp()))
    c = ExchangeStub(entry=100.0, price=100.0)
    cfg = Config(mode="live", allocated_capital=1000.0, stop_loss_pct=0.0)
    ex = LiveExecutor(cfg, st, logger=lambda m: None, account="sub1", client=c)
    ex.execute(Decision(True, _open_sig(qty=1.0, price=100.0), qty=1.0, leverage=1.0))
    assert c.algo == [], "止损关闭时绝不能挂单"
