"""双向持仓禁止 reduceOnly 回归（2026-12-27，-1106 实盘事故）。

故障：子账户为双向持仓（positionSide=LONG/SHORT），平仓单又传 reduceOnly=true，
币安返回 -1106 "Parameter 'reduceonly' sent when not required." → 平仓全部失败，
ETH 多单扛了一整晚。客户端必须对双向模式防御性丢弃 reduceOnly；
单向模式仍必须保留 reduceOnly。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "scripts" / "src"))


def _client(mode: str):
    from crypto_research.clients.binance_futures import BinanceFuturesClient

    c = BinanceFuturesClient("k", "s")
    c._position_mode = mode
    c.get_exchange_info = lambda symbol: {"step_size": 0.001, "tick_size": 0.01}
    captured = {}

    def fake_request(method, path, params=None, signed=False):
        captured.update({"method": method, "path": path, "params": dict(params or {})})
        return {"orderId": 1}

    c._request = fake_request
    return c, captured


def test_dual_mode_drops_reduce_only_and_keeps_position_side():
    c, cap = _client("dual")
    c.place_order(symbol="ETHUSDT", side="SELL", order_type="MARKET",
                  quantity=0.165, position_side="LONG", reduce_only=True)
    assert cap["params"]["positionSide"] == "LONG"
    assert "reduceOnly" not in cap["params"], "双向持仓传 reduceOnly 会被 -1106 拒"
    assert cap["params"]["quantity"] == 0.165


def test_oneway_mode_keeps_reduce_only():
    c, cap = _client("oneway")
    c.place_order(symbol="ETHUSDT", side="SELL", order_type="MARKET",
                  quantity=0.165, reduce_only=True)
    assert cap["params"]["reduceOnly"] == "true"
    assert "positionSide" not in cap["params"]


def test_dual_mode_requires_position_side():
    import pytest
    from crypto_research.clients.binance_futures import BinanceFuturesError
    c, _ = _client("dual")
    with pytest.raises(BinanceFuturesError):
        c.place_order(symbol="ETHUSDT", side="SELL", order_type="MARKET",
                      quantity=0.165, reduce_only=True)
