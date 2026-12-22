#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Catalyst Pre2 事前波动前兆 · 每日监控邮件

严格边界（与决策台 /api/catalyst/exante 及 /api/catalyst/exante/monitor 同源）：
  1. 特征时间严格早于信号生成时间：market_date < s.created_at::date，
     绝不引用 resonance_score / resonance_state / biz.catalyst_resonance.* 等事件后字段；
  2. 仅统计波动幅度分层（big13 / big19 / lift），方向命中率只作随机性对照，
     不预测涨跌方向、不提供交易建议；
  3. 当日 pre2 命中为 0 也照常发信，如实写明「命中 0」。

用法：
  python catalyst_pre2_daily_mail.py                 # 生成报告并打印摘要，不发信、不写快照
  python catalyst_pre2_daily_mail.py --mail          # 生成报告 + 写当日快照 + 发邮件
  python catalyst_pre2_daily_mail.py --mail --out x.html
  python catalyst_pre2_daily_mail.py --json          # 输出结构化 JSON（便于核验）

收件人：复用 crypto_research.config.Settings.smtp_to（ADMIN_EMAIL 由 SMTP 配置统一决定）。
"""
from __future__ import annotations

import argparse
import html as _html
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CODE_ROOT = SCRIPT_DIR.parent.parent          # 05_代码与脚本/
SCRIPTS_SRC = CODE_ROOT / "scripts" / "src"
WORKBENCH = CODE_ROOT / "workbench"
SNAPSHOT_FILE = CODE_ROOT / "scripts" / "data" / "catalyst_pre2_daily_snapshot.jsonl"

for p in (str(SCRIPTS_SRC), str(WORKBENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

# Windows 本地导入 catalyst.routes 时，catalyst_trace 依赖 POSIX fcntl；
# 本脚本只复用 SQL 常量与 DB 连接，不做文件锁，缺失时注入最小兼容桩。
# Linux 生产环境存在原生 fcntl，不会进入此分支。
try:
    import fcntl  # noqa: F401
except ModuleNotFoundError:
    import types
    _fcntl = types.ModuleType("fcntl")
    _fcntl.LOCK_EX = 2
    _fcntl.LOCK_UN = 8
    _fcntl.LOCK_NB = 4
    _fcntl.flock = lambda *a, **k: None
    sys.modules["fcntl"] = _fcntl

# 与决策台 100% 同源的 pre2 规则与 SQL（严禁在日报里另写一套口径）
from catalyst.routes import (  # noqa: E402
    EXANTE_JOIN_SQL,
    EXANTE_VOL20_MIN,
    EXANTE_VRATIO_MIN,
    EXANTE_SPARSE_WARN_N,
)
from catalyst import db  # noqa: E402
from crypto_research.config import get_settings  # noqa: E402
from crypto_research.clients.notifier import EmailNotifier  # noqa: E402

SUBJECT = "【Catalyst Pre2 事前波动前兆 | 每日监控报告】"
FIXED_DISCLAIMER = "pre2 仅识别波动前兆，无法预判涨跌"
BLOCKED_FIELDS = ["s.resonance_score", "s.resonance_state", "biz.catalyst_resonance.*"]

# 风险预警阈值（lift = big13(pre2=2) / big13(pre2=0)）
LIFT_DROP_ALERT_PCT = 30.0   # 近 30 天 lift 相对 OOS 基准下滑 >= 30%
LIFT_MIN_ALERT = 2.0         # 或近 30 天 lift < 2.0（历史 IS/OOS 区间 4.39~9.71）
BASELINE_SHIFT_PCT = 20.0    # 定性备注中「市场整体基线显著变化」阈值
HIST_WINDOW_DAYS = 30        # 近 30 天滚动窗口


# ----------------------------------------------------------------------
# 数据层
# ----------------------------------------------------------------------

def _f(v, digits=2):
    return round(float(v), digits) if v is not None else None


def _open_pool_hits(conn, as_of: date | None = None, with_details: bool = True) -> dict:
    """全量 open 池 pre2 命中快照（严格忽略 tier，不被 A/B/C 截断）。

    as_of 不为空时附加 s.created_at::date <= as_of，用于回算历史基线。
    """
    date_clause = "AND s.created_at::date <= %s" if as_of else ""
    params = [as_of] if as_of else []
    tc = conn.execute(f"""
        SELECT COUNT(*) AS checked,
               COUNT(*) FILTER (WHERE ex.exante_feature_date IS NOT NULL
                                 AND ex.exante_feature_date >= s.created_at::date) AS leak_alerts,
               COUNT(*) FILTER (WHERE ex.exante_feature_date IS NULL) AS no_market_daily,
               COUNT(*) FILTER (WHERE ex.exante_vol20 >= %s AND ex.exante_vratio >= %s) AS pre2_hits
        FROM biz.catalyst_signal s
        {EXANTE_JOIN_SQL}
        WHERE s.status = 'open'
          {date_clause}
    """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN] + params).fetchone()

    rows = []
    if with_details:
        raw = conn.execute(f"""
            SELECT a.canonical_symbol AS symbol,
                   a.canonical_name AS name,
                   g_ex.prelaunch_ret_24h,
                   ex.exante_mcap,
                   ex.exante_vol20,
                   ex.exante_vratio,
                   ex.exante_feature_date,
                   s.created_at,
                   (ex.exante_feature_date IS NOT NULL
                    AND ex.exante_feature_date >= s.created_at::date) AS exante_leak_alert
            FROM biz.catalyst_signal s
            JOIN core.asset a ON a.asset_id = s.asset_id
            {EXANTE_JOIN_SQL}
            WHERE s.status = 'open'
              {date_clause}
              AND ex.exante_vol20 >= %s AND ex.exante_vratio >= %s
            ORDER BY ex.exante_vol20 DESC NULLS LAST, s.created_at DESC
        """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN] + params).fetchall()
        for r in raw:
            rows.append({
                "symbol": r["symbol"], "name": r["name"],
                "prelaunch_ret_24h": _f(r["prelaunch_ret_24h"]),
                "exante_mcap": _f(r["exante_mcap"]),
                "vol20": _f(r["exante_vol20"]),
                "vratio": _f(r["exante_vratio"]),
                "feature_date": r["exante_feature_date"].isoformat() if r["exante_feature_date"] else None,
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "exante_leak_alert": bool(r["exante_leak_alert"]),
            })
    return {
        "hits": int(tc["pre2_hits"]),
        "open_total": int(tc["checked"]),
        "leak_alerts": int(tc["leak_alerts"]),
        "no_market_daily": int(tc["no_market_daily"]),
        "rows": rows,
    }


def _layers(conn) -> dict:
    """与 /api/catalyst/exante/monitor 同口径分层 + 近 30 天滚动窗口。

    返回 {(period, pre2): {...}}，period ∈ IS / OOS / 30D。
    """
    conn.execute("""
        CREATE TEMP TABLE tmp_pre2_mail_md ON COMMIT DROP AS
        WITH d0 AS (
            SELECT DISTINCT ON (asset_id, market_date)
                   asset_id, market_date, market_cap, volume_24h, change_24h
            FROM biz.asset_market_daily
            WHERE market_date >= '2026-08-01' AND is_anomaly IS NOT TRUE
            ORDER BY asset_id, market_date, source_code
        )
        SELECT asset_id, market_date, market_cap, volume_24h, change_24h,
               stddev_samp(change_24h) OVER (
                 PARTITION BY asset_id ORDER BY market_date
                 ROWS BETWEEN 19 PRECEDING AND 1 PRECEDING) AS vol20,
               avg(NULLIF(volume_24h, 0)) OVER (
                 PARTITION BY asset_id ORDER BY market_date
                 ROWS BETWEEN 19 PRECEDING AND 1 PRECEDING) AS avgvol20
        FROM d0
    """)
    conn.execute("CREATE INDEX ON tmp_pre2_mail_md(asset_id, market_date DESC)")

    raw = conn.execute(f"""
        WITH base AS (
            SELECT CASE WHEN o.base_time < '2026-11-01' THEN 'IS' ELSE 'OOS' END AS p,
                   o.excess_72h, o.hit_72h,
                   CASE WHEN md.vol20 >= %s AND md.vratio >= %s THEN 2
                        WHEN md.vol20 >= %s OR md.vratio >= %s THEN 1 ELSE 0 END AS pre2
            FROM biz.catalyst_outcome o
            JOIN biz.catalyst_grade g ON g.catalyst_id = o.catalyst_id
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
            LEFT JOIN LATERAL (
                SELECT *, volume_24h / NULLIF(avgvol20, 0) AS vratio
                FROM tmp_pre2_mail_md
                WHERE asset_id = o.asset_id AND market_date < o.base_time::date
                ORDER BY market_date DESC LIMIT 1
            ) md ON TRUE
            WHERE o.data_tier = 'L1'
              AND o.excess_72h BETWEEN -100 AND 100
              AND o.base_time >= '2026-09-01'
        )
        SELECT p, pre2, COUNT(*) AS n,
               ROUND(AVG(ABS(excess_72h))::numeric, 2) AS abs72,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 13.41 THEN 1 ELSE 0 END)::numeric, 1) AS big13,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 19.26 THEN 1 ELSE 0 END)::numeric, 1) AS big19,
               ROUND(AVG(hit_72h::int)::numeric, 4) AS hit72
        FROM base GROUP BY 1,2 ORDER BY 1,2
    """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN, EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN]).fetchall()

    # 近 30 天滚动窗口（与 FULL 完全同口径，仅缩窄 base_time）
    raw30 = conn.execute(f"""
        WITH base AS (
            SELECT '30D' AS grp, '30D' AS p,
                   o.excess_72h, o.hit_72h,
                   CASE WHEN md.vol20 >= %s AND md.vratio >= %s THEN 2
                        WHEN md.vol20 >= %s OR md.vratio >= %s THEN 1 ELSE 0 END AS pre2
            FROM biz.catalyst_outcome o
            JOIN biz.catalyst_grade g ON g.catalyst_id = o.catalyst_id
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
            LEFT JOIN LATERAL (
                SELECT *, volume_24h / NULLIF(avgvol20, 0) AS vratio
                FROM tmp_pre2_mail_md
                WHERE asset_id = o.asset_id AND market_date < o.base_time::date
                ORDER BY market_date DESC LIMIT 1
            ) md ON TRUE
            WHERE o.data_tier = 'L1'
              AND o.excess_72h BETWEEN -100 AND 100
              AND o.base_time >= NOW() - (%s::int * INTERVAL '1 day')
        )
        SELECT grp, p, pre2, COUNT(*) AS n,
               ROUND(AVG(ABS(excess_72h))::numeric, 2) AS abs72,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 13.41 THEN 1 ELSE 0 END)::numeric, 1) AS big13,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 19.26 THEN 1 ELSE 0 END)::numeric, 1) AS big19,
               ROUND(AVG(hit_72h::int)::numeric, 4) AS hit72
        FROM base GROUP BY 1,2,3 ORDER BY 1,2,3
    """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN, EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN, HIST_WINDOW_DAYS]).fetchall()

    out = {}
    for r in list(raw) + list(raw30):
        n = int(r["n"])
        key = (r["p"], int(r["pre2"]))
        out[key] = {
            "period": r["p"], "pre2": int(r["pre2"]), "n": n,
            "abs72": _f(r["abs72"]), "big13": _f(r["big13"], 1),
            "big19": _f(r["big19"], 1), "hit72": _f(r["hit72"], 4),
            "sparse_warning": (
                "统计不稳定，不可交易（样本不足 %d）" % EXANTE_SPARSE_WARN_N
                if n < EXANTE_SPARSE_WARN_N else None
            ),
        }
    return out


def _load_snapshots() -> dict:
    if not SNAPSHOT_FILE.exists():
        return {}
    out = {}
    for line in SNAPSHOT_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            out[d["date"]] = d
        except Exception:
            continue
    return out


def _save_snapshot(snap: dict) -> None:
    SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    snaps = _load_snapshots()
    snaps[snap["date"]] = snap
    with SNAPSHOT_FILE.open("w", encoding="utf-8") as f:
        for k in sorted(snaps):
            f.write(json.dumps(snaps[k], ensure_ascii=False) + "\n")


def _seven_day_baseline(conn, today: date, today_hits: int, save: bool) -> dict:
    """近 7 个 UTC 自然日（含今日）open 池 pre2 命中均值。

    优先取每日实盘快照；缺日则按同口径回算补齐（s.created_at::date <= d 且 status='open'），
    并标注回算天数，随每日快照落盘自动替换为实盘值。
    """
    snaps = _load_snapshots()
    values = []
    estimated_days = 0
    for i in range(6, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        if d == today.isoformat():
            values.append(today_hits)
            if save:
                _save_snapshot({"date": d, "hits": today_hits, "saved_at": datetime.now(timezone.utc).isoformat()})
            continue
        if d in snaps:
            values.append(int(snaps[d]["hits"]))
        else:
            estimated = _open_pool_hits(conn, as_of=date.fromisoformat(d), with_details=False)["hits"]
            values.append(estimated)
            estimated_days += 1
            if save:
                _save_snapshot({"date": d, "hits": estimated, "estimated": True,
                                "saved_at": datetime.now(timezone.utc).isoformat()})
    avg7 = sum(values) / len(values)
    return {
        "values": values,
        "avg7": round(avg7, 2),
        "delta": round(today_hits - avg7, 2),
        "ratio": round(today_hits / avg7, 2) if avg7 > 0 else None,
        "estimated_days": estimated_days,
    }


# ----------------------------------------------------------------------
# 统计判定（纯事实，无交易建议）
# ----------------------------------------------------------------------

def _lift(layers: dict, period: str) -> float | None:
    hi = layers.get((period, 2))
    lo = layers.get((period, 0))
    if not hi or not lo or lo["big13"] is None or hi["big13"] is None or lo["big13"] <= 0:
        return None
    return round(hi["big13"] / lo["big13"], 2)


def _assess(layers: dict, snap: dict) -> dict:
    oos_lift = _lift(layers, "OOS") or _lift(layers, "IS")
    d30_lift = _lift(layers, "30D")
    oos_base = (layers.get(("OOS", 0)) or {}).get("big13")
    d30_base = (layers.get(("30D", 0)) or {}).get("big13")
    oos_hi = (layers.get(("OOS", 2)) or {}).get("big13")
    d30_hi = (layers.get(("30D", 2)) or {}).get("big13")
    d30_hi_n = (layers.get(("30D", 2)) or {}).get("n", 0)
    d30_lo_n = (layers.get(("30D", 0)) or {}).get("n", 0)

    sparse = d30_hi_n < EXANTE_SPARSE_WARN_N or d30_lo_n < EXANTE_SPARSE_WARN_N

    # 先做归因：lift = big13(pre2=2) / big13(pre2=0)，分母（市场基线）抬升本身会压低 lift
    driver = "unknown"
    base_shift = lift_shift = hi_shift = None
    if None not in (oos_base, d30_base, oos_hi, d30_hi, oos_lift, d30_lift) and oos_base > 0 and oos_lift > 0:
        base_shift = round((d30_base - oos_base) / oos_base * 100, 1)
        lift_shift = round((d30_lift - oos_lift) / oos_lift * 100, 1)
        hi_shift = round((d30_hi - oos_hi) / oos_hi * 100, 1)
        if abs(hi_shift) < 15 and abs(base_shift) >= BASELINE_SHIFT_PCT:
            driver = "baseline"       # pre2=2 绝对水平稳定，lift 变化由市场基线驱动
        elif hi_shift <= -15 and base_shift < BASELINE_SHIFT_PCT:
            driver = "factor_decay"   # pre2=2 绝对水平下滑且基线未同步上行
        elif abs(base_shift) >= BASELINE_SHIFT_PCT and abs(lift_shift) >= BASELINE_SHIFT_PCT and lift_shift > 0:
            driver = "both_up"
        else:
            driver = "stable"

    lift_drop_pct = None
    if d30_lift is not None and oos_lift and oos_lift > 0:
        lift_drop_pct = round((oos_lift - d30_lift) / oos_lift * 100, 1)

    risk_flags = []
    if snap["leak_alerts"] > 0:
        risk_flags.append("exante_leak_alert 泄露告警 %d 条（全量 open 池逐条校验）" % snap["leak_alerts"])
    if any(r["exante_leak_alert"] for r in snap["rows"]):
        risk_flags.append("当日命中清单存在特征日期不早于 created_at 的标的")
    if lift_drop_pct is not None and lift_drop_pct >= LIFT_DROP_ALERT_PCT:
        suffix = ("；归因：全样本基线 big13 抬升 %+.1f%%，pre2=2 绝对 big13 由 %.1f%% 变为 %.1f%%（%+.1f%%），"
                  "属市场基线变化而非因子绝对效果衰减" % (base_shift, oos_hi, d30_hi, hi_shift)) \
            if driver == "baseline" and not sparse else ""
        risk_flags.append("pre2 lift 大幅下滑：OOS %.2fx → 近30天 %.2fx（-%s%%）%s"
                          % (oos_lift, d30_lift, lift_drop_pct, suffix))
    if d30_lift is not None and d30_lift < LIFT_MIN_ALERT:
        risk_flags.append("pre2 近30天 lift %.2fx 低于预警线 %.1fx" % (d30_lift, LIFT_MIN_ALERT))

    notes = []
    if driver == "unknown" or sparse:
        notes.append("近 30 天分层样本 pre2=2 n=%d、pre2=0 n=%d；统计不稳定，不可交易，仅陈述观测值。"
                     % (d30_hi_n, d30_lo_n) if sparse else
                     "近 30 天分层样本不足，无法区分市场基线变化与因子效果变化；统计不稳定，不可交易。")
    elif driver == "baseline":
        notes.append("以市场整体波动基线变化为主：全样本 big13 由 OOS %.1f%% 变为近30天 %.1f%%（%+.1f%%），"
                     "推高分母使 lift 由 %.2fx 降至 %.2fx（%+.1f%%）；但 pre2=2 档绝对 big13 保持 %.1f%% → %.1f%%（%+.1f%%），"
                     "因子本身效果未见衰减。"
                     % (oos_base, d30_base, base_shift, oos_lift, d30_lift, lift_shift,
                        oos_hi, d30_hi, hi_shift))
    elif driver == "factor_decay" or (lift_drop_pct is not None and lift_drop_pct >= LIFT_DROP_ALERT_PCT):
        notes.append("pre2 因子本身效果出现衰减：pre2=2 绝对 big13 由 OOS %.1f%% 降至近30天 %.1f%%（%+.1f%%），"
                     "lift 由 %.2fx 降至 %.2fx（%+.1f%%）；同期全样本基线 big13 由 %.1f%% 变为 %.1f%%（%+.1f%%）。"
                     % (oos_hi, d30_hi, hi_shift, oos_lift, d30_lift, lift_shift,
                        oos_base, d30_base, base_shift))
    elif driver == "both_up":
        notes.append("市场基线与 pre2 相对区分度同步抬升：big13 基线 %+.1f%%、lift %+.1f%%（OOS %.2fx → 近30天 %.2fx），"
                     "pre2=2 绝对 big13 %.1f%% → %.1f%%。"
                     % (base_shift, lift_shift, oos_lift, d30_lift, oos_hi, d30_hi))
    else:
        notes.append("近 30 天与 OOS 基准相比，基线 big13 变动 %+.1f%%、pre2=2 绝对 big13 变动 %+.1f%%、"
                     "lift 变动 %+.1f%%（%.2fx → %.2fx），未见明显结构性衰减。"
                     % (base_shift, hi_shift, lift_shift, oos_lift, d30_lift))

    return {
        "risk_flags": risk_flags,
        "is_risk_alert": bool(risk_flags),
        "oos_lift": oos_lift, "d30_lift": d30_lift, "lift_drop_pct": lift_drop_pct,
        "oos_base_big13": oos_base, "d30_base_big13": d30_base,
        "driver": driver, "sparse": sparse, "notes": notes,
    }


# ----------------------------------------------------------------------
# 邮件渲染
# ----------------------------------------------------------------------

def _fmt_mcap(v):
    if v is None:
        return "—"
    v = float(v)
    if v >= 1e12:
        return "$%.2fT" % (v / 1e12)
    if v >= 1e9:
        return "$%.2fB" % (v / 1e9)
    if v >= 1e6:
        return "$%.2fM" % (v / 1e6)
    return "$%.0f" % v


def _fmt_pct(v, digits=1):
    return ("%+." + str(digits) + "f%%") % v if v is not None else "—"


def _tr(cells: list, header: bool = False) -> str:
    tag = "th" if header else "td"
    bg = "background:#f3f4f6;font-weight:600;" if header else ""
    return "<tr>" + "".join(
        '<%s style="padding:7px 9px;border:1px solid #e5e7eb;font-size:12px;%s">%s</%s>'
        % (tag, bg, _html.escape(str(c)), tag) for c in cells
    ) + "</tr>"


def render_html(today: date, snap: dict, base7: dict, layers: dict, assess: dict) -> str:
    s = []
    s.append('<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:860px;margin:auto;padding:16px;background:#f9fafb;color:#111827">')
    s.append('<div style="background:#1e293b;color:#fff;padding:18px 22px;border-radius:10px 10px 0 0">'
             '<div style="font-size:19px;font-weight:700">%s</div>'
             '<div style="font-size:12px;opacity:.85;margin-top:6px">统计日期 %s (UTC) · 特征严格早于信号生成时间 · 不混入事后特征 · 不预测涨跌方向</div>'
             '</div>' % (SUBJECT, today.isoformat()))
    s.append('<div style="background:#fff;border:1px solid #e5e7eb;border-top:none;padding:18px 22px;border-radius:0 0 10px 10px">')

    # 风险预警置顶
    if assess["is_risk_alert"]:
        s.append('<div style="background:#fef2f2;border:1px solid #fca5a5;border-radius:8px;padding:12px 14px;margin-bottom:16px">'
                 '<div style="font-size:14px;font-weight:700;color:#991b1b">【⚠️ 风险预警】</div>'
                 '<ul style="margin:6px 0 0;padding-left:20px;color:#7f1d1d;font-size:12px;line-height:1.7">'
                 + "".join("<li>%s</li>" % _html.escape(f) for f in assess["risk_flags"])
                 + '</ul>'
                 + ('<div style="font-size:11.5px;color:#991b1b;margin-top:6px">如涉及泄露告警，禁止使用的事后字段（blocked_fields）：<code>%s</code></div>'
                    % _html.escape(", ".join(BLOCKED_FIELDS)) if snap["leak_alerts"] > 0 else '')
                 + '</div>')

    s.append('<div style="background:#eff6ff;border-left:3px solid #3b82f6;padding:10px 12px;border-radius:0 6px 6px 0;font-size:12px;color:#1e40af;margin-bottom:16px">'
             '<b>固定提示：%s。</b> 本报告仅输出统计事实，不提供交易建议；pre2 为独立观察清单，不升级 A/B 可动作池。'
             '</div>' % FIXED_DISCLAIMER)

    # 1. 概览
    s.append('<div style="font-size:14px;font-weight:700;margin:14px 0 8px">一、概览</div>')
    s.append('<table style="border-collapse:collapse;width:100%">')
    s.append(_tr(["项目", "数值", "说明"], header=True))
    s.append(_tr(["当日全量 open 池 pre2 命中", "%d 条" % snap["hits"],
                  "open 池总数 %d 条；按 vol20≥%s 且 vratio≥%s 筛选（独立于 G1/G2 分池）"
                  % (snap["open_total"], EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN)]))
    s.append(_tr(["近 7 日均值", "%.2f 条" % base7["avg7"],
                  "近 7 个 UTC 自然日：%s%s"
                  % (", ".join(str(x) for x in base7["values"]),
                     "（其中 %d 天为按同口径回算，随每日快照落盘自动替换为实盘值）" % base7["estimated_days"]
                     if base7["estimated_days"] else "")]))
    diff_txt = "%+.2f 条" % base7["delta"] + ("（%.2fx）" % base7["ratio"] if base7["ratio"] else "")
    s.append(_tr(["当日 vs 近 7 日均值", diff_txt, "命中 0 时照常发信并如实标注"]))
    s.append('</table>')

    # 2. 监控指标
    s.append('<div style="font-size:14px;font-weight:700;margin:20px 0 8px">二、监控指标（pre2 分层）</div>')
    s.append('<div style="font-size:11.5px;color:#6b7280;margin-bottom:6px">'
             'big13 = |72h 超额收益| ≥ 13.41%% 的概率；big19 = ≥ 19.26%%；方向命中率仅作随机性对照；'
             'lift = big13(pre2=2) / big13(pre2=0)；样本不足 %d 标注「统计不稳定，不可交易」。</div>' % EXANTE_SPARSE_WARN_N)
    s.append('<table style="border-collapse:collapse;width:100%">')
    s.append(_tr(["时段", "pre2 层", "样本 n", "big13", "big19", "方向命中率", "平均|超额|", "lift", "稳定性"], header=True))
    for period, label in [("IS", "IS 9–10月"), ("OOS", "OOS 11–12月"), ("30D", "近 30 天")]:
        lf = _lift(layers, period)
        for pre2 in (0, 1, 2):
            d = layers.get((period, pre2))
            if not d:
                continue
            warn = d["sparse_warning"] or "—"
            s.append(_tr([
                label, "pre2=%d%s" % (pre2, "（命中）" if pre2 == 2 else ""), d["n"],
                "%.1f%%" % d["big13"] if d["big13"] is not None else "—",
                "%.1f%%" % d["big19"] if d["big19"] is not None else "—",
                "%.2f%%" % (d["hit72"] * 100) if d["hit72"] is not None else "—",
                "%.2f%%" % d["abs72"] if d["abs72"] is not None else "—",
                ("%.2fx" % lf) if (pre2 == 2 and lf is not None) else "—",
                warn,
            ]))
    s.append('</table>')

    # 3. 安全校验
    s.append('<div style="font-size:14px;font-weight:700;margin:20px 0 8px">三、安全校验（时序防泄漏）</div>')
    s.append('<table style="border-collapse:collapse;width:100%">')
    s.append(_tr(["校验项", "结果"], header=True))
    s.append(_tr(["exante_leak_alert（全量 open 逐条）",
                  "告警 %d 条 / 校验 %d 条" % (snap["leak_alerts"], snap["open_total"])]))
    s.append(_tr(["当日命中清单 leak_alert",
                  "告警 %d 条" % sum(1 for r in snap["rows"] if r["exante_leak_alert"])]))
    s.append(_tr(["blocked_fields（事后字段排除）", ", ".join(BLOCKED_FIELDS) + " → 未参与事前筛选"]))
    s.append(_tr(["特征时间纪律", "market_date < catalyst_signal.created_at::date；无日线 %d 条" % snap["no_market_daily"]]))
    s.append('</table>')

    # 4. 定性备注
    s.append('<div style="font-size:14px;font-weight:700;margin:20px 0 8px">四、定性备注（基线变化 vs 因子衰减）</div>')
    s.append('<div style="font-size:12px;color:#374151;line-height:1.8;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px">'
             + "".join("<div>• %s</div>" % _html.escape(n) for n in assess["notes"])
             + '</div>')

    # 5. 命中标的清单
    s.append('<div style="font-size:14px;font-weight:700;margin:20px 0 8px">五、命中标的清单（%d 条）</div>' % snap["hits"])
    if not snap["rows"]:
        s.append('<div style="background:#f3f4f6;border-radius:8px;padding:14px;font-size:13px;color:#4b5563">当日命中 0（全量 open 池无标的满足 vol20≥%s 且 vratio≥%s）。</div>'
                 % (EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN))
    else:
        s.append('<table style="border-collapse:collapse;width:100%">')
        s.append(_tr(["标的名称", "vol20（事前20日波动率）", "vratio（事前量比）", "prelaunch_ret_24h", "事前市值"], header=True))
        for r in snap["rows"]:
            name = r["symbol"] or "—"
            if r["name"] and r["name"] != r["symbol"]:
                name = "%s / %s" % (r["symbol"], r["name"])
            s.append(_tr([
                name,
                "%.2f" % r["vol20"] if r["vol20"] is not None else "—",
                "%.2fx" % r["vratio"] if r["vratio"] is not None else "—",
                _fmt_pct(r["prelaunch_ret_24h"], 2),
                _fmt_mcap(r["exante_mcap"]),
            ]))
        s.append('</table>')

    s.append('<div style="margin-top:20px;padding:10px 12px;background:#fffbeb;border:1px solid #fde68a;border-radius:8px;font-size:11.5px;color:#92400e;line-height:1.6">'
             '<b>固定提示：%s。</b> 所有数值为历史统计事实，不构成投资建议，不预测涨跌方向。'
             'pre2 基于事件前已存在的市场状态，独立于 G1/G2 事件评分；尾部样本存在稀疏风险。</div>'
             % FIXED_DISCLAIMER)
    s.append('</div></div>')
    return "".join(s)


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------

def build_report(save: bool = True) -> dict:
    today = datetime.now(timezone.utc).date()
    with db.get_conn() as conn:
        snap = _open_pool_hits(conn, with_details=True)
        layers = _layers(conn)
        base7 = _seven_day_baseline(conn, today, snap["hits"], save=save)
    assess = _assess(layers, snap)
    return {
        "date": today.isoformat(),
        "subject": SUBJECT,
        "risk_alert": assess["is_risk_alert"],
        "risk_flags": assess["risk_flags"],
        "fixed_disclaimer": FIXED_DISCLAIMER,
        "overview": {
            "hits": snap["hits"], "open_total": snap["open_total"],
            "avg7": base7["avg7"], "delta": base7["delta"],
            "ratio": base7["ratio"], "values": base7["values"],
            "estimated_days": base7["estimated_days"],
        },
        "safety": {
            "leak_alerts": snap["leak_alerts"],
            "hit_leak_alerts": sum(1 for r in snap["rows"] if r["exante_leak_alert"]),
            "no_market_daily": snap["no_market_daily"],
            "blocked_fields": BLOCKED_FIELDS,
            "uses_resonance": False,
        },
        "layers": sorted(layers.values(), key=lambda x: (["IS", "OOS", "30D"].index(x["period"]), x["pre2"])),
        "assessment": assess,
        "hits_list": snap["rows"],
        "html": render_html(today, snap, base7, layers, assess),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Catalyst Pre2 事前波动前兆 · 每日监控邮件")
    parser.add_argument("--mail", action="store_true", help="发送邮件并落当日快照")
    parser.add_argument("--out", type=str, default=None, help="保存 HTML 报告到指定路径")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON（不含 HTML）")
    args = parser.parse_args()

    report = build_report(save=args.mail)
    if args.out:
        Path(args.out).write_text(report["html"], encoding="utf-8")

    if args.json:
        payload = {k: v for k, v in report.items() if k != "html"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        o = report["overview"]
        print("%s  %s" % (report["date"], "【⚠️ 风险预警】" if report["risk_alert"] else ""))
        print("当日 pre2 命中: %d / open %d；近7日均值 %.2f（%+.2f）"
              % (o["hits"], o["open_total"], o["avg7"], o["delta"]))
        print("安全校验: leak_alerts=%d, uses_resonance=False, blocked_fields=%s"
              % (report["safety"]["leak_alerts"], ", ".join(BLOCKED_FIELDS)))
        print("OOS lift=%s, 近30天 lift=%s；%s"
              % (report["assessment"]["oos_lift"], report["assessment"]["d30_lift"],
                 "；".join(report["assessment"]["notes"])))
        for f in report["risk_flags"]:
            print("  ⚠️ " + f)
        print(FIXED_DISCLAIMER)

    if args.mail:
        settings = get_settings(require_database=False)
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("SMTP 未配置，邮件未发送", file=sys.stderr)
            return 2
        ok, msg = notifier.send(
            report["subject"] if not report["risk_alert"] else report["subject"],
            report["html"],
            from_name="Catalyst Pre2 监控",
        )
        print("MAIL:", "OK" if ok else "FAILED", msg, "to=", settings.smtp_to)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
