"""P0-3 信号入列前过滤闸门与可审计日志（工单 CCKLINE-P0-20261226）。

三道闸门：
  1. expired_event   —— 事件日期距今超过该信号类型有效期，不得作为新鲜信号入列；
  2. stablecoin_whale —— 稳定币转入交易所不等于「巨鲸抛压」，在链上源层排除；
  3. ai_verdict_conflict —— 信号方向与 AI 评语结论互斥时，以评语为准剔除或降档。

每道闸门的拦截都落库 `biz.signal_filter_log`，保存 stage/target/event_date/
days_old/expire_days/action/reason，供 /api/signal-filter-log 与审计报告核验。
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)

FILTER_TABLE = "biz.signal_filter_log"

# 稳定币符号兜底白名单：仅当 asset_type 字段缺失/非稳定币但符号明确为法币锚定币时生效。
# 主判据始终是 core.asset.asset_type = 'stablecoin'（实测 629 条，含 USD1/RLUSD/USDT/USDC），
# 符号白名单不覆盖 asset_type='meme' 的同名山寨币。
STABLECOIN_SYMBOLS_FROZEN = frozenset({
    "USDT", "USDC", "DAI", "USD1", "RLUSD", "FDUSD", "TUSD", "USDS",
    "PYUSD", "BUSD", "LUSD", "FRAX", "CRVUSD", "GHO", "USDD", "USDP",
    "USDY", "USDE", "SUSDS", "SUSDE", "USDB", "USDL", "USD0", "USDM",
})

# AI 方向词归一化
_AI_DIR_MAP = {
    "long": "long", "bullish": "long", "看多": "long", "多": "long",
    "short": "short", "bearish": "short", "看空": "short", "空": "short",
    "neutral": "neutral", "中性": "neutral", "观望": "neutral",
    "watch": "neutral",
}

# AI 评语里明确否定当前方向/入池的措辞（用于 should_highlight/should_risk 缺失时兜底）
_NEGATIVE_MARKERS = (
    "不入池", "暂不入池", "不构成", "已过时", "非真抛压", "不宜做空",
    "不宜做多", "方向不明", "不适合", "方向中性", "无方向性机会",
)


def _get_conn():
    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)
    return get_connection(settings.database_url)


def log_filter(
    stage: str,
    reason: str,
    *,
    action: str = "drop",
    signal_type: str | None = None,
    target: str | None = None,
    asset_id: Any = None,
    event_date: str | None = None,
    days_old: int | None = None,
    expire_days: int | None = None,
    detail: dict | None = None,
) -> None:
    """写一条过滤审计日志；DB 异常只记 logger，不阻断主信号流程。"""
    try:
        import json
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {FILTER_TABLE}
                        (stage, signal_type, target, asset_id, event_date,
                         days_old, expire_days, action, reason, detail)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        stage, signal_type, target, asset_id, event_date,
                        days_old, expire_days, action, reason,
                        json.dumps(detail or {}, ensure_ascii=False, default=str),
                    ),
                )
    except Exception as e:  # noqa: BLE001
        logger.warning("[signal_filter] 日志写入失败 stage=%s target=%s: %s",
                       stage, target, str(e)[:160])


def parse_event_date(value: Any) -> date | None:
    """解析 YYYY-MM-DD / datetime / date，失败返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def is_expired_event(
    event_date: Any,
    expire_days: int | None,
    *,
    today: date | None = None,
) -> tuple[bool, int | None]:
    """返回 (是否过期, days_old)。无事件日期或无有效期时不判过期（保守不误杀）。"""
    ed = parse_event_date(event_date)
    if ed is None or not expire_days or expire_days <= 0:
        return False, None
    days_old = ((today or date.today()) - ed).days
    return days_old > int(expire_days), days_old


def filter_expired_opportunities(
    opportunities: list[dict],
    horizon_info_fn,
    t: dict | None = None,
    *,
    today: date | None = None,
) -> list[dict]:
    """入列前闸门 1：带真实事件日期的信号，超期一律剔除并记日志。

    horizon_info_fn(stype, t) -> {'expire_days': int, ...}，
    由调用方注入 macro_market._signal_horizon_info，避免模块循环依赖。
    """
    kept: list[dict] = []
    for opp in opportunities:
        ev = opp.get("event_date") or opp.get("signal_date")
        # 无事件日期的信号（如大盘聚合卡）沿用既有生成日口径，不在此闸门拦截范围
        if not ev:
            kept.append(opp)
            continue
        stype = opp.get("signal_type") or ""
        expire_days = int(horizon_info_fn(stype, t or {}).get("expire_days") or 0)
        expired, days_old = is_expired_event(ev, expire_days, today=today)
        if expired:
            log_filter(
                "pre_entry_expired",
                f"事件日期 {str(ev)[:10]} 距今 {days_old} 天 > 有效期 {expire_days} 天",
                action="drop",
                signal_type=stype,
                target=str(opp.get("target") or ""),
                asset_id=opp.get("asset_id"),
                event_date=str(ev)[:10],
                days_old=days_old,
                expire_days=expire_days,
                detail={"trigger_logic": str(opp.get("trigger_logic") or "")[:300]},
            )
            continue
        # 保留真实事件日期供 _annotate_horizon 计算 days_old / decayed_score
        opp.setdefault("signal_date", str(ev)[:10])
        kept.append(opp)
    return kept


def ai_verdict_conflict(
    ai_result: dict | None,
    signal_direction: str,
    direction_key: str = "should_highlight",
) -> tuple[bool, str, str]:
    """闸门 3：判断 AI 评语结论是否与信号方向互斥。

    返回 (是否互斥, action['drop'|'downgrade'], reason)。
    - 无 AI 结果 / AI 报错 / 无有效方向字段：不互斥（只做减法，不因 AI 异常扩大拦截面）
    - AI 明确反向（long vs short）：drop（以评语为准）
    - AI 判 neutral 且不支持该方向入池（should_*=False 或评语含否定词）：drop
    - AI 同向但 should_*=False（谨慎但不反对）：downgrade 到 WATCH/MED，不剔
    """
    if not isinstance(ai_result, dict) or ai_result.get("error"):
        return False, "", ""
    raw_dir = ai_result.get("direction")
    ai_dir = _AI_DIR_MAP.get(str(raw_dir or "").strip().lower())
    if ai_dir not in ("long", "short", "neutral"):
        return False, "", ""
    sig_dir = (signal_direction or "").strip().lower()
    if sig_dir not in ("long", "short"):
        return False, "", ""

    if ai_dir != "neutral" and ai_dir != sig_dir:
        return True, "drop", f"AI 评语方向 {ai_dir} 与信号方向 {sig_dir} 互斥"

    summary = " ".join(str(ai_result.get(k) or "") for k in ("reason_summary", "reason_detail"))
    endorsed = ai_result.get(direction_key)
    has_negative = any(m in summary for m in _NEGATIVE_MARKERS)

    if ai_dir == "neutral" and (endorsed is False or has_negative):
        return True, "drop", "AI 评语方向 neutral 且明确不支持该方向入池"

    if endorsed is False and ai_dir == sig_dir:
        return True, "downgrade", f"AI 同向 {ai_dir} 但未背书（{direction_key}=False），降档观察"

    return False, "", ""


def get_filter_log_summary(limit: int = 50, days: int = 7) -> dict:
    """查询过滤日志条数 + 原因分布，供接口与验收使用。"""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT count(*) AS total,
                           count(*) FILTER (WHERE ts >= NOW() - make_interval(days => %s)) AS recent_total
                    FROM {FILTER_TABLE}
                    """,
                    (int(days),),
                )
                total, recent_total = cur.fetchone()
                cur.execute(
                    f"""
                    SELECT stage, action, reason, count(*) AS cnt, max(ts) AS last_ts
                    FROM {FILTER_TABLE}
                    WHERE ts >= NOW() - make_interval(days => %s)
                    GROUP BY stage, action, reason
                    ORDER BY cnt DESC, last_ts DESC
                    LIMIT 30
                    """,
                    (int(days),),
                )
                by_reason = [
                    {"stage": r[0], "action": r[1], "reason": r[2],
                     "count": int(r[3]), "last_ts": str(r[4])}
                    for r in cur.fetchall()
                ]
                cur.execute(
                    f"""
                    SELECT id, ts, stage, signal_type, target, event_date,
                           days_old, expire_days, action, reason
                    FROM {FILTER_TABLE}
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (max(1, min(int(limit), 200)),),
                )
                rows = [
                    {"id": r[0], "ts": str(r[1]), "stage": r[2],
                     "signal_type": r[3], "target": r[4], "event_date": r[5],
                     "days_old": r[6], "expire_days": r[7], "action": r[8],
                     "reason": r[9]}
                    for r in cur.fetchall()
                ]
        return {"ok": True, "total": int(total), "recent_total": int(recent_total),
                "days": int(days), "by_reason": by_reason, "rows": rows}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "total": 0, "recent_total": 0,
                "days": int(days), "by_reason": [], "rows": []}
