"""bootstrap 分页完整性回归——锁死 696 条只回填 264/582 的提前终止坑。

旧逻辑两个提前 break：
  1) len(all_rows) >= total —— total 口径不明（可能是当前页 filtered 数），
     第一页 total 偏小就永远拉不到更早历史；
  2) indexValue == cursor 单次就停 —— 接口抖动返回同一游标也会漏。
新逻辑：连续 2 页无新增 / 连续 2 次游标停滞才停；total 只做参考，
       并落诊断到 meta 供服务端核验。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
import source as source_mod  # noqa: E402
from source import BinanceCopySource, FetchResult  # noqa: E402
from store import Store  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_pagination_sleep(monkeypatch):
    """分页翻页节流 3s 在测试里跳掉，避免单测空等。"""
    monkeypatch.setattr(source_mod.time, "sleep", lambda *_: None)


def _row(i: int) -> dict:
    return {
        "symbol": "BTCUSDT", "side": "BUY", "positionSide": "LONG",
        "executedQty": 0.01 + i, "avgPrice": 60000.0, "totalPnl": 0,
        "orderTime": 1700000000000 + i, "orderUpdateTime": 1700000000000 + i,
    }


def _make_source(tmp_path: Path, pages: list[dict], cfg: Config):
    """pages: 每页 {'rows': [...], 'total': int, 'cursor': str|None}。"""
    src = BinanceCopySource(cfg, Store(base_dir=tmp_path), logger=lambda m: None)
    calls = {"n": 0}

    def fake(name, endpoint, body, params):
        i = calls["n"]
        calls["n"] += 1
        if i >= len(pages):
            p = pages[-1]
        else:
            p = pages[i]
        payload = {"code": "000000", "data": {
            "orderList": p["rows"], "total": p["total"],
            **({"indexValue": p["cursor"]} if p.get("cursor") else {}),
        }}
        return FetchResult(source=name, ok=True, raw=payload, http_status=200), payload

    src._request_once = fake
    return src


def test_total_smaller_than_history_does_not_stop_early(tmp_path):
    """核心回归：total 报 30 但历史有 3 页 × 30 条，旧逻辑第一页就停。"""
    pages = [
        {"rows": [_row(i) for i in range(30)], "total": 30, "cursor": "300"},
        {"rows": [_row(30 + i) for i in range(30)], "total": 30, "cursor": "200"},
        {"rows": [_row(60 + i) for i in range(30)], "total": 30, "cursor": "100"},
        {"rows": [], "total": 30, "cursor": None},  # 空页到底
    ]
    cfg = Config(bootstrap_max_pages=10)
    src = _make_source(tmp_path, pages, cfg)
    out = src._fetch_with_retry("order", cfg.endpoint_order, src._parse_order, bootstrap=True)
    assert out.ok
    assert len(out.rows) == 90, f"应拉全 90 条，旧逻辑只会 {len(out.rows)} 条"
    assert out.raw["_bootstrap_pages"] == 4
    assert out.raw["_bootstrap_total_seen"] == 30  # total 只作参考
    assert not out.raw["_bootstrap_reached_cap"]


def test_single_cursor_stall_does_not_stop(tmp_path):
    """游标偶发重复一次（接口抖动）不应终止；连续 2 次才停。"""
    pages = [
        {"rows": [_row(0), _row(1)], "total": 4, "cursor": "10"},
        {"rows": [_row(1), _row(2)], "total": 4, "cursor": "10"},  # 游标重复，但有新行
        {"rows": [_row(3)], "total": 4, "cursor": "5"},
        {"rows": [_row(3)], "total": 4, "cursor": "5"},  # 连续 2 次停滞
        {"rows": [], "total": 4, "cursor": None},  # 兜底空页
    ]
    cfg = Config(bootstrap_max_pages=10)
    src = _make_source(tmp_path, pages, cfg)
    out = src._fetch_with_retry("order", cfg.endpoint_order, src._parse_order, bootstrap=True)
    assert len(out.rows) == 4, "游标单次重复不应漏掉第 3/4 条"
    assert out.raw["_bootstrap_pages"] == 5


def test_reached_cap_is_flagged(tmp_path):
    """触及页数上限必须显式标记，服务端才知道历史可能不全。"""
    pages = [{"rows": [_row(i * 10 + j) for j in range(10)],
              "total": 1000, "cursor": str(1000 - i * 10)} for i in range(3)]
    cfg = Config(bootstrap_max_pages=3)
    src = _make_source(tmp_path, pages, cfg)
    out = src._fetch_with_retry("order", cfg.endpoint_order, src._parse_order, bootstrap=True)
    assert out.raw["_bootstrap_reached_cap"] is True
    assert out.raw["_bootstrap_pages"] == 3


def test_force_bootstrap_ignores_done_flag(tmp_path):
    """CT_FORCE_BOOTSTRAP=1 必须忽略 bootstrap_done，否则缺口无法修复。"""
    store = Store(base_dir=tmp_path)
    store.set_meta("bootstrap_done", "1")

    cfg = Config(mode="paper")
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path)
    assert d.bootstrapped is True

    cfg2 = Config(mode="paper", force_bootstrap=True)
    d2 = CopyTradeDaemon(cfg2, log=lambda m: None, base_dir=tmp_path)
    assert d2.bootstrapped is False, "force_bootstrap 必须重置为未回填状态"


def test_bootstrap_diag_persisted_to_meta(tmp_path):
    """分页诊断要落 meta，服务端 SELECT 即可核验，不必翻日志。"""
    cfg = Config(mode="paper")
    store = Store(base_dir=tmp_path)

    class FakeSrc:
        def fetch_all(self, bootstrap=False):
            return {"order": FetchResult(source="order", ok=True, rows=[_row(0)],
                    raw={"_bootstrap_pages": 7, "_bootstrap_total_seen": 696,
                         "_bootstrap_unique": 582, "_bootstrap_reached_cap": True,
                         "_bootstrap_page_log": [{"page": 1, "rows": 100}]},
                    http_status=200),
                    "position": FetchResult(source="position", ok=True, rows=[], http_status=200),
                    "detail": FetchResult(source="detail", ok=True, rows=[], http_status=200)}

        def check_health(self):
            return {"source_healthy": True, "source_reason": "", "leader_idle": False,
                    "leader_idle_hours": 0.0}

    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path)
    d.source = FakeSrc()
    d.run_round()
    assert store.get_meta("bootstrap_pages") == "7"
    assert store.get_meta("bootstrap_total_seen") == "696"
    assert store.get_meta("bootstrap_reached_cap") == "True"
    assert json.loads(store.get_meta("bootstrap_page_log"))[0]["page"] == 1
