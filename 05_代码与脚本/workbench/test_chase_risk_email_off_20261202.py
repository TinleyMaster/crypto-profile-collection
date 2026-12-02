#!/usr/bin/env python3
"""追涨风险告警 · 关闭邮件推送守卫（2026-12-02）。

运行：pytest workbench/test_chase_risk_email_off_20261202.py -q

覆盖：
  C1 scheduler 的 chase_risk 任务仍带 --apply（数据继续落库）
  C2 scheduler 的 chase_risk 任务带 --dry-run-email（跳过发信）
  C3 脚本执行顺序：落库 → dry-run-email 提前 return → notifier.send
  C4 6h 冷却只依赖 alert_ts，与 emailed_at 无关（停邮件不影响去重）
"""
from __future__ import annotations

from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
_SCHEDULER = _HERE / "scheduler.py"
_SCAN = _CODE_ROOT / "scripts" / "bin" / "scan_chase_risk.py"


def _chase_line() -> str:
    src = _SCHEDULER.read_text(encoding="utf-8")
    lines = [ln for ln in src.splitlines() if '"chase_risk"' in ln]
    assert len(lines) == 1, f"chase_risk 调度项应恰好 1 条，实际 {len(lines)}"
    return lines[0]


def _scan_src() -> str:
    return _SCAN.read_text(encoding="utf-8")


def test_c1_apply_kept_for_persistence():
    """必须保留 --apply，否则连 biz.scan_chase_risk 都不写了。"""
    assert "--apply" in _chase_line()


def test_c2_dry_run_email_added():
    """--dry-run-email 是关闭推送的开关。"""
    assert "--dry-run-email" in _chase_line()


def test_c3_order_insert_then_skip_send():
    src = _scan_src()
    insert = src.index("INSERT INTO biz.scan_chase_risk")
    dry = src.index("if args.dry_run_email:")
    send = src.index("notifier.send(")
    assert insert < dry < send, "顺序必须是：落库 → dry-run 提前返回 → 发信"


def test_c4_cooldown_independent_of_email():
    src = _scan_src()
    recent = src[src.index("def recent_alerts"):src.index("def scan(")]
    assert "emailed_at" not in recent, "冷却不能依赖 emailed_at，否则停邮件会导致重复告警"
    assert "alert_ts" in recent
