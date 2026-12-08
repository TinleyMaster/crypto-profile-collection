"""锁住「孤儿成交不得进入持仓视图」——2026-12-08 生产库事故。

事故：测试/脚本往生产库灌了 6 条伪造成交
（order_time=1700000xxx 即 2023-11-15，价格 42000/42500/2300 这种整数），
raw_order 里没有对应的交易员成交。结果邮件「账户当前持仓」多出一个
根本不存在的 ETHUSDT 空仓 0.043478 张 @2300，已实现盈亏也从 -3.63 变成 -2.44。

根因：持仓重建只按 exec_order 累计，从不校验该成交是否有交易员成交背书。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402

PHANTOM_TS = 1700000300000  # 2023-11-15，事故里的伪造成交时间戳


def _daemon():
    td = Path(tempfile.mkdtemp())
    logs: list[str] = []
    d = CopyTradeDaemon(Config(mode="paper"), log=logs.append, base_dir=td)
    return d, logs


def _add_signal_and_fill(d, action: str, symbol: str, qty: float, px: float,
                         order_time: int, account: str = "default") -> int:
    with d.store._db() as c:
        cur = c.execute(
            "INSERT INTO follow_signal(dedup_key,account,order_time,symbol,action,"
            "target_notional,confidence,status,reason,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,datetime('now'))",
            (f"{account}:{order_time}|{symbol}|{action}", account, order_time,
             symbol, action, qty * px, "high", "approved", "test"),
        )
        sid = cur.lastrowid
    d.store.insert_exec_order({
        "client_order_id": f"ct_test_{sid}",
        "account": account,
        "signal_id": sid,
        "status": "paper_filled",
        "filled_qty": qty,
        "avg_price": px,
        "leverage": 1.0,
    })
    return sid


def test_orphan_fill_excluded_from_portfolio():
    """没有 raw_order 背书的成交不得出现在持仓里，且必须告警。"""
    d, logs = _daemon()
    _add_signal_and_fill(d, "ADD_SHORT", "ETHUSDT", 0.043478260869565216, 2300.0,
                         PHANTOM_TS)

    portfolios = d.build_portfolios()
    acct = portfolios[0]
    assert acct.positions == [], (
        f"孤儿成交不得产生持仓，实际 {[(p.symbol, p.side, p.qty) for p in acct.positions]}"
    )
    assert any("孤儿成交" in m for m in logs), f"排除时必须告警，实际日志 {logs}"


def test_real_fill_still_counted():
    """有交易员成交背书的正常成交必须照常计入，不能误杀。"""
    d, _logs = _daemon()
    ts = 1796526539138
    raw = {"orderTime": ts, "symbol": "ETHUSDT", "side": "BUY",
           "positionSide": "LONG", "executedQty": 969.702,
           "avgPrice": 1378.20665, "totalPnl": 0.0}
    from source import _dedup_key
    d.store.insert_raw_order(_dedup_key(raw, "order"), raw, ts, "ETHUSDT")
    _add_signal_and_fill(d, "OPEN_LONG", "ETHUSDT", 0.07255805941728695,
                         1378.20665, ts)

    portfolios = d.build_portfolios()
    acct = portfolios[0]
    assert len(acct.positions) == 1, f"正常成交应计 1 个持仓，实际 {acct.positions}"
    p = acct.positions[0]
    assert p.symbol == "ETHUSDT" and p.side == "LONG"
    assert abs(p.qty - 0.07255805941728695) < 1e-12
