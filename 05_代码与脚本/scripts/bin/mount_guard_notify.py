#!/usr/bin/env python3
"""MOUNT-GUARD-001 · 容器侧告警去重与发送。

只由宿主机 ops/mount_guard.py 通过 docker exec 调用，不独立运行。

- 去重：复用 biz.scan_stall_alert（task 主键），6 小时冷却，并发下靠
  ON CONFLICT ... WHERE 条件保证只有一个调用者拿到发送权。
- 发送：复用 catalyst.notifier._send_email，收件人走 ops_recipients()
  （系统/运维告警只发管理员，未配置才回退 SMTP_TO）。
- 发送失败则把 last_email_ts 置空，让下一轮重试，不留“假装告过”的行。

用法：
  python mount_guard_notify.py --task mount_guard:missing --subject S --body B
  python mount_guard_notify.py --task mount_guard:missing --clear
"""
from __future__ import annotations

import argparse
import sys

sys.path.insert(0, "/app")

COOLDOWN_HOURS = 6


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--subject", default="")
    ap.add_argument("--body", default="")
    ap.add_argument("--clear", action="store_true", help="删除去重行（恢复后调用）")
    a = ap.parse_args()

    import psycopg
    from crypto_research.config import get_settings, load_local_env_file
    from catalyst import notifier

    load_local_env_file()
    settings = get_settings(require_database=True)

    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            if a.clear:
                cur.execute("DELETE FROM biz.scan_stall_alert WHERE task = %s", (a.task,))
                conn.commit()
                print("cleared")
                return 0

            if not a.subject:
                print("missing --subject")
                return 2

            # 抢占发送权：只有 last_email_ts 为空或超过冷却期的那一方能拿到 RETURNING 行
            cur.execute(
                """
                INSERT INTO biz.scan_stall_alert (task, last_email_ts, updated_at)
                VALUES (%s, now(), now())
                ON CONFLICT (task) DO UPDATE
                   SET last_email_ts = now(), updated_at = now()
                 WHERE biz.scan_stall_alert.last_email_ts IS NULL
                    OR biz.scan_stall_alert.last_email_ts
                       < now() - make_interval(hours => %s)
                RETURNING last_email_ts
                """,
                (a.task, COOLDOWN_HOURS),
            )
            won = cur.fetchone() is not None
            conn.commit()

            if not won:
                print("suppressed (cooldown)")
                return 0

            to = notifier.ops_recipients()
            ok, msg = notifier._send_email(a.subject, a.body, to=to)
            if not ok:
                # 没发出去就不能占着冷却期
                cur.execute(
                    "UPDATE biz.scan_stall_alert SET last_email_ts = NULL, updated_at = now() "
                    "WHERE task = %s",
                    (a.task,),
                )
                conn.commit()
                print(f"send failed: {msg}")
                return 1

            print(f"sent to={to or 'SMTP_TO'}: {msg}")
            return 0


if __name__ == "__main__":
    sys.exit(main())
