"""P2 刀 3 / C2：展示层快照（只存展示字段、90 天保留、过期明确失效）。

边界：
- 表 biz.display_snapshot 仅服务「复制此刻链接」的回看，不写任何业务/管道表，
  不被数据管道读取；payload 经白名单裁剪，仅保留卡片与数字展示字段。
- 保留上限二选一：90 天（写入时同步清理过期行，且 GET 时二次判过期）。
- 链接过期返回 expired=True + 410，前端必须展示失效提示，绝不静默回退显示当前数值。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

RETENTION_DAYS = 90
MAX_PAYLOAD_CHARS = 256 * 1024
ALLOWED_SCOPES = frozenset({"catalyst", "unlock", "onchain"})

# 仅允许落库的展示字段（其余一律剥离，保证不把原始响应/管道状态带入快照）
_DISPLAY_KEYS = frozenset({
    "label", "title", "title_cn", "value", "unit", "source", "as_of", "coverage", "caliber",
    "stale", "symbol", "symbols", "asset_name", "asset_class", "tier", "status", "ai_sentiment",
    "sentiment", "direction", "catalyst_id", "signal_id", "snap_date", "unlock_date",
    "unlock_value_usd", "unlock_ratio_mcap", "entry_price", "stop_loss", "take_profit",
    "published_at", "created_at", "fetched_at", "summary", "note", "notes", "caliber_note",
    "metrics", "cards", "items", "rows", "kpis", "highlights", "warnings", "count", "total",
    "id", "name", "canonical_symbol", "canonical_name", "direction_variants",
    "direction_conflict_note", "merged_card_count", "convergence_note", "convergence_key_kind",
    "headline", "bias", "action", "generated_at", "scope", "time", "text", "tag", "tags",
    "direction_label", "color", "usd", "pct", "change_24h", "price", "chain", "type",
})
_BLOCKED_KEYS = frozenset({
    "raw_response", "raw_json", "body_html", "body_text", "sql", "trace", "password",
    "token", "secret", "connection_string", "dsn", "payload_raw",
})


def _clean(v, depth=0):
    if depth > 8:
        return None
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s.lower() in ("[object object]", "null", "undefined", "none"):
            return None
        return s[:600]
    if isinstance(v, (list, tuple)):
        return [x for x in (_clean(i, depth + 1) for i in v[:200]) if x is not None]
    if isinstance(v, dict):
        out = {}
        for k, val in v.items():
            ks = str(k)
            if ks in _BLOCKED_KEYS or ks.lower().startswith("raw_"):
                continue
            if ks not in _DISPLAY_KEYS and depth > 0:
                continue
            if ks not in _DISPLAY_KEYS and depth == 0 and ks not in ("data", "kpi", "render"):
                continue
            c = _clean(val, depth + 1)
            if c is not None:
                out[ks] = c
        return out
    return str(v)[:200]


def sanitize_payload(payload) -> dict:
    """只保留展示字段，限制大小，确保 JSON 可序列化且不含对象原文。"""
    cleaned = _clean(payload)
    if not isinstance(cleaned, dict):
        cleaned = {"items": cleaned if isinstance(cleaned, list) else []}
    text = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_PAYLOAD_CHARS:
        # 超大时逐条裁剪数组，保证不把快照写成巨型对象
        for k in list(cleaned.keys()):
            if isinstance(cleaned[k], list) and len(cleaned[k]) > 30:
                cleaned[k] = cleaned[k][:30]
        text = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
        if len(text) > MAX_PAYLOAD_CHARS:
            raise ValueError(f"展示快照超限（>{MAX_PAYLOAD_CHARS // 1024}KB）")
    return cleaned


def create_snapshot(conn, scope: str, payload, source_urls=None, caliber_note=None, as_of=None) -> dict:
    if scope not in ALLOWED_SCOPES:
        raise ValueError(f"非法快照 scope: {scope}")
    clean = sanitize_payload(payload)
    urls = [str(u) for u in (source_urls or []) if isinstance(u, str) and u.startswith("/api/")][:20]
    row = conn.execute("""
        INSERT INTO biz.display_snapshot (scope, as_of, payload, source_urls, caliber_note)
        VALUES (%s, %s, %s::jsonb, %s, %s)
        RETURNING snap_id, scope, created_at, expires_at
    """, (scope, str(as_of)[:64] if as_of else None,
          json.dumps(clean, ensure_ascii=False), urls,
          str(caliber_note)[:500] if caliber_note else None)).fetchone()
    # 保留上限：90 天，写入时同步清理过期快照（展示层独立清理，不动数据管道）
    conn.execute("DELETE FROM biz.display_snapshot WHERE created_at < NOW() - %s * INTERVAL '1 day'",
                 (RETENTION_DAYS,))
    return {
        "snap_id": row["snap_id"],
        "scope": row["scope"],
        "created_at": row["created_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": row["expires_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "retention_days": RETENTION_DAYS,
    }


def get_snapshot(conn, snap_id: int, scope: str | None = None):
    """返回 (record, status)；status ∈ ok / expired / not_found。"""
    row = conn.execute("""
        SELECT snap_id, scope, created_at, expires_at, as_of, payload, source_urls, caliber_note,
               (created_at < NOW() - %s * INTERVAL '1 day' OR expires_at < NOW()) AS expired
        FROM biz.display_snapshot WHERE snap_id = %s
    """, (RETENTION_DAYS, snap_id)).fetchone()
    if row is None:
        return None, "not_found"
    if scope and row["scope"] != scope:
        return None, "scope_mismatch"
    if row["expired"]:
        return {
            "snap_id": row["snap_id"],
            "scope": row["scope"],
            "created_at": row["created_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": row["expires_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expired": True,
            "message": f"此快照链接已过期（展示快照仅保留 {RETENTION_DAYS} 天），不会显示当前数值，请查看实时页面。",
        }, "expired"
    return {
        "snap_id": row["snap_id"],
        "scope": row["scope"],
        "created_at": row["created_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": row["expires_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "as_of": row["as_of"],
        "payload": row["payload"],
        "source_urls": row["source_urls"],
        "caliber_note": row["caliber_note"],
        "expired": False,
        "retention_days": RETENTION_DAYS,
    }, "ok"
