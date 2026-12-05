#!/usr/bin/env python3
"""P2-① 长尾轻量初筛：全市场 7000+ 资产三轴低保真评分。

三轴：
  - holder_score：top10 集中度（低=健康）+ holder_change_7d（正=吸筹）+ whale 回补
  - social_score：asset_social_heat.score + dex_boost_score（DEX 热搜）
  - momentum_score：asset_market_daily 24h 动量（change_24h 归一）

composite_lowfi = 三轴加权（默认各 1/3）；缺失轴计 0 不崩。
结果落 biz.long_tail_screen。

用法：
    python phase_long_tail_screen.py               # 全量扫 7000+ 资产
    python phase_long_tail_screen.py --dry-run     # 预览不写库
    python phase_long_tail_screen.py --limit 100   # 限制扫描数量（调试用）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "src"))

from crypto_research.config import get_settings
from crypto_research.db.conn import get_connection

import psycopg
import psycopg.rows

# ── 评分权重（yaml 可调，此处默认） ──
HOLDER_WEIGHT = 0.34
SOCIAL_WEIGHT = 0.33
MOMENTUM_WEIGHT = 0.33

# 调度按 Asia/Shanghai 触发，但容器时区是 UTC：必须显式取本地日期，
# 否则 06:37 CST 跑出来 screen_date 会落到前一天（实际已偏差一天）。
CN_TZ = ZoneInfo("Asia/Shanghai")


def _safe_float(v, default=0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _opt_float(v):
    """缺失/不可解析 → None。与 _safe_float 的区别：0 是有效值，缺失不是。

    评分必须区分「真的是 0」和「这轴没数据」——旧代码用 default=0.0 把缺失
    当 0 喂进公式，令缺失 top10 的资产拿到满额集中度得分（见 _score_holder）。
    """
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _today_cn() -> date:
    return datetime.now(CN_TZ).date()


def _clamp01(v: float) -> float:
    return max(0.0, min(100.0, v))


def _score_holder(row: dict) -> float:
    """holder 轴：集中度低 + 持有者增长 + 鲸鱼回补 → 高分（满分 100）。

    三处修正（2026-12-05，此前整轴失真）：
      1) 缺失值不再当 0：旧代码 `_safe_float(None)` 恒返回 0.0，于是
         `top10_concentration IS NULL`（4005 行里 1581 行）被算成
         (100-0)*0.4=40 分满额集中度，`whale..._pct IS NULL` 恒定送 15 分。
         结果是「越没数据分越高」，长尾榜被无数据资产挤占。
      2) 持有者增长此前恒为 0：取的是 row["holder_change_7d_pct"]，而 SQL
         从来没有 SELECT 这一列，该分量从未生效。改为用人数现算占比。
      3) 缺失轴按 0 计（与模块 docstring「缺失轴计 0 不崩」一致）。
    """
    t10 = _opt_float(row.get("top10_concentration"))      # 0-100
    total = _opt_float(row.get("total_holders"))
    h7d = _opt_float(row.get("holder_change_7d"))          # 7 天人数变化（绝对值）
    whale7d = _opt_float(row.get("whale_balance_change_7d_pct"))

    parts = []
    # 集中度：t10 越低越好（0%=完美分散，100%=全部一人），最多 40 分
    if t10 is not None:
        parts.append(max(0.0, (100.0 - t10) * 0.4))
    # 持有者增长：7 天人数增幅%，正增长 = 吸筹，最多 30 分
    if h7d is not None and total is not None and total > 0:
        h7d_pct = h7d / total * 100.0
        parts.append(min(30.0, max(0.0, h7d_pct * 3.0)))
    # 鲸鱼回补：负变化=回补加分，最多 30 分
    if whale7d is not None:
        parts.append(min(30.0, max(0.0, -whale7d * 2.0 + 15.0)))

    return _clamp01(sum(parts))


def _score_social(row: dict) -> float:
    """social 轴：热度分 + DEX 热搜。"""
    score = _safe_float(row.get("score"))
    dex_boost = _safe_float(row.get("dex_boost_score"))
    # score 0-100 直接用；dex_boost 额外加成
    return _clamp01(score * 0.7 + min(30, dex_boost * 0.3))


def _score_momentum(row: dict) -> float:
    """momentum 轴：24h change_24h 归一化到 0-100。

    缺失该轴计 0（模块文档约定）。旧代码 `_safe_float(None)` → 0.0，等于把
    「没有行情」当成「横盘 0%」送 50 分，无数据资产反而中游偏上。
    """
    chg = _opt_float(row.get("change_24h"))
    if chg is None:
        return 0.0
    # -50% → 0, 0% → 50, +50% → 100（截断到 [-50, +50]）
    return _clamp01((max(-50.0, min(50.0, chg)) + 50.0) / 100.0 * 100.0)


def screen_all(dry_run: bool = False, limit: int | None = None) -> dict:
    settings = get_settings(require_database=True)
    today = _today_cn()

    with get_connection(settings.database_url) as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 这些查询正常应在 1-5s 内完成。给一个明确的 work_mem 上限和
            # statement_timeout：万一数据量异常，宁可超时也不要让 PG 往
            # / 上写大临时文件（2026-12-05 DiskFull 的直接触发点）。
            cur.execute("SET work_mem = '8MB'")
            cur.execute("SET statement_timeout = '600000'")

            # ── 1. 主集：最新 holder 快照日、有 holder 数据的资产 ──
            cur.execute("SELECT MAX(snapshot_date) AS d FROM biz.onchain_holder_snapshot")
            latest_holder_date = cur.fetchone()["d"]
            if latest_holder_date is None:
                return {"ok": True, "count": 0, "dry_run": dry_run,
                        "reason": "biz.onchain_holder_snapshot 无数据"}

            cur.execute("""
                SELECT DISTINCT hs.asset_id
                FROM biz.onchain_holder_snapshot hs
                WHERE hs.snapshot_date = %s
                ORDER BY hs.asset_id
            """, (latest_holder_date,))
            asset_ids = [r["asset_id"] for r in cur.fetchall()]

            if limit:
                asset_ids = asset_ids[:limit]

            if not asset_ids:
                return {"ok": True, "count": 0, "dry_run": dry_run,
                        "reason": f"{latest_holder_date} 无 holder 快照"}

            # ── 2. 批量拉取三源数据 ──
            # 用数组绑定而不是拼 3000+ 个 %s：旧写法给 momentum 传了 6000 个
            # 参数，解析开销大且容易碰到协议/计划器上限。

            # holder 数据。同资产同日可能是多链多合约（实测 655 个资产有 2-5 行），
            # 旧代码 dict 覆盖成「最后一行」，结果取决于返回顺序（不稳定）。
            # 这里显式选一行：优先有集中度数据的、持有人多的、最新的。
            cur.execute("""
                SELECT DISTINCT ON (hs.asset_id)
                       hs.asset_id,
                       COALESCE(a.canonical_symbol, '') AS symbol,
                       -- chain 取 holder 行自己的链：同一资产在多链都有快照，而
                       -- core.asset_contract.is_primary 一行多链都标了 true（实测 ETH
                       -- 有 6 条 primary），取 primary 会把 arbitrum 的快照标成 avalanche。
                       hs.chain,
                       hs.top10_concentration, hs.total_holders,
                       hs.holder_change_7d, hs.holder_change_30d,
                       hs.whale_balance_change_7d_pct, hs.whale_balance_change_30d_pct,
                       hs.exchange_wallet_pct
                FROM biz.onchain_holder_snapshot hs
                JOIN core.asset a ON a.asset_id = hs.asset_id
                WHERE hs.asset_id = ANY(%s)
                  AND hs.snapshot_date = %s
                ORDER BY hs.asset_id,
                         (hs.top10_concentration IS NULL),
                         hs.total_holders DESC NULLS LAST,
                         hs.snapshot_id DESC
            """, (asset_ids, latest_holder_date))
            holder_rows = {r["asset_id"]: r for r in cur.fetchall()}

            # social 数据
            cur.execute("""
                SELECT DISTINCT ON (asset_id) asset_id, score, dex_boost_score
                FROM biz.asset_social_heat
                WHERE asset_id = ANY(%s)
                ORDER BY asset_id, updated_at DESC NULLS LAST
            """, (asset_ids,))
            social_rows = {r["asset_id"]: r for r in cur.fetchall()}

            # momentum 数据：每资产各自最新日（旧写法取「全市场最新日」，
            # 当天没行情的资产会被整条丢掉，且对视图做全量聚合）。
            cur.execute("""
                SELECT DISTINCT ON (asset_id) asset_id, change_24h, market_date
                FROM biz.v_asset_market_daily_primary
                WHERE asset_id = ANY(%s)
                ORDER BY asset_id, market_date DESC
            """, (asset_ids,))
            momentum_rows = {r["asset_id"]: r for r in cur.fetchall()}

            # MVRV bonus（仅少数有 CM 链上数据的币）。
            # 旧写法不带 asset 过滤，对整张 percentile 视图做窗口+排序；
            # 限定到候选集后仍走全表扫描但排序量极小。
            cur.execute("""
                SELECT DISTINCT ON (asset_id) asset_id, mvrv_pct_full
                FROM biz.cm_onchain_percentile_full
                WHERE mvrv_pct_full IS NOT NULL
                  AND asset_id = ANY(%s)
                ORDER BY asset_id, metric_date DESC
            """, (asset_ids,))
            mvrv_rows = {r["asset_id"]: r for r in cur.fetchall()}

            # ── 3. 逐资产评分 ──
            results = []
            for aid in asset_ids:
                holder = holder_rows.get(aid) or {}
                social = social_rows.get(aid) or {}
                momentum = momentum_rows.get(aid) or {}
                mvrv = mvrv_rows.get(aid)

                symbol = holder.get("symbol") or ""
                chain = holder.get("chain") or ""

                hs = _score_holder(holder)
                ss = _score_social(social)
                ms = _score_momentum(momentum)

                composite = hs * HOLDER_WEIGHT + ss * SOCIAL_WEIGHT + ms * MOMENTUM_WEIGHT

                # MVRV bonus：低估值加分
                mvrv_bonus = 0
                if mvrv and mvrv.get("mvrv_pct_full") is not None:
                    pct = float(mvrv["mvrv_pct_full"])
                    if pct <= 20:
                        mvrv_bonus = 20
                    elif pct <= 40:
                        mvrv_bonus = 10
                composite = _clamp01(composite + mvrv_bonus)

                # 记录每轴是否真有数据：让下游能区分「0 分」与「无数据」
                missing_axes = [name for name, present in (
                    ("holder", bool(holder)),
                    ("social", bool(social)),
                    ("momentum", bool(momentum)),
                ) if not present]

                signals = {
                    "holder": {"t10": holder.get("top10_concentration"), "h7d": holder.get("holder_change_7d"), "whale7d": holder.get("whale_balance_change_7d_pct")},
                    "social": {"score": social.get("score"), "dex_boost": social.get("dex_boost_score")},
                    "momentum": {"change_24h": momentum.get("change_24h"), "asof": str(momentum.get("market_date") or "")},
                    "missing_axes": missing_axes,
                }

                results.append({
                    "asset_id": aid,
                    "symbol": symbol,
                    "chain": chain,
                    "holder_score": round(hs, 2),
                    "social_score": round(ss, 2),
                    "momentum_score": round(ms, 2),
                    "composite_lowfi": round(composite, 2),
                    "mvrv_bonus": mvrv_bonus,
                    "signals_json": signals,
                })

            # ── 4. 写入 long_tail_screen ──
            if not dry_run and results:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS biz.long_tail_screen (
                        screen_id SERIAL PRIMARY KEY,
                        asset_id INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        chain TEXT,
                        screen_date DATE NOT NULL DEFAULT CURRENT_DATE,
                        holder_score NUMERIC(5,2) DEFAULT 0,
                        social_score NUMERIC(5,2) DEFAULT 0,
                        momentum_score NUMERIC(5,2) DEFAULT 0,
                        composite_lowfi NUMERIC(5,2) DEFAULT 0,
                        mvrv_bonus NUMERIC(5,2) DEFAULT 0,
                        signals_json JSONB,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (asset_id, screen_date)
                    )
                """)
                cur.execute("DELETE FROM biz.long_tail_screen WHERE screen_date = %s", (today,))
                inserted = 0
                for r in results:
                    cur.execute("""
                        INSERT INTO biz.long_tail_screen
                            (asset_id, symbol, chain, screen_date,
                             holder_score, social_score, momentum_score,
                             composite_lowfi, mvrv_bonus, signals_json)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                        ON CONFLICT (asset_id, screen_date) DO UPDATE SET
                            symbol = EXCLUDED.symbol,
                            chain = EXCLUDED.chain,
                            holder_score = EXCLUDED.holder_score,
                            social_score = EXCLUDED.social_score,
                            momentum_score = EXCLUDED.momentum_score,
                            composite_lowfi = EXCLUDED.composite_lowfi,
                            mvrv_bonus = EXCLUDED.mvrv_bonus,
                            signals_json = EXCLUDED.signals_json
                    """, (
                        r["asset_id"], r["symbol"], r["chain"], today,
                        r["holder_score"], r["social_score"], r["momentum_score"],
                        r["composite_lowfi"], r["mvrv_bonus"],
                        json.dumps(r["signals_json"], default=str),
                    ))
                    inserted += 1
                conn.commit()
                print(f"[OK] 写入 {inserted} 条到 biz.long_tail_screen（{today}）")
            else:
                print(f"[DRY-RUN] 预览 {len(results)} 条，未写库")

            # 统计
            scores = [r["composite_lowfi"] for r in results]
            print(f"  资产数: {len(results)}")
            print(f"  composite_lowfi: min={min(scores) if scores else 0:.1f}, max={max(scores) if scores else 0:.1f}, avg={sum(scores)/len(scores) if scores else 0:.1f}")

            return {"ok": True, "count": len(results), "dry_run": dry_run}


def main():
    parser = argparse.ArgumentParser(description="P2-① 长尾轻量初筛")
    parser.add_argument("--dry-run", action="store_true", help="预览不写库")
    parser.add_argument("--limit", type=int, default=None, help="限制扫描数量")
    args = parser.parse_args()

    t0 = time.time()
    result = screen_all(dry_run=args.dry_run, limit=args.limit)
    elapsed = time.time() - t0
    print(f"耗时: {elapsed:.1f}s")
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
