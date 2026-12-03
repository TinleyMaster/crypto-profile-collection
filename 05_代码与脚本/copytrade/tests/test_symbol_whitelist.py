"""【2026-12-03 P0】live 下单前 symbol 资质闸（挡透传下单）回归测试。

事故背景：交易员做代币化股票永续（CRCLUSDT / SKHYNIXUSDT），ASCII 格式合法，
能过 decision 的 `_VALID_SYMBOL_RE`，旧执行层 try/except 吞掉「无此合约」异常后
直接 place_order → -1121 或下错标的。本测试锁死：未知标的必须 fail-closed 拒单，
且在 _set_leverage / place_order 之前拦下。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config, RiskGates  # noqa: E402
from decision import Decision  # noqa: E402
from executor import LiveExecutor, verify_symbol_listed  # noqa: E402
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402
from store import Store  # noqa: E402


def _sig(symbol="CRCLUSDT", action="OPEN_LONG"):
    return FollowSignal(
        symbol=symbol, position_side="LONG", action=action, qty=1, direction=1,
        price=100, order_time=1730000000000, confidence=Confidence.HIGH,
        status=SignalStatus.READY, reason="", rule="p2_long_buy", dedup_key="wl1",
    )


def _exec(client, logs=None):
    cfg = Config(mode="live", risk=RiskGates(min_notional_floor=5.0))
    st = Store(base_dir=Path(tempfile.mkdtemp()))
    ex = LiveExecutor(cfg, st, account="sub1", client=client,
                      logger=(logs.append if logs is not None else (lambda m: None)))
    return ex, st


class _Client:
    """可编排的假客户端：记录 place_order / set_leverage 调用。"""

    def __init__(self, info=None, err=None):
        self.info = info if info is not None else {"min_notional": 5, "step_size": 0.01}
        self.err = err
        self.calls = []

    def get_exchange_info(self, symbol):
        self.calls.append(("info", symbol))
        if self.err:
            raise self.err
        return self.info

    def set_leverage(self, symbol, lev):
        self.calls.append(("lev", symbol, lev))

    def place_order(self, **kw):
        self.calls.append(("order", kw))
        return {"orderId": 123}

    def get_order(self, symbol, oid):
        return {"avgPrice": "100", "executedQty": "1"}


# ---------- 纯函数 ----------

def test_unlisted_symbol_rejected_by_verify():
    """币安回「无此合约」→ 判不可跟，理由含标的名字。"""
    c = _Client(err=RuntimeError("exchangeInfo 无此合约: CRCLUSDT"))
    ok, info, why = verify_symbol_listed(c, "CRCLUSDT")
    assert not ok and info == {} and "CRCLUSDT" in why
    assert "无此合约" in why


def test_network_failure_fails_closed():
    """网络/限流等临时异常同样拒单——拿不到资质不下盲单。"""
    c = _Client(err=RuntimeError("network down / 418"))
    ok, info, why = verify_symbol_listed(c, "BTCUSDT")
    assert not ok and "fail-closed" in why


def test_empty_info_fails_closed():
    c = _Client(info={})
    ok, _, why = verify_symbol_listed(c, "BTCUSDT")
    assert not ok and "返回空" in why


def test_listed_symbol_passes():
    c = _Client(info={"min_notional": 5, "step_size": 0.01})
    ok, info, why = verify_symbol_listed(c, "BTCUSDT")
    assert ok and info["min_notional"] == 5 and why == ""


def test_old_mock_without_getter_still_passes():
    """旧桩无 get_exchange_info：离线单测兼容，不崩。真实客户端必有该方法。"""
    class Old:
        pass
    ok, info, why = verify_symbol_listed(Old(), "BTCUSDT")
    assert ok and info == {} and "旧桩" in why


# ---------- 执行层集成 ----------

def test_live_never_places_order_for_tokenized_stock():
    """CRCLUSDT 类标的必须拒单，且不得设置杠杆/下单。"""
    c = _Client(err=RuntimeError("exchangeInfo 无此合约: CRCLUSDT"))
    ex, st = _exec(c)
    res = ex.execute(Decision(True, _sig(), qty=1, leverage=1))
    assert not res.ok and res.status == "rejected_symbol_not_listed"
    assert not any(k in ("lev", "order") for k, *_ in c.calls), \
        "资质闸必须在 set_leverage / place_order 之前拦下"
    with st._db() as c:
        rows = c.execute(
            "SELECT status FROM exec_order WHERE client_order_id=?",
            (res.client_order_id,),
        ).fetchall()
    assert rows and rows[0]["status"] == "rejected_symbol_not_listed"


def test_live_rejects_on_network_failure_before_order():
    c = _Client(err=RuntimeError("HTTP 418"))
    ex, _ = _exec(c)
    res = ex.execute(Decision(True, _sig("BTCUSDT"), qty=1, leverage=1))
    assert not res.ok and res.status == "rejected_symbol_not_listed"
    assert not any(k == "order" for k, *_ in c.calls)


def test_live_normal_symbol_still_orders():
    """正常合约不受影响——不能为了安全闸把正常跟单也拦死。"""
    c = _Client(info={"min_notional": 5, "step_size": 0.01})
    ex, _ = _exec(c)
    res = ex.execute(Decision(True, _sig("BTCUSDT"), qty=1, leverage=1))
    assert res.ok and res.status == "live_submitted"
    assert any(k == "order" for k, *_ in c.calls)


def test_reject_log_has_no_credentials():
    """拒单日志不得泄露凭证（只含标的与原因）。"""
    logs = []
    c = _Client(err=RuntimeError("exchangeInfo 无此合约: SKHYNIXUSDT"))
    ex, _ = _exec(c, logs)
    ex.execute(Decision(True, _sig("SKHYNIXUSDT"), qty=1, leverage=1))
    assert logs and all("api_key" not in m.lower() and "secret" not in m.lower()
                        for m in logs)
