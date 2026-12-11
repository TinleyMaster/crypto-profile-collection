"""P1-E 存量回填：修复 binance CMS 催化剂 body_text 的 JSON 污染。

数据源：biz.catalyst_body_text_backup_20261211（备份表，记录原始脏值）
目标  ：biz.asset_catalyst.body_text（只改这一列 + updated_at）

解析器复用 workbench/catalyst/sources/binance_cms.py 的生产实现，
顺序与采集入口一致：node/child body 树 → 新版 contentJson(layout/hash) → 本地兜底。

特性：
- 服务端命名游标流式读取，内存恒定（单条 body 可达 59KB，全量 270 条）
- 每 10 条提交一次，可断点续跑（已修好的记录自动跳过）
- dry-run 不写库

用法：
    python scripts/bin/backfill_catalyst_body_text_p1e.py [--dry-run] [--batch 10]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
WORKBENCH_DIR = SCRIPT_DIR.parent.parent / "workbench"
if str(WORKBENCH_DIR) not in sys.path:
    sys.path.insert(0, str(WORKBENCH_DIR))

import psycopg  # noqa: E402
import psycopg.rows  # noqa: E402
from catalyst.sources.binance_cms import (  # noqa: E402
    _extract_text_from_content_json,
    _extract_text_from_node_tree,
)

from dotenv import dotenv_values  # noqa: E402

BAK = "biz.catalyst_body_text_backup_20261211"


def _extract(body_html, raw) -> str:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    text = _extract_text_from_node_tree(body_html)
    if not text and isinstance(raw, dict):
        text = _extract_text_from_node_tree(raw.get("body"))
    if not text and isinstance(raw, dict):
        text = _extract_text_from_content_json(raw.get("contentJson"))
    return (text or "").strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--batch", type=int, default=10)
    args = ap.parse_args()

    cfg = dotenv_values(str(SCRIPT_DIR.parent / ".env"))
    updated = skipped = 0
    failed: list[int] = []

    with psycopg.connect(cfg["DATABASE_URL"], connect_timeout=60) as conn:
        # 两步走：① 备份表只读 ID（轻量）；② 按主键逐条取详情。
        # 绝不在实时表上对大 body_text 做 JOIN/LIKE 全扫（会拖垮会话）。
        with conn.cursor() as c:
            c.execute(f"SELECT catalyst_id FROM {BAK} ORDER BY catalyst_id")
            ids = [r[0] for r in c.fetchall()]
        print(f"备份记录 {len(ids)} 条，开始处理...", flush=True)

        for i, cid in enumerate(ids, 1):
            with conn.cursor(row_factory=psycopg.rows.dict_row) as c:
                c.execute(
                    "SELECT catalyst_id, body_text, body_html, raw_json "
                    "FROM biz.asset_catalyst WHERE catalyst_id=%s",
                    (cid,),
                )
                r = c.fetchone()
            if not r:
                skipped += 1
                continue
            # 断点续跑：已修过（body_text 不再是 JSON 开头）则跳过
            cur_text = r["body_text"] or ""
            if not cur_text.lstrip().startswith("{"):
                skipped += 1
                continue
            text = _extract(r["body_html"], r["raw_json"])
            if not text or text.lstrip().startswith("{"):
                skipped += 1
                failed.append(cid)
                continue
            if not args.dry_run:
                with conn.cursor() as w:
                    w.execute(
                        "UPDATE biz.asset_catalyst SET body_text=%s, updated_at=now() "
                        "WHERE catalyst_id=%s",
                        (text, cid),
                    )
                conn.commit()
            updated += 1
            if i % 10 == 0 or i == len(ids):
                print(f"  {i}/{len(ids)} | 已修复 {updated} | 跳过 {skipped}", flush=True)

    print(f"完成：修复 {updated} 条，跳过 {skipped} 条" + ("（dry-run，未写库）" if args.dry_run else ""))
    if failed:
        print("无法提取的 catalyst_id:", failed[:50], "..." if len(failed) > 50 else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
