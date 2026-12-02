#!/usr/bin/env python3
"""MOUNT-GUARD-001 · 宿主机侧 bind-mount 探测与告警。

范围：只探测 + 告警。**不做自动重建**——force-recreate 会同时重启 8 个
supervisor 进程（含 v2_executor 实盘下单器），不能交给定时器在无人值守时执行。

必须跑在宿主机：容器内探测会与故障对象同生共死；写 /app/logs 则挂载丢失时
它也写不出，写 stdout 则依赖的正是出问题的那条日志链。

用法：
  python3 ops/mount_guard.py             # 探测，异常时告警
  python3 ops/mount_guard.py --quiet     # 无异常时不输出（cron 用）
  python3 ops/mount_guard.py --no-notify # 只探测不发信（自测用）
  python3 ops/mount_guard.py --mountinfo-file F --no-notify   # 用固定 mountinfo 自测
退出码：0=正常，1=发现缺失，2=探测本身失败（不是挂载问题）
"""
from __future__ import annotations

import argparse
import datetime
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTAINER = "crypto-app"
REQUIRED = ["/app", "/app/logs", "/app/scripts", "/app/task_state",
            "/app/docs_storage", "/app/copytrade"]
TASK_KEY = "mount_guard:missing"
NOTIFY_SCRIPT = "/app/scripts/bin/mount_guard_notify.py"


def run(cmd: list[str], timeout: int = 45) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=REPO)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as e:
        return 127, "", str(e)


def container_id() -> str | None:
    rc, out, _ = run(["docker", "compose", "ps", "-q", "app"])
    cid = out.strip().splitlines()[0] if out.strip() else ""
    return cid or None


def mount_points(cid: str, fixture: str | None) -> tuple[set[str] | None, str | None]:
    """返回容器 PID 1 namespace 内的挂载点集合（内核权威，非 .Mounts 配置）。"""
    if fixture:
        if not os.path.exists(fixture):
            return None, f"fixture not found: {fixture}"
        text = open(fixture, encoding="utf-8", errors="replace").read()
    else:
        rc, text, err = run(["docker", "exec", cid, "cat", "/proc/1/mountinfo"])
        if rc != 0:
            return None, f"cannot read mountinfo: {err.strip() or rc}"
    pts: set[str] = set()
    for line in text.splitlines():
        f = line.split()
        if len(f) > 5:
            pts.add(f[4])
    return pts, None


def logs_writable(cid: str) -> bool:
    rc, _, _ = run(["docker", "exec", cid, "sh", "-c",
                    "echo probe > /app/logs/.mount_guard && rm -f /app/logs/.mount_guard"])
    return rc == 0


def notify(args: list[str], via: str = CONTAINER) -> tuple[bool, str]:
    rc, out, err = run(["docker", "exec", via, "python", NOTIFY_SCRIPT] + args, timeout=90)
    return rc == 0, (out + err).strip()


def beat(path: str, status: str) -> None:
    """写心跳：区分「探针在跑但挂载坏了」与「探针自己死了」。

    没有这个文件时，健康态 --quiet 不写日志，两种故障在日志上都表现为
    「什么都没有」，无法分辨——正是本工单要消除的静默失效。
    """
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().astimezone().isoformat()} {status}\n")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true", help="无异常时不输出")
    ap.add_argument("--no-notify", action="store_true", help="只探测，不发信")
    ap.add_argument("--mountinfo-file", default=None, help="用固定 mountinfo 文件自测")
    ap.add_argument("--skip-write-probe", action="store_true", help="跳过 /app/logs 写探测")
    ap.add_argument("--container", default=None,
                    help="探测指定容器（默认取 compose app；仅用于注入演练）")
    ap.add_argument("--notify-via", default=CONTAINER,
                    help="经由哪个容器发送告警（默认 crypto-app）")
    ap.add_argument("--heartbeat-file", default="/var/log/mount-guard.last",
                    help="每次探测后写入时间戳；文件过旧=探针本身没在跑")
    a = ap.parse_args()

    def say(msg: str, always: bool = False) -> None:
        if always or not a.quiet:
            print(msg, flush=True)

    cid = a.container or container_id()
    if not cid:
        say("[mount-guard] FATAL: 找不到 app 容器（docker compose ps -q app 为空）", True)
        return 2

    pts, err = mount_points(cid, a.mountinfo_file)
    if pts is None:
        say(f"[mount-guard] FATAL: 探测失败：{err}", True)
        beat(a.heartbeat_file, "probe-error")
        return 2

    missing = [mp for mp in REQUIRED if mp not in pts]

    if not a.skip_write_probe and "/app/logs" not in missing:
        if not logs_writable(cid):
            missing.append("/app/logs")
            say("[mount-guard] /app/logs 在挂载表内但写入失败", True)
    now = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

    if not missing:
        say(f"[mount-guard] OK {now} · {len(REQUIRED)}/{len(REQUIRED)} 挂载齐全 cid={cid[:12]}")
        beat(a.heartbeat_file, "ok")
        if not a.no_notify and not a.mountinfo_file:
            # 恢复后清掉去重行，使下一次故障能立刻告警
            ok, msg = notify(["--task", TASK_KEY, "--clear"], via=a.notify_via)
            if not ok and "cleared" not in msg:
                say(f"[mount-guard] WARN 清除去重行失败：{msg}", True)
        return 0

    detail = "\n".join(f"  · {mp}" for mp in missing)
    beat(a.heartbeat_file, f"missing:{','.join(missing)}")
    say(f"[mount-guard] 缺失 {len(missing)} 个挂载 {now}\n{detail}", True)
    say(f"[mount-guard] 容器内现有 /app 挂载：{sorted(p for p in pts if p.startswith('/app'))}", True)

    if a.no_notify or a.mountinfo_file:
        say("[mount-guard] (--no-notify / fixture 模式，跳过发信)", True)
        return 1

    subject = f"[告警] crypto-app 绑定挂载丢失：{', '.join(missing)}"
    body = (
        f"<p><b>检测时间</b>：{now}</p>"
        f"<p><b>容器</b>：{CONTAINER} ({cid[:12]})</p>"
        f"<p><b>缺失挂载</b>：</p><ul>" + "".join(f"<li>{mp}</li>" for mp in missing) + "</ul>"
        f"<p><b>容器内当前 /app 挂载</b>：{sorted(p for p in pts if p.startswith('/app'))}</p>"
        "<p><b>影响</b>：/app/logs 丢失后 supervisord 日志轮转（rename+新建）会永久卡死；"
        "其余挂载丢失意味着代码或状态目录与宿主机脱钩。</p>"
        "<p><b>处置</b>：可交易窗口内执行 <code>bash /opt/crypto-research/update.sh</code>"
        "（force-recreate 重建挂载）。本告警<b>不会</b>自动重建容器，"
        "以免在持仓时中断 v2_executor。</p>"
        "<p>此告警 6 小时内不重复发送。</p>"
    )
    ok, msg = notify(["--task", TASK_KEY, "--subject", subject, "--body", body],
                     via=a.notify_via)
    say(f"[mount-guard] 告警发送：{'OK' if ok else 'FAILED'} {msg}", True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
