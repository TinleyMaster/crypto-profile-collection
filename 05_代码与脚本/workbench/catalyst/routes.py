"""
催化剂决策管道 — Flask 路由（API）

提供以下接口：
  GET  /api/catalyst/health           管道健康指标
  GET  /api/catalyst/signals          信号列表（分页+筛选）
  GET  /api/catalyst/signals/<id>     信号详情
  GET  /api/catalyst/stats            信号统计概览
"""
from __future__ import annotations

import os
import sys
import time
import threading
from pathlib import Path
import csv
import io
from datetime import datetime, timezone
from flask import Blueprint, Response, jsonify, request

from .asset_class import ASSET_CLASS_SQL, CRYPTO_NATIVE, CRYPTO_NATIVE_FILTER_SQL
from .direction_guard import converge_direction_conflicts, guard_signal, is_displayable_title

# 路径兼容（Docker / 本地）
if os.path.exists("/app/scripts/src"):
    SCRIPTS_SRC = Path("/app/scripts/src")
else:
    WORKSPACE_ROOT = Path(__file__).resolve().parent.parent  # workbench/
    CODE_ROOT = WORKSPACE_ROOT.parent  # 05_代码与脚本/
    SCRIPTS_SRC = CODE_ROOT / "scripts" / "src"

if str(SCRIPTS_SRC) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_SRC))

from . import db  # noqa: E402
from .catalyst_trace import USER_DICT_CN  # noqa: E402

catalyst_bp = Blueprint("catalyst", __name__, url_prefix="/api/catalyst")

# P2 刀 1：overview 守卫池实测 ~15s，加 60s 只读缓存供首屏同源复用与降低冷压力。
# ?refresh=1 可旁路缓存；缓存内容仅为 JSON 可序列化 dict。
_OVERVIEW_CACHE_TTL = 60.0
_OVERVIEW_CACHE: dict = {"ts": 0.0, "payload": None}


def get_cached_overview() -> dict | None:
    """供 /api/overview-brief 复用的同源决策台计数（未命中返回 None，不阻塞首屏）。"""
    if _OVERVIEW_CACHE["payload"] is None:
        return None
    if time.time() - _OVERVIEW_CACHE["ts"] > _OVERVIEW_CACHE_TTL:
        return None
    return _OVERVIEW_CACHE["payload"]


# ============================================================
# 工具函数
# ============================================================

def _parse_bool(v: str | None) -> bool | None:
    if v is None:
        return None
    v = v.lower().strip()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no"):
        return False
    return None


def _row_to_signal(row: dict) -> dict:
    """把数据库行转为 API 返回结构（标准化日期 + 数值类型）。"""
    item = dict(row)
    # 日期字段转字符串
    for dt_field in (
        "published_at", "created_at", "updated_at", "expires_at",
        "pre_alert_sent_at", "notified_at", "backtest_hitted_at",
        "exante_feature_date",
    ):
        if item.get(dt_field) and hasattr(item[dt_field], "isoformat"):
            item[dt_field] = item[dt_field].isoformat()
    # DECIMAL -> float
    for num_field in (
        "entry_price", "stop_loss", "take_profit", "rr_ratio",
        "confidence", "entry_trigger_price", "backtest_pnl",
        "prelaunch_ret_24h", "exante_mcap", "exante_vol20", "exante_vratio",
    ):
        if item.get(num_field) is not None:
            item[num_field] = float(item[num_field])
    # P2R2-R2：为决策台卡片提供与主资产同口径的关联代币列表（含 asset_class），
    # 使前端复用与首页资产库/事件日历同一个 P2.renderRelatedAssets 徽章组件
    if item.get("symbol") or item.get("asset_id") is not None:
        item["related_assets"] = [{
            "asset_id": item.get("asset_id"),
            "symbol": item.get("symbol"),
            "asset_name": item.get("asset_name"),
            "asset_class": item.get("asset_class") or CRYPTO_NATIVE,
            "asset_type": item.get("asset_type"),
            "asset_source": "signal_asset",
        }]
    return item


# 超额收益合理区间（剔除 beta 异常导致的极端值：24h 1594 条 / 72h 112 条越界）
EXCESS_24H_BOUND = 50.0
EXCESS_72H_BOUND = 100.0
BENCH_MIN_SAMPLE = 100


def _f(v, digits=2):
    """DECIMAL / None -> float / None。"""
    return round(float(v), digits) if v is not None else None


# ============================================================
# 事前异动前兆通道（pre2）— 独立于 G1/G2 的观察清单
# ============================================================
# 规则：vol20 >= 8（事件前 20 日日收益波动率 stddev）且 vratio >= 3
#      （事件前一日成交量 / 前 19 日均量）。
# 时序纪律：所有日线特征严格取 market_date < s.created_at::date 的最近一日，
#          绝不引用 resonance_score 等事件后字段，不改 A/B/C 准入与排序。
EXANTE_VOL20_MIN = 8.0
EXANTE_VRATIO_MIN = 3.0
EXANTE_SPARSE_WARN_N = 100
EXANTE_WARNING = (
    "仅识别事前高波动前兆，不预测涨跌方向；基于事件前已存在的 20 日波动率+量比，"
    "独立于 G1/G2 事件评分；当前命中 XX 条"
)
EXANTE_RULE_NOTE = (
    "pre2 = (vol20 >= 8 且 vratio >= 3)，vol20 为事件前 20 日日收益标准差、"
    "vratio 为事件前一日成交量 / 前 19 日均量，均严格早于信号生成时间；"
    "这是独立观察清单，不升级 A/B 可动作池，不能作为单边开仓依据。"
)

EXANTE_JOIN_SQL = """
    LEFT JOIN biz.catalyst_grade g_ex ON g_ex.catalyst_id = s.catalyst_id
    LEFT JOIN LATERAL (
        WITH recent AS (
            SELECT DISTINCT ON (md.market_date)
                   md.market_date, md.market_cap, md.volume_24h, md.change_24h
            FROM biz.asset_market_daily md
            WHERE md.asset_id = s.asset_id
              AND md.market_date < s.created_at::date
              AND md.is_anomaly IS NOT TRUE
            ORDER BY md.market_date DESC, md.source_code
            LIMIT 20
        ),
        anchor AS (
            SELECT * FROM recent ORDER BY market_date DESC LIMIT 1
        )
        SELECT
            anchor.market_date AS exante_feature_date,
            anchor.market_cap AS exante_mcap,
            (stddev_samp(recent.change_24h)
                FILTER (WHERE recent.market_date <> anchor.market_date))::numeric AS exante_vol20,
            (anchor.volume_24h / NULLIF(avg(NULLIF(recent.volume_24h, 0))
                FILTER (WHERE recent.market_date <> anchor.market_date), 0))::numeric AS exante_vratio
        FROM anchor CROSS JOIN recent
        GROUP BY anchor.market_date, anchor.market_cap, anchor.volume_24h
    ) ex ON TRUE
"""


def _build_signal_query(args):
    """解析信号列表 / 导出的公共筛选条件，确保两处口径严格同源。"""
    tier = args.get("tier", "").strip()
    status = args.get("status", "open").strip()
    kind = args.get("kind", "").strip()
    tech_state = args.get("technical_state", "").strip()
    sentiment = args.get("sentiment", "").strip()
    order_filter = args.get("order", "").strip().lower()
    q = args.get("q", "").strip()
    hours = int(args.get("hours", 168))
    event_hours = int(args.get("event_hours", 0))
    group_by_event = args.get("group_by_event", "").strip().lower() in ("1", "true", "yes")
    pre2_only = _parse_bool(args.get("pre2") or args.get("exante_vol_signal")) is True
    limit = min(int(args.get("limit", 20)), 200)
    offset = max(int(args.get("offset", 0)), 0)
    sort = args.get("sort", "composite_score").strip()
    order_dir = args.get("order_dir", "desc").strip().lower()

    sort_allowed = {"composite_score", "created_at", "expires_at", "base_strength", "rr_ratio"}
    if sort not in sort_allowed:
        sort = "composite_score"
    if order_dir not in ("asc", "desc"):
        order_dir = "desc"

    where = ["1=1"]
    params = []

    # 可动作池过期闸门（审计 2026-12-28 P1-4）：expires_at 已过的信号
    # 不得留在默认 open 可动作列表；include_expired=1 可显式豁免（用于事后复盘）
    include_expired = _parse_bool(args.get("include_expired")) is True
    if not include_expired:
        where.append("(s.expires_at IS NULL OR s.expires_at > NOW())")

    # CCKLINE-P1R-B4：结构化类别闸门——非原生加密（稳定币/代币化股票/TradFi 衍生）
    # 不得进入可动作池；include_non_crypto=1 可显式豁免用于隔离区视图
    include_non_crypto = _parse_bool(args.get("include_non_crypto")) is True
    if not include_non_crypto:
        where.append(CRYPTO_NATIVE_FILTER_SQL)

    for key, col, val in (
        ("tier", "s.tier", tier),
        ("status", "s.status", status),
        ("kind", "s.kind", kind),
        ("technical_state", "s.technical_state", tech_state),
        ("sentiment", "ac.ai_sentiment", sentiment),
    ):
        if val:
            items = [x.strip() for x in val.split(",") if x.strip()]
            if items:
                placeholders = ",".join(["%s"] * len(items))
                where.append(f"{col} IN ({placeholders})")
                params.extend(items)

    if event_hours > 0:
        where.append("ac.published_at >= NOW() - (%s || ' hours')::interval")
        params.append(str(event_hours))

    if q:
        like = f"%{q}%"
        where.append("""(
            a.canonical_symbol ILIKE %s OR a.canonical_name ILIKE %s
            OR ac.title ILIKE %s OR COALESCE(ac.title_cn, '') ILIKE %s
            OR COALESCE(ac.ai_summary, '') ILIKE %s
        )""")
        params.extend([like] * 5)

    if hours > 0:
        where.append("s.created_at >= NOW() - (%s || ' hours')::interval")
        params.append(str(hours))

    need_exante = pre2_only or _parse_bool(args.get("include_exante")) is True
    join_sql = """
        JOIN core.asset a ON a.asset_id = s.asset_id
        JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
    """ + (EXANTE_JOIN_SQL if need_exante else "")
    if pre2_only:
        where.append("(ex.exante_vol20 >= %s AND ex.exante_vratio >= %s)")
        params.extend([EXANTE_VOL20_MIN, EXANTE_VRATIO_MIN])
    if order_filter == "2":
        where.append("""
            EXISTS (SELECT 1 FROM biz.catalyst_second_order so
                    WHERE so.catalyst_id = s.catalyst_id
                      AND so.asset_id = s.asset_id)
        """)
    elif order_filter == "direct":
        where.append("""
            NOT EXISTS (SELECT 1 FROM biz.catalyst_second_order so
                        WHERE so.catalyst_id = s.catalyst_id
                          AND so.asset_id = s.asset_id)
        """)

    return {
        "where_sql": " AND ".join(where),
        "join_sql": join_sql,
        "params": params,
        "sort": sort,
        "order_dir": order_dir,
        "group_by_event": group_by_event,
        "pre2_only": pre2_only,
        "select_cols": SIGNAL_SELECT_COLS if need_exante else SIGNAL_SELECT_BASE,
        "tier": tier,
        "sentiment": sentiment,
        "limit": limit,
        "offset": offset,
    }


def _event_type_benchmarks(conn):
    """按事件类型聚合历史 72h 实测基准（同类型历史，不等于单条信号实测）。"""
    rows = conn.execute(f"""
        SELECT ac.ai_event_type AS event_type,
               COUNT(*) AS n,
               ROUND(AVG(o.hit_72h::int), 4) AS hit72,
               ROUND(AVG(o.excess_72h)::numeric, 2) AS avg72,
               ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY o.excess_72h)::numeric, 2) AS med72,
               ROUND(AVG(o.hit_24h::int), 4) AS hit24,
               ROUND(AVG(o.excess_24h)::numeric, 2) AS avg24
        FROM biz.catalyst_outcome o
        JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
        WHERE o.excess_72h IS NOT NULL
          AND o.excess_72h BETWEEN -{EXCESS_72H_BOUND} AND {EXCESS_72H_BOUND}
        GROUP BY 1
        HAVING COUNT(*) >= {BENCH_MIN_SAMPLE}
        ORDER BY 2 DESC
    """).fetchall()
    return {
        str(r["event_type"] or "unknown"): {
            "n": r["n"],
            "hit72": _f(r["hit72"], 4),
            "avg72": _f(r["avg72"]),
            "med72": _f(r["med72"]),
            "hit24": _f(r["hit24"], 4),
            "avg24": _f(r["avg24"]),
        }
        for r in rows
    }


def _performance_summary(conn):
    """全量后验表现 + 数据覆盖边界 + 校准权重对照。"""
    g = conn.execute(f"""
        SELECT
            COUNT(*) FILTER (WHERE excess_72h IS NOT NULL
                             AND excess_72h BETWEEN -{EXCESS_72H_BOUND} AND {EXCESS_72H_BOUND}) AS n72,
            ROUND(AVG(hit_72h::int) FILTER (WHERE excess_72h BETWEEN -{EXCESS_72H_BOUND} AND {EXCESS_72H_BOUND}), 4) AS hit72,
            ROUND(AVG(excess_72h) FILTER (WHERE excess_72h BETWEEN -{EXCESS_72H_BOUND} AND {EXCESS_72H_BOUND}), 2) AS avg72,
            ROUND((PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY excess_72h)
                   FILTER (WHERE excess_72h BETWEEN -{EXCESS_72H_BOUND} AND {EXCESS_72H_BOUND}))::numeric, 2) AS med72,
            COUNT(*) FILTER (WHERE excess_72h >= 5 AND excess_72h <= {EXCESS_72H_BOUND}) AS ge5,
            COUNT(*) FILTER (WHERE excess_72h <= -5 AND excess_72h >= -{EXCESS_72H_BOUND}) AS le_n5,
            COUNT(*) FILTER (WHERE excess_24h IS NOT NULL
                             AND excess_24h BETWEEN -{EXCESS_24H_BOUND} AND {EXCESS_24H_BOUND}) AS n24,
            ROUND(AVG(hit_24h::int) FILTER (WHERE excess_24h BETWEEN -{EXCESS_24H_BOUND} AND {EXCESS_24H_BOUND}), 4) AS hit24,
            ROUND(AVG(excess_24h) FILTER (WHERE excess_24h BETWEEN -{EXCESS_24H_BOUND} AND {EXCESS_24H_BOUND}), 2) AS avg24,
            MAX(base_time) AS latest_base,
            MAX(catalyst_id) AS latest_catalyst_id,
            COUNT(*) AS total_rows
        FROM biz.catalyst_outcome
    """).fetchone()

    sig = conn.execute("""
        SELECT MIN(catalyst_id) AS min_open_catalyst_id, MAX(updated_at) AS latest_signal
        FROM biz.catalyst_signal WHERE status = 'open'
    """).fetchone()

    matched = conn.execute("""
        SELECT COUNT(*) AS cnt
        FROM biz.catalyst_signal s
        JOIN biz.catalyst_outcome o
          ON o.catalyst_id = s.catalyst_id AND o.asset_id = s.asset_id
        WHERE s.status = 'open'
    """).fetchone()["cnt"]

    calib = conn.execute("""
        SELECT dim, dim_value, sample_count, hit_rate, avg_excess_72h, calibrated_score, weight_mode
        FROM biz.catalyst_calibration
        WHERE dim = 'event_type'
          AND window_end = (SELECT MAX(window_end) FROM biz.catalyst_calibration)
        ORDER BY sample_count DESC LIMIT 12
    """).fetchall()

    return {
        "global": {
            "n72": g["n72"], "hit72": _f(g["hit72"], 4), "avg72": _f(g["avg72"]),
            "med72": _f(g["med72"]), "ge5": g["ge5"], "le_n5": g["le_n5"],
            "n24": g["n24"], "hit24": _f(g["hit24"], 4), "avg24": _f(g["avg24"]),
        },
        "by_event_type": _event_type_benchmarks(conn),
        "coverage": {
            "outcome_rows": g["total_rows"],
            "latest_base_time": g["latest_base"].isoformat() if g["latest_base"] else None,
            "latest_outcome_catalyst_id": g["latest_catalyst_id"],
            "min_open_catalyst_id": sig["min_open_catalyst_id"],
            "open_signals_with_outcome": matched,
            "gap_events": max(0, (sig["min_open_catalyst_id"] or 0) - (g["latest_catalyst_id"] or 0)),
        },
        "calibration": [dict(r) for r in calib],
        "note": (
            f"口径：相对 BTC 的超额收益；命中=方向正确；剔除 72h 超额超 ±{EXCESS_72H_BOUND:.0f}% / "
            f"24h 超 ±{EXCESS_24H_BOUND:.0f}% 的异常样本；仅 L1/klines 样本含 72h 结算。"
        ),
        "note_coverage": (
            "⚠️ 后验覆盖至 "
            + (g["latest_base"].isoformat()[:10] if g["latest_base"] else "未知")
            + f"，未结算缺口 {max(0, (sig['min_open_catalyst_id'] or 0) - (g['latest_catalyst_id'] or 0)):,} 个事件；"
            "当前 open 信号尚无对应结算样本，卡片显示的是「同类型历史基准」，不是该条信号的实测结果。"
        ),
    }


def _attach_outcome_context(conn, signals):
    """给每条信号补精确 outcome（若有）+ 同类型历史基准。"""
    if not signals:
        return signals
    bench = _event_type_benchmarks(conn)
    cids = list({r["catalyst_id"] for r in signals})
    aids = list({r["asset_id"] for r in signals})
    outcome_map = {}
    if cids and aids:
        rows = conn.execute("""
            SELECT catalyst_id, asset_id, excess_24h, excess_72h, hit_24h, hit_72h,
                   outcome_state, data_tier, ret_source, base_time
            FROM biz.catalyst_outcome
            WHERE catalyst_id = ANY(%s) AND asset_id = ANY(%s)
        """, (cids, aids)).fetchall()
        for o in rows:
            outcome_map[(o["catalyst_id"], o["asset_id"])] = {
                "excess_24h": _f(o["excess_24h"]),
                "excess_72h": _f(o["excess_72h"]),
                "hit_24h": o["hit_24h"],
                "hit_72h": o["hit_72h"],
                "outcome_state": o["outcome_state"],
                "data_tier": o["data_tier"],
                "ret_source": o["ret_source"],
                "base_time": o["base_time"].isoformat() if o["base_time"] else None,
            }
    for r in signals:
        r["outcome"] = outcome_map.get((r["catalyst_id"], r["asset_id"]))
        r["bench"] = bench.get(r.get("event_type") or "unknown")
    return signals


def _tier_cn(tier):
    return {"A": "重点关注", "B": "可跟踪", "C": "仅观察"}.get(tier, "未分级")


def _price_fmt(v):
    """与前端 price() 口径一致的紧凑价格格式。"""
    if v is None:
        return None
    n = float(v)
    if n >= 1000:
        return f"{n:,.2f}"
    if n >= 1:
        return f"{n:.4f}".rstrip("0").rstrip(".")
    return f"{n:.6f}".rstrip("0").rstrip(".")


def _signals_to_markdown(signals, perf):
    g = perf["global"]
    cov = perf["coverage"]
    state_dict = USER_DICT_CN.get("resonance_state", {})
    lines = [
        "# 催化剂决策台 · 选题清单",
        "",
        f"导出时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · 共 {len(signals)} 条",
        "",
        f"> 历史实测基准（72h）：命中率 {g['hit72']*100:.1f}% · 平均超额 {g['avg72']:+.2f}% · 样本 {g['n72']:,}",
        f"> 后验数据覆盖至 {str(cov['latest_base_time'] or '未知')[:10]}；当前 open 信号尚无结算样本，下表基准为「同类型历史事件」，非单条实测。",
        "",
        "| 档位 | 币种 | 事件 | 质量分 | 价格状态 | 事前前兆 | 入场 / 止损 / 目标 | 同类型72h基准 | 信源 |",
        "|---|---|---|---:|---|---|---|---|---|",
    ]
    for r in signals:
        title = (r.get("catalyst_title_cn") or r.get("catalyst_title") or "（无标题）").replace("|", "｜").replace("\n", " ")
        sym = r.get("symbols") and " · ".join(r["symbols"]) or r.get("symbol") or "—"
        trade = " / ".join(_price_fmt(x) or "—" for x in (r.get("entry_price"), r.get("stop_loss"), r.get("take_profit")))
        trade = trade.replace(" / —", "").rstrip(" /") or "—"
        b = r.get("bench")
        bench_txt = f"命中 {b['hit72']*100:.1f}% / {b['avg72']:+.2f}% (n={b['n']})" if b else "样本不足"
        state = state_dict.get(r.get("resonance_state"), r.get("resonance_state")) or "—"
        pre2_txt = "⚡ pre2 前兆" if r.get("exante_vol_signal") is True else "—"
        lines.append(
            f"| {r.get('tier') or '—'}·{_tier_cn(r.get('tier'))} | {sym} | {title[:80]} | "
            f"{r.get('composite_score') if r.get('composite_score') is not None else '—'} | {state} | {pre2_txt} | "
            f"{trade} | {bench_txt} | {r.get('source') or '—'} |"
        )
    lines += ["", "> 事前前兆说明：" + EXANTE_RULE_NOTE]
    return "\n".join(lines) + "\n"


def _signals_to_csv(signals):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "档位", "币种", "影响币种", "事件标题(中)", "事件原文标题", "质量分", "AI情绪",
        "价格状态", "触发条件", "参考入场", "止损", "目标", "盈亏比",
        "同类型事件", "同类型72h命中率", "同类型72h平均超额%", "同类型样本数",
        "事前20日波动率vol20", "事前量比vratio", "发布前24h涨跌%", "事前市值USD", "事前异动前兆exante_vol_signal",
        "发布时间", "信源", "原文链接", "决策链路",
    ])
    for r in signals:
        b = r.get("bench") or {}
        w.writerow([
            r.get("tier") or "", r.get("symbol") or "",
            " · ".join(r.get("symbols") or []) if r.get("symbols") else (r.get("symbol") or ""),
            r.get("catalyst_title_cn") or "", r.get("catalyst_title") or "",
            r.get("composite_score") if r.get("composite_score") is not None else "",
            r.get("ai_sentiment") or "", r.get("resonance_state") or "",
            r.get("entry_trigger") or "", r.get("entry_price") if r.get("entry_price") is not None else "",
            r.get("stop_loss") if r.get("stop_loss") is not None else "",
            r.get("take_profit") if r.get("take_profit") is not None else "",
            r.get("rr_ratio") if r.get("rr_ratio") is not None else "",
            r.get("event_type") or "", b.get("hit72") if b.get("hit72") is not None else "",
            b.get("avg72") if b.get("avg72") is not None else "", b.get("n") if b.get("n") else "",
            r.get("exante_vol20") if r.get("exante_vol20") is not None else "",
            r.get("exante_vratio") if r.get("exante_vratio") is not None else "",
            r.get("prelaunch_ret_24h") if r.get("prelaunch_ret_24h") is not None else "",
            r.get("exante_mcap") if r.get("exante_mcap") is not None else "",
            "true" if r.get("exante_vol_signal") is True else "false",
            str(r.get("published_at") or "")[:19], r.get("source") or "",
            r.get("source_url") or "",
            f"/catalyst/trace?catalyst_id={r.get('catalyst_id')}" if r.get("catalyst_id") else "",
        ])
    return "\ufeff" + buf.getvalue()


# 决策台信号列表公共列（普通模式与事件收敛模式共用，避免两处字段漂移）
SIGNAL_SELECT_BASE = f"""
    s.signal_id,
    s.catalyst_id,
    s.asset_id,
    a.canonical_symbol AS symbol,
    a.canonical_name AS asset_name,
    a.asset_type,
    a.categories,
    {ASSET_CLASS_SQL} AS asset_class,
    ac.title AS catalyst_title,
    ac.title_cn AS catalyst_title_cn,
    ac.source_code AS source,
    ac.source_url,
    ac.published_at,
    ac.ai_summary,
    ac.ai_sentiment,
    ac.ai_event_type AS event_type,
    ac.rule_event_type,
    s.kind,
    s.base_strength,
    s.resonance_score,
    s.resonance_state,
    s.persistence,
    s.persistence_verified,
    s.fundamental_pass,
    s.technical_state,
    s.entry_trigger,
    s.entry_price,
    s.stop_loss,
    s.take_profit,
    s.rr_ratio,
    s.composite_score,
    s.tier,
    s.confidence,
    s.regime,
    s.status,
    s.expires_at,
    s.created_at,
    s.updated_at,
    EXISTS (
        SELECT 1 FROM biz.catalyst_second_order so
        WHERE so.catalyst_id = s.catalyst_id
          AND so.asset_id = s.asset_id
    ) AS is_second_order
"""

# 事前异动前兆为独立观察通道（pre2），仅 pre2_only / include_exante=1 时做 LATERAL 重查询，
# 避免常规全量守卫精筛为每信号重复扫 20 日 market_daily（实测 18s → <2s）
EXANTE_SELECT_COLS = """
    g_ex.prelaunch_ret_24h,
    ex.exante_feature_date,
    ex.exante_mcap,
    ex.exante_vol20,
    ex.exante_vratio,
    (ex.exante_vol20 >= 8 AND ex.exante_vratio >= 3) AS exante_vol_signal,
    (ex.exante_feature_date IS NULL OR ex.exante_feature_date < s.created_at::date) AS exante_time_ok,
    (ex.exante_feature_date IS NOT NULL AND ex.exante_feature_date >= s.created_at::date) AS exante_leak_alert
"""
SIGNAL_SELECT_COLS = SIGNAL_SELECT_BASE + ", " + EXANTE_SELECT_COLS


def _guarded_signal_pool(conn, spec):
    """SQL 粗筛 → Python 全量守卫精筛 → 事件收敛/方向冲突收敛 → 排序。

    CCKLINE-P1R-B4：类别、稳定币参数、方向↔价格一致性、同事件方向冲突、
    null 标题五类闸门全部收敛到本函数单一路径，使列表 total、页签计数与
    实际加载卡片严格同源（open 量级 ~1.3k，全量精筛开销 <50ms）。
    返回 (排序后卡片全集, 元信息)。
    """
    rows = conn.execute(
        f"SELECT {spec.get('select_cols', SIGNAL_SELECT_BASE)} FROM biz.catalyst_signal s "
        f"{spec['join_sql']} WHERE {spec['where_sql']}",
        spec["params"],
    ).fetchall()
    signals = [_row_to_signal(dict(r)) for r in rows]

    # 字面 null / 占位标题不得外泄（API 层拦截，展示层另有兜底）
    signals = [
        s for s in signals
        if is_displayable_title(str(s.get("catalyst_title") or s.get("catalyst_title_cn") or ""))
    ]
    signals = [guard_signal(s) for s in signals]

    # 守卫降级/方向纠偏后，再次按请求 tier / sentiment 精筛
    tiers = {x.strip() for x in (spec.get("tier") or "").split(",") if x.strip()}
    if tiers:
        signals = [s for s in signals if s.get("tier") in tiers]
    sents = {x.strip().lower() for x in (spec.get("sentiment") or "").split(",") if x.strip()}
    if sents:
        signals = [s for s in signals if (s.get("ai_sentiment") or "").strip().lower() in sents]

    signals = _attach_outcome_context(conn, signals)

    if spec["group_by_event"]:
        by_cid: dict = {}
        agg: dict = {}
        for s in signals:
            cid = s["catalyst_id"]
            a = agg.setdefault(cid, {"symbols": set(), "assets": {}, "count": 0})
            if s.get("symbol"):
                a["symbols"].add(s["symbol"])
            for asset in (s.get("related_assets") or []):
                ak = asset.get("asset_id") or asset.get("symbol")
                if ak:
                    a["assets"].setdefault(ak, asset)
            a["count"] += 1
            cur = by_cid.get(cid)
            if cur is None or (s.get("composite_score") or 0) > (cur.get("composite_score") or 0):
                by_cid[cid] = s
        cards = list(by_cid.values())
        for c in cards:
            a = agg[c["catalyst_id"]]
            c["symbols"] = sorted(a["symbols"])
            c["related_assets"] = sorted(
                a["assets"].values(), key=lambda x: str(x.get("symbol") or "")
            )
            c["signal_count"] = a["count"]
    else:
        cards = signals

    cards, conflict_merged = converge_direction_conflicts(cards)

    sort = spec["sort"]
    reverse = spec["order_dir"] == "desc"

    def _key(c):
        v = c.get(sort)
        return (0, v) if v is not None else (1, "")

    cards.sort(key=_key, reverse=reverse)
    return cards, {"conflict_merged": conflict_merged, "guarded_signals": len(signals)}


# ============================================================
# 健康指标
# ============================================================

@catalyst_bp.route("/health")
def get_health():
    """催化剂管道健康指标。

    包含：总 catalyst 数、分类覆盖率、共振覆盖率、分级分布、
    信号总数/按 tier+status 分布、G3/G4/G5 覆盖率、技术面分布、
    持续性分布、二阶受益统计、快慢通道最近运行时间。
    """
    try:
        with db.get_conn() as conn:
            # 1. 基础统计
            total_catalysts = conn.execute(
                "SELECT COUNT(*) AS cnt FROM biz.asset_catalyst"
            ).fetchone()["cnt"]

            unclassified = conn.execute(
                "SELECT COUNT(*) AS cnt FROM biz.asset_catalyst WHERE rule_event_type IS NULL"
            ).fetchone()["cnt"]

            classify_coverage = round(
                (total_catalysts - unclassified) / total_catalysts * 100, 2
            ) if total_catalysts else 0

            # 2. G1 分级分布
            grade_rows = conn.execute("""
                SELECT catalyst_kind AS kind, COUNT(*) AS cnt
                FROM biz.catalyst_grade
                GROUP BY catalyst_kind
                ORDER BY cnt DESC
            """).fetchall()
            grade_distribution = {r["kind"]: r["cnt"] for r in grade_rows}

            ungraded = conn.execute("""
                SELECT COUNT(*) AS cnt FROM biz.asset_catalyst ac
                LEFT JOIN biz.catalyst_grade cg ON cg.catalyst_id = ac.catalyst_id
                WHERE cg.catalyst_id IS NULL
            """).fetchone()["cnt"]

            # 3. 共振覆盖率
            res_rows = conn.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN resonance_state IS NOT NULL THEN 1 ELSE 0 END) AS has_res
                FROM biz.catalyst_resonance
            """).fetchone()
            resonance_coverage = round(
                (res_rows["has_res"] or 0) / (res_rows["total"] or 1) * 100, 2
            )

            # 4. 信号总数 + tier/status 分布
            total_signals = conn.execute(
                "SELECT COUNT(*) AS cnt FROM biz.catalyst_signal"
            ).fetchone()["cnt"]

            signals_by_tier = conn.execute("""
                SELECT tier, status, COUNT(*) AS cnt
                FROM biz.catalyst_signal
                GROUP BY tier, status
                ORDER BY tier, status
            """).fetchall()

            open_signals = conn.execute(
                "SELECT COUNT(*) AS cnt FROM biz.catalyst_signal WHERE status = 'open'"
            ).fetchone()["cnt"]

            # 5. G3/G4/G5 覆盖率（针对 open 信号）
            g3_coverage_row = conn.execute("""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN persistence IS NOT NULL THEN 1 ELSE 0 END) AS has_g3
                FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            g3_coverage = round(
                g3_coverage_row["has_g3"] / g3_coverage_row["total"] * 100, 2
            ) if g3_coverage_row["total"] else 0

            g4_coverage_row = conn.execute("""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN fundamental_pass IS NOT NULL THEN 1 ELSE 0 END) AS has_g4
                FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            g4_coverage = round(
                g4_coverage_row["has_g4"] / g4_coverage_row["total"] * 100, 2
            ) if g4_coverage_row["total"] else 0

            g5_coverage_row = conn.execute("""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN technical_state IS NOT NULL THEN 1 ELSE 0 END) AS has_g5
                FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            g5_coverage = round(
                g5_coverage_row["has_g5"] / g5_coverage_row["total"] * 100, 2
            ) if g5_coverage_row["total"] else 0

            # 6. 技术面分布（open）
            tech_rows = conn.execute("""
                SELECT technical_state, COUNT(*) AS cnt
                FROM biz.catalyst_signal
                WHERE status = 'open' AND technical_state IS NOT NULL
                GROUP BY technical_state
                ORDER BY cnt DESC
            """).fetchall()
            technical_distribution = {r["technical_state"]: r["cnt"] for r in tech_rows}

            # 7. 持续性分布（open）
            pers_rows = conn.execute("""
                SELECT persistence, COUNT(*) AS cnt
                FROM biz.catalyst_signal
                WHERE status = 'open' AND persistence IS NOT NULL
                GROUP BY persistence
                ORDER BY cnt DESC
            """).fetchall()
            persistence_distribution = {r["persistence"]: r["cnt"] for r in pers_rows}

            # 8. 过期漏检（d3：观察池同样由巡检过期，漏检口径含 watch）
            expired_but_open = conn.execute("""
                SELECT COUNT(*) AS cnt FROM biz.catalyst_signal
                WHERE status IN ('open','watch') AND expires_at < NOW()
            """).fetchone()["cnt"]

            # 9. 二阶受益统计
            second_order_total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM biz.catalyst_second_order"
            ).fetchone()["cnt"]

            second_order_by_level_rows = conn.execute("""
                SELECT order_level, COUNT(*) AS cnt
                FROM biz.catalyst_second_order
                GROUP BY order_level
                ORDER BY order_level
            """).fetchall()
            second_order_by_level = {
                str(r["order_level"]): r["cnt"] for r in second_order_by_level_rows
            }

            second_order_top_sectors = conn.execute("""
                SELECT sector_name AS sector, COUNT(*) AS cnt
                FROM biz.catalyst_second_order
                WHERE sector_name IS NOT NULL
                GROUP BY sector_name
                ORDER BY cnt DESC
                LIMIT 10
            """).fetchall()
            second_order_top_sectors_list = [
                {r["sector"]: r["cnt"]} for r in second_order_top_sectors
            ]

            # 10. 直连 vs 二阶信号数
            direct_signals = conn.execute("""
                SELECT COUNT(DISTINCT s.signal_id) AS cnt
                FROM biz.catalyst_signal s
                WHERE NOT EXISTS (
                    SELECT 1 FROM biz.catalyst_second_order so
                    WHERE so.catalyst_id = s.catalyst_id
                      AND so.asset_id = s.asset_id
                )
            """).fetchone()["cnt"]

            second_order_signals = conn.execute("""
                SELECT COUNT(DISTINCT s.signal_id) AS cnt
                FROM biz.catalyst_signal s
                JOIN biz.catalyst_second_order so
                  ON so.catalyst_id = s.catalyst_id
                 AND so.asset_id = s.asset_id
            """).fetchone()["cnt"]

            # 11. 慢通道最近运行（从最新信号 created_at 近似）
            slow_latest = conn.execute("""
                SELECT MAX(updated_at) AS ts FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()["ts"]
            slow_latest_run = slow_latest.isoformat() if slow_latest else None

            fast_latest = conn.execute("""
                SELECT MAX(ac.created_at) AS ts
                FROM biz.asset_catalyst ac
                WHERE ac.source_code LIKE 'kol_catalyst_%'
            """).fetchone()["ts"]
            fast_latest_run = fast_latest.isoformat() if fast_latest else None

        return jsonify({
            "ok": True,
            "data": {
                "total_catalysts": total_catalysts,
                "unclassified_rule": unclassified,
                "classify_coverage": classify_coverage,
                "ungraded": ungraded,
                "grade_distribution": grade_distribution,
                "resonance_coverage": resonance_coverage,
                "total_signals": total_signals,
                "signals_by_tier": [dict(r) for r in signals_by_tier],
                "open_signals": open_signals,
                "g3_coverage": g3_coverage,
                "g4_coverage": g4_coverage,
                "g5_coverage": g5_coverage,
                "technical_distribution": technical_distribution,
                "persistence_distribution": persistence_distribution,
                "expired_but_open": expired_but_open,
                "fast_latest_run": fast_latest_run,
                "slow_latest_run": slow_latest_run,
                "second_order_total": second_order_total,
                "second_order_by_level": second_order_by_level,
                "second_order_top_sectors": second_order_top_sectors_list,
                "direct_signals": direct_signals,
                "second_order_signals": second_order_signals,
            }
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# 信号列表
# ============================================================

@catalyst_bp.route("/signals")
def list_signals():
    """催化剂决策信号列表。

    Query params:
        tier:     A/B/C，可逗号分隔多选，默认全部
        status:   open/watch/expired/invalid/done，默认 open
                  （open=可动作，价格未充分定价；watch=观察池，价格已定价或待确认）
        kind:     structural/event/sentiment/noise，可逗号分隔
        technical_state: up/range/down，可逗号分隔
        order:    2（仅二阶）/ direct（仅直连），默认全部
        hours:    信号创建时间窗口（小时），默认 168（7天），0 = 不限
        event_hours: 事件发布时间窗口（小时），默认 0（不限）
        sentiment: bullish/bearish/neutral（AI 情绪），可逗号分隔
        q:        搜索币种 / 资产名 / 事件标题 / AI 摘要
        group_by_event: 1/true 时按 catalyst_id 收敛为事件卡（同事件多资产只出 1 条，
                      附 symbols 影响币种列表与 signal_count）；默认 0 保持信号对口径
        limit:    每页条数，默认 20，最大 200
        offset:   分页偏移，默认 0
        sort:     排序字段：composite_score/created_at/expires_at/base_strength/rr_ratio，默认 composite_score
        order_dir: asc/desc，默认 desc
    """
    try:
        spec = _build_signal_query(request.args)
        sort = spec["sort"]
        order_dir = spec["order_dir"]
        group_by_event = spec["group_by_event"]
        limit = spec["limit"]
        offset = spec["offset"]

        with db.get_conn() as conn:
            cards, meta = _guarded_signal_pool(conn, spec)
            total = len(cards)
            signals = cards[offset:offset + limit]

        return jsonify({
            "ok": True,
            "data": signals,
            "total": total,
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "order_dir": order_dir,
            "group_by_event": group_by_event,
            "pre2_only": spec["pre2_only"],
            "direction_conflicts_merged": meta["conflict_merged"],
            "guarded_signals": meta["guarded_signals"],
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# 信号详情
# ============================================================

@catalyst_bp.route("/signals/<int:signal_id>")
def get_signal_detail(signal_id):
    """催化剂决策信号详情。

    返回信号完整信息 + 关联 catalyst 内容 + 资产基础信息。
    """
    try:
        with db.get_conn() as conn:
            row = conn.execute("""
                SELECT
                    s.*,
                    a.canonical_symbol AS symbol,
                    a.canonical_name AS asset_name,
                    ac.title AS catalyst_title,
                    ac.title_cn AS catalyst_title_cn,
                    ac.body_text AS content_body,
                    ac.source_code AS source,
                    ac.source_url,
                    ac.published_at,
                    ac.ai_event_type,
                    ac.ai_summary,
                    ac.ai_sentiment,
                    ac.ai_keywords,
                    -- 二阶层级
                    so.order_level,
                    so.sector_name AS second_order_sector,
                    so.derived_from AS second_order_source,
                    so.confidence AS second_order_confidence
                FROM biz.catalyst_signal s
                JOIN core.asset a ON a.asset_id = s.asset_id
                JOIN biz.asset_catalyst ac ON ac.catalyst_id = s.catalyst_id
                LEFT JOIN biz.catalyst_second_order so
                       ON so.catalyst_id = s.catalyst_id
                      AND so.asset_id = s.asset_id
                WHERE s.signal_id = %s
            """, (signal_id,)).fetchone()

        if not row:
            return jsonify({"ok": False, "error": "信号不存在"}), 404

        signal = guard_signal(_row_to_signal(dict(row)))
        if not is_displayable_title(str(signal.get("catalyst_title") or signal.get("catalyst_title_cn") or "")):
            return jsonify({"ok": False, "error": "事件标题不可用"}), 404

        return jsonify({"ok": True, "data": signal})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# 统计概览
# ============================================================

# P1-3：首页与决策台同屏 24h 新增曾出现 1432 / 1429 分钟级漂移。
# 两个统计端点共享 60s 快照，保证同屏口径一致并给出快照时刻。
_NEW_24H_LOCK = threading.Lock()
_NEW_24H_SNAPSHOT = {"ts": 0.0, "value": None, "at": None}


def _new_24h_count(conn):
    now = time.monotonic()
    with _NEW_24H_LOCK:
        if now - _NEW_24H_SNAPSHOT["ts"] < 60 and _NEW_24H_SNAPSHOT["value"] is not None:
            return _NEW_24H_SNAPSHOT["value"], _NEW_24H_SNAPSHOT["at"]
    val = conn.execute("""
        SELECT COUNT(*) AS cnt FROM biz.catalyst_signal
        WHERE created_at >= NOW() - INTERVAL '24 hours'
    """).fetchone()["cnt"]
    at = datetime.now(timezone.utc).isoformat()
    with _NEW_24H_LOCK:
        _NEW_24H_SNAPSHOT.update({"ts": time.monotonic(), "value": val, "at": at})
    return val, at


@catalyst_bp.route("/stats")
def get_stats():
    """催化剂信号统计概览（用于首屏卡片）。"""
    try:
        with db.get_conn() as conn:
            # 24h 新增信号（与决策台共享 60s 快照）
            new_24h, new_24h_at = _new_24h_count(conn)

            # open 信号按 tier 分布（与决策台列表同一守卫池）
            open_cards, _ = _guarded_signal_pool(
                conn, _build_signal_query({"status": "open", "hours": "0"})
            )
            tier_count = {}
            today_a = 0
            for c in open_cards:
                tk = str(c.get("tier") or "未分级")
                tier_count[tk] = tier_count.get(tk, 0) + 1
                if tk == "A" and str(c.get("created_at") or "").startswith(
                    datetime.now(timezone.utc).strftime("%Y-%m-%d")
                ):
                    today_a += 1
            tier_dist = [{"tier": k, "cnt": v} for k, v in sorted(tier_count.items())]

            # 各 kind 信号数（open）
            kind_dist = conn.execute("""
                SELECT kind, COUNT(*) AS cnt
                FROM biz.catalyst_signal
                WHERE status = 'open'
                GROUP BY kind
                ORDER BY cnt DESC
            """).fetchall()

            # 平均综合分
            avg_score_row = conn.execute("""
                SELECT AVG(composite_score) AS avg_score
                FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            avg_score = round(float(avg_score_row["avg_score"]), 1) if avg_score_row["avg_score"] else 0

            # 催化剂源数
            source_count = conn.execute("""
                SELECT COUNT(DISTINCT source_code) AS cnt
                FROM biz.asset_catalyst
                WHERE created_at >= NOW() - INTERVAL '7 days'
            """).fetchone()["cnt"]

            # G5 覆盖率（open 信号中 technical_state 非空的比例）
            g5_cov_row = conn.execute("""
                SELECT
                    COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE technical_state IS NOT NULL) AS has_g5
                FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            g5_coverage_pct = round(
                float(g5_cov_row["has_g5"]) / float(g5_cov_row["total"]) * 100, 1
            ) if g5_cov_row["total"] else 0

            # open 信号总数
            total_open = conn.execute("""
                SELECT COUNT(*) AS cnt FROM biz.catalyst_signal WHERE status = 'open'
            """).fetchone()["cnt"]

        return jsonify({
            "ok": True,
            "stats": {
                "new_24h": new_24h,
                "new_24h_snapshot_at": new_24h_at,
                "new_24h_tier_A": today_a,
                "total_open": total_open,
                "avg_score": avg_score,
                "tier_distribution": {r["tier"]: r["cnt"] for r in tier_dist},
                "kind_distribution": {r["kind"]: r["cnt"] for r in kind_dist},
                "source_count": source_count,
                "g5_coverage_pct": g5_coverage_pct,
            }
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# 决策台首屏聚合（P0）
# ============================================================

@catalyst_bp.route("/overview")
def get_overview():
    """催化剂决策台首屏：分级收敛计数 + 数据新鲜度 + 术语人话词典。

    口径：biz.catalyst_signal 一行 = 一个（事件 × 资产）信号对；
    与 /api/catalyst/signals 的默认总数严格同源，不做额外去重。
    P2 刀 1：60s 进程内缓存，?refresh=1 旁路；缓存命中时首屏概况同源复用。
    """
    try:
        if _parse_bool(request.args.get("refresh")) is not True:
            cached = get_cached_overview()
            if cached is not None:
                return jsonify(cached)
        with db.get_conn() as conn:
            # CCKLINE-P1R-B4：与 /api/catalyst/signals 共用同一守卫池，页签计数与实际加载严格同源
            open_cards, _ = _guarded_signal_pool(
                conn, _build_signal_query({"status": "open", "hours": "0"})
            )
            tier_open = {}
            for c in open_cards:
                k = str(c.get("tier") or "未分级")
                tier_open[k] = tier_open.get(k, 0) + 1

            status_rows = conn.execute("""
                SELECT status, COUNT(*) AS cnt FROM biz.catalyst_signal
                GROUP BY status
            """).fetchall()
            status_counts = {str(r["status"]): r["cnt"] for r in status_rows}

            new_24h, new_24h_at = _new_24h_count(conn)

            avg_row = conn.execute("""
                SELECT AVG(composite_score) AS v FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()
            avg_score = round(float(avg_row["v"]), 1) if avg_row["v"] is not None else None

            source_count = conn.execute("""
                SELECT COUNT(DISTINCT source_code) AS cnt FROM biz.asset_catalyst
                WHERE created_at >= NOW() - INTERVAL '7 days'
            """).fetchone()["cnt"]

            g5 = conn.execute("""
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE technical_state IS NOT NULL) AS has_g5
                FROM biz.catalyst_signal WHERE status = 'open'
            """).fetchone()
            g5_coverage_pct = round(100.0 * g5["has_g5"] / g5["total"], 1) if g5["total"] else 0.0

            slow = conn.execute("""
                SELECT MAX(updated_at) AS ts FROM biz.catalyst_signal
                WHERE status = 'open'
            """).fetchone()["ts"]
            fast = conn.execute("""
                SELECT MAX(created_at) AS ts FROM biz.asset_catalyst
                WHERE source_code LIKE 'kol_catalyst_%'
            """).fetchone()["ts"]
            # 与 /signals?group_by_event=1 使用完全一致的守卫池参数，计数零漂移
            action_cards, _ = _guarded_signal_pool(
                conn, _build_signal_query({
                    "status": "open", "tier": "A,B", "hours": "0", "group_by_event": "1",
                })
            )
            watch_cards, _ = _guarded_signal_pool(
                conn, _build_signal_query({
                    "status": "open", "tier": "C", "hours": "0", "group_by_event": "1",
                })
            )
            ev = {
                "total_events": len({c["catalyst_id"] for c in open_cards}),
                "actionable_events": len(action_cards),
                "watch_events": len(watch_cards),
            }

        total_open = sum(tier_open.values())
        payload = {
            "ok": True,
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "overview": {
                "tier_open": tier_open,
                "status_counts": status_counts,
                "total_open": total_open,
                "actionable_open": tier_open.get("A", 0) + tier_open.get("B", 0),
                "watch_open": tier_open.get("C", 0),
                "total_open_events": ev["total_events"],
                "actionable_events": ev["actionable_events"],
                "watch_events": ev["watch_events"],
                "new_24h": new_24h,
                "new_24h_snapshot_at": new_24h_at,
                "avg_score": avg_score,
                "source_count_7d": source_count,
                "g5_coverage_pct": g5_coverage_pct,
                "fast_latest_run": fast.isoformat() if fast else None,
                "slow_latest_run": slow.isoformat() if slow else None,
                "note": "统计口径：一条记录 = 一个（事件 × 资产）信号对",
                "note_events": "事件收敛视图：同一事件多资产合并为一张卡，按 catalyst_id 去重",
            },
            "dict_cn": USER_DICT_CN,
        }
        _OVERVIEW_CACHE["ts"] = time.time()
        _OVERVIEW_CACHE["payload"] = payload
        return jsonify(payload)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# P2：实测后验表现 + 选题清单导出
# ============================================================

@catalyst_bp.route("/performance")
def get_performance():
    """催化剂历史实测表现（72h/24h 命中率、超额收益、分事件类型基准与覆盖边界）。"""
    try:
        with db.get_conn() as conn:
            perf = _performance_summary(conn)
        return jsonify({"ok": True, "performance": perf})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@catalyst_bp.route("/exante")
def get_exante_signals():
    """事前异动前兆通道：从全量 open 池筛选 pre2 命中项（独立于 A/B/C 分池）。

    严格不引用 resonance_score 等事件后特征；命中计数与 analyze_catalyst_exante.py 同源。
    """
    try:
        # 忽略 tier 参数，保证从全量 open 池筛选，不被 A/B 或 C 截断
        args = {k: v for k, v in request.args.items() if k.lower() != "tier"}
        args.setdefault("status", "open")
        args.setdefault("hours", "0")
        args["pre2"] = "1"
        spec = _build_signal_query(args)
        limit = min(int(args.get("limit", 30)), 200)
        offset = max(int(args.get("offset", 0)), 0)
        where_sql = spec["where_sql"]
        join_sql = spec["join_sql"]
        params = spec["params"]

        with db.get_conn() as conn:
            spec["sort"] = "created_at"
            spec["order_dir"] = "desc"
            cards, _ = _guarded_signal_pool(conn, spec)
            total = len(cards)
            signals = cards[offset:offset + limit]
            leak = sum(1 for r in signals if r.get("exante_leak_alert") is True)

        return jsonify({
            "ok": True,
            "count": total,
            "total": total,
            "limit": limit,
            "offset": offset,
            "data": signals,
            "rule": "vol20 >= 8 且 vratio >= 3（事件前 20 日波动率 + 前一日量比，严格早于信号生成时间）",
            "warning": EXANTE_WARNING.replace("XX", str(total)),
            "uses_resonance": False,
            "time_check": {"checked": len(signals), "leak_alerts": leak},
            "note": EXANTE_RULE_NOTE,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@catalyst_bp.route("/exante/monitor")
def get_exante_monitor():
    """事前前兆分层指标 + 方向命中率 + 稀疏警告 + 时序防泄漏校验埋点。"""
    try:
        resonance_excluded = "resonance" not in (EXANTE_JOIN_SQL + " exante_vol20 >= %s AND exante_vratio >= %s").lower()
        with db.get_conn() as conn:
            # 与 analyze_catalyst_exante.py 同口径：TEMP 表日线窗口，只读生产表
            conn.execute("""
                CREATE TEMP TABLE tmp_exante_md ON COMMIT DROP AS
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
            conn.execute("CREATE INDEX ON tmp_exante_md(asset_id, market_date DESC)")

            layer_rows = conn.execute("""
                WITH base AS (
                    SELECT CASE WHEN o.base_time < '2026-11-01' THEN 'IS' ELSE 'OOS' END AS p,
                           o.excess_72h, o.hit_72h,
                           CASE WHEN md.vol20 >= 8 AND md.vratio >= 3 THEN 2
                                WHEN md.vol20 >= 8 OR md.vratio >= 3 THEN 1 ELSE 0 END AS pre2
                    FROM biz.catalyst_outcome o
                    JOIN biz.catalyst_grade g ON g.catalyst_id = o.catalyst_id
                    JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
                    LEFT JOIN LATERAL (
                        SELECT *, volume_24h / NULLIF(avgvol20, 0) AS vratio
                        FROM tmp_exante_md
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
            """).fetchall()

            layers = []
            for r in layer_rows:
                n = int(r["n"])
                layers.append({
                    "period": r["p"], "pre2": r["pre2"], "n": n,
                    "abs72": _f(r["abs72"]), "big13": _f(r["big13"], 1),
                    "big19": _f(r["big19"], 1), "hit72": _f(r["hit72"], 4),
                    "sparse_warning": (
                        "统计结果不稳定，不可直接交易（样本不足 %d）" % EXANTE_SPARSE_WARN_N
                        if n < EXANTE_SPARSE_WARN_N else None
                    ),
                })

            # 全量 open 信号时序校验埋点：逐条确认特征日 < created_at，并盯住事后字段
            tc = conn.execute(f"""
                SELECT COUNT(*) AS checked,
                       COUNT(*) FILTER (WHERE ex.exante_feature_date IS NOT NULL
                                         AND ex.exante_feature_date >= s.created_at::date) AS leak_alerts,
                       COUNT(*) FILTER (WHERE ex.exante_feature_date IS NULL) AS no_md,
                       COUNT(*) FILTER (WHERE ex.exante_vol20 >= 8 AND ex.exante_vratio >= 3) AS pre2_hits,
                       MIN(ex.exante_feature_date) AS earliest_feature_date,
                       MAX(ex.exante_feature_date) AS latest_feature_date
                FROM biz.catalyst_signal s
                {EXANTE_JOIN_SQL}
                WHERE s.status = 'open'
            """).fetchone()

        return jsonify({
            "ok": True,
            "layers": layers,
            "pre2_hit": {
                "open_hits": tc["pre2_hits"],
                "hist_n": sum(r["n"] for r in layer_rows if r["pre2"] == 2),
                "sparse_warning": (
                    "统计结果不稳定，不可直接交易（样本不足 %d）" % EXANTE_SPARSE_WARN_N
                    if sum(r["n"] for r in layer_rows if r["pre2"] == 2) < EXANTE_SPARSE_WARN_N else None
                ),
            },
            "time_check": {
                "checked": tc["checked"],
                "leak_alerts": tc["leak_alerts"],
                "no_market_daily": tc["no_md"],
                "earliest_feature_date": tc["earliest_feature_date"].isoformat() if tc["earliest_feature_date"] else None,
                "latest_feature_date": tc["latest_feature_date"].isoformat() if tc["latest_feature_date"] else None,
                "uses_resonance": False,
                "resonance_excluded": resonance_excluded,
                "blocked_fields": ["s.resonance_score", "s.resonance_state", "biz.catalyst_resonance.*"],
                "alert_text": (
                    "未来信息泄露告警：%d 条信号的特征日期不早于 created_at" % tc["leak_alerts"]
                    if tc["leak_alerts"] else "时序校验通过：全部特征严格早于信号生成时间"
                ),
            },
            "note": EXANTE_RULE_NOTE + " pre2 分层 big13/big19 与方向命中率分 IS(9-10月)/OOS(11-12月) 统计。",
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@catalyst_bp.route("/export")
def export_signals():
    """按决策台当前筛选条件导出选题清单（Markdown / CSV）。

    与 /api/catalyst/signals 共用 _build_signal_query，口径严格一致。
    format: md（默认）/ csv；limit 默认 50，最大 200。
    """
    try:
        fmt = request.args.get("format", "md").strip().lower()
        if fmt not in ("md", "csv"):
            return jsonify({"ok": False, "error": "format must be md or csv"}), 400
        spec = _build_signal_query(request.args)
        spec["limit"] = min(spec["limit"], 200)
        where_sql = spec["where_sql"]
        join_sql = spec["join_sql"]
        params = spec["params"]
        sort = spec["sort"]
        order_dir = spec["order_dir"]
        group_by_event = spec["group_by_event"]

        with db.get_conn() as conn:
            cards, _ = _guarded_signal_pool(conn, spec)
            signals = cards[spec["offset"]:spec["offset"] + spec["limit"]]
            perf = _performance_summary(conn)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        if fmt == "md":
            body = _signals_to_markdown(signals, perf)
            mime = "text/markdown; charset=utf-8"
            fname = f"catalyst_shortlist_{stamp}.md"
        else:
            body = _signals_to_csv(signals)
            mime = "text/csv; charset=utf-8"
            fname = f"catalyst_shortlist_{stamp}.csv"
        return Response(
            body,
            mimetype=mime,
            headers={"Content-Disposition": f"attachment; filename=\"{fname}\"; filename*=UTF-8''{fname}"},
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
