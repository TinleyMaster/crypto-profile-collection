#!/usr/bin/env python3
"""刀 4 · 盘口墙位 / 清算簇触及后价格反应后验（CCKLINE-DEPTH-20261229）。

硬约束：
- 复用 biz.asset_klines（5m），零新增外部请求；不碰 biz.catalyst_outcome。
- now 到期闸门：仅窗口已走完才结算对应收益列，未到期列保持 NULL，严禁把
  「base 到最新」冒充 24h 收益（2026-09-18 伪造窗口教训）。
- 收益是价格反应记录，非交易信号；缺 K 线记 no_data，严禁补 0。
"""
from __future__ import annotations

import math
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .collector import Conn

SYMBOL = "BTCUSDT"
WINDOWS_H = (1, 4, 24)
OBS_LOOKBACK_H = 2
RETENTION_DAYS = 90


def latest_mid(conn: Conn, now: datetime) -> float | None:
    row = conn.fetchone(
        """SELECT best_bid, best_ask FROM biz.depth_source_snapshot
           WHERE symbol=%s AND ok=TRUE AND best_bid IS NOT NULL AND best_ask IS NOT NULL
             AND snapshot_ts >= %s
           ORDER BY snapshot_ts DESC LIMIT 1""",
        (SYMBOL, now - timedelta(hours=OBS_LOOKBACK_H)),
    )
    if row:
        return (float(row["best_bid"]) + float(row["best_ask"])) / 2.0
    row = conn.fetchone(
        """SELECT close_px FROM biz.asset_klines
           WHERE symbol=%s AND interval='1h' ORDER BY open_time DESC LIMIT 1""",
        (SYMBOL,),
    )
    return float(row["close_px"]) if row else None


def build_observations(conn: Conn, now: datetime) -> dict:
    """从近 2h 快照提取 top 墙位与清算簇，幂等写入 depth_level_outcome。"""
    mid = latest_mid(conn, now)
    if not mid:
        return {"inserted": 0, "reason": "无基准价"}
    since = now - timedelta(hours=OBS_LOOKBACK_H)
    rows: list[tuple] = []

    # ① 盘口深度墙：每所买卖各取 top3 桶
    wall = conn.fetchall(
        """SELECT snapshot_ts, exchange, side, price_bucket, usd
           FROM biz.depth_wall_bucket
           WHERE symbol=%s AND snapshot_ts >= %s
           ORDER BY snapshot_ts DESC, exchange, side, usd DESC""",
        (SYMBOL, since),
    )
    chosen: dict[tuple, int] = defaultdict(int)
    for r in wall:
        key = (r["snapshot_ts"], r["exchange"], r["side"])
        if chosen[key] >= 3:
            continue
        chosen[key] += 1
        p = float(r["price_bucket"]) + 12.5  # 桶中心价
        rows.append((SYMBOL, "depth_wall", r["exchange"], r["side"], p,
                     r["snapshot_ts"], mid, float(r["usd"])))

    # ② HL 仓位推算清算簇（$100 簇 + 多/空清算方向）
    hl = conn.fetchall(
        """SELECT snapshot_ts, szi, liquidation_px FROM biz.hl_liquidation_position
           WHERE coin='BTC' AND liquidation_px IS NOT NULL AND snapshot_ts >= %s""",
        (since,),
    )
    hl_g: dict[tuple, dict] = defaultdict(lambda: {"usd": 0.0, "n": 0})
    for r in hl:
        p = float(r["liquidation_px"])
        bucket = math.floor(p / 100.0) * 100.0 + 50.0
        side = "long_liq" if float(r["szi"]) > 0 else "short_liq"
        slot = hl_g[(r["snapshot_ts"], bucket, side)]
        slot["usd"] += abs(float(r["szi"])) * p
        slot["n"] += 1
    for (ts, p, side), v in hl_g.items():
        rows.append((SYMBOL, "hl_position", "hyperliquid", side, p, ts, mid, round(v["usd"], 2)))

    # ③ OKX 已发生强平簇（$25 桶 + pos_side，事后观测）
    filled = conn.fetchall(
        """SELECT bk_px, pos_side, usd, event_ms FROM biz.depth_liq_filled
           WHERE inst_family='BTC-USDT' AND batch_ts >= %s""",
        (since,),
    )
    okx_g: dict[tuple, dict] = defaultdict(lambda: {"usd": 0.0, "n": 0, "max_ms": 0})
    for r in filled:
        p = float(r["bk_px"])
        bucket = math.floor(p / 25.0) * 25.0 + 12.5
        ms = int(r["event_ms"])
        slot = okx_g[(bucket, r["pos_side"])]
        slot["usd"] += float(r["usd"] or 0)
        slot["n"] += 1
        slot["max_ms"] = max(slot["max_ms"], ms)
    for (p, side), v in okx_g.items():
        obs_ts = datetime.fromtimestamp(v["max_ms"] / 1000.0, tz=timezone.utc).replace(second=0, microsecond=0)
        rows.append((SYMBOL, "okx_filled", "okx", side, p, obs_ts, mid, round(v["usd"], 2)))

    if rows:
        conn.executemany(
            """INSERT INTO biz.depth_level_outcome
               (symbol, track, exchange, side, level_price, observe_ts, base_px, cluster_usd)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (symbol, track, exchange, side, level_price, observe_ts) DO NOTHING""",
            rows,
        )
    conn.commit()
    return {"inserted_candidates": len(rows), "wall_top3": sum(1 for r in rows if r[1] == "depth_wall"),
            "hl_clusters": sum(1 for r in rows if r[1] == "hl_position"),
            "okx_clusters": sum(1 for r in rows if r[1] == "okx_filled")}


def load_klines(conn: Conn, since: datetime) -> list[dict]:
    """一次性加载 5m K 线到内存，避免逐观测点 SQL 往返。"""
    rows = conn.fetchall(
        """SELECT open_time, high_px, low_px, close_px FROM biz.asset_klines
           WHERE symbol=%s AND interval='5m' AND open_time >= %s
           ORDER BY open_time""",
        (SYMBOL, since),
    )
    return [{"t": r["open_time"].astimezone(timezone.utc) if r["open_time"].tzinfo else
             r["open_time"].replace(tzinfo=timezone.utc),
             "h": float(r["high_px"]), "l": float(r["low_px"]), "c": float(r["close_px"])}
            for r in rows]


def close_at(klines: list[dict], target: datetime) -> float | None:
    """target 时刻（含）之前的最后一根 5m 收盘价；无则 None，不补 0。"""
    prev = None
    for k in klines:
        if k["t"] <= target:
            prev = k["c"]
        else:
            break
    return prev


def settle_outcomes(conn: Conn, now: datetime, limit: int = 500) -> dict:
    """now 到期闸门 + 5m K 线触及/收益结算。"""
    pending = conn.fetchall(
        """SELECT level_id, side, level_price, observe_ts, base_px
           FROM biz.depth_level_outcome
           WHERE outcome_state IN ('pending','no_data')
           ORDER BY observe_ts LIMIT %s""",
        (limit,),
    )
    if not pending:
        return {"pending": 0, "resolved": 0, "no_data": 0}
    earliest = min(r["observe_ts"] for r in pending)
    if earliest.tzinfo is None:
        earliest = earliest.replace(tzinfo=timezone.utc)
    klines = load_klines(conn, earliest - timedelta(hours=1))
    resolved = 0
    no_data = 0
    for r in pending:
        obs = r["observe_ts"]
        obs = obs.astimezone(timezone.utc) if obs.tzinfo else obs.replace(tzinfo=timezone.utc)
        base = float(r["base_px"])
        level = float(r["level_price"])
        if base <= 0:
            continue
        # 窗口内 K 线（到 min(observe+24h, now)）
        end24 = obs + timedelta(hours=24)
        win = [k for k in klines if obs <= k["t"] <= min(end24, now)]
        touch = next((k["t"] for k in win if k["l"] <= level <= k["h"]), None)
        rets: dict[int, float | None] = {}
        for h in WINDOWS_H:
            wend = obs + timedelta(hours=h)
            if wend > now:
                rets[h] = None  # 未到期：严禁结算，留 NULL
                continue
            c = close_at(klines, wend)
            rets[h] = round((c - base) / base, 6) if c is not None else None
        if end24 <= now:
            if win and rets[24] is not None:
                hi = max(k["h"] for k in win)
                lo = min(k["l"] for k in win)
                max_gain = round((hi - base) / base, 6)
                max_dd = round((lo - base) / base, 6)
                state = "resolved"
                resolved += 1
            else:
                max_gain, max_dd, state = None, None, "no_data"
                no_data += 1
        else:
            max_gain, max_dd, state = None, None, "pending"
        conn.execute(
            """UPDATE biz.depth_level_outcome SET
                 first_touch_ts=%s, ret_1h=%s, ret_4h=%s, ret_24h=%s,
                 max_gain_24h=%s, max_drawdown_24h=%s, outcome_state=%s, updated_at=NOW()
               WHERE level_id=%s""",
            (touch, rets[1], rets[4], rets[24], max_gain, max_dd, state, r["level_id"]),
        )
    conn.commit()
    return {"pending": len(pending), "resolved": resolved, "no_data": no_data}


def run_outcome_once(limit: int = 500) -> dict:
    now = datetime.now(timezone.utc)
    with Conn() as conn:
        obs = build_observations(conn, now)
        settled = settle_outcomes(conn, now, limit=limit)
        conn.execute(
            "DELETE FROM biz.depth_level_outcome WHERE observe_ts < %s",
            (now - timedelta(days=RETENTION_DAYS),),
        )
        conn.commit()
        return {"ok": True, "as_of": now.isoformat(), "observations": obs, "settlement": settled}


def main() -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description="CCKLINE-DEPTH 墙位/清算簇后验结算")
    ap.add_argument("--limit", type=int, default=500)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = run_outcome_once(limit=args.limit)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[outcome] {res['observations']} | {res['settlement']}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
