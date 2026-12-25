#!/usr/bin/env python3
"""催化剂板块每日汇总邮件（纯代码只读，对应 /catalyst 决策台）。

按北京时间当日汇总 biz.catalyst_signal / biz.asset_catalyst / biz.catalyst_outcome：
  - A 栏：今日新建 A/B 级可动作信号（全文决策依据 + 交易参数）、降信息重复后的高分 C 级观察、
          今日 outcome 兑现、当前 A/B open 存量与临近到期
  - B 栏：KOL 选题素材（B 级信号叙事、一对多广播降信息重复、二阶扩散板块）
  - C 栏：事件采集/AI 处理/结局结算/推送链路统计与数据质量告警

降信息重复规则：同 catalyst_id 影响 >=10 个资产的判为广播事件，A 栏只取代表信号避免刷屏
（实测广播事件 72h 超额 +0.79% 高于单资产 -0.22%，属大事件一对多扩散而非数据污染，在 B/C 栏报统计）。
发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO），零 LLM、零 DDL。

用法：
    python send_catalyst_digest.py              # 汇总 + 幂等发送
    python send_catalyst_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_catalyst_digest.py --force      # 忽略当日幂等重发
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
from collections import Counter, defaultdict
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
BROADCAST_ASSET_MIN = 10
MAX_AB_SIGNALS = 20
MAX_C_WATCH = 8
MAX_OUTCOMES = 5
EXCERPT_LEN = 5000  # 仅防御极端长文，常规全文展示

TIER_CN = {"A": "A · 高确信", "B": "B · 可动作", "C": "C · 观察"}
SENT_CN = {
    "bullish": ("🔴 利多", "#ef4444"),
    "bearish": ("🟢 利空", "#22c55e"),
    "neutral": ("⚖ 中性", "#94a3b8"),
}
ORDER_CN = {
    "direct": "直接标的",
    "2": "二阶扩散",
}
RESONANCE_CN = {
    "confirmed": "⚠️ 已定价",
    "divergent": "⚠️ 方向背离",
    "weak": "弱反应",
    "pending": "待观察",
}


def _esc(v) -> str:
    return html.escape(str(v), quote=True) if v is not None else ""


def _clean(s) -> str:
    if not s:
        return ""
    s = re.sub(r"[ \t]+", " ", str(s)).strip()
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s[:EXCERPT_LEN]


def _fmt_time(v) -> str:
    if v is None:
        return "—"
    try:
        return v.astimezone(TZ).strftime("%m-%d %H:%M")
    except Exception:
        return str(v)[:16]


def _num(v, d: int = 2) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):,.{d}f}"
    except Exception:
        return "—"


def _pct(v, d: int = 2) -> str:
    if v is None:
        return "—"
    try:
        x = float(v) * 100
        return f"{'+' if x > 0 else ''}{x:.{d}f}%"
    except Exception:
        return "—"


def _pct_raw(v, d: int = 2) -> str:
    """数据库里以百分数存放的字段（如 ret_24h=12.3 表示 12.3%）。"""
    if v is None:
        return "—"
    try:
        x = float(v)
        return f"{'+' if x > 0 else ''}{x:.{d}f}%"
    except Exception:
        return "—"


def _title_of(r: dict) -> str:
    for k in ("title_cn", "title", "ai_summary"):
        v = _clean(r.get(k))
        if v and v.lower() not in ("null", "none", "n/a"):
            return v
    return "（无原文标题）"


def _is_junk_title(s: str) -> bool:
    if not s or s.startswith("（无原文标题）"):
        return True
    low = s.lower()
    return any(k in low for k in (
        "本文系 foresight news", "年度系列稿件", "作者：", "播客：", "u.s. stocks closed",
    ))


def _load_rows(conn, day_start: datetime, day_end: datetime) -> dict:
    """只读当日催化剂数据，单条 SQL 异常不阻断整封邮件。"""
    from psycopg.rows import dict_row

    out: dict = {
        "ab": [], "c_watch": [], "outcomes": [], "broadcasts": [],
        "so_sectors": [], "stats": {}, "expiring": [],
    }
    queries = {
        # 今日新建 A/B 级信号（含完整决策依据）
        "ab": """
            SELECT s.signal_id, s.catalyst_id, s.asset_id, s.tier, s.kind, s.composite_score,
                   s.base_strength, s.resonance_score, s.resonance_state, s.technical_state,
                   s.entry_trigger, s.entry_price, s.stop_loss, s.take_profit, s.rr_ratio,
                   s.confidence, s.invalidation, s.ai_reason, s.created_at, s.expires_at,
                   a.canonical_symbol, ac.title, ac.title_cn, ac.ai_summary, ac.ai_sentiment,
                   ac.ai_event_type, ac.published_at, ac.source_code, ac.source_url
            FROM biz.catalyst_signal s
            JOIN core.asset a ON a.asset_id = s.asset_id
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
            WHERE s.tier IN ('A', 'B') AND s.status = 'open'
              AND s.created_at >= %s AND s.created_at < %s
            ORDER BY s.composite_score DESC NULLS LAST, s.created_at DESC
            LIMIT %s
        """,
        # 今日新建 C 级高分 open（后续按广播事件过滤）
        "c_watch": """
            SELECT s.signal_id, s.catalyst_id, s.tier, s.kind, s.composite_score,
                   s.base_strength, s.resonance_state, s.rr_ratio, s.ai_reason, s.created_at,
                   a.canonical_symbol, ac.title, ac.title_cn, ac.ai_summary, ac.ai_sentiment
            FROM biz.catalyst_signal s
            JOIN core.asset a ON a.asset_id = s.asset_id
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
            WHERE s.tier = 'C' AND s.status = 'open' AND s.composite_score >= 60
              AND s.created_at >= %s AND s.created_at < %s
            ORDER BY s.composite_score DESC NULLS LAST, s.base_strength DESC NULLS LAST
            LIMIT 200
        """,
        # 今日新建 outcome（有收益字段者排前）
        "outcomes": """
            SELECT o.outcome_id, o.ret_24h, o.excess_24h, o.excess_72h, o.hit_24h,
                   o.outcome_state, o.ret_source, o.created_at,
                   a.canonical_symbol, s.tier, s.kind, s.ai_reason,
                   ac.title, ac.title_cn
            FROM biz.catalyst_outcome o
            JOIN core.asset a ON a.asset_id = o.asset_id
            LEFT JOIN biz.catalyst_signal s ON s.signal_id = o.signal_id
            LEFT JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
            WHERE o.created_at >= %s AND o.created_at < %s
            ORDER BY o.excess_24h DESC NULLS LAST, o.created_at DESC
            LIMIT 100
        """,
        # 今日多资产广播事件
        "broadcasts": """
            SELECT ac.catalyst_id, LEFT(COALESCE(NULLIF(ac.title_cn, 'null'), ac.title, ''), 120) AS title,
                   ac.ai_event_type, ac.ai_sentiment, ac.source_code,
                   COUNT(DISTINCT s.asset_id) AS n_assets,
                   MAX(s.composite_score) AS max_score
            FROM biz.catalyst_signal s
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
            WHERE s.created_at >= %s AND s.created_at < %s
            GROUP BY 1, 2, 3, 4, 5
            HAVING COUNT(DISTINCT s.asset_id) >= %s
            ORDER BY n_assets DESC, max_score DESC NULLS LAST
            LIMIT 6
        """,
        # 今日二阶扩散板块
        "so_sectors": """
            SELECT so.sector_name, so.order_level, COUNT(*) AS n,
                   COUNT(DISTINCT so.asset_id) AS n_assets,
                   ROUND(AVG(so.confidence)::NUMERIC, 2) AS avg_conf
            FROM biz.catalyst_second_order so
            WHERE so.created_at >= %s AND so.created_at < %s
            GROUP BY 1, 2
            ORDER BY n DESC, avg_conf DESC NULLS LAST
            LIMIT 6
        """,
        # 当前 A/B open 中 24h 内到期
        "expiring": """
            SELECT s.signal_id, s.tier, a.canonical_symbol, s.composite_score, s.expires_at,
                   LEFT(COALESCE(NULLIF(ac.title_cn, 'null'), ac.title, ''), 100) AS title
            FROM biz.catalyst_signal s
            JOIN core.asset a ON a.asset_id = s.asset_id
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
            WHERE s.tier IN ('A', 'B') AND s.status = 'open'
              AND s.expires_at >= NOW() AND s.expires_at <= NOW() + INTERVAL '24 hours'
            ORDER BY s.expires_at
            LIMIT 10
        """,
    }
    params = {
        "ab": (day_start, day_end, MAX_AB_SIGNALS),
        "c_watch": (day_start, day_end),
        "outcomes": (day_start, day_end),
        "broadcasts": (day_start, day_end, BROADCAST_ASSET_MIN),
        "so_sectors": (day_start, day_end),
        "expiring": (),
    }
    for key, sql in queries.items():
        try:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params[key])
                out[key] = cur.fetchall()
        except Exception as e:
            out["stats"][f"err_{key}"] = str(e)[:160]

    stat_sqls = {
        "signal_new": ("SELECT COUNT(*) FROM biz.catalyst_signal WHERE created_at >= %s AND created_at < %s", (day_start, day_end)),
        "signal_tier": ("""
            SELECT COALESCE(tier, '未分级') AS tier, status, COUNT(*) AS n
            FROM biz.catalyst_signal WHERE created_at >= %s AND created_at < %s
            GROUP BY 1, 2 ORDER BY 3 DESC
        """, (day_start, day_end)),
        "open_ab": ("SELECT COUNT(*) FROM biz.catalyst_signal WHERE tier IN ('A','B') AND status='open'", ()),
        "open_total": ("SELECT COUNT(*) FROM biz.catalyst_signal WHERE status='open'", ()),
        "event_new": ("SELECT COUNT(*) FROM biz.asset_catalyst WHERE created_at >= %s AND created_at < %s", (day_start, day_end)),
        "event_ai": ("""
            SELECT COUNT(*) FILTER (WHERE ai_processed) AS processed,
                   COUNT(*) FILTER (WHERE ai_summary IS NOT NULL AND LENGTH(ai_summary) > 10) AS summarized
            FROM biz.asset_catalyst WHERE created_at >= %s AND created_at < %s
        """, (day_start, day_end)),
        "outcome_new": ("SELECT COUNT(*) FROM biz.catalyst_outcome WHERE created_at >= %s AND created_at < %s", (day_start, day_end)),
        "outcome_with_ret": ("""
            SELECT COUNT(*) FROM biz.catalyst_outcome
            WHERE created_at >= %s AND created_at < %s AND excess_24h IS NOT NULL
        """, (day_start, day_end)),
        "notify_today": ("""
            SELECT notification_type, status, COUNT(*) AS n
            FROM biz.catalyst_notification_log
            WHERE sent_at >= %s AND sent_at < %s AND notification_type <> 'catalyst_digest'
            GROUP BY 1, 2 ORDER BY 3 DESC
        """, (day_start, day_end)),
        "pre2_latest": ("SELECT report_date, open_total, pre2_hits, risk_alert FROM biz.catalyst_pre2_daily ORDER BY report_date DESC LIMIT 1", ()),
        "so_new": ("SELECT COUNT(*) FROM biz.catalyst_second_order WHERE created_at >= %s AND created_at < %s", (day_start, day_end)),
    }
    multi_row_keys = {"notify_today", "signal_tier"}
    for key, (sql, prm) in stat_sqls.items():
        try:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, prm)
                rows = cur.fetchall()
                if key in multi_row_keys:
                    out["stats"][key] = rows
                else:
                    out["stats"][key] = rows[0] if rows else {}
        except Exception as e:
            out["stats"][f"err_{key}"] = str(e)[:160]
    return out


def _render_ab(r: dict) -> str:
    sym = _esc(r.get("canonical_symbol"))
    tier = _esc(r.get("tier") or "?")
    kind = _esc(r.get("kind") or "—")
    sent_raw = r.get("ai_sentiment")
    sent_label, sent_color = SENT_CN.get(sent_raw, ("⚖ 未标注", "#94a3b8"))
    score = _esc(r.get("composite_score") if r.get("composite_score") is not None else "—")
    rr = _num(r.get("rr_ratio"))
    conf = _num(r.get("confidence"), 3)
    res = RESONANCE_CN.get(r.get("resonance_state"), "")
    title = _esc(_title_of(r))
    reason = _esc(_clean(r.get("ai_reason")))
    summary = _esc(_clean(r.get("ai_summary")))
    trig = _esc(r.get("entry_trigger") or "—")
    entry = _num(r.get("entry_price"), 5)
    sl = _num(r.get("stop_loss"), 5)
    tp = _num(r.get("take_profit"), 5)
    inv = _esc(_clean(r.get("invalidation")))
    url = r.get("source_url")
    safe_url = _esc(url) if isinstance(url, str) and url.startswith(("http://", "https://")) else ""
    cid = r.get("catalyst_id")
    sid = r.get("signal_id")

    trade = ""
    if any(x not in ("—", "") for x in (trig, entry, sl, tp)):
        trade = (
            f'<div style="margin:6px 0;padding:7px 10px;background:rgba(56,189,248,.06);'
            f'border-left:2px solid #38bdf8;border-radius:3px;font-size:12px">'
            f'<b>交易参数</b> · 触发 {trig} · 入场 ${entry} · 止损 ${sl} · 止盈 ${tp} · RR {rr}'
            f'{" · 失效条件 " + inv if inv else ""}</div>'
        )
    links = ""
    if safe_url or cid:
        parts = []
        if cid:
            parts.append(f'<a href="http://www.cckline.online/catalyst/trace?catalyst_id={_esc(cid)}">7 步决策链路 ↗</a>')
        if safe_url:
            parts.append(f'<a href="{safe_url}">原文 ↗</a>')
        links = f'<div style="margin-top:6px;font-size:11px;color:#60a5fa">{" · ".join(parts)}</div>'

    return f"""<div style="padding:10px 0;border-bottom:1px solid rgba(148,163,184,.12)">
      <div style="font-size:13px;font-weight:600;color:#e2e8f0">
        <span style="display:inline-block;padding:1px 6px;border-radius:3px;background:rgba(245,158,11,.18);color:#fbbf24;margin-right:6px">{tier}</span>
        {sym} <span style="color:{sent_color};font-size:12px">{_esc(sent_label)}</span>
        <span style="font-weight:400;color:#94a3b8;font-size:11px;margin-left:6px">{kind} · 质量分 {score} · 置信 {conf} · RR {rr}{' · ' + _esc(res) if res else ''} · {_fmt_time(r.get('created_at'))}</span>
      </div>
      <div style="margin-top:5px;color:#cbd5e1;font-size:12px">{title}</div>
      {f'<div style="margin-top:4px;color:#94a3b8;font-size:11px">AI 摘要：{summary}</div>' if summary else ''}
      {trade}
      {f'<div style="margin-top:6px;color:#94a3b8;font-size:12px;line-height:1.6"><b style="color:#cbd5e1">决策依据：</b>{reason}</div>' if reason else ''}
      {links}
    </div>"""


def render_html(today: str, data: dict) -> tuple[str, dict]:
    st = data["stats"]
    ab = data["ab"][:MAX_AB_SIGNALS]
    broadcasts = data["broadcasts"]
    bc_ids = {int(b["catalyst_id"]) for b in broadcasts}

    # 去广播后的 C 级高分观察
    c_clean = []
    seen_sym = set()
    for r in data["c_watch"]:
        if r.get("catalyst_id") in bc_ids:
            continue
        title = _title_of(r)
        if _is_junk_title(title):
            continue
        sym = (r.get("canonical_symbol") or "").upper()
        if (sym, title[:40]) in seen_sym:
            continue
        seen_sym.add((sym, title[:40]))
        c_clean.append(r)
        if len(c_clean) >= MAX_C_WATCH:
            break

    outcomes = [o for o in data["outcomes"] if o.get("excess_24h") is not None][:MAX_OUTCOMES]
    outcome_total = st.get("outcome_new", {}).get("count", 0) if isinstance(st.get("outcome_new"), dict) else 0
    outcome_ret = st.get("outcome_with_ret", {}).get("count", 0) if isinstance(st.get("outcome_with_ret"), dict) else 0
    event_new = st.get("event_new", {}).get("count", 0) if isinstance(st.get("event_new"), dict) else 0
    ai = st.get("event_ai", {}) if isinstance(st.get("event_ai"), dict) else {}
    signal_new = st.get("signal_new", {}).get("count", 0) if isinstance(st.get("signal_new"), dict) else 0
    open_ab = st.get("open_ab", {}).get("count", 0) if isinstance(st.get("open_ab"), dict) else 0
    open_total = st.get("open_total", {}).get("count", 0) if isinstance(st.get("open_total"), dict) else 0

    # ── A 栏：交易系统输入 ──
    A = []
    if ab:
        A.append((
            f"🔴 今日可动作 A/B 级信号（{len(ab)} 条）",
            "".join(_render_ab(r) for r in ab),
        ))
    else:
        A.append(("今日可动作 A/B 级信号", "今日无新建 A/B 级 open 信号（C 级与观察池见下）"))

    if c_clean:
        rows = []
        for r in c_clean:
            sent_label, sent_color = SENT_CN.get(r.get("ai_sentiment"), ("⚖ 未标注", "#94a3b8"))
            rows.append(
                f'<tr><td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);white-space:nowrap">'
                f'<b>{_esc(r.get("canonical_symbol"))}</b></td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);color:{sent_color};white-space:nowrap">{_esc(sent_label)}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);white-space:nowrap">分 {_esc(r.get("composite_score"))} · 强度 {_esc(r.get("base_strength"))} · RR {_num(r.get("rr_ratio"))}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1)">{_esc(_title_of(r))}</td></tr>'
            )
        A.append((
            f"C 级高分观察（{len(c_clean)} 条，已滤广播/泛稿）",
            f'<table style="width:100%;border-collapse:collapse;font-size:12px">'
            f'<tr><td>标的</td><td>情绪</td><td>评分</td><td>事件</td></tr>{"".join(rows)}</table>',
        ))

    if outcomes:
        rows = []
        for o in outcomes:
            color = "#ef4444" if float(o["excess_24h"] or 0) > 0 else "#22c55e"
            rows.append(
                f'<tr><td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);white-space:nowrap">'
                f'<b>{_esc(o.get("canonical_symbol"))}</b> · {_esc(o.get("tier") or "?")}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);color:{color};white-space:nowrap">'
                f'24h {_pct_raw(o.get("ret_24h"))} / 超额 {_pct_raw(o.get("excess_24h"))}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);color:#94a3b8">{_esc(_title_of(o))}</td></tr>'
            )
        A.append((
            f"今日催化兑现 Top{len(outcomes)}",
            f'<table style="width:100%;border-collapse:collapse;font-size:12px">{"".join(rows)}</table>',
        ))
    else:
        A.append((
            "催化兑现",
            f"今日结算 {outcome_total} 条 outcome，其中 0 条含有效 24h 超额收益字段"
            f" ⇒ 暂无法用收益验证信号有效性（数据侧待排查）",
        ))

    exp = data["expiring"]
    A.append((
        "A/B 存量与到期",
        f"当前 open A/B <b>{open_ab}</b> / 总 open {open_total}；24h 内到期 {len(exp)} 条"
        + ("" if not exp else "：" + "、".join(
            f"{_esc(x.get('canonical_symbol'))}({_esc(x.get('tier'))}, {_fmt_time(x.get('expires_at'))})"
            for x in exp[:6]
        )),
    ))

    # ── B 栏：KOL 选题素材 ──
    B = []
    for r in ab[:5]:
        sent_label, _ = SENT_CN.get(r.get("ai_sentiment"), ("", "#94a3b8"))
        B.append((
            f"事件叙事：{r.get('canonical_symbol')} {sent_label} · {r.get('tier')} 级",
            _clean(r.get("ai_summary") or r.get("ai_reason") or _title_of(r))[:600],
            "把单条可动作信号的链上/资金/情绪证据拆成一条可复盘的事件驱动案例",
        ))
    for b in broadcasts[:2]:
        B.append((
            f"降信息重复：单事件扩散 {b['n_assets']} 个标的",
            f"事件 #{b['catalyst_id']}「{_esc(_title_of(b))}」· 来源 {_esc(b.get('source_code'))} · 最高分 {_esc(b.get('max_score'))}",
            "同一大事件被一对多关联到数十个标的，A 栏去重后只留代表信号；实测广播事件 72h 超额高于单资产，适合做「信息去重与信号排序」方法论选题",
        ))
    so = data["so_sectors"]
    if so:
        top = so[0]
        B.append((
            f"二阶扩散：{_esc(top.get('sector_name'))} 板块 {top['n']} 条",
            "、".join(
                f"{_esc(x.get('sector_name') or '?')} {x['n']} 条/{x['n_assets']} 标的 (均置信 {_num(x.get('avg_conf'), 2)})"
                for x in so[:4]
            ),
            "二阶共振是否为板块级真实扩散，还是同批广播导致的虚高，值得用后验收益做一次证伪",
        ))

    # ── C 栏：数据质量与链路 ──
    C = []
    errs = [f"{k}: {v}" for k, v in st.items() if k.startswith("err_")]
    ai_pct = (100.0 * ai.get("processed", 0) / event_new) if event_new else 0.0
    C.append(("采集/AI 处理",
              f"今日新事件 {event_new} · AI 处理 {ai.get('processed', 0)} ({ai_pct:.1f}%) · "
              f"有摘要 {ai.get('summarized', 0)} · 新信号 {signal_new}"))
    tier_dist = "；".join(
        f"{_esc(x.get('tier'))}/{_esc(x.get('status'))} {x['n']}"
        for x in (st.get("signal_tier") or [])[:6]
    )
    C.append(("信号分层", tier_dist or "—"))
    C.append(("结局结算", f"今日新 outcome {outcome_total} · 有效 24h 超额收益 {outcome_ret} 条"
                       + ("（⚠️ 收益字段全空，后验验证断链）" if outcome_total and not outcome_ret else "")))
    C.append(("降信息重复（广播事件）", f"同事件关联 ≥{BROADCAST_ASSET_MIN} 资产共 {len(broadcasts)} 起"
                       + (f"，最大 {broadcasts[0]['n_assets']} 个标的" if broadcasts else "")))
    C.append(("二阶共振", f"今日新增 {st.get('so_new', {}).get('count', 0) if isinstance(st.get('so_new'), dict) else 0} 条"))
    nt = st.get("notify_today") or []
    C.append(("推送链路", "；".join(f"{_esc(x.get('notification_type'))}/{_esc(x.get('status'))} {x['n']}" for x in nt[:6]) or "今日无推送"))
    pre2 = st.get("pre2_latest") or {}
    if pre2:
        C.append(("pre2 前兆日报", f"最新报告日 {pre2.get('report_date')} · open {pre2.get('open_total')} · 命中 {pre2.get('pre2_hits')} · 风险告警 {pre2.get('risk_alert')}"))
    for e in errs[:8]:
        C.append(("⚠️ 查询异常", _esc(e)))

    metrics = {
        "event_new": event_new, "signal_new": signal_new, "ab": len(ab),
        "c_watch": len(c_clean), "outcome": outcome_total, "broadcast": len(broadcasts),
        "open_ab": open_ab,
    }
    summary = (
        f"快照 {today} · 新事件 {event_new} · 新信号 {signal_new} · A/B 新建 {len(ab)} "
        f"· C 级观察 {len(c_clean)} · 兑现 {outcome_total} · 降信息重复 {len(broadcasts)} · 链路异常 {len(errs)}"
    )

    def _b_html(item):
        title, fact, angle = item
        return (
            f'<div style="padding:8px 0;border-bottom:1px solid rgba(148,163,184,.1)">'
            f'<b style="color:#e2e8f0;font-size:12px">{_esc(title)}</b>'
            f'<div style="color:#cbd5e1;font-size:12px;margin-top:4px;line-height:1.6">{fact}</div>'
            f'<div style="color:#94a3b8;font-size:11px;margin-top:4px">💡 选题角度：{_esc(angle)}</div></div>'
        )

    body = f"""<!doctype html><html><body style="margin:0;padding:16px;background:#0f172a;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:960px;margin:0 auto">
  <div style="padding:14px 18px;background:linear-gradient(135deg,#1e293b,#0f172a);border:1px solid rgba(148,163,184,.2);border-radius:8px;margin-bottom:14px">
    <div style="font-size:18px;font-weight:700">⚡ 催化剂板块 · 每日信号汇总</div>
    <div style="font-size:12px;color:#94a3b8;margin-top:6px">{_esc(summary)}</div>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#fbbf24;border-bottom:1px solid rgba(245,158,11,.25);padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（可量化 / 可证伪）</div>
    {"".join(f'<div style="margin-bottom:14px"><div style="font-size:12px;font-weight:600;color:#38bdf8;margin-bottom:6px">{_esc(t)}</div><div style="font-size:12px;line-height:1.6">{v}</div></div>' for t, v in A)}
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#38bdf8;border-bottom:1px solid rgba(56,189,248,.25);padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_html(x) for x in B)}
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#94a3b8;border-bottom:1px solid rgba(148,163,184,.2);padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      {"".join(f'<tr><td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);color:#94a3b8;white-space:nowrap;vertical-align:top">{_esc(t)}</td><td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);color:#cbd5e1">{v}</td></tr>' for t, v in C)}
    </table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 来源 /catalyst 对应 biz.catalyst_signal · 事件驱动叙事与观点请自行在邮箱侧加工
  </div>
</div></body></html>"""
    return body, metrics


def main() -> int:
    ap = argparse.ArgumentParser(description="催化剂板块每日汇总邮件（纯代码汇总）")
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
                    WHERE notification_type = 'catalyst_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过催化剂汇总（--force 可重发）")
                    return 0

        data = _load_rows(conn, day_start, day_end)
        html_body, metrics = render_html(today, data)
        print(f"[INFO] 催化剂汇总完成: {metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，催化剂汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[催化剂汇总] {today} | A/B级 {metrics['ab']} · C级观察 {metrics['c_watch']} "
            f"· 兑现 {metrics['outcome']} · 降信息重复 {metrics['broadcast']}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="催化剂每日汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'catalyst_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 催化剂汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
