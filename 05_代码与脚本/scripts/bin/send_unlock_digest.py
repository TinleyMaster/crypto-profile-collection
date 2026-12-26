#!/usr/bin/env python3
"""解锁追踪每日汇总邮件（纯代码只读，对应首页 #unlock 板块）。

直读已落库底表，零外部 API、零 LLM、零重算、零 DDL：
  - biz.asset_unlock_event：未来 7 日解锁事件（同日同资产合并求和）
  - biz.asset_unlock_pressure：72h 内按资产去重的最新抛压榜
  - biz.asset_unlock_reaction：历史解锁后表现（按 reaction_grade 聚合 + 与当下抛压交叉）

  - A 栏「交易系统输入」：未来 7 日大额解锁、抛压榜 TOP5、历史解锁反应分档、
    高抛压 × 历史反应交叉（可动作假设）
  - B 栏「KOL 选题素材」：巨额解锁与受益方、高抛压却历史抗解禁的反差、同日集中解锁
  - C 栏「数据质量与链路异常」：底表新鲜度、占比字段缺失、反应样本覆盖

发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）；
幂等复用 biz.catalyst_notification_log（notification_type='unlock_digest'）。

用法：
    python send_unlock_digest.py              # 汇总 + 幂等发送
    python send_unlock_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_unlock_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：unlock_digest（09:25 Asia/Shanghai）。
"""
from __future__ import annotations

import argparse
import html
import os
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
WINDOW_DAYS = 7
MIN_VALUE_USD = 5e6
MIN_RATIO_MCAP = 5.0
TOP_UNLOCKS = 10
TOP_PRESSURE = 5
STALE_DAYS = 3


# ══════════════════════════════════════════════════════════════════
# 格式化工具（中国习惯：涨/流入红、跌/流出绿；全字段 escape）
# ══════════════════════════════════════════════════════════════════

def _esc(v) -> str:
    if v is None:
        return "—"
    return html.escape(str(v), quote=True)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _d(v) -> str:
    if isinstance(v, datetime):
        return v.astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    if isinstance(v, date):
        return v.isoformat()
    return _esc(v)


def _usd(v, signed: bool = False) -> str:
    f = _f(v)
    if f is None:
        return "—"
    sign = ("+" if (signed and f > 0) else ("-" if f < 0 else ""))
    a = abs(f)
    if a >= 1e9:
        return f"{sign}${a/1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a/1e6:.1f}M"
    if a >= 1e3:
        return f"{sign}${a/1e3:.1f}K"
    return f"{sign}${a:.0f}"


def _pct(v, signed: bool = True, d: int = 2) -> str:
    f = _f(v)
    if f is None:
        return "—"
    return f"{f:+.{d}f}%" if signed else f"{f:.{d}f}%"


def _cls(v) -> str:
    f = _f(v)
    if f is None:
        return "#94a3b8"
    if f > 0:
        return "#f87171"
    if f < 0:
        return "#4ade80"
    return "#cbd5e1"


def _span(v, text: str | None = None, bold: bool = False) -> str:
    t = text if text is not None else _pct(v)
    w = "font-weight:700;" if bold else ""
    return f'<span style="color:{_cls(v)};{w}">{_esc(t)}</span>'


def _a_row(tag: str, text: str) -> str:
    return (
        '<tr><td style="padding:6px 8px;border-bottom:1px solid rgba(148,163,184,.12);'
        'vertical-align:top;white-space:nowrap;color:#94a3b8;font-size:12px;width:150px">'
        f'{_esc(tag)}</td><td style="padding:6px 8px;border-bottom:1px solid rgba(148,163,184,.12);'
        f'font-size:12.5px;line-height:1.65">{text}</td></tr>'
    )


def _b_item(title: str, basis: str, angle: str) -> str:
    return (
        '<div style="padding:9px 11px;margin-bottom:8px;background:rgba(15,23,42,.55);'
        'border-left:3px solid #38bdf8;border-radius:4px">'
        f'<div style="font-weight:700;font-size:13px;color:#e2e8f0">{_esc(title)}</div>'
        f'<div style="font-size:12px;color:#94a3b8;margin-top:4px">数据依据：{basis}</div>'
        f'<div style="font-size:12px;color:#cbd5e1;margin-top:3px">可切角度：{_esc(angle)}</div>'
        '</div>'
    )


def _grade_cls(grade: str | None) -> str:
    g = grade or ""
    if "即崩" in g:
        return "#4ade80"
    if "抗解禁" in g:
        return "#f87171"
    return "#94a3b8"


# ══════════════════════════════════════════════════════════════════
# 只读取数
# ══════════════════════════════════════════════════════════════════

def _load(conn) -> dict:
    data: dict = {"errors": [], "upcoming": [], "pressure": [], "grades": [], "freshness": {}}
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cur:
        # 1. 未来 7 日大额解锁（同日同资产合并求和，带 beneficiary / reaction_grade）
        try:
            cur.execute("""
                WITH agg AS (
                    SELECT e.asset_id, e.unlock_date,
                           SUM(COALESCE(e.unlock_value_usd, 0)) AS value_usd,
                           MAX(e.unlock_ratio_mcap) AS ratio_mcap,
                           MAX(e.unlock_ratio_circulating) AS ratio_circ,
                           STRING_AGG(DISTINCT COALESCE(e.beneficiary_type, ''), ',')
                               FILTER (WHERE COALESCE(e.beneficiary_type, '') <> '') AS beneficiaries,
                           COUNT(*) AS event_cnt
                    FROM biz.asset_unlock_event e
                    WHERE e.unlock_date BETWEEN CURRENT_DATE AND CURRENT_DATE + %s * INTERVAL '1 day'
                    GROUP BY e.asset_id, e.unlock_date
                )
                SELECT a.canonical_symbol, agg.unlock_date, agg.value_usd, agg.ratio_mcap,
                       agg.ratio_circ, agg.beneficiaries, agg.event_cnt,
                       r.reaction_grade, r.excess7_mean, r.up_rate_7
                FROM agg
                JOIN core.asset a ON a.asset_id = agg.asset_id
                LEFT JOIN biz.asset_unlock_reaction r
                       ON r.asset_id = agg.asset_id
                      AND r.as_of = (SELECT MAX(as_of) FROM biz.asset_unlock_reaction)
                WHERE agg.value_usd >= %s OR COALESCE(agg.ratio_mcap, 0) >= %s
                ORDER BY agg.value_usd DESC NULLS LAST, agg.unlock_date ASC
                LIMIT %s
            """, (WINDOW_DAYS, MIN_VALUE_USD, MIN_RATIO_MCAP, TOP_UNLOCKS))
            data["upcoming"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"未来解锁查询失败: {str(e)[:120]}")

        # 全窗口统计（含未达阈值的条目，用于 C 栏口径与 B 栏集中度）
        try:
            cur.execute("""
                SELECT COUNT(*) AS events,
                       COUNT(DISTINCT asset_id) AS assets,
                       SUM(COALESCE(unlock_value_usd, 0)) AS total_usd,
                       COUNT(*) FILTER (WHERE unlock_ratio_mcap IS NULL) AS no_ratio
                FROM biz.asset_unlock_event
                WHERE unlock_date BETWEEN CURRENT_DATE AND CURRENT_DATE + %s * INTERVAL '1 day'
            """, (WINDOW_DAYS,))
            data["window_stat"] = cur.fetchone()
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"窗口统计失败: {str(e)[:120]}")

        # 2. 抛压榜：72h 内按 asset 取最新一行（按 asset 分批计算，不能用全局 max(calculated_at)）
        try:
            cur.execute("""
                WITH p AS (
                    SELECT DISTINCT ON (asset_id) *
                    FROM biz.asset_unlock_pressure
                    WHERE calculated_at >= NOW() - INTERVAL '72 hours'
                    ORDER BY asset_id, calculated_at DESC
                )
                SELECT a.canonical_symbol, p.unlock_pct_7d, p.unlock_pct_30d, p.pressure_score,
                       p.risk_level, p.next_unlock_date, p.calculated_at,
                       r.reaction_grade, r.excess7_mean, r.up_rate_7
                FROM p
                JOIN core.asset a ON a.asset_id = p.asset_id
                LEFT JOIN biz.asset_unlock_reaction r
                       ON r.asset_id = p.asset_id
                      AND r.as_of = (SELECT MAX(as_of) FROM biz.asset_unlock_reaction)
                ORDER BY p.pressure_score DESC NULLS LAST
                LIMIT %s
            """, (TOP_PRESSURE,))
            data["pressure"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"抛压榜查询失败: {str(e)[:120]}")

        # 3. 历史解锁反应分档（最新 as_of）
        try:
            cur.execute("""
                SELECT reaction_grade, COUNT(*) AS n,
                       ROUND(AVG(excess7_mean)::numeric, 2) AS avg_excess7,
                       ROUND(AVG(up_rate_7)::numeric, 3) AS avg_up7,
                       ROUND(AVG(dump_rate)::numeric, 3) AS avg_dump
                FROM biz.asset_unlock_reaction
                WHERE as_of = (SELECT MAX(as_of) FROM biz.asset_unlock_reaction)
                  AND reaction_grade IS NOT NULL
                GROUP BY reaction_grade
                ORDER BY avg_excess7 DESC NULLS LAST
            """)
            data["grades"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"解锁反应分档查询失败: {str(e)[:120]}")

        # 4. 底表新鲜度
        for key, sql in (
            ("asset_unlock_event", "SELECT MAX(unlock_date) d, COUNT(*) FROM biz.asset_unlock_event"),
            ("asset_unlock_pressure", "SELECT MAX(calculated_at)::date d, COUNT(*) FILTER (WHERE calculated_at>=NOW()-INTERVAL '72 hours') FROM biz.asset_unlock_pressure"),
            ("asset_unlock_reaction", "SELECT MAX(as_of) d, COUNT(*) FILTER (WHERE as_of=(SELECT MAX(as_of) FROM biz.asset_unlock_reaction)) FROM biz.asset_unlock_reaction"),
        ):
            try:
                cur.execute(sql)
                r = cur.fetchone()
                data["freshness"][key] = {"date": _d(r["d"]), "n": int(r["count"] or 0)}
            except Exception as e:
                conn.rollback()
                data["errors"].append(f"新鲜度 {key}: {str(e)[:90]}")
    return data


# ══════════════════════════════════════════════════════════════════
# 栏目构建
# ══════════════════════════════════════════════════════════════════

def build_sections(data: dict):
    A, B, C = [], [], []
    up = data.get("upcoming") or []
    pr = data.get("pressure") or []
    grades = data.get("grades") or []
    ws = data.get("window_stat") or {}
    metrics = {
        "upcoming": len(up),
        "pressure": len(pr),
        "total_usd": sum(_f(r["value_usd"]) or 0 for r in up),
        "errors": len(data.get("errors") or []),
    }

    # ── A1：未来 7 日大额解锁 ──
    if up:
        rows_html = []
        for r in up:
            ratio = _pct(r["ratio_mcap"], signed=False)
            g = r.get("reaction_grade")
            g_html = (
                f'<span style="color:{_grade_cls(g)}">{_esc(g)}</span>'
                if g else '<span style="color:#64748b">无历史反应</span>'
            )
            ex = _span(r["excess7_mean"], _pct(r["excess7_mean"])) if r.get("excess7_mean") is not None else "—"
            rows_html.append(
                f"· <b>{_esc(r['canonical_symbol'])}</b> {_d(r['unlock_date'])} "
                f"<b>{_usd(r['value_usd'])}</b> · 占市值 {_esc(ratio)}"
                f" · 受益 {_esc((r['beneficiaries'] or '').replace(',', '/'))}"
                f" · 历史反应 {g_html}(7d 超额 {ex})"
            )
        A.append(("未来 7 日大额解锁", "<br>".join(rows_html)))
    else:
        A.append(("未来 7 日大额解锁", f"无 ≥{_usd(MIN_VALUE_USD)} 或 ≥{MIN_RATIO_MCAP:.0f}% 市值的解锁事件"))

    # ── A2：抛压榜 ──
    if pr:
        rows_html = [
            f"· <b>{_esc(r['canonical_symbol'])}</b> 抛压分 {_esc(r['pressure_score'])}"
            f" · 7d {_esc(_pct(r['unlock_pct_7d'], False))}"
            f" · 下次 {_d(r['next_unlock_date'])}"
            f" · 等级 {_esc(r['risk_level'])}"
            + (f" · 历史反应 <span style=\"color:{_grade_cls(r['reaction_grade'])}\">{_esc(r['reaction_grade'])}</span>"
               f"({_span(r['excess7_mean'], _pct(r['excess7_mean']))})" if r.get("reaction_grade") else "")
            for r in pr
        ]
        A.append(("抛压榜 TOP5", "<br>".join(rows_html)))
    else:
        A.append(("抛压榜 TOP5", "72h 内无有效抛压数据"))

    # ── A3：历史解锁反应分档 ──
    usable = [g for g in grades if g["reaction_grade"] not in ("无数据", "样本不足")]
    if usable:
        bits = [
            f"{_esc(g['reaction_grade'])}：n={g['n']} · 7d 超额 {_span(g['avg_excess7'], _pct(g['avg_excess7']))}"
            f" · 上涨率 {_esc(_pct((_f(g['avg_up7']) or 0) * 100, False, 1))}"
            for g in usable
        ]
        crash = [g for g in usable if "即崩" in str(g["reaction_grade"])]
        crash_n = sum(int(g["n"]) for g in crash)
        total_n = sum(int(g["n"]) for g in usable)
        A.append(("历史反应分档（可证伪基准）",
                  " · ".join(bits)
                  + (f"<br>证伪结论：解禁即崩类占有效样本 {crash_n}/{total_n}"
                     f"（{_pct(crash_n / total_n * 100 if total_n else 0, False, 1)}），"
                     "解锁不是单边利空，需按反应分档做条件假设" if total_n else "")))
    else:
        A.append(("历史反应分档（可证伪基准）", "最新一期无有效反应分档"))

    # ── A4：高抛压 × 历史反应交叉（可动作假设） ──
    cross = [
        r for r in pr
        if r.get("reaction_grade") and (_f(r["excess7_mean"]) is not None)
    ]
    if cross:
        bear = [r for r in cross if "即崩" in str(r["reaction_grade"])]
        bull = [r for r in cross if "抗解禁" in str(r["reaction_grade"])]
        lines = []
        if bear:
            lines.append("规避候选（高抛压 + 历史解禁即崩）：" + "、".join(
                f"{_esc(r['canonical_symbol'])}(7d 超额 {_pct(r['excess7_mean'])})" for r in bear[:4]))
        if bull:
            lines.append("反证候选（高抛压 + 历史抗解禁）：" + "、".join(
                f"{_esc(r['canonical_symbol'])}(7d 超额 {_pct(r['excess7_mean'])})" for r in bull[:4]))
        if lines:
            A.append(("高抛压 × 历史反应", "<br>".join(lines)))

    # ── B 栏：KOL 选题素材 ──
    mega = [r for r in up if (_f(r["value_usd"]) or 0) >= 1e8]
    if mega:
        top = mega[0]
        B.append((
            f"{_esc(top['canonical_symbol'])} 单笔解锁 {_usd(top['value_usd'])}，占市值 {_esc(_pct(top['ratio_mcap'], False))}",
            f"{_d(top['unlock_date'])} · 受益方 {_esc((top['beneficiaries'] or '未标注').replace(',', '/'))}"
            + (f" · 历史反应 {_esc(top['reaction_grade'])}" if top.get("reaction_grade") else ""),
            "巨额解锁是「抛压定价 vs 基本面承接」的经典分歧，可对比历史同类事件的实际价格路径"
        ))

    contrarian = [r for r in pr if r.get("reaction_grade") and "抗解禁" in str(r["reaction_grade"])]
    if contrarian:
        r0 = contrarian[0]
        B.append((
            f"抛压分 {_esc(r0['pressure_score'])} 却历史抗解禁：{_esc(r0['canonical_symbol'])}",
            f"压力等级 {_esc(r0['risk_level'])} · 历史 7d 超额 {_pct(r0['excess7_mean'])} · 上涨率 "
            + (_pct((_f(r0["up_rate_7"]) or 0) * 100, False, 1) if r0.get("up_rate_7") is not None else "—"),
            "市场惯用「解锁=砸盘」叙事，反例适合做条件化事件研究：什么筹码结构下解锁反而被吸收"
        ))

    by_day = defaultdict(list)
    for r in up:
        by_day[str(r["unlock_date"])].append(r)
    crowd = sorted(by_day.items(), key=lambda kv: -sum(_f(x["value_usd"]) or 0 for x in kv[1]))
    if crowd and sum(_f(x["value_usd"]) or 0 for x in crowd[0][1]) >= 5e7:
        d0, items = crowd[0]
        B.append((
            f"同日集中解锁：{_esc(d0)} 共 {len(items)} 个大额标的",
            "、".join(f"{_esc(x['canonical_symbol'])} {_usd(x['value_usd'])}" for x in items[:5])
            + f"，合计 {_usd(sum(_f(x['value_usd']) or 0 for x in items))}",
            "集中解禁日的板块流动性承压与资金轮动，适合做「日历风险」选题"
        ))

    if not B:
        B.append(("暂无可提炼素材", "本日解锁事件与抛压榜未形成强反差", "待大额事件或反例出现后复核"))

    # ── C 栏：数据质量与链路异常 ──
    fresh = data.get("freshness") or {}
    today = date.today()
    for key, v in fresh.items():
        if key == "asset_unlock_event":
            continue
        d_str = v.get("date") or "—"
        try:
            lag = (today - date.fromisoformat(d_str[:10])).days
        except (ValueError, TypeError):
            lag = None
        flag = " ⚠️ 滞后" if lag is not None and lag > STALE_DAYS else ""
        C.append((f"新鲜度·{key}", f"最新 {_esc(d_str)} · 相关行数 {v.get('n', 0)}{flag}"))

    ev = (data.get("freshness") or {}).get("asset_unlock_event")
    if ev:
        C.append(("事件表性质", f"含未来排期至 {_esc(ev['date'])}（共 {ev['n']} 行），非日更新鲜度指标"))
    if ws:
        n = int(ws.get("events") or 0)
        no_ratio = int(ws.get("no_ratio") or 0)
        C.append(("未来 7 日窗口",
                  f"{n} 笔事件 / {ws.get('assets')} 个资产 · 合计 {_usd(ws.get('total_usd'))}"
                  f" · 占市值字段缺失 {no_ratio}/{n}（缺失时仅按金额阈值筛选）"))
    for e in data.get("errors") or []:
        C.append(("⚠️ 查询异常", _esc(e)))
    if not (data.get("errors") or []):
        C.append(("链路状态", "✅ 解锁底表查询正常，未触发重算与外部 API"))

    return A, B, C, metrics


def render_html(today: str, A, B, C, metrics: dict) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#0f172a;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:920px;margin:0 auto">
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:17px;font-weight:700;color:#f8fafc">解锁追踪 · 每日汇总（{_esc(today)}）</div>
    <div style="font-size:11px;color:#94a3b8;margin-top:4px">
      未来 7 日大额 {metrics['upcoming']} 项 · 合计 {_esc(_usd(metrics['total_usd']))} · 抛压榜 {metrics['pressure']} 项 · 选题 {len(B)} · 异常 {metrics['errors']}
    </div>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#fbbf24;border-bottom:1px solid rgba(245,158,11,.25);padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（可量化 / 可证伪）</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in A)}</table>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#38bdf8;border-bottom:1px solid rgba(56,189,248,.25);padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_item(t, f, a) for t, f, a in B)}
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#94a3b8;border-bottom:1px solid rgba(148,163,184,.2);padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in C)}</table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 来源首页「解锁追踪」同口径底表 · 红涨绿跌 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="解锁追踪每日汇总邮件（纯代码汇总）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印 HTML，不发送不写日志")
    ap.add_argument("--force", action="store_true", help="忽略当日幂等重发")
    args = ap.parse_args()

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)
    today = date.today().isoformat()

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
                    WHERE notification_type = 'unlock_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过解锁追踪汇总（--force 可重发）")
                    return 0

        data = _load(conn)
        A, B, C, metrics = build_sections(data)
        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 解锁追踪汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，解锁追踪汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[解锁追踪汇总] {today} | 7日大额 {metrics['upcoming']} 项 "
            f"· 合计 {_usd(metrics['total_usd'])} · 抛压 {metrics['pressure']} · 选题 {len(B)}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="解锁追踪汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'unlock_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 解锁追踪汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
