"""停机漏采 catchup + _dedup_key 显式来源分支回归（2026-12-02）。

锁死三件事：
  1. 热运行 max_pages=1 停机 >27min 会永久漏采 → 启动时 catchup 用 indexValue
     往历史翻，碰到本地已有成交时间戳即停（无缺口时第一页就停，不浪费 API）。
  2. catchup 补进来的单只落库 + 整体重建镜像，绝不逐条 sm.process（到手顺序
     新→旧，倒序会把平仓误判成开仓）。
  3. _dedup_key 显式按 source 分支：order 行即使带 positionId 也不撞 pos: 键；
     键格式与历史库完全一致（不加前缀，否则 1013 条全重复入库）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
import source as source_mod  # noqa: E402
from source import BinanceCopySource, FetchResult, _dedup_key  # noqa: E402
from store import Store  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(source_mod.time, "sleep", lambda *_: None)


def _row(ts: int, symbol: str = "BTCUSDT", side: str = "BUY") -> dict:
    return {
        "orderTime": ts, "orderUpdateTime": ts, "symbol": symbol,
        "side": side, "positionSide": "LONG", "executedQty": 0.01,
        "avgPrice": 60000.0, "totalPnl": 0,
    }


def _make_source(tmp_path: Path, pages: list[list[dict]], cfg: Config):
    """pages: 每页 rows 列表；游标按页序递减。"""
    src = BinanceCopySource(cfg, Store(base_dir=tmp_path), logger=lambda m: None)
    calls = {"n": 0}

    def fake(name, endpoint, body, params):
        i = min(calls["n"], len(pages) - 1)
        calls["n"] += 1
        rows = pages[i]
        payload = {"code": "000000", "data": {
            "orderList": rows, "total": 1000,
            "indexValue": str(1000 - i * 100) if i < len(pages) - 1 else None,
        }}
        return FetchResult(source=name, ok=True, raw=payload, http_status=200), payload

    src._request_once = fake
    src.calls = calls
    return src


# ---------- _dedup_key 显式来源 ----------

def test_order_row_with_position_id_does_not_collide_with_position_key():
    """P2 核心：bapi 若给 order 行加了 positionId，也不得吞进 pos: 命名空间。"""
    row = _row(1700000000000)
    row["positionId"] = "123456789"  # 假设私有接口哪天加了这个字段
    assert _dedup_key(row, "order") == (
        "1700000000000|BTCUSDT|BUY|LONG|0.01|60000.0|1700000000000|0"
    )
    assert _dedup_key(row, "order") != _dedup_key(row, "position")
    assert _dedup_key(row, "position") == "pos:123456789"


def test_same_ms_same_qty_different_price_distinct_keys():
    """2026-12-27 回归：同毫秒同量不同价的两笔成交必须分开去重（ETH 平仓 5→4 事故）。"""
    a = {"orderTime": 1798134821617, "orderUpdateTime": 1798134821619,
         "symbol": "ETHUSDT", "side": "SELL", "positionSide": "LONG",
         "executedQty": 1000.0, "avgPrice": 1569.5169, "totalPnl": 64901.6}
    b = dict(a, orderUpdateTime=1798134821621, avgPrice=1568.74969,
             totalPnl=64134.4)
    assert _dedup_key(a, "order") != _dedup_key(b, "order")
    assert _dedup_key(a, "order") != _dedup_key(b, "order") or a == b
    # 同一笔重放（字段全同）仍须同键
    assert _dedup_key(a, "order") == _dedup_key(dict(a), "order")


def test_order_key_contains_price_and_update_time_fields():
    row = _row(1700000000000, "ETHUSDT", "SELL")
    assert _dedup_key(row, "order") == (
        "1700000000000|ETHUSDT|SELL|LONG|0.01|60000.0|1700000000000|0"
    )
    assert _dedup_key(row) == _dedup_key(row, "order")  # 旧单参调用兼容


def test_raw_order_keys_migrated_to_v2(tmp_path):
    """旧库 v1 键在 Store 初始化时一次性迁移到 v2，且不丢行。"""
    st = Store(base_dir=tmp_path)
    row = _row(1700000000000, "ETHUSDT", "SELL")
    v1 = "1700000000000|ETHUSDT|SELL|LONG|0.01"
    with st._db() as c:
        c.execute("DELETE FROM meta WHERE key='raw_order_key_v2'")
        c.execute(
            "INSERT INTO raw_order(dedup_key,payload,order_time,symbol,fetched_at) "
            "VALUES(?,?,?,?,datetime('now'))",
            (v1, json.dumps(row), row["orderTime"], row["symbol"]),
        )
    st2 = Store(base_dir=tmp_path)
    keys = [r["dedup_key"] for r in st2.iter_new_raw_orders()]
    assert keys == [_dedup_key(row, "order")]
    assert st2.count_raw_orders() == 1


def test_position_row_without_id_uses_fallback_not_order_key():
    """position 行缺 positionId 是接口异常，绝不能退化成 order 空键（会再塌缩）。"""
    row = {"symbol": "BTCUSDT", "side": "Short", "opened": "2026-12-01 03:19",
           "closed": "2026-12-01 15:36", "closedVolume": 67336784}
    k = _dedup_key(row, "position")
    assert k.startswith("pos!:")
    assert _dedup_key({**row, "closedVolume": 1}, "position") != k


# ---------- catchup 行为 ----------

def test_catchup_stops_when_page_oldest_reaches_baseline(tmp_path):
    """无缺口场景：第一页最早成交已 <= 基线 → 只翻 1 页。"""
    baseline = 1700000000000
    pages = [
        [_row(baseline - 1000), _row(baseline + 1000)],  # 最早 <= 基线，接上
        [_row(baseline - 5000)],  # 不该被翻到
    ]
    cfg = Config(catchup_max_pages=20)
    src = _make_source(tmp_path, pages, cfg)
    res = src.fetch_catchup(baseline)
    assert res.ok
    assert src.calls["n"] == 1, "接上基线后不该继续翻页"
    assert res.raw["_catchup_hit_baseline"] is True
    assert res.raw["_catchup_pages"] == 1


def test_catchup_walks_back_until_baseline(tmp_path):
    """有缺口：翻 3 页才碰到基线，全部拿到。"""
    baseline = 1700000000000
    pages = [
        [_row(baseline + 5000), _row(baseline + 4000)],
        [_row(baseline + 3000), _row(baseline + 2000)],
        [_row(baseline + 1000), _row(baseline - 100)],  # 接上
    ]
    cfg = Config(catchup_max_pages=20)
    src = _make_source(tmp_path, pages, cfg)
    res = src.fetch_catchup(baseline)
    assert src.calls["n"] == 3
    assert len(res.rows) == 6
    assert res.raw["_catchup_hit_baseline"] is True


def test_catchup_reached_cap_flags_gap(tmp_path):
    """翻到页数上限仍未接上基线 → gap_detected=True，供 watchdog 告警。"""
    baseline = 1700000000000
    pages = [[_row(baseline + 10000 + i)] for i in range(3)]
    cfg = Config(catchup_max_pages=3)
    src = _make_source(tmp_path, pages, cfg)
    res = src.fetch_catchup(baseline)
    assert src.calls["n"] == 3
    assert res.raw["_catchup_hit_baseline"] is False
    assert res.raw["_catchup_reached_cap"] is True


def test_daemon_catchup_persists_rows_and_meta_without_signal(tmp_path):
    """daemon 启动 catchup：落库 + meta 留痕，不产生 any 执行信号。"""
    store = Store(base_dir=tmp_path)
    store.set_meta("bootstrap_done", "1")
    baseline = 1700000000000
    store.insert_raw_order(
        _dedup_key(_row(baseline), "order"), _row(baseline), baseline, "BTCUSDT")

    class FakeSrc:
        def __init__(self):
            self.rows = [_row(baseline + 2000), _row(baseline + 1000)]

        def fetch_catchup(self, until_ts):
            return FetchResult(
                source="order", ok=True, rows=self.rows,
                raw={"_catchup_pages": 2, "_catchup_unique": 2,
                     "_catchup_until": until_ts, "_catchup_hit_baseline": True},
                http_status=200)

        def fetch_all(self, bootstrap=False):
            return {"order": FetchResult(source="order", ok=True, rows=[], http_status=200),
                    "position": FetchResult(source="position", ok=True, rows=[], http_status=200),
                    "detail": FetchResult(source="detail", ok=True, rows=[], http_status=200)}

        def check_health(self):
            return {"source_healthy": True, "source_reason": "", "leader_idle": False,
                    "leader_idle_hours": 0.0}

    cfg = Config(mode="paper")
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path)
    d.source = FakeSrc()
    d.run_round()

    assert store.count_raw_orders() == 3, "补采 2 条 + 原有 1 条"
    assert store.get_meta("catchup_hit_baseline") == "True"
    assert store.get_meta("catchup_gap_detected") == "False"
    assert store.get_meta("catchup_new_rows") == "2"
    # 只补历史不下单：raw_order 落了，但 follow_signal 不该有开仓信号
    assert store.signal_status_counts() == {}, "catchup 不得生成执行信号"


def test_daemon_catchup_runs_only_once(tmp_path):
    """catchup 只在首轮跑一次，轮询不重复翻页刷 API。"""
    store = Store(base_dir=tmp_path)
    store.set_meta("bootstrap_done", "1")
    baseline = 1700000000000
    store.insert_raw_order(
        _dedup_key(_row(baseline), "order"), _row(baseline), baseline, "BTCUSDT")

    class FakeSrc:
        calls = 0

        def fetch_catchup(self, until_ts):
            self.calls += 1
            return FetchResult(source="order", ok=True, rows=[],
                               raw={"_catchup_pages": 1, "_catchup_hit_baseline": True,
                                    "_catchup_unique": 0, "_catchup_until": until_ts},
                               http_status=200)

        def fetch_all(self, bootstrap=False):
            return {"order": FetchResult(source="order", ok=True, rows=[], http_status=200),
                    "position": FetchResult(source="position", ok=True, rows=[], http_status=200),
                    "detail": FetchResult(source="detail", ok=True, rows=[], http_status=200)}

        def check_health(self):
            return {"source_healthy": True, "source_reason": "", "leader_idle": False,
                    "leader_idle_hours": 0.0}

    cfg = Config(mode="paper")
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path)
    src = FakeSrc()
    d.source = src
    d.run_round()
    d.run_round()
    assert src.calls == 1


def test_health_exposes_gap_detected(tmp_path):
    """watchdog 能读到 gap_detected，且不误伤 source_healthy。"""
    from datetime import datetime, timezone
    store = Store(base_dir=tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    store.mark_fetch_success("order", has_data=True, last_trade_at=now)
    store.set_meta("catchup_gap_detected", "True")
    src = BinanceCopySource(Config(), store, logger=lambda m: None)
    h = src.check_health()
    assert h["gap_detected"] is True
    assert h["source_healthy"] is True, "缺口告警不得判成数据源故障"
