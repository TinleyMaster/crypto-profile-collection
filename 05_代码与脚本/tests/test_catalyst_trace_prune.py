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
