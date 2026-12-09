"""仓位历史（邮件内「此单历史」）回归测试。

工单背景：用户要求「能再加上此单的仓位历史吗」——单看一笔开仓看不出对方
后来是赚是亏，只有把同品种完整轮次摆出来才有判断价值。

固定住四条口径：
  1. 轮次还原：买入+多=开多，卖出+多=平多；净仓归零才算一轮结束；
  2. 未平仓保留：净仓未归零的一轮标记为持仓中，不丢；
  3. 本单角标：信号时间戳与原始成交时间有毫秒偏差也必须命中，否则用户
     找不到自己这单在哪；
  4. 空数据不报错、不渲染空壳。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from notifier import (  # noqa: E402
    _holds_text,
    _mark_price_for_symbol,
    _reconstruct_rounds,
    _rounds_html,
    _wavg,
    build_action_digest_html,
    build_open_signal_html,
)
from notifier import AccountOutcome, OpenSignalEvent  # noqa: E402
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402


def _o(t, side, ps, qty, price, pnl=0.0):
    return {"order_time": t, "side": side, "position_side": ps,
            "qty": qty, "price": price, "pnl": pnl}


def test_rounds_group_open_then_close():
    """两笔开多 + 一笔平多 → 一轮，净仓归零，盈亏累加。"""
    orders = [
        _o(1000, "BUY", "LONG", 2.0, 100.0),
        _o(2000, "BUY", "LONG", 3.0, 110.0),
        _o(3000, "SELL", "LONG", 5.0, 120.0, 250.0),
    ]
    rounds = _reconstruct_rounds(orders)
    assert len(rounds) == 1
    r = rounds[0]
    assert r["position_side"] == "LONG"
    assert len(r["opens"]) == 2 and len(r["closes"]) == 1
    assert abs(r["net"]) < 1e-9
    assert r["pnl"] == pytest.approx(250.0)


def test_rounds_split_two_cycles():
    """两次完整开平 → 两轮，不能并成一轮。"""
    orders = [
        _o(1000, "BUY", "LONG", 1.0, 100.0),
        _o(2000, "SELL", "LONG", 1.0, 110.0, 10.0),
        _o(3000, "BUY", "LONG", 2.0, 120.0),
        _o(4000, "SELL", "LONG", 2.0, 130.0, 20.0),
    ]
    rounds = _reconstruct_rounds(orders)
    assert len(rounds) == 2
    assert rounds[0]["pnl"] == pytest.approx(10.0)
    assert rounds[1]["pnl"] == pytest.approx(20.0)


def test_rounds_unclosed_kept_as_holding():
    """净仓未归零的一轮要保留，并标记为未平仓（不能当已平仓）。"""
    orders = [
        _o(1000, "BUY", "LONG", 2.0, 100.0),
        _o(2000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    rounds = _reconstruct_rounds(orders)
    assert len(rounds) == 1
    assert rounds[0]["net"] == pytest.approx(1.0)
    assert len(rounds[0]["closes"]) == 1


def test_rounds_short_side_parsing():
    """空头：卖出+空=开空，买入+空=平空。"""
    orders = [
        _o(1000, "SELL", "SHORT", 3.0, 100.0),
        _o(2000, "BUY", "SHORT", 3.0, 90.0, 30.0),
    ]
    rounds = _reconstruct_rounds(orders)
    assert len(rounds) == 1
    assert rounds[0]["position_side"] == "SHORT"
    assert abs(rounds[0]["net"]) < 1e-9
    assert rounds[0]["pnl"] == pytest.approx(30.0)


def test_rounds_ignores_unknown_position_side():
    """缺失/异常 positionSide 的脏单不能污染轮次。"""
    orders = [
        _o(1000, "BUY", "", 1.0, 100.0),
        _o(2000, "BUY", "LONG", 1.0, 100.0),
        _o(3000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    rounds = _reconstruct_rounds(orders)
    assert len(rounds) == 1
    assert rounds[0]["position_side"] == "LONG"


def test_wavg_weighted_by_qty():
    """均价必须按数量加权，不能取算术平均。"""
    px, qty = _wavg([_o(1, "BUY", "LONG", 1.0, 100.0),
                     _o(2, "BUY", "LONG", 3.0, 200.0)])
    assert qty == pytest.approx(4.0)
    assert px == pytest.approx((1 * 100 + 3 * 200) / 4)
    assert _wavg([]) == (0.0, 0.0)


def test_holds_text_units():
    assert "分钟" in _holds_text(40 * 60 * 1000)
    assert "小时" in _holds_text(2.3 * 3600 * 1000)
    assert "天" in _holds_text(3.1 * 24 * 3600 * 1000)


def test_rounds_html_marks_current_round_with_tolerance():
    """信号时间戳比原始成交早几百毫秒，仍须命中「本单」角标。"""
    orders = [
        _o(1_000_000, "BUY", "LONG", 1.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
        _o(3_000_000, "BUY", "LONG", 2.0, 190.0),
        _o(3_000_365, "BUY", "LONG", 1.0, 190.0),
    ]
    # 本单信号时间比 3_000_000 早 365ms
    html = _rounds_html(orders, "BTCUSDT", cur_order_time=3_000_000 - 365)
    assert "仓位历史" in html
    assert "本单" in html


def test_rounds_html_empty_orders_renders_nothing():
    """没有历史时不能渲染空壳区块。"""
    assert _rounds_html(None, "BTCUSDT") == ""
    assert _rounds_html([], "BTCUSDT") == ""


def _sig(symbol="BTCUSDT", order_time=3_000_000):
    return FollowSignal(
        symbol=symbol, position_side="LONG", action="OPEN_LONG",
        qty=1.0, direction=1, price=190.0, order_time=order_time,
        confidence=Confidence.HIGH, status=SignalStatus.READY,
        reason="", rule="p2_long_buy", dedup_key="k1", realized_pnl=None,
    )


def test_digest_html_includes_history():
    """汇总邮件（默认发信路径）必须也带仓位历史。"""
    orders = [
        _o(1_000_000, "BUY", "LONG", 1.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    ev = OpenSignalEvent(_sig(), [AccountOutcome("sub1", approved=True, qty=1.0,
                                                 notional=190.0, executed=True)])
    body = build_action_digest_html("BTCUSDT", [ev], "paper", 2999.0, 300,
                                    leader_name="熬鹰资本", orders=orders)
    assert "仓位历史" in body
    assert "熬鹰资本" in body


def test_single_html_includes_history():
    orders = [
        _o(1_000_000, "BUY", "LONG", 1.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    body = build_open_signal_html(_sig(), [AccountOutcome("sub1", approved=True,
                                                          qty=1.0, notional=190.0,
                                                          executed=True)],
                                 "paper", leader_name="熬鹰资本", orders=orders)
    assert "仓位历史" in body


def test_history_absent_when_no_orders():
    """没传 orders 时邮件保持原样，不能出现空的历史标题。"""
    ev = OpenSignalEvent(_sig(), [])
    body = build_action_digest_html("BTCUSDT", [ev], "paper", 2999.0, 300)
    assert "仓位历史" not in body


# ───────────── 2026-12-08 实拍 bug：未平仓轮次盈亏口径 ─────────────
# 邮件：做多开仓 134.9891 / 现价 132.938，却显示「对方盈亏 +35,285.55」。
# 根因：pnl 只在平仓单累加，未平仓轮次的它是「已平部分实现盈亏」，
#       渲染层却当当前盈亏显示，方向与数值都与现价矛盾。

def test_unclosed_round_uses_mark_price_not_realized_pnl():
    """持仓中轮次必须按现价×剩余张数算浮盈亏，已平部分只能作附注。"""
    orders = [
        _o(1_000_000, "BUY", "LONG", 30000.0, 134.99),
        _o(2_000_000, "BUY", "LONG", 6132.42, 134.98),
        _o(3_000_000, "SELL", "LONG", 5000.0, 135.0, 35285.55),
    ]
    html = _rounds_html(orders, "NVDAUSDT", mark_price=132.938)
    assert "对方浮盈亏" in html, html
    assert "已平部分实现 +35,285.55 USDT" in html, html
    assert "持仓中" in html
    assert "剩余" in html and "累计" in html
    # 现价 132.938 < 均价约 134.988 ⇒ 必须显示负浮亏，不能再是 +35,285
    assert "-63," in html or "-64," in html, html


def test_unclosed_round_without_mark_price_shows_unsettled():
    """拿不到现价就显示未结算，绝不拿已平实现盈亏冒充当前盈亏。"""
    orders = [
        _o(1_000_000, "BUY", "LONG", 2.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    html = _rounds_html(orders, "BTCUSDT")
    assert "—（未结算）" in html
    assert "已平部分实现 +10.00 USDT" in html
    assert "对方浮盈亏" not in html


def test_closed_round_keeps_actual_pnl_label():
    """已平仓轮次行为不变：仍显示对方实际盈亏，不受现价影响。"""
    orders = [
        _o(1_000_000, "BUY", "LONG", 1.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    html = _rounds_html(orders, "BTCUSDT", mark_price=120.0)
    assert "对方盈亏" in html
    assert "+10.00 USDT" in html
    assert "对方浮盈亏" not in html
    assert "已平部分实现 +" not in html  # 已平轮次不显示附注（头注说明不算）


def test_short_unclosed_round_sign_is_inverted():
    """空头未平仓：现价高于开仓价才是浮亏，方向不能反。"""
    orders = [
        _o(1_000_000, "SELL", "SHORT", 3.0, 100.0),
        _o(2_000_000, "BUY", "SHORT", 1.0, 90.0, 10.0),
    ]
    html = _rounds_html(orders, "ETHUSDT", mark_price=110.0)
    # 剩余 2 张，现价 110 > 100 ⇒ 空头浮亏 -20
    assert "对方浮盈亏" in html
    assert "-20.00 USDT" in html, html
    assert "已平部分实现 +10.00 USDT" in html


def test_mark_price_for_symbol_lookup():
    """现价从当前持仓取；取不到返回 None，不误用别的品种。"""
    from types import SimpleNamespace
    pfs = [SimpleNamespace(positions=[
        SimpleNamespace(symbol="BTCUSDT", mark_price=132.938),
    ])]
    assert _mark_price_for_symbol(pfs, "BTCUSDT") == pytest.approx(132.938)
    assert _mark_price_for_symbol(pfs, "ETHUSDT") is None
    assert _mark_price_for_symbol(None, "BTCUSDT") is None
    assert _mark_price_for_symbol([SimpleNamespace(positions=[])], "BTCUSDT") is None


def test_digest_html_uses_portfolio_mark_price():
    """汇总邮件把持仓现价传进仓位历史，不能显示已平实现盈亏冒充浮盈。"""
    from portfolio import AccountPortfolio, PositionView
    orders = [
        _o(1_000_000, "BUY", "LONG", 2.0, 100.0),
        _o(2_000_000, "SELL", "LONG", 1.0, 110.0, 10.0),
    ]
    pfs = [AccountPortfolio(
        account="sub1",
        positions=[PositionView(symbol="BTCUSDT", side="LONG", qty=1.0,
                                avg_entry=100.0, mark_price=90.0,
                                notional=90.0, unrealized=-10.0,
                                margin=10.0, leverage=10.0)],
        allocated_capital=1000.0, margin_used=10.0, open_notional=90.0,
    )]
    ev = OpenSignalEvent(_sig(), [AccountOutcome("sub1", approved=True, qty=1.0,
                                                 notional=190.0, executed=True)])
    body = build_action_digest_html("BTCUSDT", [ev], "paper", 2_999_000.0, 300,
                                    orders=orders, portfolios=pfs)
    assert "对方浮盈亏" in body
    assert "已平部分实现 +10.00 USDT" in body
    assert "-10.00 USDT" in body  # (90-100)*1 = -10
