#!/usr/bin/env python3
"""调度健康看护（scheduler_watchdog）——独立轻量常驻进程，由 supervisord 托管。

职责（H3，BUG-SCHED-PROC-001）：
1. 每 N 分钟轮询 sys.task，对关键 cron（白名单）查最近一次 done 的 ended_at。
2. 若 now - last_done > 阈值（默认 18h，catalyst 每 12h 留 6h 余量）→ 发告警邮件 + 自动补跑。
3. 心跳：把自身存活状态写 sys.task（name=[看护] scheduler_watchdog），
   供诊断确认看护进程在跑（验收项 4 之一）。

用法：
    python scheduler_watchdog.py                # 前台常驻（supervisord 托管）
    python scheduler_watchdog.py --once         # 单次检查（测试/手动）
    python scheduler_watchdog.py --check-only   # 只检查不发不补（dry run）
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from pathlib import Path

# 复用 scheduler.py 的告警/补跑/DB 工具
_here = Path(__file__).resolve().parent
sys.path.insert(0, str(_here))

from scheduler import _send_alert_email, submit_scheduled_task  # noqa: E402

# 把 scripts/src 加入 path（crypto_research 包）
if os.path.exists("/app/scripts/src"):
    _SCRIPTS_SRC = Path("/app/scripts/src")
else:
    _SCRIPTS_SRC = _here.parent.parent / "scripts" / "src"
if str(_SCRIPTS_SRC) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_SRC))

from task_manager import _get_db, _insert_task, _append_log, LOG_DIR, STATE_FILE  # noqa: E402

# ── 配置（可用环境变量覆盖） ──
POLL_SECONDS = int(os.getenv("WATCHDOG_POLL_SECONDS", "1800"))     # 默认每 30 分钟
STALE_THRESHOLD_SECONDS = int(os.getenv("WATCHDOG_STALE_SECONDS", "64800"))  # 默认 18h

# 关键 cron 白名单：(调度 key, 说明, 停滞阈值小时)。
# 阈值必须大于任务周期，否则 24h 周期任务会在调度完成后 18h（距下次调度
# 还有 6h）被误报 + 误补跑（2026-09-15 误报根因：data_sync_daily 等每日任务）。
KEY_JOBS = [
    ("catalyst_run_all", "催化剂全链路（每 12h）", 18),
    ("cmc_quote_snapshot", "CMC 行情快照（每日）", 30),
    ("data_sync_daily", "每日数据同步总调度", 30),
    ("etl_asset_market_daily", "行情快照→日级 ETL（每 6h）", 12),
    ("sync_core_supply", "主表 supply/市值对齐（每 6h）", 12),
    ("cm_incremental", "CM 链上指标 T-1 增量（每日）", 30),
    ("ingest_cryptoetf_flow", "CryptoETF 日频资金流入库（每日）", 30),
    ("market_daily", "大盘数据日频总控（恐贪/OI/CEFI/TVL/快照，每日）", 30),
    # 早报邮件（09:00）。2026-09-27 排查「早报停发」时补入：此前白名单**不含**早报，
    # 一旦 scheduler 静默失活（如 09-26 整日未触发 cron）或发送失败，早报缺失既无告警
    # 也无补跑 —— 是「最后一道防线」对早报的结构性缺口（09-26 就是这样丢了一整天）。
    # 阈值 30h（> 24h 周期，与其余日频任务一致，避免调度后误报）。
    ("daily_brief_email", "每日大盘早报邮件（09:00）", 30),
    ("market_change_digest", "盘面变化与触发汇总邮件（09:05）", 30),
    ("daily_signal_digest", "系统体检告警邮件（09:10）", 30),
    ("sector_flow_digest", "板块资金净流入汇总邮件（09:20）", 30),
    ("unlock_digest", "解锁追踪汇总邮件（09:25）", 30),
    ("backtest_digest", "交易假设证伪汇总邮件（09:30）", 30),
    ("onchain_alert_digest", "链上异动汇总邮件（09:35）", 30),
    ("kol_digest", "KOL 观点汇总邮件（21:30）", 30),
    ("catalyst_digest", "催化剂汇总邮件（21:45）", 30),
]

# 告警去重（2026-09-29）：原为进程内 `_last_alerted` dict，**每次容器重启即清零** ⇒
# 频繁 redeploy 期间同一个停滞状态被反复告警（实测同一 stale 在 30.7h/32.5h 两次发出）。
# 改为持久化到 `biz.scan_stall_alert`（与其它看门狗同表、不同 key 前缀 `sched_stall:`），
# 重启后仍能记住「上次告警时间」，真正做到「同一停滞期内每阈值只告警一次」。
ALERT_DEDUP_PREFIX = "sched_stall:"


def _last_alert_ts(key: str) -> float | None:
    """读该 key 上次成功告警时间（epoch 秒），持久化于 biz.scan_stall_alert。"""
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT last_email_ts FROM biz.scan_stall_alert WHERE task=%s",
                            (ALERT_DEDUP_PREFIX + key,))
                row = cur.fetchone()
        if row and row[0]:
            return row[0].timestamp()
        return None
    except Exception as e:
        print(f"[看护] _last_alert_ts 查询失败 {key}: {e}", file=sys.stderr)
        return None


def _mark_alerted(key: str) -> None:
    """记录该 key 本次告警时间（持久化，重启不清零）。"""
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO biz.scan_stall_alert (task, last_email_ts, updated_at) "
                    "VALUES (%s, NOW(), NOW()) "
                    "ON CONFLICT (task) DO UPDATE SET "
                    "last_email_ts=EXCLUDED.last_email_ts, updated_at=EXCLUDED.updated_at",
                    (ALERT_DEDUP_PREFIX + key,),
                )
    except Exception as e:
        print(f"[看护] _mark_alerted 写库失败 {key}: {e}", file=sys.stderr)


def _last_done_ts(key: str) -> float | None:
    """取该调度任务最近一次 done 的 ended_at（epoch 秒）。"""
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ended_at FROM sys.task
                    WHERE name LIKE %s
                      AND status = 'done'
                      AND ended_at IS NOT NULL
                    ORDER BY ended_at DESC
                    LIMIT 1
                    """,
                    (f"[调度] {key}%",),
                )
                row = cur.fetchone()
        if row and row[0]:
            return row[0].timestamp()
        return None
    except Exception as e:
        print(f"[看护] _last_done_ts 查询失败 {key}: {e}", file=sys.stderr)
        return None


def _first_submission_ts(key: str) -> float | None:
    """取该调度 key 最早一次被 scheduler 提交的 started_at（epoch 秒）。

    用于区分「新注册、尚未到首次 cron」与「注册已久但从未成功」：
    2026-12-26 部署 5 封新汇总邮件后，看护启动即见 5 个 key 在 sys.task 无 done 行，
    把 `last is None` 一律判为「停滞 0h」并自动补跑，一次发出 5 封误报告警 +
    3 封提前发出的汇总邮件（21:30/21:45 的任务被 11:32 提前触发）。
    新注册任务必须等首次提交后再过完整阈值才具备告警资格。
    """
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MIN(started_at) FROM sys.task WHERE name LIKE %s",
                    (f"[调度] {key}%",),
                )
                row = cur.fetchone()
        if row and row[0]:
            return row[0].timestamp()
        return None
    except Exception as e:
        print(f"[看护] _first_submission_ts 查询失败 {key}: {e}", file=sys.stderr)
        return None


def _last_run_error(key: str, within_seconds: float) -> str | None:
    """取该调度任务**最近 within_seconds 内**最近一次运行的 error 文本。

    用于补跑前的安全闸：上一轮若是被硬超时（`timeout:`）或卡死（`stuck:`）
    收割的，说明任务自身跑不完，补跑大概率重蹈覆辙 —— 2026-09-21 实况：
    catalyst_run_all 补跑后空转 12h 又被收割，看护再补跑，形成恶性循环。

    ⚠️ 时间窗（2026-09-26 修复）：原先取「任意历史最近一条带 error 的行」，
    一旦某天出现过 timeout/stuck，此后即使任务连续成功多日，该旧错误行仍
    一直命中（success 不改判据），补跑被永久挡住 —— 实况：data_sync_daily
    命中 18 天前的 stuck 行，导致 30.8h 停滞时未自动补跑。故只让「近阈值
    内的错误」具备拦截效力，窗口外的陈旧错误一律忽略。

    返回的 `nostart:`（取走后从未真正启动，基础设施侧静默死亡，2026-09-26 起）
    **不**计入该安全闸：调用方另行出「基础设施侧」文案，不指引排查任务侧根因。
    """
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT error FROM sys.task
                    WHERE name LIKE %s AND error IS NOT NULL
                      AND started_at > NOW() - make_interval(secs => %s)
                    ORDER BY started_at DESC NULLS LAST
                    LIMIT 1
                    """,
                    (f"[调度] {key}%", float(within_seconds)),
                )
                row = cur.fetchone()
        return row[0] if row and row[0] else None
    except Exception as e:
        print(f"[看护] _last_run_error 查询失败 {key}: {e}", file=sys.stderr)
        return None


def _recent_submission(key: str, within_seconds: float) -> bool:
    """该 key 在最近 within_seconds 内是否被**提交**过（pending/running/failed/done 都算）。

    2026-09-22 修复「补跑恶性循环」：看护原先只要「超阈值未 done」就补跑（仅
    timeout/stuck 两种错误才拦），于是当**任务自身**失败/卡住（scheduler 仍存活、
    照常按 cron 提交）时，看护每 18h 再补跑一次，形成「补跑→再卡→再补跑」。
    正解：近阈值内已有提交记录 ⇒ scheduler 活着、问题在任务自身 ⇒ 只告警不补跑；
    只有「近阈值内一次提交都没有」才说明 scheduler 失活、需要看护兜底补跑。
    """
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM sys.task WHERE name LIKE %s "
                    "AND started_at > NOW() - make_interval(secs => %s) LIMIT 1",
                    (f"[调度] {key}%", float(within_seconds)),
                )
                return cur.fetchone() is not None
    except Exception as e:
        print(f"[看护] _recent_submission 查询失败 {key}: {e}", file=sys.stderr)
        return False


def _write_heartbeat() -> None:
    """写心跳任务（name=[看护] scheduler_watchdog，status=running，极短存活）。"""
    try:
        task_id = uuid.uuid4().hex[:12]
        task = {
            "task_id": task_id,
            "name": "[看护] scheduler_watchdog",
            "status": "running",
            "cmd": ["python", "scheduler_watchdog.py"],
            "started_at": time.time(),
            "ended_at": time.time(),
            "stats": {"scheduler_key": "scheduler_watchdog"},
            "error": None,
        }
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sys.task (
                        task_id, name, status, cmd, started_at, ended_at, stats, error
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (task_id, task["name"], "done", task["cmd"],
                     _dt(task["started_at"]), _dt(task["ended_at"]),
                     __import__("json").dumps(task["stats"]), None),
                )
    except Exception as e:
        print(f"[看护] 心跳写库失败: {e}", file=sys.stderr)


def _dt(ts: float):
    """epoch 秒 → datetime（写库用）。"""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _check_key(key: str, desc: str, threshold_hours: int, check_only: bool) -> dict:
    """检查单个关键 cron：超阈值未 done → 告警 + 补跑。返回结果 dict。

    Args:
        threshold_hours: 该任务专属停滞阈值（小时），必须 > 任务周期，
            否则日频任务会在调度完成后 18h 被误报（2026-09-15 根因）。
    """
    threshold = threshold_hours * 3600
    last = _last_done_ts(key)
    now = time.time()
    if last is None:
        # 无 done 记录：区分「新注册尚未到首次 cron」与「已调度但从未成功」。
        # 从未被 scheduler 提交过 → 尚在首个周期内，不告警、不补跑；
        # 已提交过但距首次提交超过阈值仍无 done → 真故障，按停滞时长告警。
        first = _first_submission_ts(key)
        if first is None or now - first <= threshold:
            return {"key": key, "ok": True, "last_done": None,
                    "note": "新注册/尚未到首次 cron，跳过"}
        stale_for = now - first
        stale = True
    else:
        stale_for = now - last
        stale = stale_for > threshold

    if not stale:
        return {"key": key, "ok": True, "last_done": last, "stale_for": None}

    # 静默期抑制重复告警：同 key 距上次告警 < 阈值才再次发（持久化，重启不清零）
    last_alert = _last_alert_ts(key)
    if last_alert is not None and now - last_alert < threshold:
        return {"key": key, "ok": False, "stale": True, "alerted": False, "reason": "静默期内已告警"}

    hours = round(stale_for / 3600, 1) if stale_for else 0

    # 补跑安全闸：**近阈值内**上一轮被硬超时/卡死收割 ⇒ 任务自身跑不完，
    # 补跑只会再空转一轮（窗口外陈旧错误不拦，否则一次 stuck 永久阻塞补跑）
    last_err = _last_run_error(key, threshold) or ""
    blocked_by = last_err if last_err.startswith(("timeout:", "stuck:")) else None
    # 静默死亡（`nostart:`：被取走后从未真正启动）多因 DB 写不可达等**基础设施侧**
    # 原因，非任务自身跑不完 ⇒ 单独出文案，不再指引去查「LLM 欠费 / 上游限频」
    # （2026-09-26）。它不在 blocked_by 内；`last_err` 非空 ⇒ 该行必落在同一
    # recent 窗口内 ⇒ 补跑决策与改前一致（不新增自动补跑）。
    infra_died = last_err if last_err.startswith("nostart:") else None
    # 近阈值内已有提交（scheduler 存活）⇒ 只告警不补跑，避免补跑恶性循环
    recent = _recent_submission(key, threshold)

    # 告警邮件
    subject = f"⚠️ [看护] 调度任务 {key} 停滞 {hours}h"
    if blocked_by:
        rerun_line = (f"⚠️ 未自动补跑：上一轮判定为「{blocked_by[:100]}」，"
                      f"补跑大概率重蹈覆辙，请先排查根因（如 LLM 欠费 / 上游限频）。")
    elif infra_died:
        rerun_line = (f"⚠️ 未自动补跑：上一轮「{infra_died[:120]}」。"
                      f"此为**基础设施侧**（DB 写不可达等），非任务自身跑不完 —— "
                      f"近 {threshold_hours}h 内已有提交记录，下一轮 cron 会自然重试；"
                      f"若持续出现请排查 DB 连通性与平台事件（勿按任务侧根因排查）。")
    elif recent:
        rerun_line = (f"⚠️ 未自动补跑：近 {threshold_hours}h 内已有提交记录（scheduler 存活），"
                      f"问题在任务自身（失败/卡住），非调度失活。"
                      f"最近错误：{(last_err or '无')[:160]}")
    else:
        rerun_line = f"如 scheduler 进程失活，将自动补跑 {key}。"
    body = (
        f"关键 cron「{key}」({desc}) 已 {hours} 小时无成功执行。\n"
        f"最近一次 done: {last or '从未成功'}\n"
        f"阈值: {threshold_hours}h\n\n"
        f"{rerun_line}"
    )
    mail_ok = _send_alert_email(subject, body)
    if mail_ok:
        # 仅发送成功后落去重时间（失败不占位，下一轮可重试）
        _mark_alerted(key)

    # 补跑（check_only 时不补；上一轮 timeout/stuck 或近阈值内已提交时也不补）
    task_id = None
    if not check_only and not blocked_by and not recent:
        for _key, _cron, script, a, d, cat in __import__("scheduler").SCHEDULE:
            if _key == key:
                task_id = submit_scheduled_task(key, script, a, d, category=cat)
                break

    return {
        "key": key, "ok": False, "stale": True, "alerted": True,
        "stale_for": stale_for, "mail_ok": mail_ok, "rerun_task_id": task_id,
        "rerun_blocked_by": blocked_by, "recent_submission": recent,
        "reason": "超阈值未成功，已告警" + (
            "（补跑已阻止：上轮 " + blocked_by.split(":")[0] + "）" if blocked_by
            else ("（补跑已阻止：上轮静默死亡，基础设施侧）" if infra_died
                  else ("（补跑已阻止：近阈值内有提交，疑似任务自身问题）" if recent
                        else ("并补跑" if task_id else "（补跑未触发）")))),
    }


def run_once(check_only: bool = False) -> int:
    results = []
    for key, desc, threshold_hours in KEY_JOBS:
        r = _check_key(key, desc, threshold_hours, check_only)
        results.append(r)
        if not r["ok"]:
            print(
                f"[看护] {key}: {r.get('reason')}"
                + (f" 补跑 task={r.get('rerun_task_id')}" if r.get("rerun_task_id") else "")
            )
        else:
            print(f"[看护] {key}: 正常")
    _write_heartbeat()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="调度健康看护")
    parser.add_argument("--once", action="store_true", help="单次检查后退出")
    parser.add_argument("--check-only", action="store_true", help="只检查，不发告警不补跑")
    args = parser.parse_args()

    print(f"[看护] 启动，轮询每 {POLL_SECONDS}s，停滞阈值 {STALE_THRESHOLD_SECONDS // 3600}h")
    print(f"[看护] 状态文件: {STATE_FILE} | 日志目录: {LOG_DIR}")

    if args.once or args.check_only:
        return run_once(check_only=args.check_only)

    # 常驻循环
    while True:
        try:
            run_once(check_only=False)
        except Exception as e:
            print(f"[看护] 循环异常: {e}", file=sys.stderr)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
