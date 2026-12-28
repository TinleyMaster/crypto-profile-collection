"""本机链上地址标签富化执行器（P0-4，工单 CCKLINE-P0-20261226）。

云端容器 IP 被区块浏览器 Cloudflare 拦，标签爬取必须在本机执行；
本脚本负责注入 DATABASE_URL、限定安全并发与批量、输出可审计的新鲜度摘要，
供 Windows 计划任务 / WorkBuddy 自动化每日调用。

用法：
    python ops/local_label_enrich.py [--limit 30] [--chains eth,base,polygon]
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / "05_代码与脚本" / "scripts" / ".env"
BACKFILL = ROOT / "05_代码与脚本" / "scripts" / "bin" / "backfill_enrich_labels.py"


def load_database_url() -> str:
    text = ENV_PATH.read_text(encoding="utf-8")
    m = re.search(r"^DATABASE_URL=(.*)$", text, re.M)
    if not m:
        raise RuntimeError(f"DATABASE_URL not found in {ENV_PATH}")
    return m.group(1).strip().strip('"').strip("'")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", default="eth,base,polygon")
    ap.add_argument("--limit", type=int, default=30, help="每链最多爬取地址数")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    env = os.environ.copy()
    env["DATABASE_URL"] = load_database_url()
    cmd = [
        sys.executable, str(BACKFILL),
        "--chain", args.chains,
        "--limit", str(args.limit),
        "--concurrency", str(args.concurrency),
    ]
    if args.dry_run:
        cmd.append("--dry-run")

    print("[local_label_enrich] cmd:", " ".join(cmd), flush=True)
    rc = 1
    for attempt in range(1, max(1, args.retries) + 1):
        rc = subprocess.call(cmd, env=env, cwd=str(BACKFILL.parent))
        if rc == 0:
            break
        print(f"[local_label_enrich] 第 {attempt}/{args.retries} 次执行失败(rc={rc})，"
              "5s 后重试（PG 长连接偶发 the connection is lost）", file=sys.stderr, flush=True)
        time.sleep(5)
    if rc != 0:
        print(f"[local_label_enrich] 回补脚本最终退出码 {rc}", file=sys.stderr)
        return rc

    try:
        import psycopg
        with psycopg.connect(env["DATABASE_URL"], connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*), max(updated_at) FROM biz.onchain_address_label")
                n_lbl, ts_lbl = cur.fetchone()
                cur.execute("SELECT count(*), max(last_attempt_at) FROM biz.onchain_label_fetch_attempt")
                n_att, ts_att = cur.fetchone()
                print(f"[local_label_enrich] 标签库 {n_lbl} 条，最新命中 {ts_lbl}")
                print(f"[local_label_enrich] 爬取尝试 {n_att} 条，最新活动 {ts_att}")
    except Exception as e:  # noqa: BLE001
        print(f"[local_label_enrich] 新鲜度摘要读取失败: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
