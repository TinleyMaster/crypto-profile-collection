"""锁住敞口口径：必须按真实成交算，不能按 follow_signal.target_notional 意图算。

2026-12-27 实测：sub1/sub2 的 BTC 意图累计 250/250 把集中度闸门锁死，
交易所实际只有 0.004 BTC（约 196 USDT）；被拒单/取整归零/已平仓的名义都留在账上。
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402


def make_daemon():
    td = Path(tempfile.mkdtemp())
    cfg = Config(mode="paper", replay_mode=True, replay_dir="fixtures")
    return CopyTradeDaemon(cfg, base_dir=td)


def _add_signal(d, sid, symbol, action, target_notional, account="sub1"):
    with d.store._db() as c:
        c.execute(
            "INSERT INTO follow_signal(id,dedup_key,account,symbol,action,"
            "target_notional,status,created_at) VALUES(?,?,?,?,?,?,'approved',datetime('now'))",
            (sid, f"k{sid}", account, symbol, action, target_notional),
        )


def _add_order(d, oid, sid, qty, price, status="live_submitted", account="sub1"):
    with d.store._db() as c:
        c.execute(
            "INSERT INTO exec_order(client_order_id,account,signal_id,status,"
            "filled_qty,avg_price,created_at) VALUES(?,?,?,?,?,?,datetime('now'))",
            (oid, account, sid, status, qty, price),
        )


def test_rejected_intent_does_not_count_as_exposure():
    """被拒单的 approved 信号不得占用敞口（旧口径会锁死集中度）。"""
    d = make_daemon()
    _add_signal(d, 1, "BTCUSDT", "ADD_SHORT", 250.0)
    _add_order(d, "c1", 1, 0.0, None, status="rejected_min_notional")
    total, sym = d._exposure("BTCUSDT", "sub1")
    assert total == 0.0 and sym == 0.0


def test_exposure_uses_filled_qty_times_avg_price():
    d = make_daemon()
    _add_signal(d, 1, "BTCUSDT", "OPEN_SHORT", 100.0)
    _add_order(d, "c1", 1, 0.002, 49599.9)
    total, sym = d._exposure("BTCUSDT", "sub1")
    assert abs(total - 99.1998) < 1e-6
    assert abs(sym - 99.1998) < 1e-6


def test_close_reduces_exposure():
    d = make_daemon()
    _add_signal(d, 1, "BTCUSDT", "OPEN_SHORT", 100.0)
    _add_order(d, "c1", 1, 0.002, 50000.0)
    _add_signal(d, 2, "BTCUSDT", "CLOSE_SHORT", 0.0)
    _add_order(d, "c2", 2, 0.001, 51000.0)
    total, sym = d._exposure("BTCUSDT", "sub1")
    assert abs(total - (100.0 - 51.0)) < 1e-6
    assert abs(sym - 49.0) < 1e-6


def test_exposure_is_per_account_and_per_symbol():
    d = make_daemon()
    _add_signal(d, 1, "BTCUSDT", "OPEN_SHORT", 100.0, account="sub1")
    _add_order(d, "c1", 1, 0.002, 50000.0, account="sub1")
    _add_signal(d, 2, "ETHUSDT", "OPEN_LONG", 100.0, account="sub2")
    _add_order(d, "c2", 2, 0.02, 1500.0, account="sub2")
    assert d._exposure("BTCUSDT", "sub1") == (100.0, 100.0)
    # sub2 的 30 是 ETH 那边，总敞口 30 但 BTC 品种敞口 0（品种隔离）
    assert d._exposure("BTCUSDT", "sub2") == (30.0, 0.0)
    assert d._exposure("ETHUSDT", "sub2") == (30.0, 30.0)
