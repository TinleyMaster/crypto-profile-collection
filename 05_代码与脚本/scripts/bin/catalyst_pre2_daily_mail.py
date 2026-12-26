#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Catalyst Pre2 事前波动前兆 · 每日监控邮件

严格边界（与决策台 /api/catalyst/exante 及 /api/catalyst/exante/monitor 同源）：
  1. 特征时间严格早于信号生成时间：market_date < s.created_at::date，
     绝不引用 resonance_score / resonance_state / biz.catalyst_resonance.* 等事件后字段；
  2. 仅统计波动幅度分层（big13 / big19 / lift），方向命中率只作随机性对照，
     不预测涨跌方向、不提供交易建议；
  3. 当日 pre2 命中为 0 也照常发信，如实写明「命中 0」。

正文一律使用简单文本对齐（无嵌套表格），避免邮件客户端渲染错乱。

用法：
  python catalyst_pre2_daily_mail.py                 # 生成报告并打印摘要，不发信、不落库
  python catalyst_pre2_daily_mail.py --save          # 生成报告 + 落库（不发信）
  python catalyst_pre2_daily_mail.py --mail          # 生成报告 + 落库 + 发邮件
  python catalyst_pre2_daily_mail.py --mail --out x.html
  python catalyst_pre2_daily_mail.py --json          # 输出结构化 JSON（便于核验）
  python catalyst_pre2_daily_mail.py --history 14    # 查看已落库的近 N 天事实表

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
DAILY_TABLE = "biz.catalyst_pre2_daily"  # DDL: scripts/sql/biz/catalyst_pre2_daily.sql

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
FULL_DISCLAIMER = (
    "pre2 仅识别波动前兆，无法预判涨跌；为独立观察清单，不升级 A/B 可动作池；"
    "全部是历史统计，不构成投资建议，尾部样本存在稀疏风险。"
)
BLOCKED_FIELDS = ["s.resonance_score", "s.resonance_state", "biz.catalyst_resonance.*"]

# 报告头部固定注释：预警触发规则（仅以下三条，满足任一才展示【风险预警】）
RISK_RULES_NOTE = (
    "预警触发规则注释：仅当 ①exante_leak_alert>0；②pre2=2 绝对 big13 环比下跌>15%；"
    "③lift 环比下滑>30% 时展示【风险预警】；环比 = 近30天 vs OOS 基准（上一稳定期）；"
    "出现 lift 下降必附归因，区分「市场基线抬升」与「因子本身绝对概率衰减」。"
)

# 风险预警阈值（lift = big13(pre2=2) / big13(pre2=0)）
HI_BIG13_DROP_ALERT_PCT = 15.0  # pre2=2 绝对 big13 环比下跌 > 15%
LIFT_DROP_ALERT_PCT = 30.0      # lift 环比下滑 > 30%
BASELINE_SHIFT_PCT = 20.0       # 定性备注中「市场基线显著变化」阈值
HIST_WINDOW_DAYS = 30           # 近 30 天滚动窗口
MAX_HIT_ROWS = 10               # 正文最多展示前 10 条命中标的
ALL_KEY = "ALL"                 # 全池基线分层键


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
                   COALESCE(NULLIF(ac.title_cn, ''), ac.title) AS catalyst_title,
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
            JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
            {EXANTE_JOIN_SQL}
            WHERE s.status = 'open'
              {date_clause}
              AND ex.exante_vol20 >= %s AND ex.exante_vratio >= %s
            ORDER BY ex.exante_vol20 DESC NULLS LAST, s.created_at DESC
        """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN] + params).fetchall()
        for r in raw:
            rows.append({
                "symbol": r["symbol"], "name": r["name"],
                "catalyst_title": r["catalyst_title"] or "",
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
    """与 /api/catalyst/exante/monitor 同口径分层 + 近 30 天滚动窗口 + 全池基线。

    返回 {(period, pre2_or_ALL): {...}}，period ∈ IS / OOS / 30D。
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
        SELECT p,
               CASE WHEN GROUPING(pre2) = 1 THEN 'ALL' ELSE pre2::text END AS bucket,
               COUNT(*) AS n,
               ROUND(AVG(ABS(excess_72h))::numeric, 2) AS abs72,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 13.41 THEN 1 ELSE 0 END)::numeric, 1) AS big13,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 19.26 THEN 1 ELSE 0 END)::numeric, 1) AS big19,
               ROUND(AVG(hit_72h::int)::numeric, 4) AS hit72
        FROM base GROUP BY GROUPING SETS ((p, pre2), (p)) ORDER BY 1,2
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
        SELECT grp, p,
               CASE WHEN GROUPING(pre2) = 1 THEN 'ALL' ELSE pre2::text END AS bucket,
               COUNT(*) AS n,
               ROUND(AVG(ABS(excess_72h))::numeric, 2) AS abs72,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 13.41 THEN 1 ELSE 0 END)::numeric, 1) AS big13,
               ROUND(100*AVG(CASE WHEN ABS(excess_72h) >= 19.26 THEN 1 ELSE 0 END)::numeric, 1) AS big19,
               ROUND(AVG(hit_72h::int)::numeric, 4) AS hit72
        FROM base GROUP BY GROUPING SETS ((grp, p, pre2), (grp, p)) ORDER BY 1,2,3
    """, [EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN, EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN, HIST_WINDOW_DAYS]).fetchall()

    out = {}
    for r in list(raw) + list(raw30):
        n = int(r["n"])
        bucket = ALL_KEY if r["bucket"] == "ALL" else int(r["bucket"])
        key = (r["p"], bucket)
        out[key] = {
            "period": r["p"], "pre2": bucket, "n": n,
            "abs72": _f(r["abs72"]), "big13": _f(r["big13"], 1),
            "big19": _f(r["big19"], 1), "hit72": _f(r["hit72"], 4),
            "sparse_warning": (
                "统计不稳定，不可交易（样本不足 %d）" % EXANTE_SPARSE_WARN_N
                if bucket != ALL_KEY and n < EXANTE_SPARSE_WARN_N else None
            ),
        }
    return out


_UPSERT_COLS = [
    "report_date", "open_total", "pre2_hits", "avg7", "delta7", "hit_source",
    "leak_alerts", "hit_leak_alerts", "no_market_daily", "oos_lift", "d30_lift",
    "lift_drop_pct", "hi_drop_pct", "driver", "risk_alert",
    "pool_baselines", "layers", "risk_flags", "notes", "hits_snapshot",
]
_UPSERT_SQL = (
    "INSERT INTO %s (%s) VALUES (%s) "
    "ON CONFLICT (report_date) DO UPDATE SET %s, updated_at = NOW()"
    % (DAILY_TABLE,
       ", ".join(_UPSERT_COLS),
       ", ".join("%s" for _ in _UPSERT_COLS),
       ", ".join("%s = EXCLUDED.%s" % (c, c) for c in _UPSERT_COLS if c != "report_date"))
)


def _ensure_table(conn) -> None:
    """幂等建表（执行 scripts/sql/biz/catalyst_pre2_daily.sql，与迁移文件单一同源）。"""
    sql_path = CODE_ROOT / "scripts" / "sql" / "biz" / "catalyst_pre2_daily.sql"
    if not sql_path.exists():
        raise RuntimeError("缺少建表脚本：%s" % sql_path)
    for stmt in sql_path.read_text(encoding="utf-8").split(";"):
        body = "\n".join(line for line in stmt.splitlines()
                         if not line.strip().startswith("--")).strip()
        if body:
            conn.execute(body)


def _upsert_daily(conn, row: dict) -> None:
    conn.execute(_UPSERT_SQL, [row[c] for c in _UPSERT_COLS])


def _upsert_backfill(conn, d: date, hits: int) -> None:
    """缺日按同口径回算后先落库，后续该日实盘 UPSERT 覆盖为完整行。"""
    conn.execute(
        "INSERT INTO %s (report_date, pre2_hits, hit_source) VALUES (%%s, %%s, 'backfill') "
        "ON CONFLICT (report_date) DO UPDATE SET pre2_hits = EXCLUDED.pre2_hits, "
        "hit_source = CASE WHEN %s.hit_source = 'live' THEN 'live' ELSE 'backfill' END, "
        "updated_at = NOW()" % (DAILY_TABLE, DAILY_TABLE),
        (d.isoformat(), hits),
    )


def _load_daily_hits(conn, start: date, end: date) -> dict:
    rows = conn.execute(
        "SELECT report_date::text AS d, pre2_hits FROM %s "
        "WHERE report_date >= %%s AND report_date <= %%s" % DAILY_TABLE,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return {r["d"]: int(r["pre2_hits"]) for r in rows}


def _build_metric_row(today: date, snap: dict, base7: dict, layers: dict,
                      assess: dict, source: str = "live") -> dict:
    """构造 biz.catalyst_pre2_daily 一行（纯函数，便于单测核验口径）。"""
    layers_json = {}
    for period in ("IS", "OOS", "30D"):
        layers_json[period] = {}
        base0 = (layers.get((period, 0)) or {}).get("big13")
        for b in (0, 1, 2, ALL_KEY):
            d = layers.get((period, b))
            if not d:
                continue
            lf = 1.0 if b == 0 else _ratio(d.get("big13"), base0)
            layers_json[period][str(b)] = {
                "n": d["n"], "big13": d["big13"], "big19": d["big19"],
                "hit72": d["hit72"], "abs72": d["abs72"], "lift": lf,
                "sparse_warning": d["sparse_warning"],
            }
    pools_json = {}
    for p in ("IS", "OOS", "30D"):
        d = _pool_baseline(layers, p)
        pools_json[p] = {"n": d["n"], "big13": d["big13"], "big19": d["big19"]} if d else None
    return {
        "report_date": today.isoformat(),
        "open_total": snap["open_total"],
        "pre2_hits": snap["hits"],
        "avg7": base7["avg7"],
        "delta7": base7["delta"],
        "hit_source": source,
        "leak_alerts": snap["leak_alerts"],
        "hit_leak_alerts": sum(1 for r in snap["rows"] if r["exante_leak_alert"]),
        "no_market_daily": snap["no_market_daily"],
        "oos_lift": assess["oos_lift"],
        "d30_lift": assess["d30_lift"],
        "lift_drop_pct": assess["lift_drop_pct"],
        "hi_drop_pct": assess["hi_drop_pct"],
        "driver": assess["driver"],
        "risk_alert": bool(assess["is_risk_alert"]),
        "pool_baselines": json.dumps(pools_json, ensure_ascii=False),
        "layers": json.dumps(layers_json, ensure_ascii=False),
        "risk_flags": json.dumps(assess["risk_flags"], ensure_ascii=False),
        "notes": json.dumps(assess["notes"], ensure_ascii=False),
        "hits_snapshot": json.dumps(snap["rows"], ensure_ascii=False),
    }


def _seven_day_baseline(conn, today: date, today_hits: int, save: bool) -> dict:
    """近 7 个 UTC 自然日（含今日）open 池 pre2 命中数与【日期-命中数量】成对序列。

    优先读 biz.catalyst_pre2_daily 已落库记录；缺日按同口径回算补齐（s.created_at::date <= d
    且 status='open'），落库后后续运行直接读取，当日实盘 UPSERT 覆盖。
    """
    _ensure_table(conn)
    recorded = _load_daily_hits(conn, today - timedelta(days=6), today - timedelta(days=1))
    values = []
    pairs = []
    estimated_days = 0
    for i in range(6, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        if d == today.isoformat():
            v, source = today_hits, "live"
        elif d in recorded:
            v, source = recorded[d], "recorded"
        else:
            v = _open_pool_hits(conn, as_of=date.fromisoformat(d), with_details=False)["hits"]
            source = "backfill"
            estimated_days += 1
            if save:
                _upsert_backfill(conn, date.fromisoformat(d), v)
        values.append(v)
        pairs.append({"date": d, "hits": v, "source": source})
    avg7 = sum(values) / len(values)
    return {
        "values": values,
        "pairs": pairs,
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


def _pool_baseline(layers: dict, period: str) -> dict | None:
    """全池基线 big13/big19（优先取 DB 端 GROUPING SETS 汇总，缺失时按 N 加权回退）。"""
    d = layers.get((period, ALL_KEY))
    if d and d.get("big13") is not None:
        return d
    groups = [g for g in (layers.get((period, k)) for k in (0, 1, 2)) if g and g.get("n")]
    tot = sum(g["n"] for g in groups)
    if not tot:
        return None
    def _w(key):
        parts = [(g["n"], g[key]) for g in groups if g.get(key) is not None]
        return round(sum(n * v for n, v in parts) / sum(n for n, _ in parts), 1) if parts else None
    return {"period": period, "pre2": ALL_KEY, "n": tot,
            "big13": _w("big13"), "big19": _w("big19"),
            "hit72": _w("hit72"), "abs72": _w("abs72")}


def _assess(layers: dict, snap: dict) -> dict:
    oos_lift = _lift(layers, "OOS") or _lift(layers, "IS")
    d30_lift = _lift(layers, "30D")
    oos_base = (layers.get(("OOS", 0)) or {}).get("big13")
    d30_base = (layers.get(("30D", 0)) or {}).get("big13")
    oos_hi = (layers.get(("OOS", 2)) or {}).get("big13")
    d30_hi = (layers.get(("30D", 2)) or {}).get("big13")
    oos_hi19 = (layers.get(("OOS", 2)) or {}).get("big19")
    d30_hi19 = (layers.get(("30D", 2)) or {}).get("big19")
    oos_hi_n = (layers.get(("OOS", 2)) or {}).get("n", 0)
    d30_hi_n = (layers.get(("30D", 2)) or {}).get("n", 0)
    d30_lo_n = (layers.get(("30D", 0)) or {}).get("n", 0)
    oos_pool = _pool_baseline(layers, "OOS")
    d30_pool = _pool_baseline(layers, "30D")

    sparse = d30_hi_n < EXANTE_SPARSE_WARN_N or d30_lo_n < EXANTE_SPARSE_WARN_N or oos_hi_n < EXANTE_SPARSE_WARN_N

    # 环比 = 近 30 天 vs OOS 基准；lift = big13(pre2=2) / big13(pre2=0)
    base_shift = hi_shift = lift_shift = hi_drop_pct = lift_drop_pct = None
    if None not in (oos_base, d30_base, oos_hi, d30_hi, oos_lift, d30_lift) and \
            oos_base > 0 and oos_hi > 0 and oos_lift > 0:
        base_shift = round((d30_base - oos_base) / oos_base * 100, 1)
        hi_shift = round((d30_hi - oos_hi) / oos_hi * 100, 1)
        lift_shift = round((d30_lift - oos_lift) / oos_lift * 100, 1)
        hi_drop_pct = round((oos_hi - d30_hi) / oos_hi * 100, 1)
        lift_drop_pct = round((oos_lift - d30_lift) / oos_lift * 100, 1)

    # 归因：lift = pre2=2 绝对概率 / 市场基线(pre2=0)，分母抬升本身即会压低 lift
    driver = "unknown"
    if None not in (base_shift, hi_shift, lift_shift):
        if base_shift >= BASELINE_SHIFT_PCT and hi_shift > -15:
            driver = "baseline"
        elif hi_shift <= -15 and base_shift < BASELINE_SHIFT_PCT:
            driver = "factor_decay"
        elif hi_shift <= -15 and base_shift >= BASELINE_SHIFT_PCT:
            driver = "mixed"
        elif lift_shift < 0:
            driver = "baseline" if base_shift > hi_shift else "factor_decay"
        else:
            driver = "stable"

    sparse_tail = "；尾部样本稀疏，归因仅供参考" if sparse else ""
    if driver == "baseline":
        attribution = ("市场基线抬升（lift 分母 pre2=0 big13 %+.1f%%），"
                       "pre2=2 绝对概率仅 %+.1f%%，属市场基线变化而非因子绝对效果衰减%s"
                       % (base_shift, hi_shift, sparse_tail))
    elif driver in ("factor_decay", "mixed"):
        attribution = ("因子本身绝对概率衰减（pre2=2 big13 %+.1f%%），同期市场基线 %+.1f%%，"
                       "非单纯分母抬升%s" % (hi_shift, base_shift, sparse_tail))
    elif None not in (base_shift, hi_shift, lift_shift):
        attribution = ("市场基线变化 %+.1f%% 与 pre2=2 绝对概率变化 %+.1f%% 共同作用"
                       "（lift %+.1f%%）%s" % (base_shift, hi_shift, lift_shift, sparse_tail))
    else:
        attribution = "近 30 天分层样本不足，无法稳健归因%s" % sparse_tail

    # 仅三条风险预警触发条件
    risk_flags = []
    hit_leaks = sum(1 for r in snap["rows"] if r["exante_leak_alert"])
    if snap["leak_alerts"] > 0 or hit_leaks > 0:
        risk_flags.append("① exante_leak_alert>0：全量 open 池时序防泄漏告警 %d 条（当日命中清单 %d 条）"
                          % (snap["leak_alerts"], hit_leaks))
    if hi_drop_pct is not None and hi_drop_pct > HI_BIG13_DROP_ALERT_PCT:
        risk_flags.append("② pre2=2 绝对 big13 环比下跌 %.1f%% > %.0f%%（OOS %.1f%% → 近30天 %.1f%%）"
                          % (hi_drop_pct, HI_BIG13_DROP_ALERT_PCT, oos_hi, d30_hi))
    if lift_drop_pct is not None and lift_drop_pct > LIFT_DROP_ALERT_PCT:
        risk_flags.append("③ lift 环比下滑 %.1f%% > %.0f%%（OOS %.2fx → 近30天 %.2fx）；归因：%s"
                          % (lift_drop_pct, LIFT_DROP_ALERT_PCT, oos_lift, d30_lift, attribution))

    def _p(v):
        return "—" if v is None else "%.1f%%" % v

    def _d(v):
        return "—" if v is None else "%+.1f%%" % v

    notes = []
    if sparse:
        notes.append("【统计稳定性】近30天 pre2=2 N=%d、pre2=0 N=%d（低于 %d），"
                     "统计不稳定，不可交易；以下仅为事实观测。"
                     % (d30_hi_n, d30_lo_n, EXANTE_SPARSE_WARN_N))
    notes.append("市场基线变化：lift 分母 pre2=0 big13 由 OOS %s 变为近30天 %s（%s）；"
                 "全池基线 big13 %s → %s、big19 %s → %s。"
                 % (_p(oos_base), _p(d30_base), _d(base_shift),
                    _p(oos_pool.get("big13") if oos_pool else None),
                    _p(d30_pool.get("big13") if d30_pool else None),
                    _p(oos_pool.get("big19") if oos_pool else None),
                    _p(d30_pool.get("big19") if d30_pool else None)))
    notes.append("因子绝对效果变化：pre2=2 绝对 big13 由 OOS %s 变为近30天 %s（%s）；"
                 "big19 %s → %s（%s）。"
                 % (_p(oos_hi), _p(d30_hi), _d(hi_shift),
                    _p(oos_hi19), _p(d30_hi19),
                    "—" if None in (oos_hi19, d30_hi19) else "%+.1f%%" % ((d30_hi19 - oos_hi19) / oos_hi19 * 100)
                    if oos_hi19 else "—"))
    if lift_shift is not None and lift_shift < 0:
        notes.append("lift 下降归因（%+.1f%%，%.2fx → %.2fx）：%s。"
                     % (lift_shift, oos_lift, d30_lift, attribution))
    else:
        notes.append("lift 变化：%s（OOS %s → 近30天 %s），未见 lift 下降。"
                     % (_d(lift_shift),
                        "—" if oos_lift is None else "%.2fx" % oos_lift,
                        "—" if d30_lift is None else "%.2fx" % d30_lift))

    return {
        "risk_flags": risk_flags,
        "is_risk_alert": bool(risk_flags),
        "oos_lift": oos_lift, "d30_lift": d30_lift,
        "lift_drop_pct": lift_drop_pct, "hi_drop_pct": hi_drop_pct,
        "oos_base_big13": oos_base, "d30_base_big13": d30_base,
        "driver": driver, "attribution": attribution,
        "sparse": sparse, "notes": notes,
    }


# ----------------------------------------------------------------------
# 邮件渲染（纯文本对齐，禁止复杂嵌套表格）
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


def _fmt_num(v, digits=2, suffix=""):
    return ("%." + str(digits) + "f%s") % (v, suffix) if v is not None else "—"


def _pct(v, digits=1):
    return ("%." + str(digits) + "f%%") % v if v is not None else "—"


def _ratio(a, b):
    return round(a / b, 2) if a is not None and b not in (None, 0) else None


def _block(title: str, lines: list) -> str:
    """简单文本块：单色背景 + 等宽预排版，不使用任何表格。"""
    return ('<div style="margin:18px 0 6px;font-size:14px;font-weight:700;color:#111827">%s</div>'
            '<div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:10px 14px">'
            '<pre style="margin:0;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;'
            'font-size:12px;line-height:1.75;white-space:pre-wrap;word-break:break-word;color:#1f2937">%s</pre>'
            '</div>' % (_html.escape(title), _html.escape("\n".join(str(x) for x in lines))))


def render_html(today: date, snap: dict, base7: dict, layers: dict, assess: dict) -> str:
    bj_date = (today + timedelta(days=1)).isoformat()  # UTC 日期 +8h 对应的北京时间日期
    s = []
    s.append('<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:860px;margin:auto;padding:16px;background:#f9fafb;color:#111827">')
    s.append('<div style="background:#f8fafc;color:#111827;border-bottom:1px solid #e2e8f0;padding:18px 22px;border-radius:10px 10px 0 0">'
             '<div style="font-size:19px;font-weight:700">%s</div>'
             '<div style="font-size:12px;opacity:.9;margin-top:6px">统计日期：%s (UTC) / %s (北京时间 UTC+8)</div>'
             '<div style="font-size:12px;opacity:.95;margin-top:5px">'
             '前提：特征严格早于信号生成时间，不混入事后特征；本系统<strong>不预测涨跌方向</strong>。</div>'
             '<div style="font-size:11px;opacity:.82;margin-top:7px;line-height:1.6">%s</div>'
             '</div>' % (_html.escape(SUBJECT), today.isoformat(), bj_date, _html.escape(RISK_RULES_NOTE)))
    s.append('<div style="background:#fff;border:1px solid #e5e7eb;border-top:none;padding:16px 22px;border-radius:0 0 10px 10px">')

    # 固定提示（开头）
    s.append('<div style="background:#eff6ff;border-left:3px solid #3b82f6;padding:10px 12px;border-radius:0 6px 6px 0;font-size:12px;color:#1e40af;margin-bottom:14px">'
             '<b>固定提示：%s。</b> 本报告仅输出统计事实，不提供交易建议；pre2 为独立观察清单，不升级 A/B 可动作池。'
             '</div>' % FIXED_DISCLAIMER)

    # 风险预警（仅命中 ① / ② / ③ 三条规则时展示）
    if assess["is_risk_alert"]:
        lines = ["【⚠️ 风险预警】"]
        lines += ["  " + f for f in assess["risk_flags"]]
        if snap["leak_alerts"] > 0 or any(r["exante_leak_alert"] for r in snap["rows"]):
            lines.append("  存在泄露，禁止参与事前筛选的 blocked_fields：" + ", ".join(BLOCKED_FIELDS))
        s.append('<div style="background:#fef2f2;border:1px solid #fca5a5;border-radius:8px;padding:12px 14px;margin-bottom:16px">'
                 '<pre style="margin:0;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;'
                 'font-size:12px;line-height:1.75;white-space:pre-wrap;word-break:break-word;color:#7f1d1d">%s</pre>'
                 '</div>' % _html.escape("\n".join(lines)))

    # 一、概览
    ov = [
        "今日 pre2 命中总条数：%d 条" % snap["hits"],
        "近 7 天【日期-命中数量】成对序列：",
    ]
    for p in base7["pairs"]:
        ov.append("  %s - %d 条" % (p["date"], p["hits"]))
    ov.append("近 7 日均值：%.2f 条（今日 %+.2f 条）" % (base7["avg7"], base7["delta"]))
    ov.append("全量 open 池：%d 条；筛选规则 vol20≥%s 且 vratio≥%s（独立于 G1/G2 事件评分）"
              % (snap["open_total"], EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN))
    if base7["estimated_days"]:
        ov.append("注：其中 %d 天为按同口径回算，随每日实盘落库自动覆盖。" % base7["estimated_days"])
    s.append(_block("一、概览", ov))

    # 二、监控指标（pre2=0 / 1 / 2 三组 + 全池基线）
    mon = [
        "注释：方向命中率仅做随机性对照，不代表预测能力（本系统不预测涨跌方向）；",
        "      big13 = |72h 超额收益| ≥ 13.41%，big19 = ≥ 19.26%；",
        "      lift = 同一时段该组 big13 / pre2=0 组 big13；",
        "      N < %d 追加【⚠️统计不稳定，不可交易】。" % EXANTE_SPARSE_WARN_N,
        "",
    ]
    for period, label in [("IS", "IS 9–10月"), ("OOS", "OOS 11–12月"), ("30D", "近 30 天")]:
        mon.append("[%s]" % label)
        base0 = (layers.get((period, 0)) or {}).get("big13")
        for pre2 in (0, 1, 2):
            d = layers.get((period, pre2))
            if not d:
                continue
            lf = 1.0 if pre2 == 0 else _ratio(d.get("big13"), base0)
            line = ("  pre2=%d | N=%d | big13=%s | big19=%s | 方向命中率=%s | lift=%s"
                    % (pre2, d["n"], _pct(d.get("big13")), _pct(d.get("big19")),
                       _pct(d["hit72"] * 100 if d["hit72"] is not None else None, 2),
                       "—" if lf is None else "%.2fx" % lf))
            if d["sparse_warning"]:
                line += "  【⚠️统计不稳定，不可交易】"
            mon.append(line)
        pool = _pool_baseline(layers, period)
        mon.append("  全池基线 | big13=%s | big19=%s"
                   % (_pct(pool.get("big13") if pool else None),
                      _pct(pool.get("big19") if pool else None)))
        mon.append("")
    s.append(_block("二、监控指标（pre2=0 / pre2=1 / pre2=2 三组 + 全池基线）", mon))

    # 三、安全校验
    leak_n = snap["leak_alerts"]
    hit_leak_n = sum(1 for r in snap["rows"] if r["exante_leak_alert"])
    safe = [
        "时序防泄漏告警条数：%d 条（全量 open 池逐条校验 %d 条）" % (leak_n, snap["open_total"]),
        "当日命中清单 leak_alert：%d 条" % hit_leak_n,
        "特征时间纪律：market_date < catalyst_signal.created_at::date；无日线 %d 条" % snap["no_market_daily"],
    ]
    if leak_n > 0 or hit_leak_n > 0:
        safe.append("存在泄露，禁止参与事前筛选的 blocked_fields：" + ", ".join(BLOCKED_FIELDS))
    else:
        safe.append("无时序防泄漏告警")
    s.append(_block("三、安全校验（时序防泄漏）", safe))

    # 四、定性备注
    s.append(_block("四、定性备注（明确区分：市场基线变化 vs 因子绝对效果变化）", assess["notes"]))

    # 五、命中标的清单（正文最多前 10 条）
    hits_lines = ["共 %d 条，正文展示前 %d 条：" % (snap["hits"], min(MAX_HIT_ROWS, len(snap["rows"])))]
    if not snap["rows"]:
        hits_lines = ["当日命中 0（全量 open 池无标的满足 vol20≥%s 且 vratio≥%s）。"
                      % (EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN)]
    else:
        for i, r in enumerate(snap["rows"][:MAX_HIT_ROWS], 1):
            name = r["symbol"] or "—"
            if r["name"] and r["name"] != r["symbol"]:
                name = "%s / %s" % (r["symbol"], r["name"])
            hits_lines.append(
                "%d. 标的名称：%s | vol20：%s | vratio：%s | prelaunch_ret_24h：%s | 事前市值 USD：%s"
                % (i, name, _fmt_num(r["vol20"]), _fmt_num(r["vratio"], 2, "x"),
                   _fmt_pct(r["prelaunch_ret_24h"], 2), _fmt_mcap(r["exante_mcap"])))
            hits_lines.append("   催化剂事件标题：%s" % (r.get("catalyst_title") or "（无标题）"))
        remain = snap["hits"] - min(MAX_HIT_ROWS, snap["hits"])
        if remain > 0:
            hits_lines.append("剩余 %d 条，请至决策台页面查看完整列表" % remain)
    s.append(_block("五、命中标的清单（%d 条）" % snap["hits"], hits_lines))

    # 文末固定免责
    s.append('<div style="margin-top:18px;padding:12px 14px;background:#fffbeb;border:1px solid #fde68a;border-radius:8px;'
             'font-size:12px;color:#92400e;line-height:1.7"><b>固定免责：</b>%s</div>'
             % _html.escape(FULL_DISCLAIMER))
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
        metric_row = _build_metric_row(today, snap, base7, layers, assess)
        if save:
            _upsert_daily(conn, metric_row)
    return {
        "date": today.isoformat(),
        "date_beijing": (today + timedelta(days=1)).isoformat(),
        "subject": SUBJECT,
        "risk_alert": assess["is_risk_alert"],
        "risk_flags": assess["risk_flags"],
        "risk_rules_note": RISK_RULES_NOTE,
        "fixed_disclaimer": FIXED_DISCLAIMER,
        "full_disclaimer": FULL_DISCLAIMER,
        "overview": {
            "hits": snap["hits"], "open_total": snap["open_total"],
            "avg7": base7["avg7"], "delta": base7["delta"],
            "ratio": base7["ratio"], "values": base7["values"],
            "pairs": base7["pairs"], "estimated_days": base7["estimated_days"],
        },
        "safety": {
            "leak_alerts": snap["leak_alerts"],
            "hit_leak_alerts": sum(1 for r in snap["rows"] if r["exante_leak_alert"]),
            "no_market_daily": snap["no_market_daily"],
            "blocked_fields": BLOCKED_FIELDS,
            "uses_resonance": False,
        },
        "layers": sorted((v for v in layers.values() if v["pre2"] != ALL_KEY),
                         key=lambda x: (["IS", "OOS", "30D"].index(x["period"]), x["pre2"])),
        "pool_baselines": {p: _pool_baseline(layers, p) for p in ("IS", "OOS", "30D")},
        "assessment": assess,
        "hits_list": snap["rows"],
        "hits_list_shown": snap["rows"][:MAX_HIT_ROWS],
        "metric_row": metric_row,
        "html": render_html(today, snap, base7, layers, assess),
    }


def _print_history(conn, days: int) -> None:
    rows = conn.execute(
        "SELECT report_date::text AS d, pre2_hits, avg7, hit_source, leak_alerts, "
        "oos_lift, d30_lift, lift_drop_pct, driver, risk_alert "
        "FROM %s ORDER BY report_date DESC LIMIT %%s" % DAILY_TABLE,
        (days,),
    ).fetchall()
    print("日期(UTC) | 命中 | 近7日均值 | 来源 | 泄露 | OOS lift | 30D lift | lift下滑% | 归因 | 风险预警")
    for r in reversed(rows):
        print("%s | %d | %s | %s | %d | %s | %s | %s | %s | %s" % (
            r["d"], r["pre2_hits"], r["avg7"], r["hit_source"], r["leak_alerts"],
            r["oos_lift"], r["d30_lift"], r["lift_drop_pct"], r["driver"] or "—",
            "是" if r["risk_alert"] else "否",
        ))
    print("共 %d 行（表：%s）" % (len(rows), DAILY_TABLE))


def main() -> int:
    parser = argparse.ArgumentParser(description="Catalyst Pre2 事前波动前兆 · 每日监控邮件")
    parser.add_argument("--mail", action="store_true", help="发送邮件并落库")
    parser.add_argument("--save", action="store_true", help="落库但不发信")
    parser.add_argument("--history", type=int, default=None, metavar="N", help="查看已落库近 N 天事实表")
    parser.add_argument("--out", type=str, default=None, help="保存 HTML 报告到指定路径")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON（不含 HTML）")
    args = parser.parse_args()

    if args.history is not None:
        with db.get_conn() as conn:
            _ensure_table(conn)
            _print_history(conn, args.history)
        return 0

    report = build_report(save=(args.mail or args.save))
    if args.out:
        Path(args.out).write_text(report["html"], encoding="utf-8")

    if args.json:
        payload = {k: v for k, v in report.items() if k != "html"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        o = report["overview"]
        print("%s (UTC) / %s (北京时间)  %s"
              % (report["date"], report["date_beijing"],
                 "【⚠️ 风险预警】" if report["risk_alert"] else ""))
        print("今日 pre2 命中: %d / open %d；近7日均值 %.2f（%+.2f）"
              % (o["hits"], o["open_total"], o["avg7"], o["delta"]))
        print("近7天序列: " + ", ".join("%s-%d" % (p["date"], p["hits"]) for p in o["pairs"]))
        print("安全校验: leak_alerts=%d, uses_resonance=False"
              % report["safety"]["leak_alerts"])
        print("OOS lift=%s, 近30天 lift=%s" % (report["assessment"]["oos_lift"], report["assessment"]["d30_lift"]))
        for n in report["assessment"]["notes"]:
            print("  " + n)
        for f in report["risk_flags"]:
            print("  ⚠️ " + f)
        print(FULL_DISCLAIMER)

    if args.mail:
        settings = get_settings(require_database=False)
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("SMTP 未配置，邮件未发送", file=sys.stderr)
            return 2
        ok, msg = notifier.send(
            report["subject"],
            report["html"],
            from_name="Catalyst Pre2 监控",
        )
        print("MAIL:", "OK" if ok else "FAILED", msg, "to=", settings.smtp_to)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
