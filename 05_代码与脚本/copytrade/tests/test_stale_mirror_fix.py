"""回归：热运行成交乱序 + mirror_position 状态硬编码（2026-12-03）。

用户反馈「ANT 开仓被显示成 ADD_SHORT、部分操作没更新」。本地源码取证：
  A. daemon.run_round 增量分支直接 for r in order.rows 处理，而 bapi 到手顺序是
     【新→旧】（source.py 注释明确）。catchup / _rebuild_state 两处都显式按
     orderTime 升序处理，唯独热运行分支漏了 —— 同一轮里同品种「平仓+再开仓」
     会被倒序处理：先开后平 → 开仓误判 ADD、平仓误判 REDUCE（镜像最终碰巧对，
     但动作语义全错，邮件/信号/前端都跟着错）。
  B. 每日对账分支 upsert_mirror(..., "open") 硬编码，net_qty=0 仍写 open；
     且只在当日首次对账且有 position.rows 时写一次，之后当天不再同步。

本文件先锁死现象（未修时红），修完转绿。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from source import FetchResult, _dedup_key  # noqa: E402
from store import Store  # noqa: E402


def _order(ts: int, side: str, qty: float, pnl: float = 0) -> dict:
    return {
        "orderTime": ts, "orderUpdateTime": ts, "symbol": "ANTUSDT",
        "side": side, "positionSide": "SHORT", "executedQty": qty,
        "avgPrice": 100.0, "totalPnl": pnl,
    }


class _FakeSource:
    """热运行一轮：order 按 bapi 真实顺序（新→旧）返回；catchup 无缺口。"""

    def __init__(self, order_rows: list[dict], position_rows: list[dict] | None = None):
        self.order_rows = order_rows
        self.position_rows = position_rows or []

    def fetch_all(self, bootstrap=False):
        return {
            "order": FetchResult(source="order", ok=True, rows=self.order_rows, http_status=200),
            "position": FetchResult(source="position", ok=True,
                                    rows=self.position_rows, http_status=200),
            "detail": FetchResult(source="detail", ok=True, rows=[{"aumAmount": 10000}],
                                  http_status=200),
        }

    def fetch_catchup(self, until_ts):
        return FetchResult(source="order", ok=True, rows=[],
                           raw={"_catchup_pages": 1, "_catchup_hit_baseline": True})

    def check_health(self):
        return {"source_healthy": True, "source_reason": "", "leader_idle": False,
                "leader_idle_hours": 0.0}


def _bootstrapped_daemon(tmp_path: Path, prior_rows: list[dict], source: _FakeSource,
                         notifier=None) -> CopyTradeDaemon:
    store = Store(base_dir=tmp_path)
    store.set_meta("bootstrap_done", "1")
    for r in prior_rows:
        store.insert_raw_order(_dedup_key(r, "order"), r, r["orderTime"], r["symbol"])
    # 注意：不能用 replay_mode=True（那会写 replay.sqlite，与这里的 Store 不是同一个库）
    cfg = Config(mode="paper")
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path, notifier=notifier)
    d.source = source
    return d


def test_hot_round_processes_orders_in_ascending_time(tmp_path):
    """同轮「旧平仓 + 新开仓」不得被倒序处理成 ADD/REDUCE。"""
    prior = [_order(1000, "SELL", 1.0)]           # 历史开空 1 张 → 镜像 -1
    # bapi 到手顺序：新→旧（先 3000 开空 0.5，后 2000 平空 1）
    incoming_new_first = [_order(3000, "SELL", 0.5), _order(2000, "BUY", 1.0, pnl=5.0)]
    d = _bootstrapped_daemon(tmp_path, prior, _FakeSource(incoming_new_first))
    assert abs(d.sm.get_mirror("ANTUSDT", "SHORT").net_qty + 1.0) < 1e-8

    d.run_round()

    with d.store._db() as c:
        acts = [r["action"] for r in c.execute(
            "SELECT action FROM follow_signal WHERE symbol='ANTUSDT' ORDER BY order_time"
        ).fetchall()]
    # 正确口径：按成交时间升序 → 先平仓、后开仓
    assert acts == ["CLOSE_SHORT", "OPEN_SHORT"], (
        f"成交被倒序处理：{acts}（开仓误判 ADD / 平仓误判 REDUCE 即此 bug）")
    assert abs(d.sm.get_mirror("ANTUSDT", "SHORT").net_qty + 0.5) < 1e-8


def test_mirror_status_reflects_flat_not_hardcoded_open(tmp_path):
    """net_qty=0 的仓位必须写 closed，不能硬编码 open。"""
    # position-history 一条已平仓记录（无实时净持仓字段 → reconcile 只返回提示，不改镜像）
    pos_rows = [{"positionId": "p1", "symbol": "ANTUSDT", "side": "Short",
                 "closedVolume": 1, "avgCost": 100.0}]
    d = _bootstrapped_daemon(tmp_path, [], _FakeSource([], pos_rows))
    # 制造一个净持仓为 0 的镜像条目（对称多空抵消）
    d.sm.get_mirror("ANTUSDT", "SHORT")
    d.run_round()

    m = d.store.get_mirror("ANTUSDT", "SHORT")
    assert m is not None, "对账后应把镜像写进 mirror_position"
    assert m["status"] == "closed", f"已平仓却写 {m['status']}"


def test_mirror_synced_every_round_not_only_first_reconcile_day(tmp_path):
    """当天已对账过一次后，后续轮次的新成交仍须同步镜像表。"""
    pos_rows = [{"positionId": "p1", "symbol": "ANTUSDT", "side": "Short",
                 "closedVolume": 1, "avgCost": 100.0}]
    d = _bootstrapped_daemon(tmp_path, [], _FakeSource([], pos_rows))
    d.sm.get_mirror("ANTUSDT", "SHORT")
    d.run_round()
    d.run_round()  # 同一天第二次：last_reconcile_day 已设置，旧代码不再写
    # 第二轮手工把镜像改成非零（模拟新成交），看是否落库
    d.sm.get_mirror("ANTUSDT", "SHORT").lots.append(
        __import__("state_machine").Lot(qty=-0.5, price=100.0, ts=3000))
    d.run_round()
    m = d.store.get_mirror("ANTUSDT", "SHORT")
    assert m is not None and abs(m["net_qty"] + 0.5) < 1e-8, (
        "镜像只在当日首次对账写一次，后续成交不会更新 mirror_position")
