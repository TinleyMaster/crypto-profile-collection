#!/usr/bin/env python3
"""系统体检告警邮件（纯代码只读，单文件）。

设计依据：04_架构与代码方案/每日信号汇总设计_cckline_2026-12-24.md
定位演进：最初为逐板块综合汇总；各板块独立汇总邮件（盘面变化与触发 09:05、
板块资金净流入 09:20、KOL 21:30、催化剂 21:45）上线后，本邮件降级为
「系统体检告警」——不再复制板块明细、不产出 KOL 选题，只报：
  - A 栏：昨日信号真实 T+1 兑现 1 行（与 09:05 邮件同口径，复用其实现）
  - C 栏：任务心跳/失败、关键快照新鲜度、汇总邮件送达状态、数据质量异常

原则：无异常不占版面；异常不截断（MAX_C=40），避免隐藏故障。
纯代码只读，不调 LLM、不重算、不触发采集；发信复用 EmailNotifier（SMTP_TO）。

用法：
    python send_daily_signal_digest.py              # 汇总 + 幂等发送
    python send_daily_signal_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_daily_signal_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：daily_signal_digest（09:10 Asia/Shanghai，08:30 快照之后）。
"""
from __future__ import annotations

import argparse
import html
import os
import sys
from datetime import date, timedelta

_here = os.path.dirname(os.path.abspath(__file__))
_code_root = os.path.dirname(os.path.dirname(_here))
for cand in (os.path.join(_code_root, "workbench"), "/app", _code_root, _here):
    if cand and os.path.isdir(cand) and cand not in sys.path:
        sys.path.insert(0, cand)
_scripts_src = os.path.join(_code_root, "scripts", "src")
if os.path.isdir(_scripts_src) and _scripts_src not in sys.path:
    sys.path.insert(0, _scripts_src)

MAX_A = 2
MAX_C = 40

# 关键快照新鲜度阈值（天）：超阈值才报，正常不占版面
FRESHNESS_RULES = (
    ("大盘早报快照", "biz.daily_brief_snapshot", "brief_date", 1),
    ("大盘总览快照", "biz.market_overview_snapshot", "snap_date", 1),
    ("宏观日频", "biz.macro_market_daily", "metric_date", 3),
    ("稳定币供应", "biz.stablecoin_supply_daily", "metric_date", 3),
)

# 心跳超时阈值（小时）：对齐 scan_daemon.TASK_DEFS 周期 × 3 与
# check_scan_freshness.HEARTBEAT_MAX_AGE_MIN，避免日频/周频任务被「2 小时」误报。
# __daemon__ 只是进程启动标记，不是周期任务（其存活由各采集任务心跳共同证明），故不纳入。
HEARTBEAT_MAX_AGE_HOURS = {
    "scan_klines": 0.25,          # 5min × 3
    "scan_oi_cvd": 0.25,
    "scan_liquidation": 0.25,
    "prune_scan_data": 72.0,      # 24h × 3
    "refresh_stable_groups": 504.0,  # 7d × 3
}

# 每日应送达的板块汇总邮件（检查昨日送达状态，避免误报当日尚未到点的任务）
DIGEST_TYPES = (
    "market_change_digest",
    "daily_signal_digest",
    "sector_flow_digest",
    "unlock_digest",
    "backtest_digest",
    "onchain_alert_digest",
    "kol_digest",
    "catalyst_digest",
)


# ══════════════════════════════════════════════════════════════════
# 格式化工具（全字段过 escape，避免脏文本破坏 HTML）
# ══════════════════════════════════════════════════════════════════

def _esc(v) -> str:
    if v is None:
        return "—"
    return html.escape(str(v), quote=True)


def _pct(v, signed: bool = True) -> str:
    try:
        return f"{float(v):+.2f}%" if signed else f"{float(v):.2f}%"
    except (TypeError, ValueError):
        return "—"


def _ts(v) -> str:
    if v is None:
        return "—"
    try:
        return v.strftime("%m-%d %H:%M")
    except Exception:
        return str(v)[:16]


def _a_row(tag: str, text: str) -> str:
    return f"<tr><td style='white-space:nowrap;color:#64748b;font-size:11px'>{_esc(tag)}</td><td>{text}</td></tr>"


def _c_row(tag: str, text: str) -> str:
    return f"<tr><td style='white-space:nowrap;color:#b45309;font-size:11px'>{_esc(tag)}</td><td>{text}</td></tr>"


# ══════════════════════════════════════════════════════════════════
# 1. 任务心跳 / 失败 / 快照模块报错 / 数据质量异常
# ══════════════════════════════════════════════════════════════════

def _collect_tasks(cur, payload: dict, C: list, metrics: dict):
    issues = 0
    cur.execute("""
        SELECT task, last_ok_at,
               (NOW() - last_ok_at) AS age,
               LEFT(COALESCE(last_error,''), 140) AS err
        FROM biz.scan_heartbeat
        WHERE task = ANY(%s)
          AND last_ok_at IS NOT NULL
        ORDER BY last_ok_at NULLS FIRST
    """, (list(HEARTBEAT_MAX_AGE_HOURS),))
    for x in cur.fetchall():
        task = x["task"]
        sla_h = HEARTBEAT_MAX_AGE_HOURS[task]
        age_h = x["age"].total_seconds() / 3600.0 if x["age"] is not None else None
        if x["err"] or age_h is None or age_h > sla_h:
            why = x["err"] or (f"超 SLA {sla_h:g}h（实际 {age_h:.1f}h）"
                               if age_h is not None else "无成功记录")
            C.append(("心跳异常", f"{_esc(task)} · 最后成功 {_ts(x['last_ok_at'])} · {_esc(why)}"))
            issues += 1

    cur.execute("""
        SELECT task_id, name, LEFT(COALESCE(error,''), 140) AS err
        FROM sys.task
        WHERE status = 'failed' AND ended_at >= NOW() - INTERVAL '24 hours'
        ORDER BY ended_at DESC LIMIT 10
    """)
    for x in cur.fetchall():
        C.append(("任务失败", f"{_esc(x['task_id'])} {_esc(x['name'])} · {_esc(x['err'])}"))
        issues += 1

    dq = payload.get("data_quality") or []
    for x in dq:
        if str(x.get("status", "ok")).lower() != "ok" or float(x.get("coverage") or 1) < 0.8 or (x.get("lag_days") or 0) >= 3:
            C.append(("数据质量", f"{_esc(x.get('section'))} · status={_esc(x.get('status'))} · "
                                 f"覆盖{_pct(float(x.get('coverage') or 0)*100,False)} · 滞后{_esc(x.get('lag_days'))}天"))
            issues += 1

    # M9_degraded 区分「常态 1 天滞后」与「真实超阈值降级」：
    # 08:30 生成早报时上游日频常仍未更新，lag=1 且 threshold=1 属常态，不应天天当故障刷屏。
    import re as _re
    degraded = payload.get("M9_degraded") or []
    chronic, real = [], []
    for x in degraded:
        s = str(x.get("module") or x.get("section") or x.get("name") or x) if isinstance(x, dict) else str(x)
        m = _re.search(r"滞后(\d+)天,\s*阈值(\d+)天", s)
        if m and int(m.group(1)) <= int(m.group(2)) and int(m.group(1)) <= 1:
            chronic.append(s)
        else:
            real.append(s)
    if real:
        C.append(("降级模块", f"{len(real)} 项超阈值：{_esc('、'.join(real[:8]))}"))
        issues += 1
    if chronic:
        C.append(("降级·常态", f"{len(chronic)} 项上游 1 天常态滞后（未超阈值，非故障）"))

    for k, err in (payload.get("_errors") or {}).items():
        C.append((f"快照 {k}", f"模块报错：{_esc(str(err)[:140])}"))
        issues += 1

    metrics["task_issues"] = issues


# ══════════════════════════════════════════════════════════════════
# 2. 关键快照新鲜度 + 板块汇总邮件送达状态
# ══════════════════════════════════════════════════════════════════

def _collect_health(cur, C: list, metrics: dict):
    issues = 0
    for label, table, col, max_lag in FRESHNESS_RULES:
        try:
            cur.execute(f"SELECT MAX({col}) AS d FROM {table}")
            r = cur.fetchone()
            d = r["d"] if r else None
            lag = (date.today() - d).days if hasattr(d, "year") else None
            if lag is None:
                C.append((label, "无数据（表为空）"))
                issues += 1
            elif lag > max_lag:
                C.append((label, f"最新 {d} · 滞后 {lag} 天（阈值 {max_lag} 天，勿据此开仓）"))
                issues += 1
        except Exception as e:
            C.append((label, f"读取失败：{_esc(type(e).__name__)}: {_esc(str(e)[:120])}"))
            issues += 1

    # 板块汇总邮件送达状态：最近 36h 内成功发过即视为送达（兼容跨零点与新上线任务）
    cur.execute("""
        SELECT notification_type, status, sent_at
        FROM biz.catalyst_notification_log
        WHERE sent_at >= NOW() - INTERVAL '36 hours'
          AND notification_type = ANY(%s)
        ORDER BY notification_type, sent_at DESC
    """, (list(DIGEST_TYPES),))
    seen: dict[str, dict] = {}
    has_sent: set[str] = set()
    for r in cur.fetchall():
        typ = r["notification_type"]
        seen.setdefault(typ, r)
        if r["status"] == "sent":
            has_sent.add(typ)
    sent_n = 0
    for typ in DIGEST_TYPES:
        if typ in has_sent:
            sent_n += 1
        else:
            r = seen.get(typ)
            if r:
                C.append(("发信失败", f"{typ} · status={_esc(r['status'])} · {_ts(r['sent_at'])}"))
            else:
                C.append(("发信缺失", f"近 36h 未找到 {typ} 发信日志"))
            issues += 1
    # 今日已发生的发信失败
    cur.execute("""
        SELECT notification_type, sent_at, LEFT(COALESCE(error_msg,''), 120) AS err
        FROM biz.catalyst_notification_log
        WHERE status <> 'sent' AND sent_at >= %s::date
        ORDER BY sent_at DESC LIMIT 10
    """, (date.today(),))
    for r in cur.fetchall():
        C.append(("今日发信失败", f"{_esc(r['notification_type'])} · {_ts(r['sent_at'])} · {_esc(r['err'])}"))
        issues += 1

    metrics["digest_sent"] = sent_n
    metrics["digest_total"] = len(DIGEST_TYPES)
    metrics["health_issues"] = issues


# ══════════════════════════════════════════════════════════════════
# 3. 昨日信号真实 T+1 兑现（复用 09:05 邮件实现，口径单点真源）
# ══════════════════════════════════════════════════════════════════

def _collect_t1(conn, A: list, C: list, metrics: dict):
    try:
        import send_market_change_digest as mcd
        from psycopg.rows import dict_row
        # 轻量加载：只取近两日 brief 的 delta/highlights 子字段，并按候选 symbol 精确查资产映射
        data: dict = {}
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                SELECT brief_date, payload->'M0_delta' AS delta,
                       payload->'M3_highlights' AS highlights
                FROM biz.daily_brief_snapshot
                WHERE brief_date >= (SELECT MAX(brief_date) FROM biz.daily_brief_snapshot) - 1
                ORDER BY brief_date DESC
            """)
            brows = cur.fetchall()
            data["brief"] = brows[0] if brows else {}
            data["prev_brief"] = brows[1] if len(brows) > 1 else {}
            prev = data["prev_brief"]
            delta = mcd._delta_items(prev.get("delta"))
            cand = [str(it["target"]) for it in delta.get("新增", []) + delta.get("越阈", [])
                    if isinstance(it, dict) and it.get("target")]
            cand += [str(s["target"]) for s in mcd._signal_items(prev.get("highlights"))
                     if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0 and s.get("target")]
            syms = sorted({c.strip().upper() for c in cand
                           if c.strip().upper().isalnum() and 2 <= len(c.strip()) <= 12})
            if syms:
                cur.execute("SELECT asset_id, canonical_symbol FROM core.asset WHERE UPPER(canonical_symbol) = ANY(%s)", (syms,))
                rows = cur.fetchall()
            else:
                rows = []
            # 与 send_market_change_digest._load 一致：同 symbol 多资产时取扫描末行
            data["sym2id"] = {str(r["canonical_symbol"]).upper(): r["asset_id"] for r in rows}
        a_tmp: list = []
        b_tmp: list = []
        c_tmp: list = []
        m_tmp: dict = {}
        mcd._T1_realized(conn, data, a_tmp, b_tmp, c_tmp, m_tmp)
        rows = [x for x in a_tmp if str(x[0]) == "观察信号 T+1 复核"]
        if rows:
            A.append(rows[0])
        else:
            A.append(("观察信号 T+1 复核", "昨日无可复核信号"))
        metrics.update({k: v for k, v in m_tmp.items() if k.startswith("t1_")})
        for tag, text in c_tmp:
            if str(tag) == "T+1 闭环":
                C.append(("T+1 闭环", text))
    except Exception as e:
        C.append(("T+1 兑现", f"计算失败（已降级）：{_esc(type(e).__name__)}: {_esc(str(e)[:140])}"))


# ══════════════════════════════════════════════════════════════════
# 渲染
# ══════════════════════════════════════════════════════════════════

def render_html(today: str, A: list, C: list, metrics: dict) -> str:
    a_show = A[:MAX_A]
    c_show = C[:MAX_C]
    a_html = "".join(_a_row(t, v) for t, v in a_show) if a_show else \
        "<tr><td colspan='2' style='color:#64748b'>昨日无可用兑现</td></tr>"
    c_html = "".join(_c_row(t, v) for t, v in c_show) if c_show else \
        "<tr><td colspan='2' style='color:#16a34a'>✅ 全链路正常，无异常</td></tr>"

    total_issues = int(metrics.get("task_issues", 0)) + int(metrics.get("health_issues", 0))
    t1_hit = metrics.get("t1_hit")
    brief = (
        f"链路与数据异常 {total_issues} 项 · "
        f"昨日板块汇总送达 {metrics.get('digest_sent','—')}/{metrics.get('digest_total','—')} · "
        f"T+1 方向命中 {_pct(t1_hit, False) if t1_hit is not None else '—'}"
        f"（n={metrics.get('t1_valid','—')}）"
    )
    omit = f"C 栏省略 {len(C) - MAX_C} 行" if len(C) > MAX_C else ""

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="background:#ffffff;color:#1f2937;font-family:-apple-system,'Segoe UI',sans-serif;
             font-size:13px;line-height:1.55;margin:0;padding:20px">
<div style="max-width:940px;margin:0 auto">
  <h2 style="margin:0 0 4px;color:#111827">🩺 系统体检告警 · {_esc(today)}</h2>
  <div style="color:#64748b;font-size:12px;margin-bottom:16px">{brief}</div>

  <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;padding:14px 18px;margin-bottom:14px">
    <h3 style="margin:0 0 8px;color:#0284c7;font-size:14px">A 栏 · 昨日信号兑现（1 行）</h3>
    <table style="width:100%;border-collapse:collapse">{a_html}</table>
  </div>

  <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;padding:14px 18px">
    <h3 style="margin:0 0 8px;color:#dc2626;font-size:14px">C 栏 · 链路与数据质量异常</h3>
    <table style="width:100%;border-collapse:collapse">{c_html}</table>
    {f'<div style="color:#64748b;font-size:11px;margin-top:6px">{_esc(omit)}</div>' if omit else ''}
  </div>
  <div style="color:#64748b;font-size:11px;margin-top:12px">
    纯代码只读体检（未调用 LLM / 未触发重算）· 板块数据与选题请查各独立汇总邮件
  </div>
</div></body></html>"""


# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="系统体检告警邮件（纯代码只读）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印 HTML，不发送不写日志")
    ap.add_argument("--force", action="store_true", help="忽略当日幂等重发")
    args = ap.parse_args()

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    from psycopg.rows import dict_row

    settings = get_settings(require_database=True)
    today = date.today().isoformat()
    A: list[tuple[str, str]] = []
    C: list[tuple[str, str]] = []
    metrics: dict = {}

    with get_connection(settings.database_url) as conn:
        # 幂等：已发送当日则跳过（复用既有 notification_log 表，无需 DDL）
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
                    WHERE notification_type = 'daily_signal_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过系统体检告警（--force 可重发）")
                    return 0

        with conn.cursor(row_factory=dict_row) as cur:
            # 只提取体检所需的 JSONB 子字段，避免反序列化整份大 payload（实测 84s → 0.3s）
            payload: dict = {}
            try:
                cur.execute("""
                    SELECT payload->'data_quality' AS dq,
                           payload->'M9_degraded' AS degraded,
                           (SELECT jsonb_object_agg(k, v->'error') FROM jsonb_each(payload) x(k,v)
                            WHERE jsonb_typeof(v)='object' AND lower(COALESCE(v->>'status',''))='error') AS errors
                    FROM biz.daily_brief_snapshot
                    WHERE brief_date = (SELECT MAX(brief_date) FROM biz.daily_brief_snapshot)
                """)
                r = cur.fetchone()
                if r:
                    payload = {
                        "data_quality": r["dq"] or [],
                        "M9_degraded": r["degraded"] or [],
                        "_errors": r["errors"] or {},
                    }
            except Exception:
                pass

            for label, fn in (
                ("心跳/任务/数据质量", lambda: _collect_tasks(cur, payload, C, metrics)),
                ("快照新鲜度/发信状态", lambda: _collect_health(cur, C, metrics)),
                ("昨日 T+1 兑现", lambda: _collect_t1(conn, A, C, metrics)),
            ):
                try:
                    fn()
                except Exception as e:
                    C.append((label, f"体检失败（已降级）：{_esc(type(e).__name__)}: {_esc(str(e)[:160])}"))

        html_body = render_html(today, A, C, metrics)
        print(f"[INFO] 体检完成: A={len(A)} 行 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，体检邮件未发送（按失败处理，避免静默成功）")
            return 1

        total_issues = int(metrics.get("task_issues", 0)) + int(metrics.get("health_issues", 0))
        subject = f"[系统体检告警] {today} | 异常 {total_issues} · 昨日汇总送达 {metrics.get('digest_sent','?')}/{metrics.get('digest_total','?')}"
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="系统体检告警")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'daily_signal_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 系统体检告警已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
