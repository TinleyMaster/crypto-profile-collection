#!/usr/bin/env python3
"""MOUNT-GUARD-002 · 探针心跳看门狗（宿主机侧）。

补的是 MOUNT-GUARD-001 剩下的那个洞：
  mount_guard.py 每分钟跑，健康态写 /var/log/mount-guard.last，但**没有任何人读它**。
  cron 被删、python 崩、磁盘满写不进——三种情况下 mount_guard 从此闭嘴，
  而「什么都没发生」与「探针死了」在日志上完全同形，等于静默失效。

本脚本只回答一个问题：那个每分钟的探针，还在跑吗？
  - 心跳新鲜            → 清理告警去重行，退出 0
  - 心跳过旧/缺失        → 发运维邮件（6h 去重），退出 1
  - 自身异常            → 退出 2（不伪装成挂载故障）

刻意不做的事：不重启 cron、不修探针、不碰容器。与 001 同一契约——只观测告警。
"""
from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys

CONTAINER = "crypto-app"
NOTIFY_SCRIPT = "/app/scripts/bin/mount_guard_notify.py"
TASK_KEY = "mount_guard:heartbeat"
DEFAULT_HEARTBEAT = "/var/log/mount-guard.last"
# 探针每分钟一次；容忍 10 次连续缺席再告警，避免单次抖动误报
DEFAULT_MAX_AGE_SEC = 600


def run(cmd: list[str], timeout: int = 90) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as e:
        return 127, "", str(e)


def notify(args: list[str]) -> tuple[bool, str]:
    rc, out, err = run(["docker", "exec", CONTAINER, "python", NOTIFY_SCRIPT] + args)
    return rc == 0, (out + err).strip()


def heartbeat_age(path: str) -> tuple[float | None, str]:
    """返回 (秒数, 原始状态)。文件不存在返回 (None, 'missing')。"""
    if not os.path.exists(path):
        return None, "missing"
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = f.read().strip()
    except OSError as e:
        return None, f"unreadable: {e}"
    if not raw:
        return None, "empty"
    ts = raw.split()[0]
    try:
        dt = datetime.datetime.fromisoformat(ts)
    except ValueError:
        return None, f"unparsable: {raw[:40]}"
    if dt.tzinfo is None:
        dt = dt.astimezone()
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - dt.astimezone(datetime.timezone.utc)).total_seconds(), raw


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--heartbeat-file", default=DEFAULT_HEARTBEAT)
    ap.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE_SEC,
                    help="心跳超过该秒数即判定探针已死（默认 600）")
    ap.add_argument("--no-notify", action="store_true", help="只判定不发信（自测用）")
    ap.add_argument("--quiet", action="store_true", help="健康时不输出")
    a = ap.parse_args()

    def say(msg: str, always: bool = False) -> None:
        if always or not a.quiet:
            print(msg, flush=True)

    try:
        age, state = heartbeat_age(a.heartbeat_file)
    except Exception as e:  # noqa: BLE001
        print(f"[heartbeat] FATAL 自身异常：{type(e).__name__}: {e}", flush=True)
        return 2

    now = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

    if age is not None and age <= a.max_age:
        say(f"[heartbeat] OK {now} · 探针心跳 {int(age)}s 前（阈值 {a.max_age}s）")
        if not a.no_notify:
            ok, msg = notify(["--task", TASK_KEY, "--clear"])
            if not ok and "cleared" not in msg:
                say(f"[heartbeat] WARN 清除去重行失败：{msg}", True)
        return 0

    if age is None:
        detail = f"心跳文件不存在或不可解析（{state}）：{a.heartbeat_file}"
        age_txt = "无法确定"
    else:
        detail = (f"心跳已陈旧 {int(age)}s（阈值 {a.max_age}s）：{a.heartbeat_file}")
        age_txt = f"{int(age)}s"

    say(f"[heartbeat] 探针疑似已死 {now} · {detail}", True)

    if a.no_notify:
        say("[heartbeat] (--no-notify 模式，跳过发信)", True)
        return 1

    subject = "[告警] mount-guard 探针心跳停止"
    body = (
        f"<p><b>检测时间</b>：{now}</p>"
        f"<p><b>结论</b>：每分钟运行的 <code>ops/mount_guard.py</code> "
        f"已经不再写心跳，挂载丢失将<b>无人告警</b>。</p>"
        f"<p><b>心跳年龄</b>：{age_txt}</p>"
        f"<p><b>心跳文件</b>：<code>{a.heartbeat_file}</code></p>"
        f"<p><b>详情</b>：{detail}</p>"
        "<p><b>常见成因</b>：/etc/cron.d/mount-guard 被删或未加载、crond 未运行、"
        "python3 缺失、/var/log 不可写（磁盘满）。</p>"
        "<p><b>处置</b>：<code>systemctl status cron</code>、"
        "<code>ls -l /etc/cron.d/mount-guard</code>、"
        "<code>df -h /var/log</code>；修好后手动跑一次 "
        "<code>python3 ops/mount_guard.py</code> 确认心跳恢复。</p>"
        "<p>本告警 6 小时内不重复发送。</p>"
    )
    ok, msg = notify(["--task", TASK_KEY, "--subject", subject, "--body", body])
    say(f"[heartbeat] 告警发送：{'OK' if ok else 'FAILED'} {msg}", True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
