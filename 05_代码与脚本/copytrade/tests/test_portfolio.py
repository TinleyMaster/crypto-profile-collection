"""持仓/盈亏重建单测：FIFO 配对、杠杆口径、缺价不下结论、双账户隔离。

这些断言的对象是「邮件里给用户看的数字」，口径错了比不显示更糟：
  - 已实现盈亏必须按我方成交价算（不能拿交易员千万级 realized_pnl）
  - 缺现价时浮盈必须是 None（显示「—」），不能是 0（会被读成不赚不亏）
  - 两个账户必须各自独立，不能串账
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from portfolio import Fill, build_portfolio, rebuild_fifo  # noqa: E402


def _f(symbol, action, qty, price, ts=""):
    return Fill(symbol=symbol, action=action, qty=qty, price=price, created_at=ts)


def test_fifo_long_roundtrip_profit():
    """做多 100 张 @100，平 50 张 @110 → 已实现 +500，剩 50 张成本 100。"""
    books, realized, closed = rebuild_fifo([
        _f("BTCUSDT", "OPEN_LONG", 100, 100.0),
        _f("BTCUSDT", "CLOSE_LONG", 50, 110.0),
    ])
    assert realized == 500.0
    assert closed == 1
    assert sum(l.qty for l in books[("BTCUSDT", "LONG")]) == 50


def test_fifo_short_roundtrip_profit_on_drop():
    """做空 100 @100，平 100 @90 → 赚 1000（价格跌赚）。"""
    _, realized, _ = rebuild_fifo([
        _f("ETHUSDT", "OPEN_SHORT", 100, 100.0),
        _f("ETHUSDT", "CLOSE_SHORT", 100, 90.0),
    ])
    assert realized == 1000.0


def test_fifo_short_loses_when_price_rises():
    _, realized, _ = rebuild_fifo([
        _f("ETHUSDT", "OPEN_SHORT", 10, 100.0),
        _f("ETHUSDT", "REDUCE_SHORT", 10, 120.0),
    ])
    assert realized == -200.0


def test_partial_close_keeps_remaining_lot_cost():
    """部分平仓后剩余批次成本不变（不能把均价搞乱）。"""
    pf = build_portfolio(
        "sub1",
        [_f("SOLUSDT", "OPEN_LONG", 10, 20.0), _f("SOLUSDT", "REDUCE_LONG", 4, 25.0)],
        price_lookup=lambda s: 30.0, allocated_capital=1000.0, leverage=10.0,
    )
    assert len(pf.positions) == 1
    pos = pf.positions[0]
    assert abs(pos.qty - 6) < 1e-9
    assert abs(pos.avg_entry - 20.0) < 1e-9
    # 浮盈 = (30-20)*6 = 60，不乘杠杆（qty 已含杠杆）
    assert abs(pos.unrealized - 60.0) < 1e-9
    assert abs(pf.realized_pnl - 20.0) < 1e-9  # (25-20)*4


def test_missing_price_yields_none_not_zero():
    """取价失败：该品种浮盈 None、账户合计也 None，绝不给出 0。"""
    pf = build_portfolio(
        "sub1", [_f("XYZUSDT", "OPEN_LONG", 5, 10.0)],
        price_lookup=lambda s: None, allocated_capital=1000.0, leverage=1.0,
    )
    assert pf.positions[0].unrealized is None
    assert pf.positions[0].unrealized_pct is None
    assert pf.unrealized_pnl is None
    assert pf.missing_price == ["XYZUSDT"]


def test_price_lookup_exception_does_not_break_other_symbols():
    def lookup(sym):
        if sym == "BADUSDT":
            raise RuntimeError("行情挂了")
        return 50.0

    pf = build_portfolio(
        "sub1",
        [_f("BADUSDT", "OPEN_LONG", 1, 10.0), _f("GOODUSDT", "OPEN_LONG", 2, 40.0)],
        price_lookup=lookup, allocated_capital=1000.0, leverage=1.0,
    )
    by_sym = {p.symbol: p for p in pf.positions}
    assert by_sym["BADUSDT"].unrealized is None
    assert abs(by_sym["GOODUSDT"].unrealized - 20.0) < 1e-9
    # 有品种缺价 → 合计不下结论
    assert pf.unrealized_pnl is None


def test_margin_and_pct_use_leverage():
    """保证金按【建仓名义】/杠杆；收益率 = 浮盈/保证金 → 10x 下 10% 价差 = 100%。"""
    pf = build_portfolio(
        "sub1", [_f("BTCUSDT", "OPEN_LONG", 1, 100.0)],
        price_lookup=lambda s: 110.0, allocated_capital=1000.0, leverage=10.0,
    )
    pos = pf.positions[0]
    assert abs(pos.notional - 110.0) < 1e-9      # 名义按现价（110）
    assert abs(pos.margin - 10.0) < 1e-9        # 保证金按建仓名义（100/10=10）
    assert abs(pos.unrealized - 10.0) < 1e-9
    assert abs(pos.unrealized_pct - 100.0) < 1e-6


def test_fully_closed_account_has_no_positions():
    pf = build_portfolio(
        "sub1",
        [_f("BTCUSDT", "OPEN_LONG", 1, 100.0), _f("BTCUSDT", "CLOSE_LONG", 1, 105.0)],
        price_lookup=lambda s: 200.0, allocated_capital=1000.0, leverage=1.0,
    )
    assert pf.positions == []
    assert pf.unrealized_pnl == 0.0
    assert abs(pf.realized_pnl - 5.0) < 1e-9
    assert abs(pf.equity - 1005.0) < 1e-9


def test_two_accounts_isolated():
    """同一品种，两账户各自独立重建，数量与盈亏互不影响。"""
    pf1 = build_portfolio("sub1", [_f("BTCUSDT", "OPEN_LONG", 1, 100.0)],
                          price_lookup=lambda s: 100.0, allocated_capital=1000.0)
    pf2 = build_portfolio("sub2", [_f("BTCUSDT", "OPEN_LONG", 3, 100.0)],
                          price_lookup=lambda s: 100.0, allocated_capital=1000.0)
    assert pf1.positions[0].qty == 1
    assert pf2.positions[0].qty == 3
