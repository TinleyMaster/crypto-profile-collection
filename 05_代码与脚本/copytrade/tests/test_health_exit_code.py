"""--health 退出码三态回归（2026-12-02）。

服务端部署后发现的两个缺口之一：check_health() 算出 gap_detected 并输出，
但 run_health() 退出码只看 source_healthy ⇒ 真出现缺口时仍返回 0，cron/watchdog 不响。
本测试锁死三态契约：
  0 = 健康或交易员静默（常态）
  1 = 数据源故障
  2 = 数据缺口（catchup 未接上基线）

另锁死语义隔离：gap 不得判成 source 故障（两者告警优先级不同，用不同码分流）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from store import Store  # noqa: E402

import pytest  # noqa: E402


class _FakeSource:
    def __init__(self, healthy: bool, gap: bool = False):
        self.healthy = healthy
        self.gap = gap

    def check_health(self):
        return {"source_healthy": self.healthy,
                "source_reason": "" if self.healthy else "测试故障",
                "leader_idle": True, "leader_idle_hours": 30.0,
                "gap_detected": self.gap, "gap_detail": ""}


def _daemon(tmp_path: Path, healthy: bool, gap: bool) -> CopyTradeDaemon:
    cfg = Config(mode="paper")
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path)
    d.source = _FakeSource(healthy, gap)
    return d


def test_exit_code_zero_when_healthy(tmp_path, capsys):
    assert _daemon(tmp_path, healthy=True, gap=False).run_health() == 0


def test_exit_code_zero_when_leader_idle_but_healthy(tmp_path):
    """交易员静默是常态，绝不因 idle=True 告警（双时钟分离）。"""
    assert _daemon(tmp_path, healthy=True, gap=False).run_health() == 0


def test_exit_code_one_when_source_unhealthy(tmp_path):
    assert _daemon(tmp_path, healthy=False, gap=False).run_health() == 1


def test_exit_code_two_when_gap_detected(tmp_path):
    """核心回归：缺口必须返回非 0，否则 cron 不会告警。"""
    assert _daemon(tmp_path, healthy=True, gap=True).run_health() == 2


def test_source_fault_takes_priority_over_gap(tmp_path):
    """两者同时发生时返回 1（数据源故障优先级更高），但 gap 仍可从 JSON 读到。"""
    assert _daemon(tmp_path, healthy=False, gap=True).run_health() == 1


def test_health_json_still_exposes_gap_field(tmp_path, capsys):
    _daemon(tmp_path, healthy=True, gap=True).run_health()
    out = capsys.readouterr().out
    assert '"gap_detected": true' in out, "退出码之外仍要在 JSON 暴露 gap_detected"
