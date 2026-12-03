"""镜像仓位状态判定 + 交易对名合法性校验（2026-12-03 修复的回归测试）。

覆盖两处缺陷：
1. mirror_position.status 曾被硬编码为 "open"，已平仓位永远显示持仓中。
2. 交易员会做代币化股票，品种名可能带中文（实测 牛来USDT），交易所侧不存在。
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config, RiskGates  # noqa: E402
from daemon import mirror_status  # noqa: E402
from decision import DecisionEngine  # noqa: E402
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402


def sig(action="OPEN_LONG", price=100, qty=1, symbol="BTCUSDT",
        status=SignalStatus.READY):
    return FollowSignal(
        symbol=symbol, position_side="LONG", action=action, qty=qty, direction=1,
        price=price, order_time=1700000000000, confidence=Confidence.HIGH,
        status=status, reason="", rule="test", dedup_key="k1",
    )


def cfg(capital=1000, **kw):
    return Config(allocated_capital=capital, mode="paper", risk=RiskGates(**kw))


# ---------------------------------------------------------------- 状态判定
def test_status_open_when_position_held():
    assert mirror_status(1500.0) == "open"
    assert mirror_status(-3634.9) == "open"


def test_status_closed_when_flat():
    assert mirror_status(0.0) == "closed"
    assert mirror_status(1e-12) == "closed"   # 浮点残值也算平仓
    assert mirror_status(-1e-12) == "closed"


# ------------------------------------------------------------ 交易对名校验
def test_valid_symbols_pass_gate():
    d = DecisionEngine(cfg(), leader_aum=10000)
    for sym in ("BTCUSDT", "1000PEPEUSDT", "ETHUSDT", "XRPUSDT"):
        r = d.decide(sig(symbol=sym), 0, 0)
        assert r.reject_code != "BAD_SYMBOL", f"{sym} 不应被判非法"


def test_non_ascii_symbol_rejected():
    d = DecisionEngine(cfg(), leader_aum=10000)
    r = d.decide(sig(symbol="牛来USDT"), 0, 0)
    assert not r.approved
    assert r.reject_code == "BAD_SYMBOL"
    assert "非法交易对名" in r.reason


def test_malformed_symbol_rejected():
    d = DecisionEngine(cfg(), leader_aum=10000)
    for sym in ("BTC", "BTC-USDT", "btcusdt", "BTCUSDT ", "CRCL.USDT", ""):
        r = d.decide(sig(symbol=sym), 0, 0)
        assert not r.approved and r.reject_code == "BAD_SYMBOL", f"{sym!r} 应被拒"


def test_bad_symbol_checked_before_aum():
    """结构性非法名应先于 B2/AUM 拦截，避免被误归为资金问题。"""
    d = DecisionEngine(cfg(), leader_aum=None)
    r = d.decide(sig(symbol="牛来USDT"), 0, 0)
    assert r.reject_code == "BAD_SYMBOL", "应报 BAD_SYMBOL 而非缺 AUM"
