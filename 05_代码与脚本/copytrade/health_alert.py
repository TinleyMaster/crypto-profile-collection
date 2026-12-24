#!/usr/bin/env python3
"""--health 三态退出码消费器：告警邮件 + 6h 去重 + 恢复清零.

部署方式（宿主机独立 cron，每 30 分钟）：
    docker exec crypto-app python /app/copytrade/health_alert.py

⚠️ 绝不能接进项目 scheduler / task_manager —— 那里把非 0 一律判「任务失败」
   并发管理员失败邮件（AGENTS.md deaf31f 的教训）。所以本脚本**自身恒以 0 退出**
   （仅自身异常才非 0），告警只靠邮件 + 日志表达，与 check_scan_freshness.py 同一契约。

退出码语义（取自 daemon.py --health，本脚本只消费、不重算）：
    0 = 健康 / 交易员静默 → 不发邮件，并清掉去重标记（下次故障可立即告警）
    1 = 数据源故障        → 立即处理
    2 = 数据缺口          → 择机人工补采

去重：notify_log(notify_key PRIMARY KEY)。键 = health_alert:<rc>，
      同一 rc 在 6h 内只发一封；rc=0 时整类清除，恢复后再次故障能立刻告警。
      （与 check_scan_freshness.py 的 6h 静默期同一思路，但不共用其表。）
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "data" / "copytrade.sqlite"
DEDUP_HOURS = 6
KIND = "health_alert"

RC_TITLE = {
    1: "数据源故障，立即处理",
    2: "历史数据缺口，择机补采",
}


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")


def run_health() -> tuple[int, dict | None, str]:
    """跑 daemon.py --health，拿 (rc, 解析后的 JSON, 原始输出)。"""
    proc = subprocess.run(
        [sys.executable, str(HERE / "daemon.py"), "--health"],
        cwd=str(HERE), capture_output=True, text=True, timeout=180,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    data = None
    start = out.find("{")
    if start >= 0:
        try:
            data = json.loads(out[start:out.rindex("}") + 1])
        except (ValueError, IndexError):
            data = None
    return proc.returncode, data, out.strip()


def _dedup_state(rc: int) -> str | None:
    """返回 6h 内同一 rc 上次告警时间；无则 None。"""
    if not DB_PATH.exists():
        return None
    with sqlite3.connect(DB_PATH, timeout=30) as c:
        row = c.execute(
            "SELECT created_at FROM notify_log WHERE notify_key=?",
            (f"{KIND}:{rc}",),
        ).fetchone()
    if not row:
        return None
    try:
        last = datetime.fromisoformat(row[0])
    except ValueError:
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - last < timedelta(hours=DEDUP_HOURS):
        return row[0]
    return None


def _mark(rc: int, detail: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH, timeout=30) as c:
        c.execute(
            "INSERT OR REPLACE INTO notify_log(notify_key,kind,status,detail,created_at)"
            " VALUES(?,?,?,?,?)",
            (f"{KIND}:{rc}", KIND, "sent", detail[:500], now),
        )
        c.commit()


def _clear_all() -> int:
    """rc=0 恢复：清掉全部 health_alert 去重行，让下次故障能立即告警。"""
    if not DB_PATH.exists():
        return 0
    with sqlite3.connect(DB_PATH, timeout=30) as c:
        cur = c.execute("DELETE FROM notify_log WHERE kind=?", (KIND,))
        c.commit()
        return cur.rowcount


def _send(rc: int, data: dict | None, raw: str) -> tuple[bool, str]:
    sys.path.insert(0, str(HERE))
    from notifier import _smtp_settings  # noqa: E402
    from crypto_research.clients.notifier import EmailNotifier  # noqa: E402

    s = _smtp_settings()
    n = EmailNotifier(s)
    title = RC_TITLE.get(rc, f"未知状态 rc={rc}")
    subject = f"[copytrade] 退出码={rc} {title}"

    fields = ""
    if data:
        for k in ("source_healthy", "source_reason", "consecutive_fail",
                  "last_success_fetch_at", "last_trade_at",
                  "leader_idle", "leader_idle_hours", "gap_detected", "gap_detail"):
            if k in data and data[k] not in (None, "", False):
                fields += f"<tr><td><b>{k}</b></td><td>{data[k]}</td></tr>"
    body = (
        f"<h3>copytrade --health 退出码 = {rc}（{title}）</h3>"
        f"<table border=1 cellpadding=6 cellspacing=0>{fields}</table>"
        f"<p>处置：{'数据源故障，需立即排查' if rc == 1 else '历史缺口，择机人工补采，不影响实时跟单'}</p>"
        f"<p style='color:#666'>6 小时内同一状态只发一封；恢复后自动清零。"
        f"原始输出：</p><pre>{raw[:2000]}</pre>"
    )
    return n.send(subject, body,
                  from_name="跟单健康告警",
                  to=(s.admin_email or s.smtp_to))


def main() -> int:
    dry = "--dry-run" in sys.argv
    try:
        rc, data, raw = run_health()
    except Exception as e:  # 自身异常：这是「脚本坏了」，不是业务状态
        _log(f"✗ 调用 --health 失败: {e}")
        return 1

    _log(f"--health rc={rc}")

    if rc == 0:
        cleared = 0 if dry else _clear_all()
        _log(f"健康/静默，不告警；清除去重标记 {cleared} 行")
        return 0

    prev = _dedup_state(rc)
    if prev:
        _log(f"rc={rc} 处于 {DEDUP_HOURS}h 静默期（上次 {prev}），跳过发送")
        return 0

    if dry:
        _log(f"[dry-run] 将发送告警 rc={rc}")
        return 0

    ok, msg = _send(rc, data, raw)
    _log(f"发送: ok={ok} {msg}")
    if ok:
        _mark(rc, msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
