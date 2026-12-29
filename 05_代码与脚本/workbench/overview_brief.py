"""首屏一句话概况与数字标注单一真相（CCKLINE-P2-20261229 刀 1 / C1 / B3）。

前提 1 实测纠正（2026-12-29）：
    早报一句话结论的数据出口**已存在**：`biz.daily_brief_snapshot.payload->'M0_tldr'`
    （每日 00:35 UTC 落库，含 summary / bias / action / btc_price / fear_greed 等），
    另有 `biz.market_overview_snapshot` 与 `biz.fear_greed_daily`。
    因此无需新建重型聚合重算，只需轻量 HTTP 读取接口复用该快照 + 少量实时补充。

设计约束：
- 单 DB 连接、只查轻量快照表与 canonical 视图，实测目标 < 1s（首屏 5s 硬约束）。
- 所有对外数字经 `metric_badge()` 构造，统一携带 source / as_of / coverage / caliber / stale。
- 缺测值一律 None（前端渲染「无数据」），不写 0；超过 48h 的子源自动 stale=True 降级。
- 同一指标全站单源：一句话结论取 daily_brief_snapshot.M0_tldr；72h 解锁取
  biz.v_unlock_event_canonical（与解锁追踪、事件日历同源）；催化剂精确计数在
  /api/catalyst/overview 缓存命中时直接复用，否则留空并显式标注「待决策台加载」。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

STALE_HOURS = 48
_POOL = None


def _get_pool():
    """常驻小连接池：避免每次首屏请求与远程 PG 重新 TLS 握手（实测本机单次建连 3~4s）。"""
    global _POOL
    if _POOL is None:
        import psycopg_pool
        from psycopg.rows import dict_row

        url = os.environ.get("DATABASE_URL", "").strip()
        if not url:
            from crypto_research.config import get_settings
            url = get_settings(require_database=True).database_url
        _POOL = psycopg_pool.ConnectionPool(
            url, min_size=1, max_size=3, open=True, timeout=10, max_idle=300,
            check=psycopg_pool.ConnectionPool.check_connection,
            kwargs={"connect_timeout": 10, "row_factory": dict_row},
        )
    return _POOL


def build_overview_brief_from_pool(overview_cache: dict | None = None) -> dict:
    """连接池版本，供 /api/overview-brief 使用。"""
    with _get_pool().connection() as conn:
        return build_overview_brief(conn, overview_cache=overview_cache)

SOURCE_BRIEF = "biz.daily_brief_snapshot.payload.M0_tldr"
SOURCE_UNLOCK = "biz.v_unlock_event_canonical"
SOURCE_CATALYST = "biz.catalyst_signal + core.asset (crypto_native 闸门)"
SOURCE_OVERVIEW = "/api/catalyst/overview (guarded)"


def _iso(v: Any) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(v)


def _to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return round(float(v), 4)
    except (TypeError, ValueError):
        return None


def _stale(as_of: Any, now: datetime | None = None) -> bool:
    """缺测或超过 48h 的子源视为陈旧，自动降级标注。"""
    if as_of is None:
        return True
    now = now or datetime.now(timezone.utc)
    text = str(as_of)
    try:
        if isinstance(as_of, datetime):
            dt = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        elif len(text) == 10 and text[4] == "-":
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
        elif text.isdigit():
            dt = datetime.fromtimestamp(float(text), tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt) > timedelta(hours=STALE_HOURS)
    except (ValueError, TypeError, OverflowError):
        return True


def metric_badge(
    value: Any,
    *,
    source: str,
    as_of: Any = None,
    coverage: str | None = None,
    caliber: str | None = None,
    unit: str | None = None,
    now: datetime | None = None,
) -> dict:
    """所有对外数字的统一样式契约（B3 组件化后端）。

    value is None ⇒ 缺测，前端必须留空或写「无数据」，绝不显示 0。
    """
    v = _to_float(value)
    as_of_iso = _iso(as_of)
    return {
        "value": v,
        "unit": unit,
        "source": source,
        "as_of": as_of_iso,
        "coverage": coverage,
        "caliber": caliber,
        "stale": _stale(as_of_iso, now),
    }


def build_overview_brief(conn, overview_cache: dict | None = None) -> dict:
    """生成访客首屏一句话概况；conn 为打开中的 psycopg 连接。"""
    now = datetime.now(timezone.utc)

    # 1) 早报一句话结论（单一真相：daily_brief_snapshot.M0_tldr）
    row = conn.execute("""
        SELECT brief_date, app_commit, created_at, payload->'M0_tldr' AS tldr
        FROM biz.daily_brief_snapshot
        ORDER BY brief_date DESC LIMIT 1
    """).fetchone()
    tldr = (row["tldr"] if row else None) or {}
    brief_date = _iso(row["brief_date"]) if row else None
    brief_at = _iso(row["created_at"]) if row else None
    summary = str(tldr.get("summary") or "").strip() or None
    if summary in ("null", "None", "undefined"):
        summary = None

    # 恐贪时点优先取专用表，避免快照未标明滞后
    fg_row = conn.execute("""
        SELECT value, value_classification, metric_date, source_code, fetched_at
        FROM biz.fear_greed_daily ORDER BY metric_date DESC LIMIT 1
    """).fetchone()
    fg_value = _to_float(fg_row["value"]) if fg_row else _to_float(tldr.get("fear_greed"))
    fg_as_of = _iso(fg_row["metric_date"]) if fg_row else tldr.get("fear_greed_as_of")
    fg_source = (
        f"biz.fear_greed_daily ({fg_row['source_code']})" if fg_row and fg_row["source_code"]
        else SOURCE_BRIEF + ".fear_greed"
    )

    metrics = [
        metric_badge(
            tldr.get("btc_price"), source=SOURCE_BRIEF + ".btc_price",
            as_of=brief_at or tldr.get("data_as_of"), unit="USD",
            coverage="BTC 主资产", caliber="早报快照收盘/抓取价", now=now,
        ),
        metric_badge(
            tldr.get("btc_change_24h_pct") if tldr.get("btc_change_24h_pct") is not None else tldr.get("btc_change_24h"),
            source=SOURCE_BRIEF + ".btc_change_24h_pct", as_of=brief_at or tldr.get("data_as_of"),
            unit="%", coverage="BTC 主资产", caliber="24h 涨跌幅（单口径）", now=now,
        ),
        metric_badge(
            fg_value, source=fg_source, as_of=fg_as_of,
            unit="指数", coverage="恐惧贪婪日度序列",
            caliber=fg_row["value_classification"] if fg_row else tldr.get("fear_greed_label"),
            now=now,
        ),
        metric_badge(
            tldr.get("total_market_cap"), source=SOURCE_BRIEF + ".total_market_cap",
            as_of=brief_at or tldr.get("data_as_of"), unit="USD",
            coverage="全市场", caliber="总市值", now=now,
        ),
    ]
    # 每个指标附人类可读标签
    labels = ["BTC 价格", "BTC 24h 涨跌", "恐惧贪婪指数", "总市值"]
    for m, lbl in zip(metrics, labels):
        m["label"] = lbl

    # 2) 72h 解锁摘要（与解锁追踪/事件日历同源：biz.v_unlock_event_canonical）
    unlock_rows = conn.execute("""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE unlock_value_usd IS NOT NULL) AS valued,
               COALESCE(SUM(unlock_value_usd), 0) AS total_usd,
               max(updated_at) AS as_of,
               min(unlock_date) AS first_date,
               max(unlock_date) AS last_date
        FROM biz.v_unlock_event_canonical
        WHERE unlock_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 3
    """).fetchone()
    unlock_total = int(unlock_rows["total"] or 0)
    unlock_valued = int(unlock_rows["valued"] or 0)
    unlock_usd = _to_float(unlock_rows["total_usd"]) if unlock_valued else None
    unlock_cov = f"{unlock_valued}/{unlock_total} 条含金额" if unlock_total else "0 条"
    unlock_badge = metric_badge(
        unlock_usd, source=SOURCE_UNLOCK, as_of=unlock_rows["as_of"],
        coverage=unlock_cov, caliber="未来 72h（含今日）解锁总额，canonical 单值口径",
        unit="USD", now=now,
    )
    unlock_badge["label"] = "未来 72h 解锁"
    unlock_badge["event_count"] = unlock_total
    unlock_badge["window"] = [_iso(unlock_rows["first_date"]), _iso(unlock_rows["last_date"])]

    # 3) 催化剂摘要（24h 新增原生加密信号；与 B4 闸门同源，精确 A/B 计数仅在决策台缓存命中时复用）
    from catalyst.asset_class import CRYPTO_NATIVE_FILTER_SQL
    cat_row = conn.execute(f"""
        SELECT count(*) AS total_24h, max(s.created_at) AS as_of
        FROM biz.catalyst_signal s JOIN core.asset a ON a.asset_id = s.asset_id
        WHERE s.created_at >= NOW() - INTERVAL '24 hours'
          AND s.created_at <= NOW()
          AND {CRYPTO_NATIVE_FILTER_SQL}
    """).fetchone()
    cat_badge = metric_badge(
        cat_row["total_24h"], source=SOURCE_CATALYST, as_of=cat_row["as_of"],
        coverage="近 24h 新增信号",
        caliber="SQL 类别闸门快速口径（未含 Python 方向/冲突守卫；决策台精确计数见 /api/catalyst/overview）",
        unit="条", now=now,
    )
    cat_badge["label"] = "24h 新增信号"

    # 4) 决策台精确计数：只在缓存命中时同源自带，避免首屏等 15s
    decision = None
    if isinstance(overview_cache, dict) and overview_cache.get("ok"):
        ov = overview_cache.get("overview") or {}
        decision = {
            "actionable_open": ov.get("actionable_open"),
            "total_open": ov.get("total_open"),
            "as_of": overview_cache.get("fetched_at"),
            "source": SOURCE_OVERVIEW,
            "caliber": "与 /api/catalyst/overview 同一守卫池计数",
        }

    # 5) 一句话结论的程序填数引用表（C4 AI 解读护栏的同源编号契约）
    refs = {
        "#R1": {"label": "BTC 价格", **metrics[0]},
        "#R2": {"label": "BTC 24h 涨跌", **metrics[1]},
        "#R3": {"label": "恐惧贪婪指数", **metrics[2]},
        "#R4": {"label": "总市值", **metrics[3]},
        "#R5": {"label": "未来 72h 解锁", **unlock_badge},
        "#R6": {"label": "24h 新增信号", **cat_badge},
    }
    for rid, r in refs.items():
        r["id"] = rid

    # P2 刀 4 / C4：程序填数 + AI 编号引用护栏（同一次读取，零新增查询）
    from ai_ref_guard import (
        DISCLAIMER, build_ref_table, make_program_template,
        render_ai_text, render_references_inline,
    )
    ref_table = build_ref_table(refs)
    program_template = make_program_template(ref_table)
    program_rendered = render_ai_text(program_template, ref_table)

    return {
        "ok": True,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "brief_date": brief_date,
        "brief_app_commit": row["app_commit"] if row else None,
        "headline": summary,
        "headline_source": SOURCE_BRIEF + ".summary",
        "headline_as_of": brief_at or tldr.get("data_as_of"),
        "tldr_bias": tldr.get("bias"),
        "tldr_action": tldr.get("action"),
        "metrics": metrics + [unlock_badge, cat_badge],
        "unlock_72h": unlock_badge,
        "catalyst_digest": cat_badge,
        "decision_counters": decision,
        "refs": refs,
        "ai_guard": {
            "ref_table": ref_table,
            "program_template": program_template,
            "program_rendered": program_rendered["text"],
            "program_rendered_refs": render_references_inline(program_template, ref_table),
            "ref_order": ["#R1", "#R2", "#R3", "#R5", "#R6"],
            "disclaimer": DISCLAIMER,
            "contract": "价格/金额/时间由程序填入；AI 只引用 [#R1] 编号，失效引用自动标注丢弃",
        },
        "stale_48h_hours": STALE_HOURS,
        "caliber_notes": [
            "一句话结论复用每日早报 biz.daily_brief_snapshot.M0_tldr，不实时重算。",
            "每个数字均带来源/更新时间/覆盖率/口径；缺测留空或显示「无数据」，不写 0；超过 48h 标为陈旧并降级。",
            "24h 新增信号为 SQL 类别闸门快速口径，与决策台 Python 守卫后收敛计数口径不同；决策台精确计数在缓存就绪时同源带入。",
            "72h 解锁与解锁追踪、事件日历均取自 biz.v_unlock_event_canonical。",
        ],
    }
