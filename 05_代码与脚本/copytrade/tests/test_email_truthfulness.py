"""锁住 2026-12-08 实拍邮件里的两个口径错误。

背景：XAUUSDT 汇总邮件把「我方跟随 1.1151 张 ≈ 4,227.45 USDT」写出去，
而库里实际只成交 0.079454 张（≈301 USDT），虚报 14 倍；第二笔 CLOSE_SHORT
根本没执行（该账户已无持仓），邮件却显示「✓ 已批准 · 1.1151 张」。
收件人会以为仓位已平完 —— 这是最危险的一类错误：报告与事实相反。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from store import Store  # noqa: E402

SYMBOL = "XAUUSDT"
PRICE_REDUCE = 3790.93319
PRICE_CLOSE = 3791.60208
QTY_REDUCE = 825.471
QTY_CLOSE = 825.472
# 我方真实持仓（三笔开仓累计，与线上一致）
MY_QTY = 0.026425015886058927 + 0.026509366237585798 + 0.0265200472263697
AUM = 7431127.61


def _daemon_with_prior_position():
    td = Path(tempfile.mkdtemp())
    cfg = Config(mode="paper", email_notify_all=True)
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=td)
    d.bootstrapped = True  # 跳过冷启动回填，直接进增量处理

    # 预置交易员的原始成交（三笔开空）——镜像仓位由 raw_order 重建，
    # 不塞这些，状态机净持仓=0，减仓信号会被判「历史成交不全」挂起。
    from source import _dedup_key
    leader_rows = [
        {"orderTime": 1796605965294, "symbol": SYMBOL, "side": "SELL",
         "positionSide": "SHORT", "executedQty": 412.749, "avgPrice": 3784.2929},
        {"orderTime": 1796606023524, "symbol": SYMBOL, "side": "SELL",
         "positionSide": "SHORT", "executedQty": 625.126, "avgPrice": 3772.25163},
        {"orderTime": 1796606030710, "symbol": SYMBOL, "side": "SELL",
         "positionSide": "SHORT", "executedQty": 613.068, "avgPrice": 3770.73235},
    ]
    for r in leader_rows:
        d.store.insert_raw_order(_dedup_key(r), r, r["orderTime"], r["symbol"])
    d._rebuild_state()  # 按 raw_order 重建镜像，net_qty = 1650.943 SHORT

    # 预置：我方已有 XAU 空仓（三笔开仓的成交记录，合计 0.079454 张）
    with d.store._db() as c:
        for i, (qty, px) in enumerate([
            (0.026425015886058927, 3784.2929),
            (0.026509366237585798, 3772.25163),
            (0.0265200472263697, 3770.73235),
        ], start=1):
            c.execute(
                "INSERT INTO follow_signal(id,dedup_key,symbol,action,status,created_at)"
                " VALUES(?,?,?,?,?,datetime('now'))",
                (i, f"seed{i}", SYMBOL, "OPEN_SHORT", "approved"),
            )
            c.execute(
                "INSERT INTO exec_order(client_order_id,signal_id,status,filled_qty,avg_price,"
                "account,created_at) VALUES(?,?,?,?,?,?,datetime('now'))",
                (f"seed_ct{i}", i, "paper_filled", qty, px, "default"),
            )
    return d


class FakeSource:
    """一次返回减仓 + 平仓两笔（就是线上那两笔）。"""

    def fetch_all(self, bootstrap=False):
        from source import FetchResult
        rows = [
            # price 键必须显式给：真实链路里 BinanceCopySource.normalize_order 会把
            # avgPrice 复制成 price，测试桩绕过了它，只给 avgPrice 会让 sig.price=0，
            # 决策层直接判「映射数量 ≤ 0」——那是夹具问题，不是线上行为。
            {"orderTime": 1796697243217, "symbol": SYMBOL, "side": "BUY",
             "positionSide": "SHORT", "executedQty": QTY_REDUCE,
             "avgPrice": PRICE_REDUCE, "price": PRICE_REDUCE},
            {"orderTime": 1796697245589, "symbol": SYMBOL, "side": "BUY",
             "positionSide": "SHORT", "executedQty": QTY_CLOSE,
             "avgPrice": PRICE_CLOSE, "price": PRICE_CLOSE},
        ]
        return {
            "order": FetchResult(source="order", ok=True, rows=rows),
            "position": FetchResult(source="position", ok=True, rows=[]),
            "detail": FetchResult(source="detail", ok=True, rows=[{"aumAmount": AUM}]),
        }

    def check_health(self):
        return {"source_healthy": True, "source_reason": "", "leader_idle": False,
                "leader_idle_hours": 0}


def _run_and_capture():
    d = _daemon_with_prior_position()
    d.source = FakeSource()  # type: ignore

    captured: list = []
    d._buffer_digest = lambda events: captured.extend(events.values())  # type: ignore

    d.run_round()
    return d, captured


def test_reduce_outcome_reports_clamped_qty_not_decision_qty():
    """减仓 clamp 后的真实成交量必须回填到邮件事件。

    旧实现：AccountOutcome 在 clamp 之前用 dec.qty 建好，clamp 只改 dec，
    邮件仍报 clamp 前的 1.1151 张 → 虚报 14 倍。
    """
    d, events = _run_and_capture()
    # 每笔成交各自一个事件（聚合发生在更下游的 digest 分组），按 action 取
    reduce_evs = [e for e in events if e.signal.action.startswith("REDUCE")]
    assert reduce_evs, f"应有减仓事件，实际 {[e.signal.action for e in events]}"

    ev = reduce_evs[0]
    reduce_out = [o for o in ev.outcomes if o.executed]
    assert reduce_out, "减仓应已执行"
    got = reduce_out[0].qty

    # 必须等于真实持仓上限，而不是 B2 映射出来的 1.11
    assert abs(got - MY_QTY) < 1e-9, (
        f"邮件报的量必须是 clamp 后的真实成交量 {MY_QTY}，实际 {got}"
    )
    assert got < 0.1, "1.1151 张是虚报值，不能出现在邮件里"

    # 名义也必须同步（≈301 USDT，不是 4227）
    notional = reduce_out[0].notional
    assert notional < 400, f"名义应与真实量一致（约 301），实际 {notional}"
    assert abs(notional - got * PRICE_REDUCE) < 1.0

    # 库里落的就是这个量，邮件与库必须一致
    with d.store._db() as c:
        row = c.execute(
            "SELECT filled_qty FROM exec_order WHERE client_order_id NOT LIKE 'seed%'"
        ).fetchone()
    assert row is not None and abs(float(row["filled_qty"]) - got) < 1e-9


def test_close_without_position_is_not_reported_as_approved():
    """持仓已被前一笔减仓打光，第二笔平仓必须显示未跟随 + 数量 0。

    旧实现：available<=0 时直接 continue，outcome 仍停在 approved=True 且
    带着一个不存在的数量 → 邮件说「已批准 · 1.1151 张」，实际一张没动。
    """
    _, events = _run_and_capture()
    close_evs = [e for e in events if e.signal.action.startswith("CLOSE")]
    assert close_evs, f"应有平仓事件，实际 {[e.signal.action for e in events]}"

    close_outs = [o for e in close_evs for o in e.outcomes if not o.executed]
    assert close_outs, "第二笔平仓无持仓，必须出现在 outcome 里且标记未执行"
    for o in close_outs:
        assert o.approved is False, "无持仓被跳过，绝不能报「已批准」"
        assert o.qty == 0.0, f"未执行却报了数量 {o.qty}，会让人以为已平仓"
        assert o.notional == 0.0
        assert "无持仓" in (o.reason or ""), "原因要写明，便于收件人判断"


def test_no_phantom_exec_order_for_close():
    """第二笔平仓不得在 exec_order 里留下任何成交记录。"""
    d, _ = _run_and_capture()
    with d.store._db() as c:
        n = c.execute(
            "SELECT count(*) FROM exec_order WHERE client_order_id NOT LIKE 'seed%'"
        ).fetchone()[0]
    assert n == 1, f"只有减仓成交 1 笔，实际 {n} 笔（多出的是幽灵成交）"
