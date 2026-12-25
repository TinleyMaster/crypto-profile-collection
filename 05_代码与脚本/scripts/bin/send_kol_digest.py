#!/usr/bin/env python3
"""KOL 观点每日汇总邮件（纯代码只读，对应 /kol 板块）。

按北京时间当日汇总 biz.kol_profile(kol_type='kol') 的 AI 分类观点：
  - A 栏：按博主分组的当日有效观点（标的/方向/置信度/原文摘要/原帖链接）
  - B 栏：标的共识、多空分歧、高置信观点
  - C 栏：KOL 采集与 AI 分类链路统计

过滤规则：排除 post_type='noise'、过短情绪句、重复正文；新闻媒体号不进观点。
发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）。

用法：
    python send_kol_digest.py              # 汇总 + 幂等发送
    python send_kol_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_kol_digest.py --force      # 忽略当日幂等重发
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

_here = os.path.dirname(os.path.abspath(__file__))
_code_root = os.path.dirname(os.path.dirname(_here))
for cand in (os.path.join(_code_root, "workbench"), "/app", _code_root):
    if cand and os.path.isdir(cand) and cand not in sys.path:
        sys.path.insert(0, cand)
_scripts_src = os.path.join(_code_root, "scripts", "src")
if os.path.isdir(_scripts_src) and _scripts_src not in sys.path:
    sys.path.insert(0, _scripts_src)

TZ = ZoneInfo("Asia/Shanghai")
MAX_OPINIONS = 120
MAX_PER_KOL = 50
EXCERPT_LEN = 5000  # 仅防御极端长文；常规 KOL 观点全量展示，不截断
MIN_TEXT_LEN = 20

POST_TYPE_LABEL = {
    "prediction": "🎯 实时喊单",
    "analysis": "🔍 观点分析",
    "after_action": "📊 事后复盘",
}
DIRECTION_LABEL = {
    "long": ("🔴 多", "#ef4444"),
    "short": ("🟢 空", "#22c55e"),
    "neutral": ("⚖ 中性", "#94a3b8"),
}


def _esc(v) -> str:
    return html.escape(str(v), quote=True) if v is not None else ""


def _clean_text(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"[ \t]+", " ", str(s)).strip()
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s


def _norm_key(s: str | None) -> str:
    return re.sub(r"\s+", " ", _clean_text(s)).lower()


def _fmt_time(v) -> str:
    if v is None:
        return "—"
    try:
        return v.astimezone(TZ).strftime("%m-%d %H:%M")
    except Exception:
        return str(v)[:16]


def _fmt_conf(v) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):.2f}"
    except Exception:
        return str(v)


def _excerpt(s: str) -> str:
    s = _clean_text(s)
    if len(s) <= EXCERPT_LEN:
        return s
    return s[:EXCERPT_LEN].rstrip() + " …"


def _load_rows(conn, day_start, day_end) -> dict:
    """只读当日 KOL 信号 + 当日发帖统计。"""
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT s.signal_id, s.post_id, s.profile_id, s.post_type, s.direction,
                   s.symbol, s.confidence, s.entry_condition, s.signal_category,
                   s.created_at, p.posted_at, p.content_text, p.post_url,
                   pr.nickname, pr.kol_type, pr.follower_count
            FROM biz.kol_signal s
            JOIN biz.kol_post p ON p.post_id = s.post_id
            JOIN biz.kol_profile pr ON pr.profile_id = s.profile_id
            WHERE pr.is_active = TRUE
              AND pr.kol_type = 'kol'
              AND (
                    (p.posted_at >= %s AND p.posted_at < %s)
                 OR (s.created_at >= %s AND s.created_at < %s)
              )
            ORDER BY s.created_at DESC
        """, (day_start, day_end, day_start, day_end))
        signals = cur.fetchall()

        cur.execute("""
            SELECT pr.nickname, pr.kol_type, COUNT(*) AS posts,
                   COUNT(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM biz.kol_signal s WHERE s.post_id = p.post_id
                   )) AS classified
            FROM biz.kol_post p
            JOIN biz.kol_profile pr ON pr.profile_id = p.profile_id
            WHERE pr.is_active = TRUE
              AND p.posted_at >= %s AND p.posted_at < %s
            GROUP BY pr.nickname, pr.kol_type
            ORDER BY posts DESC
        """, (day_start, day_end))
        post_stats = cur.fetchall()

        cur.execute("SELECT COUNT(*) AS cnt FROM biz.kol_profile WHERE is_active = TRUE AND kol_type = 'kol'")
        active_kols = cur.fetchone()["cnt"]
    return {"signals": signals, "post_stats": post_stats, "active_kols": active_kols}


def _filter_signals(signals: list[dict]) -> tuple[list[dict], dict]:
    """过滤 noise / 短句 / 重复正文，返回有效观点与统计。"""
    seen = set()
    kept = []
    noise_n = 0
    short_n = 0
    dup_n = 0
    for r in signals:
        if (r.get("post_type") or "").lower() == "noise":
            noise_n += 1
            continue
        text = _clean_text(r.get("content_text"))
        if len(text) < MIN_TEXT_LEN:
            short_n += 1
            continue
        key = _norm_key(text)
        if key in seen:
            dup_n += 1
            continue
        seen.add(key)
        r["_text"] = text
        kept.append(r)
    return kept, {
        "total": len(signals),
        "noise": noise_n,
        "short": short_n,
        "dup": dup_n,
        "valid": len(kept),
    }


def _opinion_html(r: dict) -> str:
    ptype = POST_TYPE_LABEL.get(r.get("post_type"), _esc(r.get("post_type") or "观点"))
    dlabel, dcolor = DIRECTION_LABEL.get(r.get("direction"), ("—", "#94a3b8"))
    sym = _esc(r.get("symbol") or "").strip() or "—"
    conf = _fmt_conf(r.get("confidence"))
    extra = []
    if r.get("entry_condition"):
        extra.append(f"入场条件：{_esc(str(r['entry_condition'])[:80])}")
    if r.get("signal_category"):
        extra.append(_esc(r["signal_category"]))
    extra_s = " · ".join(extra)
    url = _esc(r.get("post_url") or "")
    link = f'<a href="{url}" style="color:#38bdf8;text-decoration:none">原帖 ↗</a>' if url else ""
    return f"""<div style="padding:9px 0;border-bottom:1px solid #334155">
      <div style="font-size:12px;margin-bottom:4px">
        <span style="color:#cbd5e1">{_fmt_time(r.get('posted_at'))}</span>
        <span style="margin:0 6px;color:#475569">|</span>
        <span style="color:#e2e8f0;font-weight:600">{sym}</span>
        <span style="margin:0 6px;color:#475569">|</span>
        <span style="color:{dcolor};font-weight:600">{dlabel}</span>
        <span style="margin:0 6px;color:#475569">|</span>
        <span style="color:#94a3b8">{ptype}</span>
        <span style="margin:0 6px;color:#475569">|</span>
        <span style="color:#64748b">置信 {_esc(conf)}</span>
        {f'<span style="margin:0 6px;color:#475569">|</span><span style="color:#64748b">{extra_s}</span>' if extra_s else ''}
        {f'<span style="float:right">{link}</span>' if link else ''}
      </div>
      <div style="color:#cbd5e1;white-space:pre-wrap">{_esc(_excerpt(r['_text']))}</div>
    </div>"""


def _row(tag: str, val: str, color: str = "#cbd5e1") -> str:
    return (f"<tr><td style='padding:4px 10px 4px 0;color:#94a3b8;font-size:11px;white-space:nowrap;"
            f"vertical-align:top'>{_esc(tag)}</td>"
            f"<td style='padding:4px 0;color:{color}'>{val}</td></tr>")


def render_html(today: str, kept: list[dict], filter_stats: dict, data: dict) -> str:
    by_kol = defaultdict(list)
    for r in kept:
        by_kol[r["nickname"]].append(r)
    for name in by_kol:
        by_kol[name].sort(key=lambda x: (-(float(x.get("confidence") or 0)), x.get("posted_at") or x.get("created_at")))
    kol_order = sorted(by_kol, key=lambda n: (-len(by_kol[n]), n))

    # A 栏：按博主分组
    sections = []
    total_shown = 0
    for name in kol_order:
        rows = by_kol[name][:MAX_PER_KOL]
        total_shown += len(rows)
        sections.append(
            f"<div style='margin-bottom:14px'>"
            f"<div style='color:#38bdf8;font-size:13px;font-weight:600;margin-bottom:4px'>"
            f"👤 {_esc(name)} · {len(by_kol[name])} 条</div>"
            + "".join(_opinion_html(r) for r in rows)
            + "</div>"
        )
    a_html = "".join(sections) if sections else \
        "<div style='color:#94a3b8'>今日无有效 KOL 观点（noise / 短句 / 重复已过滤）</div>"
    omit = max(0, len(kept) - total_shown)

    # B 栏：标的共识 + 方向分布 + 分歧 + 高置信
    by_sym = defaultdict(list)
    for r in kept:
        sym = (r.get("symbol") or "").strip().upper()
        if sym:
            by_sym[sym].append(r)
    top_syms = sorted(by_sym.items(), key=lambda x: (-len(set(i["nickname"] for i in x[1])), -len(x[1]), x[0]))[:6]
    sym_txt = " · ".join(
        f"<b>{_esc(s)}</b>({len(set(i['nickname'] for i in items))}人/{len(items)}条)"
        for s, items in top_syms
    ) or "今日无明确标的"

    dirs = defaultdict(int)
    for r in kept:
        dirs[r.get("direction") or "未标"] += 1
    dir_txt = " · ".join(
        f"{DIRECTION_LABEL.get(k, (k, '#94a3b8'))[0]} {v}"
        for k, v in sorted(dirs.items(), key=lambda x: -x[1])
    )
    disagree = [
        s for s, items in by_sym.items()
        if len({"long", "short"} & {(i.get("direction") or "").lower() for i in items}) == 2
    ]
    high_conf = sorted(
        [r for r in kept if r.get("confidence") is not None and float(r["confidence"]) >= 0.9],
        key=lambda x: -float(x["confidence"])
    )[:6]

    b_rows = [
        _row("标的共识", sym_txt),
        _row("方向分布", dir_txt),
        _row("多空分歧", " · ".join(f"<b>{_esc(s)}</b>" for s in disagree) if disagree else "无同标的反向观点"),
    ]
    if high_conf:
        hc = "；".join(
            f"{_esc(r['nickname'])}·{_esc(r.get('symbol') or '—')}"
            f"({_fmt_conf(r['confidence'])})"
            for r in high_conf
        )
        b_rows.append(_row("高置信 ≥0.9", hc, "#fbbf24"))

    # C 栏：采集与分类链路
    kol_posts = [x for x in data["post_stats"] if x["kol_type"] == "kol"]
    media_posts = [x for x in data["post_stats"] if x["kol_type"] != "kol"]
    kol_post_n = sum(int(x["posts"]) for x in kol_posts)
    kol_cls_n = sum(int(x["classified"]) for x in kol_posts)
    media_post_n = sum(int(x["posts"]) for x in media_posts)
    c_rows = [
        _row("监控 KOL", f"{data['active_kols']} 位（kol_type='kol'）"),
        _row("今日 KOL 发帖", f"{kol_post_n} 条 · AI 分类 {kol_cls_n} 条"),
        _row("观点过滤", f"原始信号 {filter_stats['total']} · noise {filter_stats['noise']} · "
                         f"短句 {filter_stats['short']} · 重复 {filter_stats['dup']} ⇒ 有效 {filter_stats['valid']}"),
        _row("媒体号（不入观点）", f"{len(media_posts)} 个号 · {media_post_n} 条帖子"),
    ]
    if kol_post_n > kol_cls_n:
        c_rows.append(_row("⚠️ 分类积压", f"{kol_post_n - kol_cls_n} 条 KOL 帖子尚未 AI 分类", "#fbbf24"))

    brief = (
        f"有效观点 {filter_stats['valid']} 条 · 活跃博主 {len(by_kol)}/{data['active_kols']} · "
        f"提及标的 {len(by_sym)} 个 · 高置信 {len(high_conf)} 条 · KOL 发帖 {kol_post_n} 条"
    )
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="background:#0f172a;color:#e2e8f0;font-family:-apple-system,'Segoe UI',sans-serif;
             font-size:13px;line-height:1.55;margin:0;padding:20px">
<div style="max-width:940px;margin:0 auto">
  <h2 style="margin:0 0 4px;color:#f8fafc">🎙️ KOL 观点汇总 · {_esc(today)}</h2>
  <div style="color:#94a3b8;font-size:12px;margin-bottom:16px">{brief}</div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px;margin-bottom:14px">
    <h3 style="margin:0 0 8px;color:#38bdf8;font-size:14px">A 栏 · 今日观点（按博主）</h3>
    {a_html}
    {f'<div style="color:#94a3b8;font-size:11px;margin-top:6px">观点全文展示；每博主最多 {MAX_PER_KOL} 条，共省略 {omit} 条</div>' if omit else '<div style="color:#64748b;font-size:11px;margin-top:6px">观点全文展示，未截断</div>'}
  </div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px;margin-bottom:14px">
    <h3 style="margin:0 0 8px;color:#fbbf24;font-size:14px">B 栏 · 共识 / 分歧 / 高置信</h3>
    <table style="width:100%;border-collapse:collapse">{''.join(b_rows)}</table>
  </div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px">
    <h3 style="margin:0 0 8px;color:#f87171;font-size:14px">C 栏 · 采集与分类链路</h3>
    <table style="width:100%;border-collapse:collapse">{''.join(c_rows)}</table>
  </div>
  <div style="color:#64748b;font-size:11px;margin-top:12px">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 来源 /kol 对应 biz.kol_signal · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="KOL 观点每日汇总邮件（纯代码汇总）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印 HTML，不发送不写日志")
    ap.add_argument("--force", action="store_true", help="忽略当日幂等重发")
    args = ap.parse_args()

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    from psycopg.rows import dict_row

    settings = get_settings(require_database=True)
    today = date.today().isoformat()
    day_start = datetime.combine(date.today(), datetime.min.time(), tzinfo=TZ)
    day_end = day_start + timedelta(days=1)

    with get_connection(settings.database_url) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS biz.catalyst_notification_log (
                log_id BIGSERIAL PRIMARY KEY,
                signal_id BIGINT NOT NULL,
                notification_type VARCHAR(32) NOT NULL,
                tier VARCHAR(4),
                sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                subject VARCHAR(256),
                status VARCHAR(16) NOT NULL DEFAULT 'sent',
                error_msg TEXT,
                UNIQUE (signal_id, notification_type)
            )
        """)
        sentinel = -int(date.today().strftime("%Y%m%d"))
        if not args.dry_run and not args.force:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT 1 FROM biz.catalyst_notification_log
                    WHERE notification_type = 'kol_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过 KOL 观点汇总（--force 可重发）")
                    return 0

        data = _load_rows(conn, day_start, day_end)
        kept, fstats = _filter_signals(data["signals"])
        html_body = render_html(today, kept[:MAX_OPINIONS], fstats, data)
        print(f"[INFO] KOL 汇总完成: {fstats}；活跃博主={len(set(r['nickname'] for r in kept))}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，KOL 汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = f"[KOL 观点汇总] {today} | 有效观点 {fstats['valid']} · 活跃博主 {len(set(r['nickname'] for r in kept))} · 标的 {len(set((r.get('symbol') or '').strip().upper() for r in kept if (r.get('symbol') or '').strip()))}"
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="KOL 观点汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'kol_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] KOL 观点汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
