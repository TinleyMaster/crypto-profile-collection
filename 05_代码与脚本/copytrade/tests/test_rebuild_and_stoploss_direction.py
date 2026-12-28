"""2026-12-27 P0 回归：重建翻倍 / 止损平仓方向 / 同毫秒成交排序。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from executor import ExecResult  # noqa: E402
from source import _dedup_key  # noqa: E402


def _daemon(td: Path):
    return CopyTradeDaemon(Config(mode="paper"), log=lambda m: None, base_dir=td)


def test_double_rebuild_does_not_double_position():
    """catchup 会再次调用 _rebuild_state；不重置状态机曾把 1000 翻成 2000。"""
    td = Path(tempfile.mkdtemp())
    row = {"orderTime": 1798043825925, "orderUpdateTime": 1798043825944,
           "symbol": "ETHUSDT", "side": "BUY", "positionSide": "LONG",
           "executedQty": 1000.0, "avgPrice": 1503.79, "totalPnl": 0.0}
    d = _daemon(td)
    d.store.insert_raw_order(_dedup_key(row, "order"), row, row["orderTime"], "ETHUSDT")
    d.store.set_meta("bootstrap_done", "1")
    d2 = _daemon(td)
    assert d2.sm.snapshot()["ETHUSDT|LONG"]["net_qty"] == 1000.0
    d2._rebuild_state()
    assert d2.sm.snapshot()["ETHUSDT|LONG"]["net_qty"] == 1000.0, "重建不得累加"


def _seed_position(d, symbol="BTCUSDT", side="LONG", qty=1.0, price=100.0):
    with d.store._db() as c:
        c.execute(
            "INSERT INTO follow_signal(id,dedup_key,symbol,action,status,created_at) "
            "VALUES(1,?,?,'OPEN_' || ?,'approved',datetime('now'))",
            (f"k_{symbol}_{side}", symbol, side),
        )
        c.execute(
            "INSERT INTO exec_order(client_order_id,account,signal_id,status,filled_qty,avg_price,created_at) "
            "VALUES(?,'default',1,'paper_filled',?,?,datetime('now'))",
            (f"c_{symbol}_{side}", qty, price),
        )


class _CaptureExecutor:
    def __init__(self):
        self.decisions = []

    def execute(self, dec):
        self.decisions.append(dec)
        return ExecResult(True, "cid", "paper_filled", dec.qty, dec.signal.price)

    def cancel_protective(self, *a, **kw):
        return True


class _FakeOrderRes:
    ok = True
    rows = [{"symbol": "BTCUSDT", "price": 90.0, "orderTime": 1}]


def test_stop_loss_close_long_sells_not_buys(monkeypatch):
    """止损平多必须 SELL（direction=-1）；旧代码写成 +1 会 BUY 加仓。"""
    import market_price
    monkeypatch.setattr(market_price, "get_live_price", lambda s: None)
    td = Path(tempfile.mkdtemp())
    d = CopyTradeDaemon(Config(mode="paper", replay_mode=True, stop_loss_pct=0.08),
                        base_dir=td)
    _seed_position(d, side="LONG", qty=1.0, price=100.0)
    cap = _CaptureExecutor()
    d.executors["default"] = cap
    n = d._check_stop_loss({"order": _FakeOrderRes()})
    assert n == 1
    sig = cap.decisions[0].signal
    assert sig.action == "CLOSE_LONG"
    assert sig.direction == -1, "平多=SELL，direction 必须 -1"
    assert sig.position_side == "LONG"


def test_stop_loss_close_short_buys_not_sells(monkeypatch):
    """止损平空必须 BUY（direction=+1）。"""
    import market_price
    monkeypatch.setattr(market_price, "get_live_price", lambda s: None)
    td = Path(tempfile.mkdtemp())
    d = CopyTradeDaemon(Config(mode="paper", replay_mode=True, stop_loss_pct=0.08),
                        base_dir=td)
    _seed_position(d, side="SHORT", qty=1.0, price=100.0)

    class FakeOrderResShort:
        ok = True
        rows = [{"symbol": "BTCUSDT", "price": 110.0, "orderTime": 1}]

    cap = _CaptureExecutor()
    d.executors["default"] = cap
    n = d._check_stop_loss({"order": FakeOrderResShort()})
    assert n == 1
    sig = cap.decisions[0].signal
    assert sig.action == "CLOSE_SHORT"
    assert sig.direction == 1, "平空=BUY，direction 必须 +1"
