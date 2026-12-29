"""刀 2 · CCKLINE-DEPTH-20261229 只读接口（MetricBadge 四要素元数据）。

单一聚合接口 /api/depth/overview，避免多请求超时阶梯倒挂（P2R2 附带项教训）。
数据来源全部是刀 1 落库的免费公开快照；不触发实时交易所请求、不触碰首屏接口。
"""
from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from catalyst.db import get_conn

depth_bp = Blueprint("depth", __name__)

_CACHE_TTL = 30.0
_CACHE: dict = {"ts": 0.0, "payload": None}
STALE_DEPTH_MIN = 15.0
STALE_HL_MIN = 60.0
STALE_FILLED_MIN = 30.0
WALL_BUCKET_USD = 25
HL_CLUSTER_USD = 100
FILLED_BUCKET_USD = 25
DISPLAY_BAND_PCT = 15.0  # 清算簇展示带（cross 组合等效价常远离现价，窗口外计数单独披露）


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _age_min(dt, now: datetime) -> float | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds() / 60.0


def _metric(value, unit, source, as_of, coverage, caliber, stale=False) -> dict:
    """与 P2.metricBadgeHtml 的四要素契约完全一致（source/as_of/coverage/caliber/stale）。"""
    return {"value": value, "unit": unit, "source": source, "as_of": _iso(as_of),
            "coverage": coverage, "caliber": caliber, "stale": bool(stale)}


def _load_wall(conn, snap_ts: datetime) -> tuple[list[dict], list[dict]]:
    rows = conn.execute(
        """SELECT exchange, market_type, side, price_bucket, usd, levels_raw
           FROM biz.depth_wall_bucket
           WHERE snapshot_ts=%s AND symbol='BTCUSDT'
           ORDER BY price_bucket""",
        (snap_ts,),
    ).fetchall()
    by_price: dict[float, dict] = defaultdict(lambda: {"price": 0.0, "bids": {}, "asks": {},
                                                       "bid_total": 0.0, "ask_total": 0.0})
    for r in rows:
        p = float(r["price_bucket"])
        slot = by_price[p]
        slot["price"] = p
        key = r["exchange"]
        if r["side"] == "bid":
            slot["bids"][key] = round(float(r["usd"]), 2)
            slot["bid_total"] = round(slot["bid_total"] + float(r["usd"]), 2)
        else:
            slot["asks"][key] = round(float(r["usd"]), 2)
            slot["ask_total"] = round(slot["ask_total"] + float(r["usd"]), 2)
    buckets = [by_price[p] for p in sorted(by_price)]
    src = conn.execute(
        """SELECT exchange, market_type, levels, best_bid, best_ask, spread_bps,
                  latency_ms, ok, error, fetched_at
           FROM biz.depth_source_snapshot
           WHERE snapshot_ts=%s AND symbol='BTCUSDT'
           ORDER BY exchange""",
        (snap_ts,),
    ).fetchall()
    # 每所桶数/挂单总量直接从上面 buckets 内存聚合，省掉 N 条跨地域 SQL 往返
    per_src: dict[tuple, dict] = defaultdict(lambda: {"n": 0, "usd": 0.0})
    for b in buckets:
        for side in ("bids", "asks"):
            for ex, usd in b[side].items():
                slot = per_src[(ex, "perp")]
                slot["n"] += 1
                slot["usd"] += float(usd)
    sources = []
    for r in src:
        agg = per_src.get((r["exchange"], r["market_type"]), {"n": 0, "usd": 0.0})
        sources.append({
            "exchange": r["exchange"], "market_type": r["market_type"],
            "levels": r["levels"], "best_bid": float(r["best_bid"]) if r["best_bid"] is not None else None,
            "best_ask": float(r["best_ask"]) if r["best_ask"] is not None else None,
            "spread_bps": float(r["spread_bps"]) if r["spread_bps"] is not None else None,
            "latency_ms": r["latency_ms"], "ok": bool(r["ok"]), "error": r["error"],
            "buckets": agg["n"], "usd_total": round(agg["usd"], 2),
        })
    return buckets, sources


def _load_hl_clusters(conn, snap_ts: datetime, mid_px: float) -> dict:
    rows = conn.execute(
        """SELECT address, szi, liquidation_px, position_value_usd, leverage_type,
                  leverage_value, account_value_usd, oi_usd
           FROM biz.hl_liquidation_position
           WHERE snapshot_ts=%s AND coin='BTC'""",
        (snap_ts,),
    ).fetchall()
    groups: dict[tuple, dict] = defaultdict(
        lambda: {"price": 0.0, "side": "", "notional_usd": 0.0, "count": 0, "addresses": []})
    oi_usd = 0.0
    total_notional = 0.0
    with_px = 0
    outside = 0
    lo, hi = mid_px * (1 - DISPLAY_BAND_PCT / 100), mid_px * (1 + DISPLAY_BAND_PCT / 100)
    for r in rows:
        if r["oi_usd"] is not None:
            oi_usd = float(r["oi_usd"])
        szi = float(r["szi"])
        px = r["liquidation_px"]
        if px is None:
            continue
        px = float(px)
        with_px += 1
        notional = abs(szi) * px
        total_notional += notional
        if not (lo <= px <= hi):
            outside += 1
            continue
        bucket = math.floor(px / HL_CLUSTER_USD) * HL_CLUSTER_USD
        # szi>0 多单仓位 → 价格下跌触发多单清算；szi<0 空单仓位 → 价格上涨触发空单清算
        side = "long_liq" if szi > 0 else "short_liq"
        slot = groups[(bucket, side)]
        slot["price"] = bucket
        slot["side"] = side
        slot["notional_usd"] = round(slot["notional_usd"] + notional, 2)
        slot["count"] += 1
        if len(slot["addresses"]) < 8:
            slot["addresses"].append(r["address"][:10] + "…")
    clusters = sorted(groups.values(), key=lambda x: (x["price"], x["side"]))
    return {
        "snapshot_ts": _iso(snap_ts),
        "clusters": clusters,
        "positions": len(rows),
        "with_liquidation_px": with_px,
        "outside_band": outside,
        "display_band_pct": DISPLAY_BAND_PCT,
        "oi_usd": round(oi_usd, 2),
        "coverage_pct": round(total_notional / oi_usd * 100, 2) if oi_usd > 0 else 0.0,
    }


def _load_okx_filled(conn, mid_px: float) -> dict:
    rows = conn.execute(
        """SELECT bk_px, pos_side, sz, usd, event_ms
           FROM biz.depth_liq_filled
           WHERE inst_family='BTC-USDT' AND to_timestamp(event_ms/1000.0) >= NOW() - INTERVAL '24 hours'"""
    ).fetchall()
    groups: dict[tuple, dict] = defaultdict(
        lambda: {"price": 0.0, "pos_side": "", "notional_usd": 0.0, "count": 0})
    lo, hi = mid_px * (1 - DISPLAY_BAND_PCT / 100), mid_px * (1 + DISPLAY_BAND_PCT / 100)
    outside = 0
    total_usd = 0.0
    for r in rows:
        px = float(r["bk_px"])
        usd = float(r["usd"] or 0)
        total_usd += usd
        if not (lo <= px <= hi):
            outside += 1
            continue
        bucket = math.floor(px / FILLED_BUCKET_USD) * FILLED_BUCKET_USD
        slot = groups[(bucket, r["pos_side"])]
        slot["price"] = bucket
        slot["pos_side"] = r["pos_side"]
        slot["notional_usd"] = round(slot["notional_usd"] + usd, 2)
        slot["count"] += 1
    latest_ms = max((r["event_ms"] for r in rows), default=None)
    as_of = (datetime.fromtimestamp(latest_ms / 1000.0, tz=timezone.utc)
             if latest_ms is not None else None)
    return {
        "clusters": sorted(groups.values(), key=lambda x: (x["price"], x["pos_side"])),
        "count_24h": len(rows),
        "notional_usd_24h": round(total_usd, 2),
        "outside_band": outside,
        "display_band_pct": DISPLAY_BAND_PCT,
        "as_of": _iso(as_of),
    }


def _load_klines(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT open_time, open_px, high_px, low_px, close_px
           FROM biz.asset_klines
           WHERE symbol='BTCUSDT' AND interval='1h'
             AND open_time >= NOW() - INTERVAL '48 hours'
           ORDER BY open_time LIMIT 60"""
    ).fetchall()
    return [{"t": _iso(r["open_time"]), "o": float(r["open_px"]), "h": float(r["high_px"]),
             "l": float(r["low_px"]), "c": float(r["close_px"])} for r in rows[:60]]


def _load_outcome_summary(conn) -> dict:
    row = conn.execute(
        """SELECT COUNT(*) AS n,
                  COUNT(*) FILTER (WHERE outcome_state='resolved') AS resolved,
                  AVG(ret_1h) FILTER (WHERE outcome_state='resolved') AS avg_ret_1h,
                  AVG(ret_4h) FILTER (WHERE outcome_state='resolved') AS avg_ret_4h,
                  AVG(ret_24h) FILTER (WHERE outcome_state='resolved') AS avg_ret_24h
           FROM biz.depth_level_outcome"""
    ).fetchone()
    return {
        "total": row["n"], "resolved": row["resolved"],
        "avg_ret_1h": round(float(row["avg_ret_1h"]) * 100, 3) if row["avg_ret_1h"] is not None else None,
        "avg_ret_4h": round(float(row["avg_ret_4h"]) * 100, 3) if row["avg_ret_4h"] is not None else None,
        "avg_ret_24h": round(float(row["avg_ret_24h"]) * 100, 3) if row["avg_ret_24h"] is not None else None,
        "caliber": "仅统计窗口已走完的 resolved 观测；触及后收益为价格反应记录，非交易信号",
    }


def build_overview() -> dict:
    """组装三轨 + K 线 + 后验摘要；所有数字均带 MetricBadge 四要素。"""
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        # 三个最新时间戳合并为单条 SQL（减少跨地域 DB 往返）
        state = conn.execute(
            """SELECT
                 (SELECT MAX(snapshot_ts) FROM biz.depth_source_snapshot WHERE symbol='BTCUSDT') AS wall_ts,
                 (SELECT MAX(snapshot_ts) FROM biz.hl_liquidation_position WHERE coin='BTC') AS hl_ts"""
        ).fetchone()
        wall_ts = state["wall_ts"]
        hl_ts = state["hl_ts"]
        buckets, sources = _load_wall(conn, wall_ts) if wall_ts else ([], [])
        ok_src = [s for s in sources if s["ok"]]
        mid_px = None
        if ok_src:
            bids = [s["best_bid"] for s in ok_src if s["best_bid"] is not None]
            asks = [s["best_ask"] for s in ok_src if s["best_ask"] is not None]
            if bids and asks:
                mid_px = (max(bids) + min(asks)) / 2.0
        kl = _load_klines(conn)
        if mid_px is None:
            mid_px = kl[-1]["c"] if kl else 0.0
        hl = _load_hl_clusters(conn, hl_ts, mid_px) if hl_ts else {
            "snapshot_ts": None, "clusters": [], "positions": 0,
            "with_liquidation_px": 0, "outside_band": 0, "display_band_pct": DISPLAY_BAND_PCT,
            "oi_usd": 0.0, "coverage_pct": 0.0}
        filled = _load_okx_filled(conn, mid_px)
        outcome = _load_outcome_summary(conn)

    wall_stale = bool(_age_min(wall_ts, now) is None or _age_min(wall_ts, now) > STALE_DEPTH_MIN)
    hl_stale = bool(_age_min(hl_ts, now) is None or _age_min(hl_ts, now) > STALE_HL_MIN)
    filled_stale = bool(_age_min(filled["as_of"], now) is None or
                        _age_min(filled["as_of"], now) > STALE_FILLED_MIN)
    levels_desc = "/".join(str(s["levels"] or "—") for s in sorted(sources, key=lambda x: x["exchange"]))
    ex_desc = "/".join(s["exchange"] for s in sorted(sources, key=lambda x: x["exchange"])) or "无可用源"
    return {
        "ok": bool(buckets or hl["clusters"] or filled["clusters"]),
        "symbol": "BTCUSDT", "mid_px": round(mid_px, 2),
        "generated_at": _iso(now),
        "disclaimer": "三轨分开展示：挂单观测（可撤单）/ 仓位推算清算等效价 / 已发生强平（事后观测）；"
                      "均非确定支撑、阻力或必到价，不构成交易建议。",
        "wall": {
            "buckets": buckets, "sources": sources,
            "bucket_usd": WALL_BUCKET_USD,
            "coverage": f"{len(ok_src)}/{len(sources)} 所（{ex_desc}）" if sources else "无数据",
            "metric": _metric(
                round(sum(b["bid_total"] + b["ask_total"] for b in buckets), 2), "USD",
                "各所公开 L2 盘口（" + ex_desc + "）", wall_ts,
                f"{len(ok_src)}/{len(sources)} 所 · 档位 {levels_desc} · ±2% / ${WALL_BUCKET_USD} 桶"
                if sources else "无数据",
                "±2% 价格带买卖合计挂单 USD（静态存量）；挂单观测，可撤单，非确定支撑/阻力",
                stale=wall_stale,
            ),
        },
        "hl_position": {
            **hl, "cluster_usd": HL_CLUSTER_USD,
            "metric": _metric(
                hl["coverage_pct"], "%",
                "Hyperliquid /info clearinghouseState + 公开排行榜", hl["snapshot_ts"],
                f"Top200 大户地址 · {hl['with_liquidation_px']} 个可解析清算价 / "
                f"{hl['positions']} 个 BTC 仓位 · 名义覆盖 {hl['coverage_pct']}% of HL BTC OI",
                "仓位推算 · cross 仓位 liquidationPx 为账户级组合清算等效价 · 仅 HL 单所；"
                f"±{DISPLAY_BAND_PCT:.0f}% 窗口外 {hl['outside_band']} 个等效价未绘制",
                stale=hl_stale,
            ),
        },
        "okx_filled": {
            **filled, "bucket_usd": FILLED_BUCKET_USD,
            "metric": _metric(
                filled["count_24h"], "笔",
                "OKX /api/v5/public/liquidation-orders", filled["as_of"],
                f"近 24h {filled['count_24h']} 笔 / ${filled['notional_usd_24h']:,.0f} · 窗口外 {filled['outside_band']} 笔",
                "已发生强平（事后观测），不是未平仓推算清算簇",
                stale=filled_stale,
            ),
        },
        "klines": kl,
        "outcome": outcome,
    }


@depth_bp.route("/api/depth/overview")
def api_depth_overview():
    if request.args.get("refresh") != "1" and _CACHE["payload"] is not None:
        if time.time() - _CACHE["ts"] < _CACHE_TTL:
            return jsonify(_CACHE["payload"])
    try:
        payload = build_overview()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"深度数据暂不可用：{type(e).__name__}: {str(e)[:120]}"}), 503
    _CACHE["ts"] = time.time()
    _CACHE["payload"] = payload
    return jsonify(payload)
