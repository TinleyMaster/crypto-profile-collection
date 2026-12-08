#!/usr/bin/env python3
"""熬鹰开仓监控 —— 只通知，不下单。

背景（2026-12-01 实测）：
  熬鹰资本(profile_id=3) 81 篇帖子里「开仓/进场/建仓」出现 0 次；
  他真实表达操作时用的是「带单号新增海力士空」「FOMO上开了单」这类说法。
  因此关键词必须按他的实际用词来定，不能照搬通用交易词。

原有 kol_signal 告警链路（runner._process_pending_alerts）对本博主基本失效：
  77 条信号里只有 2 条过闸，且都在 24h 时效外。根因是它只认
  post_type IN ('prediction','analysis') 且 symbol 落到 asset_id，
  而熬鹰 68/76 条 signal.symbol 为空。

本脚本独立工作：直接扫 kol_post 原文，不依赖 AI 分类结果。

用法：
  python kol_entry_watch.py --dry-run   # 只打印命中，不发邮件不写状态
  python kol_entry_watch.py             # 正常：发邮件 + 推进游标
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

sys.path.insert(0, "/app")

PROFILE_ID = 3          # 熬鹰资本
STATE_PATH = "/app/task_state/kol_entry_watch.json"
LOOKBACK_POSTS = 200    # 首次运行只回看最近这么多条，避免把历史全推一遍

# 强信号：明确表达「开了新仓」
STRONG_PATTERNS = [
    r"新增\s*\S{0,6}(多|空)",        # 带单号新增海力士空
    r"开了\s*\S{0,6}单",              # FOMO上开了单（要求「开了…单」，不认裸「开单」）
    r"开多|开空",
    r"建仓|加仓",
    r"仓位.{0,6}切",                  # 我自己仓位就切海力士
    r"切到|切了\s*\S{0,6}(多|空)",
    r"进\s*场",                       # 进场
    r"上车",
]

# 排除：明显不是交易动作的语境
EXCLUDE_PATTERNS = [
    # 「带单工具/带单门槛/带单交易员」里的“单”不是开仓，必须先剔除
    r"带单(工具|门槛|号|交易员|的|业务|模式)",
    r"跟单(工具|门槛|的|业务)",
    r"买车|卖车|车的",
    r"红包",
    r"黑子",
    r"买什么卖什么",
    r"吉利",
    r"开盘",                          # 开盘 ≠ 开单
]

STRONG_RE = re.compile("|".join(STRONG_PATTERNS))
EXCLUDE_RE = re.compile("|".join(EXCLUDE_PATTERNS))


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


def fetch_posts(after_id: int) -> list[dict]:
    from crypto_research.config import get_settings, load_local_env_file
    from crypto_research.db.conn import get_connection

    load_local_env_file()
    settings = get_settings(require_database=True)
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.post_id, p.posted_at, p.content_text, p.post_url,
                       p.related_pairs
                  FROM biz.kol_post p
                 WHERE p.profile_id = %s
                   AND p.post_id > %s
                 ORDER BY p.post_id ASC
                 LIMIT %s
                """,
                (PROFILE_ID, after_id, LOOKBACK_POSTS),
            )
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def match_entry(text: str) -> str | None:
    """命中则返回命中的片段，否则 None。"""
    if not text:
        return None
    if EXCLUDE_RE.search(text):
        return None
    m = STRONG_RE.search(text)
    return m.group(0) if m else None


def send_alert(post: dict, hit: str) -> tuple[bool, str]:
    from catalyst import notifier

    pairs = post.get("related_pairs") or []
    pairs_txt = ", ".join(pairs) if pairs else "(无)"
    body = (
        f"<h3>熬鹰资本 · 疑似新开仓</h3>"
        f"<p><b>发帖时间</b>：{post['posted_at']:%Y-%m-%d %H:%M:%S %Z}</p>"
        f"<p><b>命中词</b>：<code>{hit}</code></p>"
        f"<p><b>关联标的</b>：{pairs_txt}</p>"
        f"<p><b>原文</b>：</p>"
        f"<blockquote style='border-left:3px solid #888;padding-left:10px;color:#333'>"
        f"{post['content_text']}</blockquote>"
        + (f"<p><a href='{post['post_url']}'>查看原帖</a></p>" if post.get("post_url") else "")
        + "<hr><p style='color:#666;font-size:12px'>"
        "本邮件仅作人工判断参考，<b>系统未自动下单</b>。<br>"
        "判定依据为关键词匹配，可能误报；请以原文为准。</p>"
    )
    subject = f"[熬鹰] 疑似开仓 · {pairs_txt[:40] or '未标注标的'}"
    return notifier._send_email(subject, body, to=notifier.ops_recipients())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发邮件不写状态")
    ap.add_argument("--backfill", action="store_true",
                    help="忽略游标，扫描全部历史并打印命中（仅用于验证规则）")
    a = ap.parse_args()

    state = load_state()
    if a.backfill:
        after_id = 0
    else:
        after_id = int(state.get("last_post_id", 0))

    posts = fetch_posts(after_id)
    if not posts:
        if not a.dry_run:
            print("no new posts")
        return 0

    hits = []
    for p in posts:
        hit = match_entry(p["content_text"] or "")
        if hit:
            hits.append((p, hit))

    max_id = max(p["post_id"] for p in posts)

    if a.dry_run or a.backfill:
        print(f"扫描 {len(posts)} 条（after_id={after_id}），命中 {len(hits)} 条")
        for p, hit in hits:
            txt = re.sub(r"\s+", " ", p["content_text"] or "")[:80]
            print(f"  [{p['post_id']}] {p['posted_at']:%m-%d %H:%M} 命中=<{hit}> {txt}")
        if a.dry_run:
            print("(dry-run：未发邮件、未推进游标)")
        return 0

    sent = 0
    cursor = after_id
    failed = False
    for p in posts:
        hit = match_entry(p["content_text"] or "")
        if not hit:
            cursor = p["post_id"]
            continue
        ok, msg = send_alert(p, hit)
        print(f"  signal post_id={p['post_id']} hit=<{hit}> -> {'OK' if ok else 'FAILED'}: {msg}")
        if ok:
            sent += 1
            cursor = p["post_id"]
        else:
            # 发送失败就停在这里，不推进游标，下轮重试，避免漏报
            failed = True
            print(f"  -> 游标停在 {cursor}，post_id={p['post_id']} 下轮重试")
            break

    state["last_post_id"] = cursor
    state["updated_at"] = __import__("datetime").datetime.now().isoformat()
    save_state(state)
    tag = "PARTIAL" if failed else "done"
    print(f"batch {tag}: {len(posts)} posts, {len(hits)} hits, {sent} sent, cursor -> {cursor}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
