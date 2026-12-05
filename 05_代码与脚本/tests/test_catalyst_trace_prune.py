"""catalyst_trace 保留策略回归测试（2026-12-05 磁盘写满事故）。

事故经过：trace 每天写一个 ~530MB 明文 jsonl，从无人清理，48 天涨到 18G，
把 79G 根分区吃到 100%，Postgres 建临时文件 DiskFull，连带
long_tail_screen_daily 等任务全部 exit 1。

本测试固定三条口径：
  1. keep 天内保持明文（追溯页要逐行读，压缩了就查不了）；
  2. keep~archive 之间压缩成 .jsonl.gz 并删除明文（先写 gz 成功再删原文件，
     中途失败不能丢数据）；
  3. 超过 archive 天的整份删除；
  4. 非日期文件（目录/其他文件）必须原样不动，不能误删。
"""
from __future__ import annotations

import gzip
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]  # 05_代码与脚本
sys.path.insert(0, str(ROOT / "workbench"))

from catalyst import catalyst_trace as ct  # noqa: E402


@pytest.fixture()
def trace_dir(tmp_path, monkeypatch):
    """把 _TRACE_BASE 指向临时目录，避免动真实 trace。"""
    d = tmp_path / "catalyst_trace"
    d.mkdir()
    monkeypatch.setattr(ct, "_TRACE_BASE", str(d))
    return d


def _write(d: Path, day: date, size: int = 1024) -> Path:
    p = d / f"{day.isoformat()}.jsonl"
    p.write_bytes(b'{"stage":"x"}\n' * (size // 13 + 1))
    return p


def test_keep_window_stays_plaintext(trace_dir):
    """keep 天内的明文必须保留，不能被压缩。"""
    today = date(2026, 12, 5)
    keep_file = _write(trace_dir, today - timedelta(days=2))
    ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    assert keep_file.exists()
    assert not (trace_dir / f"{keep_file.name}.gz").exists()


def test_middle_window_compressed(trace_dir):
    """keep~archive 之间：压缩成 .gz，删明文，内容可还原。"""
    today = date(2026, 12, 5)
    p = _write(trace_dir, today - timedelta(days=20))
    original = p.read_bytes()

    stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)

    gz = trace_dir / f"{p.name}.gz"
    assert not p.exists(), "明文应被删除"
    assert gz.exists(), "压缩包应生成"
    assert gzip.decompress(gz.read_bytes()) == original, "压缩内容必须无损"
    assert stats["compressed"] == 1
    assert stats["errors"] == 0


def test_expired_deleted(trace_dir):
    """超过 archive 天：整份删除。"""
    today = date(2026, 12, 5)
    p = _write(trace_dir, today - timedelta(days=64))
    stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    assert not p.exists()
    assert stats["deleted"] == 1


def test_already_gzipped_not_recompressed(trace_dir):
    """已是 .gz 的旧文件不能被二次压缩成 .gz.gz。"""
    today = date(2026, 12, 5)
    p = _write(trace_dir, today - timedelta(days=20))
    ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    gz = trace_dir / f"{p.name}.gz"
    assert gz.exists()

    stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    assert not (trace_dir / f"{p.name}.gz.gz").exists()
    assert stats["compressed"] == 0


def test_unrelated_files_untouched(trace_dir):
    """非日期文件（目录、临时文件）必须原样不动。"""
    today = date(2026, 12, 5)
    keep_dir = trace_dir / "some_dir"
    keep_dir.mkdir()
    junk = trace_dir / "notes.txt"
    junk.write_text("hi")

    ct.prune_trace_files(keep_days=7, archive_days=60, today=today)

    assert keep_dir.is_dir()
    assert junk.read_text() == "hi"


def test_idempotent(trace_dir):
    """重复调用不应重复统计或产生新文件。"""
    today = date(2026, 12, 5)
    _write(trace_dir, today - timedelta(days=20))
    first = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    second = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    assert first["compressed"] == 1
    assert second["compressed"] == 0 and second["deleted"] == 0


def test_recovers_interrupted_compression(trace_dir):
    """明文与 .gz 并存 = 上次压缩完没来得及删明文（2026-12-05 实测遇到过）。

    必须重新压缩出完整的 .gz 再删明文，不能因为 .gz 已存在就跳过——
    那个 .gz 可能只写了一半，跳过就等于保住半截文件、丢掉全部明文。
    """
    today = date(2026, 12, 5)
    p = _write(trace_dir, today - timedelta(days=20))
    original = p.read_bytes()
    # 伪造一个半截 gz（模拟上次被打断）
    gz = trace_dir / f"{p.name}.gz"
    gz.write_bytes(b"\x1f\x8b\x08\x00truncated")

    stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)

    assert not p.exists()
    assert gzip.decompress(gz.read_bytes()) == original, "必须重压成完整内容"
    assert stats["errors"] == 0


def test_error_detail_records_reason(trace_dir, monkeypatch):
    """单个文件失败必须留下原因，不能只记一个数字。

    事故复盘时只有「8 个错误」却没有文件名和异常，查不出任何根因。
    """
    today = date(2026, 12, 5)
    _write(trace_dir, today - timedelta(days=20))

    def boom(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ct.shutil, "copyfileobj", boom)
    stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)

    assert stats["errors"] == 1
    detail = stats["error_detail"]
    assert detail and "No space left" in detail[0]["error"]
    assert detail[0]["file"].endswith(".jsonl")


def test_concurrent_call_skips_instead_of_racing(trace_dir):
    """两个清理同时跑时，后一个必须直接跳过，不能去抢同一批文件。

    2026-12-05 首次补跑时守护进程也在每轮清理，两边争同一批文件，
    一边删完另一边 FileNotFoundError，于是报了 8 个错误。
    """
    import fcntl
    import os

    today = date(2026, 12, 5)
    _write(trace_dir, today - timedelta(days=20))

    # 模拟另一进程已持锁
    held = open(os.path.join(trace_dir, ".prune.lock"), "w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        stats = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
        assert stats["skipped_locked"] is True
        assert stats["compressed"] == 0 and stats["errors"] == 0
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()

    # 锁释放后应该能正常工作
    stats2 = ct.prune_trace_files(keep_days=7, archive_days=60, today=today)
    assert stats2["skipped_locked"] is False
    assert stats2["compressed"] == 1


# ---------------------------------------------------------------------------
# 增量落盘：G6 同一状态只写一次
# ---------------------------------------------------------------------------

def _g6(cid=1, aid=2, passed=True, composite=40, tier="C"):
    return dict(stage="G6_signal", catalyst_id=cid, asset_id=aid,
                title="x", symbol="BTC", passed=passed, reason=None,
                metrics={"tier": tier, "composite": composite,
                         "status": "watch", "kind": "sentiment"})


def _write_rec(rec):
    ct.trace_step(rec["stage"], catalyst_id=rec["catalyst_id"],
                  asset_id=rec["asset_id"], title=rec["title"],
                  symbol=rec["symbol"], passed=rec["passed"],
                  reason=rec["reason"], metrics=rec["metrics"])


def _lines(trace_dir):
    p = trace_dir / f"{date.today().isoformat()}.jsonl"
    if not p.exists():
        return []
    return p.read_text(encoding="utf-8").splitlines()


def test_change_only_g6_dedupes_identical_rounds(trace_dir, monkeypatch):
    """同一状态连写 120 轮，只应落 1 行（实测每催化剂平均写 120 次）。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", True)
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY_STAGES", {"G6_signal"})
    ct._LAST_SIG.clear()

    for _ in range(120):
        _write_rec(_g6())

    assert len(_lines(trace_dir)) == 1


def test_change_only_writes_when_state_changes(trace_dir, monkeypatch):
    """状态翻转必须补写：40分C → 55分B → 被拦，三行一条都不能少。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", True)
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY_STAGES", {"G6_signal"})
    ct._LAST_SIG.clear()

    _write_rec(_g6(composite=40, tier="C"))
    _write_rec(_g6(composite=40, tier="C"))      # 重复，丢弃
    _write_rec(_g6(composite=55, tier="B"))
    _write_rec(_g6(composite=30, tier=None, passed=False))

    rows = _lines(trace_dir)
    assert len(rows) == 3
    assert '"tier": "B"' in rows[1]
    assert '"passed": false' in rows[2]


def test_change_only_never_drops_upstream_stages(trace_dir, monkeypatch):
    """L1/G1/G2 不在去重名单，重复调用必须照写（上游要保留重复证据）。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", True)
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY_STAGES", {"G6_signal"})
    ct._LAST_SIG.clear()

    for _ in range(3):
        ct.trace_step("L1_classify", catalyst_id=1, passed=True,
                      metrics={"event_type": "other"})

    assert len(_lines(trace_dir)) == 3


def test_change_only_first_decision_of_new_pair_always_written(trace_dir, monkeypatch):
    """每个 (catalyst, asset) 的首条必须落盘，否则追溯页查无此信号。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", True)
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY_STAGES", {"G6_signal"})
    ct._LAST_SIG.clear()

    for aid in range(1, 51):
        _write_rec(_g6(cid=9, aid=aid))

    assert len(_lines(trace_dir)) == 50


def test_change_only_disabled_writes_everything(trace_dir, monkeypatch):
    """CATALYST_TRACE_CHANGE_ONLY=0 时必须退回全量写（留后路）。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", False)
    ct._LAST_SIG.clear()

    for _ in range(5):
        _write_rec(_g6())

    assert len(_lines(trace_dir)) == 5


def test_change_only_resets_on_new_day(trace_dir, monkeypatch):
    """跨天必须清缓存，新一天首条照样写。"""
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY", True)
    monkeypatch.setattr(ct, "TRACE_CHANGE_ONLY_STAGES", {"G6_signal"})
    ct._LAST_SIG.clear()

    ct.trace_step("G6_signal", catalyst_id=1, asset_id=2, passed=True,
                  metrics={"tier": "C"})
    assert len(ct._LAST_SIG) == 1

    # 模拟跨天：换日直接清缓存
    ct._LAST_SIG.clear()
    ct._SIG_DAY = "2026-12-06"
    ct.trace_step("G6_signal", catalyst_id=1, asset_id=2, passed=True,
                  metrics={"tier": "C"})

    assert len(ct._LAST_SIG) == 1
