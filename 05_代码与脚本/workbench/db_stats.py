"""
数据库查询工具：给工作台提供统计数据。
复用 scripts/src/crypto_research 的数据库连接。
"""

from __future__ import annotations

import sys
import os
import urllib.request
import urllib.error
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import psycopg
import psycopg.rows
import psycopg_pool

# Docker 环境下直接用 /app/scripts/src，本地则相对路径计算
if os.path.exists("/app/scripts/src"):
    SCRIPTS_SRC = Path("/app/scripts/src")
else:
    WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
    SCRIPTS_SRC = WORKSPACE_ROOT / "05_代码与脚本" / "scripts" / "src"

if str(SCRIPTS_SRC) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_SRC))

try:
    from crypto_research.mapping.sector import (
        SECTOR_LABELS,
        get_sector_visible_material_keys,
        topic_priority_rank,
    )
except ImportError:  # pragma: no cover - 独立运行场景
    SECTOR_LABELS = {}
    get_sector_visible_material_keys = None
    topic_priority_rank = None


_pool: psycopg_pool.ConnectionPool | None = None


def _get_pool() -> psycopg_pool.ConnectionPool:
    """惰性创建连接池（常驻进程复用连接，避免每次请求重新握手远程数据库）。"""
    global _pool
    if _pool is None:
        from crypto_research.config import get_settings

        settings = get_settings(require_database=True)
        _pool = psycopg_pool.ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=5,
            open=True,
            timeout=30,
            max_idle=300,  # 空闲 5 分钟后回收，避免 SSL 连接被中间设备掐断
            check=psycopg_pool.ConnectionPool.check_connection,  # 取连接时健康检查，自动重连
            # lock_timeout=30s：thesis/信号写入被锁时快速失败留痕，
            # 避免无限等锁 → 90 分钟无日志被看护误杀（2026-09-15 P0）
            kwargs={"connect_timeout": 30, "options": "-c lock_timeout=30000"},
        )
    return _pool


# 市值分层定义（基于 CMC 排名）
MARKET_TIERS = {
    "top100": {"label": "TOP 100", "min_rank": 1, "max_rank": 100},
    "top500": {"label": "TOP 500", "min_rank": 1, "max_rank": 500},
    "top1000": {"label": "TOP 1000", "min_rank": 1, "max_rank": 1000},
    "other": {"label": "长尾", "min_rank": 1001, "max_rank": 999999},
}
MARKET_TIER_ORDER = ["top100", "top500", "top1000", "other"]


def get_market_tier(cmc_rank: int | None, cg_rank: int | None = None) -> str:
    """根据 CMC 排名（或 CG 排名 fallback）计算市值分层。

    优先用 CMC 排名，没有则用 CG 排名兜底。无排名返回 'other'。
    """
    rank = cmc_rank or cg_rank
    if not rank:
        return "other"
    try:
        r = int(rank)
    except (TypeError, ValueError):
        return "other"
    if r <= 100:
        return "top100"
    if r <= 500:
        return "top500"
    if r <= 1000:
        return "top1000"
    return "other"


@contextmanager
def get_db():
    """从连接池取连接，保留原 get_connection 的 commit/rollback 语义。"""
    with _get_pool().connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


_dashboard_cache = None
_dashboard_cache_ts = 0
_DASHBOARD_CACHE_TTL = 60  # 秒


def get_dashboard_stats() -> dict:
    """返回仪表盘需要的全部统计数据（60秒缓存）。"""
    global _dashboard_cache, _dashboard_cache_ts
    import time
    now = time.time()
    if _dashboard_cache and (now - _dashboard_cache_ts) < _DASHBOARD_CACHE_TTL:
        return _dashboard_cache

    result = {}
    with get_db() as conn:
        with conn.cursor() as cur:
            # doc_source_entry 总数与分类
            cur.execute(
                """
                SELECT entry_type, count(*) FROM biz.doc_source_entry
                GROUP BY entry_type ORDER BY count(*) DESC
                """
            )
            result["entry_types"] = {row[0]: row[1] for row in cur.fetchall()}
            result["total_entries"] = sum(result["entry_types"].values())

            # 深度爬取进度
            cur.execute(
                """
                SELECT entry_type,
                       count(*) AS total,
                       count(deep_crawled_at) AS crawled,
                       count(*) - count(deep_crawled_at) AS pending
                FROM biz.doc_source_entry
                WHERE entry_type IN ('official_website', 'docs')
                GROUP BY entry_type
                ORDER BY total DESC
                """
            )
            crawl_progress = {}
            for row in cur.fetchall():
                crawl_progress[row[0]] = {
                    "total": row[1],
                    "crawled": row[2],
                    "pending": row[3],
                    "pct": round(row[2] / row[1] * 100, 1) if row[1] > 0 else 0,
                }
            result["crawl_progress"] = crawl_progress

            # doc_source_entry 按数据源分布
            cur.execute(
                """
                SELECT source_code, COUNT(*) AS cnt
                FROM biz.doc_source_entry
                WHERE entity_type = 'asset'
                GROUP BY source_code
                ORDER BY cnt DESC
                """
            )
            source_stats = {row[0]: row[1] for row in cur.fetchall()}
            result["doc_source_stats"] = {
                "total": sum(source_stats.values()),
                "cmc": source_stats.get("cmc", 0),
                "cg": source_stats.get("cg", 0),
                "dl": source_stats.get("dl", 0),
            }

            # 资产总数
            cur.execute("SELECT count(*) FROM core.asset")
            result["total_assets"] = cur.fetchone()[0]

            # 数据源分布
            cur.execute(
                """
                SELECT source_code, count(*) FROM core.asset_source_map
                GROUP BY source_code ORDER BY count(*) DESC
                """
            )
            result["source_distribution"] = {row[0]: row[1] for row in cur.fetchall()}

    _dashboard_cache = result
    _dashboard_cache_ts = now
    return result


def get_coverage_by_tier() -> dict:
    """按市值分层统计各维度数据覆盖率。

    统计维度：白皮书/文档、代币经济、社交热度、解锁数据、衍生品、链上持仓。

    Returns:
        {
            "ok": bool,
            "tiers": {
                "top100": {
                    "total": int,
                    "whitepaper": {"count": int, "pct": float},
                    "tokenomics": {"count": int, "pct": float},
                    "social_heat": {"count": int, "pct": float},
                    "unlocks": {"count": int, "pct": float},
                    "derivatives": {"count": int, "pct": float},
                    "onchain_holders": {"count": int, "pct": float},
                },
                ...
            }
        }
    """
    tiers = [
        ("top100", "COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 100"),
        ("top500", "COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 500"),
        ("top1000", "COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 1000"),
        ("other", "COALESCE(cm.rank_num, ci.market_cap_rank, 999999) > 1000"),
        ("all", "1=1"),
    ]

    result = {}
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            for tier_name, tier_cond in tiers:
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total,
                        -- 白皮书/文档
                        COUNT(CASE WHEN wp.asset_id IS NOT NULL THEN 1 END) AS whitepaper,
                        -- 代币经济
                        COUNT(CASE WHEN tk.asset_id IS NOT NULL THEN 1 END) AS tokenomics,
                        -- 社交热度
                        COUNT(CASE WHEN sh.asset_id IS NOT NULL THEN 1 END) AS social_heat,
                        -- 解锁数据
                        COUNT(CASE WHEN ul.asset_id IS NOT NULL THEN 1 END) AS unlocks,
                        -- 衍生品
                        COUNT(CASE WHEN dv.asset_id IS NOT NULL THEN 1 END) AS derivatives,
                        -- 链上持仓
                        COUNT(CASE WHEN oh.asset_id IS NOT NULL THEN 1 END) AS onchain_holders
                    FROM biz.coin_basic cb
                    LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                    LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                        AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                    LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                    LEFT JOIN (
                        SELECT DISTINCT asset_id FROM biz.doc_source_entry
                         WHERE entry_type IN ('whitepaper', 'whitepaper_page')
                    ) wp ON wp.asset_id = cb.asset_id
                    LEFT JOIN (
                        SELECT DISTINCT asset_id FROM biz.asset_tokenomics
                    ) tk ON tk.asset_id = cb.asset_id
                    LEFT JOIN biz.asset_social_heat sh ON sh.asset_id = cb.asset_id
                    LEFT JOIN biz.asset_unlock_event ul ON ul.asset_id = cb.asset_id
                    LEFT JOIN biz.asset_derivatives dv ON dv.asset_id = cb.asset_id
                    LEFT JOIN biz.onchain_holder_snapshot oh ON oh.asset_id = cb.asset_id
                    WHERE {tier_cond}
                    """
                )
                row = cur.fetchone()
                total = row["total"] or 0

                def _pct(cnt):
                    return round(cnt / total * 100, 1) if total > 0 else 0.0

                result[tier_name] = {
                    "total": total,
                    "whitepaper": {"count": row["whitepaper"] or 0, "pct": _pct(row["whitepaper"])},
                    "tokenomics": {"count": row["tokenomics"] or 0, "pct": _pct(row["tokenomics"])},
                    "social_heat": {"count": row["social_heat"] or 0, "pct": _pct(row["social_heat"])},
                    "unlocks": {"count": row["unlocks"] or 0, "pct": _pct(row["unlocks"])},
                    "derivatives": {"count": row["derivatives"] or 0, "pct": _pct(row["derivatives"])},
                    "onchain_holders": {"count": row["onchain_holders"] or 0, "pct": _pct(row["onchain_holders"])},
                }

    return {"ok": True, "tiers": result}


def get_pending_b2() -> dict:
    """B2 剩余待爬数量。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT entry_type, count(*)
                FROM biz.doc_source_entry
                WHERE entry_type IN ('official_website', 'docs')
                  AND deep_crawled_at IS NULL
                GROUP BY entry_type
                ORDER BY count(*) DESC
                """
            )
            rows = cur.fetchall()
            result = {r[0]: r[1] for r in rows}
            result["total"] = sum(result.values())
    return result


def get_task_progress() -> list[dict]:
    """返回各自动循环任务的进度：已处理/总量/百分比。"""
    result = []
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. CG 拉取币种详情
            #    候选集: src_cg.coin_list 中所有 coin
            #    done: 已拉取 coin_info 的
            cur.execute("SELECT COUNT(*) FROM src_cg.coin_list")
            total = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM src_cg.coin_info")
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "CG 拉取币种详情",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 2. CG 补充文档入口
            #    候选集: 有 CG coin_info (homepage 或 links) + asset 映射的资产
            #    done: 候选集中已有 CG doc_source_entry 的
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_cg.coin_info i
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'cg' AND asm.source_asset_key = i.coin_id
                WHERE i.homepage_url IS NOT NULL OR i.links IS NOT NULL
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_cg.coin_info i
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'cg' AND asm.source_asset_key = i.coin_id
                INNER JOIN biz.doc_source_entry dse ON dse.asset_id = asm.asset_id
                    AND dse.source_code = 'cg' AND dse.entity_type = 'asset'
                WHERE i.homepage_url IS NOT NULL OR i.links IS NOT NULL
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "CG 补充文档入口",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 3. CMC 补充文档入口
            #    候选集: 有 CMC info (urls 非空数组) + asset 映射的资产
            #    done: 候选集中已有 CMC doc_source_entry 的
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_cmc.cmc_asset_info i
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'cmc' AND asm.source_asset_key = i.cmc_id::text
                WHERE i.urls IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM jsonb_each(i.urls) AS kv
                      WHERE jsonb_typeof(kv.value) = 'array' AND jsonb_array_length(kv.value) > 0
                  )
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_cmc.cmc_asset_info i
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'cmc' AND asm.source_asset_key = i.cmc_id::text
                INNER JOIN biz.doc_source_entry dse ON dse.asset_id = asm.asset_id
                    AND dse.source_code = 'cmc' AND dse.entity_type = 'asset'
                WHERE i.urls IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM jsonb_each(i.urls) AS kv
                      WHERE jsonb_typeof(kv.value) = 'array' AND jsonb_array_length(kv.value) > 0
                  )
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "CMC 补充文档入口",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 3.5. DL 补充文档入口
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_dl.protocol_list p
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'dl' AND asm.source_asset_key = p.protocol_id
                WHERE (p.url IS NOT NULL AND TRIM(p.url) != '') OR (p.twitter IS NOT NULL AND TRIM(p.twitter) != '')
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(DISTINCT asm.asset_id)
                FROM src_dl.protocol_list p
                INNER JOIN core.asset_source_map asm ON asm.source_code = 'dl' AND asm.source_asset_key = p.protocol_id
                INNER JOIN biz.doc_source_entry dse ON dse.asset_id = asm.asset_id
                    AND dse.source_code = 'dl' AND dse.entity_type = 'asset'
                WHERE (p.url IS NOT NULL AND TRIM(p.url) != '') OR (p.twitter IS NOT NULL AND TRIM(p.twitter) != '')
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "DL 补充文档入口",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 3.6. 双源补充文档入口（DexScreener + Binance）
            #    候选集: 无任何 doc_source_entry 的活跃资产（排除衍生品）
            #    done: 已有 dexscreener 或 binance 来源的 doc_source_entry
            cur.execute(
                """
                SELECT COUNT(DISTINCT a.asset_id)
                FROM core.asset a
                LEFT JOIN biz.doc_source_entry dse ON dse.entity_type = 'asset' AND dse.asset_id = a.asset_id
                WHERE dse.entry_id IS NULL
                  AND a.status = 'active'
                  AND a.canonical_symbol IS NOT NULL
                  AND a.canonical_symbol != ''
                  AND a.asset_type NOT IN ('derivative', 'synthetic', 'iou')
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(DISTINCT a.asset_id)
                FROM core.asset a
                INNER JOIN biz.doc_source_entry dse ON dse.entity_type = 'asset' AND dse.asset_id = a.asset_id
                    AND dse.source_code IN ('dexscreener', 'binance')
                WHERE a.status = 'active'
            """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "双源补充文档入口",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 3.7. SPA 无头浏览器爬取
            #    pending: needs_browser=TRUE
            #    done: spa_crawled_at IS NOT NULL（已处理）
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE needs_browser = TRUE) AS pending,
                    COUNT(*) FILTER (WHERE spa_crawled_at IS NOT NULL) AS done
                FROM biz.doc_source_entry
                WHERE entry_type IN ('official_website', 'docs')
                  AND (needs_browser = TRUE OR spa_crawled_at IS NOT NULL)
                """
            )
            row = cur.fetchone()
            remaining = row[0]
            done = row[1]
            total = remaining + done
            result.append({
                "task": "B3 SPA 无头浏览器爬取",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 4. B2 深度文档发现（只统计可爬的 entry_type）
            cur.execute(
                """
                SELECT COUNT(*) FROM biz.doc_source_entry
                WHERE discovered_from NOT LIKE 'deep_crawl:%'
                  AND entry_type IN ('official_website', 'docs')
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(*) FROM biz.doc_source_entry
                WHERE discovered_from NOT LIKE 'deep_crawl:%'
                  AND entry_type IN ('official_website', 'docs')
                  AND deep_crawled_at IS NOT NULL
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "B2 深度文档发现",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 5. B2 AI 噪声清理
            cur.execute(
                """
                SELECT COUNT(*) FROM biz.doc_source_entry
                WHERE discovered_from LIKE 'deep_crawl:%'
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(*) FROM biz.doc_source_entry
                WHERE discovered_from LIKE 'deep_crawl:%' AND ai_noise_checked_at IS NOT NULL
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "B4 AI 噪声清理",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 6. 链上持仓快照
            #    候选集: 有合约地址的活跃资产
            #    done: 已有今日持仓快照的
            cur.execute(
                """
                SELECT COUNT(DISTINCT a.asset_id)
                FROM core.asset a
                INNER JOIN core.asset_contract_map m ON m.asset_id = a.asset_id
                WHERE a.status = 'active'
                """
            )
            total = cur.fetchone()[0]
            cur.execute(
                """
                SELECT COUNT(DISTINCT hs.asset_id)
                FROM biz.onchain_holder_snapshot hs
                -- 按北京时间计"今日"，与调度时区对齐
                WHERE hs.snapshot_date = (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date
                """
            )
            done = cur.fetchone()[0]
            remaining = total - done
            result.append({
                "task": "链上持仓快照采集",
                "done": done,
                "total": total,
                "remaining": remaining,
                "pct": round(done / total * 100, 1) if total > 0 else 0,
            })

            # 7. 大额转账监控告警（24h）
            cur.execute(
                "SELECT COUNT(*) FROM biz.onchain_transfer_log WHERE is_to_exchange = TRUE AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)"
            )
            total_alerts = cur.fetchone()[0]
            cur.execute(
                "SELECT COUNT(*) FROM biz.onchain_transfer_log WHERE is_to_exchange = TRUE AND block_timestamp >= NOW() - INTERVAL '24 hours' AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)"
            )
            alerts_24h = cur.fetchone()[0]
            result.append({
                "task": "大额转入交易所告警(24h)",
                "done": alerts_24h,
                "total": total_alerts,
                "remaining": total_alerts - alerts_24h,
                "pct": 0,  # 累计型告警，不展示百分比
            })

    return result


def search_assets(query: str, limit: int = 20, tier: str | None = None) -> list[dict]:
    """按 symbol / name / 合约地址搜索资产，用于下拉自动补全。
    优先查 core.asset，无结果时从 src_cmc 回退并自动入库。

    合约地址匹配：EVM（0x 开头）大小写不敏感（含部分匹配）；非 EVM（如 Solana
    base58）精确匹配（大小写敏感）。

    tier: 市值分层过滤（top100/top500/top1000/other），None 表示不过滤。
    """
    try:
        return _search_assets_inner(query, limit, tier)
    except Exception as e:
        return [{"error": str(e), "notice": "搜索失败，请检查数据库连接"}]


def _search_assets_inner(query: str, limit: int = 20, tier: str | None = None) -> list[dict]:
    with get_db() as conn:
        # P2（2026-09-21 审计）：搜索端点加 statement_timeout，慢查询 5s 即放弃，
        # 避免单字符全表扫描长期占满 worker。SET LOCAL 只对本事务生效（get_db 退出即提交/回滚）。
        # 注：SQL 本身 ~20ms，网络 RTT 主导延迟，5s 足以覆盖 RTT 波动又不至于误杀正常搜索。
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH latest_cmc AS (
                    SELECT cmc_id, market_cap
                    FROM src_cmc.cmc_asset_quote_snapshot
                    WHERE quote_time = (
                        SELECT MAX(quote_time) FROM src_cmc.cmc_asset_quote_snapshot
                    )
                )
                SELECT a.asset_id, a.canonical_symbol, a.canonical_name, a.asset_type,
                       cb.cmc_id, a.primary_sector,
                       ci.market_cap_rank,
                       cam.rank_num AS cmc_rank,
                       COALESCE(cqs.market_cap, a.market_cap) AS market_cap,
                       c.chain, c.contract_address
                FROM core.asset a
                LEFT JOIN biz.coin_basic cb ON cb.asset_id = a.asset_id
                LEFT JOIN src_cmc.cmc_asset_map cam ON cam.cmc_id = cb.cmc_id
                LEFT JOIN core.asset_source_map asm ON asm.asset_id = a.asset_id
                    AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                LEFT JOIN latest_cmc cqs ON cqs.cmc_id = cb.cmc_id
                -- P1-3（2026-09-21 审计）：合约信息并入主查询（LEFT JOIN LATERAL），
                -- 每次搜索省一次 DB 往返（搜索端点单请求原为 2 次查询，网络 RTT 主导延迟）
                LEFT JOIN LATERAL (
                    SELECT chain, contract_address
                    FROM core.asset_contract ac
                    WHERE ac.asset_id = a.asset_id
                    ORDER BY ac.is_primary DESC, ac.contract_id
                    LIMIT 1
                ) c ON TRUE
                WHERE (
                    a.canonical_symbol ILIKE %s
                    OR a.canonical_name ILIKE %s
                    OR EXISTS (
                        SELECT 1 FROM core.asset_contract ac
                        WHERE ac.asset_id = a.asset_id
                          AND (
                              (LEFT(ac.contract_address, 2) = '0x' AND LOWER(ac.contract_address) LIKE LOWER(%s))
                              OR (LEFT(ac.contract_address, 2) <> '0x' AND ac.contract_address = %s)
                          )
                    )
                )
                AND CASE %s
                        WHEN 'top100' THEN COALESCE(cam.rank_num, ci.market_cap_rank, 999999) <= 100
                        WHEN 'top500' THEN COALESCE(cam.rank_num, ci.market_cap_rank, 999999) <= 500
                        WHEN 'top1000' THEN COALESCE(cam.rank_num, ci.market_cap_rank, 999999) <= 1000
                        WHEN 'other' THEN COALESCE(cam.rank_num, ci.market_cap_rank, 999999) > 1000
                        ELSE TRUE
                    END
                ORDER BY
                    -- 市值权重优先：排名越小越靠前。修复 P1-1：避免 meme 币（symbol=BITCOIN）的
                    -- 精确符号匹配压过真币（symbol=BTC, rank=1）。搜索结果整体按市值排名排序，
                    -- 精确符号/名称匹配仅作为同排名区间内的次级加权。
                    COALESCE(cam.rank_num, ci.market_cap_rank, 999999),
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM core.asset_contract ac
                            WHERE ac.asset_id = a.asset_id
                              AND (
                                  (LEFT(ac.contract_address, 2) = '0x' AND LOWER(ac.contract_address) = LOWER(%s))
                                  OR (LEFT(ac.contract_address, 2) <> '0x' AND ac.contract_address = %s)
                              )
                        ) THEN 0
                        -- P1-1 (2.3) 防御性加固：同 rank（如 999999 蹭名币）区间，精确符号匹配
                        -- 先于精确名称匹配前置，便于“真币”在撞名组中排在最前。
                        WHEN LOWER(a.canonical_symbol) = LOWER(%s) THEN 1
                        WHEN LOWER(a.canonical_name) = LOWER(%s) THEN 2
                        WHEN a.canonical_symbol ILIKE %s THEN 3
                        WHEN a.canonical_name ILIKE %s THEN 4
                        ELSE 5
                    END,
                    -- 市值权重：优先 CMC 排名（越小越靠前），其次 CG 排名，无排名用市值降序
                    COALESCE(cam.rank_num, ci.market_cap_rank, 999999),
                    COALESCE(cqs.market_cap, a.market_cap, 0) DESC,
                    a.canonical_symbol
                LIMIT %s
                """,
                (f"%{query}%", f"%{query}%", f"%{query}%", query,
                 tier or "",
                 query, query, query, query, f"%{query}%", f"%{query}%", limit),
            )
            rows = cur.fetchall()

            # P1-1 (2.2) 消歧标注：同符号多个匹配时，仅 rank 最小者标 is_canonical=True，
            # 供前端下拉区分“真币”与“蹭名币”，无需盲取第一个。
            canonical_ids: set = set()
            sym_groups: dict = {}
            for row in rows:
                rk = row[7] if row[7] is not None else (row[6] if row[6] is not None else 999999)
                mc = float(row[8]) if row[8] is not None else 0.0
                sym_groups.setdefault((row[1] or "").lower(), []).append((rk, mc, row[0]))
            for members in sym_groups.values():
                # rank 升序 -> 市值降序 -> asset_id 升序，取首个为 canonical
                members.sort(key=lambda m: (m[0], -m[1], m[2]))
                canonical_ids.add(members[0][2])

            if rows:
                # 合约信息已由 LEFT JOIN LATERAL 并入主查询（单次往返，P1-3）
                return [
                    {
                        "asset_id": row[0],
                        "symbol": row[1],
                        "name": row[2],
                        "type": row[3],
                        "cmc_id": row[4],
                        "sector": row[5] or "other",
                        "sector_label": SECTOR_LABELS.get(row[5] or "other", row[5] or "other"),
                        "chain": row[9],
                        "contract": row[10],
                        "cmc_rank": row[7],
                        "market_cap": float(row[8]) if row[8] else None,
                        "market_tier": get_market_tier(row[7], row[6]),
                        "market_tier_label": MARKET_TIERS[get_market_tier(row[7], row[6])]["label"],
                        "is_canonical": row[0] in canonical_ids,
                    }
                    for row in rows
                ]

        # ── 回退：从 src_cmc 搜索并自动入库 ──
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT m.cmc_id, m.symbol, m.name, m.slug, m.platform_name,
                       i.category_hint, i.tags
                FROM src_cmc.cmc_asset_map m
                LEFT JOIN src_cmc.cmc_asset_info i ON i.cmc_id = m.cmc_id
                WHERE (UPPER(m.symbol) = UPPER(%s) OR m.name ILIKE %s)
                  AND NOT EXISTS (
                      SELECT 1 FROM core.asset_source_map asm
                      WHERE asm.source_code = 'cmc'
                        AND asm.source_asset_key = m.cmc_id::text
                  )
                ORDER BY
                    CASE WHEN UPPER(m.symbol) = UPPER(%s) THEN 0 ELSE 1 END,
                    m.cmc_id
                LIMIT %s
                """,
                (query, f"%{query}%", query, limit),
            )
            cmc_rows = cur.fetchall()

            if not cmc_rows:
                return []

        # 自动入库
        results = []
        with conn.cursor() as cur:
            for row in cmc_rows:
                cmc_id = row[0]
                symbol = row[1]
                name = row[2]
                slug = row[3] or ""
                platform_name = row[4]
                category_hint = row[5]
                tags = row[6]

                # 多信号交叉判定 asset_type（稳定币优先），与 cmc_asset_bootstrap.classify_asset_type 保持一致
                _hint = (category_hint or "").strip().lower()
                _tagset = set(t.lower() for t in (tags or []))
                _STABLE_FALSE = {"stable ecosystem", "stablecoin issuer"}
                _STRONG_STABLE = {
                    "stablecoin", "usd-stablecoin", "asset-backed-stablecoin",
                    "fiat-stablecoin", "fiat-backed-stablecoin", "algorithmic-stablecoin",
                    "crypto-backed-stablecoin", "yield-bearing-stablecoin",
                    "eur-stablecoin", "krw-stablecoin",
                }
                _SYMBOL_STABLE = {"USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE"}
                if (
                    _hint == "stablecoin"
                    or (symbol or "").strip().upper() in _SYMBOL_STABLE
                    or (_tagset & _STRONG_STABLE)
                ):
                    asset_type = "stablecoin"
                elif "meme" in _hint or (_tagset & {"memes", "meme", "memecoin"}):
                    asset_type = "meme"
                else:
                    asset_type = "token" if platform_name else "coin"

                try:
                    # 先查是否已有同 symbol 的资产
                    cur.execute(
                        "SELECT asset_id FROM core.asset WHERE canonical_symbol = %s",
                        (symbol,),
                    )
                    existing = cur.fetchone()
                    if existing:
                        asset_id = existing[0]
                    else:
                        # 插入 core.asset
                        cur.execute(
                            """INSERT INTO core.asset (canonical_symbol, canonical_name, asset_type, status)
                               VALUES (%s, %s, %s, 'active')
                               RETURNING asset_id""",
                            (symbol, name, asset_type),
                        )
                        asset_id = cur.fetchone()[0]

                    # 插入 source_map
                    cur.execute(
                        """INSERT INTO core.asset_source_map
                           (asset_id, source_code, source_asset_key, match_status,
                            match_method, match_confidence, is_primary, verified_by, updated_at)
                           VALUES (%s, 'cmc', %s, 'confirmed', 'search_onboard', 1.0, false, 'workbench', NOW())
                           ON CONFLICT (source_code, source_asset_key) DO NOTHING""",
                        (asset_id, str(cmc_id)),
                    )
                    conn.commit()

                    results.append({
                        "asset_id": asset_id,
                        "symbol": symbol,
                        "name": name,
                        "type": asset_type,
                        "cmc_id": cmc_id,
                        "sector": None,
                        "sector_label": None,
                        "chain": None,
                        "contract": None,
                    })
                except Exception:
                    conn.rollback()
                    continue

        return results


def get_asset_materials(asset_id: int) -> dict:
    """获取某个币种的全部投研资料，按类型分组。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            # 基础信息
            cur.execute(
                "SELECT canonical_symbol, canonical_name, asset_type FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset_row = cur.fetchone()
            if not asset_row:
                return {}

            result = {
                "asset_id": asset_id,
                "symbol": asset_row[0],
                "name": asset_row[1],
                "type": asset_row[2],
                "doc_source_entries": [],
                "doc_assets": [],
                "research_urls": [],
                "github_activity": [],
            }

            # 文档入口
            cur.execute(
                """
                SELECT entry_id, source_code, entry_type, entry_url, discovered_from,
                       is_primary, deep_crawled_at
                FROM biz.doc_source_entry
                WHERE asset_id = %s AND entity_type = 'asset'
                ORDER BY
                    CASE entry_type
                        WHEN 'official_website' THEN 1
                        WHEN 'docs' THEN 2
                        WHEN 'docs_portal' THEN 3
                        WHEN 'github' THEN 4
                        WHEN 'medium' THEN 5
                        ELSE 6
                    END, entry_id
                """,
                (asset_id,),
            )
            result["doc_source_entries"] = [
                {
                    "entry_id": r[0],
                    "source": r[1],
                    "entry_type": r[2],
                    "url": r[3],
                    "discovered_from": r[4],
                    "is_primary": r[5],
                    "deep_crawled": r[6] is not None,
                }
                for r in cur.fetchall()
            ]

            # 文档文件
            cur.execute(
                """
                SELECT doc_id, doc_type, source_url, resolved_url, file_name,
                       mime_type, file_size_bytes, storage_path,
                       parse_status, last_seen_at
                FROM biz.doc_asset
                WHERE asset_id = %s
                ORDER BY
                    CASE doc_type
                        WHEN 'whitepaper' THEN 1
                        WHEN 'tokenomics' THEN 2
                        WHEN 'audit' THEN 3
                        WHEN 'docs' THEN 4
                        ELSE 5
                    END, doc_id
                """,
                (asset_id,),
            )
            result["doc_assets"] = [
                {
                    "doc_id": r[0],
                    "doc_type": r[1],
                    "source_url": r[2],
                    "resolved_url": r[3],
                    "file_name": r[4],
                    "mime_type": r[5],
                    "file_size_bytes": r[6],
                    "storage_path": r[7],
                    "local_url": f"/api/docs/{r[7]}" if r[7] else None,
                    "parse_status": r[8],
                    "last_seen_at": str(r[9]) if r[9] else None,
                }
                for r in cur.fetchall()
            ]

            # 投研链接精选
            cur.execute(
                """
                SELECT url_id, url, category, doc_type, file_name, mime_type,
                       health_status, relevance_score, ai_reason, is_selected
                FROM biz.research_url
                WHERE asset_id = %s
                ORDER BY is_selected DESC, relevance_score DESC NULLS LAST, url_id
                """,
                (asset_id,),
            )
            result["research_urls"] = [
                {
                    "url_id": r[0],
                    "url": r[1],
                    "category": r[2],
                    "doc_type": r[3],
                    "file_name": r[4],
                    "mime_type": r[5],
                    "health_status": r[6],
                    "relevance_score": float(r[7]) if r[7] is not None else None,
                    "ai_reason": r[8],
                    "is_selected": r[9],
                }
                for r in cur.fetchall()
            ]

            # GitHub 开发活跃度
            cur.execute(
                """
                SELECT owner_login, repo_name, stars_count, forks_count,
                       open_issues_count, language, topics, license_name,
                       archived, total_commits_52w, contributor_count_52w,
                       pushed_at, fetched_at
                FROM biz.github_repo_activity
                WHERE owner_login || '/' || repo_name IN (
                    SELECT DISTINCT
                        SUBSTRING(entry_url FROM 'github\\.com/([^/]+/[^/\\s#?]+)')
                    FROM biz.doc_source_entry
                    WHERE asset_id = %s
                      AND entry_type = 'github'
                      AND entry_url LIKE '%%github.com%%'
                )
                ORDER BY stars_count DESC NULLS LAST
                """,
                (asset_id,),
            )
            result["github_activity"] = [
                {
                    "owner": r[0],
                    "repo": r[1],
                    "stars": r[2],
                    "forks": r[3],
                    "open_issues": r[4],
                    "language": r[5],
                    "topics": r[6],
                    "license": r[7],
                    "archived": r[8],
                    "commits_52w": r[9],
                    "contributors_52w": r[10],
                    "pushed_at": str(r[11]) if r[11] else None,
                    "fetched_at": str(r[12]) if r[12] else None,
                }
                for r in cur.fetchall()
            ]

            # 统计汇总
            result["stats"] = {
                "total_entries": len(result["doc_source_entries"]),
                "total_docs": len(result["doc_assets"]),
                "total_research_urls": len(result["research_urls"]),
                "total_github": len(result["github_activity"]),
                "by_entry_type": {},
                "by_doc_type": {},
            }
            for e in result["doc_source_entries"]:
                t = e["entry_type"]
                result["stats"]["by_entry_type"][t] = result["stats"]["by_entry_type"].get(t, 0) + 1
            for d in result["doc_assets"]:
                t = d["doc_type"] or "other"
                result["stats"]["by_doc_type"][t] = result["stats"]["by_doc_type"].get(t, 0) + 1

    return result


def get_asset_tokenomics(asset_id: int) -> dict | None:
    """获取资产的代币经济学结构化数据（含 tokenomics.com 的收入/估值子板块）。

    supply 安全校验：total_supply / circulating_supply / max_supply 会与
    CMC 权威快照对比，偏离 >10 倍时自动用权威值覆盖，防止单位错误传导。
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """
                SELECT t.total_supply, t.max_supply, t.circulating_supply,
                       t.buy_tax_pct, t.sell_tax_pct, t.tax_info,
                       t.contract_renounced, t.lp_locked, t.lp_lock_info,
                       t.allocation_json, t.burn_info, t.emission_schedule,
                       t.inflation_info, t.governance_info, t.utility_info,
                       t.confidence, t.extraction_notes,
                       t.source_urls, t.chart_images, t.created_at, t.updated_at,
                       u.revenue_json, u.valuation_json, u.overview_json
                FROM biz.asset_tokenomics t
                LEFT JOIN biz.asset_token_unlocks u ON u.asset_id = t.asset_id
                WHERE t.asset_id = %s
                """,
                (asset_id,),
            )
            row = cur.fetchone()
            if not row:
                return None

            # supply 安全校验：从 CMC 权威快照取基准值
            auth_supply = {}
            try:
                cur.execute(
                    """
                    SELECT q.total_supply, q.circulating_supply, q.max_supply
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = %s
                      AND q.quote_time = (SELECT MAX(quote_time) FROM src_cmc.cmc_asset_quote_snapshot)
                    """,
                    (asset_id,),
                )
                auth_row = cur.fetchone()
                if auth_row:
                    auth_supply = {
                        k: auth_row[k]
                        for k in ("total_supply", "circulating_supply", "max_supply")
                        if auth_row[k] is not None
                    }
            except (psycopg.errors.UndefinedTable, Exception):
                pass

            def _safe_supply(tok_key: str):
                """supply 字段安全取值：偏离权威值 >10 倍则用权威值覆盖。"""
                tok_val = row[tok_key]
                auth_val = auth_supply.get(tok_key)
                if auth_val is None:
                    return tok_val
                if tok_val is None:
                    return auth_val
                try:
                    tv = float(tok_val)
                    av = float(auth_val)
                    if av > 0 and (tv / av > 10 or tv / av < 0.1):
                        return auth_val  # 单位疑似错误，用权威值覆盖
                except (ValueError, TypeError, ZeroDivisionError):
                    pass
                return tok_val

            return {
                "total_supply": _safe_supply("total_supply"),
                "max_supply": _safe_supply("max_supply"),
                "circulating_supply": _safe_supply("circulating_supply"),
                "buy_tax_pct": float(row["buy_tax_pct"]) if row["buy_tax_pct"] is not None else None,
                "sell_tax_pct": float(row["sell_tax_pct"]) if row["sell_tax_pct"] is not None else None,
                "tax_info": row["tax_info"],
                "contract_renounced": row["contract_renounced"],
                "lp_locked": row["lp_locked"],
                "lp_lock_info": row["lp_lock_info"],
                "allocation": row["allocation_json"],
                "burn_info": row["burn_info"],
                "emission_schedule": row["emission_schedule"],
                "inflation_info": row["inflation_info"],
                "governance_info": row["governance_info"],
                "utility_info": row["utility_info"],
                "confidence": float(row["confidence"]) if row["confidence"] is not None else None,
                "extraction_notes": row["extraction_notes"],
                "source_urls": row["source_urls"],
                "chart_images": row["chart_images"],
                "created_at": str(row["created_at"]) if row["created_at"] else None,
                "updated_at": str(row["updated_at"]) if row["updated_at"] else None,
                "revenue": row["revenue_json"] or {},
                "valuation": row["valuation_json"] or {},
                "overview": row["overview_json"] or {},
            }


# ── 代币基本面统一事实源（工单 SSOT-001）────────────────────────────────────
# 病根：改造前基本面有 4 个组装点且口径漂移——
#   ① get_asset_tokenomics()（本函数上方）字段最全，但没有逐字段来源/时点；
#   ② generate_research_thesis 的 inline _fund 只吃 lp_locked / contract_renounced /
#      buy_tax_pct / sell_tax_pct，导致库里已有的 分配/销毁/排放/通胀/治理/用途
#      从未进入投研结论主线；
#   ③ 解锁测算 prompt 另起一套 raw SQL 吃 10 个字段，并复制了一份 CMC supply 校验；
#   ④ 页面各自渲染一个子集，且 research.html 对长文本做 slice(0,120) 截断。
# 本函数让三端消费同一份基本面，并给每个字段挂 来源/时点/置信度/缺失原因，
# 使消费端能区分「没有」(not_collected) 与「没抓」(fetch_failed) 与「陈旧」(stale)。
#
# 兼容约束：内部复用 get_asset_tokenomics()，不改其签名与返回结构（另有 4 个消费点）；
# 本轮不改任何采集脚本，覆盖率问题另开工单。

FUND_MISSING_NOT_COLLECTED = "not_collected"
FUND_MISSING_FETCH_FAILED = "fetch_failed"
FUND_MISSING_STALE = "stale"

# tokenomics 行的统一陈旧阈值（天）；字段级细分阈值留待后续工单
_FUND_STALE_DAYS = 180

# 三端共同消费的字段清单（顺序即页面展示顺序）
_FUND_TOKENOMICS_FIELDS = (
    "total_supply", "circulating_supply", "max_supply",
    "buy_tax_pct", "sell_tax_pct",
    "lp_locked", "contract_renounced",
    "allocation", "emission_schedule", "inflation_info",
    "burn_info", "governance_info", "utility_info",
)

# 来源标签 → 展示名（页面与日志共用，避免各写一套中文名）
FUND_SOURCE_LABELS = {
    "cmc_quote_snapshot": "CMC 快照",
    "biz.asset_tokenomics": "代币经济学库",
    "github": "GitHub",
    "defillama": "DeFiLlama",
}


def _fund_field(value, source, as_of=None, confidence=None, missing_reason=None) -> dict:
    """构造单个字段的信封。

    missing_reason 四态：
      None           有值且新鲜（唯一可正常展示的原值态）
      not_collected  行/字段缺失，从未采集
      fetch_failed   有重试留痕但仍取不到值，属采集失败
      stale          有值但 as_of 已超阈值（value 仍为原值，页面需标注陈旧）
    """
    return {
        "value": value,
        "source": source,
        "as_of": as_of,
        "confidence": confidence,
        "missing_reason": missing_reason,
    }


def _parse_ts(v):
    """容错解析时间戳（DB 返回值可能是 datetime 或 ISO 字符串）。失败返回 None。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        ts = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _is_stale(as_of, stale_days: int) -> bool:
    ts = _parse_ts(as_of)
    if ts is None:
        return False
    return (datetime.now(timezone.utc) - ts).days > stale_days


def _fetch_tokenomics_retry_meta(asset_id: int) -> dict:
    """读取提取失败留痕（next_retry_at / extract_attempts / extract_status）。

    这三列由 phase_c_extract_tokenomics.py 增量 ALTER 补齐，历史环境可能缺列，
    因此整体兜底：缺列/查询失败返回空 dict，不影响其他字段装配。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """SELECT next_retry_at, extract_attempts, extract_status
                       FROM biz.asset_tokenomics WHERE asset_id = %s""",
                    (asset_id,),
                )
                row = cur.fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


def _fetch_cmc_supply_baseline(asset_id: int) -> tuple[dict, str | None]:
    """CMC 权威 supply 基线（最新快照）。

    get_asset_tokenomics 内部已做「偏离权威值 >10 倍则覆盖」，此处只用于标注来源：
    返回的 supply 值等于 CMC 权威值时，来源记为 cmc_quote_snapshot。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT q.total_supply, q.circulating_supply, q.max_supply, q.quote_time
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = %s
                      AND q.quote_time = (SELECT MAX(quote_time) FROM src_cmc.cmc_asset_quote_snapshot)
                    """,
                    (asset_id,),
                )
                row = cur.fetchone()
        if not row:
            return {}, None
        return (
            {k: row[k] for k in ("total_supply", "circulating_supply", "max_supply")},
            str(row["quote_time"]) if row["quote_time"] else None,
        )
    except Exception:
        return {}, None


def _fetch_github_activity(asset_id: int) -> list[dict]:
    """GitHub 仓库活跃度（按资料库 github 入口 URL 匹配，最多 3 个仓库）。

    抽取自 generate_research_thesis 原有实现，供三端共用；失败返回空列表。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT owner_login, repo_name, stars_count, forks_count,
                           open_issues_count, archived, total_commits_52w,
                           contributor_count_52w, pushed_at
                    FROM biz.github_repo_activity
                    WHERE owner_login || '/' || repo_name IN (
                        SELECT DISTINCT
                            SUBSTRING(entry_url FROM 'github\\.com/([^/]+/[^/\\s#?]+)')
                        FROM biz.doc_source_entry
                        WHERE asset_id = %s
                          AND entry_type = 'github'
                          AND entry_url LIKE '%%github.com%%'
                    )
                    ORDER BY stars_count DESC NULLS LAST
                    LIMIT 3
                """, (asset_id,))
                rows = cur.fetchall()
        return [{
            "repo": f"{r['owner_login']}/{r['repo_name']}",
            "stars": r["stars_count"],
            "forks": r["forks_count"],
            "open_issues": r["open_issues_count"],
            "archived": r["archived"],
            "commits_52w": r["total_commits_52w"],
            "contributors_52w": r["contributor_count_52w"],
            "pushed_at": str(r["pushed_at"]) if r["pushed_at"] else None,
        } for r in rows]
    except Exception:
        return []


def _fetch_dl_tvl(asset_id: int) -> dict | None:
    """DeFiLlama 协议 TVL（经 core.asset_source_map 映射，取 TVL 最大的 1 条）。

    抽取自 generate_research_thesis 原有实现；失败或无映射返回 None。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT p.name, p.category, p.tvl, p.change_1d, p.change_7d, p.fetched_at
                    FROM src_dl.protocol_list p
                    JOIN core.asset_source_map asm
                      ON asm.source_code = 'dl' AND asm.source_asset_key = p.protocol_id
                    WHERE asm.asset_id = %s AND p.tvl IS NOT NULL
                    ORDER BY p.tvl DESC LIMIT 1
                """, (asset_id,))
                r = cur.fetchone()
        if not r:
            return None
        return {
            "protocol": r["name"],
            "category": r["category"],
            "tvl_usd": _to_float(r["tvl"]),
            "change_1d_pct": _to_float(r["change_1d"]),
            "change_7d_pct": _to_float(r["change_7d"]),
            "fetched_at": str(r["fetched_at"]) if r["fetched_at"] else None,
        }
    except Exception:
        return None


def fundamentals_raw_values(fund: dict | None) -> dict:
    """把 get_asset_fundamentals 的信封摊平成 {字段: 原值}（None 值不出现）。

    供 prompt 组装消费：LLM 只应看到原值，不该看到来源/时点等元信息。
    """
    fields = (fund or {}).get("fields") or {}
    return {k: v["value"] for k, v in fields.items() if v.get("value") is not None}


def get_asset_fundamentals(asset_id: int) -> dict:
    """代币基本面唯一事实源：投研 prompt / 解锁 prompt / 页面三端同源消费。

    返回 {"asset_id", "fields", "coverage", "tokenomics_row_exists",
    "extraction_notes", "source_urls", "assembled_at"}。
    tokenomics 行不存在时 fields 全部标 not_collected，不抛异常。
    """
    tok = get_asset_tokenomics(asset_id)
    tok = tok if isinstance(tok, dict) else {}
    row_exists = bool(tok)

    retry = _fetch_tokenomics_retry_meta(asset_id) if row_exists else {}
    attempts = retry.get("extract_attempts")
    # 有重试留痕且当前仍取不到值 → 判定为「采集失败」而非「未采集」
    fetch_failed = bool(
        retry.get("extract_status") in ("failed", "error")
        or (isinstance(attempts, int) and attempts > 0 and retry.get("next_retry_at") is not None)
    )

    row_conf = tok.get("confidence")
    row_as_of = tok.get("updated_at")
    row_stale = _is_stale(row_as_of, _FUND_STALE_DAYS)

    cmc_supply, cmc_time = _fetch_cmc_supply_baseline(asset_id)

    def _absent_reason() -> str:
        return FUND_MISSING_FETCH_FAILED if fetch_failed else FUND_MISSING_NOT_COLLECTED

    fields: dict[str, dict] = {}
    for key in _FUND_TOKENOMICS_FIELDS:
        raw = tok.get(key)
        has_value = raw is not None and (not isinstance(raw, (list, dict)) or len(raw) > 0)
        if not has_value:
            fields[key] = _fund_field(None, "biz.asset_tokenomics", row_as_of, row_conf,
                                      _absent_reason())
            continue
        src = "biz.asset_tokenomics"
        as_of = row_as_of
        # supply 三件套：返回的值与 CMC 权威值一致时，来源记 CMC 快照
        if cmc_supply.get(key) is not None:
            try:
                if float(raw) == float(cmc_supply[key]):
                    src = "cmc_quote_snapshot"
                    as_of = cmc_time or row_as_of
            except (TypeError, ValueError):
                pass
        fields[key] = _fund_field(raw, src, as_of, row_conf,
                                  FUND_MISSING_STALE if row_stale else None)

    repos = _fetch_github_activity(asset_id)
    fields["github"] = (
        _fund_field(repos, "github", repos[0].get("pushed_at"), None, None)
        if repos else
        _fund_field(None, "github", None, None, FUND_MISSING_NOT_COLLECTED)
    )
    tvl = _fetch_dl_tvl(asset_id)
    fields["defillama_tvl"] = (
        _fund_field(tvl, "defillama", tvl.get("fetched_at"), None, None)
        if tvl else
        _fund_field(None, "defillama", None, None, FUND_MISSING_NOT_COLLECTED)
    )

    missing = [k for k, v in fields.items() if v.get("value") is None]
    return {
        "asset_id": asset_id,
        "fields": fields,
        "coverage": {
            "present": len(fields) - len(missing),
            "total": len(fields),
            "missing": missing,
        },
        "tokenomics_row_exists": row_exists,
        "confidence": row_conf,
        "extraction_notes": tok.get("extraction_notes"),
        "source_urls": tok.get("source_urls") or [],
        "assembled_at": datetime.now(timezone.utc).isoformat(),
    }


def get_whitepaper_summary(asset_id: int) -> list[dict]:
    """获取资产的白皮书结构化摘要列表。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """
                SELECT s.id, s.doc_id, s.one_liner, s.summary_short, s.summary_long,
                       s.problem_statement, s.solution, s.core_mechanism,
                       s.key_innovations, s.tech_stack, s.token_utility,
                       s.tokenomics_notes, s.team_info, s.investors, s.funding_info,
                       s.roadmap, s.key_milestones, s.risks, s.challenges,
                       s.confidence, s.extraction_notes,
                       d.file_name, d.storage_path
                FROM biz.doc_whitepaper_summary s
                JOIN biz.doc_asset d ON d.doc_id = s.doc_id
                WHERE s.asset_id = %s
                ORDER BY s.confidence DESC NULLS LAST, s.id
                """,
                (asset_id,),
            )
            rows = cur.fetchall()
            return [
                {
                    "id": r["id"],
                    "doc_id": r["doc_id"],
                    "file_name": r["file_name"],
                    "local_url": f"/api/docs/{r['storage_path']}" if r["storage_path"] else None,
                    "one_liner": r["one_liner"],
                    "summary_short": r["summary_short"],
                    "summary_long": r["summary_long"],
                    "problem_statement": r["problem_statement"],
                    "solution": r["solution"],
                    "core_mechanism": r["core_mechanism"],
                    "key_innovations": r["key_innovations"] or [],
                    "tech_stack": r["tech_stack"] or [],
                    "token_utility": r["token_utility"],
                    "tokenomics_notes": r["tokenomics_notes"],
                    "team_info": r["team_info"],
                    "investors": r["investors"] or [],
                    "funding_info": r["funding_info"],
                    "roadmap": r["roadmap"],
                    "key_milestones": r["key_milestones"] or [],
                    "risks": r["risks"] or [],
                    "challenges": r["challenges"],
                    "confidence": float(r["confidence"]) if r["confidence"] is not None else None,
                    "extraction_notes": r["extraction_notes"],
                }
                for r in rows
            ]


def query_tokenomics(asset_id: int, force: bool = False, log=None) -> dict:
    """按需提取代币经济学数据。

    优先 tokenomics.com 结构化数据；未命中时返回 needs_url，由前端询问用户
    提供网址或改用 AI 测算。
    """
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_c_extract_tokenomics.py")
    # 单币调用始终强制覆盖：用户点「提取代币经济学」即为手动重提，
    # 否则脚本会在「已有数据」时提前 return，不输出 not_found/ok JSON，
    # 导致 _extract_json_output 解析失败。
    cmd = [sys.executable, "-u", script, "--asset-id", str(asset_id), "--force"]

    _emit("开始提取代币经济学数据（tokenomics.com 优先）...")
    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 300, log=log)

    if returncode == -1:
        return {"ok": False, "error": "代币经济学提取超时（300秒），请稍后重试"}

    data = _extract_json_output(stdout)
    if data is None:
        return {"ok": False, "error": (stdout.strip() or "无输出")[-500:]}

    if data.get("status") == "ok":
        _emit("代币经济学提取成功")
        return {"ok": True, "data": get_asset_tokenomics(asset_id) or {}}

    if data.get("status") == "not_found":
        _emit("tokenomics.com 未收录，等待用户提供网址或改用 AI 测算")
        return {
            "ok": False,
            "needs_url": True,
            "error": data.get("message", "tokenomics.com 未收录该代币"),
            "symbol": data.get("symbol"),
            "name": data.get("name"),
        }

    return {"ok": False, "error": data.get("message", "提取失败")}


def query_tokenomics_by_url(asset_id: int, url: str, log=None) -> dict:
    """按用户提供的网址抓取 tokenomics 数据（LLM 提取）。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "网址必须以 http:// 或 https:// 开头"}

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_c_extract_tokenomics.py")
    cmd = [sys.executable, "-u", script, "--asset-id", str(asset_id),
           "--url", url, "--force"]

    _emit(f"按用户提供的网址抓取 tokenomics: {url}")
    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 300, log=log)

    if returncode == -1:
        return {"ok": False, "error": "网址抓取超时（300秒）"}

    data = _extract_json_output(stdout)
    if data and data.get("status") == "ok":
        _emit("网址抓取 tokenomics 成功")
        return {"ok": True, "data": get_asset_tokenomics(asset_id) or {}}

    err = (data or {}).get("message") if data else (stdout.strip() or "无输出")
    return {"ok": False, "error": err[-500:]}


def query_tokenomics_ai(asset_id: int, log=None) -> dict:
    """用户未提供网址时，直接触发 AI 测算（文档 + LLM）。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    _emit("用户未提供网址，改用 AI 测算代币经济学（文档 + LLM）")
    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_c_extract_tokenomics.py")
    cmd = [sys.executable, "-u", script, "--asset-id", str(asset_id),
           "--ai", "--force"]

    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 600, log=log)

    if returncode == -1:
        return {"ok": False, "error": "AI 测算超时（600秒）"}

    data = _extract_json_output(stdout)
    if data and data.get("status") == "ok":
        _emit("AI 测算代币经济学成功")
        return {"ok": True, "data": get_asset_tokenomics(asset_id) or {}}

    err = (data or {}).get("message") if data else (stdout.strip() or "无输出")
    return {"ok": False, "error": err[-500:]}


def reset_deep_crawl(asset_id: int) -> dict:
    """重置指定资产的 deep_crawled_at，允许 B2 重新爬取。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE biz.doc_source_entry SET deep_crawled_at = NULL WHERE asset_id = %s AND deep_crawled_at IS NOT NULL",
                (asset_id,),
            )
            affected = cur.rowcount
    return {"affected": affected}


def reset_full_crawl(asset_id: int) -> dict:
    """完整重新爬取前置清理：
    1. 删除该资产所有爬取来源链接（deep_crawl / spa_browser_crawl），
       仅保留 API 来源的种子链接（cmc/cg/dl/dexscreener/binance/manual）。
    2. 重置剩余种子链接的 deep_crawled_at / needs_browser / spa_retry_count，
       允许 B2 从第一层重新爬取，并让 B3 重新尝试渲染 SPA 页面。
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM biz.doc_source_entry WHERE asset_id = %s "
                "AND (discovered_from LIKE %s OR discovered_from LIKE %s)",
                (asset_id, "deep_crawl:%", "spa_browser_crawl:%"),
            )
            deleted = cur.rowcount

            cur.execute(
                "UPDATE biz.doc_source_entry SET deep_crawled_at = NULL, needs_browser = FALSE, "
                "spa_retry_count = 0, spa_crawled_at = NULL "
                "WHERE asset_id = %s AND deep_crawled_at IS NOT NULL",
                (asset_id,),
            )
            reset = cur.rowcount
        conn.commit()
    return {"deleted_crawl_links": deleted, "reset_seed_links": reset}


def add_manual_entry(asset_id: int, entry_url: str) -> dict:
    """手动为资产添加一个文档入口（官网链接）。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO biz.doc_source_entry (
                    entity_type, asset_id, source_code, entry_type, entry_url,
                    discovered_from, is_primary, updated_at
                ) VALUES (
                    'asset', %s, 'manual', 'official_website', %s,
                    'manual_input', TRUE, NOW()
                )
                ON CONFLICT (entity_type, COALESCE(asset_id, -1), COALESCE(protocol_id, -1), entry_url) DO NOTHING
                RETURNING entry_id
                """,
                (asset_id, entry_url),
            )
            row = cur.fetchone()
        conn.commit()
    return {"entry_id": row[0] if row else None, "url": entry_url}


# doc_source_entry 允许的 entry_type（对齐 taxonomy.SOURCE_TYPES 与数据库 CHECK 约束）
VALID_ENTRY_TYPES = {
    "official_website", "docs", "docs_portal", "whitepaper_page",
    "github", "medium", "announcement", "twitter", "telegram",
    "reddit", "facebook", "explorer", "social", "other",
}


def update_entry_type(entry_id: int, entry_type: str) -> dict:
    """修改某条 doc_source_entry 的来源类型（entry_type）。"""
    if entry_type not in VALID_ENTRY_TYPES:
        return {"ok": False, "error": f"非法 entry_type: {entry_type}"}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE biz.doc_source_entry SET entry_type = %s, updated_at = NOW() WHERE entry_id = %s",
                (entry_type, entry_id),
            )
            affected = cur.rowcount
    if affected == 0:
        return {"ok": False, "error": "条目不存在"}
    return {"ok": True, "affected": affected, "entry_type": entry_type}


def _extract_url_title(url: str) -> str:
    """从 URL 路径最后一段提取粗略标题（供 AI 分类参考）。"""
    from urllib.parse import urlparse, unquote

    path = unquote(urlparse(url).path)
    name = path.rsplit("/", 1)[-1] if "/" in path else path
    if "." in name:
        name = name.rsplit(".", 1)[0]
    return name.replace("-", " ").replace("_", " ").strip()[:200]


def ai_classify_asset(asset_id: int, log=None) -> dict:
    """对单个资产的「未精确分类」链接做 AI 内容主题分类。

    范围：classify_method='default'（content_topics=['other']，规则/元数据未判出）的
    doc_source_entry。抓正文后用 LLM 判 content_topics，回写 classify_method='ai_content'。
    """

    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    from crypto_research.config import get_settings
    from crypto_research.clients.llm_client import LLMClient

    settings = get_settings(require_database=True)
    llm = LLMClient(settings, rpm=30)
    if not llm.is_available():
        return {"ok": False, "error": "未配置 LLM（OPENAI_API_KEY / ARK_*），无法做 AI 精确分类"}

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """
                SELECT entry_id, entry_url
                FROM biz.doc_source_entry
                WHERE asset_id = %s AND entity_type = 'asset'
                  AND classify_method = 'default'
                ORDER BY entry_id
                """,
                (asset_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]

    if not rows:
        _emit("[AI精确分类] 该币无待分类链接（classify_method=default）")
        return {"ok": True, "data": {"total": 0, "classified": 0, "failed": 0}}

    _emit(f"[AI精确分类] 待分类 {len(rows)} 条")

    items = []
    texts = []
    for r in rows:
        text = _fetch_url_text(r["entry_url"])
        texts.append(text)
        items.append({
            "entry_id": str(r["entry_id"]),
            "url": r["entry_url"],
            "title": _extract_url_title(r["entry_url"]),
            "text": text,
        })
        _emit(f"[AI精确分类] 抓正文 {len(text)} 字: {r['entry_url'][:80]}")

    results = llm.batch_classify_content_topics(items)

    classified = 0
    failed = 0
    no_content = 0
    for r, t, res in zip(rows, texts, results):
        if not t:
            # 无正文（JS 渲染/反爬）：不靠 URL 硬猜，标 needs_browser 交 SPA 爬取重抓
            no_content += 1
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE biz.doc_source_entry
                        SET classify_method = 'ai_failed', classify_error = '无正文（JS渲染/反爬）',
                            classify_reason = NULL, needs_browser = TRUE
                        WHERE entry_id = %s
                        """,
                        (r["entry_id"],),
                    )
            _emit(f"[AI精确分类] 无正文: {r['entry_url'][:60]} (标 needs_browser)")
            continue
        topics = res.get("content_topics") or []
        conf = float(res.get("confidence") or 0.0)
        reason = (res.get("reason") or "").strip()
        if topics and conf > 0:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE biz.doc_source_entry
                        SET content_topics = %s, classify_method = 'ai_content',
                            classify_confidence = %s, classify_reason = %s, classify_error = NULL
                        WHERE entry_id = %s
                        """,
                        (topics, conf, reason, r["entry_id"]),
                    )
            classified += 1
            _emit(f"[AI精确分类] {r['entry_url'][:60]} -> {topics} (conf={conf:.2f})")
        else:
            failed += 1
            _emit(f"[AI精确分类] 失败: {r['entry_url'][:60]} ({reason or '无结果'})")

    return {"ok": True, "data": {"total": len(rows), "classified": classified, "failed": failed, "no_content": no_content}}


# ── DexScreener 辅助添加 ──


def search_dexscreener(query: str) -> list[dict]:
    """搜索 DexScreener，返回去重后的代币列表。"""
    url = f"https://api.dexscreener.com/latest/dex/search?q={urllib.parse.quote(query)}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        return []

    pairs = data.get("pairs") or []
    if not pairs:
        return []

    # 按 baseToken.address 去重，保留流动性最高的 pair
    seen = {}
    for p in pairs:
        bt = p.get("baseToken") or {}
        addr = (bt.get("address") or "").lower()
        if not addr:
            continue
        liq = float(p.get("liquidity", {}).get("usd", 0) or 0)
        if addr not in seen or liq > seen[addr]["liquidity_usd"]:
            info = p.get("info") or {}
            websites = []
            socials = []
            for w in info.get("websites") or []:
                if w.get("url"):
                    websites.append({"label": w.get("label", ""), "url": w["url"]})
            for s in info.get("socials") or []:
                if s.get("url"):
                    socials.append({"type": s.get("type", ""), "url": s["url"]})

            seen[addr] = {
                "name": bt.get("name", ""),
                "symbol": bt.get("symbol", ""),
                "address": addr,
                "chain_id": p.get("chainId", ""),
                "dex_id": p.get("dexId", ""),
                "price_usd": p.get("priceUsd", ""),
                "liquidity_usd": liq,
                "fdv": p.get("fdv", 0),
                "volume_24h": float(p.get("volume", {}).get("h24", 0) or 0),
                "dex_url": p.get("url", ""),
                "websites": websites,
                "socials": socials,
            }

    # 按流动性降序排列
    results = sorted(seen.values(), key=lambda x: x["liquidity_usd"], reverse=True)
    return results[:10]


def create_asset_with_links(
    symbol: str,
    name: str,
    asset_type: str = "token",
    links: list[dict] | None = None,
) -> dict:
    """创建资产并批量添加文档链接。

    links 格式: [{"entry_type": "official_website", "entry_url": "https://..."}, ...]
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            # 检查是否已存在同名代币
            cur.execute(
                "SELECT asset_id FROM core.asset WHERE canonical_symbol = %s AND canonical_name = %s",
                (symbol.upper(), name),
            )
            existing = cur.fetchone()
            if existing:
                return {"asset_id": existing[0], "created": False, "message": "资产已存在"}

            cur.execute(
                """INSERT INTO core.asset (canonical_symbol, canonical_name, asset_type, status)
                   VALUES (%s, %s, %s, 'active')
                   RETURNING asset_id""",
                (symbol.upper(), name, asset_type),
            )
            asset_id = cur.fetchone()[0]

            # 添加文档链接
            entry_count = 0
            if links:
                for link in links:
                    entry_type = link.get("entry_type", "official_website")
                    entry_url = link.get("entry_url", "").strip()
                    if not entry_url or not entry_url.startswith("http"):
                        continue
                    if entry_type not in (
                        "official_website", "docs", "github", "medium",
                        "docs_portal", "whitepaper_page", "other",
                    ):
                        entry_type = "other"
                    cur.execute(
                        """INSERT INTO biz.doc_source_entry (
                               entity_type, asset_id, source_code, entry_type, entry_url,
                               discovered_from, is_primary, updated_at
                           ) VALUES (
                               'asset', %s, 'manual', %s, %s,
                               'dexscreener', FALSE, NOW()
                           )
                           ON CONFLICT (entity_type, COALESCE(asset_id, -1), COALESCE(protocol_id, -1), entry_url)
                           DO NOTHING""",
                        (asset_id, entry_type, entry_url),
                    )
                    if cur.rowcount:
                        entry_count += 1

        conn.commit()
    return {
        "asset_id": asset_id,
        "created": True,
        "entry_count": entry_count,
        "symbol": symbol.upper(),
        "name": name,
    }


# ── NotebookLM 投研精选 ──


def get_notebooklm_links(asset_id: int) -> dict:
    """获取已缓存的 NotebookLM 精选链接。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT entry_url FROM biz.doc_source_notebooklm WHERE asset_id = %s ORDER BY ai_rank",
                (asset_id,),
            )
            urls = [r["entry_url"] for r in cur.fetchall()]
    return {"ok": True, "asset_id": asset_id, "count": len(urls), "urls": urls}


def curate_notebooklm(asset_id: int, force: bool = False, log=None) -> dict:
    """触发 NotebookLM 精选生成（配额粗筛 + AI 排序）。"""

    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "curate_notebooklm.py")
    script_dir = str(scripts_bin)
    cmd = [
        sys.executable, "-u", script,
        "--asset-id", str(asset_id),
        "--top-n", "50",
    ]
    if force:
        cmd.append("--force")

    _emit(f"[NotebookLM] 开始精选: asset {asset_id}")
    _emit(f"[NotebookLM] 执行: {' '.join(cmd)}")
    output, returncode = _run_with_log(cmd, script_dir, 180, log=log)

    if returncode == -1:
        return {"ok": False, "error": "NotebookLM 精选超时（180秒）"}

    json_line = _extract_json_output(output)
    if json_line:
        urls = json_line.get("urls") or []
        count = json_line.get("count") if json_line.get("count") is not None else len(urls)
        _emit(f"[NotebookLM] 精选完成: status={json_line.get('status')}, 链接数={count}")
        return {"ok": True, "data": json_line}

    err = _extract_chain_error(output, "", returncode) or f"exit code {returncode}"
    return {"ok": False, "error": err[:500]}


# ── 一键投研（NotebookLM 风格） ──


def _ensure_research_tables(conn) -> None:
    """确保一键投研笔记本相关表存在（新环境自动建表）。"""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.research_notebook (
                notebook_id    SERIAL PRIMARY KEY,
                asset_id       INTEGER NOT NULL,
                title          TEXT NOT NULL DEFAULT '',
                snapshot_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
                missing_json   JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_research_notebook_asset UNIQUE (asset_id),
                CONSTRAINT fk_research_notebook_asset
                    FOREIGN KEY (asset_id) REFERENCES core.asset(asset_id)
                    ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.research_message (
                message_id     SERIAL PRIMARY KEY,
                notebook_id    INTEGER NOT NULL,
                role           TEXT NOT NULL,
                content        TEXT NOT NULL,
                citations_json JSONB,
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT fk_research_message_notebook
                    FOREIGN KEY (notebook_id) REFERENCES biz.research_notebook(notebook_id)
                    ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_research_message_notebook
                ON biz.research_message (notebook_id, created_at)
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.research_thesis (
                thesis_id         SERIAL PRIMARY KEY,
                asset_id          INTEGER NOT NULL,
                stance            TEXT NOT NULL,            -- bullish / bearish / neutral
                conviction        TEXT NOT NULL DEFAULT 'medium',  -- high / medium / low
                thesis_json       JSONB NOT NULL DEFAULT '[]'::jsonb,  -- 核心论点列表（带引用）
                key_metrics_json  JSONB,                    -- 关键指标快照
                risks_json        JSONB,                    -- 风险点列表
                catalysts_json    JSONB,                    -- 催化剂 + 时间点
                source_notebook_id INTEGER REFERENCES biz.research_notebook(notebook_id) ON DELETE SET NULL,
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT fk_research_thesis_asset
                    FOREIGN KEY (asset_id) REFERENCES core.asset(asset_id)
                    ON DELETE CASCADE,
                CONSTRAINT uq_research_thesis_asset_notebook
                    UNIQUE (asset_id, source_notebook_id)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_research_thesis_asset
                ON biz.research_thesis (asset_id, updated_at DESC)
        """)
        # 审计 §4.2 #6/#15（2026-09-26）：
        #   sources_json  —— 生成时刻「带编号的来源清单」快照。旧实现只存裸数字 citations，
        #                    读取时却用另一份来源列表（snapshot["sources"]）解引用，导致
        #                    citation.index 与 sources 数组错位（引用指向错误来源）。
        #   analysis_json —— 生成时刻的证据分级 / 确定性拆解 / 证伪条件快照，供版本 diff。
        cur.execute("""
            ALTER TABLE biz.research_thesis
                ADD COLUMN IF NOT EXISTS sources_json JSONB,
                ADD COLUMN IF NOT EXISTS analysis_json JSONB
        """)
        # 审计 §4.2 #15：结论版本化留痕。主表按 (asset_id, notebook) 只保留最新一条，
        # 历史版本落到 append-only 表，可 diff stance / conviction / 关键数值。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.research_thesis_version (
                version_id        SERIAL PRIMARY KEY,
                thesis_id         INTEGER,
                asset_id          INTEGER NOT NULL,
                stance            TEXT,
                conviction        TEXT,
                key_metrics_json  JSONB,
                determinism_score NUMERIC(5,1),
                determinism_tier  TEXT,
                inferred_ratio    NUMERIC(5,4),
                payload_json      JSONB,
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_research_thesis_version_asset
                ON biz.research_thesis_version (asset_id, created_at DESC)
        """)
        # P4（2026-09-27）：投研结论前向跟踪表（方案 §1.3/§5）。同一份 DDL 亦落
        # scripts/migrations/fix_072_thesis_forward_track.sql，此处保证容器内自愈。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.thesis_forward_track (
                track_id        SERIAL PRIMARY KEY,
                thesis_id       INTEGER,
                asset_id        INTEGER NOT NULL,
                as_of           DATE NOT NULL,
                tier_s_score    NUMERIC(5,1),
                tier_m_score    NUMERIC(5,1),
                tier_l_evaluable BOOLEAN,
                gate_s_open     BOOLEAN,
                gate_m_open     BOOLEAN,
                price_at        NUMERIC,
                ret_t7_pct      NUMERIC,
                ret_t30_pct     NUMERIC,
                ret_t90_pct     NUMERIC,
                filled_at       TIMESTAMPTZ,
                CONSTRAINT uq_thesis_forward UNIQUE (asset_id, as_of)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_thesis_forward_due
                ON biz.thesis_forward_track (as_of) WHERE filled_at IS NULL
        """)
    # 项目教训（sync_unlock_events_from_json.py）：DDL 取 AccessExclusiveLock 后
    # 若不立即 commit，会阻塞被建表/被 ALTER 表的所有读操作（曾达 15 分钟以上）。
    conn.commit()


def _build_doc_sources(doc_source_entries, research_urls, doc_assets, notebooklm_urls) -> list[dict]:
    """把各来源的文档链接合并去重成统一资料清单。"""
    sources = []
    seen = set()

    def _add(entry_type: str, url, title=None, topics=None):
        url = (url or "").strip()
        if not url or url in seen:
            return
        seen.add(url)
        sources.append({"type": entry_type, "url": url, "title": title or url,
                        "topics": list(topics or [])})

    for e in doc_source_entries:
        _add(e["entry_type"], e["url"], topics=e.get("content_topics"))
    for r in research_urls:
        _add(r.get("category") or "research", r["url"], title=r.get("doc_type") or None,
             topics=r.get("content_topics"))
    for d in doc_assets:
        _add("doc_file", d.get("source_url") or d.get("resolved_url"),
             title=d.get("file_name") or d.get("doc_type"), topics=d.get("content_topics"))
        if d.get("resolved_url") and d.get("resolved_url") != d.get("source_url"):
            _add("doc_file", d["resolved_url"], title=d.get("file_name") or d.get("doc_type"),
                 topics=d.get("content_topics"))
    for u in notebooklm_urls:
        _add("notebooklm", u)
    return sources


def get_asset_raises(asset_id: int) -> list[dict]:
    """读取已落库的融资轮次（团队/VC 投资人结构化数据，只读）。"""
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT protocol_name, round, raise_date, amount,
                           lead_investors, other_investors, valuation
                    FROM biz.asset_raises
                    WHERE asset_id = %s
                    ORDER BY raise_date
                    """,
                    (asset_id,),
                )
                return [dict(r) for r in cur.fetchall()]
    except psycopg.errors.UndefinedTable:
        return []


def get_asset_exchanges(asset_id: int) -> list[dict]:
    """读取 CMC 交易对快照，作为交易所上线信息的结构化来源（只读）。"""
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT DISTINCT mp.exchange_name, mp.market_pair,
                           mp.pair_base_symbol, mp.pair_quote_symbol
                    FROM src_cmc.cmc_market_pair_snapshot mp
                    INNER JOIN core.asset_source_map asm
                      ON asm.source_code = 'cmc' AND asm.source_asset_key = mp.cmc_id::text
                    WHERE asm.asset_id = %s
                    ORDER BY mp.exchange_name
                    """,
                    (asset_id,),
                )
                return [dict(r) for r in cur.fetchall()]
    except psycopg.errors.UndefinedTable:
        return []


def _collect_asset_snapshot(asset_id: int) -> dict | None:
    """收集一个代币的全部投研资料快照（文档入口/文件/精选/结构化数据/合约）。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT canonical_symbol, canonical_name, asset_type, primary_sector FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset = cur.fetchone()
            if not asset:
                return None

            cur.execute("""
                SELECT entry_id, source_code, entry_type, entry_url, discovered_from, is_primary, content_topics, published_at
                FROM biz.doc_source_entry
                WHERE asset_id = %s AND entity_type = 'asset'
                ORDER BY
                    CASE entry_type
                        WHEN 'whitepaper_page' THEN 1
                        WHEN 'official_website' THEN 2
                        WHEN 'docs' THEN 3
                        WHEN 'docs_portal' THEN 4
                        WHEN 'github' THEN 5
                        WHEN 'medium' THEN 6
                        ELSE 7
                    END, published_at DESC NULLS LAST, entry_id
            """, (asset_id,))
            doc_source_entries = [
                {
                    "entry_id": r["entry_id"],
                    "source": r["source_code"],
                    "entry_type": r["entry_type"],
                    "url": r["entry_url"],
                    "discovered_from": r["discovered_from"],
                    "is_primary": bool(r["is_primary"]),
                    "content_topics": r["content_topics"] or [],
                    "published_at": str(r["published_at"]) if r["published_at"] else None,
                }
                for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT doc_id, doc_type, source_url, resolved_url, file_name, mime_type,
                       storage_path, parse_status, content_topics
                FROM biz.doc_asset WHERE asset_id = %s
                ORDER BY CASE doc_type WHEN 'whitepaper' THEN 1 WHEN 'tokenomics' THEN 2 WHEN 'audit' THEN 3 ELSE 4 END, doc_id
            """, (asset_id,))
            doc_assets = [
                {
                    "doc_id": r["doc_id"],
                    "doc_type": r["doc_type"],
                    "source_url": r["source_url"],
                    "resolved_url": r["resolved_url"],
                    "file_name": r["file_name"],
                    "mime_type": r["mime_type"],
                    "storage_path": r["storage_path"],
                    "local_url": f"/api/docs/{r['storage_path']}" if r["storage_path"] else None,
                    "parse_status": r["parse_status"],
                    "content_topics": r["content_topics"] or [],
                }
                for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT url_id, url, category, doc_type, relevance_score, ai_reason, is_selected, content_topics
                FROM biz.research_url WHERE asset_id = %s
                ORDER BY is_selected DESC, relevance_score DESC NULLS LAST, url_id
            """, (asset_id,))
            research_urls = [
                {
                    "url_id": r["url_id"],
                    "url": r["url"],
                    "category": r["category"],
                    "doc_type": r["doc_type"],
                    "relevance_score": float(r["relevance_score"]) if r["relevance_score"] is not None else None,
                    "ai_reason": r["ai_reason"],
                    "is_selected": bool(r["is_selected"]),
                    "content_topics": r["content_topics"] or [],
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                "SELECT entry_url FROM biz.doc_source_notebooklm WHERE asset_id = %s ORDER BY ai_rank",
                (asset_id,),
            )
            notebooklm_urls = [r["entry_url"] for r in cur.fetchall()]

            cur.execute("""
                SELECT chain, contract_address, decimals, is_primary
                FROM core.asset_contract WHERE asset_id = %s
                ORDER BY is_primary DESC, chain
            """, (asset_id,))
            contracts = [
                {
                    "chain": r["chain"],
                    "contract_address": r["contract_address"],
                    "decimals": r["decimals"],
                    "is_primary": bool(r["is_primary"]),
                }
                for r in cur.fetchall()
            ]

    # 结构化数据（复用现有只读查询；缺失返回 None / 空结构）
    tokenomics = get_asset_tokenomics(asset_id)
    onchain = get_onchain_holder_snapshot(asset_id)
    social = get_asset_social_heat(asset_id)
    unlocks = get_asset_unlocks(asset_id)
    raises = get_asset_raises(asset_id)
    exchanges = get_asset_exchanges(asset_id)

    sources = _build_doc_sources(doc_source_entries, research_urls, doc_assets, notebooklm_urls)

    return {
        "asset_id": asset_id,
        "symbol": asset["canonical_symbol"],
        "name": asset["canonical_name"],
        "type": asset["asset_type"],
        "sector": asset["primary_sector"] or "other",
        "sources": sources,
        "structured": {
            "tokenomics": tokenomics,
            "onchain": onchain,
            "social": social,
            "unlocks": unlocks,
            "contracts": contracts,
            "raises": raises,
            "exchanges": exchanges,
        },
        "counts": {
            "doc_source_entries": len(doc_source_entries),
            "doc_assets": len(doc_assets),
            "research_urls": len(research_urls),
            "contracts": len(contracts),
            "doc_source_entry_types": [e["entry_type"] for e in doc_source_entries],
            "doc_asset_types": [d["doc_type"] for d in doc_assets],
            "research_categories": [r["category"] for r in research_urls],
        },
    }


# 完整投研资料类型清单（key 为后端唯一标识，label 为 UI 显示名，description 为说明）。
RESEARCH_MATERIAL_TYPES = [
    {"key": "official_website", "label": "官网", "description": "项目官方网站"},
    {"key": "whitepaper_docs", "label": "白皮书 / 文档", "description": "白皮书、官方技术文档、Gitbook"},
    {"key": "github_repo", "label": "GitHub仓库", "description": "合约、前端、SDK开源代码仓库"},
    {"key": "audit_report", "label": "审计报告", "description": "第三方安全审计PDF/链接，包含二次审计"},
    {"key": "tokenomics", "label": "代币经济学", "description": "代币分配、总供应量、通胀模型文档"},
    {"key": "onchain_holder_data", "label": "链上持仓数据", "description": "大户持仓、持有者分布、Top Holder"},
    {"key": "social_heat", "label": "社交热度", "description": "X、Discord、TG粉丝数量、活跃度指标"},
    {"key": "token_unlock_data", "label": "代币解锁数据", "description": "解锁时间表、TGE后释放、vesting资料"},
    {"key": "contract_address", "label": "合约地址", "description": "代币合约、代理合约，区分多链地址"},
    {"key": "tge_ido_info", "label": "TGE & IDO信息", "description": "TGE日期，IDO平台，公募/私募价格，轮次信息"},
    {"key": "lp_liquidity_info", "label": "LP流动性信息", "description": "LP合约地址、流动性锁仓、DEX交易对、深度"},
    {"key": "treasury_multisig", "label": "国库&多签钱包", "description": "国库地址、多签配置、国库资产与历史转账"},
    {"key": "team_vc", "label": "团队 & VC投资人资料", "description": "核心团队背景、投资机构、融资轮次记录"},
    {"key": "roadmap", "label": "Roadmap路线图", "description": "官方路线图，已完成/待完成里程碑"},
    {"key": "dao_governance", "label": "治理DAO资料", "description": "治理页面、提案记录、投票权重规则"},
    {"key": "bug_bounty", "label": "漏洞披露 & BugBounty", "description": "赏金计划，历史漏洞披露记录"},
    {"key": "exchange_listing", "label": "交易所上线信息", "description": "CEX、DEX上线交易对列表"},
    {"key": "competitor_material", "label": "竞品对比资料", "description": "同赛道竞品项目链接，用于横向投研对比"},
    {"key": "major_event_announcement", "label": "重大公告&事件", "description": "合约迁移、升级、品牌更名、风险公告"},
    {"key": "third_party_rating", "label": "第三方评级资料", "description": "DefiLlama、Tokenomist等第三方页面链接"},
    {"key": "onchain_abnormal_event", "label": "链上异常事件记录", "description": "大额异常转账、攻击事件、链上风险事件资料"},
]

# 审计 §4.2 #12（2026-09-26）：空态卡片必须回答「缺什么 → 影响哪个结论维度 →
# 补上后确定性分能提升多少」。key → (影响维度, 影响说明, 确定性增益权重分)。
_MATERIAL_IMPACT = {
    "onchain_holder_data": ("supply", "筹码集中度、鲸鱼抛压", 8),
    "token_unlock_data": ("supply", "解锁抛压与供给冲击", 7),
    "social_heat": ("sentiment", "情绪热度与拥挤度", 6),
    "audit_report": ("risks", "合约安全风险", 5),
    "lp_liquidity_info": ("risks", "深度与撤池风险", 5),
    "bug_bounty": ("risks", "安全披露与赏金覆盖", 4),
    "dao_governance": ("catalyst", "治理去中心度", 3),
    "github_repo": ("catalyst", "开发活跃度", 3),
    "tokenomics": ("valuation", "供应量口径与估值锚", 5),
    "third_party_rating": ("valuation", "TVL/收入等基本面锚", 6),
    "whitepaper_docs": ("valuation", "项目基本面", 4),
    "roadmap": ("catalyst", "里程碑兑现节奏", 3),
}

# 后 12 类资料类型 → content_topics 内容主题的精确映射（取代早期基于 URL/标题的关键词猜测）。
_MATERIAL_TOPIC_MAP = {
    "tge_ido_info": ("tge_ido",),
    "lp_liquidity_info": ("lp_liquidity",),
    "treasury_multisig": ("treasury_multisig",),
    "team_vc": ("team_vc",),
    "roadmap": ("roadmap",),
    "dao_governance": ("dao_governance",),
    "bug_bounty": ("bug_bounty",),
    "exchange_listing": ("exchange_listing",),
    "competitor_material": ("competitor",),
    "major_event_announcement": ("major_event", "announcement"),
    "third_party_rating": ("third_party_rating",),
    "onchain_abnormal_event": ("onchain_abnormal",),
}


def _collect_material_links(sources: list[dict]) -> dict[str, list[dict]]:
    """把引用来源按投研资料类型分组，供投研页「资料完整性」清单点击展开查看链接。

    前 5 类（官网/文档/GitHub/审计/代币经济学）用来源类型 + 内容主题匹配；
    后 12 类复用 _MATERIAL_TOPIC_MAP 的内容主题映射。无 url 的（结构化数据）不纳入。
    """
    links: dict[str, list[dict]] = {}

    def _add(key: str, s: dict):
        url = s.get("url")
        if not url:
            return
        links.setdefault(key, []).append({
            "title": s.get("title") or url,
            "url": url,
        })

    for s in sources:
        topics = set(s.get("topics") or [])
        stype = s.get("type") or ""

        if stype == "official_website":
            _add("official_website", s)
        if stype in {"whitepaper_page", "docs", "docs_portal"} or topics & {"whitepaper", "docs", "tokenomics"}:
            _add("whitepaper_docs", s)
        if stype == "github":
            _add("github_repo", s)
        if "audit" in topics:
            _add("audit_report", s)
        if "tokenomics" in topics:
            _add("tokenomics", s)
        for key, wanted in _MATERIAL_TOPIC_MAP.items():
            if set(wanted) & topics:
                _add(key, s)

    return links


def _augment_structured_links(items: list[dict], structured: dict) -> None:
    """为结构化数据类型补充摘要条目（无 doc_source_entry 链接时）。

    合约地址 → 生成区块浏览器链接
    链上持仓 → 展示持有者数/Top10 集中度 + 区块浏览器 holder 页
    社交热度 → 展示评分 + X/twitter 链接（如有）
    代币经济学 → 展示流通量/总量/燃烧机制摘要
    解锁数据 → 展示未来 30 天解锁比例/事件数

    全局 try/except 兜底：单类异常不影响 notebook 整体返回。
    """
    try:
        _augment_structured_links_inner(items, structured)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(
            f"_augment_structured_links failed: {e}"
        )


def _augment_structured_links_inner(items: list[dict], structured: dict) -> None:
    if not structured:
        return

    item_map = {it["key"]: it for it in items}

    # 1. 合约地址
    it = item_map.get("contract_address")
    if it and it["present"] and not it["links"]:
        contracts = structured.get("contracts") or []
        for c in contracts:
            chain = c.get("chain") or ""
            addr = c.get("contract_address") or c.get("address") or ""
            if not addr:
                continue
            explorer_url = _chain_explorer_token_url(chain, addr)
            label = f"{chain}: {addr[:8]}…{addr[-6:]}"
            if c.get("is_primary"):
                label += "（主合约）"
            it["links"].append({
                "title": label,
                "url": explorer_url,
                "is_structured": True,
            })

    # 2. 链上持仓数据
    it = item_map.get("onchain_holder_data")
    if it and it["present"] and not it["links"]:
        onchain = structured.get("onchain") or {}
        by_chain = onchain.get("by_chain") or {}
        for chain, data in by_chain.items():
            if isinstance(data, list) and data:
                latest = data[-1] if isinstance(data[-1], dict) else {}
            elif isinstance(data, dict):
                latest = data
            else:
                latest = {}
            holders = _to_float(latest.get("total_holders"))
            top10 = _to_float(latest.get("top10_concentration"))
            parts = []
            if holders is not None:
                parts.append(f"持有者 {holders:,.0f}")
            if top10 is not None:
                parts.append(f"Top10 集中度 {top10}%")
            label = f"{chain}: " + (" / ".join(parts) if parts else "已采集")
            # 尝试生成区块浏览器 holder 页链接
            contracts = structured.get("contracts") or []
            primary = next((c for c in contracts if c.get("chain") == chain and c.get("is_primary")), None)
            url = ""
            if primary:
                url = _chain_explorer_holder_url(chain, primary.get("address", ""))
            it["links"].append({
                "title": label,
                "url": url,
                "is_structured": True,
            })

    # 3. 社交热度
    it = item_map.get("social_heat")
    if it and it["present"] and not it["links"]:
        social = structured.get("social") or {}
        score = social.get("score")
        sentiment = social.get("sentiment_score")
        parts = []
        if score is not None:
            parts.append(f"社交热度分 {score}")
        if sentiment is not None:
            parts.append(f"情绪分 {sentiment}")
        cj = social.get("community_json") or {}
        x_url = ""
        for plat in ("x", "twitter", "X"):
            if plat in cj and cj[plat].get("url"):
                x_url = cj[plat]["url"]
                break
            if plat in cj and cj[plat].get("username"):
                x_url = f"https://x.com/{cj[plat]['username']}"
                break
        label = " / ".join(parts) if parts else "已采集"
        it["links"].append({
            "title": label,
            "url": x_url,
            "is_structured": True,
        })

    # 4. 代币经济学
    it = item_map.get("tokenomics")
    if it and it["present"] and not it["links"]:
        tok = structured.get("tokenomics") or {}
        parts = []
        circ = _to_float(tok.get("circulating_supply"))
        if circ is not None:
            parts.append(f"流通量 {circ:,.0f}")
        total = _to_float(tok.get("total_supply"))
        if total is not None:
            parts.append(f"总量 {total:,.0f}")
        if tok.get("burn_info"):
            bi = tok["burn_info"]
            if isinstance(bi, dict) and bi.get("burned_pct") is not None:
                parts.append(f"已燃烧 {bi['burned_pct']}%")
            elif isinstance(bi, str):
                parts.append(f"燃烧: {bi[:30]}")
        label = " / ".join(parts) if parts else "已采集"
        it["links"].append({
            "title": label,
            "url": "",
            "is_structured": True,
        })

    # 5. 解锁数据（补充摘要，同时解决 P1-4「0事件误判为缺失」）
    it = item_map.get("token_unlock_data")
    if it and it["present"] and not it["links"]:
        unlocks = structured.get("unlocks")
        if isinstance(unlocks, dict):
            # 审计 P0-2：键名与结构化写入侧（unlock_events）对齐。原式漏了 unlock_events，
            # 恒取到空列表 → 明明有 upcoming_event 却给 note="no_upcoming_events"，
            # 与同一页面的 upcoming_events_count=1 自相矛盾。
            events = (unlocks.get("events") or unlocks.get("unlock_events")
                      or unlocks.get("unlock_events_json") or [])
            if isinstance(events, str):
                try:
                    events = json.loads(events)
                except (ValueError, TypeError):
                    events = []
            if not isinstance(events, list):
                events = []
            upcoming = [e for e in events if isinstance(e, dict) and e.get("is_upcoming")]
            if upcoming:
                next_ev = upcoming[0]
                label = f"未来 30 天 {len(upcoming)} 次解锁 · 下一次: {next_ev.get('date', '?')}"
                if next_ev.get("pct") is not None:
                    label += f"（{next_ev['pct']}%）"
            else:
                label = "已采集 · 近期无解锁事件"
                # 0 事件也是有效数据，标记 note 让前端知道不是缺失
                it["note"] = "no_upcoming_events"
            it["links"].append({
                "title": label,
                "url": "",
                "is_structured": True,
            })


def _chain_explorer_token_url(chain: str, address: str) -> str:
    """根据链名生成代币区块浏览器链接。"""
    if not address:
        return ""
    chain_l = (chain or "").lower()
    if chain_l == "solana":
        return f"https://solscan.io/token/{address}"
    if chain_l == "ethereum":
        return f"https://etherscan.io/token/{address}"
    if chain_l == "bsc" or chain_l == "bnb":
        return f"https://bscscan.com/token/{address}"
    if chain_l == "base":
        return f"https://basescan.org/token/{address}"
    if chain_l == "arbitrum":
        return f"https://arbiscan.io/token/{address}"
    if chain_l == "polygon":
        return f"https://polygonscan.com/token/{address}"
    if chain_l == "avalanche":
        return f"https://snowtrace.io/token/{address}"
    if chain_l == "optimism":
        return f"https://optimistic.etherscan.io/token/{address}"
    # 默认返回地址（无链接）
    return ""


def _chain_explorer_holder_url(chain: str, address: str) -> str:
    """根据链名生成代币持有者页面链接。"""
    if not address:
        return ""
    chain_l = (chain or "").lower()
    if chain_l == "solana":
        return f"https://solscan.io/token/{address}#holders"
    if chain_l in ("ethereum", "bsc", "bnb", "base", "arbitrum", "polygon", "avalanche", "optimism"):
        # Etherscan 系列
        base = _chain_explorer_token_url(chain, address)
        return base + "#balances" if base else ""
    return ""


def _compute_missing_materials(snapshot: dict) -> list[dict]:
    """按完整投研清单判断每类资料的收集状态。

    前 9 类用结构化数据/来源类型精确判定；后 12 类用 content_topics
    内容主题精确判定（不再依赖 URL/标题关键词猜测）。

    全局 try/except 兜底：异常时返回空列表，不让 notebook 500。
    """
    try:
        return _compute_missing_materials_inner(snapshot)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(
            f"_compute_missing_materials failed: {e}"
        )
        return []


def _compute_missing_materials_inner(snapshot: dict) -> list[dict]:
    counts = snapshot.get("counts") or {}
    structured = snapshot.get("structured") or {}
    entry_types = set(counts.get("doc_source_entry_types") or [])
    asset_types = set(counts.get("doc_asset_types") or [])
    sources = snapshot.get("sources") or []
    tokenomics = structured.get("tokenomics") or {}
    onchain = structured.get("onchain") or {}
    unlocks = structured.get("unlocks")

    topics: set[str] = set()
    for s in sources:
        for t in (s.get("topics") or []):
            topics.add(t)

    present: dict[str, bool] = {
        "official_website": "official_website" in entry_types,
        "whitepaper_docs": bool({"whitepaper_page", "docs", "docs_portal"} & entry_types)
        or bool({"whitepaper", "tokenomics", "docs"} & asset_types)
        or bool({"whitepaper", "docs"} & topics),
        "github_repo": "github" in entry_types,
        "audit_report": "audit" in asset_types or "audit" in topics,
        "tokenomics": bool(tokenomics) or "tokenomics" in asset_types,
        "onchain_holder_data": bool(onchain and onchain.get("by_chain")),
        "social_heat": bool(structured.get("social")),
        "token_unlock_data": bool(unlocks),
        "contract_address": bool(structured.get("contracts")),
    }
    for key, wanted in _MATERIAL_TOPIC_MAP.items():
        present[key] = bool(set(wanted) & topics)

    # 结构化数据补齐：融资轮次（团队/VC）、CMC 交易对（交易所上线）
    present["team_vc"] = present["team_vc"] or bool(structured.get("raises"))
    present["exchange_listing"] = present["exchange_listing"] or bool(structured.get("exchanges"))

    material_links = _collect_material_links(sources)
    # 结构化数据类型的"已收集数量"（不是文档链接数，而是数据条目数/链数等）
    structured_counts = {}
    if tokenomics:
        structured_counts["tokenomics"] = 1
    if onchain and onchain.get("by_chain"):
        structured_counts["onchain_holder_data"] = len(onchain["by_chain"])
    if structured.get("social"):
        structured_counts["social_heat"] = 1
    if unlocks:
        events = unlocks.get("events") or unlocks.get("unlock_events") or unlocks.get("unlock_events_json") or []
        structured_counts["token_unlock_data"] = len(events) if isinstance(unlocks, dict) else 1
    if structured.get("contracts"):
        structured_counts["contract_address"] = len(structured["contracts"])
    if structured.get("raises"):
        structured_counts["team_vc"] = len(structured["raises"])
    if structured.get("exchanges"):
        structured_counts["exchange_listing"] = len(structured["exchanges"])

    items = []
    for spec in RESEARCH_MATERIAL_TYPES:
        key = spec["key"]
        links = material_links.get(key, [])
        count = structured_counts.get(key, len(links))
        is_present = bool(present.get(key))
        # 审计 §4.2 #12：缺失项标注影响维度 + 补全后的确定性增益
        _dim, _desc, _gain = _MATERIAL_IMPACT.get(key, (None, spec["description"], 0))
        # 三档确定性（方案 §2.6）：资料按期限归位 + 缺失性质二分（可采集 / 长期档存在性门槛）+
        # 按档给出补全增益，让 unusable 从终点变成带箭头的指引。
        _h, _nature = _MATERIAL_HORIZON.get(key, (None, "collectable"))
        _gain_by_tier = {k: 0 for k in ("s", "m", "l")}
        if not is_present and _gain and _h in _gain_by_tier:
            _gain_by_tier[_h] = _gain
        items.append({
            "key": key,
            "label": spec["label"],
            "description": spec["description"],
            "present": is_present,
            "count": count,
            "note": "",
            "links": links,
            "impact_dimension": _dim,
            "impact_desc": _desc,
            "determinism_gain": 0 if is_present else _gain,
            "horizon": _h,
            "horizon_label": _HORIZON_LABELS.get(_h),
            "missing_nature": _nature,
            "missing_nature_label": _MISSING_NATURE_LABELS.get(_nature),
            "determinism_gain_by_tier": _gain_by_tier,
        })

    # ── 结构化数据补充摘要链接 ──
    # 合约/链上/社交/代币经济 等类型只有结构化数据、没有 doc_source_entry 链接，
    # 前端会显示「已收集(N份) 暂无链接」造成矛盾。这里从 structured 生成
    # 摘要条目（带外链或纯文本摘要），让用户点开能看到实际数据。
    _augment_structured_links(items, structured)

    # 分赛道展示：只保留该赛道需要的资料类型，无关类型隐藏。
    sector = snapshot.get("sector") or "other"
    if get_sector_visible_material_keys is not None:
        visible = get_sector_visible_material_keys(sector)
        items = [it for it in items if it["key"] in visible]

    # 分赛道排序：缺失项优先；缺失项内部按赛道主题优先级排序，
    # 让该赛道更看重的资料（如 DeFi 的审计、Meme 的交易所上线）排最前。
    if topic_priority_rank is not None:
        # 资料类型 key → 用于赛道优先级排序的代表主题（结构化数据无对应主题）
        priority_topic = {
            "official_website": None,
            "whitepaper_docs": "whitepaper",
            "github_repo": "docs",
            "audit_report": "audit",
            "tokenomics": "tokenomics",
        }
        for _k, _v in _MATERIAL_TOPIC_MAP.items():
            priority_topic[_k] = _v[0]

        def _sector_rank(item: dict) -> int:
            if item["present"]:
                return 1  # 已收集排后（保持原顺序）
            topic = priority_topic.get(item["key"])
            if topic is None:
                # 官网是一切投研基础，缺失最优先；结构化数据保持原顺序
                return -1 if item["key"] == "official_website" else 500
            return topic_priority_rank(sector, topic)

        # 稳定排序：主键 present（缺失优先），次键赛道优先级
        items = sorted(items, key=lambda it: (0 if not it["present"] else 1,
                                              _sector_rank(it)))

    return items


# ── 单币缺失补齐流水线 ──
# 缺失资料类型 key → 可自动补齐的动作集合。动作在执行时去重，按 _FILL_ACTION_ORDER 顺序串行。
_CONTENT_TOPIC_FILL = ["deep", "spa", "ai_classify"]  # 文档深爬 + SPA 兜底 + AI 正文分类

_MISSING_FILL_ACTIONS = {
    "official_website": [],                                   # 官网入口无可靠自动补，需手动
    "whitepaper_docs": ["deep", "spa", "ai_classify"],
    "github_repo": ["deep"],
    "audit_report": ["third_party", "deep", "ai_classify"],
    "tokenomics": ["tokenomics", "deep", "ai_classify"],
    "onchain_holder_data": ["holders"],
    "social_heat": ["social"],
    "token_unlock_data": ["unlocks", "deep", "ai_classify"],
    "contract_address": [],                                   # 合约地址无自动补，需手动
    "tge_ido_info": ["raises", "ai_classify"],
    "lp_liquidity_info": _CONTENT_TOPIC_FILL,
    "treasury_multisig": _CONTENT_TOPIC_FILL,
    "team_vc": ["raises", "deep", "ai_classify"],
    "roadmap": _CONTENT_TOPIC_FILL,
    "dao_governance": _CONTENT_TOPIC_FILL,
    "bug_bounty": ["third_party", "deep", "ai_classify"],
    "exchange_listing": _CONTENT_TOPIC_FILL,
    "competitor_material": ["ai_classify"],
    "major_event_announcement": _CONTENT_TOPIC_FILL,
    "third_party_rating": ["third_party"],
    "onchain_abnormal_event": ["hacks"],
}

# 动作执行顺序（依赖关系：先爬文档，再第三方/TGE/异常，最后 AI 分类；结构化数据独立置后）
_FILL_ACTION_ORDER = [
    "deep", "spa", "third_party", "raises", "hacks", "ai_classify",
    "tokenomics", "holders", "social", "unlocks",
]

# 脚本动作：key -> (脚本名, 额外参数, 超时秒)
_FILL_SCRIPT_ACTIONS = {
    "deep": ("phase_b2_deep_doc_discovery.py", ["--limit", "50", "--workers", "1", "--timeout", "15"], 300),
    "spa": ("phase_b2_spa_browser_crawl.py", ["--limit", "20", "--concurrency", "1"], 300),
    "third_party": ("phase_b2_third_party.py", ["--timeout", "20"], 180),
    "raises": ("phase_b2_third_party_raises.py", ["--timeout", "20"], 180),
    "hacks": ("phase_b2_third_party_hacks.py", ["--timeout", "20"], 180),
}


def _fill_result_ok(result) -> bool:
    """宽松判断结构化补齐函数返回是否成功（兼容 ok / status 两种字段约定）。"""
    if not isinstance(result, dict):
        return False
    if "ok" in result:
        return bool(result["ok"])
    return result.get("status") == "ok"


def _run_fill_action(action: str, asset_id: int, log=None) -> tuple[bool, str]:
    """执行单个补齐动作，返回 (是否成功, 说明)。"""
    if action in _FILL_SCRIPT_ACTIONS:
        script, extra_args, timeout = _FILL_SCRIPT_ACTIONS[action]
        bin_dir = _get_scripts_bin()
        cmd = [sys.executable, "-u", str(bin_dir / script), "--asset-id", str(asset_id)] + extra_args
        if log:
            log("$ " + " ".join(cmd))
        _, returncode = _run_with_log(cmd, str(bin_dir), timeout, log=log)
        return returncode == 0, ("ok" if returncode == 0 else f"exit {returncode}")

    if action == "ai_classify":
        result = ai_classify_asset(asset_id, log=log)
        return _fill_result_ok(result), (result.get("error") or "ok") if isinstance(result, dict) else "ok"

    if action == "tokenomics":
        result = query_tokenomics_ai(asset_id, log=log)
        return _fill_result_ok(result), (result.get("error") or "ok") if isinstance(result, dict) else "ok"

    if action == "holders":
        result = query_onchain_data(asset_id, force=True, log=log)
        return _fill_result_ok(result), (result.get("error") or "ok") if isinstance(result, dict) else "ok"

    if action == "social":
        result = query_social_heat(asset_id, force=True, log=log)
        return _fill_result_ok(result), (result.get("error") or "ok") if isinstance(result, dict) else "ok"

    if action == "unlocks":
        result = query_unlocks_ai(asset_id, log=log)
        return _fill_result_ok(result), (result.get("error") or "ok") if isinstance(result, dict) else "ok"

    return False, f"unknown action: {action}"


def fill_missing_materials(asset_id: int, log=None) -> dict:
    """一键补齐单个代币缺失的投研资料。

    流程：采集当前快照 → 计算缺失清单 → 按缺失项映射动作 → 串行执行 →
    重新采集快照对比，返回补齐前后缺失变化。单个动作失败不中断整体。
    """

    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    snapshot = _collect_asset_snapshot(asset_id)
    if not snapshot:
        return {"ok": False, "error": "资产不存在"}

    materials = _compute_missing_materials(snapshot)
    before_missing = [{"key": m["key"], "label": m["label"]} for m in materials if not m["present"]]

    if not before_missing:
        return {
            "ok": True,
            "data": {
                "message": "该代币投研资料已完整，无需补齐",
                "before_missing": [],
                "filled": [],
                "still_missing": [],
                "actions": [],
            },
        }

    actions: list[str] = []
    for m in materials:
        if m["present"]:
            continue
        for act in _MISSING_FILL_ACTIONS.get(m["key"], []):
            if act not in actions:
                actions.append(act)

    _emit(f"检测到 {len(before_missing)} 项缺失，计划执行动作: {actions}")

    action_results = []
    for act in _FILL_ACTION_ORDER:
        if act not in actions:
            continue
        _emit(f"\n{'=' * 40}\n[补齐] {act}\n{'=' * 40}")
        try:
            ok, note = _run_fill_action(act, asset_id, log=log)
        except Exception as e:
            ok, note = False, str(e)
        action_results.append({"action": act, "ok": ok, "note": note})
        _emit(f"[补齐] {act} => {'成功' if ok else '失败'}: {note}")

    snapshot2 = _collect_asset_snapshot(asset_id)
    materials2 = _compute_missing_materials(snapshot2)
    still_missing = [{"key": m["key"], "label": m["label"]} for m in materials2 if not m["present"]]
    still_keys = {x["key"] for x in still_missing}
    filled = [m for m in before_missing if m["key"] not in still_keys]

    return {
        "ok": True,
        "data": {
            "message": f"补齐完成：缺失 {len(before_missing)} 项 → {len(still_missing)} 项（本次补齐 {len(filled)} 项）",
            "before_missing": before_missing,
            "filled": filled,
            "still_missing": still_missing,
            "actions": action_results,
        },
    }


_FETCH_TYPES = {"whitepaper_page", "docs", "docs_portal", "official_website", "github", "medium", "doc_file"}
_MAX_DOC_FETCH = 10
_SNIPPET_LIMIT = 2500
_PDF_MAX_PAGES = 30


def _fetch_url_text(url: str) -> str:
    """抓取 URL 正文文本：HTML 用正则去标签，PDF 用 PyPDF2 抽取。
    失败或非文本返回空字符串（仅保留链接引用）。"""
    import io
    import re
    import requests

    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ResearchBot/1.0)"},
            timeout=20,
            allow_redirects=True,
        )
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()
        if "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf"):
            from PyPDF2 import PdfReader

            reader = PdfReader(io.BytesIO(resp.content))
            parts = []
            for page in reader.pages[:_PDF_MAX_PAGES]:
                t = page.extract_text()
                if t:
                    parts.append(t)
            text = "\n\n".join(parts)
            text = re.sub(r"\s+", " ", text).strip()
            return text[:_SNIPPET_LIMIT]

        if "html" not in ctype and "text" not in ctype:
            return ""
        text = resp.text
    except Exception:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:_SNIPPET_LIMIT]


def fetch_research_source_content(url: str) -> str:
    """抓取 URL 正文文本（HTML 去标签 / PDF 抽取），供投研页按需查看资料内容。"""
    return _fetch_url_text(url)


def _build_research_sources(snapshot: dict) -> list[dict]:
    """把快照组装成带编号的引用来源（结构化数据 + 文档正文）。"""
    sources = []
    structured = snapshot.get("structured") or {}

    def _add_structured(key, label):
        val = structured.get(key)
        if not val:
            return
        sources.append({
            "type": "structured",
            "title": label,
            "url": None,
            # 复验 FIX-DETERMINACY-002 §五（P0）：内部数据类别（无 URL，不可核验）显式标记，
            # 只可用于展示，不得计入「有效引用」——否则会出现 28 条空 URL 引用把覆盖率撑到 1.0。
            "internal_dataset": True,
            "snippet": json.dumps(val, ensure_ascii=False, default=str),
        })

    _add_structured("tokenomics", "代币经济学数据")
    _add_structured("onchain", "链上持仓数据")
    _add_structured("social", "社交热度数据")
    _add_structured("unlocks", "代币解锁数据")
    _add_structured("contracts", "合约地址")

    order = {
        "whitepaper_page": 0, "docs": 1, "docs_portal": 2, "official_website": 3,
        "github": 4, "medium": 5, "doc_file": 6, "audit": 7,
    }
    # 按类型升序 + 发布时间倒序（新的在前，时效性更高），无日期排最后
    docs = sorted(
        (snapshot.get("sources") or []),
        key=lambda d: (
            order.get(d.get("type"), 99),
            _date_sort_key(d.get("published_at")),
        ),
    )

    fetched = 0
    for d in docs:
        snippet = None
        if d.get("type") in _FETCH_TYPES and d.get("url") and fetched < _MAX_DOC_FETCH:
            snippet = _fetch_url_text(d["url"])
            fetched += 1
        sources.append({
            "type": d.get("type"),
            "title": d.get("title") or d.get("url"),
            "url": d.get("url"),
            "snippet": snippet,
            "published_at": d.get("published_at"),
        })
    return sources


def _date_sort_key(date_str: str | None) -> tuple[int, str]:
    """日期排序 key：(有日期=0, 日期倒序字符串) 或 (无日期=1, '')。

    升序排序时：有日期的排前面（0 < 1），且越新越靠前（'9999-2025' < '9999-2024'）。
    """
    if not date_str:
        return (1, "")
    # 用一个大数减年份，实现日期倒序：越新的日期 key 越小
    # 例如 2025-08-15 -> '7974-91-84'，2024-08-15 -> '7975-91-84'，升序时 2025 在前
    try:
        y, m, d = date_str.split("-")
        inv_y = 9999 - int(y)
        inv_m = 99 - int(m)
        inv_d = 99 - int(d)
        return (0, f"{inv_y:04d}-{inv_m:02d}-{inv_d:02d}")
    except (ValueError, AttributeError):
        return (1, "")


def _format_research_context(sources: list[dict], max_snippets_chars: int = 8000) -> str:
    """把引用来源格式化成 LLM 上下文文本。

    Token 优化策略：
    - 结构化数据（tokenomics/onchain/social/unlocks）完整保留（研报核心依据）
    - 非结构化文档（白皮书/docs/官网/medium）只保留标题 + 摘要截断
    - 单文档 snippet 最长 600 字（白皮书 1200 字），避免单文档吃掉太多 token
    - 所有 snippet 总字符数控制在 max_snippets_chars 以内
    """
    lines = []
    total_snippet_chars = 0
    budget_remaining = max_snippets_chars

    for i, s in enumerate(sources, 1):
        if s.get("type") == "structured":
            head = f"[{i}] {s['title']}"
            lines.append(head)
            snip = (s.get("snippet") or "").strip()
            if snip:
                lines.append(f"    内容: {snip}")
            continue

        # 非结构化文档：计算本次可分配的预算
        pub = s.get("published_at")
        pub_tag = f"（发布: {pub}）" if pub else ""
        doc_type = s.get("type") or "doc"
        head = f"[{i}] {s.get('title') or s.get('url')}（类型: {doc_type}）{pub_tag}"

        snip = (s.get("snippet") or "").strip()
        # 不同类型文档不同长度上限
        if doc_type in ("whitepaper_page", "docs", "docs_portal", "official_website"):
            max_len = 1000
        elif doc_type in ("audit", "github"):
            max_len = 500
        else:
            max_len = 600

        if snip and budget_remaining > 0:
            actual_len = min(max_len, budget_remaining)
            if len(snip) > actual_len:
                # 智能截断：尽量在句号/换行处断开
                cut_point = actual_len
                for sep in ["。\n", "。", "\n\n", "\n", "．"]:
                    idx = snip.rfind(sep, max(100, actual_len - 200), actual_len)
                    if idx > 0:
                        cut_point = idx + len(sep)
                        break
                snip_trimmed = snip[:cut_point].rstrip() + "..."
            else:
                snip_trimmed = snip

            total_snippet_chars += len(snip_trimmed)
            budget_remaining -= len(snip_trimmed)

            lines.append(head)
            if s.get("url"):
                lines.append(f"    链接: {s['url']}")
            lines.append(f"    摘要: {snip_trimmed}")
        else:
            # 预算用完了，只保留标题引用（用于 citation 编号对齐）
            lines.append(head)
            if s.get("url"):
                lines.append(f"    链接: {s['url']}")
            lines.append(f"    （内容略，可通过链接查看原文）")

    return "\n".join(lines)


_SNAPSHOT_TTL_SECONDS = 3600  # 一键投研快照缓存有效期（1 小时）


def _snapshot_cache_valid(snapshot: dict, updated_at) -> bool:
    """判断缓存的快照是否可复用：结构为最新（sources 均带 topics）且未过期。"""
    if not snapshot or not updated_at:
        return False
    sources = snapshot.get("sources") or []
    # 阶段3 之后快照的 sources 均带 topics 字段；旧结构快照视为失效，强制重采。
    if sources and not all("topics" in s for s in sources):
        return False
    # 引入结构化 raises/exchanges 后，旧快照缺这些键也视为失效，保证新判定立即生效。
    structured = snapshot.get("structured") or {}
    if "raises" not in structured or "exchanges" not in structured:
        return False
    # 引入分赛道排序后，旧快照缺 sector 键视为失效，保证新排序立即生效。
    if "sector" not in snapshot:
        return False
    try:
        updated = updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - updated).total_seconds()
    except Exception:
        return False
    return 0 <= age < _SNAPSHOT_TTL_SECONDS


def _to_float(v) -> float | None:
    """安全地将任意类型转为 float，失败返回 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _data_freshness(as_of) -> dict | None:
    """把数据时间点转成 {as_of, age_hours, stale}，用于提示 LLM 数据滞后（审计 F7）。

    支持 ISO 时间戳与纯日期（YYYY-MM-DD，按 UTC 零点计）。无法解析返回 None。
    """
    if not as_of:
        return None
    s = str(as_of).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.strptime(s[:10], "%Y-%m-%d").date()
            dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_hours = round((datetime.now(timezone.utc) - dt).total_seconds() / 3600.0, 1)
    return {"as_of": s, "age_hours": age_hours, "stale": age_hours > 24}


def _corroborated_max_supply(asset_id: int) -> float | None:
    """返回「被 CMC 历史快照印证过」的最大供应量（审计 P0-1 续，2026-09-26）。

    守卫口径与 `etl_asset_market_daily_from_cmc.repair_degenerate_fdv` 完全一致：
    只有当 tokenomist 的 max_supply 曾被 CMC 快照报过（hist_max >= 0.98 × max）时才采信。
    不加该守卫会把大量代币化股票（MRVLon / CMGon 等）由 LLM 从底层股本抽取的失真
    max_supply 当成真值，从而把 FDV 改错。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    WITH tok AS (
                        SELECT max_supply FROM biz.asset_tokenomics
                        WHERE asset_id = %s AND max_supply IS NOT NULL AND max_supply > 0
                        ORDER BY updated_at DESC NULLS LAST LIMIT 1
                    ),
                    hist AS (
                        SELECT MAX(q.max_supply) AS cmc_hist_max
                        FROM src_cmc.cmc_asset_quote_snapshot q
                        JOIN core.asset_source_map asm
                          ON asm.source_code = 'cmc'
                         AND asm.source_asset_key = q.cmc_id::text
                        WHERE asm.asset_id = %s
                    )
                    SELECT t.max_supply AS v
                    FROM tok t, hist h
                    WHERE h.cmc_hist_max IS NOT NULL
                      AND h.cmc_hist_max >= t.max_supply * 0.98
                """, (asset_id, asset_id))
                row = cur.fetchone()
                return _to_float(row["v"]) if row else None
    except Exception:
        return None


def _build_structured_metrics_from_snapshot(snapshot: dict, asset_id: int) -> dict:
    """从 snapshot.structured 实时拼装结构化指标，与 competitors 接口同源。

    用于 notebook 读取时覆盖 thesis 里的旧快照市场数据，
    确保页面顶部关键指标与竞品对比表数字一致。

    所有数值统一转为 float，避免 JSON 字段取回为字符串导致前端格式化崩溃。
    全局 try/except 兜底：单字段异常不影响 notebook 整体返回。
    """
    try:
        return _build_structured_metrics_inner(snapshot, asset_id)
    except Exception as e:
        # 任何异常都返回空结构，不让 notebook 500
        import logging
        logging.getLogger(__name__).warning(
            f"_build_structured_metrics_from_snapshot failed for asset {asset_id}: {e}"
        )
        return {
            "market": {},
            "tokenomics": {},
            "unlock": {},
            "onchain": {},
            "social": {},
            "pressure": {},
        }


def _build_structured_metrics_inner(snapshot: dict, asset_id: int) -> dict:
    structured = snapshot.get("structured") or {}
    tokenomics = structured.get("tokenomics")
    unlocks = structured.get("unlocks")
    social = structured.get("social")
    onchain = structured.get("onchain")

    result = {
        "market": {},
        "tokenomics": {},
        "unlock": {},
        "onchain": {},
        "social": {},
        "derivatives": {},
        "pressure": {},
    }

    # ── 市场数据（多源 fallback：unlock > social > CMC快照 > tokenomics推算）──
    # 优先级与 get_sector_competitors 完全对齐
    market_price = None
    market_mcap = None
    market_fdv = None
    market_snapshot_time = None

    def _extract_market(snap: dict) -> tuple:
        """从快照 dict 提取价格/市值/FDV/时间，统一转 float。"""
        p = _to_float(snap.get("price") or snap.get("price_usd"))
        m = _to_float(snap.get("market_cap") or snap.get("market_cap_usd"))
        f = _to_float(snap.get("fdv") or snap.get("fdv_usd") or snap.get("fully_diluted_valuation"))
        t = snap.get("snapshot_time") or snap.get("updated_at") or snap.get("quote_time")
        return p, m, f, t

    # 1. unlock input_snapshot
    if isinstance(unlocks, dict):
        snap = unlocks.get("input_snapshot") or unlocks.get("input_snapshot_json") or {}
        p, m, f, t = _extract_market(snap)
        if p is not None or m is not None or f is not None:
            market_price, market_mcap, market_fdv, market_snapshot_time = p, m, f, t

    # 2. social_heat market_json
    if (market_price is None and market_mcap is None) and isinstance(social, dict):
        mj = social.get("market_json") or {}
        p, m, f, t = _extract_market(mj)
        if p is not None or m is not None or f is not None:
            market_price, market_mcap, market_fdv, market_snapshot_time = p, m, f, t

    # 3. CMC 最新报价快照（psycopg 返回的是数值类型，无需转）
    if market_price is None and market_mcap is None:
        try:
            with get_db() as conn:
                with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                    cur.execute("""
                        SELECT cb.asset_id, q.price_usd, q.market_cap, q.fdv, q.quote_time
                        FROM biz.coin_basic cb
                        JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                        WHERE cb.asset_id = %s
                        ORDER BY q.quote_time DESC
                        LIMIT 1
                    """, (asset_id,))
                    row = cur.fetchone()
                    if row:
                        market_price = _to_float(row.get("price_usd"))
                        market_mcap = _to_float(row.get("market_cap"))
                        market_fdv = _to_float(row.get("fdv"))
                        if row.get("quote_time"):
                            market_snapshot_time = str(row.get("quote_time"))
        except (psycopg.errors.UndefinedTable, Exception):
            pass

    # 4. tokenomics 推算
    if market_mcap is None and tokenomics:
        price = _to_float(tokenomics.get("price_usd"))
        circ = _to_float(tokenomics.get("circulating_supply"))
        total = _to_float(tokenomics.get("total_supply"))
        if price is not None and circ is not None:
            market_price = price
            market_mcap = price * circ
        if market_fdv is None and price is not None and total is not None:
            market_fdv = price * total

    if market_price is not None:
        result["market"]["price_usd"] = market_price
    if market_mcap is not None:
        result["market"]["market_cap_usd"] = market_mcap
    if market_fdv is not None:
        result["market"]["fdv_usd"] = market_fdv
    if market_snapshot_time is not None:
        result["market"]["snapshot_time"] = market_snapshot_time

    # ── 代币经济学 ──
    # 审计 P0-3：流通量优先取 CMC 权威快照（唯一带快照时间、由链上+市场推导的源）；
    # tokenomist 自报 released_pct / float_pct 与 circulating<max_supply 直接冲突，不作事实源。
    # 页面只展示裁决后的**唯一**流通比例并带快照时间（原先 71.2% / 68.4% / 100% 三处打架且无时间戳）。
    #
    # early-window 口径确认（复验 P1-4，2026-09-26）：PONS 流通量在 08-21(1e9) → 08-24(714,672,621)
    # 之间骤降 28.5%，经只读复核判定为 **CMC 口径修正**而非真实销毁：① 08-18~08-23 CMC 直接返回
    # circulating_supply=0 / market_cap=0（缺数据，已按项目铁律归为缺失）；② 修正后的 714,672,621
    # 与 tokenomist 抓取的 circulating_supply=712,104,762 仅差 0.36%，说明 1e9 才是早期误报
    # （CMC 把 max_supply 当流通量上报）。故 08-17~08-21 的 fdv==market_cap 属「流通==最大」的
    # 数学真值，**不得**按 fdv 退化回改；以 CMC 为权威源的裁决对该窗口同样成立。
    _auth_supply: dict = {}
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT q.total_supply, q.circulating_supply, q.max_supply, q.quote_time
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = %s
                    ORDER BY q.quote_time DESC LIMIT 1
                """, (asset_id,))
                _arow = cur.fetchone()
                if _arow:
                    # CMC 会把「无数据」编码成 0（见 parsers/cmc_quote_snapshot 铁律），
                    # 故此处按 >0 过滤：0 一律视为缺失，避免伪 0 被当成权威流通量。
                    _auth_supply = {k: _arow[k] for k in
                                    ("total_supply", "circulating_supply", "max_supply")
                                    if _arow[k] is not None and (_to_float(_arow[k]) or 0.0) > 0}
                    if _arow.get("quote_time"):
                        _auth_supply["_quote_time"] = str(_arow["quote_time"])
    except (psycopg.errors.UndefinedTable, Exception):
        pass

    def _inner_auth_supply(tok_key: str, default_auth: bool = False):
        """CMC 权威快照 vs tokenomics 抓取值的单一事实源裁决（口径与生成路径一致）。"""
        tok_val = _to_float((tokenomics or {}).get(tok_key))
        auth_val = _to_float(_auth_supply.get(tok_key))
        if auth_val is None:
            return tok_val
        if tok_val is None:
            return auth_val
        try:
            if auth_val > 0 and (tok_val / auth_val > 10 or tok_val / auth_val < 0.1):
                return auth_val  # 量级偏差 ⇒ 单位疑似错误，用权威值
            if default_auth and auth_val > 0:
                return auth_val
        except (ValueError, TypeError, ZeroDivisionError):
            pass
        return tok_val

    if tokenomics:
        for key in ("total_supply", "circulating_supply", "max_supply"):
            v = _inner_auth_supply(key, default_auth=(key == "circulating_supply"))
            if v is not None:
                result["tokenomics"][key] = v
        for key in ("buy_tax_pct", "sell_tax_pct"):
            v = _to_float(tokenomics.get(key))
            if v is not None:
                result["tokenomics"][key] = v
        # 裁决留痕 + 唯一流通比例（带快照时间）
        _cs_v = result["tokenomics"].get("circulating_supply")
        _ms_v = result["tokenomics"].get("max_supply")
        _pct_v = None
        if _cs_v and _ms_v:
            _pct_v = round(_cs_v / _ms_v * 100.0, 2)
            result["tokenomics"]["circulating_pct_of_max"] = _pct_v
        _rejected: list[str] = []
        _ov = unlocks.get("overview") if isinstance(unlocks, dict) else None
        if _pct_v is not None and isinstance(_ov, dict):
            for _k, _lab in (("released_pct", "释放进度"), ("float_pct", "流通率")):
                _vf = _to_float(_ov.get(_k))
                if _vf is not None and abs(_vf - _pct_v) > 5:
                    _rejected.append(f"tokenomist {_lab} {_vf}%（与 circulating<max_supply 冲突）")
        result["tokenomics"]["supply_adjudication"] = {
            "circulating_source": ("cmc_quote_snapshot"
                                   if _auth_supply.get("circulating_supply") is not None
                                   else "biz.asset_tokenomics"),
            "circulating_snapshot_time": _auth_supply.get("_quote_time"),
            "rejected_sources": _rejected,
        }

    # ── FDV 退化兜底（审计 P0-1 续，2026-09-26）───────────────────────────
    # src_cmc.cmc_asset_quote_snapshot 是 CMC 原样镜像（不在采集侧改写，保留审计痕迹），
    # 但 CMC 会在不通知的情况下把 max_supply 下调到 == 流通量，此时
    # fully_diluted_market_cap 退化成 == market_cap。PONS(asset_id=11114) 2026-09-26
    # 12:00 快照实测 fdv == mcap == 430,970,552，真值应为 price × 1e9 ≈ 630,340,818。
    # 日表 biz.asset_market_daily 已由 repair_degenerate_fdv 在写侧修正，而本函数读的是
    # **另一张表**（快照表），故在此读时兜底；判据/守卫与写侧完全同口径，只在 CMC
    # 自相矛盾时纠正，绝不推翻 CMC 的正常值（含「流通==最大」时的 fdv==mcap 真值）。
    if market_price and market_price > 0:
        _corr_max = _corroborated_max_supply(asset_id)
        if _corr_max:
            result["market"]["fdv_corroborated_max_supply"] = _corr_max
            _circ_v = _to_float((result.get("tokenomics") or {}).get("circulating_supply")) or 0.0
            _degenerate = (
                market_fdv is None
                or market_mcap is None or market_mcap <= 0
                or abs(market_fdv - market_mcap) <= 0.01 * market_mcap
            )
            # 与写侧一致：fdv 缺失时直接补；fdv 退化时要求「印证过的 max_supply」明显大于流通量
            if _degenerate and (market_fdv is None or _corr_max > _circ_v * 1.02):
                _new_fdv = round(market_price * _corr_max, 2)
                if market_fdv is None or _new_fdv > market_fdv * 1.02:
                    market_fdv = _new_fdv
                    result["market"]["fdv_usd"] = _new_fdv
                    result["market"]["fdv_basis"] = "price_x_corroborated_max_supply"
                    # FIX-DETERMINACY-002 A1②（2026-09-27）：显式留痕「读时兜底已生效」。
                    # 写侧（ingest_cmc_quote_snapshot）已同步加同一判据，两边都修好后本标记
                    # 只在「镜像尚未被写侧刷新到」的窗口期出现，供线上核对兜底是否触发。
                    result["market"]["fdv_repaired"] = True

    # ── 解锁 ──
    if isinstance(unlocks, dict):
        events = unlocks.get("events") or unlocks.get("unlock_events") or unlocks.get("unlock_events_json") or []
        upcoming = [e for e in events if e.get("is_upcoming")]
        result["unlock"]["upcoming_events_count"] = len(upcoming)
        _unlock_input = unlocks.get("input_snapshot") or unlocks.get("input_snapshot_json") or {}
        # 区分「真无解锁」与「数据未采集」（审计 F4）
        result["unlock"]["data_available"] = bool(events or _unlock_input)
        if upcoming:
            next_ev = upcoming[0]
            if next_ev.get("date"):
                result["unlock"]["next_unlock_date"] = next_ev["date"]
            pct = _to_float(next_ev.get("pct"))
            if pct is not None:
                result["unlock"]["next_unlock_pct"] = pct
            # 30天解锁比例
            # 复用同文件 _parse_unlock_event_date（多格式解析器），因其返回 date，
            # 阈值同步取 date；此前用 datetime.fromisoformat 解析人类可读日期
            # （如 "Sep 25, 2026"）恒失败且被静默吞掉，导致 unlock_pct_30d 恒 0.0。
            from datetime import datetime, timezone, timedelta
            try:
                thirty_days = (datetime.now(timezone.utc) + timedelta(days=30)).date()
                pct_30d = 0.0
                for e in upcoming:
                    try:
                        ed = _parse_unlock_event_date(e.get("date"))
                        if ed and ed <= thirty_days:
                            pct_30d += _to_float(e.get("pct")) or 0
                    except (ValueError, TypeError, KeyError):
                        pass
                result["unlock"]["unlock_pct_30d"] = round(pct_30d, 4)
            except Exception:
                pass

    # 审计 P0-2：下次解锁的金额/比例一律以 biz.asset_unlock_event 为准 —— 该表由
    # sync_unlock_events_from_json.py 按「解锁比例 × 供应量 × 现价」重算落库，而 tokenomist
    # 页面的 Value 列实测低估数百倍（PONS 2027-01-05 的 12% 被写成 $123.46K，实约 7,400 万）。
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT unlock_date, unlock_amount, unlock_ratio_total,
                           unlock_ratio_mcap, unlock_value_usd
                    FROM biz.v_unlock_event_canonical
                    WHERE asset_id = %s AND unlock_date >= CURRENT_DATE
                    ORDER BY unlock_date ASC LIMIT 1
                """, (asset_id,))
                _ue = cur.fetchone()
        if _ue:
            if _ue.get("unlock_value_usd") is not None:
                result["unlock"]["next_unlock_value_usd"] = _to_float(_ue["unlock_value_usd"])
            if _ue.get("unlock_amount") is not None:
                result["unlock"]["next_unlock_amount"] = _to_float(_ue["unlock_amount"])
            if _ue.get("unlock_ratio_total") is not None:
                result["unlock"]["next_unlock_pct"] = _to_float(_ue["unlock_ratio_total"])
            if _ue.get("unlock_date"):
                result["unlock"]["next_unlock_date"] = str(_ue["unlock_date"])
            result["unlock"]["next_unlock_value_basis"] = "unlock_ratio_x_supply_x_price"
    except (psycopg.errors.UndefinedTable, Exception):
        pass

    # ── 链上持仓 ──
    if isinstance(onchain, dict):
        by_chain = onchain.get("by_chain") or {}
        chains = []
        total_holders = None
        top10 = None
        for chain, data in by_chain.items():
            chains.append(chain)
            latest = None
            if isinstance(data, list) and data:
                latest = data[-1] if isinstance(data[-1], dict) else None
            elif isinstance(data, dict):
                latest = data
            if latest:
                th = _to_float(latest.get("total_holders"))
                if th is not None:
                    total_holders = th
                t10 = _to_float(latest.get("top10_concentration"))
                if t10 is not None:
                    top10 = t10
        if chains:
            result["onchain"]["chains"] = chains
        if total_holders is not None:
            result["onchain"]["total_holders"] = total_holders
        if top10 is not None:
            result["onchain"]["top10_concentration_pct"] = top10

    # ── 社交热度 ──
    if isinstance(social, dict):
        # 透传数据抓取时间，供前端标注社交数据时效（避免展示陈旧评分）
        if social.get("fetched_at"):
            result["social"]["fetched_at"] = str(social["fetched_at"])
        score = _to_float(social.get("score"))
        if score is not None:
            result["social"]["social_score"] = score
        sent = _to_float(social.get("sentiment_score"))
        if sent is not None:
            result["social"]["sentiment_score"] = sent
        cj = social.get("community_json") or {}
        x_followers = None
        for plat in ("x", "twitter", "X"):
            if plat in cj and cj[plat].get("followers"):
                x_followers = _to_float(cj[plat]["followers"])
                break
        if x_followers is not None:
            result["social"]["x_followers"] = x_followers

    # ── 衍生品资金面（读 biz.asset_derivatives 缓存）──
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT funding_rate_pct, funding_rate_7d_avg, funding_rate_30d_avg,
                           total_oi_usd, oi_change_24h_pct, cvd_24h_usd, cvd_ratio_24h,
                           available_exchanges, fetched_at
                    FROM biz.asset_derivatives
                    WHERE asset_id = %s
                      AND fetched_at > NOW() - INTERVAL '24 hours'
                    ORDER BY fetched_at DESC
                    LIMIT 1
                """, (asset_id,))
                row = cur.fetchone()
                if row:
                    if row["funding_rate_pct"] is not None:
                        result["derivatives"]["funding_rate_pct"] = float(row["funding_rate_pct"])
                    if row["funding_rate_7d_avg"] is not None:
                        result["derivatives"]["funding_rate_7d_avg"] = float(row["funding_rate_7d_avg"])
                    if row["total_oi_usd"] is not None:
                        result["derivatives"]["total_oi_usd"] = float(row["total_oi_usd"])
                    if row["oi_change_24h_pct"] is not None:
                        result["derivatives"]["oi_change_24h_pct"] = float(row["oi_change_24h_pct"])
                    if row["cvd_24h_usd"] is not None:
                        result["derivatives"]["cvd_24h_usd"] = float(row["cvd_24h_usd"])
                    if row["cvd_ratio_24h"] is not None:
                        result["derivatives"]["cvd_ratio_24h"] = float(row["cvd_ratio_24h"])
                    if row["available_exchanges"]:
                        result["derivatives"]["available_exchanges"] = row["available_exchanges"]
                    if row.get("fetched_at"):
                        result["derivatives"]["fetched_at"] = str(row["fetched_at"])
    except (psycopg.errors.UndefinedTable, Exception):
        pass

    # ── 抛压评分（七分量算法，与生成侧 compute_unlock_pressure 同源）──
    # FIX-DETERMINACY-002 A3（2026-09-27）：原实现是「简化版，用解锁 + Top10 估算」，
    # 只看 unlock_pct_30d + top10_concentration。反算可定死其失效方式：PONS 在
    # CVD −31.47%、7 天 −19.46%、巨鲸清仓下仍算出 0.0/low —— 因 unlock_pct_30d=0 且
    # top10 缺失时两分量皆 0、factors=0 ⇒ 不写任何值。而新七分量算法
    # （_compute_pressure_score：解锁 × 筹码集中 × 回撤 × CVD/OI × 解锁价值）只在
    # 生成侧接线（generate_research_thesis ⇒ compute_unlock_pressure），展示侧没跟上，
    # 于是「页面抛压」与「结论抛压」两套口径打架（且错值进了 thesis.key_metrics）。
    # 现统一为调用生成侧同一函数；except 分支保留旧简化版作 fallback，
    # 防 DB 故障打断整页渲染（compute_unlock_pressure 内部要读多张表 + 写缓存）。
    try:
        _p = compute_unlock_pressure(asset_id)
        if not _p:
            raise ValueError("compute_unlock_pressure 返回空")
        result["pressure"]["pressure_score"] = _p.get("pressure_score")
        result["pressure"]["risk_level"] = _p.get("risk_level")
        if _p.get("top10_concentration") is not None:
            result["pressure"]["top10_concentration_pct"] = _p["top10_concentration"]
        # A3 相邻缺陷（2026-09-27）：把「分量缺失」标记透出到 notebook，
        # 使前端可区分「抛压低（数据齐备）」与「抛压低（分量缺失、无法排除）」。
        for _mk in ("missing_inputs", "components_available", "components_total",
                    "is_partial"):
            if _p.get(_mk) is not None:
                result["pressure"][_mk] = _p[_mk]
        if _p.get("detail"):
            result["pressure"]["detail"] = _p["detail"]
    except Exception:
        # fallback：旧简化版（解锁 + Top10 估算），仅在七分量算法不可用时兜底
        try:
            pressure = 0.0
            factors = 0
            if result["unlock"].get("unlock_pct_30d") is not None:
                pct = _to_float(result["unlock"]["unlock_pct_30d"]) or 0
                if pct > 5:
                    pressure += 80
                elif pct > 1:
                    pressure += 50
                elif pct > 0.1:
                    pressure += 20
                factors += 1
            if result["onchain"].get("top10_concentration_pct") is not None:
                t10 = _to_float(result["onchain"]["top10_concentration_pct"]) or 0
                if t10 > 80:
                    pressure += 90
                elif t10 > 60:
                    pressure += 60
                elif t10 > 40:
                    pressure += 30
                factors += 1
            if factors > 0:
                score = round(pressure / factors, 1)
                result["pressure"]["pressure_score"] = score
                # A3（2026-09-27）：此前此处用 high>=70 / medium>=40，与主算法 60/30 两套口径
                # （分数尺度也不同：这里是 20/50/80 与 30/60/90 档位取平均）。现统一走
                # _band_risk_level（阈值外置 market_rules.yaml），消除同字段双阈值。
                result["pressure"]["risk_level"] = _band_risk_level(score)
                result["pressure"]["pressure_basis"] = "fallback_unlock_top10_only"
        except Exception:
            pass

    # ── 数据时效（审计 F7）：notebook 侧也暴露 data_freshness，前端/结论均可标注滞后 ──
    _freshness: dict = {}
    _mkt_fresh = _data_freshness(result["market"].get("snapshot_time"))
    if _mkt_fresh:
        _freshness["market"] = _mkt_fresh
    _soc_fresh = _data_freshness(result["social"].get("fetched_at"))
    if _soc_fresh:
        _freshness["social"] = _soc_fresh
    _dv_fresh = _data_freshness(result["derivatives"].get("fetched_at"))
    if _dv_fresh:
        _freshness["derivatives"] = _dv_fresh
    if isinstance(unlocks, dict) and unlocks.get("updated_at"):
        _ul_fresh = _data_freshness(unlocks.get("updated_at"))
        if _ul_fresh:
            _freshness["unlock"] = _ul_fresh
    if isinstance(onchain, dict):
        _oc_dates = [
            items[-1].get("snapshot_date")
            for items in (onchain.get("by_chain") or {}).values()
            if isinstance(items, list) and items and isinstance(items[-1], dict)
        ]
        _oc_dates = [d for d in _oc_dates if d]
        if _oc_dates:
            _oc_fresh = _data_freshness(max(_oc_dates))
            if _oc_fresh:
                _freshness["onchain"] = _oc_fresh
    if _freshness:
        result["data_freshness"] = _freshness

    return result


def list_research_notebooks(limit: int = 50, offset: int = 0, q: str = "") -> dict:
    """投研笔记本列表（带资产基本信息 + 投研概况）。

    返回：{total, items: [{notebook_id, asset_id, symbol, name, type,
            doc_count, thesis_count, message_count, updated_at, created_at}]}
    """
    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            where_sql = ""
            params: list = []
            if q:
                where_sql = """
                    WHERE ca.canonical_symbol ILIKE %s
                       OR ca.name ILIKE %s
                       OR rn.title ILIKE %s
                """
                like = f"%{q}%"
                params = [like, like, like]

            cur.execute(f"""
                SELECT COUNT(*) AS total
                FROM biz.research_notebook rn
                JOIN core.asset ca ON ca.asset_id = rn.asset_id
                {where_sql}
            """, params)
            total = cur.fetchone()["total"]

            cur.execute(f"""
                SELECT
                    rn.notebook_id,
                    rn.asset_id,
                    ca.canonical_symbol AS symbol,
                    ca.name,
                    COALESCE((rn.snapshot_json->>'type')::varchar, 'token') AS type,
                    COALESCE((rn.snapshot_json->'counts'->>'doc_assets')::int, 0)
                        + COALESCE((rn.snapshot_json->'counts'->>'research_urls')::int, 0)
                        + COALESCE((rn.snapshot_json->'counts'->>'contracts')::int, 0) AS doc_count,
                    COALESCE(t.cnt, 0) AS thesis_count,
                    COALESCE(m.cnt, 0) AS message_count,
                    rn.updated_at,
                    rn.created_at
                FROM biz.research_notebook rn
                JOIN core.asset ca ON ca.asset_id = rn.asset_id
                LEFT JOIN (
                    SELECT asset_id, COUNT(*) AS cnt
                    FROM biz.research_thesis
                    GROUP BY asset_id
                ) t ON t.asset_id = rn.asset_id
                LEFT JOIN (
                    SELECT notebook_id, COUNT(*) AS cnt
                    FROM biz.research_message
                    GROUP BY notebook_id
                ) m ON m.notebook_id = rn.notebook_id
                {where_sql}
                ORDER BY rn.updated_at DESC
                LIMIT %s OFFSET %s
            """, params + [limit, offset])
            items = [dict(r) for r in cur.fetchall()]

    return {"total": total, "items": items, "limit": limit, "offset": offset}


# ── 结论—数据 drift 检测（审计 P0-4，一键投研页）────────────────────────
#
# 背景：页面顶部并排展示两段数值 —— 「研究结论」携带的 key_metrics（**生成时刻**快照）
# 与「关键指标」里的实时 structured_metrics。两者背离后页面仍把旧结论当现行结论展示，
# 不阻断、不提示重算。审计实测（PONS）：结论写价格 0.6307 / OI 24h +0.94%，实时为
# 0.6181 / −2.27% —— **OI 变化方向都反转了**，用户看到的是两组自相矛盾的数。
#
# 判据（审计 §4.2 第 4 项）：价格差 >2%，或 OI/资金费率**方向反转** ⇒ 标「结论已过期」。
# 数值来源刻意从 thesis.key_metrics 的**中文键 + 自由文本**里抽取：LLM 落库的 key_metrics
# 实测形如 {"价格": "0.630722163545 USD", "其他关键指标": "…OI 24h +0.94%；资金费率
# 0.0206%…"}，并非结构化数字，必须容错解析；任一项解析不出即跳过该项（绝不因脏值误报）。
_DRIFT_NUM_RE = re.compile(r"[+\-]?\d[\d,]*(?:\.\d+)?")
_DRIFT_REL_TOL = 0.02   # 价格/市值/FDV 相对偏差阈值（审计：>2%）
_DRIFT_DIR_METRICS = ("funding_rate", "oi_change_24h")
_DRIFT_LABELS = {
    "price": ("价格", "现价", "price", "Price"),
    "market_cap": ("市值", "market_cap", "Market Cap"),
    "fdv": ("FDV", "fdv", "完全稀释估值"),
}
_DRIFT_TEXT_LABELS = {
    "funding_rate": ("资金费率", "funding_rate", "Funding Rate"),
    "oi_change_24h": ("OI 24h", "OI24h", "oi_change_24h", "OI 变化", "持仓量 24h"),
}


def _drift_num(v) -> float | None:
    """把 key_metrics 里的值转成数字（'431,441,804.52 USD' → 431441804.52）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _DRIFT_NUM_RE.search(str(v).replace(",", ""))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _drift_text_num(text, *labels) -> float | None:
    """从自由文本（'其他关键指标'）里抽「标签 → 其后的第一个数值」。"""
    s = str(text or "")
    for lab in labels:
        m = re.search(re.escape(lab) + r"\s*[:：]?\s*([+\-]?\d[\d,]*(?:\.\d+)?)", s)
        if not m:
            continue
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            continue
    return None


def _detect_thesis_drift(thesis: dict | None, structured_metrics: dict | None) -> dict | None:
    """比对结论快照与实时指标，返回 drift 描述（无背离 / 无法比对时返回 None）。

    返回：
        {"stale": bool,
         "reasons": [{"metric", "label", "thesis", "live", "kind"}...],
         "checked": [metric...]}
    其中 kind ∈ {"rel_diff", "direction_reversed", "fdv_degenerate"}。
    """
    km = (thesis or {}).get("key_metrics")
    if not isinstance(km, dict) or not km:
        return None
    sm = structured_metrics or {}
    market = sm.get("market") or {}
    deriv = sm.get("derivatives") or {}

    live = {
        "price": _drift_num(market.get("price_usd")),
        "market_cap": _drift_num(market.get("market_cap_usd")),
        "fdv": _drift_num(market.get("fdv_usd")),
    }
    live["funding_rate"] = _drift_num(
        deriv.get("funding_rate_pct") if deriv.get("funding_rate_pct") is not None
        else deriv.get("funding_rate")
    )
    live["oi_change_24h"] = _drift_num(
        deriv.get("oi_change_24h_pct") if deriv.get("oi_change_24h_pct") is not None
        else deriv.get("oi_change_24h")
    )

    other_text = km.get("其他关键指标") or km.get("其他") or km.get("other") or ""
    old: dict = {}
    for metric, labels in _DRIFT_LABELS.items():
        for lab in labels:
            if lab in km:
                old[metric] = _drift_num(km[lab])
                break
    old["funding_rate"] = _drift_text_num(other_text, *_DRIFT_TEXT_LABELS["funding_rate"])
    old["oi_change_24h"] = _drift_text_num(other_text, *_DRIFT_TEXT_LABELS["oi_change_24h"])

    reasons: list[dict] = []
    checked: list[str] = []
    for metric in ("price", "market_cap", "fdv"):
        o, n = old.get(metric), live.get(metric)
        if not o or not n:
            continue
        checked.append(metric)
        rel = abs(o - n) / abs(n)
        if rel > _DRIFT_REL_TOL:
            reasons.append({
                "metric": metric,
                "kind": "rel_diff",
                "thesis": o,
                "live": n,
                "rel_diff_pct": round(rel * 100, 2),
            })
    # 方向反转判据与单位无关（百分数/小数两种口径同号），故 funding 无需归一
    for metric in _DRIFT_DIR_METRICS:
        o, n = old.get(metric), live.get(metric)
        if o is None or n is None:
            continue
        checked.append(metric)
        if (o > 0 > n) or (o < 0 < n):
            reasons.append({
                "metric": metric,
                "kind": "direction_reversed",
                "thesis": o,
                "live": n,
            })

    # 审计 P0-1 续（不变式，2026-09-26）：上面第 1 条判据是「与 thesis 快照比相对偏差」，
    # 当 thesis 里存的旧 FDV 本身就是错值时，两个错值（旧 431,441,804 / 实时 430,970,552）
    # 相对偏差仅 0.1% ⇒ 永不告警，检测形同虚设。故补一条**只依赖实时值、不依赖 thesis** 的
    # 绝对性不变式：fdv 退化为 ≈流通市值，且存在「被 CMC 历史印证过」、且明显大于流通量的
    # 最大供应量（fdv 本应 = price × max_supply）⇒ CMC 自相矛盾，无条件判 stale。
    # 门槛沿用「流通 < 最大」这一必要条件，故「流通==最大」时的 fdv==market_cap 真值不误报。
    _corr_max = _drift_num(market.get("fdv_corroborated_max_supply"))
    _live_circ = _drift_num((sm.get("tokenomics") or {}).get("circulating_supply"))
    _lf, _lm = live.get("fdv"), live.get("market_cap")
    if (_corr_max and _lf and _lm and _lm > 0
            and _live_circ and _live_circ > 0
            and abs(_lf - _lm) <= _DRIFT_REL_TOL * _lm
            and _corr_max > _live_circ * 1.02):
        reasons.append({
            "metric": "fdv",
            "kind": "fdv_degenerate",
            "thesis": old.get("fdv"),
            "live": _lf,
            "corroborated_max_supply": _corr_max,
        })
        if "fdv" not in checked:
            checked.append("fdv")

    if not checked:
        return None
    return {"stale": bool(reasons), "reasons": reasons, "checked": checked}


def get_or_create_research_notebook(asset_id: int, force_refresh: bool = False) -> dict:
    """打开（不存在则创建）一个代币对应的一键投研笔记本，返回资料快照 + 缺失清单 + 历史对话。

    快照缓存：先读 snapshot_json，未过期且结构一致时直接复用，避免每次打开都重采
    结构化数据；通过 force_refresh（或 ?refresh=1）可强制重采。
    """
    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("SELECT * FROM biz.research_notebook WHERE asset_id = %s", (asset_id,))
            nb = cur.fetchone()

    # 命中缓存：已有快照且未强制刷新且未过期且结构为最新（sources 均带 topics）
    snapshot = None
    if nb and not force_refresh:
        cached = nb.get("snapshot_json") or {}
        if _snapshot_cache_valid(cached, nb.get("updated_at")):
            snapshot = cached

    recollected = snapshot is None
    if recollected:
        snapshot = _collect_asset_snapshot(asset_id)
        if not snapshot:
            return {"ok": False, "error": "资产不存在"}

    missing = _compute_missing_materials(snapshot)
    title = f"{snapshot['symbol']} ({snapshot['name']}) 投研笔记"

    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            if nb:
                if recollected:
                    cur.execute("""
                        UPDATE biz.research_notebook
                        SET snapshot_json = %s, missing_json = %s, title = %s, updated_at = NOW()
                        WHERE notebook_id = %s
                        RETURNING notebook_id, asset_id, title, snapshot_json, missing_json, created_at, updated_at
                    """, (
                        json.dumps(snapshot, ensure_ascii=False, default=str),
                        json.dumps(missing, ensure_ascii=False),
                        title,
                        nb["notebook_id"],
                    ))
                else:
                    # 命中缓存：不重写快照，直接复用行数据（updated_at 保持原值）
                    cur.execute("""
                        SELECT notebook_id, asset_id, title, snapshot_json, missing_json, created_at, updated_at
                        FROM biz.research_notebook WHERE notebook_id = %s
                    """, (nb["notebook_id"],))
            else:
                cur.execute("""
                    INSERT INTO biz.research_notebook (asset_id, title, snapshot_json, missing_json)
                    VALUES (%s, %s, %s, %s)
                    RETURNING notebook_id, asset_id, title, snapshot_json, missing_json, created_at, updated_at
                """, (
                    asset_id, title,
                    json.dumps(snapshot, ensure_ascii=False, default=str),
                    json.dumps(missing, ensure_ascii=False),
                ))
            notebook = cur.fetchone()

            cur.execute("""
                SELECT message_id, role, content, citations_json, created_at
                FROM biz.research_message WHERE notebook_id = %s ORDER BY created_at, message_id
            """, (notebook["notebook_id"],))
            messages = [
                {
                    "message_id": r["message_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "citations": r["citations_json"] or [],
                    "created_at": str(r["created_at"]),
                }
                for r in cur.fetchall()
            ]
        conn.commit()

    sector = snapshot.get("sector") or "other"
    thesis = get_latest_research_thesis(asset_id)

    # 实时拼装结构化指标（与 competitors 同源），覆盖 thesis 里的旧快照值
    # 确保页面顶部关键指标与竞品对比表的行情数字一致
    structured_metrics = _build_structured_metrics_from_snapshot(snapshot, asset_id)
    # 审计 §4.2 #6：引用索引必须对齐「生成时刻」的编号来源清单，而非读取时重建的文档列表
    # （旧实现用 snapshot["sources"] 解引用 thesis 里的裸数字 citations → 指向错误来源）。
    # 旧行无 sources_json，回退到 snapshot["sources"]，保持旧行为不劣化。
    citation_sources: list = []
    if thesis:
        citation_sources = thesis.get("sources") or (snapshot.get("sources") or [])
        # 复验 P2（核验_P0证据覆盖率_96fe711 §四）：sanitize 原先只作用于论点级 citations，
        # 来源表未标 internal_dataset → 前端若按来源表判性质会拿到 None。此处补齐（幂等）。
        _mark_internal_sources(citation_sources)
        thesis["structured_metrics"] = structured_metrics
        # 审计 P0-4：结论快照 vs 实时指标背离即标「结论已过期」（价格差 >2% / OI·费率方向反转）
        thesis["drift"] = _detect_thesis_drift(thesis, structured_metrics)
        # 读取时幂等校验引用：旧 thesis 是裸数字 citations，补全 title/url + is_inferred
        _sanitize_thesis_citations(thesis, citation_sources)
        # 审计 §4.2 #5/#11/#14：按当前实时数据计算证据分级 / 确定性评分卡 / 证伪条件
        analysis = _compute_determinism(thesis, structured_metrics, missing)
        analysis["falsifiers"] = _build_falsifiers(thesis, structured_metrics)
        # 三档确定性（短/中/长）：分档 = 分证据来源，与评分卡同源实时重算，
        # 避免「blob 停在修复前、只有分数吃到修复」的新鲜度问题（方案 §2.7）。
        analysis["determinism_3tier"] = _compute_determinism_3tier(
            thesis, structured_metrics, missing)
        # 审计 §4.2 #5：推断点占比 >50% → conviction 强制锁 low 且不可上调
        if analysis["evidence"].get("conviction_locked"):
            thesis["conviction_raw"] = thesis.get("conviction")
            thesis["conviction"] = "low"
        thesis["analysis"] = analysis
        # 审计 §4.2 #15：结论版本化留痕 + 最近两版 diff
        versions = _load_thesis_versions(asset_id)
        thesis["versions"] = versions
        thesis["version_diff"] = _diff_thesis_versions(versions)
    else:
        # 降级结论：无 LLM 生成的 stance 时，基于已有数据生成机器可读结论
        # 保证 research 页面「研究结论」卡片不为空，用户至少能看到关键指标和数据概览
        thesis = _build_fallback_thesis(snapshot, structured_metrics, asset_id)
        thesis["analysis"] = _compute_determinism(thesis, structured_metrics, missing)
        thesis["analysis"]["falsifiers"] = _build_falsifiers(thesis, structured_metrics)
        thesis["analysis"]["determinism_3tier"] = _compute_determinism_3tier(
            thesis, structured_metrics, missing)
        thesis["versions"] = _load_thesis_versions(asset_id)
        thesis["version_diff"] = _diff_thesis_versions(thesis["versions"])

    # ── 催化剂决策 + 影响（P1-4 收口：投研页消费已存在的 catalyst_signal / catalyst_impact）──
    catalyst_signals = _load_catalyst_signals(asset_id)
    catalyst_impacts = _load_catalyst_impacts(asset_id)

    return {
        "ok": True,
        "data": {
            "notebook_id": notebook["notebook_id"],
            "asset_id": notebook["asset_id"],
            "title": notebook["title"],
            "sector": sector,
            "sector_label": SECTOR_LABELS.get(sector, sector),
            "missing": missing,
            "sources": snapshot["sources"],
            # 审计 §4.2 #6：带编号的引用来源清单（前端参考文献按 citation.index 解引用此表）
            "citation_sources": citation_sources,
            "structured": snapshot["structured"],
            "structured_metrics": structured_metrics,
            "counts": snapshot["counts"],
            "messages": messages,
            "thesis": thesis,
            "catalyst_signals": catalyst_signals,
            "catalyst_impacts": catalyst_impacts,
            "created_at": str(notebook["created_at"]),
            "updated_at": str(notebook["updated_at"]),
        },
    }


def _load_catalyst_signals(asset_id: int, limit: int = 20) -> list:
    """投研页决策卡：取该资产 open+confirmed 的精决策信号（P1-4 收口 / B 路径）。

    表已存在（fix_038 + fix_040），此函数仅作投研页前端消费，不建表。
    """
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT signal_id, catalyst_id, asset_id, tier, composite_score,
                           entry_price, stop_loss, take_profit, rr_ratio,
                           resonance_state, persistence, technical_state,
                           expires_at, ai_reason, investment_cycle,
                           a.title,
                           a.canonical_symbol
                    FROM biz.catalyst_signal cs
                    JOIN core.asset a ON a.asset_id = cs.asset_id
                    LEFT JOIN biz.asset_catalyst ac ON ac.catalyst_id = cs.catalyst_id
                    WHERE cs.asset_id = %s
                      AND cs.status = 'open'
                      AND cs.resonance_state = 'confirmed'
                      AND cs.tier IN ('A', 'B', 'C')
                    ORDER BY (CASE cs.tier WHEN 'A' THEN 1 WHEN 'B' THEN 2 ELSE 3 END),
                             cs.composite_score DESC
                    LIMIT %s
                    """,
                    (asset_id, limit),
                )
                cols = [d[0] for d in cur.description] if cur.description else []
                rows = cur.fetchall()
                return [dict(zip(cols, r)) for r in rows]
    except Exception:
        return []


# 报道噪声前缀（媒体名 / 日期 / 「消息」等）。真实重复的主因是同一稿件被不同媒体
# 加前缀转载，前缀不同会让同一条新闻被判成不同事件（审计 §4.2 #7 实测：Bonk Guy 事件
# 4 条标题分别以 ChainCatcher / 火星财经 / PANews 开头）。
_CATALYST_TITLE_NOISE_RE = re.compile(
    r"^(?:"
    r"(?:panews|blockbeats|chaincatcher|foresight\s*news|odaily|the\s*block|coindesk|"
    r"cointelegraph|decrypt|marsbit|火星财经|金色财经|律动|巴比特|深潮|吴说|区块律动|"
    r"今日看点|原文标题|作者)[\s:：,，、]*"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*日[\s:：,，]*"
    r"|(?:消息|快讯|报道|讯|电)[\s:：,，]*"
    r"|reported on [a-z]+\s*\d{1,2}[\s,]*"
    r")+",
    re.IGNORECASE,
)


def _catalyst_event_key(title: str) -> str:
    """事件聚类 key：先剥掉「媒体名 / 日期 / 消息」报道前缀，再归一化取前 24 字符。

    用于把同一事件的多条重复报道（如 Bonk Guy 4 条）收敛为 1 条。
    先剥前缀是必须的：同一稿件被不同媒体转载时标题正文相同、仅前缀不同，不剥则同事件
    会被判成不同事件（审计 §4.2 #7）。中英文跨语言的同事件报道无法仅靠标题归一化收敛，
    需语义聚类，属独立工单（见交付说明）。
    """
    t = title or ""
    prev = None
    while prev != t:
        prev = t
        t = _CATALYST_TITLE_NOISE_RE.sub("", t).strip()
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "", t.lower())
    return t[:24]


# 弱相关判据：命中这些「其他项目/平台」标记且不含自身标的时，判为弱相关
_WEAK_RELEVANCE_MARKERS = (
    "hyperliquid", "zhipu", "solana top", "top10 成交额", "top 10 成交额",
)


def _catalyst_relevance(item: dict, symbol: str | None, name: str | None) -> int:
    """催化剂与标的的相关性打分（审计 §4.2 #7）。

    命中自身 symbol / name / 相关交易对 → 高分；只命中其他项目标记 → 0 分（弱相关）。
    """
    text = " ".join(str(item.get(k) or "") for k in ("title", "summary", "ai_summary", "seo_keywords"))
    text_l = text.lower()
    score = 0
    if symbol and symbol.lower() in text_l:
        score += 2
    if name and name.lower() in text_l:
        score += 2
    pairs = item.get("related_pairs") or []
    if symbol and any(str(p).upper().startswith(symbol.upper()) for p in pairs):
        score += 1
    if item.get("link_source") and item.get("link_source") != "auto":
        score += 1
    if score == 0 and any(m in text_l for m in _WEAK_RELEVANCE_MARKERS):
        return 0
    return score


def _dedupe_catalyst_impacts(rows: list[dict], symbol: str | None = None,
                             name: str | None = None, limit: int = 15,
                             horizon_gate: bool = True) -> list[dict]:
    """催化剂去重 + 相关性过滤 + 窗口门控（审计 §4.2 #7）。

    - 同一事件（标题归一化相同）只保留最新一条，重复数记入 duplicate_count；
    - horizon_days=0（无时间窗口）不得进入结论，标记 excluded_reason='no_horizon'；
    - 相关性打分为 0 的弱相关条目标记 excluded_reason='weak_relevance'；
    - 被排除项仍保留在列表中（带 excluded 标记），供前端「已过滤」区展示。
    """
    seen: dict[str, dict] = {}
    kept: list[dict] = []
    for r in rows:
        item = dict(r)
        title = item.get("title") or ""
        item["duplicate_count"] = 1
        item["relevance_score"] = _catalyst_relevance(item, symbol, name)
        # 去重：同一事件聚类只保留最新（查询已按 published_at DESC）
        key = _catalyst_event_key(title)
        if key and key in seen:
            seen[key]["duplicate_count"] = seen[key].get("duplicate_count", 1) + 1
            continue
        if key:
            seen[key] = item
        kept.append(item)

    for item in kept:
        if horizon_gate and item.get("horizon_days") in (0, None):
            item["excluded_reason"] = "no_horizon"
        elif item.get("relevance_score", 0) == 0:
            item["excluded_reason"] = "weak_relevance"
    # 先按发布时间倒序（稳定排序），再把可消费项（未被排除）提到前面
    kept.sort(key=lambda x: str(x.get("published_at") or ""), reverse=True)
    kept.sort(key=lambda x: 0 if not x.get("excluded_reason") else 1)
    return kept[:limit]


def _load_catalyst_impacts(asset_id: int, window_days: int = 90) -> list:
    """投研页催化剂影响卡：取该资产近 N 天事件×资产的定向影响推导（P1-4 收口 / A 路径）。

    消费 catalyst_impact（规则推导，零 LLM）。失败静默降级为空。
    审计 §4.2 #7：读取后做事件聚类去重 + 相关性过滤 + horizon 门控。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    "SELECT canonical_symbol, canonical_name FROM core.asset WHERE asset_id = %s",
                    (asset_id,),
                )
                arow = cur.fetchone()
                symbol = arow["canonical_symbol"] if arow else None
                name = arow["canonical_name"] if arow else None
                cur.execute(
                    """
                    SELECT ci.impact_direction, ci.impact_strength, ci.horizon_days,
                           ac.catalyst_id, ac.title, ac.published_at,
                           ac.source_url, ac.event_category, ac.ai_summary,
                           ac.seo_keywords, ac.related_pairs
                    FROM biz.catalyst_impact ci
                    JOIN biz.asset_catalyst ac ON ac.catalyst_id = ci.catalyst_id
                    WHERE ci.asset_id = %s
                      AND ac.published_at >= NOW() - make_interval(days => %s)
                    ORDER BY ac.published_at DESC
                    LIMIT 30
                    """,
                    (asset_id, window_days),
                )
                raw = [dict(r) for r in cur.fetchall()]
                return _dedupe_catalyst_impacts(raw, symbol=symbol, name=name)
    except Exception:
        return []


def _build_fallback_thesis(snapshot: dict, structured_metrics: dict, asset_id: int) -> dict:
    """降级结论：无 LLM 生成的 stance 时，基于已有结构化数据生成机器可读结论。

    保证 research 页面「研究结论」卡片不为空，用户至少能看到：
    - 数据覆盖度概览（哪些维度有数据、哪些缺失）
    - 关键市场指标（价格/市值/成交量等）
    - 近期异动信号摘要
    - 明确的「待人工研判」标记，避免误导

    不编造 stance/conviction，统一标记为 neutral / 0，
    thesis 正文全部来自真实数据，不做任何主观推断。
    """
    import datetime

    structured = snapshot.get("structured") or {}
    sources = snapshot.get("sources") or []
    counts = snapshot.get("counts") or {}

    # ── 1. 统计各维度数据覆盖度 ──
    coverage = []
    market = structured_metrics.get("market") or {}
    if market.get("price") is not None:
        coverage.append("行情数据")
    tokenomics = structured_metrics.get("tokenomics") or {}
    if tokenomics:
        coverage.append("代币经济")
    onchain = structured_metrics.get("onchain") or {}
    if onchain:
        coverage.append("链上持仓")
    social = structured_metrics.get("social") or {}
    if social:
        coverage.append("社交热度")
    derivatives = structured_metrics.get("derivatives") or {}
    if derivatives:
        coverage.append("衍生品")
    unlock = structured_metrics.get("unlock") or {}
    if unlock:
        coverage.append("解锁日历")

    # ── 2. 尝试获取异动信号摘要（不抛异常，失败则跳过） ──
    signal_summary = ""
    try:
        sig_result = detect_asset_signals(asset_id)
        signals = sig_result.get("signals") or []
        if signals:
            critical = [s for s in signals if s.get("severity") == "critical"]
            warning = [s for s in signals if s.get("severity") == "warning"]
            parts = []
            if critical:
                parts.append(f"{len(critical)} 个高危信号")
            if warning:
                parts.append(f"{len(warning)} 个警告信号")
            info_count = len(signals) - len(critical) - len(warning)
            if info_count > 0:
                parts.append(f"{info_count} 个提示信号")
            signal_summary = "；".join(parts)
    except Exception:
        pass

    # ── 3. 拼装 thesis 正文（纯事实陈述，无主观判断） ──
    thesis_items = []

    # 数据覆盖度
    if coverage:
        thesis_items.append({
            "point": f"当前已采集 {len(coverage)} 个维度数据：{', '.join(coverage)}。",
            "citations": [],
            "is_inferred": False,
        })
    else:
        thesis_items.append({
            "point": "当前暂无结构化数据，建议先等待数据采集完成。",
            "citations": [],
            "is_inferred": False,
        })

    # 市场关键指标摘要
    price = market.get("price")
    mcap = market.get("market_cap")
    change_24h = market.get("change_24h")
    if price is not None or mcap is not None:
        parts = []
        if price is not None:
            parts.append(f"价格 ${price:,.4f}" if price < 1 else f"价格 ${price:,.2f}")
        if mcap is not None:
            if mcap >= 1e9:
                parts.append(f"市值 ${mcap/1e9:.2f}B")
            elif mcap >= 1e6:
                parts.append(f"市值 ${mcap/1e6:.2f}M")
            else:
                parts.append(f"市值 ${mcap:,.0f}")
        if change_24h is not None:
            direction = "上涨" if change_24h >= 0 else "下跌"
            parts.append(f"24h {direction} {abs(change_24h):.2f}%")
        if parts:
            thesis_items.append({
                "point": "市场概览：" + "，".join(parts) + "。",
                "citations": [],
                "is_inferred": False,
            })

    # 异动信号
    if signal_summary:
        thesis_items.append({
            "point": f"近期异动检测：{signal_summary}，详见异动信号卡片。",
            "citations": [],
            "is_inferred": False,
        })

    # 资料数量
    total_sources = len(sources)
    if total_sources > 0:
        thesis_items.append({
            "point": f"资料库已收录 {total_sources} 条资料来源，可在对话区提问获取深度分析。",
            "citations": [],
            "is_inferred": False,
        })

    # 明确提示：这是机器生成的降级结论
    thesis_items.append({
        "point": "⚠️ 本结论为系统自动生成的数据概览，尚未经过 AI 深度研判。点击「生成研究结论」可获取基于四维框架的完整分析。",
        "citations": [],
        "is_inferred": True,
    })

    # ── 4. 关键指标（直接透传 structured_metrics.market） ──
    key_metrics = {}
    if market.get("price") is not None:
        key_metrics["price"] = market["price"]
    if market.get("market_cap") is not None:
        key_metrics["market_cap"] = market["market_cap"]
    if market.get("fdv") is not None:
        key_metrics["fdv"] = market["fdv"]
    if market.get("volume_24h") is not None:
        key_metrics["volume_24h"] = market["volume_24h"]
    if market.get("change_24h") is not None:
        key_metrics["change_24h"] = market["change_24h"]

    return {
        "thesis_id": 0,  # 0 表示降级结论，非数据库记录
        "asset_id": asset_id,
        "stance": "neutral",  # 无立场，避免误导
        "conviction": 0,  # 零置信度
        "thesis": thesis_items,
        "dimensions": None,  # 无四维框架分析
        "key_metrics": key_metrics,
        "risks": [],
        "catalysts": [],
        "source_notebook_id": None,
        "is_fallback": True,  # 标记为降级结论，前端可据此展示不同样式
        "created_at": str(datetime.datetime.now()),
        "updated_at": str(datetime.datetime.now()),
        "structured_metrics": structured_metrics,
    }


def ask_research_notebook(notebook_id: int, question: str, log=None) -> dict:
    """基于笔记本资料库进行 AI 问答（所有回答来自资料库并标注引用）。"""
    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    question = (question or "").strip()
    if not question:
        return {"ok": False, "error": "问题为空"}

    from crypto_research.config import get_settings
    from crypto_research.clients.llm_client import LLMClient, extract_json_from_llm_response

    settings = get_settings(require_database=True)
    llm = LLMClient(settings, rpm=30)
    if not llm.is_available():
        return {"ok": False, "error": "LLM 未配置，无法问答"}

    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("SELECT * FROM biz.research_notebook WHERE notebook_id = %s", (notebook_id,))
            nb = cur.fetchone()
        if not nb:
            return {"ok": False, "error": "笔记本不存在"}

        snapshot = nb.get("snapshot_json") or {}
        sources = _build_research_sources(snapshot)
        if not sources:
            return {"ok": False, "error": "该代币暂无投研资料，无法问答"}

        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "INSERT INTO biz.research_message (notebook_id, role, content) VALUES (%s, 'user', %s) "
                "RETURNING message_id, role, content, citations_json, created_at",
                (notebook_id, question),
            )
            user_msg = cur.fetchone()
        conn.commit()

    _emit("构建资料上下文并调用 LLM...")
    context = _format_research_context(sources)
    if len(context) > 40000:
        context = context[:40000]

    system_prompt = (
        "你是一个加密货币投研助手。请严格只依据下面「资料库」中的内容回答用户问题，"
        "不要使用资料库之外的任何知识或猜测。\n"
        "引用资料时，在相应句子末尾用 [编号] 标注来源，例如 [1] 或 [2][3]。\n"
        "如果资料库中没有相关信息，请直接说明「资料库中未找到相关信息」，不要编造。\n"
        "只输出 JSON，不要输出其他内容。JSON 格式："
        '{"answer": "你的回答（Markdown 文本，含 [编号] 引用）", '
        '"citations": [{"index": 1, "quote": "被引用的原文片段（不超过40字）"}]}'
    )
    user_prompt = (
        f"资料库如下：\n\n{context}\n\n"
        f"用户问题：{question}\n\n请回答。"
    )

    try:
        raw = llm.chat(system_prompt, user_prompt, temperature=0.2, max_tokens=4096, response_format={"type": "json_object"})
    except Exception as e:
        return {"ok": False, "error": f"LLM 调用失败: {e}"}

    try:
        est = extract_json_from_llm_response(raw)
    except Exception as e:
        return {"ok": False, "error": f"AI 返回解析失败: {e}"}

    answer = (est.get("answer") or "").strip()
    if not answer:
        answer = "（AI 未返回有效回答）"

    citations = []
    seen_idx = set()
    for c in est.get("citations") or []:
        try:
            idx = int(c.get("index", 0))
        except (TypeError, ValueError):
            continue
        if idx < 1 or idx > len(sources) or idx in seen_idx:
            continue
        seen_idx.add(idx)
        s = sources[idx - 1]
        citations.append({
            "index": idx,
            "title": s.get("title") or s.get("url") or "",
            "url": s.get("url"),
            "quote": str(c.get("quote", ""))[:200],
        })

    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                INSERT INTO biz.research_message (notebook_id, role, content, citations_json)
                VALUES (%s, 'assistant', %s, %s)
                RETURNING message_id, role, content, citations_json, created_at
            """, (notebook_id, answer, json.dumps(citations, ensure_ascii=False)))
            assistant_msg = cur.fetchone()
            cur.execute("UPDATE biz.research_notebook SET updated_at = NOW() WHERE notebook_id = %s", (notebook_id,))
        conn.commit()

    _emit("问答完成")
    return {
        "ok": True,
        "data": {
            "message": {
                "message_id": assistant_msg["message_id"],
                "role": assistant_msg["role"],
                "content": assistant_msg["content"],
                "citations": citations,
                "created_at": str(assistant_msg["created_at"]),
            },
            "user_message_id": user_msg["message_id"],
        },
    }


# ── 研究结论 / 评级（结构化沉淀） ──


def _thesis_row_to_dict(row) -> dict:
    """把 research_thesis 行转成可序列化 dict。"""
    if not row:
        return None
    thesis_json = row["thesis_json"] or []
    # thesis_json 可能是 list（旧格式，纯论点列表）或 dict（新格式，含 dimensions + 旧字段）
    if isinstance(thesis_json, dict):
        thesis_list = thesis_json.get("thesis") or []
        dimensions = thesis_json.get("dimensions") or None
    else:
        thesis_list = thesis_json
        dimensions = None
    return {
        "thesis_id": row["thesis_id"],
        "asset_id": row["asset_id"],
        "stance": row["stance"],
        "conviction": row["conviction"],
        "thesis": thesis_list,
        "dimensions": dimensions,
        "key_metrics": row["key_metrics_json"] or {},
        "risks": row["risks_json"] or [],
        "catalysts": row["catalysts_json"] or [],
        "source_notebook_id": row["source_notebook_id"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        # 审计 §4.2 #6/#15：生成时刻的来源清单与确定性快照（旧行可能无此两列）
        "sources": row.get("sources_json") or [],
        "analysis": row.get("analysis_json") or {},
    }


def _is_self_serving_source(s: dict) -> bool:
    """判断引用源是否为项目方自引页面（官网交易页/产品页等非独立信源）。

    这类页面不能作为事实引用的依据（循环引用），在后处理中过滤掉。
    判定：类型为 official_website 且 URL 有具体子路径（非首页）。
    """
    if s.get("type") != "official_website":
        return False
    url = (s.get("url") or "").rstrip("/")
    # 去掉协议和域名，看是否有路径
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        path = parsed.path.rstrip("/")
        # 有具体子路径（如 /trade、/product、/usdf 等）= 产品/交易页
        if path and path != "":
            return True
    except Exception:
        pass
    return False


def _mark_internal_sources(sources: list | None) -> list:
    """就地给来源表补 `internal_dataset` 标记（复验 P2，核验_P0证据覆盖率_96fe711 §四）。

    与 `_sanitize*_citations` 回填论点级引用的判据逐字一致：**无 URL 即内部数据类别**
    （结构化数据类别，不可核验、只可用于展示）。兼容旧存量行（`sources_json` 由修复前
    代码写入，无该标记 ⇒ 原样返回 None，前端无法判别来源性质）。幂等，可重复调用。
    """
    for s in (sources or []):
        if isinstance(s, dict):
            s["internal_dataset"] = bool(s.get("internal_dataset")) \
                or not str(s.get("url") or "").strip()
    return sources or []


def _sanitize_thesis_citations(thesis_data: dict | None, sources: list[dict]) -> dict | None:
    """读取时幂等校验 thesis/risks 的引用：过滤越界/重复/自引，补充 title/url，无引用标记推断。

    旧 thesis 是落库快照（citations 为裸数字如 [1,3]，无 title/url，无 is_inferred），
    每次读取时用当前 sources 列表做后处理，确保前端展示一致。
    """
    if not thesis_data:
        return thesis_data

    def _sanitize(items: list[dict]) -> list[dict]:
        cleaned = []
        for item in items:
            cites = []
            seen_idx = set()
            homepage_only = True  # 审计 §4.2 #6：是否「只有官网首页」这类万能引用
            for c in item.get("citations") or []:
                try:
                    if isinstance(c, dict):
                        idx = int(c.get("index", 0))
                    else:
                        idx = int(c)
                except (TypeError, ValueError):
                    continue
                if idx < 1 or idx > len(sources) or idx in seen_idx:
                    continue
                s = sources[idx - 1]
                # 过滤项目官网交易页/产品页的自引（循环引用）
                if _is_self_serving_source(s):
                    continue
                if not _is_homepage_source(s):
                    homepage_only = False
                seen_idx.add(idx)
                cites.append({
                    "index": idx,
                    "title": s.get("title") or s.get("url") or "",
                    "url": s.get("url") or "",
                    # 复验 FIX-DETERMINACY-002 §五（P0）：内部数据类别无 URL，仅供展示，
                    # 不计入有效引用（sources 按位置索引，只能标记不能删条目）。
                    # 兼容旧存量行（sources_json 无该标记）：无 URL 即内部数据类别。
                    "internal_dataset": bool(s.get("internal_dataset"))
                    or not str(s.get("url") or "").strip(),
                })
            text = item.get("point") or item.get("risk") or ""
            # 审计 §4.2 #6：禁止「官网首页」作为数值类结论的唯一引用——
            # 首页对「资金费率 0.0206%」这类数值结论零证明力，应退回「推断」。
            if cites and homepage_only and _NUMERIC_POINT_RE.search(str(text)):
                cites = []
            new_item = dict(item)
            new_item["citations"] = cites
            # 复验 FIX-DETERMINACY-002 §五（P0）：有据 = 至少一条引用带可核验 URL；
            # 仅引用内部数据类别（url 全空）视同推断，与 _compute_evidence_stats 同口径。
            new_item["is_inferred"] = not _has_valid_citation(new_item)
            cleaned.append(new_item)
        return cleaned

    thesis_data["thesis"] = _sanitize(thesis_data.get("thesis") or [])
    thesis_data["risks"] = _sanitize(thesis_data.get("risks") or [])

    # 四维框架引用校验
    dimensions = thesis_data.get("dimensions")
    if isinstance(dimensions, dict):
        for dim_key in ("valuation", "supply", "sentiment", "catalyst"):
            dim = dimensions.get(dim_key)
            if isinstance(dim, dict):
                dim["points"] = _sanitize(dim.get("points") or [])

    return thesis_data


# ── 审计 §4.2 #5/#6/#11/#14（2026-09-26）：证据分级 / 引用对齐 / 证伪条件 / 确定性门控 ──

# 数值类结论判定：含货币符号、百分号、数量级或两位数以上数字
_NUMERIC_POINT_RE = re.compile(
    r"(\$\s*\d|\d[\d,]*\.?\d*\s*%|\d[\d,]*\.?\d*\s*(?:万|亿|百万|千万)|\b\d{2,}(?:\.\d+)?\b)"
)

_DETERMINISM_WEIGHTS = {"coverage": 0.35, "freshness": 0.25, "consistency": 0.25, "sample": 0.15}
# 三档：≥70 可下注 / 40–69 仅观察 / <40 不可用于决策
_DETERMINISM_TIERS = ((70.0, "actionable", "可下注"), (40.0, "watch", "仅观察"), (0.0, "unusable", "不可用于决策"))
# C4（FIX-DETERMINACY-002，2026-09-27）：零证据（coverage=0）结论的确定性分封顶值。
# 必须严格低于「仅观察」档下沿（_DETERMINISM_TIERS 中 watch=40.0）——原为散落字面量 39.9，
# 距下沿仅 0.1，若日后微调 _DETERMINISM_WEIGHTS 把裸分抬高，零证据结论就可能滑进「仅观察」。
# 故写死为具名常量、不随权重浮动；< 40.0 的边界由探针断言钉死（test_research_determinacy_20260926）。
_ZERO_EVIDENCE_SCORE_CAP = 39.9

# ── 三档确定性（短 S / 中 M / 长 L）：分档 = 分证据来源 ─────────────────────
# 设计详见 04_架构与代码方案/投研页三档确定性可落地方案_2026-09-27.md §2。
#   · 短期档 S：证据是结构化量化数据，口径 = 「可复现性」（存在 + 采集时间 + 新鲜度），
#               不适用「URL 引用可核验」口径 ⇒ 不受 _ZERO_EVIDENCE_SCORE_CAP 封顶。
#               防骗等价护栏：① 输入必须取自结构化表且带 fetched_at；② 输出只描述
#               资金面状态与数据完整度，不输出方向概率；③ 不消费 _compute_evidence_stats()
#               （防文本口径混回量化档），三条由探针钉死。
#   · 中期档 M：证据是文本论点，沿用 URL 引用口径 + 39.9 封顶。
#   · 长期档 L：先过「存在性硬门槛」（审计 / 公开代码库 / 治理），三项全 1 才进入加权；
#               任一为 0 ⇒ not_evaluable，且结构上不被 S/M 档拉升。
# 权重与阈值为经验初值、未回测校准：当前无 thesis 级前向收益样本，回测框架
# （backtest_opportunities.py）最长持有期 30 天且对象是机会清单而非结论，无法校准
# 中/长档（方案 §1.3）。校准基建见方案 §5。
_TIER_CALIBRATION = "uncalibrated"
_TIER_CALIBRATION_NOTE = "经验初值·未校准（无 thesis 级前向样本）"

# 论点 kind → 期限。覆盖 _iter_thesis_points 全部产出；未命中返回 None。
_HORIZON_BY_KIND = {
    "sentiment": "s",   # 社交热度 / 拥挤度 / KOL 情绪 → 近端
    "supply": "s",      # 筹码集中度 / 鲸鱼抛压 → 近端
    "catalyst": "m",    # 催化剂日程 / 上所 / 路线图
    "risk": "m",        # 风险点多数落在事件窗口
    "thesis": "m",      # 汇总论点，保守归中档
    "valuation": "l",   # 代币经济学 / 基本面锚
}
_HORIZON_LABELS = {"s": "短期", "m": "中期", "l": "长期"}
# 未标注期限的论点保守归中档（中档受 39.9 封顶），单独计数以便提示，不静默丢弃。
_HORIZON_DEFAULT = "m"

# 短期档量化输入：key → (展示名, structured_metrics 取值路径)。
# 「近端解锁状态」另按 unlock.next_unlock_date / data_available 单独判定。
_SHORT_TERM_INPUTS = (
    ("cvd", "CVD 24h", ("derivatives", "cvd_ratio_24h")),
    ("oi", "OI 变化 24h", ("derivatives", "oi_change_24h_pct")),
    ("funding", "资金费率", ("derivatives", "funding_rate_pct")),
    ("pressure", "抛压评分", ("pressure", "pressure_score")),
)
_SHORT_TERM_WEIGHTS = {"completeness": 0.5, "freshness": 0.3, "consistency": 0.2}
_SHORT_TERM_FRESH_MAX_H = 24.0
_SHORT_TERM_FRESH_SOFT_H = 168.0
# 分母 = 4 项量化输入 + 1 项近端解锁状态
_SHORT_TERM_INPUT_TOTAL = len(_SHORT_TERM_INPUTS) + 1

# 中/长档权重刻意不含 consistency：_consistency_dim 只读 24h 衍生品
# （funding / OI / CVD），对「2~12 周」与「季度~年」两个维度无语义（方案 §1.2），
# 故按期限适配子分重配权重，而不是把短线字段乘一个长期权重。
_TIER_WEIGHTS_3 = {
    "m": {"coverage": 0.50, "freshness": 0.20, "sample": 0.30},
    "l": {"coverage": 0.55, "freshness": 0.15, "sample": 0.30},
}
# 长期档存在性硬门槛：三项存在性任一为 0 → 长期档不可评估。
_LONG_TERM_EXISTENCE_KEYS = (
    ("audit_report", "第三方审计报告"),
    ("github_repo", "公开代码库"),
    ("dao_governance", "治理机制"),
)
_NEAR_UNLOCK_DAYS = 14     # 短期档「临近解锁」窗口
_NEAR_UNLOCK_PCT = 5.0     # 窗口内解锁占比超过该值 ⇒ 明确反向
_M_HORIZON_MIN_DAYS = 14   # 中期档「可验证窗口」下沿
_M_HORIZON_MAX_DAYS = 90   # 中期档「可验证窗口」上沿

# 投研资料 key → (期限, 缺失性质)。缺失性质：
#   collectable    —— 可采集，补齐即提升对应档位分数
#   existence_gate —— 长期档存在性门槛项，缺失则长期档不可评估
#                     （Launchpool / Meme 类通常结构缺失、难以补齐，但不做绝对断言）
_MATERIAL_HORIZON = {
    "onchain_holder_data": ("s", "collectable"),
    "social_heat": ("s", "collectable"),
    "contract_address": ("s", "collectable"),
    "token_unlock_data": ("m", "collectable"),
    "exchange_listing": ("m", "collectable"),
    "major_event_announcement": ("m", "collectable"),
    "onchain_abnormal_event": ("m", "collectable"),
    "tge_ido_info": ("m", "collectable"),
    "competitor_material": ("m", "collectable"),
    "lp_liquidity_info": ("m", "collectable"),
    "treasury_multisig": ("m", "collectable"),
    "team_vc": ("l", "collectable"),
    "roadmap": ("l", "collectable"),
    "third_party_rating": ("l", "collectable"),
    "whitepaper_docs": ("l", "collectable"),
    "official_website": ("l", "collectable"),
    "tokenomics": ("l", "collectable"),
    "bug_bounty": ("l", "collectable"),
    "audit_report": ("l", "existence_gate"),
    "github_repo": ("l", "existence_gate"),
    "dao_governance": ("l", "existence_gate"),
}
_MISSING_NATURE_LABELS = {
    "collectable": "可采集",
    "existence_gate": "长期档存在性门槛",
}


def _is_homepage_source(s: dict) -> bool:
    """官网首页（official_website 且无具体路径）——不能作为数值类结论的唯一引用。"""
    if s.get("type") != "official_website":
        return False
    url = (s.get("url") or "").rstrip("/")
    if not url:
        return False
    try:
        from urllib.parse import urlparse
        return not urlparse(url).path.strip("/")
    except Exception:
        return False


def _horizon_for_kind(kind: str) -> str | None:
    """论点 kind → 期限（s/m/l）。未标注返回 None（由调用方计数，不静默落档）。"""
    return _HORIZON_BY_KIND.get(kind)


def _iter_thesis_points(thesis_data: dict) -> list[dict]:
    """遍历结论全部论点（thesis / risks / 四维 points）。

    每项附带 `horizon`（s/m/l，未标注为 None）——三档确定性按此切分论点，
    而不是给同一批论点换个权重（方案 §2.1）。
    """
    out = []
    for item in thesis_data.get("thesis") or []:
        if isinstance(item, dict):
            out.append({"kind": "thesis", "horizon": _horizon_for_kind("thesis"), "item": item})
    for item in thesis_data.get("risks") or []:
        if isinstance(item, dict):
            out.append({"kind": "risk", "horizon": _horizon_for_kind("risk"), "item": item})
    dims = thesis_data.get("dimensions")
    if isinstance(dims, dict):
        for dim_key in ("valuation", "supply", "sentiment", "catalyst"):
            dim = dims.get(dim_key)
            if isinstance(dim, dict):
                for item in dim.get("points") or []:
                    if isinstance(item, dict):
                        out.append({"kind": dim_key, "horizon": _horizon_for_kind(dim_key),
                                    "item": item})
    return out


def _citation_urls(item: dict) -> list[str]:
    """提取论点引用中「可核验」的 URL（复验 FIX-DETERMINACY-002 §五 P0）。

    读取/生成两侧的 _sanitize*_citations 已把引用补成 {index,title,url}；此处只认 url 非空：
    - 旧格式裸数字索引（无 url）
    - 指向内部数据类别（代币经济学数据 / 链上持仓数据 / 代币解锁数据 / 合约地址）的引用
    均不计入有效引用 —— 「citations 数组非空」本身不构成证据。
    """
    urls = []
    for c in item.get("citations") or []:
        if isinstance(c, dict):
            u = str(c.get("url") or "").strip()
            if u:
                urls.append(u)
    return urls


def _has_valid_citation(item: dict) -> bool:
    """论点是否至少有一条带 URL 的可核验引用（同 _compute_evidence_stats 口径）。"""
    return bool(_citation_urls(item))


def _compute_evidence_stats(thesis_data: dict, points: list | None = None) -> dict:
    """证据分级统计（审计 §4.2 #5）：总论点 / 有效引用 / 弱引用 / 推断 / 推断占比。

    inferred_ratio > 50% 时 conviction 强制锁 low 且不可上调。

    复验 FIX-DETERMINACY-002 §五（P0）：原实现只判 citations 数组非空，导致 28 条空 URL 的
    内部数据类别引用把 coverage 撑到 1.0（PONS 91.3/actionable）。现仅「≥1 条引用带非空 URL」
    计为 cited，其余有引用但全空的记为 weak_cited_points，同样按推断处理。

    `points` 可选：由调用方传入已切分的论点子集（三档确定性按期限分别统计），
    缺省仍遍历全部论点 —— 默认行为与口径完全不变。
    """
    points = _iter_thesis_points(thesis_data) if points is None else points
    total = len(points)
    cited = 0
    weak_cited = 0
    for p in points:
        if not (p["item"].get("citations") or []):
            continue
        if _has_valid_citation(p["item"]):
            cited += 1
        else:
            weak_cited += 1
    if total == 0:
        return {"total_points": 0, "cited_points": 0, "weak_cited_points": 0,
                "inferred_points": 0, "inferred_ratio": None, "conviction_locked": False}
    ratio = round((total - cited) / total, 4)
    return {"total_points": total, "cited_points": cited,
            "weak_cited_points": weak_cited,
            "inferred_points": total - cited, "inferred_ratio": ratio,
            "conviction_locked": ratio > 0.5}


def _freshness_dim(sm: dict) -> tuple[float, list]:
    """数据新鲜度子分：market/unlock/derivatives 三档平均（≤24h=1.0 / ≤168h=0.5 / 否则 0）。"""
    fresh = (sm or {}).get("data_freshness") or {}
    parts, notes = [], []
    for key, label in (("market", "行情"), ("unlock", "解锁"), ("derivatives", "衍生品")):
        info = fresh.get(key) or {}
        age = info.get("age_hours")
        if age is None:
            parts.append(0.5)
            notes.append(f"{label}:无时效信息")
        elif age <= 24:
            parts.append(1.0)
        elif age <= 168:
            parts.append(0.5)
            notes.append(f"{label}:{age:.0f}h 偏旧")
        else:
            parts.append(0.0)
            notes.append(f"{label}:{age:.0f}h 严重滞后")
    if not parts:
        return 0.5, ["无数据时效信息"]
    return sum(parts) / len(parts), notes


def _consistency_dim(sm: dict) -> tuple[float, list]:
    """信号一致性子分：资金费率 / OI 变化 / CVD 三者方向是否一致。"""
    deriv = (sm or {}).get("derivatives") or {}

    def _sign(v):
        if v is None:
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return 1 if v > 0 else (-1 if v < 0 else 0)

    def _pick(*keys):
        for k in keys:
            if deriv.get(k) is not None:
                return deriv.get(k)
        return None

    known = [s for s in (
        _sign(_pick("funding_rate_pct", "funding_rate")),
        _sign(_pick("oi_change_24h_pct", "oi_change_24h")),
        _sign(_pick("cvd_ratio_24h", "cvd_24h_usd")),
    ) if s is not None]
    if len(known) < 2:
        return 0.4, ["衍生品方向数据不足"]
    if len(set(known)) == 1:
        return 1.0, ["资金费率/OI/CVD 方向一致"]
    pos, neg = known.count(1), known.count(-1)
    if len(known) >= 3 and max(pos, neg) >= len(known) - 1:
        return 0.6, ["资金费率/OI/CVD 多数同向"]
    return 0.3, ["资金费率/OI/CVD 方向分裂"]


def _sample_dim(missing: list | None) -> tuple[float, list]:
    """样本充足度子分：资料覆盖完整度（present / 总数）。"""
    if missing:
        total = len(missing)
        present = sum(1 for m in missing if m.get("present"))
        return (present / total if total else 0.0), [f"资料完整度 {present}/{total}"]
    return 0.5, ["无资料完整度信息"]


def _compute_determinism(thesis_data: dict, structured_metrics: dict,
                         missing: list | None = None) -> dict:
    """确定性评分卡（审计 §4.2 #14）：0–100 分 + 三档 + 四维拆解。

    Determinism = 证据覆盖率×0.35 + 数据新鲜度×0.25 + 信号一致性×0.25 + 样本充足度×0.15
    """
    ev = _compute_evidence_stats(thesis_data)
    coverage = (ev["cited_points"] / ev["total_points"]) if ev["total_points"] else 0.0
    fresh, f_notes = _freshness_dim(structured_metrics)
    cons, c_notes = _consistency_dim(structured_metrics)
    sample, s_notes = _sample_dim(missing)
    breakdown = {
        "coverage": round(coverage, 4),
        "freshness": round(fresh, 4),
        "consistency": round(cons, 4),
        "sample": round(sample, 4),
    }
    score = round(100.0 * sum(breakdown[k] * _DETERMINISM_WEIGHTS[k] for k in _DETERMINISM_WEIGHTS), 1)
    tier_code, tier_label = "unusable", "不可用于决策"
    for threshold, code, label in _DETERMINISM_TIERS:
        if score >= threshold:
            tier_code, tier_label = code, label
            break
    # 审计 §4.2 #6/#14：修复「官网首页万能引用」后，PONS 实测 21 个论点 0 条可核验引用
    # （coverage=0）。零证据的结论不得进入「仅观察」及以上档位——新鲜度/一致性/样本量
    # 再好看，也替代不了证据本身。故 coverage=0 时强制封顶到「不可用于决策」档上沿。
    if coverage == 0:
        score = min(score, _ZERO_EVIDENCE_SCORE_CAP)
        tier_code, tier_label = "unusable", "不可用于决策"
        notes = [f"全部论点为推断、无一条可核验引用 → 确定性分封顶 {_ZERO_EVIDENCE_SCORE_CAP}（不可用于决策）"]
    else:
        notes = []
    # 复验 FIX-DETERMINACY-002 §五（P0）：有 citations 但 url 全空（内部数据类别）单列提示，
    # 避免「形式上有引用」被误读为有据。
    if ev.get("weak_cited_points"):
        notes.append(
            f"{ev['weak_cited_points']} 个论点仅引用内部数据类别（无 URL，不可核验），不计入有效引用"
        )
    return {
        "score": score,
        "tier": tier_code,
        "tier_label": tier_label,
        "weights": dict(_DETERMINISM_WEIGHTS),
        "breakdown": breakdown,
        "notes": f_notes + c_notes + s_notes + notes,
        "evidence": ev,
    }


# ── 三档确定性（短 S / 中 M / 长 L）──────────────────────────────────────

def _tier_of(score: float) -> tuple[str, str]:
    """分数 → (tier_code, tier_label)，复用既有三档门槛（70 / 40 / 0）。"""
    for threshold, code, label in _DETERMINISM_TIERS:
        if score >= threshold:
            return code, label
    return "unusable", "不可用于决策"


def _sm_get(node, path: tuple):
    """按路径从 structured_metrics 安全取值，任一层非 dict 即返回 None。"""
    for seg in path:
        if not isinstance(node, dict):
            return None
        node = node.get(seg)
    return node


def _days_until(date_str) -> float | None:
    """距今剩余天数（负值 = 已过期）。无法解析返回 None。"""
    if not date_str:
        return None
    raw = str(date_str).strip()
    _dt = None
    try:
        _dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            _dt = datetime.strptime(raw[:10], "%Y-%m-%d")
        except ValueError:
            return None
    _now = datetime.now(_dt.tzinfo) if _dt.tzinfo else datetime.now()
    return (_dt - _now).total_seconds() / 86400.0


def _tier_point_sets(thesis_data: dict) -> dict:
    """按期限切分论点。

    未标注期限的论点归入中档（保守：中档受 39.9 封顶）并单独计数，
    既不放任其进入短期量化档，也不静默丢弃。
    """
    buckets: dict[str, list[dict]] = {"s": [], "m": [], "l": []}
    unmapped = 0
    for p in _iter_thesis_points(thesis_data):
        h = p.get("horizon")
        if h not in buckets:
            unmapped += 1
            buckets[_HORIZON_DEFAULT].append(p)
            continue
        buckets[h].append(p)
    return {"buckets": buckets, "unmapped": unmapped}


def _short_term_evidence(sm: dict) -> dict:
    """短期档证据：结构化量化数据的「可复现性」，不走 URL 引用口径。

    防骗等价护栏：输入只取结构化表字段（存在即证明已采集），输出只给
    完整度/新鲜度/方向一致，不给方向概率。
    """
    present, absent = [], []
    for key, label, path in _SHORT_TERM_INPUTS:
        if _to_float(_sm_get(sm, path)) is not None:
            present.append(key)
        else:
            absent.append(label)
    unlock = sm.get("unlock") or {}
    # 「无解锁事件」也是有效判定结果（表示已查明），故 data_available 亦计为就位
    if unlock.get("data_available") is True or unlock.get("next_unlock_date"):
        present.append("unlock")
    else:
        absent.append("近端解锁状态")

    age = _sm_get(sm, ("data_freshness", "derivatives", "age_hours"))
    fresh_notes = []
    if age is None:
        freshness = 0.0
        fresh_notes.append("衍生品无时效信息")
    else:
        age = float(age)
        if age <= _SHORT_TERM_FRESH_MAX_H:
            freshness = 1.0
        elif age <= _SHORT_TERM_FRESH_SOFT_H:
            freshness = 0.5
            fresh_notes.append(f"衍生品 {age:.0f}h 偏旧")
        else:
            freshness = 0.0
            fresh_notes.append(f"衍生品 {age:.0f}h 严重滞后")

    consistency, cons_notes = _consistency_dim(sm)
    return {
        "present": present, "absent": absent,
        "completeness": round(len(present) / _SHORT_TERM_INPUT_TOTAL, 4),
        "freshness": round(freshness, 4),
        "consistency": round(consistency, 4),
        "notes": fresh_notes + cons_notes,
    }


def _near_unlock_pressure(sm: dict) -> dict:
    """临近解锁压力：下个解锁在 _NEAR_UNLOCK_DAYS 天内且占比 > _NEAR_UNLOCK_PCT。"""
    unlock = sm.get("unlock") or {}
    days = _days_until(unlock.get("next_unlock_date"))
    pct = _to_float(unlock.get("next_unlock_pct"))
    hit = bool(days is not None and days <= _NEAR_UNLOCK_DAYS
               and pct is not None and pct > _NEAR_UNLOCK_PCT)
    return {"hit": hit,
            "days": round(days, 1) if days is not None else None,
            "pct": pct}


def _short_term_gate(st: dict, near: dict, sm: dict) -> dict:
    """短期闸门：结构条件（方案 §2.5），非绝对分数；未校准。"""
    cvd = _to_float(_sm_get(sm, ("derivatives", "cvd_ratio_24h")))
    pressure = _to_float(_sm_get(sm, ("pressure", "pressure_score")))
    reasons = []
    if st["completeness"] < 1.0:
        reasons.append(f"量化输入未齐（{len(st['present'])}/{_SHORT_TERM_INPUT_TOTAL}）")
    if st["freshness"] < 1.0:
        reasons.append("衍生品数据不新鲜（>24h）")
    if near["hit"]:
        reasons.append(f"临近解锁压力（{near['days']:.0f} 天 / {near['pct']:.1f}%）")
    if cvd is not None and cvd < 0 and pressure is not None and pressure >= 70:
        reasons.append("资金净流出（CVD<0）且抛压评分 high")
    return {"open": not reasons, "blocked_by": reasons, "calibration": _TIER_CALIBRATION}


def _verifiable_window(sm: dict) -> dict:
    """中期「可验证事件窗口」：解锁落在 [14, 90] 天，或已有采集到的催化剂。"""
    unlock = sm.get("unlock") or {}
    days = _days_until(unlock.get("next_unlock_date"))
    _days_r = round(days, 1) if days is not None else None
    if days is not None and _M_HORIZON_MIN_DAYS <= days <= _M_HORIZON_MAX_DAYS:
        return {"open": True, "basis": f"解锁在 {days:.0f} 天后（落中期窗口内）",
                "next_unlock_days": _days_r}
    cats = sm.get("catalysts") or {}
    if isinstance(cats, dict) and (cats.get("items") or []):
        return {"open": True, "basis": f"已采集催化剂 {len(cats['items'])} 条",
                "next_unlock_days": _days_r}
    reason = ("无解锁日程数据，且无已采集催化剂" if days is None else
              f"下个解锁在 {days:.0f} 天后，不在中期窗口 "
              f"[{_M_HORIZON_MIN_DAYS}, {_M_HORIZON_MAX_DAYS}] 天内")
    return {"open": False, "reason": reason, "next_unlock_days": _days_r}


def _mid_term_gate(m_ev: dict, sm: dict) -> dict:
    """中期闸门：中期证据可核验 + 催化剂进入可验证窗口；未校准。"""
    reasons = []
    if (m_ev.get("cited_points") or 0) <= 0:
        reasons.append("中期论点无一条可核验引用")
    window = _verifiable_window(sm)
    if not window["open"]:
        reasons.append(window["reason"])
    return {"open": not reasons, "blocked_by": reasons,
            "window": window, "calibration": _TIER_CALIBRATION}


def _long_term_existence(missing: list | None) -> dict:
    """长期档存在性硬门槛：审计 / 公开代码库 / 治理，三项全 1 才可评估。

    存在性是事实、不参与加权 —— 于是「Launchpool 类长期不可评估」是公式的
    自然结果，不需要任何额外特判（方案 §2.4）。缺失清单为空时无法判定，
    保守取不可评估。
    """
    present_by_key = {}
    for it in (missing or []):
        if isinstance(it, dict) and it.get("key"):
            present_by_key[it["key"]] = bool(it.get("present"))
    checks = {key: {"label": label, "present": present_by_key.get(key)}
              for key, label in _LONG_TERM_EXISTENCE_KEYS}
    total = len(_LONG_TERM_EXISTENCE_KEYS)
    if not present_by_key:
        return {"checks": checks, "passed": 0, "total": total, "evaluable": False,
                "reason": "缺失清单为空，无法判定长期存在性"}
    absent = [c["label"] for c in checks.values() if c["present"] is not True]
    return {
        "checks": checks, "passed": total - len(absent), "total": total,
        "evaluable": not absent,
        "reason": "" if not absent else "、".join(absent) + " 存在性为 0（长期档存在性门槛未过）",
    }


def _compose_3tier(res: dict) -> dict:
    """综合结论：显式标注每档状态，禁止用高确定性档掩盖低确定性档（方案 §2.2）。"""
    s, m, l = res["s"], res["m"], res["l"]
    s_open, m_open = bool(s["gate"]["open"]), bool(m["gate"]["open"])
    l_eval = l["tier"] != "not_evaluable"
    l_line = (f"{l['score']}/100，{l['tier_label']}" if l_eval else l["tier_label"])
    lines = [
        f"短期：{'可行动' if s_open else '闸门未开'}（{s['score']}/100）",
        f"中期：{'可行动' if m_open else '闸门未开'}（{m['score']}/100）",
        f"长期：{'可评估' if l_eval else '不可评估'}（{l_line}）",
    ]
    if s_open and m_open and not l_eval:
        verdict = "短线 + 事件仓位；长期不可评估，禁止长期持有叙事"
    elif s_open and not l_eval:
        verdict = "仅适合短线/事件驱动；长期不可评估，禁止长期持有叙事"
    elif l_eval and (s_open or m_open):
        verdict = "具备讨论长期持有的数据基础（仍需过中/短期闸门）"
    elif l_eval:
        verdict = "长期档可评估，但中/短期闸门均未开"
    else:
        verdict = "三档闸门均未开，无期限可行动"
    unavail = [lbl for lbl, ok in (("短期", s_open), ("中期", m_open), ("长期", l_eval)) if not ok]
    return {
        "verdict": verdict, "lines": lines, "unavailable_horizons": unavail,
        "rule": "任一档不可评估时必须写明该期限不可行动，不得用高确定性档掩盖低确定性档",
        "calibration": _TIER_CALIBRATION,
    }


def _compute_determinism_3tier(thesis_data: dict, structured_metrics: dict,
                               missing: list | None = None) -> dict:
    """三档确定性（短 S / 中 M / 长 L）—— 分档 = 分证据来源，不共用口径。

    与 _compute_determinism 的关系：后者是「整体单值 + 零证据封顶」，行为保持不变；
    本函数在其之上叠加期限维度。S 档走结构化量化数据口径（不受 39.9 封顶），
    M/L 档走文本引用口径（保留封顶）。
    """
    sm = structured_metrics or {}
    split = _tier_point_sets(thesis_data)
    buckets = split["buckets"]

    # ── 短期档 S：量化数据口径 ──
    st = _short_term_evidence(sm)
    s_score = round(100.0 * (
        st["completeness"] * _SHORT_TERM_WEIGHTS["completeness"]
        + st["freshness"] * _SHORT_TERM_WEIGHTS["freshness"]
        + st["consistency"] * _SHORT_TERM_WEIGHTS["consistency"]), 1)
    s_tier, s_tier_label = _tier_of(s_score)
    s_notes = list(st["notes"])
    s_notes.append(
        f"短期档走量化数据口径（{len(st['present'])}/{_SHORT_TERM_INPUT_TOTAL} 项输入就位），"
        f"不适用零证据封顶 {_ZERO_EVIDENCE_SCORE_CAP}；仅描述资金面状态，不含方向概率")
    if st["absent"]:
        s_notes.append("未就位输入：" + "、".join(st["absent"]))
    near = _near_unlock_pressure(sm)

    # ── 中期档 M：文本引用口径 + 39.9 封顶 ──
    m_points = buckets["m"]
    m_ev = _compute_evidence_stats(thesis_data, m_points)
    m_cov = (m_ev["cited_points"] / m_ev["total_points"]) if m_ev["total_points"] else 0.0
    m_fresh, m_fresh_notes = _freshness_dim(sm)
    m_sample, m_sample_notes = _sample_dim(missing)
    m_breakdown = {"coverage": round(m_cov, 4), "freshness": round(m_fresh, 4),
                   "sample": round(m_sample, 4)}
    m_score = round(100.0 * sum(m_breakdown[k] * _TIER_WEIGHTS_3["m"][k] for k in m_breakdown), 1)
    m_notes = list(m_fresh_notes) + list(m_sample_notes)
    if not m_points:
        m_notes.append("中期档无对应论点（catalyst / risk / thesis 均为空）")
    if m_cov == 0:
        m_score = min(m_score, _ZERO_EVIDENCE_SCORE_CAP)
        m_tier, m_tier_label = "unusable", "不可用于决策"
        m_notes.append(f"中期档论点为推断、无一条可核验引用 → 封顶 {_ZERO_EVIDENCE_SCORE_CAP}")
    else:
        m_tier, m_tier_label = _tier_of(m_score)
    if m_ev.get("weak_cited_points"):
        m_notes.append(
            f"{m_ev['weak_cited_points']} 个中期论点仅引用内部数据类别（无 URL，不可核验）")

    # ── 长期档 L：先过存在性硬门槛，再走文本引用口径 ──
    l_existence = _long_term_existence(missing)
    l_points = buckets["l"]
    if not l_existence["evaluable"]:
        l_score, l_tier, l_tier_label = None, "not_evaluable", "不可评估（长期档存在性门槛未过）"
        l_breakdown = None
        l_notes = [
            l_existence["reason"],
            "存在性门槛为资产固有属性；未补齐前任何「长期持有」结论均不成立，"
            "且不因短期/中期档分数高而改判",
        ]
    else:
        l_ev = _compute_evidence_stats(thesis_data, l_points)
        l_cov = (l_ev["cited_points"] / l_ev["total_points"]) if l_ev["total_points"] else 0.0
        l_fresh, l_fresh_notes = _freshness_dim(sm)
        l_sample, l_sample_notes = _sample_dim(missing)
        l_breakdown = {"coverage": round(l_cov, 4), "freshness": round(l_fresh, 4),
                       "sample": round(l_sample, 4)}
        l_score = round(100.0 * sum(l_breakdown[k] * _TIER_WEIGHTS_3["l"][k] for k in l_breakdown), 1)
        l_notes = list(l_fresh_notes) + list(l_sample_notes)
        if not l_points:
            l_notes.append("长期档无对应论点（valuation 为空）")
        if l_cov == 0:
            l_score = min(l_score, _ZERO_EVIDENCE_SCORE_CAP)
            l_tier, l_tier_label = "unusable", "不可用于决策"
            l_notes.append(f"长期档论点为推断、无一条可核验引用 → 封顶 {_ZERO_EVIDENCE_SCORE_CAP}")
        else:
            l_tier, l_tier_label = _tier_of(l_score)

    result = {
        "calibration": _TIER_CALIBRATION,
        "calibration_note": _TIER_CALIBRATION_NOTE,
        "unmapped_points": split["unmapped"],
        "weights": {k: dict(v) for k, v in _TIER_WEIGHTS_3.items()},
        "s": {
            "horizon": "s", "horizon_label": _HORIZON_LABELS["s"],
            "title": "短期数据完整度 / 资金面状态",
            "score": s_score, "tier": s_tier, "tier_label": s_tier_label,
            "evidence_basis": "structured_quant",
            "breakdown": {"completeness": st["completeness"], "freshness": st["freshness"],
                          "consistency": st["consistency"]},
            "weights": dict(_SHORT_TERM_WEIGHTS),
            "inputs_present": st["present"], "inputs_absent": st["absent"],
            "points_count": len(buckets["s"]),
            "gate": _short_term_gate(st, near, sm),
            "near_unlock": near,
            "notes": s_notes,
        },
        "m": {
            "horizon": "m", "horizon_label": _HORIZON_LABELS["m"],
            "title": "中期事件驱动",
            "score": m_score, "tier": m_tier, "tier_label": m_tier_label,
            "evidence_basis": "text_citation",
            "breakdown": m_breakdown,
            "weights": dict(_TIER_WEIGHTS_3["m"]),
            "points_count": len(m_points),
            "evidence": m_ev,
            "gate": _mid_term_gate(m_ev, sm),
            "notes": m_notes,
        },
        "l": {
            "horizon": "l", "horizon_label": _HORIZON_LABELS["l"],
            "title": "长期基本面",
            "score": l_score, "tier": l_tier, "tier_label": l_tier_label,
            "evidence_basis": "text_citation",
            "breakdown": l_breakdown,
            "weights": dict(_TIER_WEIGHTS_3["l"]),
            "points_count": len(l_points),
            "existence": l_existence,
            "gate": {"open": bool(l_existence["evaluable"]),
                     "blocked_by": [] if l_existence["evaluable"] else [l_existence["reason"]],
                     "calibration": _TIER_CALIBRATION},
            "notes": l_notes,
        },
    }
    result["composite"] = _compose_3tier(result)
    return result


def _build_falsifiers(thesis_data: dict, structured_metrics: dict) -> list[dict]:
    """结论证伪条件（审计 §4.2 #11）：什么情况下本结论作废。"""
    sm = structured_metrics or {}
    market = sm.get("market") or {}
    deriv = sm.get("derivatives") or {}
    unlock = sm.get("unlock") or {}
    onchain = sm.get("onchain") or {}
    km = (thesis_data or {}).get("key_metrics") or {}

    def _num(v):
        try:
            return float(str(v).replace(",", "").replace("$", "").replace("%", ""))
        except (TypeError, ValueError):
            return None

    out = []
    price = _num(market.get("price_usd")) or _num(km.get("价格") or km.get("price"))
    if price:
        out.append({
            "kind": "price", "label": "价格",
            "condition": f"价格跌破 ${price * 0.85:,.4f}（较当前 −15%）",
            "metric": round(price * 0.85, 6),
        })
    oi = _num(deriv.get("total_oi_usd"))
    if oi:
        out.append({
            "kind": "oi", "label": "未平仓合约",
            "condition": f"全市场 OI 跌破 {oi * 0.7:,.0f}（较当前 −30%，杠杆资金离场）",
            "metric": round(oi * 0.7, 2),
        })
    nxt = unlock.get("next_unlock_date")
    if nxt:
        out.append({
            "kind": "unlock", "label": "解锁",
            "condition": f"{nxt} 解锁前 3 天起本结论失效（需按解锁后筹码重估）",
            "metric": nxt,
        })
    t10 = _num(onchain.get("top10_concentration_pct") or onchain.get("top10_concentration"))
    if t10 is not None:
        line = max(80.0, t10 * 1.2)
        out.append({
            "kind": "concentration", "label": "筹码集中度",
            "condition": f"Top10 持仓集中度升破 {line:.1f}%（当前 {t10:.1f}%，越集中抛压越集中）",
            "metric": round(line, 2),
        })
    return out


def _load_thesis_versions(asset_id: int, limit: int = 5) -> list[dict]:
    """读取结论历史版本（审计 §4.2 #15），返回按时间倒序的版本列表。"""
    try:
        with get_db() as conn:
            _ensure_research_tables(conn)
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT version_id, stance, conviction, determinism_score,
                           determinism_tier, inferred_ratio, key_metrics_json, created_at
                    FROM biz.research_thesis_version
                    WHERE asset_id = %s
                    ORDER BY created_at DESC, version_id DESC LIMIT %s
                """, (asset_id, limit))
                versions = []
                for r in cur.fetchall():
                    versions.append({
                        "version_id": r["version_id"],
                        "stance": r["stance"],
                        "conviction": r["conviction"],
                        "determinism_score": float(r["determinism_score"]) if r["determinism_score"] is not None else None,
                        "determinism_tier": r["determinism_tier"],
                        "inferred_ratio": float(r["inferred_ratio"]) if r["inferred_ratio"] is not None else None,
                        "key_metrics": r["key_metrics_json"] or {},
                        "created_at": str(r["created_at"]),
                    })
            return versions
    except Exception:
        return []


def _diff_thesis_versions(versions: list[dict]) -> dict | None:
    """对比最近两个版本的 stance / conviction / 确定性分 / 关键数值变化。"""
    if len(versions) < 2:
        return None
    cur_v, prev_v = versions[0], versions[1]
    changes = []
    for field, label in (("stance", "立场"), ("conviction", "置信度"),
                         ("determinism_tier", "确定性档位")):
        if cur_v.get(field) != prev_v.get(field):
            changes.append({"field": label, "from": prev_v.get(field), "to": cur_v.get(field)})
    cur_s, prev_s = cur_v.get("determinism_score"), prev_v.get("determinism_score")
    if cur_s is not None and prev_s is not None and abs(cur_s - prev_s) >= 1.0:
        changes.append({"field": "确定性分", "from": prev_s, "to": cur_s})
    for key in ("价格", "price", "市值", "market_cap", "FDV", "fdv"):
        o, n = prev_v.get("key_metrics", {}).get(key), cur_v.get("key_metrics", {}).get(key)
        if o is None or n is None or o == n:
            continue
        changes.append({"field": key, "from": o, "to": n})
    return {
        "from_version_id": prev_v.get("version_id"),
        "to_version_id": cur_v.get("version_id"),
        "from_time": prev_v.get("created_at"),
        "to_time": cur_v.get("created_at"),
        "changes": changes,
    }


def _get_cm_netflow_benchmark(cur, asset_id: int) -> dict:
    """从 CM 交易所原生净流获取基准对照（仅 BTC/ETH 有值）。

    先按 asset_id 精确查找；无数据时回退按 canonical_symbol 查找
    （解决 ETH 主 id ≠ CM 数据 id 的映射问题，避免 BTC/ETH 混回）。
    """
    try:
        # 1. 直接按 asset_id 查
        cur.execute("""
            SELECT metric_date, flow_in_ex_usd, flow_out_ex_usd
            FROM biz.cm_asset_onchain_daily
            WHERE asset_id = %s AND flow_in_ex_usd IS NOT NULL
            ORDER BY metric_date DESC LIMIT 7
        """, (asset_id,))
        rows = cur.fetchall()

        # 2. 无数据时回退：查 canonical_symbol → 按 cm_symbol 精确查
        if not rows:
            cur.execute("""
                SELECT canonical_symbol FROM core.asset WHERE asset_id = %s
            """, (asset_id,))
            sym_row = cur.fetchone()
            if sym_row and sym_row["canonical_symbol"]:
                target_sym = sym_row["canonical_symbol"].lower()
                cur.execute("""
                    SELECT metric_date, flow_in_ex_usd, flow_out_ex_usd
                    FROM biz.cm_asset_onchain_daily
                    WHERE cm_symbol = %s AND flow_in_ex_usd IS NOT NULL
                    ORDER BY metric_date DESC LIMIT 7
                """, (target_sym,))
                rows = cur.fetchall()

        if not rows:
            return {"status": "unavailable", "note": "CM 免费层净流仅 BTC/ETH"}
        latest = rows[0]
        cm_net_24h = float(latest["flow_out_ex_usd"] or 0) - float(latest["flow_in_ex_usd"] or 0)
        cm_net_7d = sum(float(r["flow_out_ex_usd"] or 0) - float(r["flow_in_ex_usd"] or 0) for r in rows)
        return {
            "status": "ok",
            "netflow_24h_usd": round(cm_net_24h, 2),
            "netflow_7d_usd": round(cm_net_7d, 2),
            "latest_date": str(latest["metric_date"]),
            "note": "CM 交易所原生聚合净流（日频 T-1）",
        }
    except Exception:
        return {"status": "unavailable", "note": "CM 基准查询异常"}


def get_cex_netflow(asset_id: int, hours: int = 24) -> dict:
    """链上 CEX 净流入/流出计算。

    CEX Netflow = 从交易所转出金额 - 转入交易所金额
      - 正值 = 净流入（从交易所提币到链上，潜在看涨/惜售）
      - 负值 = 净流出（充值到交易所，潜在抛压）

    数据来源：biz.onchain_transfer_log（链上大额转账监控）
    归因口径：读侧 union（biz.onchain_exchange_wallet ∪ biz.onchain_address_label）
      ＋同所家族合并剔除内部转账，镜像 workbench/onchain_alert.py::_exch_cte
      （2026-10-01 归一。此前直读 from_label/to_label 列，不合并同所家族、不吃
      medium 标签库，导致资产页净流与链上异动页/评分对不上）。

    返回：
      - 24h / 7d 两个时间窗口的净流入金额
      - 按交易所分组明细
      - 大额转账 Top 列表
      - attribution_status: ok / no_attribution / no_transfers
        （no_attribution = 有转账但无一条归因到交易所 ⇒ 净流「依据不足」，不可读作 0）
    """
    hours = max(1, min(720, hours))

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确保表存在
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.onchain_transfer_log (
                    log_id SERIAL PRIMARY KEY,
                    asset_id INTEGER,
                    chain TEXT NOT NULL,
                    contract_address TEXT NOT NULL,
                    tx_hash TEXT NOT NULL,
                    from_address TEXT NOT NULL,
                    to_address TEXT NOT NULL,
                    value NUMERIC NOT NULL,
                    value_usd NUMERIC(15,2),
                    from_label TEXT,
                    to_label TEXT,
                    from_exchange TEXT,
                    to_exchange TEXT,
                    block_number INTEGER,
                    block_timestamp TIMESTAMPTZ,
                    is_to_exchange BOOLEAN DEFAULT FALSE,
                    alert_sent_at TIMESTAMPTZ,
                    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT uq_onchain_tx UNIQUE (chain, tx_hash, contract_address, from_address, to_address)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.onchain_exchange_wallet (
                    wallet_id SERIAL PRIMARY KEY,
                    address TEXT NOT NULL,
                    exchange_name TEXT NOT NULL,
                    chain TEXT NOT NULL,
                    label TEXT DEFAULT 'exchange',
                    confidence TEXT DEFAULT 'high',
                    source TEXT DEFAULT 'seed',
                    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT uq_exchange_wallet UNIQUE (address, chain)
                )
            """)

            # 先确保种子地址已导入（幂等）
            _ensure_exchange_wallet_seeds(cur)

            # 统计总转账数（判断是否有数据）
            cur.execute("""
                SELECT COUNT(*) AS cnt FROM biz.onchain_transfer_log
                WHERE asset_id = %s
            """, (asset_id,))
            total_transfers = cur.fetchone()["cnt"]

            # CM 基准：在 with 块内计算，避免 cursor 作用域问题
            cm_benchmark = _get_cm_netflow_benchmark(cur, asset_id)

            if total_transfers == 0:
                return {
                    "ok": True,
                    "asset_id": asset_id,
                    "has_data": False,
                    "message": "暂无链上转账数据，链上监控采集中",
                    "attribution_status": "no_transfers",
                    "netflow_source": "union_attribution",
                    "netflow_24h_usd": None,
                    "netflow_7d_usd": None,
                    "inflow_24h_usd": None,
                    "outflow_24h_usd": None,
                    "by_exchange": [],
                    "top_transfers": [],
                    "cm_benchmark": cm_benchmark,
                }

            # 读侧 union 归因 CTE（镜像 workbench/onchain_alert.py::_exch_cte，与页面同源）
            # 外层按 (address, chain) 收敛为一行：同一地址可能带多个 exchange_name，
            # 否则 LEFT JOIN 会让行数翻倍、per-asset SUM(value_usd) 被放大。
            # 家族判定：Binance: Hot Wallet 20 → Binance；Binance 14 → Binance
            _base = """
                WITH exch_raw AS (
                    SELECT address, chain, exchange_name FROM biz.onchain_exchange_wallet WHERE confidence = 'high'
                    UNION
                    SELECT address, chain, label_name FROM biz.onchain_address_label
                    WHERE label_type = 'exchange' AND confidence IN ('high', 'medium')
                ),
                exch AS (
                    SELECT address, chain, min(exchange_name) AS exchange_name
                    FROM exch_raw GROUP BY address, chain
                ),
                tl AS (
                    SELECT tx_hash, from_address, to_address, value, value_usd, block_timestamp, chain
                    FROM biz.onchain_transfer_log
                    WHERE asset_id = %s
                      AND value_usd IS NOT NULL AND value_usd > 0
                      AND (is_suspect IS NOT TRUE)
                      AND tx_hash NOT LIKE '0xtest%%'
                      AND block_timestamp >= NOW() - make_interval(hours => %s)
                ),
                j AS (
                    SELECT tl.*, f.exchange_name AS f_ex, t.exchange_name AS t_ex
                    FROM tl
                    LEFT JOIN exch f ON f.address = tl.from_address AND f.chain = tl.chain
                    LEFT JOIN exch t ON t.address = tl.to_address   AND t.chain = tl.chain
                ),
                clean AS (
                    SELECT * FROM j
                    WHERE (f_ex IS NOT NULL OR t_ex IS NOT NULL)
                      AND (f_ex IS NULL OR t_ex IS NULL
                           OR split_part(split_part(f_ex, ':', 1), ' ', 1)
                              <> split_part(split_part(t_ex, ':', 1), ' ', 1))
                )
            """

            # 24h 净流入（outflow = 从交易所转出，inflow = 转入交易所）
            cur.execute(_base + """
                SELECT
                    COALESCE(SUM(value_usd) FILTER (WHERE f_ex IS NOT NULL), 0) AS outflow,
                    COALESCE(SUM(value_usd) FILTER (WHERE t_ex IS NOT NULL), 0) AS inflow
                FROM clean
            """, (asset_id, 24))
            r24 = cur.fetchone()
            outflow_24h = float(r24["outflow"] or 0)
            inflow_24h = float(r24["inflow"] or 0)
            netflow_24h = outflow_24h - inflow_24h  # 正=从交易所出来=净流入链上

            # 7d 净流入（同时统计窗口内总转账数与已归因数，用于判定「依据不足」）
            cur.execute(_base + """
                SELECT
                    COALESCE(SUM(value_usd) FILTER (WHERE f_ex IS NOT NULL), 0) AS outflow,
                    COALESCE(SUM(value_usd) FILTER (WHERE t_ex IS NOT NULL), 0) AS inflow,
                    COUNT(*) AS attributed_cnt,
                    (SELECT COUNT(*) FROM tl) AS window_cnt
                FROM clean
            """, (asset_id, 168))
            r7 = cur.fetchone()
            outflow_7d = float(r7["outflow"] or 0)
            inflow_7d = float(r7["inflow"] or 0)
            netflow_7d = outflow_7d - inflow_7d
            window_cnt = int(r7["window_cnt"] or 0)
            attributed_cnt = int(r7["attributed_cnt"] or 0)

            # 按交易所分组（24h）
            cur.execute(_base + """
                SELECT
                    COALESCE(f_ex, t_ex) AS exchange_name,
                    COALESCE(SUM(value_usd) FILTER (WHERE f_ex IS NOT NULL), 0) AS outflow,
                    COALESCE(SUM(value_usd) FILTER (WHERE t_ex IS NOT NULL), 0) AS inflow
                FROM clean
                GROUP BY 1
                ORDER BY GREATEST(
                    COALESCE(SUM(value_usd) FILTER (WHERE f_ex IS NOT NULL), 0),
                    COALESCE(SUM(value_usd) FILTER (WHERE t_ex IS NOT NULL), 0)
                ) DESC
                LIMIT 10
            """, (asset_id, 24))
            by_exchange = [
                {
                    "exchange": r["exchange_name"],
                    "outflow_usd": float(r["outflow"]),
                    "inflow_usd": float(r["inflow"]),
                    "netflow_usd": float(r["outflow"]) - float(r["inflow"]),
                }
                for r in cur.fetchall()
            ]

            # Top 大额转账（24h）
            cur.execute(_base + """
                SELECT tx_hash, from_address, to_address, f_ex, t_ex, value, value_usd, block_timestamp
                FROM clean
                ORDER BY value_usd DESC NULLS LAST
                LIMIT 10
            """, (asset_id, 24))
            top_transfers = [
                {
                    "tx_hash": r["tx_hash"],
                    "from": r["from_address"],
                    "to": r["to_address"],
                    "from_label": "exchange" if r["f_ex"] else None,
                    "to_label": "exchange" if r["t_ex"] else None,
                    "from_exchange": r["f_ex"],
                    "to_exchange": r["t_ex"],
                    "value": float(r["value"]),
                    "value_usd": float(r["value_usd"]) if r["value_usd"] else None,
                    "timestamp": r["block_timestamp"].isoformat() if r["block_timestamp"] else None,
                    "direction": "to_exchange" if r["t_ex"] else "from_exchange",
                }
                for r in cur.fetchall()
            ]

            # 归因状态：窗口内有转账却一条都没归因到交易所 ⇒ 净流「依据不足」，不可读作 0
            if attributed_cnt > 0:
                attribution_status = "ok"
            elif window_cnt > 0:
                attribution_status = "no_attribution"
            else:
                attribution_status = "no_transfers"

    return {
        "ok": True,
        "asset_id": asset_id,
        "has_data": True,
        "attribution_status": attribution_status,
        "netflow_source": "union_attribution",
        "netflow_24h_usd": round(netflow_24h, 2),
        "netflow_7d_usd": round(netflow_7d, 2),
        "inflow_24h_usd": round(inflow_24h, 2),
        "outflow_24h_usd": round(outflow_24h, 2),
        "inflow_7d_usd": round(inflow_7d, 2),
        "outflow_7d_usd": round(outflow_7d, 2),
        "by_exchange": by_exchange,
        "top_transfers": top_transfers,
        "total_transfers": total_transfers,
        "window_transfers_7d": window_cnt,
        "cm_benchmark": cm_benchmark,
    }


def get_global_cex_netflow(hours: int = 24) -> dict:
    """全局 CEX 净流量（跨所有资产）。

    CEX Netflow = 从交易所转出金额 - 转入交易所金额
      - 正值 = 净流出交易所（提币到链上，潜在看涨/惜售）
      - 负值 = 净流入交易所（充值，潜在抛压）

    数据来源：biz.onchain_netflow_hourly（资产×小时净流因子表，2026-10-01 起为唯一真源）。
      归因口径 = 读侧 union（biz.onchain_exchange_wallet ∪ biz.onchain_address_label）
      ＋同所家族合并剔除内部转账，与 workbench/onchain_alert.py 页面完全一致。
      切换前本函数直读 biz.onchain_transfer_log.from_label/to_label 列（不合并家族、不吃
      medium 标签库），同一 7d 窗口实测流出比页面口径低 8.4% —— 页面净流与打分净流不是
      同一个数，故归一。影子对比：因子表 vs 原始 union 偏差 inflow +0.18% / outflow +0.00%。

    符号换算：因子表 netflow_usd = inflow - outflow（正=抛压，对齐 CoinGlass），
      本函数按既有契约返回 netflow = outflow - inflow（正=提币离场/看涨），故取负号。

    返回：
      - netflow_usd: 指定时间窗口内全局净流量
      - inflow_usd / outflow_usd: 流入/流出
      - covered_transfers: 归因边数（同一笔两端都归到交易所时计 2）
    """
    hours = max(1, min(720, hours))

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 因子表桶按 UTC 整点截断，且不含「进行中的当前小时」，故窗口右端开区间
            cur.execute("""
                SELECT
                    COALESCE(SUM(outflow_usd), 0) AS outflow,
                    COALESCE(SUM(inflow_usd), 0)  AS inflow,
                    COALESCE(SUM(inflow_cnt + outflow_cnt), 0) AS cnt
                FROM biz.onchain_netflow_hourly
                WHERE bucket_hour >= date_trunc('hour', NOW()) - make_interval(hours => %s)
                  AND bucket_hour <  date_trunc('hour', NOW())
            """, (hours,))
            r = cur.fetchone()
            outflow = float(r["outflow"] or 0)
            inflow = float(r["inflow"] or 0)
            netflow = outflow - inflow  # 正=从交易所出来=净流入链上

            # CM 基准：在 with 块内计算（BTC asset_id=26195）
            cm_benchmark = _get_cm_netflow_benchmark(cur, 26195)

    return {
        "ok": True,
        "has_data": r["cnt"] > 0,
        "netflow_usd": round(netflow, 2),
        "inflow_usd": round(inflow, 2),
        "outflow_usd": round(outflow, 2),
        "covered_transfers": int(r["cnt"]),
        "cm_benchmark": cm_benchmark,
    }


def get_btc_cycle_position() -> dict:
    """BTC 周期定位：三维交叉（CM MVRV 估值 + NUPL 近似 + OBM 活跃度）判断积累/中性/派发/顶部风险。

    数据来源：biz.obm_btc_daily + biz.obm_percentile（实时 VIEW）+ biz.cm_onchain_percentile_full（CM MVRV）
    指标：liveliness_ratio, dormancy_days, CDD age-band 分布, hashrate, CM mvrv_pct_full
    相位判定（旧判定树，决定 phase/phase_label）：
      - 积累期：liveliness < 0.55 且老币 CDD 占比 < 0.40
      - 顶部风险/派发：liveliness > 0.70 且老币 CDD 占比 > 0.55
      - 顶部风险（早期）：liveliness 近一年滚动分位 ≥ 90 且 liveliness ≥ 0.65 且老币 CDD 占比 ≥ 0.50
        或老币 CDD 占比分位 ≥ 90 且老币 CDD 占比 ≥ 0.45
      - 其余：中性
    复合周期热度评分（0-100，三维，主导信号）：
      0.40×MVRV分位(mvrv_pct_full) + 0.30×NUPL近似分位(1-liveliness) + 0.30×活跃度分位(pct_roll_365d)
    档位：<30 积累期 / 30-65 中段 / 65-85 升温 / 85-95 顶部风险（早期） / >95 顶部确认
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 1) 最新日核心指标
            cur.execute("""
                SELECT metric_name, value
                FROM biz.obm_btc_daily
                WHERE metric_date = (SELECT MAX(metric_date) FROM biz.obm_btc_daily)
                  AND metric_name IN (
                    'obm_liveliness_ratio_daily',
                    'obm_dormancy_days_daily',
                    'obm_cdd_btcxdays_daily',
                    'obm_est7d_hashrate_ehs_daily'
                  )
                  AND value IS NOT NULL
            """)
            latest = {r["metric_name"]: float(r["value"]) for r in cur.fetchall()}

            liveliness = latest.get("obm_liveliness_ratio_daily")
            dormancy = latest.get("obm_dormancy_days_daily")
            cdd_total = latest.get("obm_cdd_btcxdays_daily")
            hashrate = latest.get("obm_est7d_hashrate_ehs_daily")

            # 2) CDD age-band：老币(>=1y)占比
            cur.execute("""
                SELECT metric_name, value
                FROM biz.obm_btc_daily
                WHERE metric_date = (SELECT MAX(metric_date) FROM biz.obm_btc_daily)
                  AND metric_name LIKE 'obm_cdd_age_band_btcxdays_daily_%'
                  AND value IS NOT NULL
            """)
            age_bands = {r["metric_name"]: float(r["value"]) for r in cur.fetchall()}

            # 老币 band 关键词（>=1y）
            old_keywords = ("1y_2y", "2y_3y", "3y_5y", "5y_7y", "7y_10y", "10y_plus", "1yr_2yr", "2yr_3yr", "3yr_5yr", "5yr_7yr", "7yr_10yr", "10yr_plus")
            old_cdd = sum(v for k, v in age_bands.items() if any(kw in k for kw in old_keywords))
            total_band_cdd = sum(age_bands.values()) if age_bands else 0
            old_coin_cdd_share = round(old_cdd / total_band_cdd, 4) if total_band_cdd > 0 else None

            # 3) 分位视图辅助（全历史 + 近一年滚动）
            cur.execute("""
                SELECT metric_name, pct_full, pct_roll_365d, flag_full
                FROM biz.obm_percentile
                WHERE metric_date = (SELECT MAX(metric_date) FROM biz.obm_percentile)
                  AND metric_name IN (
                    'obm_liveliness_ratio_daily',
                    'obm_dormancy_days_daily',
                    'obm_cdd_btcxdays_daily'
                  )
            """)
            percentiles = {r["metric_name"]: {"pct_full": float(r["pct_full"]), "pct_roll_365d": float(r["pct_roll_365d"]), "flag_full": r["flag_full"]} for r in cur.fetchall()}

            # 老币 CDD 占比「真实分位」：从 obm_btc_daily 历史逐日重建 old_share 后排名
            old_share_pct = None
            try:
                cur.execute("""
                    WITH daily AS (
                        SELECT metric_date,
                               SUM(CASE WHEN metric_name ~*
                                    '(1y_2y|2y_3y|3y_5y|5y_7y|7y_10y|10y_plus|1yr_2yr|2yr_3yr|3yr_5yr|5yr_7yr|7yr_10yr|10yr_plus)'
                                    THEN value END) AS old_cdd,
                               SUM(value) AS total_cdd
                        FROM biz.obm_btc_daily
                        WHERE metric_name LIKE 'obm_cdd_age_band_btcxdays_daily_%'
                          AND value IS NOT NULL
                        GROUP BY metric_date
                    ),
                    share AS (
                        SELECT metric_date, old_cdd / NULLIF(total_cdd, 0) AS s
                        FROM daily WHERE total_cdd > 0
                    ),
                    ranked AS (
                        SELECT metric_date, s,
                               percent_rank() OVER (ORDER BY s) AS pct
                        FROM share
                    )
                    SELECT pct FROM ranked
                    WHERE metric_date = (SELECT MAX(metric_date) FROM ranked)
                """)
                row = cur.fetchone()
                if row and row["pct"] is not None:
                    old_share_pct = round(float(row["pct"]) * 100, 2)
            except Exception:
                old_share_pct = None

    # 4) 相位判定（自上而下，确定不回溯）
    liv_pctile = percentiles.get("obm_liveliness_ratio_daily", {})
    dorm_pctile = percentiles.get("obm_dormancy_days_daily", {})
    liv_pct = liv_pctile.get("pct_full")           # 全历史分位（参考）
    liv_pct_roll = liv_pctile.get("pct_roll_365d")  # 近一年滚动分位（主信号）
    liv_flag = liv_pctile.get("flag_full", "NONE")
    dorm_flag = dorm_pctile.get("flag_full", "NONE")

    # C-1: CM MVRV 分位（宽表 cm_onchain_percentile_full，BTC 用 cm_symbol='btc' 小写）
    # prod 实测：2026-08-29 mvrv_pct_full=37.44, mvrv_extreme='NONE'
    mvrv_pct_full = None
    mvrv_extreme = None
    try:
        with get_db() as conn2:
            with conn2.cursor(row_factory=psycopg.rows.dict_row) as cur2:
                cur2.execute("""
                    SELECT mvrv_pct_full, mvrv_extreme
                    FROM biz.cm_onchain_percentile_full
                    WHERE cm_symbol = 'btc'
                      AND metric_date = (
                          SELECT MAX(metric_date) FROM biz.cm_onchain_percentile_full WHERE cm_symbol = 'btc'
                      )
                """)
                mvrv_row = cur2.fetchone()
                if mvrv_row:
                    mvrv_pct_full = float(mvrv_row["mvrv_pct_full"]) if mvrv_row["mvrv_pct_full"] is not None else None
                    mvrv_extreme = mvrv_row["mvrv_extreme"]
    except Exception:
        mvrv_pct_full = None
        mvrv_extreme = None

    signals: list[str] = []

    if liveliness is not None and liveliness < 0.55 and old_coin_cdd_share is not None and old_coin_cdd_share < 0.4:
        phase = "accumulation"
        phase_label = "积累期"
    elif liveliness is not None and liveliness > 0.7 and old_coin_cdd_share is not None and old_coin_cdd_share > 0.55:
        phase = "distribution"
        phase_label = "顶部风险"
    elif (liv_pct_roll is not None and liv_pct_roll >= 90
          and liveliness is not None and liveliness >= 0.65
          and old_coin_cdd_share is not None and old_coin_cdd_share >= 0.50):
        phase = "early_top"
        phase_label = "顶部风险（早期）"
    elif (old_share_pct is not None and old_share_pct >= 90
          and old_coin_cdd_share is not None and old_coin_cdd_share >= 0.45):
        phase = "early_top"
        phase_label = "顶部风险（早期）"
    else:
        phase = "neutral"
        phase_label = "中性"

    # B-1 + C-2: 复合周期热度评分（三维 0-100）
    # NUPL 近似（B-2a）：1 - liveliness，取全历史分位
    nupl_approx_pct = None
    if liveliness is not None:
        nupl_approx = 1.0 - liveliness
        # 用 liveliness 的全历史分位反查 NUPL 近似分位（对称分布）
        # 简化：直接用 100 - liv_pct 作为近似（liveliness 高 → NUPL 低 → 顶部）
        nupl_approx_pct = round(100 - liv_pct, 1) if liv_pct is not None else None

    # 三维：MVRV(估值,主 0.40) + NUPL近似(LTH派发 0.30) + OBM活跃度(过热 0.30)
    # liv_pct 取 A 修好的滚动分位 pct_roll_365d；若 VIEW 未修则回退 pct_full
    liv_pct_for_score = liv_pct_roll if liv_pct_roll is not None else liv_pct
    cycle_heat_score = None
    if mvrv_pct_full is not None and nupl_approx_pct is not None and liv_pct_for_score is not None:
        cycle_heat_score = round(
            0.40 * mvrv_pct_full
            + 0.30 * nupl_approx_pct
            + 0.30 * liv_pct_for_score,
            1,
        )

    # 档位映射
    heat_label = None
    if cycle_heat_score is not None:
        if cycle_heat_score < 30:
            heat_label = "积累期"
        elif cycle_heat_score < 65:
            heat_label = "中段"
        elif cycle_heat_score < 85:
            heat_label = "升温"
        elif cycle_heat_score < 95:
            heat_label = "顶部风险（早期）"
        else:
            heat_label = "顶部确认"

    # H2: signals 文案统一用评分口径（替换旧判定树文案）
    signals = []
    if cycle_heat_score is not None:
        signals.append(f"周期热度评分 {cycle_heat_score:.1f}（{heat_label}）")
        signals.append(
            f"评分构成：MVRV {mvrv_pct_full:.1f}% ×0.40 + NUPL近似 {nupl_approx_pct:.1f}% ×0.30 + "
            f"活跃度 {liv_pct_for_score:.1f}% ×0.30"
        )
        # 解释主导因素
        contributors = [
            ("MVRV估值", mvrv_pct_full, 0.40),
            ("NUPL近似", nupl_approx_pct, 0.30),
            ("链上活跃度", liv_pct_for_score, 0.30),
        ]
        # 按加权贡献排序
        contributors.sort(key=lambda x: (x[1] or 0) * x[2], reverse=True)
        top_name, top_val, top_w = contributors[0]
        if top_val is not None:
            signals.append(f"当前主导因素：{top_name}（加权贡献 {top_val * top_w / cycle_heat_score * 100:.0f}%）")
    else:
        signals.append("周期评分数据不足（MVRV/NUPL/活跃度任一缺失）")

    return {
        "phase": phase,
        "phase_label": phase_label,
        "liveliness": liveliness,
        "liveliness_pct_full": liv_pctile.get("pct_full"),
        "liveliness_pct_roll_365d": liv_pctile.get("pct_roll_365d"),
        "dormancy": dormancy,
        "dormancy_percentile": dorm_pctile.get("pct_full"),
        "old_coin_cdd_share": old_coin_cdd_share,
        "old_coin_cdd_share_percentile": old_share_pct,
        "cdd_total": cdd_total,
        "hashrate_ehs": hashrate,
        "mvrv_pct_full": mvrv_pct_full,
        "mvrv_extreme": mvrv_extreme,
        "nupl_approx_pct": nupl_approx_pct,
        "cycle_heat_score": cycle_heat_score,
        "cycle_heat_label": heat_label,
        "signals": signals,
        "status": "ok" if liveliness is not None else "error",
    }


def _ensure_exchange_wallet_seeds(cur) -> None:
    """确保交易所钱包种子地址已导入（幂等操作）。

    只在表为空时导入，避免重复执行开销。
    """
    cur.execute("SELECT COUNT(*) AS cnt FROM biz.onchain_exchange_wallet")
    if cur.fetchone()["cnt"] > 0:
        return  # 已有数据，跳过

    # 插入种子地址（高可信度，来自 Etherscan/BSCScan 公开标签）
    seed_addresses = [
        # Binance - ETH
        ('0xBE0eB53F46cd790Cd13851d5EFf43D12404d33E8', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0xf977814e90da44bfa03b6295a0616a897441acec', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0x28C6c06298d514Db089934071355E5743bf21d60', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0x21a31Ee1afC51d94C2eFcCAa2092aD1028285549', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0xDFd5293D8e347dFe59E90eFd55b2956a1343963d', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0x5a52e96bacdabb82fd05763e25335261b270efcb', 'Binance', 'eth', 'high', 'etherscan-label'),
        ('0x47ac0Fb4F2D84898e4D9E7b4DaB3C24507a6D503', 'Binance', 'eth', 'high', 'etherscan-label'),
        # Binance - BSC
        ('0x8894E0a0c962CB723c1976a4421c95949bE2D4E3', 'Binance', 'bsc', 'high', 'bscscan-label'),
        ('0x0D0707963952f2fBA59dD06f2b425ace40b492Fe', 'Binance', 'bsc', 'high', 'bscscan-label'),
        ('0x18b2a687610328590bc8f2e5fedde3b582a49cda', 'Binance', 'bsc', 'medium', 'bscscan-label'),
        # Coinbase - ETH
        ('0x71660c4005BA85476C0FE5d080f20C20e7b61C94', 'Coinbase', 'eth', 'high', 'etherscan-label'),
        ('0x503828976D22510aA0d5d6b773756A3e02c1b97f', 'Coinbase', 'eth', 'high', 'etherscan-label'),
        ('0xA090e606E30bD747d4E6245a1517EbE430F0057e', 'Coinbase', 'eth', 'high', 'etherscan-label'),
        # OKX - ETH
        ('0x6CC14824Ea2918f5De5C2f75A9Da968ad4BD6344', 'OKX', 'eth', 'high', 'etherscan-label'),
        ('0x9696f59E4d72E237d85aB7F66B9eB7d5bB7eB7d5', 'OKX', 'eth', 'high', 'etherscan-label'),
        # Huobi - ETH
        ('0xAb5801a7D398351b8bE11C439e05C5B3259aeC9B', 'Huobi', 'eth', 'high', 'etherscan-label'),
    ]

    for addr, name, chain, conf, src in seed_addresses:
        cur.execute("""
            INSERT INTO biz.onchain_exchange_wallet
                (address, exchange_name, chain, label, confidence, source)
            VALUES (%s, %s, %s, 'exchange', %s, %s)
            ON CONFLICT (address, chain) DO NOTHING
        """, (addr, name, chain, conf, src))


def get_whale_flow(asset_id: int) -> dict:
    """鲸鱼/聪明钱行为流分析。

    不依赖预定义鲸鱼地址标签，而是从两个维度综合判断：
      1. 持仓集中度变化（Top10/Top100 鲸鱼持仓变化率）
      2. 大额转账流向（按金额分级 + 交易所进出方向）

    返回：
      - 鲸鱼持仓变化（7d/30d）
      - 大额转账统计（24h/7d，按金额分级 + 流向分类）
      - Top 大额转账明细
      - 综合行为信号（增持/减持/中性 + 置信度）
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确保表存在
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.onchain_holder_snapshot (
                    snapshot_id SERIAL PRIMARY KEY,
                    asset_id INTEGER,
                    chain TEXT NOT NULL,
                    contract_address TEXT NOT NULL,
                    snapshot_date DATE NOT NULL,
                    total_supply NUMERIC,
                    total_holders INTEGER,
                    top10_concentration NUMERIC(5,2),
                    top50_concentration NUMERIC(5,2),
                    top100_concentration NUMERIC(5,2),
                    whale_balance_change_7d_pct NUMERIC(6,2),
                    whale_balance_change_30d_pct NUMERIC(6,2),
                    exchange_wallet_pct NUMERIC(5,2),
                    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.onchain_transfer_log (
                    log_id SERIAL PRIMARY KEY,
                    asset_id INTEGER,
                    chain TEXT NOT NULL,
                    contract_address TEXT NOT NULL,
                    tx_hash TEXT NOT NULL,
                    from_address TEXT NOT NULL,
                    to_address TEXT NOT NULL,
                    value NUMERIC NOT NULL,
                    value_usd NUMERIC(15,2),
                    from_label TEXT,
                    to_label TEXT,
                    from_exchange TEXT,
                    to_exchange TEXT,
                    block_number INTEGER,
                    block_timestamp TIMESTAMPTZ,
                    is_to_exchange BOOLEAN DEFAULT FALSE,
                    alert_sent_at TIMESTAMPTZ,
                    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # ── 1. 鲸鱼持仓变化（从最新快照）──
            cur.execute("""
                SELECT chain, snapshot_date, top10_concentration, top50_concentration,
                       top100_concentration, total_holders,
                       whale_balance_change_7d_pct, whale_balance_change_30d_pct,
                       exchange_wallet_pct
                FROM biz.onchain_holder_snapshot
                WHERE asset_id = %s
                ORDER BY snapshot_date DESC
                LIMIT 5
            """, (asset_id,))
            snapshot_rows = [dict(r) for r in cur.fetchall()]

            holding = {}
            if snapshot_rows:
                latest = snapshot_rows[0]
                holding = {
                    "chain": latest["chain"],
                    "snapshot_date": str(latest["snapshot_date"]),
                    "top10_concentration": float(latest["top10_concentration"]) if latest["top10_concentration"] else None,
                    "top50_concentration": float(latest["top50_concentration"]) if latest["top50_concentration"] else None,
                    "top100_concentration": float(latest["top100_concentration"]) if latest["top100_concentration"] else None,
                    "total_holders": latest["total_holders"],
                    "whale_change_7d_pct": float(latest["whale_balance_change_7d_pct"]) if latest["whale_balance_change_7d_pct"] else None,
                    "whale_change_30d_pct": float(latest["whale_balance_change_30d_pct"]) if latest["whale_balance_change_30d_pct"] else None,
                    "exchange_wallet_pct": float(latest["exchange_wallet_pct"]) if latest["exchange_wallet_pct"] else None,
                }
                # 多链的话取所有链
                by_chain = {}
                for r in snapshot_rows:
                    ch = r["chain"]
                    if ch not in by_chain:
                        by_chain[ch] = {
                            "snapshot_date": str(r["snapshot_date"]),
                            "top10_concentration": float(r["top10_concentration"]) if r["top10_concentration"] else None,
                            "whale_change_7d_pct": float(r["whale_balance_change_7d_pct"]) if r["whale_balance_change_7d_pct"] else None,
                            "whale_change_30d_pct": float(r["whale_balance_change_30d_pct"]) if r["whale_balance_change_30d_pct"] else None,
                        }

            # ── 2. 大额转账统计（24h）──
            cur.execute("SELECT COUNT(*) AS cnt FROM biz.onchain_transfer_log WHERE asset_id = %s", (asset_id,))
            total_transfers = cur.fetchone()["cnt"]

            large_transfers = {"has_data": total_transfers > 0}

            if total_transfers > 0:
                # 按金额分级统计（24h）
                cur.execute("""
                    SELECT
                        COUNT(*) FILTER (WHERE value_usd >= 1000000) AS ultra_large,
                        COUNT(*) FILTER (WHERE value_usd >= 100000 AND value_usd < 1000000) AS large,
                        COUNT(*) FILTER (WHERE value_usd >= 10000 AND value_usd < 100000) AS medium,
                        COALESCE(SUM(CASE WHEN value_usd >= 10000 THEN value_usd END), 0) AS total_large_volume,
                        -- 流向：转入交易所
                        COALESCE(SUM(CASE WHEN is_to_exchange = TRUE THEN value_usd END), 0) AS inflow_to_exchange,
                        -- 流向：从交易所转出
                        COALESCE(SUM(CASE WHEN from_label = 'exchange' THEN value_usd END), 0) AS outflow_from_exchange
                    FROM biz.onchain_transfer_log
                    WHERE asset_id = %s
                      AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
                      AND block_timestamp >= NOW() - INTERVAL '24 hours'
                """, (asset_id,))
                r24 = cur.fetchone()

                large_transfers["24h"] = {
                    "ultra_large_count": r24["ultra_large"],
                    "large_count": r24["large"],
                    "medium_count": r24["medium"],
                    "total_large_volume": float(r24["total_large_volume"]),
                    "inflow_to_exchange": float(r24["inflow_to_exchange"]),
                    "outflow_from_exchange": float(r24["outflow_from_exchange"]),
                    "net_exchange_flow": float(r24["outflow_from_exchange"]) - float(r24["inflow_to_exchange"]),
                }

                # 7d 统计
                cur.execute("""
                    SELECT
                        COUNT(*) FILTER (WHERE value_usd >= 1000000) AS ultra_large,
                        COUNT(*) FILTER (WHERE value_usd >= 100000 AND value_usd < 1000000) AS large,
                        COUNT(*) FILTER (WHERE value_usd >= 10000 AND value_usd < 100000) AS medium,
                        COALESCE(SUM(CASE WHEN value_usd >= 10000 THEN value_usd END), 0) AS total_large_volume,
                        COALESCE(SUM(CASE WHEN is_to_exchange = TRUE THEN value_usd END), 0) AS inflow_to_exchange,
                        COALESCE(SUM(CASE WHEN from_label = 'exchange' THEN value_usd END), 0) AS outflow_from_exchange
                    FROM biz.onchain_transfer_log
                    WHERE asset_id = %s
                      AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
                      AND block_timestamp >= NOW() - INTERVAL '7 days'
                """, (asset_id,))
                r7 = cur.fetchone()

                large_transfers["7d"] = {
                    "ultra_large_count": r7["ultra_large"],
                    "large_count": r7["large"],
                    "medium_count": r7["medium"],
                    "total_large_volume": float(r7["total_large_volume"]),
                    "inflow_to_exchange": float(r7["inflow_to_exchange"]),
                    "outflow_from_exchange": float(r7["outflow_from_exchange"]),
                    "net_exchange_flow": float(r7["outflow_from_exchange"]) - float(r7["inflow_to_exchange"]),
                }

                # Top 大额转账（24h）
                cur.execute("""
                    SELECT tx_hash, from_address, to_address, from_label, to_label,
                           from_exchange, to_exchange, value, value_usd,
                           block_timestamp, is_to_exchange
                    FROM biz.onchain_transfer_log
                    WHERE asset_id = %s
                      AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
                      AND block_timestamp >= NOW() - INTERVAL '24 hours'
                      AND value_usd >= 10000
                    ORDER BY value_usd DESC
                    LIMIT 10
                """, (asset_id,))
                large_transfers["top_transfers"] = [
                    {
                        "tx_hash": r["tx_hash"],
                        "from": r["from_address"],
                        "to": r["to_address"],
                        "from_label": r["from_label"],
                        "to_label": r["to_label"],
                        "from_exchange": r["from_exchange"],
                        "to_exchange": r["to_exchange"],
                        "value": float(r["value"]),
                        "value_usd": float(r["value_usd"]) if r["value_usd"] else None,
                        "timestamp": r["block_timestamp"].isoformat() if r["block_timestamp"] else None,
                        "direction": _classify_transfer_direction(r),
                    }
                    for r in cur.fetchall()
                ]
            else:
                large_transfers["24h"] = None
                large_transfers["7d"] = None
                large_transfers["top_transfers"] = []

            # ── 3. 综合行为信号 ──
            signal = _compute_whale_signal(holding, large_transfers)

    return {
        "ok": True,
        "asset_id": asset_id,
        "holding": holding,
        "large_transfers": large_transfers,
        "signal": signal,
        "has_holding_data": bool(holding),
        "has_transfer_data": total_transfers > 0,
    }


def _classify_transfer_direction(row: dict) -> str:
    """分类大额转账方向。"""
    from_ex = row.get("from_label") == "exchange" or row.get("from_exchange")
    to_ex = row.get("to_label") == "exchange" or row.get("to_exchange") or row.get("is_to_exchange")
    from_whale = row.get("from_label") == "whale"
    to_whale = row.get("to_label") == "whale"

    if from_ex and not to_ex:
        return "from_exchange"  # 从交易所转出（吸筹）
    if to_ex and not from_ex:
        return "to_exchange"    # 转入交易所（抛压）
    if from_ex and to_ex:
        return "exchange_internal"  # 交易所内划转
    if from_whale and to_whale:
        return "whale_to_whale"  # 鲸鱼互转
    if from_whale:
        return "whale_sell"     # 鲸鱼卖出/派发
    if to_whale:
        return "whale_buy"      # 鲸鱼买入/增持
    return "unknown"


def _compute_whale_signal(holding: dict, transfers: dict) -> dict:
    """综合持仓变化 + 大额转账流向，计算鲸鱼行为信号。

    返回：
      - stance: accumulating / distributing / neutral
      - confidence: 0-100
      - factors: 各因子得分明细
    """
    score = 0  # 正=增持，负=减持
    factors = []
    weight_sum = 0

    # 因子 1: 鲸鱼 7d 持仓变化（权重 40%）
    whale_7d = holding.get("whale_change_7d_pct")
    if whale_7d is not None:
        w = 40
        # +5% 以上 = 满分，-5% 以下 = 最低分
        s = max(-1, min(1, whale_7d / 5.0))
        score += s * w
        weight_sum += w
        factors.append({
            "name": "鲸鱼 7d 持仓变化",
            "value": f"{whale_7d:+.2f}%",
            "weight": w,
            "score": round(s * w, 1),
            "bullish": s > 0,
        })

    # 因子 2: 鲸鱼 30d 持仓变化（权重 20%）
    whale_30d = holding.get("whale_change_30d_pct")
    if whale_30d is not None:
        w = 20
        s = max(-1, min(1, whale_30d / 15.0))  # 30d ±15% 为满格
        score += s * w
        weight_sum += w
        factors.append({
            "name": "鲸鱼 30d 持仓变化",
            "value": f"{whale_30d:+.2f}%",
            "weight": w,
            "score": round(s * w, 1),
            "bullish": s > 0,
        })

    # 因子 3: 24h 大额转账净流向（权重 25%）
    t24 = transfers.get("24h")
    if t24 and t24.get("total_large_volume", 0) > 0:
        w = 25
        net = t24["net_exchange_flow"]  # 正=从交易所出来=看涨
        vol = t24["total_large_volume"]
        # 净流向占大额成交量 ±20% 为满格
        ratio = net / vol if vol > 0 else 0
        s = max(-1, min(1, ratio / 0.2))
        score += s * w
        weight_sum += w
        factors.append({
            "name": "24h 大额转账净流向",
            "value": f"{'+' if net >= 0 else ''}${net/1e6:.2f}M",
            "weight": w,
            "score": round(s * w, 1),
            "bullish": s > 0,
        })

    # 因子 4: 7d 大额转账净流向（权重 15%）
    t7 = transfers.get("7d")
    if t7 and t7.get("total_large_volume", 0) > 0:
        w = 15
        net = t7["net_exchange_flow"]
        vol = t7["total_large_volume"]
        ratio = net / vol if vol > 0 else 0
        s = max(-1, min(1, ratio / 0.15))  # 7d ±15% 为满格
        score += s * w
        weight_sum += w
        factors.append({
            "name": "7d 大额转账净流向",
            "value": f"{'+' if net >= 0 else ''}${net/1e6:.2f}M",
            "weight": w,
            "score": round(s * w, 1),
            "bullish": s > 0,
        })

    if weight_sum == 0:
        return {
            "stance": "unknown",
            "confidence": 0,
            "factors": [],
            "message": "数据不足，无法判断鲸鱼行为方向",
        }

    # 归一化到 -100 ~ +100
    normalized = score / weight_sum * 100
    confidence = min(100, int(weight_sum))  # 数据越全置信度越高

    if normalized > 20:
        stance = "accumulating"  # 增持/吸筹
    elif normalized < -20:
        stance = "distributing"  # 减持/派发
    else:
        stance = "neutral"

    return {
        "stance": stance,
        "stance_label": {
            "accumulating": "🐋 鲸鱼增持中",
            "distributing": "🐋 鲸鱼减持中",
            "neutral": "🐋 鲸鱼行为中性",
            "unknown": "❓ 数据不足",
        }.get(stance, stance),
        "score": round(normalized, 1),
        "confidence": confidence,
        "factors": factors,
    }


def get_asset_market_history(
    asset_id: int,
    days: int = 30,
    source_code: str = "cmc",
) -> dict:
    """获取资产行情历史时间序列（日级）。

    数据来源：biz.asset_market_daily（CMC 快照聚合 + CMC 历史 API 回填）。

    合并策略：同时读取 cmc（快照聚合）和 cmc_historical（历史 API 回填）两个数据源，
    按日期合并，同一天优先使用 cmc 快照数据（更接近实时），历史 API 数据补全更早的日期。
    这样即使快照只积累了几天，也能通过历史回填获得更长的时间序列。

    Args:
        asset_id: 资产 ID
        days: 取最近 N 天，默认 30 天
        source_code: 数据源，默认 'cmc'（实际会同时查 cmc_historical 合并）

    Returns:
        {
            "ok": bool,
            "asset_id": int,
            "source_code": str,
            "days": int,
            "data_points": int,
            "series": [
                {"date": "2026-08-01", "price_usd": ..., "market_cap": ...,
                 "volume_24h": ..., "change_24h": ..., "fdv": ...}
            ],
            "latest": {...},  # 最新一天数据
        }
    """
    if days < 1:
        days = 1
    if days > 3650:
        days = 3650

    def _rows_to_series(rows) -> dict[str, dict]:
        """把行列表转成 {date_str: item_dict} 映射，方便按日期合并。"""
        result: dict[str, dict] = {}
        for r in rows:
            date_str = str(r["market_date"])
            result[date_str] = {
                "date": date_str,
                "price_usd": float(r["price_usd"]) if r["price_usd"] is not None else None,
                "market_cap": float(r["market_cap"]) if r["market_cap"] is not None else None,
                "fdv": float(r["fdv"]) if r["fdv"] is not None else None,
                "volume_24h": float(r["volume_24h"]) if r["volume_24h"] is not None else None,
                "change_24h": float(r["change_24h"]) if r["change_24h"] is not None else None,
                "change_7d": float(r["change_7d"]) if r["change_7d"] is not None else None,
                "circulating_supply": float(r["circulating_supply"]) if r["circulating_supply"] is not None else None,
                "total_supply": float(r["total_supply"]) if r["total_supply"] is not None else None,
            }
        return result

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 一次性查出所有 source_code 的数据，按优先级在 Python 层合并
            # 优先级：cmc（快照聚合，最新）> cmc_historical（历史 API 回填）> 其他所有源
            cur.execute(
                """
                SELECT
                    source_code,
                    market_date,
                    price_usd,
                    market_cap,
                    fdv,
                    circulating_supply,
                    total_supply,
                    volume_24h,
                    change_24h,
                    change_7d
                FROM biz.asset_market_daily
                WHERE asset_id = %s
                  AND market_date >= CURRENT_DATE - %s * INTERVAL '1 day'
                ORDER BY market_date ASC
                """,
                (asset_id, days),
            )
            all_rows = cur.fetchall()

    # 按 source_code 优先级分组合并：同一天优先用高优先级源
    # 优先级从高到低：cmc > cmc_historical > 其他
    PRIORITY = {"cmc": 0, "cmc_historical": 1}
    merged: dict[str, dict] = {}
    for r in all_rows:
        date_str = str(r["market_date"])
        sc = r["source_code"]
        priority = PRIORITY.get(sc, 99)
        existing = merged.get(date_str)
        if existing is None or priority < existing["_priority"]:
            item = {
                "date": date_str,
                "price_usd": float(r["price_usd"]) if r["price_usd"] is not None else None,
                "market_cap": float(r["market_cap"]) if r["market_cap"] is not None else None,
                "fdv": float(r["fdv"]) if r["fdv"] is not None else None,
                "volume_24h": float(r["volume_24h"]) if r["volume_24h"] is not None else None,
                "change_24h": float(r["change_24h"]) if r["change_24h"] is not None else None,
                "change_7d": float(r["change_7d"]) if r["change_7d"] is not None else None,
                "circulating_supply": float(r["circulating_supply"]) if r["circulating_supply"] is not None else None,
                "total_supply": float(r["total_supply"]) if r["total_supply"] is not None else None,
                "_priority": priority,
            }
            merged[date_str] = item

    # 清理内部优先级字段
    for item in merged.values():
        del item["_priority"]

    # ── OHLCV 兜底补全（src_cmc.cmc_asset_ohlcv，日级 K线）──
    # 当 biz.asset_market_daily 覆盖不足（缺口/新币历史短）时，
    # 用 CMC OHLCV 日线补全缺失日期，提升解锁前后价格分析 / KOL 回测的数据完整性。
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT cmc_id FROM core.asset_source_map
                    WHERE asset_id = %s AND source_code = 'cmc' AND source_asset_key ~ '^[0-9]+$'
                    LIMIT 1
                    """,
                    (asset_id,),
                )
                cmc_map = cur.fetchone()
        if cmc_map and len(merged) < days * 0.7:
            cmc_id = int(cmc_map["cmc_id"])
            with get_db() as conn:
                with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                    cur.execute(
                        """
                        SELECT time_open, close, market_cap, volume
                        FROM src_cmc.cmc_asset_ohlcv
                        WHERE cmc_id = %s
                          AND time_period = 'daily'
                          AND time_open >= CURRENT_DATE - %s * INTERVAL '1 day'
                        ORDER BY time_open ASC
                        """,
                        (cmc_id, days),
                    )
                    ohlcv_rows = cur.fetchall()
            for r in ohlcv_rows:
                date_str = str(r["time_open"].date())
                if date_str in merged:
                    continue  # 已有更优数据源
                if r["close"] is None:
                    continue
                merged[date_str] = {
                    "date": date_str,
                    "price_usd": float(r["close"]),
                    "market_cap": float(r["market_cap"]) if r["market_cap"] is not None else None,
                    "fdv": None,
                    "volume_24h": float(r["volume"]) if r["volume"] is not None else None,
                    "change_24h": None,
                    "change_7d": None,
                    "circulating_supply": None,
                    "total_supply": None,
                }
    except Exception as _ohlcv_err:
        # OHLCV 兜底失败不影响主路径
        pass

    # 按日期排序
    series = [merged[d] for d in sorted(merged.keys())]

    return {
        "ok": True,
        "asset_id": asset_id,
        "source_code": source_code,
        "days": days,
        "data_points": len(series),
        "series": series,
        "latest": series[-1] if series else None,
    }


def detect_asset_signals(asset_id: int) -> dict:
    """检测单资产的异动信号（diff 检测）。

    机器擅长发现变化，不擅长判断重要性。本函数只负责「发现 diff」，
    不做重要性评级，由人或上层逻辑判断是否值得关注。

    信号类型：
    - price_surge / price_dump: 价格异动（24h 涨跌幅超阈值）
    - volume_surge: 成交量放大（24h 成交量 > 7日均量 * 倍数）
    - oi_surge / oi_dump: OI 异动（衍生品未平仓合约 24h 变化大）
    - funding_extreme: 资金费率极端（> 0.05% 或 < -0.05%）
    - unlock_soon: 近期解锁（未来 7 天内有解锁事件）
    - holder_concentration_change: 持仓集中度变化（需历史持仓数据）

    Returns:
        {
            "ok": bool,
            "asset_id": int,
            "signals": [
                {
                    "type": str,           # 信号类型
                    "direction": str,      # up / down / neutral
                    "severity": str,       # info / warning / critical
                    "value": float,        # 当前值
                    "threshold": float,    # 阈值
                    "description": str,    # 人类可读描述
                    "source": str,         # 数据来源
                }
            ],
            "signal_count": int,
        }
    """
    signals: list[dict] = []
    data_status = {}  # 记录各维度数据可用性，用于输出"无信号原因"
    as_of_date = None  # 行情最新数据日期（用于前端标注"数据截至"）

    # ── 1. 价格 & 成交量信号（来自行情历史） ──
    try:
        history = get_asset_market_history(asset_id, days=14)
        series = history.get("series") or []
        data_status["market_days"] = len(series)
        if len(series) >= 1:
            latest = series[-1]
            as_of_date = latest.get("date")

            # 价格异动（24h 涨跌幅）—— 只要有 change_24h 字段就能检测
            change_24h = latest.get("change_24h")
            if change_24h is not None:
                if change_24h >= 15:
                    signals.append({
                        "type": "price_surge",
                        "direction": "up",
                        "severity": "critical" if change_24h >= 30 else "warning",
                        "value": round(change_24h, 2),
                        "threshold": 15,
                        "description": f"24h 涨幅 {change_24h:.2f}%",
                        "source": "cmc",
                    })
                elif change_24h <= -15:
                    signals.append({
                        "type": "price_dump",
                        "direction": "down",
                        "severity": "critical" if change_24h <= -30 else "warning",
                        "value": round(change_24h, 2),
                        "threshold": -15,
                        "description": f"24h 跌幅 {abs(change_24h):.2f}%",
                        "source": "cmc",
                    })

            # 成交量放大（24h 成交量 vs 7日均量）—— 需要至少 8 天数据
            vol_24h = latest.get("volume_24h")
            if vol_24h and len(series) >= 8:
                last7_vols = [s["volume_24h"] for s in series[-8:-1] if s.get("volume_24h")]
                if last7_vols:
                    avg_vol = sum(last7_vols) / len(last7_vols)
                    if avg_vol > 0 and vol_24h / avg_vol >= 2:
                        signals.append({
                            "type": "volume_surge",
                            "direction": "up",
                            "severity": "warning" if vol_24h / avg_vol < 5 else "critical",
                            "value": round(vol_24h / avg_vol, 2),
                            "threshold": 2.0,
                            "description": f"24h 成交量是 7 日均量的 {vol_24h / avg_vol:.1f} 倍",
                            "source": "cmc",
                        })
        else:
            data_status["market_error"] = "行情历史数据不足"
    except Exception as e:
        data_status["market_error"] = str(e)
        import logging
        logging.warning(f"detect_asset_signals: market signal error: {e}")

    # ── 2. 衍生品信号（OI / 资金费率） ──
    try:
        deriv = get_asset_derivatives(asset_id)
        if deriv and deriv.get("ok"):
            # get_asset_derivatives 返回扁平 dict（字段在顶层，无 "data" 包裹），
            # 兼容可能的 data 包裹写法（审计 F1）
            d = deriv.get("data") or deriv
            data_status["has_derivatives"] = True

            # OI 变化
            oi_change = d.get("oi_change_24h_pct")
            if oi_change is not None:
                if oi_change >= 20:
                    signals.append({
                        "type": "oi_surge",
                        "direction": "up",
                        "severity": "warning" if oi_change < 50 else "critical",
                        "value": round(oi_change, 2),
                        "threshold": 20,
                        "description": f"OI 24h 增长 {oi_change:.1f}%（新资金入场/杠杆增加）",
                        "source": "derivatives",
                    })
                elif oi_change <= -20:
                    signals.append({
                        "type": "oi_dump",
                        "direction": "down",
                        "severity": "warning" if oi_change > -50 else "critical",
                        "value": round(oi_change, 2),
                        "threshold": -20,
                        "description": f"OI 24h 下降 {abs(oi_change):.1f}%（资金离场/去杠杆）",
                        "source": "derivatives",
                    })

            # 资金费率极端
            fr_pct = d.get("funding_rate_pct")
            if fr_pct is not None:
                if fr_pct >= 0.05:
                    signals.append({
                        "type": "funding_extreme",
                        "direction": "up",
                        "severity": "warning",
                        "value": round(fr_pct, 4),
                        "threshold": 0.05,
                        "description": f"资金费率 {fr_pct:.4f}% 偏高（多头拥挤，注意回调风险）",
                        "source": "derivatives",
                    })
                elif fr_pct <= -0.05:
                    signals.append({
                        "type": "funding_extreme",
                        "direction": "down",
                        "severity": "warning",
                        "value": round(fr_pct, 4),
                        "threshold": -0.05,
                        "description": f"资金费率 {fr_pct:.4f}% 偏低（空头拥挤，可能有轧空机会）",
                        "source": "derivatives",
                    })
        else:
            data_status["has_derivatives"] = False
    except Exception as e:
        data_status["derivatives_error"] = str(e)
        import logging
        logging.warning(f"detect_asset_signals: derivatives signal error: {e}")

    # ── 3. 解锁信号 ──
    try:
        pressure = compute_unlock_pressure(asset_id)
        if pressure:
            data_status["has_unlock"] = True
            unlock_pct_30d = pressure.get("unlock_pct_30d")
            if unlock_pct_30d is not None and unlock_pct_30d > 0:
                # 30 天解锁 > 5% 流通量算显著
                if unlock_pct_30d >= 5:
                    signals.append({
                        "type": "unlock_soon",
                        "direction": "down",
                        "severity": "warning" if unlock_pct_30d < 20 else "critical",
                        "value": round(unlock_pct_30d, 2),
                        "threshold": 5,
                        "description": f"未来 30 天解锁 {unlock_pct_30d:.1f}% 流通量（抛压风险）",
                        "source": "unlock",
                    })
        else:
            data_status["has_unlock"] = False
    except Exception as e:
        data_status["unlock_error"] = str(e)
        import logging
        logging.warning(f"detect_asset_signals: unlock signal error: {e}")

    # 按严重程度排序：critical > warning > info
    severity_order = {"critical": 0, "warning": 1, "info": 2}
    signals.sort(key=lambda s: severity_order.get(s.get("severity", "info"), 99))

    # 审计 §4.2 #13：输出门控——必须区分「检测了但没触发」与「数据不足无法检测」，
    # signal_count=0 时不得暗示「中性」。
    _triggered = {s.get("type") for s in signals}
    _market_days = data_status.get("market_days") or 0

    def _gate(family: tuple, label: str, available: bool, note: str) -> dict:
        return {
            "family": list(family),
            "label": label,
            "available": bool(available),
            "triggered": any(t in _triggered for t in family),
            "note": note,
        }

    gate_checks = [
        _gate(("price_surge", "price_dump"), "价格异动", _market_days >= 1,
              "已检测（阈值 ±15%）" if _market_days >= 1 else "缺少行情历史，无法取 24h 涨跌幅"),
        _gate(("volume_surge",), "成交量放大", _market_days >= 8,
              "已检测（阈值 2× 7 日均量）" if _market_days >= 8
              else f"行情仅 {_market_days} 天，需 ≥8 天才可检测"),
        _gate(("oi_surge", "oi_dump"), "OI 异动", bool(data_status.get("has_derivatives")),
              "已检测（阈值 ±20%）" if data_status.get("has_derivatives") else "数据不足：无衍生品 OI 数据"),
        _gate(("funding_extreme",), "资金费率极端", bool(data_status.get("has_derivatives")),
              "已检测（阈值 ±0.05%）" if data_status.get("has_derivatives") else "数据不足：无资金费率数据"),
        _gate(("unlock_soon",), "解锁临近", bool(data_status.get("has_unlock")),
              "已检测（阈值 30 天解锁 ≥5%）" if data_status.get("has_unlock") else "数据不足：无解锁日历"),
    ]
    available_checks = sum(1 for g in gate_checks if g["available"])
    if available_checks == 0:
        gate_summary = "数据不足，无法检测"
    elif not signals:
        gate_summary = f"已检测但未触发（{available_checks}/{len(gate_checks)} 项可检测，均未达阈值）"
    else:
        gate_summary = f"触发 {len(signals)} 条信号（{available_checks}/{len(gate_checks)} 项可检测）"

    return {
        "ok": True,
        "asset_id": asset_id,
        "signals": signals,
        "signal_count": len(signals),
        "data_status": data_status,
        "signal_gate": {
            "checks": gate_checks,
            "available_checks": available_checks,
            "total_checks": len(gate_checks),
            "summary": gate_summary,
        },
        "as_of": as_of_date,
    }


def compute_correlation_matrix(
    asset_ids: list[int] | None = None,
    tier: str | None = None,
    top_n: int = 30,
    days: int = 90,
    metric: str = "price",
    source_code: str = "cmc",
) -> dict:
    """计算资产间价格收益相关性矩阵（Pearson）。

    支持两种输入方式：
      1. 直接传入 asset_ids 列表
      2. 指定 tier + top_n，按市值从高到低取该分层的 top N

    Args:
        asset_ids: 资产 ID 列表，传 None 则用 tier+top_n 模式
        tier: 市值分层，如 'top100' / 'top500' / 'top1000' / 'other'
        top_n: 分层内取前 N 个，默认 30
        days: 回溯天数，默认 90 天
        metric: 计算相关性的指标，'price'（日收益率）或 'volume'（成交量变化率）
        source_code: 数据源，默认 'cmc'

    Returns:
        {
            "ok": bool,
            "metric": str,
            "days": int,
            "asset_count": int,
            "assets": [{"asset_id": int, "symbol": str, "name": str, "cmc_rank": int}],
            "matrix": [[float, ...], ...],  # N x N 相关系数矩阵，行/列顺序与 assets 一致
            "top_positive": [{"asset_a": {...}, "asset_b": {...}, "correlation": float}],
            "top_negative": [{"asset_a": {...}, "asset_b": {...}, "correlation": float}],
        }
    """
    import math

    # --- 1. 确定资产列表 ---
    if asset_ids is None:
        # 按分层 + 市值排序取 top N
        tier_cond = ""
        tier_params: list = []
        if tier and tier != "all":
            if tier == "top100":
                tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 100"
            elif tier == "top500":
                tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 500"
            elif tier == "top1000":
                tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 1000"
            elif tier == "other":
                tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) > 1000"
            else:
                tier_cond = ""

        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    f"""
                    SELECT cb.asset_id, a.canonical_symbol AS symbol, a.canonical_name AS name,
                           COALESCE(cm.rank_num, ci.market_cap_rank) AS cmc_rank
                    FROM biz.coin_basic cb
                    JOIN core.asset a ON a.asset_id = cb.asset_id
                    LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                    LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                        AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                    LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                    WHERE (cm.rank_num IS NOT NULL OR ci.market_cap_rank IS NOT NULL)
                      {tier_cond}
                    ORDER BY COALESCE(cm.rank_num, ci.market_cap_rank, 999999) ASC
                    LIMIT %s
                    """,
                    (*tier_params, top_n),
                )
                assets = [dict(r) for r in cur.fetchall()]
    else:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT cb.asset_id, a.canonical_symbol AS symbol, a.canonical_name AS name,
                           COALESCE(cm.rank_num, ci.market_cap_rank) AS cmc_rank
                    FROM biz.coin_basic cb
                    JOIN core.asset a ON a.asset_id = cb.asset_id
                    LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                    LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                        AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                    LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                    WHERE cb.asset_id = ANY(%s)
                    ORDER BY COALESCE(cm.rank_num, ci.market_cap_rank, 999999) ASC NULLS LAST
                    """,
                    (asset_ids,),
                )
                assets = [dict(r) for r in cur.fetchall()]

    if len(assets) < 2:
        return {
            "ok": False,
            "error": f"资产数量不足（{len(assets)} 个），无法计算相关性",
            "assets": assets,
        }

    asset_id_list = [a["asset_id"] for a in assets]

    # --- 2. 批量拉取行情历史（cmc 快照优先，cmc_historical 回填兜底，按日期合并） ---
    value_col = "price_usd" if metric == "price" else "volume_24h"

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                f"""
                SELECT asset_id, market_date, val
                FROM (
                    SELECT asset_id, market_date, {value_col} AS val,
                           ROW_NUMBER() OVER (
                               PARTITION BY asset_id, market_date
                               ORDER BY CASE source_code
                                   WHEN 'cmc' THEN 0
                                   WHEN 'cmc_historical' THEN 1
                                   ELSE 99 END
                           ) AS rn
                    FROM biz.asset_market_daily
                    WHERE asset_id = ANY(%s)
                      AND source_code IN ('cmc', 'cmc_historical')
                      AND market_date >= CURRENT_DATE - %s * INTERVAL '1 day'
                      AND {value_col} IS NOT NULL
                      AND {value_col} > 0
                ) sub
                WHERE rn = 1
                ORDER BY asset_id, market_date ASC
                """,
                (asset_id_list, days),
            )
            rows = cur.fetchall()

    # --- 3. 构建 {asset_id: {date: val}} ---
    price_map: dict[int, dict[str, float]] = {}
    for r in rows:
        aid = r["asset_id"]
        if aid not in price_map:
            price_map[aid] = {}
        price_map[aid][str(r["market_date"])] = float(r["val"])

    # --- 4. 计算日收益率序列 ---
    def _returns(prices: dict[str, float]) -> tuple[list[str], list[float]]:
        """按日期排序，返回 (dates, returns_pct)。"""
        sorted_dates = sorted(prices.keys())
        rets = []
        ret_dates = []
        for i in range(1, len(sorted_dates)):
            prev = prices[sorted_dates[i - 1]]
            curr = prices[sorted_dates[i]]
            if prev and prev > 0:
                rets.append((curr - prev) / prev * 100)  # 百分比收益率
                ret_dates.append(sorted_dates[i])
        return ret_dates, rets

    returns_map: dict[int, list[float]] = {}
    date_sets: list[set[str]] = []
    for aid in asset_id_list:
        if aid in price_map:
            d, r = _returns(price_map[aid])
            returns_map[aid] = r
            date_sets.append(set(d))
        else:
            returns_map[aid] = []
            date_sets.append(set())

    # --- 5. 找共同日期交集（简化：用索引对齐，假设日期连续且相近） ---
    # 更稳妥的方式：按日期对齐
    # 先找所有资产都有的日期
    if date_sets:
        common_dates = date_sets[0].copy()
        for ds in date_sets[1:]:
            common_dates &= ds
        common_dates = sorted(common_dates)
    else:
        common_dates = []

    if len(common_dates) < 5:
        return {
            "ok": False,
            "error": f"共同交易日不足（{len(common_dates)} 天），无法可靠计算相关性",
            "assets": assets,
            "common_days": len(common_dates),
        }

    # 按共同日期对齐收益率
    aligned_returns: list[list[float]] = []
    for aid in asset_id_list:
        prices = price_map.get(aid, {})
        rets = []
        sorted_dates = sorted(prices.keys())
        date_to_ret = {}
        for i in range(1, len(sorted_dates)):
            prev = prices[sorted_dates[i - 1]]
            curr = prices[sorted_dates[i]]
            if prev and prev > 0:
                date_to_ret[sorted_dates[i]] = (curr - prev) / prev * 100
        aligned = [date_to_ret.get(d, 0.0) for d in common_dates]
        aligned_returns.append(aligned)

    # --- 6. 计算 Pearson 相关系数矩阵 ---
    n = len(assets)

    def _pearson(x: list[float], y: list[float]) -> float:
        m = len(x)
        if m < 2:
            return 0.0
        mx = sum(x) / m
        my = sum(y) / m
        num = sum((x[i] - mx) * (y[i] - my) for i in range(m))
        dx = math.sqrt(sum((xi - mx) ** 2 for xi in x))
        dy = math.sqrt(sum((yi - my) ** 2 for yi in y))
        if dx == 0 or dy == 0:
            return 0.0
        r = num / (dx * dy)
        # 数值稳定性：钳位到 [-1, 1]
        return max(-1.0, min(1.0, r))

    matrix: list[list[float]] = []
    pairs: list[tuple[int, int, float]] = []
    for i in range(n):
        row = []
        for j in range(n):
            if i == j:
                row.append(1.0)
            elif j < i:
                row.append(matrix[j][i])
            else:
                r = _pearson(aligned_returns[i], aligned_returns[j])
                row.append(round(r, 4))
                pairs.append((i, j, r))
        matrix.append(row)

    # --- 7. Top 正相关 / 负相关 ---
    pairs_sorted = sorted(pairs, key=lambda p: p[2], reverse=True)
    top_positive = []
    for i, j, r in pairs_sorted[:10]:
        if r > 0:
            top_positive.append({
                "asset_a": assets[i],
                "asset_b": assets[j],
                "correlation": round(r, 4),
            })
    top_negative = []
    for i, j, r in reversed(pairs_sorted[-10:]):
        if r < 0:
            top_negative.append({
                "asset_a": assets[i],
                "asset_b": assets[j],
                "correlation": round(r, 4),
            })

    return {
        "ok": True,
        "metric": metric,
        "days": days,
        "common_days": len(common_dates),
        "asset_count": n,
        "assets": assets,
        "matrix": matrix,
        "top_positive": top_positive,
        "top_negative": top_negative,
    }


def _derive_funding_interval_h(history) -> float | None:
    """由结算历史时间戳推导结算间隔（小时，审计 NEW-C）。

    取相邻 `funding_time` 差的中位数（避免个别缺失/重复记录带偏）。Binance U 本位
    多为 8h，部分品种 4h（LSK/ZRO/PAXG 等）—— 年化口径须为 `(24/间隔)×365`。
    数据不足返回 None（消费侧回退 8h，不猜测）。与 phase_derivatives_batch.py 同口径。
    """
    ts = sorted(int(f.funding_time) for f in (history or [])
                if getattr(f, "funding_time", None))
    diffs = [b - a for a, b in zip(ts, ts[1:]) if b > a]
    if not diffs:
        return None
    diffs.sort()
    return round(diffs[len(diffs) // 2] / 3_600_000, 1)


def get_asset_derivatives(asset_id: int, force_refresh: bool = False) -> dict:
    """获取代币衍生品资金面数据（多交易所聚合）。

    聚合 Binance / OKX / Bybit / Bitget / Gate 五家交易所的：
      - 资金费率（实时 + 7d/30d 历史平均，按 OI 加权）
      - 未平仓合约 OI（总价值 + 24h 变化）
      - CVD 成交净流入（24h 主动买卖净额）

    缓存 15 分钟，命中直接返回。
    """
    CACHE_TTL = 15 * 60  # 15 分钟

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确保表存在
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.asset_derivatives (
                    asset_id INTEGER PRIMARY KEY REFERENCES core.asset(asset_id) ON DELETE CASCADE,
                    symbol TEXT NOT NULL,
                    funding_rate NUMERIC(12,8),
                    funding_rate_pct NUMERIC(8,4),
                    next_funding_time TIMESTAMPTZ,
                    funding_rate_7d_avg NUMERIC(12,8),
                    funding_rate_30d_avg NUMERIC(12,8),
                    funding_interval_h NUMERIC(4,1),
                    total_oi_usd NUMERIC(20,2),
                    oi_change_24h_pct NUMERIC(8,2),
                    cvd_24h_usd NUMERIC(20,2),
                    cvd_ratio_24h NUMERIC(8,4),
                    exchanges_json JSONB,
                    available_exchanges TEXT[],
                    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # 查缓存
            if not force_refresh:
                cur.execute("""
                    SELECT * FROM biz.asset_derivatives
                    WHERE asset_id = %s
                      AND fetched_at > NOW() - %s * INTERVAL '1 second'
                """, (asset_id, CACHE_TTL))
                row = cur.fetchone()
                if row:
                    return {
                        "ok": True,
                        "cached": True,
                        "asset_id": asset_id,
                        "symbol": row["symbol"],
                        "funding_rate": float(row["funding_rate"]) if row["funding_rate"] else None,
                        "funding_rate_pct": float(row["funding_rate_pct"]) if row["funding_rate_pct"] else None,
                        "next_funding_time": row["next_funding_time"].isoformat() if row["next_funding_time"] else None,
                        "funding_rate_7d_avg": float(row["funding_rate_7d_avg"]) if row["funding_rate_7d_avg"] else None,
                        "funding_rate_30d_avg": float(row["funding_rate_30d_avg"]) if row["funding_rate_30d_avg"] else None,
                        "funding_interval_h": float(row["funding_interval_h"]) if row.get("funding_interval_h") is not None else None,
                        "total_oi_usd": float(row["total_oi_usd"]) if row["total_oi_usd"] else None,
                        "oi_change_24h_pct": float(row["oi_change_24h_pct"]) if row["oi_change_24h_pct"] else None,
                        "cvd_24h_usd": float(row["cvd_24h_usd"]) if row["cvd_24h_usd"] else None,
                        "cvd_ratio_24h": float(row["cvd_ratio_24h"]) if row["cvd_ratio_24h"] else None,
                        "exchanges": row["exchanges_json"] or {},
                        "available_exchanges": row["available_exchanges"] or [],
                        "fetched_at": row["fetched_at"].isoformat() if row["fetched_at"] else None,
                    }

            # 取代币 symbol
            cur.execute(
                "SELECT canonical_symbol, canonical_name FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset_row = cur.fetchone()
            if not asset_row:
                return {"ok": False, "error": "资产不存在"}
            symbol = asset_row["canonical_symbol"].upper()

    # ── 实时抓取（多交易所聚合）──
    try:
        from derivatives_client import (
            EXCHANGE_CLIENTS, FundingRate, OpenInterest, Trade,
        )
    except ImportError:
        return {"ok": False, "error": "derivatives_client 未就绪"}

    import concurrent.futures
    import time as _time

    exchanges_detail = {}
    available = []

    # 并行探测各交易所是否有该合约 + 取数据
    def _fetch_exchange(ex_name: str, client) -> dict:
        try:
            sym = client.format_symbol(symbol)
            # 先试资金费率，能拿到说明合约存在
            fr = client.get_funding_rate(sym)
            if not fr:
                return {"exchange": ex_name, "available": False}

            result = {"exchange": ex_name, "symbol": sym, "available": True}

            # 资金费率
            result["funding_rate"] = fr.funding_rate
            result["next_funding_time"] = fr.next_funding_time
            result["mark_price"] = fr.mark_price

            # 历史资金费率（30 条，约 7.5 天，每 8 小时一次）
            try:
                fr_hist = client.get_funding_rate_history(sym, limit=90)
                if fr_hist:
                    rates = [f.funding_rate for f in fr_hist]
                    result["funding_history_count"] = len(rates)
                    # 7 天 ≈ 21 次结算（每 8h 一次），30 天 ≈ 90 次
                    result["funding_rate_7d_avg"] = sum(rates[:21]) / min(21, len(rates)) if rates else None
                    result["funding_rate_30d_avg"] = sum(rates) / len(rates) if rates else None
                    # NEW-C：同一份历史顺带推导结算间隔（小时），供年化按实算
                    result["funding_interval_h"] = _derive_funding_interval_h(fr_hist)
            except Exception:
                pass

            # OI
            try:
                oi = client.get_open_interest(sym)
                if oi:
                    result["open_interest"] = oi.open_interest
                    result["open_interest_value"] = oi.open_interest_value
                    # 估算 OI 价值（如果没直接返回）
                    if not oi.open_interest_value and fr.mark_price:
                        result["open_interest_value"] = oi.open_interest * fr.mark_price
            except Exception:
                pass

            # OI 历史（24h 变化）
            try:
                oi_hist = client.get_open_interest_history(sym, period="1h", limit=24)
                if oi_hist and len(oi_hist) >= 2:
                    first_oi = oi_hist[0].open_interest_value or oi_hist[0].open_interest
                    last_oi = oi_hist[-1].open_interest_value or oi_hist[-1].open_interest
                    if first_oi and last_oi and first_oi > 0:
                        result["oi_change_24h_pct"] = (last_oi - first_oi) / first_oi * 100
            except Exception:
                pass

            # 最近成交（CVD 计算用）
            try:
                trades = client.get_recent_trades(sym, limit=500)
                if trades:
                    # CVD = sum(buy_quote_qty) - sum(sell_quote_qty)
                    # is_buyer_maker = True → taker 是卖方 → 卖出成交
                    buy_volume = sum(t.quote_qty for t in trades if not t.is_buyer_maker)
                    sell_volume = sum(t.quote_qty for t in trades if t.is_buyer_maker)
                    total_volume = buy_volume + sell_volume
                    cvd = buy_volume - sell_volume
                    result["cvd_recent"] = cvd
                    result["total_volume_recent"] = total_volume
                    result["cvd_ratio"] = cvd / total_volume if total_volume > 0 else 0
                    result["trades_count"] = len(trades)
            except Exception:
                pass

            return result
        except Exception as e:
            return {"exchange": ex_name, "available": False, "error": str(e)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(_fetch_exchange, name, client): name
            for name, client in EXCHANGE_CLIENTS.items()
        }
        for future in concurrent.futures.as_completed(futures):
            ex_name = futures[future]
            try:
                result = future.result()
                exchanges_detail[ex_name] = result
                if result.get("available"):
                    available.append(ex_name)
            except Exception:
                exchanges_detail[ex_name] = {"exchange": ex_name, "available": False}

    # ── 聚合计算 ──

    # 1. 加权平均资金费率（按 OI 价值加权）
    total_oi_value = 0.0
    weighted_funding = 0.0
    weighted_funding_7d = 0.0
    weighted_funding_30d = 0.0
    next_funding_ts = None
    # NEW-C：结算间隔取 OI 价值最大的交易所（费率主导来源），无 OI 时回退任一可得者
    best_funding_oi = 0.0
    funding_interval_by_oi = None
    funding_interval_any = None

    for ex in available:
        d = exchanges_detail[ex]
        oi_val = d.get("open_interest_value") or 0
        fr = d.get("funding_rate")
        if d.get("funding_interval_h") is not None:
            if funding_interval_any is None:
                funding_interval_any = d["funding_interval_h"]
            if oi_val > best_funding_oi:
                best_funding_oi = oi_val
                funding_interval_by_oi = d["funding_interval_h"]
        if oi_val and fr is not None:
            total_oi_value += oi_val
            weighted_funding += fr * oi_val
            if d.get("funding_rate_7d_avg") is not None:
                weighted_funding_7d += d["funding_rate_7d_avg"] * oi_val
            if d.get("funding_rate_30d_avg") is not None:
                weighted_funding_30d += d["funding_rate_30d_avg"] * oi_val
        if d.get("next_funding_time"):
            if next_funding_ts is None or d["next_funding_time"] < next_funding_ts:
                next_funding_ts = d["next_funding_time"]

    avg_funding = weighted_funding / total_oi_value if total_oi_value > 0 else None
    avg_funding_7d = weighted_funding_7d / total_oi_value if total_oi_value > 0 else None
    avg_funding_30d = weighted_funding_30d / total_oi_value if total_oi_value > 0 else None
    funding_interval_h = (
        funding_interval_by_oi if funding_interval_by_oi is not None else funding_interval_any
    )

    # 2. OI 24h 变化（按 OI 价值加权）
    total_oi_change_weighted = 0.0
    oi_change_total_weight = 0.0
    for ex in available:
        d = exchanges_detail[ex]
        oi_val = d.get("open_interest_value") or 0
        oi_chg = d.get("oi_change_24h_pct")
        if oi_val and oi_chg is not None:
            total_oi_change_weighted += oi_chg * oi_val
            oi_change_total_weight += oi_val

    oi_change_24h = total_oi_change_weighted / oi_change_total_weight if oi_change_total_weight > 0 else None

    # 3. CVD 聚合（各交易所相加）
    total_cvd = 0.0
    total_volume = 0.0
    for ex in available:
        d = exchanges_detail[ex]
        if d.get("cvd_recent") is not None:
            total_cvd += d["cvd_recent"]
        if d.get("total_volume_recent") is not None:
            total_volume += d["total_volume_recent"]

    cvd_ratio = total_cvd / total_volume if total_volume > 0 else None

    # ── 写入缓存 ──
    import json
    from datetime import datetime, timezone

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.asset_derivatives
                    (asset_id, symbol, funding_rate, funding_rate_pct, next_funding_time,
                     funding_rate_7d_avg, funding_rate_30d_avg, funding_interval_h,
                     total_oi_usd, oi_change_24h_pct,
                     cvd_24h_usd, cvd_ratio_24h,
                     exchanges_json, available_exchanges, fetched_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (asset_id) DO UPDATE SET
                    symbol = EXCLUDED.symbol,
                    funding_rate = EXCLUDED.funding_rate,
                    funding_rate_pct = EXCLUDED.funding_rate_pct,
                    next_funding_time = EXCLUDED.next_funding_time,
                    funding_rate_7d_avg = EXCLUDED.funding_rate_7d_avg,
                    funding_rate_30d_avg = EXCLUDED.funding_rate_30d_avg,
                    funding_interval_h = EXCLUDED.funding_interval_h,
                    total_oi_usd = EXCLUDED.total_oi_usd,
                    oi_change_24h_pct = EXCLUDED.oi_change_24h_pct,
                    cvd_24h_usd = EXCLUDED.cvd_24h_usd,
                    cvd_ratio_24h = EXCLUDED.cvd_ratio_24h,
                    exchanges_json = EXCLUDED.exchanges_json,
                    available_exchanges = EXCLUDED.available_exchanges,
                    fetched_at = NOW()
            """, (
                asset_id,
                symbol,
                avg_funding,
                round(avg_funding * 100, 4) if avg_funding is not None else None,
                datetime.fromtimestamp(next_funding_ts / 1000, tz=timezone.utc) if next_funding_ts else None,
                avg_funding_7d,
                avg_funding_30d,
                funding_interval_h,
                round(total_oi_value, 2) if total_oi_value > 0 else None,
                round(oi_change_24h, 2) if oi_change_24h is not None else None,
                round(total_cvd, 2) if total_cvd else None,
                round(cvd_ratio, 4) if cvd_ratio is not None else None,
                json.dumps(exchanges_detail, default=str),
                available,
            ))
        conn.commit()

    return {
        "ok": True,
        "cached": False,
        "asset_id": asset_id,
        "symbol": symbol,
        "funding_rate": avg_funding,
        "funding_rate_pct": round(avg_funding * 100, 4) if avg_funding is not None else None,
        "next_funding_time": datetime.fromtimestamp(next_funding_ts / 1000, tz=timezone.utc).isoformat() if next_funding_ts else None,
        "funding_rate_7d_avg": avg_funding_7d,
        "funding_rate_30d_avg": avg_funding_30d,
        "funding_interval_h": funding_interval_h,
        "total_oi_usd": round(total_oi_value, 2) if total_oi_value > 0 else None,
        "oi_change_24h_pct": round(oi_change_24h, 2) if oi_change_24h is not None else None,
        "cvd_24h_usd": round(total_cvd, 2) if total_cvd else None,
        "cvd_ratio_24h": round(cvd_ratio, 4) if cvd_ratio is not None else None,
        "exchanges": exchanges_detail,
        "available_exchanges": available,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def get_recommendation_backtest(days: int = 30, top_n: int = 10) -> dict:
    """每日推荐质量回测：统计过去 N 天推荐币的后续表现。

    由于没有完整历史价格序列，用「推荐日存档价格 vs 当前价格」近似计算持有收益。
    等 asset_price_daily 积累数据后可升级为精确的 1d/3d/7d 周期回测。

    指标：
      - 平均收益率、胜率（上涨比例）、中位数收益
      - 按评分分层（高/中/低评分组表现对比）
      - 按赛道分层
      - 最佳/最差推荐
    """
    try:
        return _get_recommendation_backtest_inner(days, top_n)
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "days": days,
            "top_n": top_n,
            "notice": "回测计算失败，请检查数据库表是否完整（需 biz.daily_recommendation、raw.api_response、src_cg.coin_info）",
            "total_recommendations": 0,
            "overall": {},
            "by_score_tier": [],
            "by_sector": [],
            "best": [],
            "worst": [],
        }


def _get_recommendation_backtest_inner(days: int, top_n: int) -> dict:
    days = max(7, min(180, days))
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确保表存在
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.daily_recommendation (
                    rec_date DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT,
                    chain TEXT,
                    contract TEXT,
                    sector TEXT,
                    source_count INTEGER,
                    composite_score NUMERIC(6,2),
                    change_24h NUMERIC(8,2),
                    volume_24h NUMERIC(20,2),
                    price_usd NUMERIC(18,8),
                    market_cap_usd NUMERIC(20,2),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (rec_date, symbol, chain)
                )
            """)

            # 取过去 N 天的全量推荐（不截断 rank）
            # 修复：消除 rank <= top_n 截断，获取全量推荐以避免样本偏置
            cur.execute("""
                SELECT rec_date, rank, symbol, name, chain, contract, sector,
                       source_count, composite_score, price_usd, market_cap_usd
                FROM biz.daily_recommendation
                WHERE rec_date >= CURRENT_DATE - %s * INTERVAL '1 day'
                ORDER BY rec_date DESC, rank ASC
            """, (days,))
            recs = [dict(r) for r in cur.fetchall()]

            if not recs:
                return {
                    "ok": True,
                    "days": days,
                    "top_n": top_n,
                    "total_recommendations": 0,
                    "unique_days": 0,
                    "message": "暂无历史推荐数据，每日推荐会自动存档，积累几天后可查看回测结果",
                    "overall": {},
                    "by_score_tier": [],
                    "by_sector": [],
                    "best": [],
                    "worst": [],
                }

            # 取每个推荐币的当前价格
            # 关联路径：daily_recommendation → core.asset_contract (contract+chain) → core.asset (asset_id)
            #           → ① core.asset_source_map(cg) → raw.api_response(cg/coin_info)
            #           → ② biz.v_asset_market_daily_primary(asset_id 精确日线最新价)
            # ⚠️ 带 contract 的链上小币严禁做 symbol 模糊兜底：同名 symbol 会撞上股票/高价资产
            #    （prod 实测 OI 撞 260 万美元同名资产、NVDA 撞 139 美元英伟达股价），
            #    仅靠收益比值护栏仍会放过 100 倍以内的错配，把均值/PF 系统性拉高。
            #    无精确合约映射的推荐宁可不参与回测，也不能拿同名资产价格冒充。
            price_map = {}  # key: (symbol_upper, chain_lower), value: current_price
            asset_id_map = {}  # key: (symbol_upper, chain_lower), value: asset_id

            # 第一步：带合约的币，用 contract (+chain) 精确匹配 asset_id 取现价
            # chain 缺失时按 contract 唯一匹配；推荐表 contract 为空串视同无合约
            rec_with_contract = [r for r in recs if r.get("contract")]
            rec_no_contract = [r for r in recs if not r.get("contract")]
            rec_symbols_by_contract = {
                (r["contract"].lower(), (r["chain"] or "").lower()): r["symbol"].upper()
                for r in rec_with_contract
            }
            if rec_with_contract:
                contract_keys = list(set(
                    (r["contract"].lower(), (r["chain"] or "").lower() or None)
                    for r in rec_with_contract
                ))
                placeholders = ",".join(["(%s, %s)"] * len(contract_keys))
                params = []
                for addr, ch in contract_keys:
                    params.extend([addr, ch])

                cur.execute(f"""
                    WITH rec_inputs(contract_address, chain) AS (
                        VALUES {placeholders}
                    ),
                    ranked_contracts AS (
                        SELECT ri.contract_address AS ri_contract,
                               COALESCE(ri.chain, '') AS ri_chain,
                               ac.asset_id, LOWER(ac.contract_address) AS contract_address,
                               LOWER(ac.chain) AS chain,
                               ROW_NUMBER() OVER (
                                   PARTITION BY ri.contract_address, COALESCE(ri.chain, '')
                                   ORDER BY (ri.chain IS NOT NULL AND LOWER(ac.chain) = ri.chain) DESC,
                                            ac.is_primary DESC, ac.contract_id
                               ) AS rn
                        FROM rec_inputs ri
                        JOIN core.asset_contract ac
                            ON LOWER(ac.contract_address) = ri.contract_address
                            AND (ri.chain IS NULL OR LOWER(ac.chain) = ri.chain)
                        JOIN core.asset a ON a.asset_id = ac.asset_id
                    ),
                    matched AS (
                        SELECT * FROM ranked_contracts WHERE rn = 1
                    ),
                    daily_prices AS (
                        SELECT m.asset_id, amd.price_usd
                        FROM matched m
                        JOIN LATERAL (
                            SELECT price_usd
                            FROM biz.v_asset_market_daily_primary
                            WHERE asset_id = m.asset_id AND price_usd > 0
                            ORDER BY market_date DESC
                            LIMIT 1
                        ) amd ON TRUE
                    )
                    SELECT m.ri_contract, m.ri_chain, m.asset_id,
                           COALESCE(
                               (rar.payload->'market_data'->'current_price'->>'usd')::NUMERIC,
                               dp.price_usd
                           ) AS current_price
                    FROM matched m
                    LEFT JOIN core.asset_source_map asm
                        ON asm.asset_id = m.asset_id
                        AND asm.source_code = 'cg'
                        AND asm.is_primary = TRUE
                    LEFT JOIN raw.api_response rar
                        ON rar.platform_code = 'cg'
                        AND rar.endpoint_code = 'coin_info'
                        AND rar.request_key = 'id=' || asm.source_asset_key
                    LEFT JOIN daily_prices dp ON dp.asset_id = m.asset_id
                    WHERE asm.source_asset_key IS NOT NULL OR dp.price_usd IS NOT NULL
                    ORDER BY rar.fetched_at DESC NULLS LAST
                """, params)

                for r in cur.fetchall():
                    # 用推荐表原始 symbol 建 key（canonical_symbol 可能与推荐 symbol 不同）
                    rec_sym = rec_symbols_by_contract.get((r["ri_contract"], r["ri_chain"]))
                    if not rec_sym:
                        continue
                    key = (rec_sym, r["ri_chain"])
                    if r["current_price"] and key not in price_map:
                        price_map[key] = float(r["current_price"])
                        asset_id_map[key] = r["asset_id"]

            # 第二步：仅无合约的主流币，用 symbol + src_cg.coin_info 匹配（取排名最高的）
            if rec_no_contract:
                symbols = list(set(r["symbol"].upper() for r in rec_no_contract))
                placeholders = ",".join(["%s"] * len(symbols))
                cur.execute(f"""
                    WITH ranked_coins AS (
                        SELECT ci.coin_id, ci.symbol, ci.market_cap_rank,
                               ROW_NUMBER() OVER (
                                   PARTITION BY UPPER(ci.symbol)
                                   ORDER BY ci.market_cap_rank NULLS LAST, ci.coin_id
                               ) AS rn
                        FROM src_cg.coin_info ci
                        WHERE UPPER(ci.symbol) IN ({placeholders})
                    ),
                    top_coins AS (
                        SELECT coin_id, UPPER(symbol) AS symbol_upper
                        FROM ranked_coins
                        WHERE rn = 1
                    )
                    SELECT tc.symbol_upper,
                           (rar.payload->'market_data'->'current_price'->>'usd')::NUMERIC AS current_price
                    FROM top_coins tc
                    LEFT JOIN raw.api_response rar
                        ON rar.platform_code = 'cg'
                        AND rar.endpoint_code = 'coin_info'
                        AND rar.request_key = 'id=' || tc.coin_id
                    WHERE rar.payload IS NOT NULL
                    ORDER BY rar.fetched_at DESC NULLS LAST
                """, symbols)

                for r in cur.fetchall():
                    key = (r["symbol_upper"], "")
                    if r["current_price"] and key not in price_map:
                        price_map[key] = float(r["current_price"])

            # 第三步：仅无合约主流币的兜底价格匹配（按资产精确 association，非 symbol 模糊）
            # 带 contract 的推荐绝不进入此分支，避免同名 symbol 跨链/跨资产错配
            unmatched_symbols = []
            for r in rec_no_contract:
                key = (r["symbol"].upper(), (r["chain"] or "").lower())
                if key not in price_map and r.get("price_usd") and float(r["price_usd"]) > 0:
                    unmatched_symbols.append(r["symbol"].upper())

            if unmatched_symbols:
                unique_symbols = list(set(unmatched_symbols))
                placeholders = ",".join(["%s"] * len(unique_symbols))
                cur.execute(f"""
                    WITH ranked_prices AS (
                        SELECT 
                            a.canonical_symbol,
                            amd.price_usd,
                            ROW_NUMBER() OVER (
                                PARTITION BY a.canonical_symbol 
                                ORDER BY amd.market_date DESC
                            ) AS rn
                        FROM biz.v_asset_market_daily_primary amd
                        JOIN core.asset a ON a.asset_id = amd.asset_id
                        WHERE UPPER(a.canonical_symbol) IN ({placeholders})
                          AND amd.price_usd IS NOT NULL
                          AND amd.price_usd > 0
                    )
                    SELECT canonical_symbol, price_usd
                    FROM ranked_prices
                    WHERE rn = 1
                """, unique_symbols)

                for r in cur.fetchall():
                    symbol_upper = r["canonical_symbol"].upper()
                    for rec in rec_no_contract:
                        if rec["symbol"].upper() == symbol_upper:
                            key = (symbol_upper, (rec["chain"] or "").lower())
                            if key not in price_map:
                                price_map[key] = float(r["price_usd"])

            # 分层抽样：确保各评分层均衡覆盖
            # 按 composite_score 分层：HIGH (≥70), MED (50-70), LOW (<50)
            tier_buckets = {"HIGH": [], "MED": [], "LOW": []}
            for r in recs:
                score = float(r.get("composite_score") or 0)
                if score >= 70:
                    tier_buckets["HIGH"].append(r)
                elif score >= 50:
                    tier_buckets["MED"].append(r)
                else:
                    tier_buckets["LOW"].append(r)

            # 价格比值护栏（最后防线）：精确合约匹配后仍可能遇到映射陈旧/数据源异常，
            # 现价/推荐价比值超出 [0.01, 100]（30 天涨超 100 倍 / 跌超 99%）判为疑似错配并剔除。
            # 真正杜绝同名错配靠上方「带合约推荐只走 contract+chain 精确匹配」，不靠这道阈值。
            MIN_PRICE_RATIO = 0.01
            MAX_PRICE_RATIO = 100.0
            excluded_outliers = []

            # 计算每个推荐的收益率
            results = []
            for r in recs:
                rec_price = float(r["price_usd"] or 0)
                key = (r["symbol"].upper(), (r["chain"] or "").lower())
                cur_price = price_map.get(key)
                if not rec_price or not cur_price or rec_price <= 0:
                    continue
                ratio = cur_price / rec_price
                if ratio > MAX_PRICE_RATIO or ratio < MIN_PRICE_RATIO:
                    excluded_outliers.append({
                        "symbol": r["symbol"],
                        "rec_date": str(r["rec_date"]),
                        "rec_price": rec_price,
                        "current_price": cur_price,
                        "ratio": round(ratio, 2),
                        "reason": "price_ratio_out_of_range",
                    })
                    continue
                return_pct = round((cur_price - rec_price) / rec_price * 100, 2)
                days_held = (
                    __import__("datetime").date.today() - r["rec_date"]
                ).days
                results.append({
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "sector": r["sector"],
                    "rec_date": str(r["rec_date"]),
                    "days_held": days_held,
                    "rec_price": rec_price,
                    "current_price": cur_price,
                    "return_pct": return_pct,
                    "score": float(r["composite_score"] or 0),
                    "rank": r["rank"],
                    "source_count": r["source_count"],
                })

            # 固定持有期回测（+1d / +3d / +7d）：推荐日存档价 → 对应 asset_id 的日线收盘价
            # 仅精确合约匹配样本参与，窗口未到期直接跳过（不用当前价冒充），
            # 与「推荐日 vs 当前价」互补：不受单一当前时点绑架，可观察收益衰减。
            horizon = []
            asset_ids = sorted(set(asset_id_map.values()))
            if asset_ids:
                import datetime as _dt
                today = _dt.date.today()
                # 直接查基表并内联 DISTINCT ON（与 v_asset_market_daily_primary 同口径），
                # 避免视图无谓的 14 列去重排序开销；实测相同结果集耗时降 ~30%
                cur.execute("""
                    SELECT DISTINCT ON (asset_id, market_date) asset_id, market_date, price_usd
                    FROM biz.asset_market_daily
                    WHERE asset_id = ANY(%s)
                      AND market_date >= CURRENT_DATE - %s * INTERVAL '1 day'
                      AND price_usd > 0
                    ORDER BY asset_id, market_date,
                             CASE source_code
                                 WHEN 'cmc' THEN 1
                                 WHEN 'cmc_historical' THEN 2
                                 WHEN 'binance_klines' THEN 3
                                 ELSE 9
                             END
                """, (asset_ids, days + 10))
                daily_by_asset = {}
                for row in cur.fetchall():
                    daily_by_asset.setdefault(row["asset_id"], []).append(
                        (row["market_date"], float(row["price_usd"]))
                    )
                horizon_buckets = {h: [] for h in (1, 3, 7)}
                for r in recs:
                    key = (r["symbol"].upper(), (r["chain"] or "").lower())
                    aid = asset_id_map.get(key)
                    rec_price = float(r["price_usd"] or 0)
                    if not aid or rec_price <= 0 or aid not in daily_by_asset:
                        continue
                    series = daily_by_asset[aid]
                    for h in (1, 3, 7):
                        win_start = r["rec_date"] + _dt.timedelta(days=h)
                        if win_start > today:
                            continue
                        win_end = r["rec_date"] + _dt.timedelta(days=h + 2)
                        hit = next((p for d, p in series if win_start <= d <= win_end), None)
                        if not hit:
                            continue
                        ratio = hit / rec_price
                        if ratio > MAX_PRICE_RATIO or ratio < MIN_PRICE_RATIO:
                            continue
                        horizon_buckets[h].append(round((hit - rec_price) / rec_price * 100, 2))
                for h in (1, 3, 7):
                    vals = horizon_buckets[h]
                    if not vals:
                        continue
                    wins = [v for v in vals if v > 0]
                    losses = [v for v in vals if v < 0]
                    aw = sum(wins) / len(wins) if wins else 0
                    al = abs(sum(losses) / len(losses)) if losses else 0
                    horizon.append({
                        "days": h,
                        "label": f"+{h} 天",
                        "count": len(vals),
                        "avg_return_pct": round(sum(vals) / len(vals), 2),
                        "median_return_pct": round(sorted(vals)[len(vals) // 2], 2),
                        "win_rate_pct": round(len(wins) / len(vals) * 100, 1),
                        "profit_factor": round(aw / al, 2) if al > 0 else None,
                    })

            if not results:
                return {
                    "ok": True,
                    "days": days,
                    "top_n": top_n,
                    "total_recommendations": len(recs),
                    "unique_days": len(set(r["rec_date"] for r in recs)),
                    "message": "有推荐存档但当前价格数据不足，无法计算收益",
                    "overall": {},
                    "by_score_tier": [],
                    "by_sector": [],
                    "best": [],
                    "worst": [],
                    "horizon": [],
                    "excluded_outliers": len(excluded_outliers),
                    "outlier_examples": excluded_outliers[:5],
                    "unmatched_count": len(recs) - len(excluded_outliers),
                    "data_quality_note": (
                        f"0/{len(recs)} 条推荐匹配到可信现价；带合约链上币不作 symbol 模糊匹配，"
                        "避免撞上同名股票/高价资产"
                    ),
                }

            # 总体统计
            returns = [r["return_pct"] for r in results]
            wins = [r for r in results if r["return_pct"] > 0]
            losses = [r for r in results if r["return_pct"] < 0]
            avg_win = sum(r["return_pct"] for r in wins) / len(wins) if wins else 0
            avg_loss = abs(sum(r["return_pct"] for r in losses) / len(losses)) if losses else 0
            win_rate = round(len(wins) / len(results) * 100, 1)
            avg_return = round(sum(returns) / len(results), 2)
            median_return = sorted(returns)[len(returns) // 2]
            profit_factor = round(avg_win / avg_loss, 2) if avg_loss > 0 else None

            overall = {
                "total_samples": len(results),
                "unique_days": len(set(r["rec_date"] for r in results)),
                "avg_return_pct": avg_return,
                "median_return_pct": round(median_return, 2),
                "win_rate_pct": win_rate,
                "profit_factor": profit_factor,
                "avg_win_pct": round(avg_win, 2),
                "avg_loss_pct": round(avg_loss, 2),
                "best_return_pct": round(max(returns), 2),
                "worst_return_pct": round(min(returns), 2),
            }

            # 按评分分层（高 >=70, 中 50-70, 低 <50）
            tiers = [
                ("high", "高评分 (≥70)", lambda r: r["score"] >= 70),
                ("medium", "中评分 (50-70)", lambda r: 50 <= r["score"] < 70),
                ("low", "低评分 (<50)", lambda r: r["score"] < 50),
            ]
            by_score_tier = []
            tier_notes = []
            for tid, tlabel, tfn in tiers:
                group = [r for r in results if tfn(r)]
                if not group:
                    # 显式标注样本不足的层级
                    tier_notes.append(f"{tlabel} 样本不足(0)，实盘 composite_score 无此档推荐")
                    continue
                g_returns = [r["return_pct"] for r in group]
                g_wins = [r for r in group if r["return_pct"] > 0]
                g_losses = [r for r in group if r["return_pct"] < 0]
                g_avg_win = sum(r["return_pct"] for r in g_wins) / len(g_wins) if g_wins else 0
                g_avg_loss = abs(sum(r["return_pct"] for r in g_losses) / len(g_losses)) if g_losses else 0
                g_profit_factor = round(g_avg_win / g_avg_loss, 2) if g_avg_loss > 0 else None
                by_score_tier.append({
                    "tier": tid,
                    "label": tlabel,
                    "count": len(group),
                    "avg_return_pct": round(sum(g_returns) / len(group), 2),
                    "win_rate_pct": round(len(g_wins) / len(group) * 100, 1),
                    "profit_factor": g_profit_factor,
                })

            # 按赛道分层
            sector_groups = {}
            for r in results:
                sec = r["sector"] or "other"
                sector_groups.setdefault(sec, []).append(r)
            by_sector = []
            for sec, group in sorted(sector_groups.items(), key=lambda x: -len(x[1])):
                if len(group) < 2:
                    continue
                g_returns = [r["return_pct"] for r in group]
                g_wins = [r for r in group if r["return_pct"] > 0]
                by_sector.append({
                    "sector": sec,
                    "sector_label": SECTOR_LABELS.get(sec, sec),
                    "count": len(group),
                    "avg_return_pct": round(sum(g_returns) / len(group), 2),
                    "win_rate_pct": round(len(g_wins) / len(group) * 100, 1),
                })

            # 最佳/最差 Top 5
            sorted_by_return = sorted(results, key=lambda r: -r["return_pct"])
            best = sorted_by_return[:5]
            worst = sorted_by_return[-5:][::-1]

    return {
        "ok": True,
        "days": days,
        "top_n": top_n,
        "total_recommendations": len(recs),
        "unique_days": len(set(r["rec_date"] for r in recs)),
        "overall": overall,
        "by_score_tier": by_score_tier,
        "by_sector": by_sector,
        "best": best,
        "worst": worst,
        "horizon": horizon,
        "tier_coverage": {
            "HIGH": len(tier_buckets.get("HIGH", [])),
            "MED": len(tier_buckets.get("MED", [])),
            "LOW": len(tier_buckets.get("LOW", [])),
        },
        "tier_notes": tier_notes,
        "excluded_outliers": len(excluded_outliers),
        "outlier_examples": excluded_outliers[:5],
        "unmatched_count": len(recs) - len(results) - len(excluded_outliers),
        "data_quality_note": (
            f"仅 {len(results)}/{len(recs)} 条推荐匹配到可信现价"
            f"（有合约按 contract 精确匹配，无合约主流币按 symbol 匹配；"
            f"{len(recs) - len(results)} 条因缺价格映射未计入，"
            f"其中 {len(excluded_outliers)} 条为比值超 {MIN_PRICE_RATIO}~{MAX_PRICE_RATIO} 的疑似错配）；"
            "带合约链上币不作 symbol 模糊匹配，避免撞上同名股票/高价资产"
        ),
    }


def get_divergence_signals(asset_id: int) -> dict:
    """情绪 × 价格 × 链上 背离检测。

    基于当前快照 + 已有变化率指标（7d/30d），识别两类经典背离：

    顶部背离（看空）：
      - 社交情绪高涨（sentiment_score > 65）
      - 价格滞涨或微涨（24h 涨幅 < 5%，或 7d 涨幅 < 10%）
      - 链上资金流出（鲸鱼 7d 减持 > 3%，或 24h 大额转入交易所 > 市值 0.1%）
      → 散户 FOMO 但聪明钱在出货

    底部背离（看多）：
      - 社交情绪低迷（sentiment_score < 35）
      - 价格微跌或横盘（24h 跌幅 < 5%，或 7d 跌幅 < 10%）
      - 链上资金流入（鲸鱼 7d 增持 > 3%，或持有者 7d 增长 > 5%）
      → 散户绝望但聪明钱在吸筹

    返回信号列表 + 各维度原始指标。
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 1. 基础信息
            cur.execute(
                "SELECT asset_id, canonical_symbol, canonical_name, primary_sector "
                "FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset = cur.fetchone()
            if not asset:
                return {"ok": False, "error": "资产不存在"}

            # 2. 价格/市值优先从权威行情源 biz.asset_market_daily 取（与 market-history 实时同步）
            #    social_heat.market_json 缺失率高且可能陈旧，仅作为 sentiment_score 来源和行情 fallback。
            sentiment_score = None
            price_change_24h = None
            price_change_7d = None
            market_cap = None
            try:
                cur.execute("""
                    SELECT change_24h, change_7d, market_cap, price_usd
                    FROM (
                        SELECT change_24h, change_7d, market_cap, price_usd,
                               ROW_NUMBER() OVER (
                                   ORDER BY CASE source_code
                                       WHEN 'cmc' THEN 0
                                       WHEN 'cmc_historical' THEN 1
                                       ELSE 99 END,
                                   market_date DESC
                               ) AS rn
                        FROM biz.asset_market_daily
                        WHERE asset_id = %s
                          AND source_code IN ('cmc', 'cmc_historical')
                    ) sub
                    WHERE rn = 1
                    LIMIT 1
                """, (asset_id,))
                md = cur.fetchone()
                if md:
                    price_change_24h = md.get("change_24h")
                    price_change_7d = md.get("change_7d")
                    market_cap = float(md.get("market_cap") or 0) if md.get("market_cap") else None
            except psycopg.errors.UndefinedTable:
                pass

            cur.execute("""
                SELECT score, sentiment_json, trend_json, market_json, fetched_at
                FROM biz.asset_social_heat WHERE asset_id = %s
            """, (asset_id,))
            social_row = cur.fetchone()

            if social_row:
                sent = social_row.get("sentiment_json") or {}
                sentiment_score = sent.get("sentiment_score") or sent.get("score")
                market = social_row.get("market_json") or {}
                # 若日级行情表无数据，才回退到 social_heat
                if price_change_24h is None:
                    price_change_24h = market.get("price_change_24h")
                if price_change_7d is None:
                    price_change_7d = market.get("price_change_7d")
                if market_cap is None:
                    market_cap = float(market.get("market_cap_usd") or 0) if market.get("market_cap_usd") else None

            # 3. 链上持仓变化（取最新一条，主链优先）
            cur.execute("""
                SELECT DISTINCT ON (asset_id)
                       top10_concentration, total_holders,
                       holder_change_7d, holder_change_30d,
                       whale_balance_change_7d_pct, whale_balance_change_30d_pct,
                       exchange_wallet_pct, chain, snapshot_date
                FROM biz.onchain_holder_snapshot
                WHERE asset_id = %s
                ORDER BY asset_id, snapshot_date DESC, chain
            """, (asset_id,))
            onchain_row = cur.fetchone()

            whale_change_7d = None
            whale_change_30d = None
            holder_change_7d = None
            holder_change_7d_pct = None
            total_holders = None
            if onchain_row:
                whale_change_7d = onchain_row.get("whale_balance_change_7d_pct")
                whale_change_30d = onchain_row.get("whale_balance_change_30d_pct")
                holder_change_7d = onchain_row.get("holder_change_7d")
                total_holders = onchain_row.get("total_holders")
                if total_holders and total_holders > 0 and holder_change_7d is not None:
                    holder_change_7d_pct = round(holder_change_7d / total_holders * 100, 2)

            # 4. 24h 大额转入交易所
            cur.execute("""
                SELECT COUNT(*) AS tx_count,
                       COALESCE(SUM(value_usd), 0) AS total_value_usd
                FROM biz.onchain_transfer_log
                WHERE asset_id = %s
                  AND is_to_exchange = TRUE
                  AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
                  AND block_timestamp >= NOW() - INTERVAL '24 hours'
            """, (asset_id,))
            transfer_row = cur.fetchone()
            exchange_inflow_24h = float(transfer_row["total_value_usd"] or 0) if transfer_row else 0
            exchange_inflow_tx = int(transfer_row["tx_count"] or 0) if transfer_row else 0

            # 流入占市值比例
            exchange_inflow_pct = None
            if market_cap and market_cap > 0 and exchange_inflow_24h > 0:
                exchange_inflow_pct = round(exchange_inflow_24h / market_cap * 100, 4)

    # ── 背离检测逻辑 ──
    signals = []

    def _num(v):
        try:
            return float(v)
        except (ValueError, TypeError):
            return None

    s_score = _num(sentiment_score)
    p_24h = _num(price_change_24h)
    p_7d = _num(price_change_7d)
    w_7d = _num(whale_change_7d)
    h_7d_pct = _num(holder_change_7d_pct)
    ex_pct = _num(exchange_inflow_pct)

    # 顶部背离条件
    top_conds = []
    if s_score is not None:
        top_conds.append(("high_sentiment", s_score > 65, f"情绪分 {s_score:.1f}（>65 高涨）"))
    if p_24h is not None:
        top_conds.append(("price_stagnant_up", p_24h < 5, f"24h 涨幅 {p_24h:+.2f}%（<5% 滞涨）"))
    elif p_7d is not None:
        top_conds.append(("price_stagnant_up", p_7d < 10, f"7d 涨幅 {p_7d:+.2f}%（<10% 滞涨）"))
    if w_7d is not None:
        top_conds.append(("whale_selling", w_7d < -3, f"鲸鱼 7d 变化 {w_7d:+.2f}%（<-3% 减持）"))
    if ex_pct is not None:
        top_conds.append(("exchange_inflow", ex_pct > 0.1, f"24h 转入交易所 {ex_pct:.4f}%（>0.1% 抛压）"))

    top_matched = [c for c in top_conds if c[1]]
    # 当可用条件不足 5 个时（如 sentiment 缺失），降低匹配阈值，支持简化版两路/三路背离
    available_conds = len(top_conds)
    top_threshold = 3 if available_conds >= 5 else 2
    if len(top_matched) >= top_threshold and available_conds >= 2:
        signals.append({
            "type": "bearish_divergence",
            "label": "顶部背离",
            "severity": "high" if len(top_matched) >= min(4, available_conds) else "medium",
            "confidence": round(len(top_matched) / len(top_conds) * 100, 0) if top_conds else 0,
            "description": "社交情绪高涨但价格滞涨、链上资金流出，散户 FOMO 而聪明钱出货",
            "conditions": [{"key": k, "matched": m, "detail": d} for k, m, d in top_conds],
            "simplified": available_conds < 5,
        })

    # 底部背离条件
    bot_conds = []
    if s_score is not None:
        bot_conds.append(("low_sentiment", s_score < 35, f"情绪分 {s_score:.1f}（<35 低迷）"))
    if p_24h is not None:
        bot_conds.append(("price_stagnant_down", p_24h > -5, f"24h 跌幅 {p_24h:+.2f}%（>-5% 抗跌）"))
    elif p_7d is not None:
        bot_conds.append(("price_stagnant_down", p_7d > -10, f"7d 跌幅 {p_7d:+.2f}%（>-10% 抗跌）"))
    if w_7d is not None:
        bot_conds.append(("whale_buying", w_7d > 3, f"鲸鱼 7d 变化 {w_7d:+.2f}%（>+3% 增持）"))
    if h_7d_pct is not None:
        bot_conds.append(("holder_growth", h_7d_pct > 5, f"持有者 7d 增长 {h_7d_pct:+.2f}%（>+5% 扩散）"))

    bot_matched = [c for c in bot_conds if c[1]]
    # 当可用条件不足 5 个时（如 sentiment 缺失），降低匹配阈值，支持简化版两路/三路背离
    available_bot_conds = len(bot_conds)
    bot_threshold = 3 if available_bot_conds >= 5 else 2
    if len(bot_matched) >= bot_threshold and available_bot_conds >= 2:
        signals.append({
            "type": "bullish_divergence",
            "label": "底部背离",
            "severity": "high" if len(bot_matched) >= min(4, available_bot_conds) else "medium",
            "confidence": round(len(bot_matched) / len(bot_conds) * 100, 0) if bot_conds else 0,
            "description": "社交情绪低迷但价格抗跌、链上资金流入，散户绝望而聪明钱吸筹",
            "conditions": [{"key": k, "matched": m, "detail": d} for k, m, d in bot_conds],
            "simplified": available_bot_conds < 5,
        })

    # 原始指标（用于前端展示）
    metrics = {
        "sentiment_score": s_score,
        "price_change_24h": p_24h,
        "price_change_7d": p_7d,
        "market_cap_usd": market_cap,
        "whale_change_7d_pct": w_7d,
        "whale_change_30d_pct": _num(whale_change_30d),
        "holder_change_7d_pct": h_7d_pct,
        "total_holders": total_holders,
        "exchange_inflow_24h_usd": exchange_inflow_24h,
        "exchange_inflow_24h_pct": ex_pct,
        "exchange_inflow_tx_24h": exchange_inflow_tx,
    }

    return {
        "ok": True,
        "asset_id": asset_id,
        "symbol": asset["canonical_symbol"],
        "name": asset["canonical_name"],
        "sector": asset["primary_sector"] or "other",
        "signals": signals,
        "metrics": metrics,
        "data_availability": {
            "sentiment": s_score is not None,
            "price": p_24h is not None or p_7d is not None,
            "onchain": w_7d is not None or h_7d_pct is not None,
            "exchange_flow": transfer_row is not None,
        },
    }


# 审计 §4.2 #9：竞品市值需落在一个数量级内（±3×），避免用 Aave 给 meme 做估值对标
_COMPETITOR_MCAP_BAND = 3.0


def get_sector_competitors(asset_id: int, limit: int = 8) -> dict:
    """同赛道竞品结构化对比：按 primary_sector 找同赛道币，聚合关键指标横向对比。

    对比维度：
      - 基础：市值 / FDV / 价格
      - 代币经济学：总供应量 / 流通量 / 通胀率
      - 链上：Top10 集中度 / 持有者数
      - 社交：热度分 / X 粉丝
      - 解锁：未来 30 天解锁 %
      - 融资：融资轮数 / 总金额
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 1. 取当前币的赛道
            cur.execute(
                "SELECT asset_id, canonical_symbol, canonical_name, primary_sector, asset_type "
                "FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            target = cur.fetchone()
            if not target:
                return {"ok": False, "error": "资产不存在"}
            sector = target["primary_sector"] or "other"

            # 1b. 取当前币市值（审计 §4.2 #9：竞品必须「同量级」，不能用 Aave 给 meme 做估值对标）
            cur.execute("""
                SELECT COALESCE(
                           NULLIF((input_snapshot_json->>'market_cap')::NUMERIC, 0),
                           NULLIF((input_snapshot_json->>'fdv')::NUMERIC, 0)
                       ) AS mcap
                FROM biz.asset_token_unlocks WHERE asset_id = %s
            """, (asset_id,))
            _trow = cur.fetchone()
            target_mcap = _pressure_float(_trow["mcap"]) if _trow else None
            if not target_mcap:
                cur.execute("""
                    SELECT market_cap FROM biz.asset_market_daily
                    WHERE asset_id = %s AND market_cap IS NOT NULL
                    ORDER BY market_date DESC LIMIT 1
                """, (asset_id,))
                _trow2 = cur.fetchone()
                target_mcap = _pressure_float(_trow2["market_cap"]) if _trow2 else None

            # 2. 找同赛道币（排除自己），按「市值量级 + 资产属性」匹配（审计 §4.2 #9）
            #    额外过滤：meme 赛道排除 asset_type='coin'（主流公链币被误分类的情况）
            extra_filter = ""
            if sector == "meme":
                extra_filter = "AND a.asset_type != 'coin'"

            def _query_competitors(use_band: bool):
                band_clause = ""
                params: list = [sector, asset_id]
                if use_band and target_mcap:
                    band_clause = "WHERE (COALESCE(am.mcap, 0) BETWEEN %s AND %s)"
                    params += [target_mcap / _COMPETITOR_MCAP_BAND, target_mcap * _COMPETITOR_MCAP_BAND]
                params += [target.get("asset_type"), target_mcap or 0, limit]
                cur.execute(f"""
                    WITH sector_assets AS (
                        SELECT a.asset_id, a.canonical_symbol, a.canonical_name, a.asset_type,
                               a.primary_sector
                        FROM core.asset a
                        WHERE a.primary_sector = %s
                          AND a.asset_id <> %s
                          {extra_filter}
                    ),
                    asset_mcap AS (
                        SELECT asset_id,
                               COALESCE(
                                   NULLIF((cb.input_snapshot_json->>'market_cap')::NUMERIC, 0),
                                   NULLIF((cb.input_snapshot_json->>'fdv')::NUMERIC, 0),
                                   0
                               ) AS mcap
                        FROM biz.asset_token_unlocks cb
                        WHERE cb.asset_id IN (SELECT asset_id FROM sector_assets)
                    )
                    SELECT sa.asset_id, sa.canonical_symbol, sa.canonical_name, sa.asset_type,
                           COALESCE(am.mcap, 0) AS mcap
                    FROM sector_assets sa
                    LEFT JOIN asset_mcap am ON am.asset_id = sa.asset_id
                    {band_clause}
                    ORDER BY (sa.asset_type = %s) DESC,
                             ABS(COALESCE(am.mcap, 0) - %s) ASC,
                             sa.canonical_symbol
                    LIMIT %s
                """, tuple(params))
                return cur.fetchall()

            comp_rows = _query_competitors(use_band=True)
            if len(comp_rows) < 3:
                # 同量级候选不足 3 个时回退到「同赛道」全量（仍按资产属性排序），避免空列表
                comp_rows = _query_competitors(use_band=False)
                matched_by = "sector_only"
            else:
                matched_by = "mcap_band_and_type"

            if not comp_rows:
                return {
                    "ok": True,
                    "sector": sector,
                    "sector_label": SECTOR_LABELS.get(sector, sector),
                    "matched_by": matched_by,
                    "target": {
                        "asset_id": target["asset_id"],
                        "symbol": target["canonical_symbol"],
                        "name": target["canonical_name"],
                    },
                    "competitors": [],
                    "metrics": [],
                }

            comp_ids = [r["asset_id"] for r in comp_rows]
            all_ids = [asset_id] + comp_ids

            # 3. 批量取各维度数据
            # 3a. 代币经济学
            cur.execute("""
                SELECT asset_id, total_supply, circulating_supply, max_supply,
                       buy_tax_pct, sell_tax_pct, contract_renounced, lp_locked
                FROM biz.asset_tokenomics WHERE asset_id = ANY(%s)
            """, (all_ids,))
            tokenomics_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}

            # 3b. 链上持仓（最新一条）
            cur.execute("""
                SELECT DISTINCT ON (asset_id)
                       asset_id, top10_concentration, total_holders,
                       holder_change_30d, whale_balance_change_30d_pct
                FROM biz.onchain_holder_snapshot
                WHERE asset_id = ANY(%s)
                ORDER BY asset_id, snapshot_date DESC
            """, (all_ids,))
            onchain_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}

            # 3c. 社交热度
            cur.execute("""
                SELECT asset_id, score, community_json
                FROM biz.asset_social_heat WHERE asset_id = ANY(%s)
            """, (all_ids,))
            social_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}

            # 3d. 解锁（未来 30 天解锁 %）
            cur.execute("""
                SELECT asset_id, unlock_events_json, input_snapshot_json
                FROM biz.asset_token_unlocks WHERE asset_id = ANY(%s)
            """, (all_ids,))
            unlock_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}

            # 3e. 融资
            try:
                cur.execute("""
                    SELECT asset_id, COUNT(*) AS raise_count,
                           SUM(amount) AS total_raised
                    FROM biz.asset_raises
                    WHERE asset_id = ANY(%s)
                    GROUP BY asset_id
                """, (all_ids,))
                raise_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}
            except psycopg.errors.UndefinedTable:
                raise_map = {}

            # 3f. 日级行情表（与 /api/research/<id>/market-history 同源，最可靠）
            #     cmc 快照优先，cmc_historical 回填兜底，按优先级取每个资产最新一条
            try:
                cur.execute("""
                    SELECT asset_id, price_usd, market_cap, fdv,
                           circulating_supply, total_supply, change_24h
                    FROM (
                        SELECT asset_id, price_usd, market_cap, fdv,
                               circulating_supply, total_supply, change_24h,
                               ROW_NUMBER() OVER (
                                   PARTITION BY asset_id
                                   ORDER BY CASE source_code
                                       WHEN 'cmc' THEN 0
                                       WHEN 'cmc_historical' THEN 1
                                       ELSE 99 END,
                                   market_date DESC
                               ) AS rn
                        FROM biz.asset_market_daily
                        WHERE asset_id = ANY(%s)
                          AND source_code IN ('cmc', 'cmc_historical')
                    ) sub
                    WHERE rn = 1
                """, (all_ids,))
                market_daily_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}
            except psycopg.errors.UndefinedTable:
                market_daily_map = {}

            # 3g. CMC 报价快照 fallback（按资产取该资产最新 quote_time，避免全局最大时间导致该资产无记录）
            try:
                cur.execute("""
                    SELECT DISTINCT ON (cb.asset_id)
                           cb.asset_id, q.price_usd, q.market_cap, q.fdv,
                           q.circulating_supply, q.total_supply, q.max_supply,
                           q.percent_change_24h AS change_24h
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = ANY(%s)
                    ORDER BY cb.asset_id, q.quote_time DESC
                """, (all_ids,))
                cmc_quote_map = {r["asset_id"]: dict(r) for r in cur.fetchall()}
            except psycopg.errors.UndefinedTable:
                cmc_quote_map = {}

            # 3h. 市值/价格/涨跌幅（多源 fallback：日级行情 > unlock > social_heat > cmc_snapshot > tokenomics推算）
            def _get_mcap_price_change(aid):
                """返回 (mcap, price, fdv, change_24h)，多源 fallback。"""
                change_24h = None
                # 1. 从日级行情表取（与 market-history 同源，最可靠）
                m = market_daily_map.get(aid)
                if m:
                    mcap = m.get("market_cap")
                    price = m.get("price_usd")
                    fdv = m.get("fdv")
                    if m.get("change_24h") is not None:
                        change_24h = m["change_24h"]
                    if mcap or price or fdv:
                        return (mcap, price, fdv, change_24h)
                # 2. 从 unlock input_snapshot 取
                row = unlock_map.get(aid)
                if row:
                    snap = row.get("input_snapshot_json") or {}
                    mcap = snap.get("market_cap") or snap.get("market_cap_usd")
                    price = snap.get("price") or snap.get("price_usd")
                    fdv = snap.get("fdv") or snap.get("fdv_usd")
                    if snap.get("change_24h") is not None:
                        change_24h = snap["change_24h"]
                    if mcap or price:
                        return (mcap, price, fdv, change_24h)
                # 3. 从 social_heat market_json 取
                s = social_map.get(aid)
                if s:
                    mj = s.get("market_json") or {}
                    mcap = mj.get("market_cap") or mj.get("market_cap_usd")
                    price = mj.get("price") or mj.get("price_usd")
                    fdv = mj.get("fdv") or mj.get("fully_diluted_valuation")
                    if mj.get("change_24h") is not None:
                        change_24h = mj["change_24h"]
                    if mcap or price:
                        return (mcap, price, fdv, change_24h)
                # 3.5 从 CMC 报价快照取（最可靠的 fallback）
                q = cmc_quote_map.get(aid)
                if q:
                    mcap = q.get("market_cap")
                    price = q.get("price_usd")
                    fdv = q.get("fdv")
                    if q.get("change_24h") is not None:
                        change_24h = q["change_24h"]
                    if mcap or price:
                        return (mcap, price, fdv, change_24h)
                # 4. 从 tokenomics 推算（价格 * 流通量）
                t = tokenomics_map.get(aid) or {}
                price = t.get("price_usd")
                circ = t.get("circulating_supply")
                fdv = None
                mcap = None
                if price and circ:
                    try:
                        mcap = float(price) * float(circ)
                    except (ValueError, TypeError):
                        pass
                total = t.get("total_supply")
                if price and total:
                    try:
                        fdv = float(price) * float(total)
                    except (ValueError, TypeError):
                        pass
                return (mcap, price, fdv, change_24h)

            # 4. 组装竞品列表
            def _build_coin(aid, symbol, name, atype):
                mcap, price, fdv, change_24h = _get_mcap_price_change(aid)
                t = tokenomics_map.get(aid) or {}
                o = onchain_map.get(aid) or {}
                s = social_map.get(aid) or {}
                u = unlock_map.get(aid) or {}
                r = raise_map.get(aid) or {}

                # 计算未来 30 天解锁 %
                unlock_30d_pct = None
                events = u.get("unlock_events_json") or []
                if events:
                    from datetime import datetime, timedelta
                    now = datetime.utcnow().date()
                    thirty = now + timedelta(days=30)
                    total_pct = 0.0
                    for ev in events:
                        if not ev.get("is_upcoming"):
                            continue
                        d = ev.get("date")
                        if not d:
                            continue
                        try:
                            ev_date = datetime.strptime(d[:10], "%Y-%m-%d").date()
                        except (ValueError, TypeError):
                            continue
                        if ev_date <= thirty:
                            pct = ev.get("pct") or 0
                            try:
                                total_pct += float(pct)
                            except (ValueError, TypeError):
                                pass
                    unlock_30d_pct = round(total_pct, 2) if total_pct else 0

                # X 粉丝数
                community = s.get("community_json") or {}
                x_followers = None
                for plat in ("x", "twitter", "X"):
                    if plat in community:
                        x_followers = community[plat].get("followers")
                        break

                circ_supply = t.get("circulating_supply")
                total_supply = t.get("total_supply")
                max_supply = t.get("max_supply")
                # CMC 权威 supply 校验：tokenomics 为空或偏离 >10 倍时用 CMC 覆盖
                q = cmc_quote_map.get(aid)
                if q:
                    def _sanitize_supply(tok_val, q_key):
                        q_val = q.get(q_key)
                        if q_val is None:
                            return tok_val
                        if tok_val is None:
                            return q_val
                        try:
                            tvf = float(tok_val)
                            qvf = float(q_val)
                            if qvf > 0 and (tvf / qvf > 10 or tvf / qvf < 0.1):
                                return q_val  # 单位疑似错误，用权威值覆盖
                        except (ValueError, TypeError, ZeroDivisionError):
                            pass
                        return tok_val

                    circ_supply = _sanitize_supply(circ_supply, "circulating_supply")
                    total_supply = _sanitize_supply(total_supply, "total_supply")
                    max_supply = _sanitize_supply(max_supply, "max_supply")
                # 未流通占比（原 inflation_pct 命名误导，实为「未流通占比」，已更名 unlocked_pct）。
                # 防御：circ > total 说明 supply 来源单位不一致（tokenomics 与 CMC 混用），
                # 此时不输出负值爆炸，置为 None。
                unlocked_pct = None
                try:
                    circ_f = float(circ_supply)
                    total_f = float(total_supply)
                    if total_f > 0 and circ_f >= 0 and circ_f <= total_f:
                        unlocked_pct = round((1 - circ_f / total_f) * 100, 2)
                except (ValueError, TypeError, ZeroDivisionError):
                    pass

                return {
                    "asset_id": aid,
                    "symbol": symbol,
                    "name": name,
                    "type": atype,
                    "is_target": aid == asset_id,
                    "market_cap": mcap,
                    "fdv": fdv,
                    "price": price,
                    "change_24h": float(change_24h) if change_24h is not None else None,
                    "total_supply": total_supply,
                    "circulating_supply": circ_supply,
                    "unlocked_pct": unlocked_pct,
                    "buy_tax_pct": t.get("buy_tax_pct"),
                    "sell_tax_pct": t.get("sell_tax_pct"),
                    "contract_renounced": t.get("contract_renounced"),
                    "lp_locked": t.get("lp_locked"),
                    "top10_concentration": o.get("top10_concentration"),
                    "total_holders": o.get("total_holders"),
                    "holder_change_30d": o.get("holder_change_30d"),
                    "social_score": s.get("score"),
                    "x_followers": x_followers,
                    "unlock_30d_pct": unlock_30d_pct,
                    "raise_count": r.get("raise_count"),
                    "total_raised": r.get("total_raised"),
                }

            competitors = []
            # 目标币放第一个
            competitors.append(_build_coin(
                target["asset_id"], target["canonical_symbol"],
                target["canonical_name"], target["asset_type"],
            ))
            for r in comp_rows:
                coin = _build_coin(
                    r["asset_id"], r["canonical_symbol"],
                    r["canonical_name"], r["asset_type"],
                )
                # 过滤全列未采集的噪声行：除基础字段外，所有数据字段都为空/None/0
                data_fields = ("market_cap", "fdv", "price", "total_supply",
                               "circulating_supply", "unlocked_pct", "unlock_30d_pct",
                               "top10_concentration", "total_holders", "social_score",
                               "x_followers", "raise_count", "total_raised",
                               "buy_tax_pct", "sell_tax_pct", "contract_renounced", "lp_locked")
                has_any_data = any(
                    coin.get(f) is not None and coin.get(f) != 0 and coin.get(f) != ""
                    for f in data_fields
                )
                if has_any_data:
                    competitors.append(coin)

            # 5. 指标定义（前端表格列）
            metrics = [
                {"key": "market_cap", "label": "市值", "format": "usd_big"},
                {"key": "fdv", "label": "FDV", "format": "usd_big"},
                {"key": "price", "label": "价格", "format": "usd_price"},
                {"key": "change_24h", "label": "24h涨跌", "format": "pct"},
                {"key": "total_supply", "label": "总供应量", "format": "number_big"},
                {"key": "circulating_supply", "label": "流通量", "format": "number_big"},
                {"key": "unlocked_pct", "label": "未流通占比", "format": "pct"},
                {"key": "unlock_30d_pct", "label": "30天解锁%", "format": "pct"},
                {"key": "top10_concentration", "label": "Top10集中度", "format": "pct"},
                {"key": "total_holders", "label": "持有者数", "format": "number_big"},
                {"key": "social_score", "label": "社交热度分", "format": "score"},
                {"key": "x_followers", "label": "X粉丝", "format": "number_big"},
                {"key": "raise_count", "label": "融资轮数", "format": "number"},
                {"key": "total_raised", "label": "融资总额", "format": "usd_big"},
            ]

            return {
                "ok": True,
                "sector": sector,
                "sector_label": SECTOR_LABELS.get(sector, sector),
                "matched_by": matched_by,
                "target": {
                    "asset_id": target["asset_id"],
                    "symbol": target["canonical_symbol"],
                    "name": target["canonical_name"],
                },
                "competitors": competitors,
                "metrics": metrics,
            }


def get_latest_research_thesis(asset_id: int) -> dict | None:
    """读取某代币最新一条研究结论（不含历史版本）。"""
    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                SELECT thesis_id, asset_id, stance, conviction, thesis_json,
                       key_metrics_json, risks_json, catalysts_json,
                       sources_json, analysis_json,
                       source_notebook_id, created_at, updated_at
                FROM biz.research_thesis WHERE asset_id = %s
                ORDER BY updated_at DESC, thesis_id DESC LIMIT 1
            """, (asset_id,))
            row = cur.fetchone()
    return _thesis_row_to_dict(row)


# ── P4：投研结论前向跟踪（方案 §1.3/§5）──
# 三档闸门阈值当前均标 uncalibrated（无前向样本）。本组函数补上「结论 → 前向收益」链路：
# 生成时写一行（建仓基准），日级任务到期回填 T+7/30/90，积累后可验证闸门区分度。

_THESIS_FORWARD_HORIZONS: tuple[tuple[int, str], ...] = (
    (7, "ret_t7_pct"), (30, "ret_t30_pct"), (90, "ret_t90_pct"),
)


def _thesis_forward_payload(determinism_3tier: dict | None) -> dict:
    """从三档确定性结果抽取前向跟踪落表字段。

    缺档位时留 None（不臆造）：s/m 档恒存在，l 档 score 可能为 None（不可评估）→
    tier_l_evaluable 按 tier 判定，未给出 tier 时同样留 None。
    """
    t3 = determinism_3tier or {}
    s = t3.get("s") or {}
    m = t3.get("m") or {}
    l = t3.get("l") or {}
    l_tier = l.get("tier")
    return {
        "tier_s_score": _to_float(s.get("score")),
        "tier_m_score": _to_float(m.get("score")),
        "tier_l_evaluable": (None if l_tier is None else (l_tier != "not_evaluable")),
        "gate_s_open": (None if not s else bool((s.get("gate") or {}).get("open"))),
        "gate_m_open": (None if not m else bool((m.get("gate") or {}).get("open"))),
    }


def _forward_return_pct(price_at, price_due) -> float | None:
    """前向收益（%）= (到期价 / 基准价 - 1) × 100；任一侧缺失或非正 → None（不写假数）。"""
    p0 = _to_float(price_at)
    p1 = _to_float(price_due)
    if not p0 or p0 <= 0 or not p1 or p1 <= 0:
        return None
    return round((p1 / p0 - 1.0) * 100.0, 2)


def _fetch_as_of_price(cur, asset_id: int):
    """取 as_of 建仓基准价：`market_date <= 北京今日` 的最近收盘价。

    取「最近可得」而非严格当日：结论多在盘中生成，当日 ETL（每 6 小时）可能尚未写入
    该资产的日行；若严格取当日会留下 price_at 永久为空的行，永远无法回填。
    同一日期多来源时 cmc 优先、其次 cmc_historical（与 _build_structured_metrics_from_snapshot 同口径）。
    """
    cur.execute("""
        SELECT price_usd FROM biz.asset_market_daily
        WHERE asset_id = %s
          AND source_code IN ('cmc', 'cmc_historical')
          AND market_date <= (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date
          AND price_usd IS NOT NULL AND price_usd > 0
        ORDER BY market_date DESC,
                 CASE source_code WHEN 'cmc' THEN 0 ELSE 1 END
        LIMIT 1
    """, (asset_id,))
    row = cur.fetchone()
    if not row:
        return None
    return _to_float(row["price_usd"] if isinstance(row, dict) else row[0])


def backfill_thesis_forward_track(log=None) -> dict:
    """日级回填：对未完成的前向跟踪行，按 as_of+7/30/90 到期取价算前向收益。

    - 幂等：已填的期次不重算；只填「已到期 且 该期次为空 且 price_at 非空」的格。
    - price_at 为空 → 该行三期均跳过（无基准价算不出收益，不写假数），计入 skipped_no_price。
    - 三期全部非空 → 置 filled_at（离开到期扫描索引）。
    """
    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    stats = {"scanned": 0, "filled_cells": 0, "rows_completed": 0, "skipped_no_price": 0}
    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                SELECT track_id, asset_id, as_of, price_at,
                       ret_t7_pct, ret_t30_pct, ret_t90_pct,
                       ((as_of + 7)  <= (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date) AS due_7,
                       ((as_of + 30) <= (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date) AS due_30,
                       ((as_of + 90) <= (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date) AS due_90
                FROM biz.thesis_forward_track
                WHERE filled_at IS NULL
                ORDER BY as_of ASC
            """)
            rows = cur.fetchall()
            stats["scanned"] = len(rows)

            for r in rows:
                price_at = _to_float(r["price_at"])
                if not price_at:
                    stats["skipped_no_price"] += 1
                    continue
                upd = {}
                for days, col in _THESIS_FORWARD_HORIZONS:
                    if not r[f"due_{days}"] or r[col] is not None:
                        continue
                    # 到期日（as_of+days）当日或之后的首个可得收盘价
                    cur.execute(f"""
                        SELECT price_usd FROM biz.asset_market_daily
                        WHERE asset_id = %s
                          AND source_code IN ('cmc', 'cmc_historical')
                          AND market_date >= (%s::date + %s)
                          AND price_usd IS NOT NULL AND price_usd > 0
                        ORDER BY market_date ASC,
                                 CASE source_code WHEN 'cmc' THEN 0 ELSE 1 END
                        LIMIT 1
                    """, (r["asset_id"], r["as_of"], days))
                    prow = cur.fetchone()
                    ret = _forward_return_pct(price_at, prow["price_usd"] if prow else None)
                    if ret is not None:
                        upd[col] = ret
                if not upd:
                    continue
                sets = ", ".join(f"{c} = %s" for c in upd)
                cur.execute(
                    f"UPDATE biz.thesis_forward_track SET {sets} WHERE track_id = %s",
                    (*upd.values(), r["track_id"]),
                )
                stats["filled_cells"] += len(upd)
                merged = {c: (upd.get(c) if c in upd else r[c])
                          for _d, c in _THESIS_FORWARD_HORIZONS}
                if all(v is not None for v in merged.values()):
                    cur.execute(
                        "UPDATE biz.thesis_forward_track SET filled_at = NOW() WHERE track_id = %s",
                        (r["track_id"],),
                    )
                    stats["rows_completed"] += 1
        conn.commit()
    _emit(
        f"前向跟踪回填：扫描 {stats['scanned']} 行，填入 {stats['filled_cells']} 格，"
        f"完成 {stats['rows_completed']} 行，无基准价跳过 {stats['skipped_no_price']} 行"
    )
    return stats


def generate_research_thesis(asset_id: int, log=None) -> dict:
    """基于资料库生成结构化研究结论（stance/conviction/thesis/risks/catalysts/key_metrics）。

    结论严格依据笔记本资料库，并附带抛压评分作为量化辅助；每次生成追加一条新记录，
    保留历史版本用于「当时判断 vs 后续走势」回溯。
    """
    def _strip_nul(o):
        """递归剔除字符串中的 NUL（U+0000）——PostgreSQL text/jsonb 不接受 \\x00。

        2026-10-04：thesis 重生偶发 `\\u0000 cannot be converted to text`——
        笔记本资料（sources 等）里爬取文本含 NUL，json.dumps 原样带入 INSERT 即被拒。
        """
        if isinstance(o, str):
            return o.replace("\x00", "")
        if isinstance(o, list):
            return [_strip_nul(v) for v in o]
        if isinstance(o, dict):
            return {k: _strip_nul(v) for k, v in o.items()}
        return o

    def _jd(o, **kw):
        """json.dumps 前先剥 NUL（确保参数里没有 U+0000）。"""
        return json.dumps(_strip_nul(o), ensure_ascii=False, **kw)

    def _emit(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    from crypto_research.config import get_settings
    from crypto_research.clients.llm_client import LLMClient, extract_json_from_llm_response

    settings = get_settings(require_database=True)
    llm = LLMClient(settings, rpm=30, timeout=120)
    if not llm.is_available():
        return {"ok": False, "error": "LLM 未配置，无法生成结论"}

    # 1. 读取笔记本快照（不存在则先创建）
    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("SELECT notebook_id, snapshot_json, missing_json FROM biz.research_notebook WHERE asset_id = %s", (asset_id,))
            nb = cur.fetchone()
    if not nb:
        created = get_or_create_research_notebook(asset_id)
        if not created.get("ok"):
            return {"ok": False, "error": created.get("error", "无法创建笔记本")}
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("SELECT notebook_id, snapshot_json, missing_json FROM biz.research_notebook WHERE asset_id = %s", (asset_id,))
                nb = cur.fetchone()

    notebook_id = nb["notebook_id"]
    snapshot = nb.get("snapshot_json") or {}
    missing_items = nb.get("missing_json") or []
    sources = _build_research_sources(snapshot)
    if not sources:
        return {"ok": False, "error": "该代币暂无投研资料，无法生成结论"}

    context = _format_research_context(sources)
    if len(context) > 40000:
        context = context[:40000]

    # 2. 收集所有结构化指标（强制 LLM 只能引用这些数字，禁止幻觉）
    structured = snapshot.get("structured") or {}
    pressure = compute_unlock_pressure(asset_id)
    tokenomics = structured.get("tokenomics") or {}
    social = structured.get("social") or {}
    onchain = structured.get("onchain") or {}
    unlocks = structured.get("unlocks") or {}
    contracts = structured.get("contracts") or []

    # 组装结构化指标 JSON（LLM 所有数字必须从这里取）
    metrics_structured = {
        "market": {},
        "tokenomics": {},
        "unlock": {},
        "onchain": {},
        "social": {},
        "pressure": {},
        "derivatives": {},
    }

    # 市场数据（多源 fallback：日级行情 > unlock snapshot > social_heat market > CMC 快照 > tokenomics推算）
    # 优先级与 /api/research/<id>/market-history、divergence 对齐，确保结论页数字与实时 API 一致。
    market_price = None
    market_mcap = None
    market_fdv = None
    market_snapshot_time = None

    # 1. 从 biz.asset_market_daily 取（与实时 API 同源，最可靠）
    #    cmc 快照优先，cmc_historical 回填兜底
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT price_usd, market_cap, fdv, market_date
                    FROM (
                        SELECT price_usd, market_cap, fdv, market_date,
                               ROW_NUMBER() OVER (
                                   ORDER BY CASE source_code
                                       WHEN 'cmc' THEN 0
                                       WHEN 'cmc_historical' THEN 1
                                       ELSE 99 END,
                                   market_date DESC
                               ) AS rn
                        FROM biz.asset_market_daily
                        WHERE asset_id = %s
                          AND source_code IN ('cmc', 'cmc_historical')
                    ) sub
                    WHERE rn = 1
                    LIMIT 1
                """, (asset_id,))
                row = cur.fetchone()
                if row:
                    market_price = _to_float(row.get("price_usd"))
                    market_mcap = _to_float(row.get("market_cap"))
                    market_fdv = _to_float(row.get("fdv"))
                    market_snapshot_time = str(row.get("market_date")) if row.get("market_date") else None
    except (psycopg.errors.UndefinedTable, Exception):
        pass

    # 2. 从 unlock input_snapshot 取
    if (market_price is None and market_mcap is None and market_fdv is None) and isinstance(unlocks, dict):
        snap = unlocks.get("input_snapshot_json") or {}
        p = _to_float(snap.get("price") or snap.get("price_usd"))
        m = _to_float(snap.get("market_cap") or snap.get("market_cap_usd"))
        f = _to_float(snap.get("fdv") or snap.get("fdv_usd") or snap.get("fully_diluted_valuation"))
        t = snap.get("snapshot_time") or snap.get("updated_at") or snap.get("quote_time")
        if p is not None or m is not None or f is not None:
            market_price = p
            market_mcap = m
            market_fdv = f
            market_snapshot_time = t

    # 3. 从 social_heat market_json 取
    if (market_price is None and market_mcap is None) and isinstance(social, dict):
        mj = social.get("market_json") or {}
        p = _to_float(mj.get("price") or mj.get("price_usd"))
        m = _to_float(mj.get("market_cap") or mj.get("market_cap_usd"))
        f = _to_float(mj.get("fdv") or mj.get("fully_diluted_valuation"))
        t = mj.get("snapshot_time") or mj.get("updated_at") or mj.get("quote_time")
        if p is not None or m is not None or f is not None:
            market_price = p
            market_mcap = m
            market_fdv = f
            market_snapshot_time = t

    # 4. 从 CMC 最新报价快照取（按资产取该资产最新 quote_time，避免全局最大时间导致该资产无记录）
    if market_price is None and market_mcap is None:
        try:
            with get_db() as conn:
                with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                    cur.execute("""
                        SELECT q.price_usd, q.market_cap, q.fdv, q.quote_time
                        FROM biz.coin_basic cb
                        JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                        WHERE cb.asset_id = %s
                        ORDER BY q.quote_time DESC
                        LIMIT 1
                    """, (asset_id,))
                    row = cur.fetchone()
                    if row:
                        market_price = _to_float(row.get("price_usd"))
                        market_mcap = _to_float(row.get("market_cap"))
                        market_fdv = _to_float(row.get("fdv"))
                        market_snapshot_time = str(row.get("quote_time")) if row.get("quote_time") else None
        except (psycopg.errors.UndefinedTable, Exception):
            pass

    # 5. 从 tokenomics 推算（价格 * 流通量/总量）
    if market_mcap is None and tokenomics:
        price = _to_float(tokenomics.get("price_usd"))
        circ = _to_float(tokenomics.get("circulating_supply"))
        total = _to_float(tokenomics.get("total_supply"))
        if price is not None and circ is not None:
            market_price = price
            market_mcap = price * circ
        if market_fdv is None and price is not None and total is not None:
            market_fdv = price * total

    if market_price is not None:
        metrics_structured["market"]["price_usd"] = market_price
    if market_mcap is not None:
        metrics_structured["market"]["market_cap_usd"] = market_mcap
    if market_fdv is not None:
        metrics_structured["market"]["fdv_usd"] = market_fdv
    if market_snapshot_time is not None:
        metrics_structured["market"]["snapshot_time"] = market_snapshot_time

    # 代币经济学（supply 优先使用 CMC 权威快照，避免 tokenomics 提取的单位错误传导到结论）
    _auth_supply = {}
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT q.total_supply, q.circulating_supply, q.max_supply, q.quote_time
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = %s
                    ORDER BY q.quote_time DESC
                    LIMIT 1
                """, (asset_id,))
                _row = cur.fetchone()
                if _row:
                    _auth_supply = {k: _row[k] for k in ("total_supply", "circulating_supply", "max_supply") if _row[k] is not None}
                    if _row.get("quote_time"):
                        _auth_supply["_quote_time"] = _row["quote_time"]
    except (psycopg.errors.UndefinedTable, Exception):
        pass

    def _prefer_auth_supply(tok_key: str, default_auth: bool = False):
        """在「CMC 权威快照」与「tokenomics 抓取值」之间裁决单一事实源。

        审计 P0-3（2026-09-26）：流通量原先默认信 tokenomics（09-04 快照 712,104,762），
        而 CMC 最新快照已是 683,977,453（09-25），同一页面因此出现
        71.2% / 68.4% / 100% 三个流通比例。裁决规则：
          1. 明显量级偏差（>10x 或 <0.1x）→ 无论默认偏好，一律用 CMC 权威值（单位错误防护）；
          2. default_auth=True（流通量）→ 优先 CMC：它是唯一带快照时间、由链上+市场推导的源，
             tokenomist 的 released_pct=100% / float_pct=100% 与 circulating<max_supply 直接冲突，
             判定为不可靠，不再作为流通量事实源；
          3. 其余（total / max）→ 保留原行为优先 tokenomics（P0-1 已确认 max_supply 才是
             真稀释基数，CMC 会自我下调至等于流通量）。
        """
        tok_val = tokenomics.get(tok_key)
        auth_val = _auth_supply.get(tok_key)
        if auth_val is None:
            return tok_val
        if tok_val is None:
            return auth_val
        try:
            tv = float(tok_val)
            av = float(auth_val)
            if av > 0 and (tv / av > 10 or tv / av < 0.1):
                return auth_val  # 单位疑似错误，用权威值覆盖
            if default_auth and av > 0:
                return auth_val
        except (ValueError, TypeError, ZeroDivisionError):
            pass
        return tok_val

    if tokenomics:
        _total_supply = _prefer_auth_supply("total_supply")
        _circ_supply = _prefer_auth_supply("circulating_supply", default_auth=True)
        _max_supply = _prefer_auth_supply("max_supply")
        if _total_supply:
            metrics_structured["tokenomics"]["total_supply"] = _total_supply
        if _circ_supply:
            metrics_structured["tokenomics"]["circulating_supply"] = _circ_supply
        if _max_supply:
            metrics_structured["tokenomics"]["max_supply"] = _max_supply

        # 裁决留痕：流通量的唯一事实源 + 快照时间（审计 P0-3 要求页面只出现一个流通比例）
        _qtime = _auth_supply.get("_quote_time")
        _pct_of_max = None
        try:
            _cs_f = float(_circ_supply or 0)
            _ms_f = float(_max_supply or 0)
            if _cs_f > 0 and _ms_f > 0:
                _pct_of_max = round(_cs_f / _ms_f * 100.0, 2)
                metrics_structured["tokenomics"]["circulating_pct_of_max"] = _pct_of_max
        except (ValueError, TypeError):
            pass
        # 只有源站自报值**确实**与裁决口径冲突（>5pp）才列为弃用，避免无冲突时也挂告示
        _ov = unlocks.get("overview") if isinstance(unlocks, dict) else None
        _rejected = []
        if _pct_of_max is not None and isinstance(_ov, dict):
            for _k, _lab in (("released_pct", "释放进度"), ("float_pct", "流通率")):
                try:
                    _vf = float(_ov.get(_k))
                except (TypeError, ValueError):
                    continue
                if abs(_vf - _pct_of_max) > 5:
                    _rejected.append(f"tokenomist {_lab} {_vf}%（与 circulating<max_supply 冲突）")
        metrics_structured["tokenomics"]["supply_adjudication"] = {
            "circulating_source": ("cmc_quote_snapshot" if _auth_supply.get("circulating_supply") is not None
                                   else "biz.asset_tokenomics"),
            "circulating_snapshot_time": str(_qtime) if _qtime else None,
            "rejected_sources": _rejected,
        }
        if tokenomics.get("buy_tax_pct") is not None:
            metrics_structured["tokenomics"]["buy_tax_pct"] = tokenomics["buy_tax_pct"]
        if tokenomics.get("sell_tax_pct") is not None:
            metrics_structured["tokenomics"]["sell_tax_pct"] = tokenomics["sell_tax_pct"]

    # 解锁数据（结构化，LLM 必须严格引用，禁止自行推演解锁时间/金额）
    unlock_pct_30d = None
    if pressure and pressure.get("unlock_pct_30d") is not None:
        unlock_pct_30d = pressure["unlock_pct_30d"]
    metrics_structured["unlock"]["unlock_pct_30d"] = unlock_pct_30d
    # get_asset_unlocks 的键名是 unlock_events（审计 F4：旧代码读 events/unlock_events_json 恒为空，
    # 导致解锁事件从未进入结构化指标，upcoming_events_count 永远 0 → 被误判为「无解锁抛压」）
    _unlock_events = []
    _unlock_input = {}
    if isinstance(unlocks, dict):
        _unlock_events = (
            unlocks.get("unlock_events")
            or unlocks.get("events")
            or unlocks.get("unlock_events_json")
            or []
        )
        _unlock_input = unlocks.get("input_snapshot") or {}
        if not isinstance(_unlock_events, list):
            _unlock_events = []
        upcoming = [e for e in _unlock_events if isinstance(e, dict) and e.get("is_upcoming")]
        metrics_structured["unlock"]["upcoming_events_count"] = len(upcoming)
        if upcoming:
            next_event = upcoming[0]
            metrics_structured["unlock"]["next_unlock_date"] = next_event.get("date")
            metrics_structured["unlock"]["next_unlock_pct"] = next_event.get("pct")
            metrics_structured["unlock"]["next_unlock_value_usd"] = next_event.get("value_usd") or next_event.get("amount_usd")
        metrics_structured["unlock"]["total_events"] = len(_unlock_events)

    # 审计 P0-2：下次解锁金额/比例一律以 biz.asset_unlock_event（由 unlock_ratio × 供应量 × 现价
    # 重算而来）为准，覆盖 tokenomist 页面 Value 列（实测 PONS 低估约 600 倍：$123.46K → $7,417万）。
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """SELECT unlock_date, unlock_amount, unlock_ratio_total,
                              unlock_ratio_mcap, unlock_value_usd
                       FROM biz.v_unlock_event_canonical
                       WHERE asset_id = %s AND unlock_date >= CURRENT_DATE
                       ORDER BY unlock_date ASC LIMIT 1""",
                    (asset_id,),
                )
                _ue = cur.fetchone()
        if _ue:
            if _ue.get("unlock_value_usd") is not None:
                metrics_structured["unlock"]["next_unlock_value_usd"] = _to_float(_ue["unlock_value_usd"])
            if _ue.get("unlock_amount") is not None:
                metrics_structured["unlock"]["next_unlock_amount"] = _to_float(_ue["unlock_amount"])
            if _ue.get("unlock_ratio_total") is not None:
                metrics_structured["unlock"]["next_unlock_pct"] = _to_float(_ue["unlock_ratio_total"])
            metrics_structured["unlock"]["next_unlock_value_basis"] = "unlock_ratio_x_supply_x_price"
    except Exception as e:
        _emit(f"解锁事件表读取失败（沿用页面值）: {e}")
    # 数据可用性：解锁事件或 input_snapshot 非空才算「真无解锁」，否则是「未采集」（审计 F4）
    _pressure_upcoming = 0
    if isinstance(pressure, dict):
        _pressure_upcoming = (pressure.get("detail") or {}).get("upcoming_events_count") or 0
    metrics_structured["unlock"]["data_available"] = bool(
        _unlock_events or _unlock_input or _pressure_upcoming
    )

    # 链上持仓
    if onchain and onchain.get("by_chain"):
        chains = list(onchain["by_chain"].keys())
        metrics_structured["onchain"]["chains"] = chains
        # 取第一条链的集中度数据
        first_chain = chains[0] if chains else None
        if first_chain and onchain["by_chain"][first_chain]:
            cd = onchain["by_chain"][first_chain]
            if isinstance(cd, list) and cd:
                latest = cd[-1] if isinstance(cd[-1], dict) else {}
            elif isinstance(cd, dict):
                latest = cd
            else:
                latest = {}
            if latest.get("top10_concentration") is not None:
                metrics_structured["onchain"]["top10_concentration_pct"] = latest["top10_concentration"]
            if latest.get("total_holders") is not None:
                metrics_structured["onchain"]["total_holders"] = latest["total_holders"]

    # 社交热度
    if isinstance(social, dict):
        if social.get("score") is not None:
            metrics_structured["social"]["social_score"] = social["score"]
        if social.get("sentiment_score") is not None:
            metrics_structured["social"]["sentiment_score"] = social["sentiment_score"]
        cj = social.get("community_json") or {}
        for plat in ("x", "twitter", "X"):
            if plat in cj and cj[plat].get("followers"):
                metrics_structured["social"]["x_followers"] = cj[plat]["followers"]
                break

    # 抛压评分
    if pressure:
        metrics_structured["pressure"]["pressure_score"] = pressure.get("pressure_score")
        metrics_structured["pressure"]["risk_level"] = pressure.get("risk_level")
        # A3 相邻缺陷（2026-09-27）：分量缺失标记注入结构化指标，配合 system_prompt
        # 规则 5 的子条，禁止把「分量缺失导致的低分」断言为「无抛压」。
        if pressure.get("is_partial") is not None:
            metrics_structured["pressure"]["is_partial"] = pressure["is_partial"]
            metrics_structured["pressure"]["missing_inputs"] = pressure.get("missing_inputs") or []
            metrics_structured["pressure"]["components_available"] = pressure.get("components_available")
            metrics_structured["pressure"]["components_total"] = pressure.get("components_total")
        if pressure.get("top10_concentration") is not None:
            metrics_structured["pressure"]["top10_concentration_pct"] = pressure["top10_concentration"]

    # 衍生品资金面（情绪维度核心数据）
    _emit("采集衍生品资金面数据...")
    deriv = None
    try:
        deriv = get_asset_derivatives(asset_id)
        if deriv and deriv.get("ok"):
            # get_asset_derivatives 返回扁平 dict（字段在顶层，无 "data" 包裹），
            # 旧写法 deriv.get("data") or {} 恒为空 → 衍生品永远注入不进 thesis（审计 F1）
            d = deriv.get("data") or deriv
            if d.get("funding_rate") is not None:
                metrics_structured["derivatives"]["funding_rate"] = d["funding_rate"]
            if d.get("funding_rate_pct") is not None:
                metrics_structured["derivatives"]["funding_rate_pct"] = d["funding_rate_pct"]
            if d.get("funding_rate_7d_avg") is not None:
                metrics_structured["derivatives"]["funding_rate_7d_avg"] = d["funding_rate_7d_avg"]
            if d.get("funding_rate_30d_avg") is not None:
                metrics_structured["derivatives"]["funding_rate_30d_avg"] = d["funding_rate_30d_avg"]
            if d.get("total_oi_usd") is not None:
                metrics_structured["derivatives"]["total_oi_usd"] = d["total_oi_usd"]
            if d.get("oi_change_24h_pct") is not None:
                metrics_structured["derivatives"]["oi_change_24h_pct"] = d["oi_change_24h_pct"]
            if d.get("cvd_24h_usd") is not None:
                metrics_structured["derivatives"]["cvd_24h_usd"] = d["cvd_24h_usd"]
            if d.get("cvd_ratio_24h") is not None:
                metrics_structured["derivatives"]["cvd_ratio_24h"] = d["cvd_ratio_24h"]
            if d.get("available_exchanges"):
                metrics_structured["derivatives"]["exchange_count"] = len(d["available_exchanges"])
    except Exception as e:
        _emit(f"衍生品数据采集失败（不影响结论生成）: {e}")

    # 数据时效（审计 F7）：标注各数据源滞后小时数，供 LLM 在结论中显式提示
    _freshness: dict = {}
    _mkt_fresh = _data_freshness(metrics_structured["market"].get("snapshot_time"))
    if _mkt_fresh:
        _freshness["market"] = _mkt_fresh
    if isinstance(social, dict):
        _soc_fresh = _data_freshness(social.get("fetched_at"))
        if _soc_fresh:
            _freshness["social"] = _soc_fresh
    if isinstance(onchain, dict):
        _oc_dates = [
            items[0].get("snapshot_date")
            for items in (onchain.get("by_chain") or {}).values()
            if isinstance(items, list) and items
        ]
        _oc_dates = [d for d in _oc_dates if d]
        if _oc_dates:
            _oc_fresh = _data_freshness(max(_oc_dates))
            if _oc_fresh:
                _freshness["onchain"] = _oc_fresh
    if isinstance(unlocks, dict) and unlocks.get("updated_at"):
        _ul_fresh = _data_freshness(unlocks.get("updated_at"))
        if _ul_fresh:
            _freshness["unlock"] = _ul_fresh
    if isinstance(deriv, dict) and deriv.get("ok") and deriv.get("fetched_at"):
        _dv_fresh = _data_freshness(deriv.get("fetched_at"))
        if _dv_fresh:
            _freshness["derivatives"] = _dv_fresh
    if _freshness:
        metrics_structured["data_freshness"] = _freshness

    # ── 催化剂数据（从 asset_catalyst 取，建立 ID 级关联）──
    catalysts_list = []
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT ac.catalyst_id, ac.source_code, ac.title, ac.body_text,
                           ac.published_at, ac.event_category,
                           ac.ai_event_type, ac.ai_sentiment, ac.ai_summary,
                           ac.seo_keywords, ac.related_pairs, ac.source_url,
                           cal.link_source, cal.confidence,
                           cih.horizon_days
                    FROM biz.catalyst_asset_link cal
                    JOIN biz.asset_catalyst ac ON ac.catalyst_id = cal.catalyst_id
                    -- 审计 §4.2 #7：horizon_days 只存在于 catalyst_impact；显式 0 表示无时间窗口，
                    -- 该条禁止进结论。未推导出影响（NULL）不视为 0，仍允许进入上下文。
                    LEFT JOIN LATERAL (
                        SELECT ci.horizon_days
                        FROM biz.catalyst_impact ci
                        WHERE ci.catalyst_id = ac.catalyst_id AND ci.asset_id = cal.asset_id
                        LIMIT 1
                    ) cih ON TRUE
                    WHERE cal.asset_id = %s
                      AND ac.published_at >= NOW() - INTERVAL '180 days'
                    ORDER BY ac.published_at DESC
                    LIMIT 30
                    """,
                    (asset_id,),
                )
                rows = cur.fetchall()
                for r in rows:
                    catalysts_list.append({
                        "catalyst_id": r["catalyst_id"],
                        "source_code": r["source_code"],
                        "title": r["title"],
                        "summary": r["ai_summary"] or r["title"],
                        "published_at": str(r["published_at"]) if r["published_at"] else None,
                        "event_category": r["event_category"],
                        "event_type": r["ai_event_type"],
                        "sentiment": r["ai_sentiment"],
                        "related_pairs": r["related_pairs"],
                        "source_url": r["source_url"],
                        "link_source": r["link_source"],
                        "confidence": float(r["confidence"]) if r["confidence"] else None,
                        "horizon_days": r["horizon_days"],
                    })
        if catalysts_list:
            # 审计 §4.2 #7：事件聚类去重 + 弱相关过滤（30 条 → <15）。
            # 若弱相关项被全部剔除后为空，则回退到去重结果，避免过度过滤导致无催化剂可用。
            _raw_count = len(catalysts_list)
            _deduped = _dedupe_catalyst_impacts(
                catalysts_list, symbol=snapshot.get("symbol"), name=snapshot.get("name"),
                limit=15, horizon_gate=False,
            )
            _clean = [c for c in _deduped if not c.get("excluded_reason")]
            # 审计 §4.2 #7：horizon_days 显式 = 0（无时间窗口）的条目禁止进结论
            for _c in _clean:
                if _c.get("horizon_days") == 0:
                    _c["excluded_reason"] = "no_horizon"
            _consumable = [c for c in _clean if not c.get("excluded_reason")]
            _fallback = [c for c in _deduped if c.get("horizon_days") != 0]
            catalysts_list = _consumable or _fallback or _deduped
            metrics_structured["catalysts"] = {
                "total_count": _raw_count,
                "after_dedupe_count": len(catalysts_list),
                "bullish_count": sum(1 for c in catalysts_list if c["sentiment"] == "bullish"),
                "bearish_count": sum(1 for c in catalysts_list if c["sentiment"] == "bearish"),
                "neutral_count": sum(1 for c in catalysts_list if c["sentiment"] == "neutral"),
                "source_count": len(set(c["source_code"] for c in catalysts_list)),
                "items": catalysts_list,
                # 去重/过滤留痕（前端「催化剂去重明细」展示）
                "excluded_items": [c for c in _deduped if c.get("excluded_reason")],
            }
            _emit(f"催化剂数据：原始 {_raw_count} 条 → 去重过滤后 {len(catalysts_list)} 条")
    except Exception as e:
        _emit(f"催化剂数据采集失败（不影响结论生成）: {e}")

    # ── 竞品对标（审计 §4.2 #9：thesis 必须消费 /competitors，估值维度需同量级横向对标）──
    try:
        _comp = get_sector_competitors(asset_id, limit=8)
        _comp_items = [c for c in (_comp.get("competitors") or []) if not c.get("is_target")]
        if _comp_items:
            metrics_structured["competitors"] = {
                "sector": _comp.get("sector"),
                "sector_label": _comp.get("sector_label"),
                "matched_by": _comp.get("matched_by"),
                "count": len(_comp_items),
                "items": [
                    {
                        "symbol": c.get("symbol"),
                        "name": c.get("name"),
                        "type": c.get("type"),
                        "market_cap": c.get("market_cap"),
                        "fdv": c.get("fdv"),
                        "price": c.get("price"),
                        "change_24h": c.get("change_24h"),
                        "unlocked_pct": c.get("unlocked_pct"),
                        "unlock_30d_pct": c.get("unlock_30d_pct"),
                        "top10_concentration": c.get("top10_concentration"),
                        "social_score": c.get("social_score"),
                    }
                    for c in _comp_items[:5]
                ],
            }
            _emit(f"竞品数据：{_comp.get('sector_label')} 赛道 {len(_comp_items)} 个对标（匹配方式 {_comp.get('matched_by')}）")
    except Exception as e:
        _emit(f"竞品数据采集失败（不影响结论生成）: {e}")

    # ── 基本面补充（工单 SSOT-001：改由 get_asset_fundamentals 唯一事实源装配）──
    # 链上 Top10 集中度、社交热度已分别落在 onchain / social 维度。改造前此处的 inline _fund
    # 只吃 lp_locked / contract_renounced / buy_tax_pct / sell_tax_pct，导致库里已有的
    # 分配 / 销毁 / 排放 / 通胀 / 治理 / 用途 从未进入投研结论主线（此前只进入解锁测算支线）。
    # 现改为消费唯一事实源，与解锁 prompt、页面三端同源。
    # 仍缺且本轮不可行的：协议收入/费用（无 fees 采集管道）、审计报告结构化（无 OCR/解析管道），
    # 两者均需新增外部采集，属独立工单，见交付说明。
    try:
        _fund = fundamentals_raw_values(get_asset_fundamentals(asset_id))
    except Exception as e:
        _fund = {}
        _emit(f"基本面装配失败（不影响结论生成）: {e}")
    if _fund:
        metrics_structured["fundamentals"] = _fund
        _emit(f"基本面补充：{', '.join(sorted(_fund.keys()))}")

    metrics_json_str = json.dumps(metrics_structured, ensure_ascii=False, indent=2, default=str)

    _emit("调用 LLM 生成研究结论...")
    system_prompt = (
        "你是一名资深加密货币投研分析师。请严格只依据下面「资料库」和「结构化指标」中的内容，"
        "输出一个结构化的研究结论 JSON。\n\n"
        "【绝对禁止规则】\n"
        "1. 所有数字、百分比、金额、时间点必须直接引用「结构化指标」中的数据，禁止自行推演、估算或编造。\n"
        "2. 如果结构化指标中某项为 null 或不存在，你不能在结论中写入相关数字，也不能猜测。\n"
        "3. 供应量相关数字（total_supply / circulating_supply / max_supply / 总供应量 / 流通量 / 最大供应量）"
        "必须严格以「结构化指标」中的 tokenomics 字段为准，绝对禁止使用资料库正文中出现的 supply 数字"
        "（文档原文可能存在单位错误或过时数据，一律以结构化指标为准）。\n"
        "4. 解锁风险描述必须严格使用 unlock.data_available / unlock_pct_30d / upcoming_events_count：\n"
        "   - 若 unlock.data_available = false（解锁数据源缺失/未采集），禁止断言「无解锁抛压」或"
        "「未来30天无代币解锁」，必须写「解锁数据缺失，无法排除抛压」。\n"
        "   - 若 unlock.data_available = true 且 unlock_pct_30d = 0 或 null，且 upcoming_events_count = 0，"
        "则必须写「未来30天无代币解锁」，禁止写存在解锁。\n"
        "   - 若有解锁，只能引用 next_unlock_date / next_unlock_pct / next_unlock_value_usd 的具体值。\n"
        "5. 抛压风险等级必须严格使用 pressure.risk_level，不能自行判断高低。\n"
        "   - 若 pressure.is_partial = true（有分量未采集，见 pressure.missing_inputs），"
        "禁止把低分断言为「无抛压」「无集中度风险」等；必须写明「抛压分仅基于 "
        "components_available/components_total 个分量，缺失项无法排除风险」（如 Top10 集中度缺失）。\n"
        "   - 仅当 pressure.is_partial = false（分量齐备）时，低分才可写为「当前未见明显抛压」。\n"
        "6. 营收/收入趋势描述必须基于实际序列判断，禁止用「持续下滑」等绝对化表述描述非单调序列："
        "   - 仅当最近 N 个月/周连续下降时，才可用「持续下滑」。"
        "   - 若存在反弹（如 6 月→7 月回升），必须描述为「先降后升」或「近 X 月/周整体下降但期间有反弹」。"
        "   - 若数据末尾月份带 * 号（表示预估/月度未完结），必须标注「* 为预估/不完整数据」。\n"
        "7. 金额单位必须统一、无歧义：\n"
        "   - 英文/代码场景用 B=十亿、M=百万、K=千；中文场景统一用「亿」「千万」「百万」，禁止把 2.48B 写成「约2.48亿」（2.48B=24.8亿）。\n"
        "   - 引用结构化指标 market.market_cap_usd / market.fdv_usd 时，按实际数值换算，不得篡改数量级。\n"
        "8. 论点必须基于资料库事实，并在 citations 中用 [编号] 标注依据（编号对应资料库条目）。\n"
"   - citations 必须指向【带 URL 的可核验来源】（官网/docs/公告/链上浏览器/数据平台等外部链接）。\n"
"   - 严禁引用「代币经济学数据」「链上持仓数据」「社交热度数据」「代币解锁数据」「合约地址」"
"等内部数据类别：它们没有 URL、不可核验，系统不计为有效引用（复验 FIX-DETERMINACY-002 §五）。\n"
"   - missing 清单中的缺失数据集禁止出现在 citations 中；没有外部来源支撑的论点必须写成推断，"
"不得硬凑引用编号——「引用数组非空」不等于有据，系统按「引用 URL 非空」判定有效引用。\n"
        "9. 衍生品数据规则：\n"
        "   - 若结构化指标 derivatives.total_oi_usd 存在且 > 0，sentiment 维度必须提及衍生品 OI 数据，\n"
        "     禁止写「缺乏衍生品数据」「衍生品维度缺失」等类似表述。\n"
        "   - 若 derivatives 数据为空，sentiment 维度可说明「衍生品数据暂缺」，但不得编造数字。\n"
        "10. 催化剂数据规则：\n"
        "    - 若结构化指标 catalysts.items 存在且非空，catalyst 维度必须优先引用这些真实新闻事件，\n"
        "      每条都要带上对应的 catalyst_id（从 items 中取），禁止凭空编造催化剂事件。\n"
        "    - catalysts 数组的每项必须包含 catalyst_id（数字）、catalyst（描述）、timing（时间）、\n"
        "      source_code（来源）、event_type（事件类型）、sentiment（情感）。\n"
        "    - 如果 catalysts.items 为空，可以基于 unlock 等其他结构化指标推导催化剂，但不能编造具体新闻事件。\n"
        "    - 若 catalysts.items 中存在 sentiment=bearish 的事件（如黑客、下架、监管、监控标签等），"
        "catalyst 维度与 risks 必须引用，不得只呈现利好而弱化下行风险（审计 F6）。\n"
        "11. 估值数据规则：valuation 维度的价格/市值/FDV 只能引用 market.price_usd / market.market_cap_usd / market.fdv_usd。\n"
        "    - 若 market 为空或对应字段不存在，valuation 必须写「估值数据缺失，无法给出估值判断」，"
        "禁止从资料库正文或其他来源取价格/市值充当估值锚点（审计 F3）。\n"
        "12. 数据时效规则：结构化指标 data_freshness 列出各数据源的 as_of / age_hours / stale。\n"
        "    - 引用某维度数据时，若该源 stale=true（滞后超过 24 小时），必须在该维度结论中显式标注"
        "「该数据滞后约 X 天/小时，结论可能失真」，不得把陈旧数据当作实时数据（审计 F7）。\n"
        "    - 行情/衍生品为实时源；社交、链上持仓等慢变量若滞后，涉及相应维度的判断需降低置信度。\n"
        "13. 竞品对标规则：结构化指标 competitors.items 是「同赛道 + 同市值量级」的对标集"
        "（matched_by=mcap_band_and_type 表示已按市值量级 ±3× 与资产属性匹配；sector_only 表示同量级候选不足，"
        "仅保证同赛道）。\n"
        "    - valuation 维度必须消费 competitors：至少用 1 个同量级竞品的市值/FDV/解锁比例做横向对比。\n"
        "    - 禁止拿不同量级的蓝筹（如 Aave/1inch 给 meme 币）做估值对标。\n"
        "    - 若 competitors.items 为空或缺失，valuation 写「暂无同量级对标标的」，不得编造竞品。\n"
        "14. 基本面规则：结构化指标 fundamentals 是代币基本面唯一事实源（工单 SSOT-001），"
        "含代币经济（total_supply / circulating_supply / max_supply、allocation 分配、"
        "emission_schedule 释放计划、inflation_info 通胀、burn_info 销毁、governance_info 治理、"
        "utility_info 用途、buy_tax_pct / sell_tax_pct 买卖税、lp_locked / contract_renounced）、"
        "github（仓库活跃度）、defillama_tvl（协议 TVL）。\n"
        "    - supply（筹码）维度必须消费 allocation（分配明细），说明筹码结构（如团队/投资人占比、锁仓比例）。\n"
        "    - catalyst 维度应消费 emission_schedule / inflation_info（释放节奏与通胀），"
        "valuation 或 catalyst 应消费可用项（如 TVL 规模与 7 日变化、GitHub 提交/贡献者）。\n"
        "    - 若 fundamentals 缺失某项（如无 defillama_tvl、无 allocation），写「该项未采集」，"
        "禁止用资料库正文里的旧 TVL / 旧分配数字替代。\n"
        "    - 协议收入/费用（fees/revenue）无采集管道，如需引用只能写「收入数据未采集」。\n\n"
        "【四维框架】结论必须按以下四个维度组织，每维都要有数据支撑和引用：\n"
        "1. valuation（估值）：回答「值不值得」——价格、市值、FDV、估值分位、竞品对比\n"
        "2. supply（筹码）：回答「风险在哪（筹码层面）」——持仓集中度、代币分配、解锁抛压、鲸鱼动向\n"
        "3. sentiment（情绪）：回答「现在是不是时机」——社交热度、衍生品资金面、市场情绪\n"
        "   情绪维度必须优先引用 derivatives 数据：\n"
        "   - funding_rate/funding_rate_pct：当前资金费率（正=多头付费给空头，市场偏多；负=空头付费，市场偏空）\n"
        "   - funding_rate_7d_avg/funding_rate_30d_avg：7天/30天平均资金费率（趋势判断）\n"
        "   - total_oi_usd：全市场未平仓合约价值（OI高=市场热度高，杠杆多）\n"
        "   - oi_change_24h_pct：OI 24h变化（OI上升=新资金入场，OI下降=资金离场）\n"
        "   - cvd_24h_usd：24h累计主动买卖净流入（正=主动买入多，看涨；负=主动卖出多，看跌）\n"
        "   - cvd_ratio_24h：CVD占总成交额比例（小数口径，如 -0.395 即 -39.5%；绝对值高=方向性强）。"
        "注意：CVD/OI 为实际资金流向，方向权重高于资金费率符号——"
        "不得仅凭费率为正就判「偏多」，须综合 CVD 与 OI 变化（如正费率 + CVD 强净卖 + OI 下降 = 偏空/派发）。\n"
        "4. catalyst（催化）：回答「风险在哪（外部催化）」——解锁事件、上所、融资、监管、项目动态\n\n"
        "只输出 JSON，不要输出其他内容。JSON 格式：\n"
        '{"stance": "bullish|bearish|neutral", '
        '"conviction": "high|medium|low", '
        '"dimensions": {'
        '"valuation": {"summary": "估值维度一句话结论", "points": [{"point": "论点描述", "citations": [1, 2]}], "data_keys": ["market.price_usd", "market.market_cap_usd"]}, '
        '"supply": {"summary": "筹码维度一句话结论", "points": [{"point": "论点描述", "citations": [3]}], "data_keys": ["onchain.top10_concentration_pct", "unlock.unlock_pct_30d"]}, '
        '"sentiment": {"summary": "情绪维度一句话结论", "points": [{"point": "论点描述", "citations": [4]}], "data_keys": ["social.social_score", "social.sentiment_score"]}, '
        '"catalyst": {"summary": "催化维度一句话结论", "points": [{"point": "论点描述", "timing": "预期时间", "citations": [5]}], "data_keys": ["unlock.next_unlock_date"]}'
        '}, '
        '"thesis": [{"point": "核心论点（一句话）", "citations": [1, 2]}], '
        '"risks": [{"risk": "风险点", "citations": [3]}], '
        '"catalysts": [{"catalyst_id": 123, "catalyst": "催化剂/事件", "timing": "预期时间", "source_code": "binance_news", "event_type": "listing", "sentiment": "bullish"}], '
        '"key_metrics": {"价格": "...", "市值": "...", "FDV": "...", "其他关键指标": "..."}}'
        "\n\n说明：dimensions 是主结构（四维框架），thesis/risks/catalysts 是旧格式兼容字段，两者都要填。"
    )
    user_prompt = (
        f"【资料库】\n\n{context}\n\n"
        f"【结构化指标（所有数字必须从这里取，禁止自行推演）】\n\n{metrics_json_str}\n\n"
        f"请给出该代币的研究结论。"
    )

    try:
        raw = llm.chat(system_prompt, user_prompt, temperature=0.3, max_tokens=8192, response_format={"type": "json_object"})
    except Exception as e:
        return {"ok": False, "error": f"LLM 调用失败: {e}"}

    try:
        est = extract_json_from_llm_response(raw)
    except Exception as e:
        return {"ok": False, "error": f"AI 返回解析失败: {e}"}
    if not isinstance(est, dict):
        # 2026-10-04：LLM 偶发返回顶层数组（list）→ est.get() 直接 AttributeError
        # （10-04 12:00 thesis 重生 asset 3615 即此：'list' object has no attribute 'get'）
        return {"ok": False,
                "error": f"AI 返回格式异常（期望 JSON 对象，实际 {type(est).__name__}）"}

    stance = (est.get("stance") or "neutral").lower()
    if stance not in ("bullish", "bearish", "neutral"):
        stance = "neutral"
    conviction = (est.get("conviction") or "medium").lower()
    if conviction not in ("high", "medium", "low"):
        conviction = "medium"

    thesis = est.get("thesis") or []
    risks = est.get("risks") or []
    catalysts = est.get("catalysts") or []
    key_metrics = est.get("key_metrics") or {}

    # ── 催化剂后处理：校验 catalyst_id 有效性，补全来源信息，确保真实催化剂入库
    if catalysts_list:
        _valid_ids = {c["catalyst_id"] for c in catalysts_list}
        _id_map = {c["catalyst_id"]: c for c in catalysts_list}
        _sanitized_catalysts = []
        _used_ids = set()

        # 1. 处理 LLM 返回的催化剂
        for cat in catalysts:
            if not isinstance(cat, dict):
                continue
            cid = cat.get("catalyst_id")
            if cid is not None and int(cid) in _valid_ids:
                # 有效引用：补全缺失字段（以 DB 为准）
                src = _id_map[int(cid)]
                cat.setdefault("catalyst", src["summary"] or src["title"])
                cat.setdefault("source_code", src["source_code"])
                cat.setdefault("event_type", src["event_type"] or "other")
                cat.setdefault("sentiment", src["sentiment"] or "neutral")
                if not cat.get("timing") and src.get("published_at"):
                    cat["timing"] = src["published_at"][:10]
                cat["catalyst_id"] = int(cid)
                _sanitized_catalysts.append(cat)
                _used_ids.add(int(cid))
            elif cat.get("catalyst"):
                # 无 ID 但有描述：保留（可能是 LLM 从 unlock 等推导的）
                _sanitized_catalysts.append(cat)

        # 2. 补充 DB 中存在但 LLM 未引用的真实催化剂（确保 catalysts_json 有真实 catalyst_id）
        #    最多补 5 条（按时间倒序取最新的），避免数组过长
        _missing = [c for c in catalysts_list if c["catalyst_id"] not in _used_ids]
        for src in _missing[:5]:
            _sanitized_catalysts.append({
                "catalyst_id": src["catalyst_id"],
                "catalyst": src["summary"] or src["title"],
                "timing": src["published_at"][:10] if src.get("published_at") else None,
                "source_code": src["source_code"],
                "event_type": src.get("event_type") or "other",
                "sentiment": src.get("sentiment") or "neutral",
                "_auto_added": True,  # 标记为自动补充，非 LLM 引用
            })

        catalysts = _sanitized_catalysts

    # ── Citation 后处理校验 ──
    # 过滤无效引用（越界/重复/自引），补充 title/url，对无有效引用的论点标记为推断
    def _sanitize_citations(items: list[dict], text_key: str) -> list[dict]:
        cleaned = []
        for item in items:
            cites = []
            seen_idx = set()
            # 审计 §4.2 #6：是否「只有官网首页」这类万能引用
            homepage_only = True
            for c in item.get("citations") or []:
                try:
                    idx = int(c) if isinstance(c, (int, float, str)) else int(c.get("index", 0))
                except (TypeError, ValueError):
                    continue
                if idx < 1 or idx > len(sources) or idx in seen_idx:
                    continue
                s = sources[idx - 1]
                # 过滤项目官网交易页/产品页的自引（循环引用）
                if _is_self_serving_source(s):
                    continue
                if not _is_homepage_source(s):
                    homepage_only = False
                seen_idx.add(idx)
                cites.append({
                    "index": idx,
                    "title": s.get("title") or s.get("url") or "",
                    "url": s.get("url") or "",
                    # 复验 FIX-DETERMINACY-002 §五（P0）：内部数据类别无 URL，仅供展示，
                    # 不计入有效引用（sources 按位置索引，只能标记不能删条目）。
                    # 兼容旧存量行（sources_json 无该标记）：无 URL 即内部数据类别。
                    "internal_dataset": bool(s.get("internal_dataset"))
                    or not str(s.get("url") or "").strip(),
                })
            text = item.get("point") or item.get("risk") or ""
            # 审计 §4.2 #6：禁止「官网首页」作为数值类结论的唯一引用——
            # 首页对「资金费率 0.0206%」这类数值结论零证明力，应退回「推断」。
            if cites and homepage_only and _NUMERIC_POINT_RE.search(str(text)):
                cites = []
            new_item = dict(item)
            new_item["citations"] = cites
            # 审计 §4.2 #5：有据=非推断，无据=推断（与读取侧 _sanitize_thesis_citations 同口径）
            # 复验 FIX-DETERMINACY-002 §五（P0）：口径收紧为「至少一条引用带可核验 URL」，
            # 仅引用内部数据类别（url 全空）视同推断。
            new_item["is_inferred"] = not _has_valid_citation(new_item)
            cleaned.append(new_item)
        return cleaned

    thesis = _sanitize_citations(thesis, "point")
    risks = _sanitize_citations(risks, "risk")

    # 四维框架 citation 校验
    dimensions_raw = est.get("dimensions") or {}
    dimensions_clean = {}
    if isinstance(dimensions_raw, dict):
        for dim_key in ("valuation", "supply", "sentiment", "catalyst"):
            dim = dimensions_raw.get(dim_key)
            if isinstance(dim, dict):
                clean_dim = {
                    "summary": dim.get("summary", ""),
                    "points": _sanitize_citations(dim.get("points") or [], "point"),
                    "data_keys": dim.get("data_keys") or [],
                }
                dimensions_clean[dim_key] = clean_dim

    # thesis_json 存储为 dict（含 dimensions + 旧 thesis 列表），兼容旧格式读取
    thesis_payload = {
        "thesis": thesis,
        "dimensions": dimensions_clean,
        "key_metrics": key_metrics,
    }

    # 审计 §4.2 #5/#11/#14：生成侧即计算证据分级 / 确定性分 / 证伪条件，并作 conviction 强制锁
    _analysis = _compute_determinism(thesis_payload, metrics_structured, missing_items)
    _analysis["falsifiers"] = _build_falsifiers(thesis_payload, metrics_structured)
    # 三档确定性（短/中/长）：随结论一并落 analysis_json，供版本 diff 与前端三档卡
    _analysis["determinism_3tier"] = _compute_determinism_3tier(
        thesis_payload, metrics_structured, missing_items)
    if _analysis["evidence"].get("conviction_locked"):
        _ev = _analysis["evidence"]
        _emit(
            f"推断占比 {(_ev.get('inferred_ratio') or 0) * 100:.0f}%"
            f"（{_ev.get('inferred_points')}/{_ev.get('total_points')} 个论点无引用）> 50%，"
            f"conviction 由 {conviction} 强制锁定为 low（审计 §4.2 #5）"
        )
        conviction = "low"

    with get_db() as conn:
        _ensure_research_tables(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 同一资产 + 同一笔记本只保留最新一条结论，避免重复插入
            cur.execute("""
                INSERT INTO biz.research_thesis
                    (asset_id, stance, conviction, thesis_json, key_metrics_json,
                     risks_json, catalysts_json, sources_json, analysis_json,
                     source_notebook_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (asset_id, source_notebook_id) DO UPDATE SET
                    stance = EXCLUDED.stance,
                    conviction = EXCLUDED.conviction,
                    thesis_json = EXCLUDED.thesis_json,
                    key_metrics_json = EXCLUDED.key_metrics_json,
                    risks_json = EXCLUDED.risks_json,
                    catalysts_json = EXCLUDED.catalysts_json,
                    sources_json = EXCLUDED.sources_json,
                    analysis_json = EXCLUDED.analysis_json,
                    updated_at = NOW()
                RETURNING thesis_id, asset_id, stance, conviction, thesis_json,
                          key_metrics_json, risks_json, catalysts_json,
                          sources_json, analysis_json,
                          source_notebook_id, created_at, updated_at
            """, (
                asset_id, stance, conviction,
                _jd(thesis_payload),
                _jd(key_metrics, default=str),
                _jd(risks),
                _jd(catalysts),
                _jd(sources, default=str),
                _jd(_analysis, default=str),
                notebook_id,
            ))
            row = cur.fetchone()
            # 审计 §4.2 #15：结论版本化留痕（append-only，供 stance/conviction/关键数值 diff）
            if row:
                cur.execute("""
                    INSERT INTO biz.research_thesis_version
                        (thesis_id, asset_id, stance, conviction, key_metrics_json,
                         determinism_score, determinism_tier, inferred_ratio, payload_json)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    row["thesis_id"], asset_id, stance, conviction,
                    _jd(key_metrics, default=str),
                    _analysis["score"], _analysis["tier"],
                    _analysis["evidence"].get("inferred_ratio"),
                    _jd(thesis_payload, default=str),
                ))
                # P4（2026-09-27）：前向跟踪建仓行。按 (asset_id, as_of) 幂等 upsert ——
                # 同资产同日重复生成只更新档位分数与闸门，不回退已填收益（upsert 不触碰 ret_*）。
                # 收益回填由日级任务 backfill_thesis_forward_track 负责，此处只写 T+0 基准。
                _fw = _thesis_forward_payload(_analysis.get("determinism_3tier"))
                cur.execute("""
                    INSERT INTO biz.thesis_forward_track
                        (thesis_id, asset_id, as_of, tier_s_score, tier_m_score,
                         tier_l_evaluable, gate_s_open, gate_m_open, price_at)
                    VALUES (%s, %s, (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date,
                            %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (asset_id, as_of) DO UPDATE SET
                        thesis_id        = EXCLUDED.thesis_id,
                        tier_s_score     = EXCLUDED.tier_s_score,
                        tier_m_score     = EXCLUDED.tier_m_score,
                        tier_l_evaluable = EXCLUDED.tier_l_evaluable,
                        gate_s_open      = EXCLUDED.gate_s_open,
                        gate_m_open      = EXCLUDED.gate_m_open,
                        price_at         = COALESCE(EXCLUDED.price_at,
                                                    biz.thesis_forward_track.price_at)
                """, (
                    row["thesis_id"], asset_id,
                    _fw["tier_s_score"], _fw["tier_m_score"], _fw["tier_l_evaluable"],
                    _fw["gate_s_open"], _fw["gate_m_open"],
                    _fetch_as_of_price(cur, asset_id),
                ))
        conn.commit()

    _emit("研究结论已生成")
    result = _thesis_row_to_dict(row)
    result["structured_metrics"] = metrics_structured
    return {"ok": True, "data": result}


# ── 链上数据监控 ──


def get_onchain_holder_snapshot(asset_id: int) -> dict:
    """获取指定资产的最新持仓快照。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                SELECT hs.*, a.canonical_symbol, a.canonical_name
                FROM biz.onchain_holder_snapshot hs
                INNER JOIN core.asset a ON a.asset_id = hs.asset_id
                WHERE hs.asset_id = %s
                ORDER BY hs.snapshot_date DESC, hs.chain
            """, (asset_id,))
            rows = [dict(r) for r in cur.fetchall()]

            # 按链分组
            by_chain = {}
            for r in rows:
                chain = r["chain"]
                if chain not in by_chain:
                    by_chain[chain] = []
                by_chain[chain].append({
                    "snapshot_date": str(r["snapshot_date"]),
                    "chain": r["chain"],
                    "top10_concentration": float(r["top10_concentration"]) if r["top10_concentration"] else None,
                    "top50_concentration": float(r["top50_concentration"]) if r["top50_concentration"] else None,
                    "top100_concentration": float(r["top100_concentration"]) if r["top100_concentration"] else None,
                    "total_holders": r["total_holders"],
                    "holder_change_7d": r["holder_change_7d"],
                    "holder_change_30d": r["holder_change_30d"],
                    "whale_balance_change_7d_pct": float(r["whale_balance_change_7d_pct"]) if r["whale_balance_change_7d_pct"] else None,
                    "whale_balance_change_30d_pct": float(r["whale_balance_change_30d_pct"]) if r["whale_balance_change_30d_pct"] else None,
                    "exchange_wallet_pct": float(r["exchange_wallet_pct"]) if r["exchange_wallet_pct"] else None,
                    "fetched_at": str(r["fetched_at"]) if r["fetched_at"] else None,
                })
    return {
        "ok": True,
        "asset_id": asset_id,
        "symbol": rows[0]["canonical_symbol"] if rows else "",
        "name": rows[0]["canonical_name"] if rows else "",
        "by_chain": by_chain,
    }


def get_onchain_holder_trend(asset_id: int, days: int = 30) -> dict:
    """链上持仓趋势：返回指定天数内的每日快照时间序列，用于趋势图。

    每条数据点包含：日期、Top10/50/100 集中度、持有者数、鲸鱼余额变化、交易所钱包占比。
    按链分组，每条链独立时间序列。
    """
    days = max(7, min(90, days))
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                SELECT hs.*, a.canonical_symbol, a.canonical_name
                FROM biz.onchain_holder_snapshot hs
                INNER JOIN core.asset a ON a.asset_id = hs.asset_id
                WHERE hs.asset_id = %s
                  AND hs.snapshot_date >= CURRENT_DATE - %s * INTERVAL '1 day'
                ORDER BY hs.chain, hs.snapshot_date ASC
            """, (asset_id, days))
            rows = [dict(r) for r in cur.fetchall()]

            if not rows:
                return {
                    "ok": True,
                    "asset_id": asset_id,
                    "symbol": "",
                    "name": "",
                    "days": days,
                    "data_points": 0,
                    "by_chain": {},
                    "has_enough_data": False,
                }

            # 按链分组
            by_chain = {}
            for r in rows:
                chain = r["chain"]
                if chain not in by_chain:
                    by_chain[chain] = []
                by_chain[chain].append({
                    "date": str(r["snapshot_date"]),
                    "top10_concentration": float(r["top10_concentration"]) if r["top10_concentration"] else None,
                    "top50_concentration": float(r["top50_concentration"]) if r["top50_concentration"] else None,
                    "top100_concentration": float(r["top100_concentration"]) if r["top100_concentration"] else None,
                    "total_holders": r["total_holders"],
                    "whale_balance_change_7d_pct": float(r["whale_balance_change_7d_pct"]) if r["whale_balance_change_7d_pct"] else None,
                    "exchange_wallet_pct": float(r["exchange_wallet_pct"]) if r["exchange_wallet_pct"] else None,
                })

            # 计算每条链的变化趋势（首末对比）
            trend_summary = {}
            for chain, points in by_chain.items():
                if len(points) < 2:
                    trend_summary[chain] = {"points": len(points), "trend": "insufficient"}
                    continue
                first = points[0]
                last = points[-1]
                def _chg(a, b):
                    if a is None or b is None or a == 0:
                        return None
                    return round((b - a) / abs(a) * 100, 2)
                trend_summary[chain] = {
                    "points": len(points),
                    "first_date": first["date"],
                    "last_date": last["date"],
                    "top10_change_pct": _chg(first["top10_concentration"], last["top10_concentration"]),
                    "holders_change_pct": _chg(first["total_holders"], last["total_holders"]),
                    "trend": "available",
                }

            total_points = len(rows)
            has_enough = total_points >= 7  # 至少 7 个数据点才算有意义的趋势

    return {
        "ok": True,
        "asset_id": asset_id,
        "symbol": rows[0]["canonical_symbol"] if rows else "",
        "name": rows[0]["canonical_name"] if rows else "",
        "days": days,
        "data_points": total_points,
        "has_enough_data": has_enough,
        "by_chain": by_chain,
        "trend_summary": trend_summary,
    }


def get_onchain_transfers(
    asset_id: int | None = None,
    is_to_exchange: bool | None = None,
    limit: int = 50,
) -> list[dict]:
    """获取大额转账记录，可按资产和转入交易所过滤。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            conditions = []
            params = []

            if asset_id:
                conditions.append("tl.asset_id = %s")
                params.append(asset_id)
            if is_to_exchange is not None:
                conditions.append("tl.is_to_exchange = %s")
                params.append(is_to_exchange)

            # 排除测试数据
            conditions.append("tl.tx_hash NOT LIKE '0xtest%'")
            # 排除标脏行（TXQUAL-001：金额量纲异常/脏时间戳）
            conditions.append("(tl.is_suspect IS NOT TRUE OR tl.is_suspect IS NULL)")

            where = "WHERE " + " AND ".join(conditions) if conditions else ""

            cur.execute(f"""
                SELECT tl.*, a.canonical_symbol, a.canonical_name
                FROM biz.onchain_transfer_log tl
                LEFT JOIN core.asset a ON a.asset_id = tl.asset_id
                {where}
                ORDER BY tl.block_timestamp DESC
                LIMIT %s
            """, params + [limit])

            return [
                {
                    "log_id": r["log_id"],
                    "asset_id": r["asset_id"],
                    "symbol": r["canonical_symbol"],
                    "name": r["canonical_name"],
                    "chain": r["chain"],
                    "tx_hash": r["tx_hash"],
                    "from_address": r["from_address"],
                    "to_address": r["to_address"],
                    "value": float(r["value"]),
                    "value_usd": float(r["value_usd"]) if r["value_usd"] else None,
                    "from_label": r["from_label"],
                    "to_label": r["to_label"],
                    "from_exchange": r["from_exchange"],
                    "to_exchange": r["to_exchange"],
                    "block_number": r["block_number"],
                    "block_timestamp": str(r["block_timestamp"]) if r["block_timestamp"] else None,
                    "is_to_exchange": r["is_to_exchange"],
                }
                for r in cur.fetchall()
            ]


def get_onchain_alert_summary() -> dict:
    """获取链上告警摘要：最近 24h 转入交易所的大额转账统计。

    自动过滤测试数据（tx_hash 以 0xtest 开头），并返回采集状态。
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 先判断链上采集是否已启用（有真实数据才算启用）
            cur.execute("""
                SELECT COUNT(*) AS real_count
                FROM biz.onchain_transfer_log
                WHERE tx_hash NOT LIKE '0xtest%'
                  AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
            """)
            real_count = cur.fetchone()["real_count"] or 0
            is_enabled = real_count > 0

            # 24h 转入交易所汇总（排除测试数据）
            cur.execute("""
                SELECT a.canonical_symbol, tl.chain,
                       COUNT(*) AS tx_count,
                       SUM(tl.value_usd) AS total_value_usd,
                       MAX(tl.value_usd) AS max_value_usd,
                       MAX(tl.block_timestamp) AS latest_at
                FROM biz.onchain_transfer_log tl
                LEFT JOIN core.asset a ON a.asset_id = tl.asset_id
                WHERE tl.is_to_exchange = TRUE
                  AND (tl.is_suspect IS NOT TRUE OR tl.is_suspect IS NULL)
                  AND tl.block_timestamp >= NOW() - INTERVAL '24 hours'
                  AND tl.tx_hash NOT LIKE '0xtest%'
                GROUP BY a.canonical_symbol, tl.chain
                ORDER BY total_value_usd DESC NULLS LAST
                LIMIT 20
            """)
            alerts_24h = [
                {
                    "symbol": r["canonical_symbol"] or "?",
                    "chain": r["chain"],
                    "tx_count": r["tx_count"],
                    "total_value_usd": float(r["total_value_usd"]) if r["total_value_usd"] else 0,
                    "max_value_usd": float(r["max_value_usd"]) if r["max_value_usd"] else 0,
                    "latest_at": str(r["latest_at"]) if r["latest_at"] else None,
                }
                for r in cur.fetchall()
            ]

            # 总览（排除测试数据）
            cur.execute("""
                SELECT
                    COUNT(*) AS total_transfers,
                    COUNT(*) FILTER (WHERE is_to_exchange) AS to_exchange_count,
                    COALESCE(SUM(value_usd), 0) AS total_value_usd
                FROM biz.onchain_transfer_log
                WHERE tx_hash NOT LIKE '0xtest%'
                  AND (is_suspect IS NOT TRUE OR is_suspect IS NULL)
            """)
            totals = dict(cur.fetchone()) if cur.rowcount else {}

    return {
        "ok": True,
        "is_enabled": is_enabled,
        "notice": "" if is_enabled else "链上大额转账采集尚未启用，当前无真实数据",
        "alerts_24h": alerts_24h,
        "totals": {
            "total_transfers": totals.get("total_transfers", 0),
            "to_exchange_count": totals.get("to_exchange_count", 0),
            "total_value_usd": float(totals.get("total_value_usd", 0)),
        },
    }


def _extract_chain_error(stdout: str, stderr: str, returncode: int) -> str:
    """从 subprocess 输出提取关键错误信息（脚本错误用 print 输出到 stdout）。"""
    lines = [l.strip() for l in (stderr or "").split("\n") + (stdout or "").split("\n") if l.strip()]
    warn_lines = [l for l in lines if "[WARN]" in l or "[ERROR]" in l or "ERROR" in l]
    if warn_lines:
        return warn_lines[-1]
    if returncode != 0:
        return lines[-1] if lines else f"退出码 {returncode}"
    return ""  # 退出码 0 且无错误行：视为无数据，由调用方提示


def _run_with_log(cmd: list, cwd: str, timeout: int, log=None) -> tuple[str, int]:
    """运行子进程，实时把 stdout/stderr 逐行传给 log，返回 (合并输出, 退出码)。

    退出码为 -1 表示超时（已被 kill），供调用方判断。
    """
    import subprocess
    import threading

    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, env=env,
    )
    out_lines: list[str] = []

    def _reader() -> None:
        assert proc.stdout
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line:
                if log:
                    try:
                        log(line)
                    except Exception:
                        pass
                out_lines.append(line)

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        t.join(timeout=5)
        return "\n".join(out_lines), -1
    t.join(timeout=5)
    return "\n".join(out_lines), proc.returncode


def _extract_json_output(output: str) -> dict | None:
    """从子进程合并输出中提取脚本最后的 JSON 结果。

    脚本约定：最终结果用 print(json.dumps(...)) 单行输出到 stdout，
    进度日志走 stderr（被 _run_with_log 合并进同一输出）。因此从后往前找
    第一个能解析且含 status 键的 JSON 行。
    """
    for line in reversed(output.strip().split("\n")):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "status" in obj:
            return obj
    return None


def _ensure_onchain_snapshot_table(conn) -> None:
    """确保 biz.onchain_holder_snapshot 存在（新环境自动建表，与 DDL 迁移保持一致）。"""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.onchain_holder_snapshot (
                snapshot_id      SERIAL PRIMARY KEY,
                asset_id         INTEGER NOT NULL,
                chain            TEXT NOT NULL,
                contract_address TEXT NOT NULL,
                snapshot_date    DATE NOT NULL,
                top10_concentration  NUMERIC(5,2),
                top50_concentration  NUMERIC(5,2),
                top100_concentration NUMERIC(5,2),
                total_holders        INTEGER,
                holder_change_7d     INTEGER,
                holder_change_30d    INTEGER,
                whale_balance_change_7d_pct  NUMERIC(6,2),
                whale_balance_change_30d_pct NUMERIC(6,2),
                exchange_wallet_pct   NUMERIC(5,2),
                vc_wallet_pct         NUMERIC(5,2),
                smart_money_pct       NUMERIC(5,2),
                retail_pct            NUMERIC(5,2),
                contract_pct          NUMERIC(5,2),
                fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT fk_holder_snapshot_asset
                    FOREIGN KEY (asset_id) REFERENCES core.asset(asset_id)
                    ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_holder_snapshot_asset_date
            ON biz.onchain_holder_snapshot (asset_id, snapshot_date DESC)
        """)


def _save_onchain_holder_snapshot(asset_id: int, chain: str, contract_address: str, data: dict) -> None:
    """把「拉取链上数据」爬到的持仓分布写入投研页判定所用的 onchain_holder_snapshot 表。

    同日同链重复拉取时先删旧快照再写新快照，避免重复累积。
    日期按北京时间（Asia/Shanghai）计算，与调度时区对齐，避免 UTC 数据库下凌晨跑批日期错位。
    """
    with get_db() as conn:
        _ensure_onchain_snapshot_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM biz.onchain_holder_snapshot
                WHERE asset_id = %s AND chain = %s
                  AND snapshot_date = (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date
                """,
                (asset_id, chain),
            )
            cur.execute(
                """
                INSERT INTO biz.onchain_holder_snapshot
                    (asset_id, chain, contract_address, snapshot_date,
                     top10_concentration, top50_concentration, top100_concentration,
                     total_holders, fetched_at)
                VALUES (%s, %s, %s,
                        (CURRENT_DATE AT TIME ZONE 'Asia/Shanghai')::date,
                        %s, %s, %s, %s, NOW())
                """,
                (
                    asset_id, chain, contract_address,
                    data.get("top_10_pct"), data.get("top_50_pct"), data.get("top_100_pct"),
                    data.get("total_holders"),
                ),
            )


def query_onchain_data(asset_id: int, force: bool = False, log=None) -> dict:
    """按需查询链上持仓分布（BSC/ETH 优先 Binplorer API，其余链从区块浏览器 HTML 爬取）。

    支持多链：依次爬取资产在各链上的合约数据。
    大额转账暂不支持（需 API），仅返回持仓分布。
    """
    import time

    def _emit(msg: str) -> None:
        if log:
            log(msg)

    t0 = time.time()
    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_chain_holder_scrape.py")

    # 1. 获取资产的所有链的合约地址
    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    settings = get_settings(require_database=True)

    result = {
        "status": "ok",
        "asset_id": asset_id,
        "from_cache": False,
        "chains": {},
        "transfers": [],
    }

    chains_info = []
    with get_connection(settings.database_url) as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """SELECT a.canonical_symbol, a.canonical_name,
                          m.chain, m.contract_address
                   FROM core.asset a
                   INNER JOIN core.asset_contract m ON m.asset_id = a.asset_id
                   WHERE a.asset_id = %s AND a.status = 'active'
                   ORDER BY CASE m.chain WHEN 'bsc' THEN 0 WHEN 'eth' THEN 1 ELSE 2 END""",
                (asset_id,),
            )
            chains_info = [dict(r) for r in cur.fetchall()]

    if not chains_info:
        return {"ok": False, "error": "资产无合约地址，无法查询链上数据"}

    result["symbol"] = chains_info[0]["canonical_symbol"]
    result["name"] = chains_info[0]["canonical_name"]
    _emit(f"开始查询链上数据: {result['name']} ({result['symbol']})，共 {len(chains_info)} 条链")

    # 2. 逐链爬取
    holder_fetched = False
    for info in chains_info:
        chain = info["chain"]
        contract = info["contract_address"]
        _emit(f"→ 爬取 {chain} 链持仓: {contract}")
        cmd = [
            sys.executable, "-u", script,
            "--contract", contract,
            "--chain", chain,
        ]
        if force:
            cmd.append("--force")

        try:
            stdout, returncode = _run_with_log(cmd, str(scripts_bin), 120, log=log)
        except Exception as e:
            result["_errors"] = result.get("_errors", [])
            result["_errors"].append(f"{chain}: {e}")
            continue

        if returncode == -1:
            result["_errors"] = result.get("_errors", [])
            result["_errors"].append(f"{chain}: 爬取超时（120秒）")
            continue

        stdout = stdout.strip()
        if returncode != 0 or not stdout:
            err = _extract_chain_error(stdout, "", returncode)
            result["_errors"] = result.get("_errors", [])
            result["_errors"].append(f"{chain}: {err or '无输出'}")
            continue

        # 提取最后一行 JSON 输出
        for line in reversed(stdout.split("\n")):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    if data.get("status") == "ok" and data.get("total_holders", 0) > 0:
                        result["chains"][chain] = {
                            "top10_concentration": data.get("top_10_pct"),
                            "top50_concentration": data.get("top_50_pct"),
                            "top100_concentration": data.get("top_100_pct"),
                            "total_holders": data.get("total_holders", 0),
                            "top_holders": [
                                {
                                    "address": h.get("address", ""),
                                    "share_pct": h.get("pct"),
                                    "label": h.get("label", ""),
                                    "rank": h.get("rank"),
                                }
                                for h in data.get("top_holders", [])
                            ],
                            "tier_distribution": data.get("tier_distribution", []),
                        }
                        holder_fetched = True
                        try:
                            _save_onchain_holder_snapshot(asset_id, chain, contract, data)
                        except Exception as e:
                            _emit(f"写入链上持仓快照失败({chain}): {e}")
                    else:
                        err = _extract_chain_error(stdout, "", 0)
                        result["_errors"] = result.get("_errors", [])
                        result["_errors"].append(f"{chain}: {err or '无持币数据'}")
                except json.JSONDecodeError:
                    pass
                break

    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    if not holder_fetched:
        detail = ""
        if result.get("_errors"):
            detail = " | ".join(result["_errors"])
        result["_note"] = "持仓数据爬取失败（可能合约无持币记录或区块浏览器访问受限）"
        if detail:
            result["_note"] += f"【{detail}】"
        result.pop("_errors", None)
    else:
        _emit(f"链上数据查询完成，耗时 {result['elapsed_ms']}ms")

    return {"ok": True, "data": result}


def _get_scripts_bin() -> Path:
    """获取 scripts/bin 目录路径（兼容 Docker 和本地）。"""
    if os.path.exists("/app/scripts/bin"):
        return Path("/app/scripts/bin")
    return Path(__file__).resolve().parents[2] / "05_代码与脚本" / "scripts" / "bin"


def _get_supply_adjudication(asset_id: int) -> dict | None:
    """流通比例的事实源裁决（审计 P0-3，一键投研页）。

    同一页面曾同时出现三个流通比例（tokenomics 71.2% / market-history 68.4% /
    tokenomist 自报 released_pct·float_pct 100%），且都**不带快照时间** —— 用户无法
    判断该信哪个。此处给出**唯一口径**：CMC 权威快照的 circulating 作分子，分母优先取
    「tokenomist max_supply」（当它明显大于流通量时才是正确的总供应量口径；CMC 会把
    max_supply 静默下调到等于流通量，见 P0-1），并附快照时间。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT q.circulating_supply, q.max_supply, q.total_supply, q.quote_time
                    FROM biz.coin_basic cb
                    JOIN src_cmc.cmc_asset_quote_snapshot q ON q.cmc_id = cb.cmc_id
                    WHERE cb.asset_id = %s
                    ORDER BY q.quote_time DESC LIMIT 1
                """, (asset_id,))
                row = cur.fetchone()
                tok_max = None
                try:
                    cur.execute("""
                        SELECT max_supply FROM biz.asset_tokenomics
                        WHERE asset_id = %s ORDER BY updated_at DESC NULLS LAST LIMIT 1
                    """, (asset_id,))
                    trow = cur.fetchone()
                    tok_max = _to_float(trow.get("max_supply")) if trow else None
                except Exception:
                    tok_max = None
    except Exception:
        return None
    if not row:
        return None
    cs = _to_float(row.get("circulating_supply"))
    cmc_max = _to_float(row.get("max_supply")) or _to_float(row.get("total_supply"))
    denom, denom_src = None, None
    if tok_max and cs and tok_max > cs * 1.02:
        denom, denom_src = tok_max, "tokenomics.max_supply"
    elif cmc_max:
        denom, denom_src = cmc_max, "cmc.max_supply"
    if not (cs and denom):
        return None
    return {
        "circulating_supply": cs,
        "supply_basis": denom,
        "supply_basis_source": denom_src,
        "circulating_pct": round(cs / denom * 100.0, 2),
        "snapshot_time": str(row["quote_time"]) if row.get("quote_time") else None,
        "rejected_sources": [],
    }


def _fmt_usd_short(v) -> str | None:
    """服务端侧美元简写（口径与前端 fmtUsdBig 一致）。"""
    n = _to_float(v)
    if n is None:
        return None
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"${n / div:.2f}{unit}"
    return f"${n:,.2f}"


def _get_next_unlock_recomputed(asset_id: int) -> dict | None:
    """取 biz.asset_unlock_event 中最近一次未来解锁（sync 脚本重算后的金额/价值）。

    审计 P0-2：tokenomist 页面的 Value 列不能直接采信 —— PONS 2027-01-05 的 12% 解锁
    页面写 $123.46K，按「解锁比例 × 总供应量 × 现价」应为 7,400 万量级（低估约 600 倍）。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT unlock_date, unlock_amount, unlock_ratio_total, unlock_value_usd
                    FROM biz.v_unlock_event_canonical
                    WHERE asset_id = %s AND unlock_date >= CURRENT_DATE
                    ORDER BY unlock_date ASC LIMIT 1
                """, (asset_id,))
                r = cur.fetchone()
    except Exception:
        return None
    if not r or r.get("unlock_value_usd") is None:
        return None
    return {
        "date": str(r["unlock_date"]) if r.get("unlock_date") else None,
        "amount": _to_float(r.get("unlock_amount")),
        "pct": _to_float(r.get("unlock_ratio_total")),
        "value_usd": _to_float(r.get("unlock_value_usd")),
    }


def get_asset_unlocks(asset_id: int) -> dict | None:
    """读取已缓存的解锁数据（只读，不触发爬取）。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """SELECT overview_json, unlock_events_json, revenue_json, valuation_json,
                          source_name, slug,
                          methodology_json, input_snapshot_json, updated_at
                   FROM biz.asset_token_unlocks WHERE asset_id = %s""",
                (asset_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    overview = row.get("overview_json") or {}
    events = row.get("unlock_events_json") or []
    revenue = row.get("revenue_json") or {}
    valuation = row.get("valuation_json") or {}
    methodology = row.get("methodology_json") or {}
    input_snapshot = row.get("input_snapshot_json") or {}
    note = ""
    if isinstance(overview, dict):
        note = overview.pop("_note", "") or ""
    # 审计 P0-3：裁决出唯一流通比例，并把与它冲突的源站自报值列入 rejected_sources
    adjudication = _get_supply_adjudication(asset_id)
    if adjudication and isinstance(overview, dict):
        rejected = []
        for key, label in (("released_pct", "释放进度"), ("float_pct", "流通率")):
            v = overview.get(key)
            try:
                vf = float(v)
            except (TypeError, ValueError):
                continue
            if abs(vf - adjudication["circulating_pct"]) > 5:
                rejected.append(f"tokenomist {label} {vf}%")
        adjudication["rejected_sources"] = rejected
    # 审计 P0-2：下次解锁以重算值覆盖源站自报值（源站 Value 列实测低估数百倍），
    # 并留下口径说明，避免用户以为这是 tokenomist 的原始数字。
    next_unlock = _get_next_unlock_recomputed(asset_id)
    if next_unlock and isinstance(overview, dict):
        _vstr = _fmt_usd_short(next_unlock["value_usd"])
        if _vstr:
            overview["next_unlock_value_str"] = _vstr
        if next_unlock.get("pct") is not None:
            overview["next_unlock_pct"] = next_unlock["pct"]
        if next_unlock.get("date"):
            overview["next_unlock_date"] = next_unlock["date"]
        overview["next_unlock_value_basis"] = "重算口径：解锁比例 × 总供应量 × 现价"
    return {
        "source_name": row.get("source_name", "缓存"),
        "slug": row.get("slug"),
        "overview": overview,
        "unlock_events": events,
        "revenue": revenue,
        "valuation": valuation,
        "note": note,
        "methodology": methodology,
        "input_snapshot": input_snapshot,
        "supply_adjudication": adjudication,
        "updated_at": str(row.get("updated_at", "")),
        "pressure": compute_unlock_pressure(asset_id),
    }


# ── 解锁 × 持仓 抛压评分 ─────────────────────────────────────

_UNLOCK_PRESSURE_TTL_SECONDS = 6 * 3600  # 压力评分缓存 6 小时

_ENSURE_UNLOCK_PRESSURE_SQL = """
CREATE TABLE IF NOT EXISTS biz.asset_unlock_pressure (
    asset_id            INTEGER PRIMARY KEY REFERENCES core.asset(asset_id),
    unlock_pct_7d       NUMERIC(6,2),   -- 未来 7 天解锁占 MCAP 百分比
    unlock_pct_30d      NUMERIC(6,2),   -- 未来 30 天解锁占 MCAP 百分比
    next_unlock_date    DATE,           -- 最近一次解锁日期
    top10_concentration NUMERIC(5,2),   -- Top10 持仓集中度（快照）
    turnover_24h        NUMERIC(8,4),   -- 24h 换手率（volume/mcap）
    pressure_score      NUMERIC(5,2),   -- 抛压评分 0-100
    risk_level          TEXT,           -- low / medium / high
    detail_json         JSONB,          -- 各分量明细
    calculated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def _pressure_float(v):
    """Decimal / None / 字符串 → float 或 None。"""
    from decimal import Decimal
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ── 抛压分档阈值（A3，2026-09-27）：外置 market_rules.yaml + 滞回带 ──
# 项目约定（market_rules.yaml 头部 P2-4）「所有评分/背离阈值全外置于此文件」，
# 而 60/30 此前硬编码在 _compute_pressure_score 内、展示侧 fallback 另有一套 70/40
# （且分尺度不可比）→ 同一字段两套口径。本组函数统一为单一口径。
_PRESSURE_BAND_DEFAULTS = {"high_threshold": 60.0, "medium_threshold": 30.0}
_PRESSURE_LEVELS = ("low", "medium", "high")


def _load_unlock_pressure_rules() -> dict:
    """从 market_rules.yaml 加载 [unlock_pressure] 段（缺失/解析失败回退内建默认值）。

    回退值 = 外置前的硬编码值（high 60 / medium 30）+ band 0（= 无滞回 = 改造前行为）：
    yaml 不可用时分档结果与改造前**逐分一致**，不因配置缺失而改变档位。
    """
    rules = dict(_PRESSURE_BAND_DEFAULTS)
    rules["hysteresis_band"] = 0.0
    try:
        import yaml
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "market_rules.yaml")
        if not os.path.exists(path):
            return rules
        data = (yaml.safe_load(open(path, encoding="utf-8")) or {}).get("unlock_pressure") or {}
        for k in ("high_threshold", "medium_threshold", "hysteresis_band"):
            if data.get(k) is not None:
                rules[k] = float(data[k])
    except Exception:
        pass
    return rules


_PRESSURE_RULES = _load_unlock_pressure_rules()


def _band_risk_level(score, previous: str | None = None) -> str:
    """抛压分 → risk_level：阈值外置 market_rules.yaml + 滞回带。

    previous 传库中已存的档位即启用滞回（抑制临界抖动）：
      · 向上跨档需 score >= 目标档下界 + band；
      · 向下跨档需 score <= 当前档下界 - band；
      · 带内维持原档。
    previous 为空/非法或 band<=0 → 退化为裸阈值判档（= 改造前行为）。
    """
    high = _PRESSURE_RULES["high_threshold"]
    med = _PRESSURE_RULES["medium_threshold"]
    band = _PRESSURE_RULES["hysteresis_band"]
    thresholds = (med, high)  # [0] = low|medium 界，[1] = medium|high 界
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "low"
    idx = 2 if s >= high else (1 if s >= med else 0)
    if previous not in _PRESSURE_LEVELS or band <= 0:
        return _PRESSURE_LEVELS[idx]
    prev_idx = _PRESSURE_LEVELS.index(previous)
    if idx == prev_idx:
        return _PRESSURE_LEVELS[prev_idx]
    if idx > prev_idx:  # 向上跨档：需越过目标档下界 + 带宽
        need = thresholds[idx - 1] + band
        return _PRESSURE_LEVELS[idx] if s >= need else _PRESSURE_LEVELS[prev_idx]
    need = thresholds[prev_idx - 1] - band  # 向下跨档：需跌破当前档下界 - 带宽
    return _PRESSURE_LEVELS[idx] if s <= need else _PRESSURE_LEVELS[prev_idx]


def _parse_unlock_event_date(date_str: str):
    """解析解锁事件日期（如 'Feb 15, 2026' / '25 Dec 2026'），失败返回 None。"""
    if not date_str:
        return None
    s = str(date_str).replace("Next", "").replace("TGE", "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d",
                "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def _downside_score(value, cap: float, weight: float) -> float:
    """把「越负越危险」的指标映射为 0..cap 的抛压分（正值/None 记 0）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v >= 0:
        return 0.0
    return min(cap, abs(v) * weight)


def _unlock_value_score(unlock_pct_30d, turnover_24h) -> float:
    """解锁价值 ÷ 日均成交额 映射为 0..20 分（审计 §4.2 #8）。

    解锁价值 ≈ unlock_pct_30d% × 市值，日均成交额 ≈ turnover × 市值，
    故比值 = (unlock_pct_30d/100) / turnover，无需绝对金额。
    """
    try:
        pct = float(unlock_pct_30d or 0.0)
        to = float(turnover_24h or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if pct <= 0 or to <= 0:
        return 0.0
    return min(20.0, ((pct / 100.0) / to) * 40.0)


def _compute_pressure_score(unlock_pct_30d, top10_concentration, turnover_24h,
                            drawdown_from_ath=None, cvd_ratio=None,
                            oi_change_24h=None, unlock_value_usd=None,
                            volume_24h_usd=None, previous_risk=None):
    """抛压评分 0-100（越高越危险）。

    审计 §4.2 #8（2026-09-26）重构：抛压不能只看解锁，扩到「解锁 × 筹码集中 × 价格回撤 ×
    资金流向（CVD/OI）× 解锁价值÷成交额」。各分量：
      - unlock_score：未来 30 天解锁占比 × 6，60 分封顶；
      - concentration_score：Top10 集中度映射 0-25 分（越集中抛压越集中）；
      - liquidity_discount：换手率越高承接力越强，**只抵扣解锁分量**（最多 15 分），
        不得抹掉价格回撤/资金流向这类已实现抛压；
      - drawdown_score：ATH 回撤越深越危险，0-30 分；
      - cvd_score：CVD 净卖出为负，0-15 分；
      - oi_score：OI 24h 下降（去杠杆/资金离场），0-10 分；
      - unlock_value_score：解锁价值 ÷ 日均成交额，0-20 分。

    分档（A3，2026-09-27）：阈值外置 market_rules.yaml [unlock_pressure]，并经
    _band_risk_level 加滞回带；previous_risk 传库中上一档即启用滞回，抑制临界抖动。
    """
    unlock_score = min(60.0, (unlock_pct_30d or 0.0) * 6.0)
    _t10 = min(100.0, max(0.0, top10_concentration or 0.0))  # 越界脏值防御（2026-09-23）
    concentration_score = (_t10 / 100.0) * 25.0
    liquidity_discount = min(15.0, (turnover_24h or 0.0) * 150.0)
    drawdown_score = _downside_score(drawdown_from_ath, 30.0, 0.9)
    cvd_score = _downside_score(cvd_ratio, 15.0, 20.0)
    oi_score = _downside_score(oi_change_24h, 10.0, 0.3)
    if unlock_value_usd is not None and volume_24h_usd:
        try:
            unlock_value_score = min(20.0, (float(unlock_value_usd) / float(volume_24h_usd)) * 40.0)
        except (TypeError, ValueError, ZeroDivisionError):
            unlock_value_score = 0.0
    else:
        unlock_value_score = _unlock_value_score(unlock_pct_30d, turnover_24h)
    score = max(0.0, unlock_score - liquidity_discount) + concentration_score \
        + drawdown_score + cvd_score + oi_score + unlock_value_score
    score = max(0.0, min(100.0, score))
    risk = _band_risk_level(score, previous_risk)
    return round(score, 2), risk


# ── 抛压分量缺失标记（A3 相邻缺陷，2026-09-27）──
# 根因：「无数据」与「值=0」不可区分。concentration_score 取 (top10 or 0)/100*25、
# _downside_score 对 None 返回 0 ⇒ top10 快照缺失时集中度分量记 0 分，被读成
# 「无集中度风险」。实证（PONS 11114）：top10=NULL ⇒ concentration_score=0，该资产当时
# score=26.96/low；若集中度为 80%（=20 分）总分即 46.96 → medium，档位被系统性低估。
# 与项目既有惯例（unlock.data_available、短期闸门「量化输入未齐 N/M」）同源：
# **分数口径不变**（不改 _compute_pressure_score 的返回与判档），另标注缺失项，
# 供展示/结论侧区分「已查明为 0」与「未采集」。让缺失项参与 risk_level 判定属口径变更，
# 需产品拍板，本轮不做（见 AGENTS.md 留档）。
_PRESSURE_COMPONENT_TOTAL = 6  # unlock / concentration / drawdown / cvd / oi / unlock_value


def _pressure_missing_inputs(top10_concentration, turnover_24h,
                             drawdown_from_ath=None, cvd_ratio=None,
                             oi_change_24h=None) -> list:
    """返回「按 0 计分」的缺失分量 key（None ⇒ 未采集，不等于值为 0）。"""
    missing = []
    if top10_concentration is None:
        missing.append("concentration")
    if turnover_24h is None:
        missing.append("turnover")
    if drawdown_from_ath is None:
        missing.append("drawdown")
    if cvd_ratio is None:
        missing.append("cvd")
    if oi_change_24h is None:
        missing.append("oi")
    return missing


def compute_unlock_pressure(asset_id: int, force: bool = False) -> dict | None:
    """计算「未来解锁 × 持仓集中度 × 流动性」交叉抛压评分。

    数据来源：biz.asset_token_unlocks（未来 7/30 天解锁占比）+ biz.onchain_holder_snapshot
    （Top10 集中度，取最新快照）+ CoinGecko（市值/24h 交易量算换手率）。结果缓存到
    biz.asset_unlock_pressure，6 小时内命中缓存秒级返回。
    """
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    # 0. 读缓存行（未过期且非 force 则直接返回；否则该行 risk_level 用作滞回基准）
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(_ENSURE_UNLOCK_PRESSURE_SQL)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """SELECT unlock_pct_7d, unlock_pct_30d, next_unlock_date,
                          top10_concentration, turnover_24h, pressure_score,
                          risk_level, detail_json, calculated_at
                   FROM biz.asset_unlock_pressure WHERE asset_id = %s""",
                (asset_id,),
            )
            row = cur.fetchone()
    if row and not force:
        age = (datetime.now(timezone.utc) - row["calculated_at"]).total_seconds()
        if age < _UNLOCK_PRESSURE_TTL_SECONDS:
            _cdetail = row["detail_json"] or {}
            # 缺失标记随 detail 一起缓存；旧行（本轮之前写入）无该键 ⇒ 视为齐备，
            # 6h TTL 后自然重算补齐，不做回填。
            _cmiss = _cdetail.get("missing_inputs") or []
            return {
                "unlock_pct_7d": _pressure_float(row["unlock_pct_7d"]),
                "unlock_pct_30d": _pressure_float(row["unlock_pct_30d"]),
                "next_unlock_date": str(row["next_unlock_date"]) if row["next_unlock_date"] else None,
                "top10_concentration": _pressure_float(row["top10_concentration"]),
                "turnover_24h": _pressure_float(row["turnover_24h"]),
                "pressure_score": _pressure_float(row["pressure_score"]),
                "risk_level": row["risk_level"],
                "detail": _cdetail,
                "missing_inputs": _cmiss,
                "components_available": _cdetail.get(
                    "components_available", _PRESSURE_COMPONENT_TOTAL - len(_cmiss)),
                "components_total": _cdetail.get("components_total", _PRESSURE_COMPONENT_TOTAL),
                "is_partial": bool(_cmiss),
                "cached": True,
            }
    # 滞回基准 = 上一档（过期行也用：它就是当前对外展示的档位，抑制抖动必须对齐它）
    previous_risk = row["risk_level"] if row else None

    # 1. 读解锁事件 + 持仓集中度
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT unlock_events_json FROM biz.asset_token_unlocks WHERE asset_id = %s",
                (asset_id,),
            )
            urow = cur.fetchone()
            cur.execute(
                "SELECT top10_concentration AS top_10_pct FROM biz.onchain_holder_snapshot "
                "WHERE asset_id = %s ORDER BY snapshot_date DESC LIMIT 1",
                (asset_id,),
            )
            hrow = cur.fetchone()

    if not urow:
        return None

    events = urow.get("unlock_events_json") or []
    today = datetime.now(timezone.utc).date()
    unlock_pct_7d = 0.0
    unlock_pct_30d = 0.0
    next_unlock_date = None
    for e in events:
        if not e.get("is_upcoming"):
            continue
        d = _parse_unlock_event_date(e.get("date"))
        if d is None or d < today:
            continue
        pct = _pressure_float(e.get("pct")) or 0.0
        delta_days = (d - today).days
        if delta_days <= 7:
            unlock_pct_7d += pct
        if delta_days <= 30:
            unlock_pct_30d += pct
        if next_unlock_date is None or d < next_unlock_date:
            next_unlock_date = d

    top10_concentration = _pressure_float(hrow.get("top_10_pct")) if hrow else None
    # P1-B 延展（2026-09-23）：集中度越界脏数据会把抛压分直接推满（933/100*25 → 截断 100），
    # 读取侧统一夹取 [0,100]（物理清理已另行执行，此处为跨路径防御）。
    if top10_concentration is not None:
        top10_concentration = min(100.0, max(0.0, top10_concentration))

    # 2. 价格 / 市值 / 24h 交易量 → 换手率
    price_info = _fetch_cg_price(asset_id, settings)
    market_cap_f = _pressure_float(price_info.get("market_cap_usd"))
    volume_f = _pressure_float(price_info.get("volume_24h_usd"))
    turnover_24h = None
    if market_cap_f and volume_f and market_cap_f > 0:
        turnover_24h = round(volume_f / market_cap_f, 4)

    # 2.5 ATH/ATL 回撤上下文（biz.asset_perf_daily，CMC price-performance 汇总）
    drawdown_from_ath = None
    ath_price = None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT ath_price, drawdown_from_ath
                   FROM biz.asset_perf_daily
                   WHERE asset_id = %s AND source_code = 'cmc'
                   ORDER BY perf_date DESC LIMIT 1""",
                (asset_id,),
            )
            prow = cur.fetchone()
    if prow:
        ath_price = _pressure_float(prow[0])
        drawdown_from_ath = _pressure_float(prow[1])

    # 2.6 资金流向（CVD / OI 变化）——审计 §4.2 #8：抛压不能只看解锁。
    #     直接读 biz.asset_derivatives 快照（不调 get_asset_derivatives，避免批量重算时反复 DDL）。
    cvd_ratio = None
    oi_change_24h = None
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    "SELECT cvd_ratio_24h, cvd_24h_usd, oi_change_24h_pct "
                    "FROM biz.asset_derivatives WHERE asset_id = %s",
                    (asset_id,),
                )
                drow = cur.fetchone()
        if drow:
            # 优先用 CVD 比率（无量纲，-0.12 即 -12%）；无比率时退回绝对净额
            cvd_ratio = _pressure_float(drow["cvd_ratio_24h"])
            if cvd_ratio is None:
                cvd_ratio = _pressure_float(drow["cvd_24h_usd"])
            oi_change_24h = _pressure_float(drow["oi_change_24h_pct"])
    except Exception:
        pass

    score, risk = _compute_pressure_score(
        unlock_pct_30d, top10_concentration, turnover_24h,
        drawdown_from_ath=drawdown_from_ath,
        cvd_ratio=cvd_ratio,
        oi_change_24h=oi_change_24h,
        unlock_value_usd=None,  # 由 unlock_pct_30d × 市值/成交额比推出，见下方 detail
        previous_risk=previous_risk,
    )

    # 缺失分量标记（本轮新增）：None 输入在算分时按 0 计，此处显式登记，
    # 使「已查明为 0」与「未采集」在 detail / 顶层返回值中可区分（分数口径不变）。
    missing_inputs = _pressure_missing_inputs(
        top10_concentration, turnover_24h, drawdown_from_ath, cvd_ratio, oi_change_24h)
    components_available = _PRESSURE_COMPONENT_TOTAL - len(missing_inputs)

    detail = {
        "unlock_score": round(min(60.0, unlock_pct_30d * 6.0), 2),
        "concentration_score": round(((top10_concentration or 0.0) / 100.0) * 25.0, 2),
        "liquidity_discount": round(min(15.0, (turnover_24h or 0.0) * 150.0), 2),
        "drawdown_score": round(_downside_score(drawdown_from_ath, 30.0, 0.9), 2),
        "cvd_score": round(_downside_score(cvd_ratio, 15.0, 20.0), 2),
        "oi_score": round(_downside_score(oi_change_24h, 10.0, 0.3), 2),
        "unlock_value_score": round(_unlock_value_score(unlock_pct_30d, turnover_24h), 2),
        "price_usd": price_info.get("price_usd"),
        "market_cap_usd": price_info.get("market_cap_usd"),
        "volume_24h_usd": price_info.get("volume_24h_usd"),
        "ath_price": ath_price,
        "drawdown_from_ath": drawdown_from_ath,
        "cvd_ratio_24h": cvd_ratio,
        "oi_change_24h_pct": oi_change_24h,
        "upcoming_events_count": sum(1 for e in events if e.get("is_upcoming")),
        "missing_inputs": missing_inputs,
        "components_available": components_available,
        "components_total": _PRESSURE_COMPONENT_TOTAL,
        "is_partial": bool(missing_inputs),
    }

    # 3. 写缓存
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(_ENSURE_UNLOCK_PRESSURE_SQL)
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO biz.asset_unlock_pressure
                       (asset_id, unlock_pct_7d, unlock_pct_30d, next_unlock_date,
                        top10_concentration, turnover_24h, pressure_score, risk_level,
                        detail_json, calculated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                   ON CONFLICT (asset_id) DO UPDATE SET
                       unlock_pct_7d = EXCLUDED.unlock_pct_7d,
                       unlock_pct_30d = EXCLUDED.unlock_pct_30d,
                       next_unlock_date = EXCLUDED.next_unlock_date,
                       top10_concentration = EXCLUDED.top10_concentration,
                       turnover_24h = EXCLUDED.turnover_24h,
                       pressure_score = EXCLUDED.pressure_score,
                       risk_level = EXCLUDED.risk_level,
                       detail_json = EXCLUDED.detail_json,
                       calculated_at = NOW()""",
                (asset_id,
                 round(unlock_pct_7d, 2),
                 round(unlock_pct_30d, 2),
                 next_unlock_date,
                 top10_concentration,
                 turnover_24h,
                 score,
                 risk,
                 json.dumps(detail, ensure_ascii=False, default=str)),
            )

    return {
        "unlock_pct_7d": round(unlock_pct_7d, 2),
        "unlock_pct_30d": round(unlock_pct_30d, 2),
        "next_unlock_date": str(next_unlock_date) if next_unlock_date else None,
        "top10_concentration": top10_concentration,
        "turnover_24h": turnover_24h,
        "pressure_score": score,
        "risk_level": risk,
        "detail": detail,
        "missing_inputs": missing_inputs,
        "components_available": components_available,
        "components_total": _PRESSURE_COMPONENT_TOTAL,
        "is_partial": bool(missing_inputs),
        "cached": False,
    }


def recompute_unlock_pressure_batch(limit: int = 0, force: bool = True,
                                    log=None) -> dict:
    """批量重算解锁抛压评分，覆盖所有「有未来解锁事件」的资产。

    P0-3：原 asset_unlock_pressure 仅 54 资产、且依赖单资产按需触发才回填，
    覆盖度极低导致解锁抛压榜选不出标的。本函数把覆盖范围扩展到
    biz.asset_token_unlocks 中所有存在未过期解锁事件（unlock_events_json 内
    有 is_upcoming=True 且日期 >= 今天）的资产。

    对每个资产调用 compute_unlock_pressure(asset_id, force=True) 重算并写缓存。

    参数：
        limit: 最多处理的资产数（0 = 不限）
        force: 是否强制重算（绕过 6h TTL 缓存）
        log:  可选日志回调，形如 def log(msg: str) -> None

    返回：{"total", "computed", "failed", "skipped", "failed_ids"}
    """
    from crypto_research.config import get_settings as _get_settings

    def _emit(msg: str) -> None:
        if log:
            log(msg)
        else:
            print(msg)

    settings = _get_settings(require_database=True)

    # 候选：有未来解锁事件的资产
    today = datetime.now(timezone.utc).date()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.asset_id
                FROM biz.asset_token_unlocks u
                WHERE u.crawl_status = 'ok'
                  AND u.unlock_events_json IS NOT NULL
                  AND u.unlock_events_json != '[]'::jsonb
                ORDER BY u.asset_id ASC
                """
            )
            all_ids = [r[0] for r in cur.fetchall()]

    candidates = []
    for asset_id in all_ids:
        # 快速过滤：仅保留存在未过期 upcoming 事件的资产
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT unlock_events_json FROM biz.asset_token_unlocks WHERE asset_id = %s",
                    (asset_id,),
                )
                row = cur.fetchone()
        events = row[0] if row else None
        if not isinstance(events, list):
            continue
        has_future = False
        for e in events:
            if isinstance(e, dict) and e.get("is_upcoming"):
                d = _parse_unlock_event_date(e.get("date"))
                if d is not None and d >= today:
                    has_future = True
                    break
        if has_future:
            candidates.append(asset_id)

    if limit > 0:
        candidates = candidates[:limit]

    _emit(f"[pressure] 候选资产（有未来解锁事件）: {len(candidates)} 个")

    computed = 0
    failed = 0
    failed_ids = []
    for i, asset_id in enumerate(candidates, 1):
        try:
            res = compute_unlock_pressure(asset_id, force=force)
            if res is not None:
                computed += 1
            if i % 25 == 0 or i == len(candidates):
                _emit(f"[pressure] 进度 {i}/{len(candidates)} 完成 {computed} 失败 {failed}")
        except Exception as e:
            failed += 1
            failed_ids.append(asset_id)
            _emit(f"[pressure] asset_id={asset_id} 重算失败: {e}")

    # 刀2：清理非候选旧行（候选集外的历史残留资产，不再有未来解锁事件）
    stale_deleted = 0
    if candidates:
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM biz.asset_unlock_pressure
                        WHERE NOT (asset_id = ANY(%s))
                        """,
                        (candidates,),
                    )
                    stale_deleted = cur.rowcount
            if stale_deleted > 0:
                _emit(f"[pressure] 清理陈旧行: {stale_deleted} 条（非候选资产）")
        except Exception as e:
            _emit(f"[pressure] 清理陈旧行失败（不影响重算结果）: {e}")

    _emit(f"[pressure] 完成：候选 {len(candidates)} / 成功 {computed} / 失败 {failed}"
          f" / 清理旧行 {stale_deleted}")
    if failed_ids:
        _emit(f"[pressure] 失败资产: {failed_ids[:20]}")
    return {
        "total": len(candidates),
        "computed": computed,
        "failed": failed,
        "failed_ids": failed_ids[:50],
        "stale_deleted": stale_deleted,
    }


def analyze_unlock_event_impact(
    asset_id: int,
    window_days: int = 14,
) -> dict:
    """解锁事件研究：分析每个历史解锁事件前后的价格走势。

    核心问题：解锁前会不会跌？解锁后会不会反弹？
    对每个历史解锁事件，取前后 N 天的价格数据，计算：
    - 事件前收益（pre_return）
    - 事件后收益（post_return）
    - 事件前最大回撤（pre_max_drawdown）
    - 事件后最大涨幅（post_max_rally）
    - 解锁规模 vs 价格波动的相关性

    Args:
        asset_id: 资产 ID
        window_days: 事件前后窗口天数，默认 14 天

    Returns:
        {
            "ok": bool,
            "asset_id": int,
            "window_days": int,
            "total_events": int,
            "analyzed_events": int,  # 有足够行情数据的事件数
            "events": [
                {
                    "unlock_date": str,
                    "unlock_pct": float,
                    "unlock_value_usd": float,
                    "price_at_event": float,
                    "pre_return_pct": float,       # 事件前 N 天涨跌幅
                    "post_return_pct": float,      # 事件后 N 天涨跌幅
                    "pre_max_drawdown_pct": float, # 事件前最大回撤（从窗口高点到事件日）
                    "post_max_rally_pct": float,   # 事件后最大涨幅（从事件日到窗口高点）
                    "volume_surge": float,         # 事件日成交量 / 前 7 日均量
                }
            ],
            "summary": {
                "avg_pre_return_pct": float,
                "avg_post_return_pct": float,
                "pre_positive_rate": float,     # 事件前上涨比例
                "post_positive_rate": float,    # 事件后上涨比例
                "avg_pre_max_drawdown_pct": float,
                "avg_post_max_rally_pct": float,
                "big_unlock_pre_return_pct": float,   # 大额解锁（>=5%）前收益
                "big_unlock_post_return_pct": float,  # 大额解锁（>=5%）后收益
            },
        }
    """
    from datetime import timedelta

    # 1. 读取解锁事件
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT unlock_events_json FROM biz.asset_token_unlocks WHERE asset_id = %s",
                (asset_id,),
            )
            urow = cur.fetchone()

    if not urow:
        return {"ok": False, "error": "无解锁数据", "asset_id": asset_id}

    events_raw = urow.get("unlock_events_json") or []
    if not events_raw:
        return {"ok": False, "error": "解锁事件为空", "asset_id": asset_id}

    # 2. 解析历史解锁事件（排除 upcoming）
    historical_events = []
    for e in events_raw:
        if e.get("is_upcoming"):
            continue
        d = _parse_unlock_event_date(e.get("date"))
        if d is None:
            continue
        pct = _to_float(e.get("pct"))
        value_usd = _to_float(e.get("value_usd") or e.get("amount_usd"))
        historical_events.append({
            "date": d,
            "pct": pct or 0.0,
            "value_usd": value_usd,
        })

    if not historical_events:
        return {"ok": False, "error": "无历史解锁事件", "asset_id": asset_id}

    # 3. 取足够长的行情历史（最早事件前 window 天 到 最晚事件后 window 天）
    dates = [e["date"] for e in historical_events]
    earliest = min(dates) - timedelta(days=window_days)
    latest = max(dates) + timedelta(days=window_days)
    total_days = (latest - earliest).days + 1

    history = get_asset_market_history(asset_id, days=total_days + 30)  # 多取 30 天兜底
    series = history.get("series") or []
    if not series:
        return {"ok": False, "error": "无行情历史数据", "asset_id": asset_id}

    # 构建 date -> price/volume 映射
    price_map = {}
    for s in series:
        price_map[s["date"]] = s

    # 4. 逐个事件分析
    analyzed = []
    for ev in historical_events:
        ev_date_str = str(ev["date"])
        if ev_date_str not in price_map:
            continue  # 事件日无行情数据，跳过

        event_price = price_map[ev_date_str].get("price_usd")
        if event_price is None or event_price <= 0:
            continue

        # 收集前后窗口数据
        pre_prices = []
        post_prices = []
        pre_volumes = []

        for i in range(1, window_days + 1):
            pre_date = str(ev["date"] - timedelta(days=i))
            post_date = str(ev["date"] + timedelta(days=i))
            if pre_date in price_map and price_map[pre_date].get("price_usd"):
                pre_prices.append((i, price_map[pre_date]["price_usd"]))
                if price_map[pre_date].get("volume_24h"):
                    pre_volumes.append(price_map[pre_date]["volume_24h"])
            if post_date in price_map and price_map[post_date].get("price_usd"):
                post_prices.append((i, price_map[post_date]["price_usd"]))

        if len(pre_prices) < 3 or len(post_prices) < 3:
            continue  # 数据点太少，跳过

        # 事件前收益（窗口起点到事件日）
        first_pre = pre_prices[-1][1]  # 最远的一天
        pre_return = (event_price - first_pre) / first_pre * 100

        # 事件后收益（事件日到窗口终点）
        last_post = post_prices[-1][1]
        post_return = (last_post - event_price) / event_price * 100

        # 事件前最大回撤（窗口内高点到事件日的跌幅）
        pre_high = max(p for _, p in pre_prices)
        pre_max_dd = (event_price - pre_high) / pre_high * 100  # 负值

        # 事件后最大涨幅（事件日到窗口内高点）
        post_high = max(p for _, p in post_prices)
        post_max_rally = (post_high - event_price) / event_price * 100

        # 成交量放大倍数（事件日 vs 前7日均量）
        volume_surge = None
        event_vol = price_map[ev_date_str].get("volume_24h")
        if event_vol and pre_volumes:
            avg_vol = sum(pre_volumes[:7]) / min(7, len(pre_volumes))
            if avg_vol > 0:
                volume_surge = round(event_vol / avg_vol, 2)

        analyzed.append({
            "unlock_date": ev_date_str,
            "unlock_pct": ev["pct"],
            "unlock_value_usd": ev["value_usd"],
            "price_at_event": event_price,
            "pre_return_pct": round(pre_return, 2),
            "post_return_pct": round(post_return, 2),
            "pre_max_drawdown_pct": round(pre_max_dd, 2),
            "post_max_rally_pct": round(post_max_rally, 2),
            "volume_surge": volume_surge,
        })

    if not analyzed:
        return {
            "ok": False,
            "error": "无足够行情数据进行事件研究",
            "asset_id": asset_id,
            "total_events": len(historical_events),
        }

    # 5. 汇总统计
    pre_returns = [e["pre_return_pct"] for e in analyzed]
    post_returns = [e["post_return_pct"] for e in analyzed]
    pre_dds = [e["pre_max_drawdown_pct"] for e in analyzed]
    post_rallies = [e["post_max_rally_pct"] for e in analyzed]

    pre_positive = sum(1 for r in pre_returns if r > 0)
    post_positive = sum(1 for r in post_returns if r > 0)

    # 大额解锁（>=5%）单独统计
    big_events = [e for e in analyzed if e["unlock_pct"] >= 5]
    big_pre = [e["pre_return_pct"] for e in big_events]
    big_post = [e["post_return_pct"] for e in big_events]

    summary = {
        "avg_pre_return_pct": round(sum(pre_returns) / len(pre_returns), 2),
        "avg_post_return_pct": round(sum(post_returns) / len(post_returns), 2),
        "pre_positive_rate": round(pre_positive / len(analyzed) * 100, 1),
        "post_positive_rate": round(post_positive / len(analyzed) * 100, 1),
        "avg_pre_max_drawdown_pct": round(sum(pre_dds) / len(pre_dds), 2),
        "avg_post_max_rally_pct": round(sum(post_rallies) / len(post_rallies), 2),
        "big_unlock_count": len(big_events),
        "big_unlock_avg_pre_return_pct": round(sum(big_pre) / len(big_pre), 2) if big_pre else None,
        "big_unlock_avg_post_return_pct": round(sum(big_post) / len(big_post), 2) if big_post else None,
    }

    # 按日期倒序
    analyzed.sort(key=lambda e: e["unlock_date"], reverse=True)

    return {
        "ok": True,
        "asset_id": asset_id,
        "window_days": window_days,
        "total_events": len(historical_events),
        "analyzed_events": len(analyzed),
        "events": analyzed,
        "summary": summary,
    }


def query_token_unlocks(asset_id: int, force: bool = False, log=None) -> dict:
    """按需拉取代币解锁数据（先查缓存，未命中则从 tokenomist 爬取，失败则 AI 测算）。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)

    # 0. 先查缓存（非 force 模式）
    if not force:
        try:
            with get_connection(settings.database_url) as conn:
                with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                    cur.execute(
                        """SELECT overview_json, unlock_events_json, source_name, slug,
                                  methodology_json, input_snapshot_json, updated_at
                           FROM biz.asset_token_unlocks WHERE asset_id = %s""",
                        (asset_id,),
                    )
                    cached = cur.fetchone()
            if cached:
                _emit("命中缓存，直接返回已缓存的解锁数据")
                overview = cached.get("overview_json") or {}
                events = cached.get("unlock_events_json") or []
                methodology = cached.get("methodology_json") or {}
                input_snapshot = cached.get("input_snapshot_json") or {}
                note = ""
                if isinstance(overview, dict):
                    note = overview.pop("_note", "") or ""
                return {
                    "ok": True,
                    "data": {
                        "status": "ok",
                        "source_name": cached.get("source_name", "缓存"),
                        "slug": cached.get("slug"),
                        "overview": overview,
                        "unlock_events": events,
                        "note": note,
                        "methodology": methodology,
                        "input_snapshot": input_snapshot,
                        "from_cache": True,
                        "cached_at": str(cached.get("updated_at", "")),
                    },
                }
        except Exception as e:
            pass  # 缓存查询失败，继续走实时拉取

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_chain_token_unlocks.py")
    cmd = [
        sys.executable, "-u", script,
        "--asset-id", str(asset_id),
        "--save",
    ]

    _emit("开始拉取代币解锁数据（tokenomist）...")
    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 180, log=log)

    if returncode == -1:
        return {"ok": False, "error": "Tokenomist 爬取超时（180秒），请稍后重试或检查网络"}

    output = stdout.strip()

    if returncode != 0:
        err_msg = output or f"exit code {returncode}"
        # 如果 stderr 中有 Playwright/浏览器相关错误，给出友好提示
        if "Executable doesn't exist" in err_msg or "BrowserType.launch" in err_msg:
            return {"ok": False, "error": "Playwright 浏览器未安装，请运行: playwright install chromium"}
        return {"ok": False, "error": err_msg[:500]}

    if not output:
        return {"ok": False, "error": "无输出"}

    try:
        data = _extract_json_output(output)
        if data is None:
            return {"ok": False, "error": (output or "无输出")[:500]}
        if data.get("status") == "ok":
            _emit("tokenomist 解锁数据拉取成功")
            return {"ok": True, "data": data}
        # tokenomist 没收录 → 让前端询问用户是否提供网址，未提供再走 AI 测算
        if data.get("status") == "not_found":
            _emit(f"tokenomist 未收录: {data.get('message', '')}，等待用户提供网址或改用 AI 测算")
            return {
                "ok": False,
                "needs_url": True,
                "error": data.get("message", "该代币未被 tokenomist 收录"),
                "symbol": data.get("symbol"),
                "name": data.get("name"),
            }
        # 其他错误
        return {"ok": False, "error": data.get("message", "失败")}
    except Exception:
        return {"ok": False, "error": (output or "无输出")[:500]}


def query_unlocks_by_url(asset_id: int, url: str, log=None) -> dict:
    """按用户提供的 tokenomics 网址抓取解锁数据，失败则回退 AI 测算。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "网址必须以 http:// 或 https:// 开头"}

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_chain_token_unlocks.py")
    cmd = [
        sys.executable, "-u", script,
        "--asset-id", str(asset_id),
        "--url", url,
        "--save",
    ]

    _emit(f"按用户提供的网址抓取解锁数据: {url}")
    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 180, log=log)

    if returncode == -1:
        return {"ok": False, "error": "网址抓取超时（180秒）"}

    output = stdout.strip()
    if returncode != 0 or not output:
        _emit(f"网址抓取失败（exit {returncode}），回退 AI 测算")
        return _ai_estimate_unlocks(asset_id, "网址抓取失败，tokenomist 未收录", log=log)

    try:
        data = _extract_json_output(output)
        if data is None:
            _emit("网址抓取输出解析失败，回退 AI 测算")
            return _ai_estimate_unlocks(asset_id, "网址抓取输出解析失败", log=log)
        if data.get("status") == "ok":
            _emit("网址抓取解锁数据成功")
            return {"ok": True, "data": data}
        msg = data.get("message", "网址抓取失败")
        _emit(f"网址抓取未获取到数据（{msg}），回退 AI 测算")
        return _ai_estimate_unlocks(asset_id, msg, log=log)
    except Exception:
        _emit("网址抓取输出解析失败，回退 AI 测算")
        return _ai_estimate_unlocks(asset_id, "网址抓取输出解析失败", log=log)


def query_unlocks_ai(asset_id: int, log=None) -> dict:
    """用户未提供网址时，直接触发 AI 测算解锁数据。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    _emit("用户未提供网址，改用 AI 测算解锁数据")
    return _ai_estimate_unlocks(asset_id, "tokenomist 未收录，用户未提供网址", log=log)


def _social_float(v):
    """将 Postgres NUMERIC/其它类型安全转为 float。"""
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return v


def get_asset_social_heat(asset_id: int) -> dict | None:
    """读取已缓存的社交热度数据（只读，不触发拉取）。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """SELECT score, confidence, community_json, sentiment_json,
                          trend_json, market_json, score_detail_json,
                          methodology_json, input_snapshot_json, fetched_at
                   FROM biz.asset_social_heat WHERE asset_id = %s""",
                (asset_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {
        "score": _social_float(row.get("score")),
        "confidence": row.get("confidence"),
        "community": row.get("community_json") or {},
        "sentiment": row.get("sentiment_json") or {},
        "trend": row.get("trend_json") or {},
        "market": row.get("market_json") or {},
        "score_detail": row.get("score_detail_json") or {},
        "methodology": row.get("methodology_json") or {},
        "input_snapshot": row.get("input_snapshot_json") or {},
        "fetched_at": str(row.get("fetched_at", "")),
    }


def get_social_heat_leaderboard(
    tier: str | None = None,
    limit: int = 20,
    sort_by: str = "score",
) -> dict:
    """社交热度排行榜：按市值分层展示社交热度最高的资产。

    Args:
        tier: 市值分层，None/'all' 表示全部
        limit: 返回数量，默认 20
        sort_by: 排序字段，score / sentiment_score / trending_rank

    Returns:
        {
            "ok": bool,
            "tier": str,
            "sort_by": str,
            "total": int,
            "assets": [
                {
                    "asset_id": int, "symbol": str, "name": str, "cmc_rank": int,
                    "score": float, "confidence": str,
                    "sentiment": str, "sentiment_score": float,
                    "trending_rank": int | None,
                    "community_size": int | None,
                    "fetched_at": str,
                }
            ],
            "sentiment_distribution": {"positive": int, "neutral": int, "negative": int},
        }
    """
    # 分层条件
    tier_cond = ""
    tier_params: list = []
    if tier and tier != "all":
        if tier == "top100":
            tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 100"
        elif tier == "top500":
            tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 500"
        elif tier == "top1000":
            tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) <= 1000"
        elif tier == "other":
            tier_cond = "AND COALESCE(cm.rank_num, ci.market_cap_rank, 999999) > 1000"
        else:
            tier_cond = ""

    # 排序字段
    sort_col = "sh.score DESC"
    if sort_by == "sentiment_score":
        sort_col = "(sh.sentiment_json->>'sentiment_score')::float DESC"
    elif sort_by == "trending_rank":
        sort_col = "(sh.trend_json->>'trending_rank')::int ASC NULLS LAST"

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 总数
            cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM biz.asset_social_heat sh
                JOIN biz.coin_basic cb ON cb.asset_id = sh.asset_id
                LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                    AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                WHERE sh.score IS NOT NULL
                  {tier_cond}
                """,
                tier_params,
            )
            total = cur.fetchone()["cnt"]

            # 排行榜
            cur.execute(
                f"""
                SELECT
                    cb.asset_id,
                    a.canonical_symbol AS symbol,
                    a.canonical_name AS name,
                    COALESCE(cm.rank_num, ci.market_cap_rank) AS cmc_rank,
                    sh.score,
                    sh.confidence,
                    sh.sentiment_json->>'sentiment' AS sentiment,
                    (sh.sentiment_json->>'sentiment_score')::float AS sentiment_score,
                    (sh.trend_json->>'trending_rank')::int AS trending_rank,
                    COALESCE(
                        (sh.community_json->'x'->>'followers')::bigint,
                        (sh.community_json->'twitter'->>'followers')::bigint,
                        (sh.community_json->'reddit'->>'subscribers')::bigint,
                        0
                    ) AS community_size,
                    sh.fetched_at
                FROM biz.asset_social_heat sh
                JOIN biz.coin_basic cb ON cb.asset_id = sh.asset_id
                JOIN core.asset a ON a.asset_id = cb.asset_id
                LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                    AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                WHERE sh.score IS NOT NULL
                  {tier_cond}
                ORDER BY {sort_col}
                LIMIT %s
                """,
                (*tier_params, limit),
            )
            rows = cur.fetchall()

            # 情绪分布
            cur.execute(
                f"""
                SELECT
                    COALESCE(sh.sentiment_json->>'sentiment', 'neutral') AS sentiment,
                    COUNT(*) AS cnt
                FROM biz.asset_social_heat sh
                JOIN biz.coin_basic cb ON cb.asset_id = sh.asset_id
                LEFT JOIN src_cmc.cmc_asset_map cm ON cm.cmc_id = cb.cmc_id
                LEFT JOIN core.asset_source_map asm ON asm.asset_id = cb.asset_id
                    AND asm.source_code = 'cg' AND asm.is_primary = TRUE
                LEFT JOIN src_cg.coin_info ci ON ci.coin_id = asm.source_asset_key
                WHERE sh.score IS NOT NULL
                  {tier_cond}
                GROUP BY COALESCE(sh.sentiment_json->>'sentiment', 'neutral')
                """,
                tier_params,
            )
            dist_rows = cur.fetchall()

    assets = []
    for r in rows:
        assets.append({
            "asset_id": r["asset_id"],
            "symbol": r["symbol"],
            "name": r["name"],
            "cmc_rank": r["cmc_rank"],
            "score": _social_float(r.get("score")),
            "confidence": r.get("confidence"),
            "sentiment": r.get("sentiment") or "neutral",
            "sentiment_score": float(r["sentiment_score"]) if r.get("sentiment_score") is not None else None,
            "trending_rank": r.get("trending_rank"),
            "community_size": int(r["community_size"]) if r.get("community_size") else None,
            "fetched_at": str(r["fetched_at"]) if r.get("fetched_at") else None,
        })

    sentiment_dist = {"positive": 0, "neutral": 0, "negative": 0}
    for d in dist_rows:
        s = d["sentiment"] or "neutral"
        if s in sentiment_dist:
            sentiment_dist[s] = d["cnt"]
        else:
            sentiment_dist["neutral"] += d["cnt"]

    return {
        "ok": True,
        "tier": tier or "all",
        "sort_by": sort_by,
        "total": total,
        "assets": assets,
        "sentiment_distribution": sentiment_dist,
    }


def query_social_heat(asset_id: int, force: bool = False, log=None) -> dict:
    """按需拉取社交热度数据（先查缓存，未命中或强制则运行脚本）。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)

    # 0. 先查缓存（非 force 模式）
    if not force:
        cached = None
        try:
            with get_connection(settings.database_url) as conn:
                with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                    cur.execute(
                        """SELECT score, confidence, community_json, sentiment_json,
                                  trend_json, market_json, score_detail_json,
                                  methodology_json, input_snapshot_json, fetched_at
                           FROM biz.asset_social_heat WHERE asset_id = %s""",
                        (asset_id,),
                    )
                    cached = cur.fetchone()
        except Exception:
            cached = None

        if cached:
            _emit("命中缓存，直接返回已缓存的社交热度数据")
            return {
                "ok": True,
                "data": {
                    "status": "ok",
                    "score": _social_float(cached.get("score")),
                    "confidence": cached.get("confidence"),
                    "community": cached.get("community_json") or {},
                    "sentiment": cached.get("sentiment_json") or {},
                    "trend": cached.get("trend_json") or {},
                    "market": cached.get("market_json") or {},
                    "score_detail": cached.get("score_detail_json") or {},
                    "methodology": cached.get("methodology_json") or {},
                    "input_snapshot": cached.get("input_snapshot_json") or {},
                    "from_cache": True,
                    "fetched_at": str(cached.get("fetched_at", "")),
                },
            }

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_c_social_heat.py")
    cmd = [sys.executable, "-u", script, "--asset-id", str(asset_id), "--save"]

    _emit("开始拉取社交热度数据（社区规模 + 舆情 + 趋势 + 市场）...")
    stdout, returncode = _run_with_log(cmd, str(scripts_bin), 180, log=log)

    if returncode == -1:
        return {"ok": False, "error": "社交热度拉取超时（180秒），请稍后重试"}

    output = stdout.strip()
    if returncode != 0:
        return {"ok": False, "error": (output or f"exit code {returncode}")[-500:]}

    if not output:
        return {"ok": False, "error": "无输出"}

    try:
        data = _extract_json_output(output)
        if data is None:
            return {"ok": False, "error": (output or "无输出")[-500:]}
        if data.get("status") == "ok":
            _emit("社交热度拉取成功")
            return {"ok": True, "data": data}
        if data.get("status") == "not_found":
            return {"ok": False, "error": data.get("message", "未获取到社交热度数据")}
        return {"ok": False, "error": data.get("message", "失败")}
    except Exception:
        return {"ok": False, "error": (output or "无输出")[-500:]}


AI_UNLOCK_PROMPT = """你是一个加密货币解锁时间表分析专家。根据以下代币经济学数据，估算该代币的解锁时间表。

请返回一个 JSON，格式如下：
{
  "overview": {
    "released_pct": 已释放百分比(数字),
    "total_amount_str": "总供应量",
    "released_amount_str": "已释放量",
    "next_unlock_date": "下一次解锁日期",
    "next_unlock_amount_str": "下一次解锁数量",
    "next_unlock_pct": 下一次解锁占总量百分比(数字),
    "next_unlock_value_str": "下一次解锁估值",
    "market_cap_str": "市值",
    "fdv_str": "完全稀释估值",
    "float_pct": 流通率(数字),
    "allocation": [{"group": "分组名", "pct": 百分比(数字), "cliff_months": 锁定期月数, "vesting_months": 线性释放月数, "tge_unlock_pct": TGE解锁百分比(数字)}]
  },
  "unlock_events": [
    {"date": "2026-08-15", "amount_str": "10M", "pct_of_total": 1.0, "value_str": "$1M", "label": "Team vesting"}
  ],
  "note": "估算方法一句话概述",
  "methodology": {
    "data_sources": ["使用的数据来源"],
    "key_assumptions": {
      "tge_date": "推测的TGE日期及依据",
      "cliff_vesting_rules": {
        "Team": "cliff X月 + vesting Y月，依据...",
        "Investor": "cliff X月 + vesting Y月，依据...",
        "Ecosystem": "释放规则，依据..."
      },
      "release_curve": "线性/阶梯/自定义，依据..."
    },
    "calculation_steps": [
      "步骤1: 根据流通率XX%倒推已释放量 = ...",
      "步骤2: 按月分配释放量...",
      "步骤3: ..."
    ],
    "confidence": "high/medium/low，说明确定性"
  }
}

规则：
1. 如果有明确的解锁时间表（cliff + vesting），按时间线逐月生成 unlock_events（未来12个月的关键事件）
2. 如果没有明确时间表，给出合理的行业常规估计（如 Team 1年cliff + 3年vesting，Investor 1年cliff + 2年vesting）
3. methodology 必须详细记录你是如何得出每个数字的，包括假设依据和计算过程
4. overview 中 released_pct 估算当前已流通比例
5. 所有解锁日期必须以给定的 TGE/上线日期为基准计算（TGE + cliff + vesting）；若 TGE/上线日期未知，必须在 methodology.key_assumptions.tge_date 中说明推测依据，并将 confidence 降为 low
6. 所有解锁事件（unlock_events 及 overview.next_unlock_date）必须严格晚于"当前日期"；由 TGE + cliff + vesting 推导出的解锁日若已早于当前日期，应跳到之后的下一个解锁日，禁止输出历史解锁事件
7. 代币经济学数据:"""


def _fetch_cg_price(asset_id: int, settings) -> dict:
    """从 CoinGecko 获取当前价格、市值、FDV。先查直接映射，失败则按 symbol 搜索。支持重试。

    降级策略：CG 不可达时，从 biz.coin_basic 或 biz.asset_token_unlocks.input_snapshot_json
    里取缓存的市值/FDV/价格，保证抛压评分等下游逻辑在离线环境也能算出有意义的结果。
    """
    import requests
    import time as time_mod
    from crypto_research.db.conn import get_connection

    coin_id = None
    symbol = None

    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 1. CG 映射：确定性择优（is_primary > 名称一致 > 符号一致 > 排名最接近）。
                #    旧写法 fetchone() 任取多映射首行 → 1506 取到 meme 币（审计 F2 / 工单 W4）。
                from crypto_research.db.cg_resolve import resolve_cg_coin_id
                coin_id = resolve_cg_coin_id(cur, asset_id)

                # 2. 同时查 symbol（供回退搜索用）
                cur.execute(
                    "SELECT canonical_symbol FROM core.asset WHERE asset_id = %s",
                    (asset_id,),
                )
                asset_row = cur.fetchone()
                if asset_row:
                    symbol = asset_row["canonical_symbol"]
    except Exception as e:
        return {"price_usd": None, "market_cap_usd": None, "fdv_usd": None,
                "_error": f"DB查询失败: {e}"}

    # 3. 无直接映射 → 按 symbol 搜索 CG（无 key 优先，限流/失败时回退 key）
    if not coin_id and symbol:
        search_headers_candidates = [{"Accept": "application/json"}]
        for _key in settings.get_coingecko_keys():
            search_headers_candidates.append({
                "Accept": "application/json",
                "x-cg-demo-api-key": _key,
            })
        for headers in search_headers_candidates:
            try:
                search_url = f"{settings.coingecko_base_url}/search"
                params = {"query": symbol.lower()}
                resp = requests.get(search_url, params=params, headers=headers, timeout=10)
                resp.raise_for_status()
                search_data = resp.json()
                coins = search_data.get("coins", [])
                if coins:
                    # 优先精确匹配 symbol
                    exact = [c for c in coins if c.get("symbol", "").lower() == symbol.lower()]
                    best = exact[0] if exact else coins[0]
                    coin_id = best.get("id")
                if coin_id:
                    break
            except Exception:
                continue

    if not coin_id:
        return {"price_usd": None, "market_cap_usd": None, "fdv_usd": None,
                "_error": "无CG映射"}

    # 4. 获取价格（无 key 优先，限流/失败时回退 key；带重试）
    url = f"{settings.coingecko_base_url}/simple/price"
    params = {
        "ids": coin_id,
        "vs_currencies": "usd",
        "include_market_cap": "true",
        "include_24hr_vol": "true",
        "include_24hr_change": "false",
        "include_last_updated_at": "false",
    }

    # 请求头候选：无 key 优先（不消耗配额），限流/失败时依次轮替多个 key
    header_candidates = [{"Accept": "application/json"}]
    for _key in settings.get_coingecko_keys():
        header_candidates.append({
            "Accept": "application/json",
            "x-cg-demo-api-key": _key,
        })

    last_error = None
    for headers in header_candidates:
        for attempt in range(3):
            try:
                resp = requests.get(url, params=params, headers=headers, timeout=15)
                resp.raise_for_status()
                data = resp.json()
                coin_data = data.get(coin_id, {})
                return {
                    "price_usd": coin_data.get("usd"),
                    "market_cap_usd": coin_data.get("usd_market_cap"),
                    "fdv_usd": coin_data.get("usd_fully_diluted_valuation"),
                    "volume_24h_usd": coin_data.get("usd_24h_vol"),
                }
            except requests.exceptions.ConnectionError as e:
                last_error = f"连接失败: {e}"
                if attempt < 2:
                    time_mod.sleep(1 * (attempt + 1))
                continue
            except requests.exceptions.Timeout as e:
                last_error = f"超时: {e}"
                if attempt < 2:
                    time_mod.sleep(1 * (attempt + 1))
                continue
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                last_error = f"HTTP错误: {status}"
                # 401/403 = key 无效，429 = 配额超限/限流，5xx = 服务端临时故障
                # → 指数退避重试后再换下一个 header（无 key 公共接口/其他 key）
                if status in (429, 500, 502, 503, 504) and attempt < 2:
                    time_mod.sleep(1.5 * (attempt + 1))
                    continue
                # 其他 HTTP 错误（400/401/403 等）无重试意义，换 header 或直接失败
                break
            except Exception as e:
                last_error = f"未知错误: {e}"
                break

    error_msg = last_error or "获取失败"

    # ── 降级：从本地缓存表取市值/FDV/价格（离线环境也能算抛压评分） ──
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                # 1) 优先从 coin_basic 取（如果有缓存的市值/价格字段）
                cur.execute(
                    """SELECT column_name FROM information_schema.columns
                       WHERE table_schema='biz' AND table_name='coin_basic'
                         AND column_name IN ('price_usd', 'market_cap_usd', 'fdv_usd', 'volume_24h_usd')"""
                )
                cols = [r["column_name"] for r in cur.fetchall()]
                if cols:
                    sel = ", ".join(cols)
                    cur.execute(f"SELECT {sel} FROM biz.coin_basic WHERE asset_id = %s", (asset_id,))
                    cb = cur.fetchone()
                    if cb and any(cb.get(c) for c in cols):
                        result = {
                            "price_usd": cb.get("price_usd"),
                            "market_cap_usd": cb.get("market_cap_usd"),
                            "fdv_usd": cb.get("fdv_usd"),
                            "volume_24h_usd": cb.get("volume_24h_usd"),
                            "_source": "coin_basic_cache",
                            "_error": error_msg,
                        }
                        return result

                # 2) 再从 asset_token_unlocks.input_snapshot_json 里挖
                cur.execute(
                    "SELECT input_snapshot_json FROM biz.asset_token_unlocks WHERE asset_id = %s",
                    (asset_id,),
                )
                urow = cur.fetchone()
                if urow and urow.get("input_snapshot_json"):
                    snap = urow["input_snapshot_json"] or {}
                    ov = snap.get("overview") or {}
                    price = ov.get("price") or ov.get("price_usd")
                    mcap = ov.get("market_cap") or ov.get("market_cap_usd")
                    fdv = ov.get("fdv") or ov.get("fdv_usd")
                    vol = ov.get("volume_24h") or ov.get("volume_24h_usd")
                    if mcap or fdv or price:
                        return {
                            "price_usd": price,
                            "market_cap_usd": mcap,
                            "fdv_usd": fdv,
                            "volume_24h_usd": vol,
                            "_source": "unlock_snapshot_cache",
                            "_error": error_msg,
                        }
    except Exception:
        pass  # 降级失败就返回原始错误

    return {"price_usd": None, "market_cap_usd": None, "fdv_usd": None,
            "volume_24h_usd": None, "_error": error_msg}


def _ai_estimate_unlocks(asset_id: int, tokenomist_error: str, log=None) -> dict:
    """AI 根据代币经济学数据测算解锁信息，保存并返回。"""
    def _emit(msg: str) -> None:
        if log:
            log(msg)

    import datetime
    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    from crypto_research.clients.llm_client import LLMClient, extract_json_from_llm_response

    settings = get_settings(require_database=True)
    llm = LLMClient(settings, rpm=30)
    if not llm.is_available():
        return {"ok": False, "error": "LLM 未配置，无法 AI 测算", "tokenomist_error": tokenomist_error}

    _emit("开始 AI 测算解锁数据...")

    # 1. 获取代币经济学数据（工单 SSOT-001：改由 get_asset_fundamentals 唯一事实源）
    # 改造前此处另起一套 raw SQL 取 10 列，并复制了一份 CMC 权威 supply「偏离 >10 倍即覆盖」
    # 的校验逻辑，与 get_asset_tokenomics 形成两份实现（修一处必漂移）。现统一消费 SSOT，
    # supply 安全校验随之内联复用，本地不再重复实现。
    _fund = get_asset_fundamentals(asset_id)
    if not _fund.get("tokenomics_row_exists"):
        return {"ok": False, "error": "无代币经济学数据，无法 AI 测算",
                "tokenomist_error": tokenomist_error}
    _fv = fundamentals_raw_values(_fund)
    tkn = {
        "total_supply": _fv.get("total_supply"),
        "max_supply": _fv.get("max_supply"),
        "circulating_supply": _fv.get("circulating_supply"),
        "allocation_json": _fv.get("allocation"),
        "burn_info": _fv.get("burn_info"),
        "emission_schedule": _fv.get("emission_schedule"),
        "governance_info": _fv.get("governance_info"),
        "utility_info": _fv.get("utility_info"),
        "confidence": _fund.get("confidence"),
        "source_urls": _fund.get("source_urls") or [],
    }
    # 缺失原因留痕：原实现一律写 '无'，无法区分「没有」与「没抓」；此处保留具体原因。
    _FUND_MISSING_ZH = {
        FUND_MISSING_NOT_COLLECTED: "未采集",
        FUND_MISSING_FETCH_FAILED: "采集失败",
        FUND_MISSING_STALE: "数据陈旧",
    }
    _fund_missing = {
        k: v.get("missing_reason")
        for k, v in (_fund.get("fields") or {}).items()
        if v.get("missing_reason")
        and k in ("allocation", "burn_info", "emission_schedule",
                  "governance_info", "utility_info")
    }

    def _or_missing(key: str, value):
        """缺失时用具体原因替代旧实现的 '无'。"""
        if value is not None:
            return value
        return _FUND_MISSING_ZH.get(_fund_missing.get(key), "未采集")

    with get_connection(settings.database_url) as conn:
        # 获取 symbol/name/launch_date（launch_date 作为 TGE/上线日期基准）
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT canonical_symbol, canonical_name, launch_date FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset = cur.fetchone()

    _emit("已获取代币经济学数据，正在获取当前价格/市值/FDV...")

    # 1.5 获取 CG 价格/市值/FDV（供 AI 估算解锁价值）
    price_info = _fetch_cg_price(asset_id, settings)

    # 价格数据校验：无有效价格则无法测算，直接报错
    price_usd = price_info.get("price_usd")
    if price_usd is None or isinstance(price_usd, str):
        return {
            "ok": False,
            "error": f"无法获取价格数据，跳过 AI 测算: {price_usd}",
            "tokenomist_error": tokenomist_error,
        }

    _emit(f"价格: {price_info.get('price_usd')} USD, 市值: {price_info.get('market_cap_usd')} USD, FDV: {price_info.get('fdv_usd')} USD")

    # 2. 构建 prompt
    tge_date = asset.get("launch_date") if asset else None
    if hasattr(tge_date, "strftime"):
        tge_date_str = tge_date.strftime("%Y-%m-%d")
    elif tge_date:
        tge_date_str = str(tge_date)
    else:
        tge_date_str = "未知"

    tokenomics_text = f"""
    当前日期: {datetime.date.today().isoformat()}
    代币: {asset['canonical_name']} ({asset['canonical_symbol']})
    TGE/上线日期: {tge_date_str}
    总供应: {tkn.get('total_supply')}
    最大供应: {tkn.get('max_supply')}
    流通供应: {tkn.get('circulating_supply')}
    当前价格: {price_info.get('price_usd', '未获取')} USD
    市值: {price_info.get('market_cap_usd', '未获取')} USD
    完全稀释估值(FDV): {price_info.get('fdv_usd', '未获取')} USD
    分配: {json.dumps(tkn.get('allocation_json'), ensure_ascii=False) if tkn.get('allocation_json') else _or_missing('allocation', None)}
    销毁: {_or_missing('burn_info', tkn.get('burn_info'))}
    排放: {_or_missing('emission_schedule', tkn.get('emission_schedule'))}
    治理: {_or_missing('governance_info', tkn.get('governance_info'))}
    用途: {_or_missing('utility_info', tkn.get('utility_info'))}
    数据来源: {json.dumps(tkn.get('source_urls', []), ensure_ascii=False)}
    置信度: {tkn.get('confidence')}
    """

    prompt = AI_UNLOCK_PROMPT + "\n" + tokenomics_text

    _emit("调用 LLM 测算解锁时间表...")
    try:
        raw = llm.chat(
            "你是一个加密货币解锁时间表分析专家。只输出 JSON。",
            prompt, temperature=0.1, max_tokens=8192, response_format={"type": "json_object"},
        )
    except Exception as e:
        return {"ok": False, "error": f"LLM 调用失败: {e}",
                "tokenomist_error": tokenomist_error}

    _emit("LLM 返回成功，正在解析结果...")

    # 3. 解析 JSON（增强提取：处理 LLM 返回 JSON 前后附带文字的情况）
    try:
        est = extract_json_from_llm_response(raw)
    except Exception as e:
        return {"ok": False, "error": f"AI 返回 JSON 解析失败: {e}",
                "raw": raw[:500], "tokenomist_error": tokenomist_error}

    overview = est.get("overview", {})
    unlock_events = est.get("unlock_events", [])
    note = est.get("note", "")
    methodology = est.get("methodology", {})

    # 规范化字段：AI 返回 pct_of_total，前端统一读 pct
    for e in unlock_events:
        if "pct_of_total" in e and "pct" not in e:
            e["pct"] = e.pop("pct_of_total")

    # 输入数据快照（供后续核验）
    def _safe_float(v):
        """将 Decimal 等类型转为 float，确保 JSON 可序列化。"""
        from decimal import Decimal
        if isinstance(v, Decimal):
            return float(v)
        return v

    input_snapshot = {
        "total_supply": _safe_float(tkn.get("total_supply")),
        "max_supply": _safe_float(tkn.get("max_supply")),
        "circulating_supply": _safe_float(tkn.get("circulating_supply")),
        "tge_date": tge_date_str,
        "price_usd": _safe_float(price_info.get("price_usd")),
        "market_cap_usd": _safe_float(price_info.get("market_cap_usd")),
        "fdv_usd": _safe_float(price_info.get("fdv_usd")),
        "allocation": tkn.get("allocation_json"),
        "burn_info": tkn.get("burn_info"),
        "emission_schedule": tkn.get("emission_schedule"),
        "confidence": _safe_float(tkn.get("confidence")),
        "source_urls": tkn.get("source_urls", []),
    }

    # 4. 保存到数据库
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            # 确保表存在（含新增列）
            cur.execute("""
                CREATE TABLE IF NOT EXISTS biz.asset_token_unlocks (
                    asset_id INTEGER PRIMARY KEY REFERENCES core.asset(asset_id),
                    source_url TEXT,
                    source_name TEXT DEFAULT 'tokenomist',
                    slug TEXT,
                    overview_json JSONB,
                    unlock_events_json JSONB,
                    methodology_json JSONB,
                    input_snapshot_json JSONB,
                    scraped_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            # 兼容旧表：添加可能缺失的列
            for col in ("methodology_json", "input_snapshot_json"):
                try:
                    cur.execute(f"""
                        ALTER TABLE biz.asset_token_unlocks
                        ADD COLUMN IF NOT EXISTS {col} JSONB
                    """)
                except Exception:
                    pass  # 列已存在或表刚创建
            cur.execute("""
                INSERT INTO biz.asset_token_unlocks (
                    asset_id, source_url, source_name, slug,
                    overview_json, unlock_events_json,
                    methodology_json, input_snapshot_json,
                    scraped_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                ON CONFLICT (asset_id) DO UPDATE SET
                    source_url = EXCLUDED.source_url,
                    source_name = EXCLUDED.source_name,
                    slug = EXCLUDED.slug,
                    overview_json = EXCLUDED.overview_json,
                    unlock_events_json = EXCLUDED.unlock_events_json,
                    methodology_json = EXCLUDED.methodology_json,
                    input_snapshot_json = EXCLUDED.input_snapshot_json,
                    updated_at = NOW()
            """, (
                asset_id,
                f"AI估算基于tokenomics数据 asset_id={asset_id}",
                "AI测算",
                f"ai_estimate_{asset_id}",
                json.dumps(overview, ensure_ascii=False),
                json.dumps(unlock_events, ensure_ascii=False),
                json.dumps(methodology, ensure_ascii=False),
                json.dumps(input_snapshot, ensure_ascii=False),
            ))
        conn.commit()

    _emit("AI 测算完成并已保存")
    return {
        "ok": True,
        "data": {
            "source_name": "AI测算",
            "overview": overview,
            "unlock_events": unlock_events,
            "note": note,
            "methodology": methodology,
            "input_snapshot": input_snapshot,
            "asset_id": asset_id,
            "symbol": asset["canonical_symbol"],
            "name": asset["canonical_name"],
        },
    }


def query_holder_snapshot(asset_id: int, chain: str = "bsc", save: bool = True) -> dict:
    """拉取代币持仓分布快照（从区块浏览器爬取）。"""
    import subprocess

    scripts_bin = _get_scripts_bin()
    script = str(scripts_bin / "phase_chain_holder_scrape.py")
    cmd = [
        sys.executable, "-u", script,
        "--asset-id", str(asset_id),
        "--chain", chain,
    ]
    if save:
        cmd.append("--save")

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(scripts_bin),
    )

    output = result.stdout.strip()
    stderr_output = result.stderr.strip() if result.stderr else ""

    if result.returncode != 0:
        err_msg = stderr_output or output or f"exit code {result.returncode}"
        return {"ok": False, "error": err_msg[:500]}

    if not output:
        return {"ok": False, "error": "无输出"}

    try:
        lines = output.strip().split("\n")
        json_lines = [l for l in lines if l.strip().startswith("{")]
        if json_lines:
            data = json.loads(json_lines[-1])
            if data.get("status") == "ok":
                return {"ok": True, "data": data, "stderr": stderr_output[:500]}
            return {"ok": False, "error": str(data.get("message", "失败")), "stderr": stderr_output[:500]}
        return {"ok": False, "error": "无 JSON 输出", "stderr": stderr_output[:500]}
    except json.JSONDecodeError:
        return {"ok": False, "error": (stderr_output or output)[:500]}


def get_token_holders(asset_id: int) -> dict:
    """读取 biz.onchain_holder_snapshot 中最新的持仓分布数据。"""
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """SELECT s.*, a.canonical_symbol AS symbol, a.canonical_name AS name
                   FROM biz.onchain_holder_snapshot s
                   JOIN core.asset a ON a.asset_id = s.asset_id
                   WHERE s.asset_id = %s
                   ORDER BY s.snapshot_date DESC
                   LIMIT 1""",
                (asset_id,),
            )
            row = cur.fetchone()
    if not row:
        return {"ok": False, "error": "无持仓数据"}

    return {
        "ok": True,
        "data": {
            "asset_id": row["asset_id"],
            "symbol": row["symbol"],
            "name": row["name"],
            "chain": row["chain"],
            "contract_address": row["contract_address"],
            "total_holders": row["total_holders"],
            "top_5_pct": None,  # onchain_holder_snapshot 不存 top5
            "top_10_pct": float(row["top10_concentration"]) if row["top10_concentration"] else None,
            "top_50_pct": float(row["top50_concentration"]) if row["top50_concentration"] else None,
            "top_100_pct": float(row["top100_concentration"]) if row["top100_concentration"] else None,
            "top_holders": json.loads(row["top_holders_json"]) if isinstance(row["top_holders_json"], str) else row["top_holders_json"],
            "tier_distribution": json.loads(row["tier_distribution_json"]) if isinstance(row["tier_distribution_json"], str) else row["tier_distribution_json"],
            "scraped_at": str(row["fetched_at"]) if row["fetched_at"] else None,
            "snapshot_date": str(row["snapshot_date"]) if row["snapshot_date"] else None,
        },
    }


# ── 解锁追踪列表（watchlist） ──

def _ensure_watchlist_table(conn) -> None:
    """确保 biz.unlock_watchlist 表存在（新环境自动建表）。"""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS biz.unlock_watchlist (
                watch_id            SERIAL PRIMARY KEY,
                asset_id            INTEGER NOT NULL,
                symbol              TEXT,
                short_plan_note     TEXT,
                target_unlock_date  DATE,
                target_unlock_pct   NUMERIC(8,2),
                entry_price         NUMERIC(24,8),
                last_price          NUMERIC(24,8),
                last_price_at       TIMESTAMPTZ,
                unlock_alert_sent_at TIMESTAMPTZ,
                trend_alert_sent_at  TIMESTAMPTZ,
                created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_watchlist_asset UNIQUE (asset_id),
                CONSTRAINT fk_watchlist_asset
                    FOREIGN KEY (asset_id) REFERENCES core.asset(asset_id)
                    ON DELETE CASCADE
            )
        """)


def add_watchlist(asset_id: int, short_plan_note: str = "",
                  target_unlock_date: str = None,
                  target_unlock_pct: float = None) -> dict:
    """加入解锁追踪列表（记录加入时价格）。"""
    from datetime import date as date_cls
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    unlock_date = None
    if target_unlock_date:
        try:
            unlock_date = date_cls.fromisoformat(target_unlock_date)
        except ValueError:
            return {"ok": False, "error": f"日期格式错误: {target_unlock_date}（应为 YYYY-MM-DD）"}

    with get_db() as conn:
        _ensure_watchlist_table(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT canonical_symbol AS symbol, canonical_name AS name "
                "FROM core.asset WHERE asset_id = %s",
                (asset_id,),
            )
            asset = cur.fetchone()
        if not asset:
            return {"ok": False, "error": "资产不存在"}

        # 获取加入时价格（失败则留空，由监控脚本后续补）
        entry_price = None
        try:
            price_info = _fetch_cg_price(asset_id, settings)
            p = price_info.get("price_usd")
            if isinstance(p, (int, float)):
                entry_price = p
        except Exception:
            entry_price = None

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.unlock_watchlist
                    (asset_id, symbol, short_plan_note, target_unlock_date,
                     target_unlock_pct, entry_price, last_price, last_price_at,
                     created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW(), NOW())
                ON CONFLICT (asset_id) DO UPDATE SET
                    short_plan_note = EXCLUDED.short_plan_note,
                    target_unlock_date = EXCLUDED.target_unlock_date,
                    target_unlock_pct = EXCLUDED.target_unlock_pct,
                    entry_price = COALESCE(biz.unlock_watchlist.entry_price, EXCLUDED.entry_price),
                    last_price = EXCLUDED.last_price,
                    last_price_at = NOW(),
                    updated_at = NOW()
            """, (
                asset_id, asset["symbol"], short_plan_note, unlock_date,
                target_unlock_pct, entry_price, entry_price,
            ))
        conn.commit()

    return {"ok": True, "entry_price": entry_price,
            "symbol": asset["symbol"], "name": asset["name"]}


def list_watchlist(days: int = 60, watchlist_only: bool = False) -> dict:
    """解锁追踪页：默认展示全站近期解锁（与事件日历/高危同源 canonical 视图）。

    CCKLINE-P1R-B6：手工追踪不再是前置条件，退化为「备注 + 过滤」；
    同日多源冲突以 biz.v_unlock_event_canonical 单值为准（D4 已去重）。
    """
    from datetime import date as date_cls

    days = max(7, min(180, int(days or 60)))
    today = date_cls.today()
    rows = []
    with get_db() as conn:
        _ensure_watchlist_table(conn)
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(f"""
                WITH base AS (
                    -- 全站近期解锁（单一真相，与高危/早报同读 canonical 视图）
                    SELECT u.asset_id,
                           u.unlock_date,
                           u.unlock_ratio_mcap,
                           u.unlock_value_usd,
                           u.unlock_type,
                           u.source_code,
                           TRUE AS from_canonical
                    FROM biz.v_unlock_event_canonical u
                    WHERE u.unlock_date BETWEEN CURRENT_DATE - 7
                                            AND CURRENT_DATE + %s
                    UNION ALL
                    -- 手工追踪中在窗口外/未匹配 canonical 的条目，避免用户记录消失
                    SELECT w.asset_id, w.target_unlock_date, w.target_unlock_pct,
                           NULL::numeric, 'manual'::text, 'unlock_watchlist'::text,
                           FALSE AS from_canonical
                    FROM biz.unlock_watchlist w
                    WHERE NOT EXISTS (
                        SELECT 1 FROM biz.v_unlock_event_canonical u
                        WHERE u.asset_id = w.asset_id
                          AND u.unlock_date BETWEEN CURRENT_DATE - 7 AND CURRENT_DATE + %s
                    )
                ),
                ranked AS (
                    SELECT DISTINCT ON (b.asset_id, b.unlock_date)
                           b.*, w.watch_id, w.short_plan_note, w.entry_price, w.last_price,
                           w.created_at
                    FROM base b
                    LEFT JOIN biz.unlock_watchlist w
                           ON w.asset_id = b.asset_id
                          AND (w.target_unlock_date IS NULL OR w.target_unlock_date = b.unlock_date)
                    ORDER BY b.asset_id, b.unlock_date, b.from_canonical DESC,
                             b.unlock_value_usd DESC NULLS LAST
                )
                SELECT r.*, a.canonical_symbol, a.canonical_name
                FROM ranked r
                JOIN core.asset a ON a.asset_id = r.asset_id
                WHERE (%s = FALSE OR r.watch_id IS NOT NULL)
                ORDER BY r.unlock_date ASC NULLS LAST, r.unlock_value_usd DESC NULLS LAST
            """, (days, days, watchlist_only))
            for r in cur.fetchall():
                entry = r.get("entry_price")
                last = r.get("last_price")
                change_pct = None
                if entry and last:
                    try:
                        change_pct = round((float(last) - float(entry)) / float(entry) * 100, 2)
                    except ZeroDivisionError:
                        change_pct = None
                u_date = r.get("unlock_date")
                days_left = (u_date - today).days if u_date else None
                rows.append({
                    "watch_id": r["watch_id"],
                    "asset_id": r["asset_id"],
                    "symbol": r["canonical_symbol"],
                    "name": r["canonical_name"],
                    "short_plan_note": r["short_plan_note"],
                    "target_unlock_date": str(u_date) if u_date else None,
                    "target_unlock_pct": (
                        float(r["unlock_ratio_mcap"]) if r["unlock_ratio_mcap"] is not None else None
                    ),
                    "unlock_value_usd": (
                        float(r["unlock_value_usd"]) if r["unlock_value_usd"] is not None else None
                    ),
                    "unlock_type": r["unlock_type"],
                    "source_code": r["source_code"],
                    "from_canonical": bool(r["from_canonical"]),
                    "tracked": r["watch_id"] is not None,
                    "entry_price": float(entry) if entry is not None else None,
                    "last_price": float(last) if last is not None else None,
                    "change_pct": change_pct,
                    "days_left": days_left,
                    "approaching": days_left is not None and 0 <= days_left <= 14,
                    "overdue": days_left is not None and days_left < 0,
                    "created_at": str(r["created_at"]) if r["created_at"] else None,
                })

    return {
        "ok": True,
        "data": rows,
        "source": "biz.v_unlock_event_canonical",
        "days": days,
        "watchlist_only": watchlist_only,
        "caliber_note": "全站近期解锁与事件日历/高危同源 canonical 视图；同日多源冲突取单值；手工追踪仅作备注与过滤",
    }


def remove_watchlist(watch_id: int) -> dict:
    """从追踪列表移除。"""
    with get_db() as conn:
        _ensure_watchlist_table(conn)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM biz.unlock_watchlist WHERE watch_id = %s", (watch_id,))
        conn.commit()
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════
# 每日 diff 变化榜
# ═══════════════════════════════════════════════════════════════

# 榜单口径变更日（单一口径来源，供所有连板消费方共用）：
# 这些日期上 daily_diff_generator 的入选规模（LIMIT）发生了变更，因此该日**之前**
# 「不在榜」不构成「未连板」的证据——标的有可能只是排在旧 cutoff 之外（未入库）。
# 连板起点恰为这些日期的标的，其连板天数等于「口径变更以来的天数」，反映的是
# 口径年龄而非标的自身强度，无法与跨越稳定口径的连板同台比较。
# 来源：commit 8a22847（2026-09-07 提交，次日起生成的数据生效）——
#   volume_surge_24h LIMIT 20→40；price_change_24h LIMIT 40→60。
#   改口径时在此追加日期即可，下游无需改动。
DIFF_STREAK_CALIBER_BARRIERS: dict[str, frozenset[str]] = {
    "volume_surge_24h": frozenset({"2026-09-08"}),
    "price_change_24h": frozenset({"2026-09-08"}),
}

# 跨日连板（gaps-and-islands）：对 (asset_id, category, direction) 计算截至目标日的连续上榜天数。
# 纯读取、不落库/不建表；方向隔离（涨/跌各自计连板）。
STREAK_SQL = """
WITH ranked AS (
    SELECT
        asset_id, category, direction, diff_date,
        diff_date - (ROW_NUMBER() OVER (
            PARTITION BY asset_id, category, direction
            ORDER BY diff_date
        ) || ' days')::interval AS grp
    FROM biz.daily_diff_summary
    WHERE diff_date <= %s::DATE
),
islands AS (
    SELECT
        asset_id, category, direction,
        MAX(diff_date) AS last_date,
        COUNT(*)       AS streak_days,
        MIN(diff_date) AS first_date
    FROM ranked
    GROUP BY asset_id, category, direction, grp
)
SELECT asset_id, category, direction, streak_days, first_date
FROM islands
WHERE last_date = %s::DATE
"""


def _fetch_streak_map(cur, target_date: str) -> dict:
    """在既有游标上执行连板查询，返回 {(asset_id, category, direction): {...}}。

    `ambiguous_start` 标记连板起点恰为榜单口径变更日（见 DIFF_STREAK_CALIBER_BARRIERS）：
    此时连板天数=口径年龄，不代表标的强度，跨标的比较无区分度。
    """
    cur.execute(STREAK_SQL, (target_date, target_date))
    out = {}
    for r in cur.fetchall():
        first_date = str(r["first_date"])
        barriers = DIFF_STREAK_CALIBER_BARRIERS.get(r["category"]) or frozenset()
        out[(r["asset_id"], r["category"], r["direction"])] = {
            "streak_days": r["streak_days"],
            "first_date": first_date,
            "ambiguous_start": first_date in barriers,
        }
    return out


def _fetch_diff_macro(cur) -> dict:
    """每日变化榜顶部「宏观速览条」：稳定币总供给 + 净流（市场总水龙头）。

    只读 biz.stablecoin_supply_daily（DeFiLlama 免费源），返回最近 31 天尾部窗口的
    总供给、1d/7d/30d 净流与占比；无数据时返回 None（前端隐藏该条）。
    """
    cur.execute("""
        SELECT metric_date, total_supply_usd, net_flow_usd
        FROM biz.stablecoin_supply_daily
        WHERE source_code = 'defillama'
        ORDER BY metric_date DESC
        LIMIT 31
    """)
    rows = cur.fetchall()
    if not rows:
        return None
    rows.sort(key=lambda r: r["metric_date"])
    latest = rows[-1]
    total_now = float(latest["total_supply_usd"] or 0) / 1e9  # 十亿
    # 净流直接用表内 net_flow_usd（当日供给 - 前日供给）
    def _sum_net(n: int) -> float:
        return sum(float(r["net_flow_usd"] or 0) for r in rows[-n:]) / 1e9 if n <= len(rows) else 0.0

    total_prev_7 = float(rows[-8]["total_supply_usd"] or 0) / 1e9 if len(rows) >= 8 else None
    total_prev_30 = float(rows[0]["total_supply_usd"] or 0) / 1e9 if len(rows) >= 30 else None

    def _pct(cur_, prev_) -> float | None:
        return round((cur_ - prev_) / prev_ * 100, 2) if prev_ else None

    net_7 = _sum_net(7)
    net_30 = _sum_net(min(30, len(rows)))
    return {
        "stablecoin": {
            "date": str(latest["metric_date"]),
            "total_supply_b": round(total_now, 2),
            "change_1d_b": round(_sum_net(1), 3),
            "netflow_7d_b": round(net_7, 3),
            "netflow_30d_b": round(net_30, 3),
            "total_7d_pct": _pct(total_now, total_prev_7),
            "total_30d_pct": _pct(total_now, total_prev_30),
            "days": len(rows),
        },
    }


def get_daily_diff_streaks(diff_date: str | None = None) -> dict:
    """权威 N 日连板数：截至 diff_date 每个 (asset_id, category, direction) 的连续上榜天数。

    纯读取（gaps-and-islands），无需落库/建表。diff_date 为 None 时取最新一天。
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            if not diff_date:
                cur.execute("SELECT max(diff_date) AS d FROM biz.daily_diff_summary")
                row = cur.fetchone()
                if not row or not row["d"]:
                    return {}
                diff_date = str(row["d"])
            return _fetch_streak_map(cur, diff_date)


def get_daily_diff_summary(diff_date: str | None = None, categories: list[str] | None = None,
                            sectors: list[str] | None = None,
                            mcap_tiers: list[str] | None = None,
                            date_offset: int = 0,
                            watchlist_only: bool = False,
                            filter_noise: bool = False) -> dict:
    """获取每日 diff 变化榜。

    Args:
        diff_date: 指定日期（YYYY-MM-DD），None 取最新一天
        categories: 过滤榜单类型，None 返回全部
        sectors: 按赛道过滤（primary_sector 值列表），None 不过滤
        mcap_tiers: 按市值分层过滤（top10/top100/top500/top1000/top3000），None 不过滤
        date_offset: 相对最新日期的偏移天数（0=最新, 1=前一天, 3=前3天），diff_date 为 None 时生效
        watchlist_only: 仅返回机会观察列表（opportunity_watchlist）中的币种
        filter_noise: 过滤噪音（稳定币、上线不足7天的新币等）

    Returns:
        {
            "ok": True,
            "diff_date": "2026-08-20",
            "available_sectors": ["ai", "l2", ...],   # 当日有数据的赛道
            "available_tiers": ["top10", "top100", ...], # 当日有数据的市值分层
            "categories": {
                "price_change_24h": {
                    "up": [...],
                    "down": [...]
                },
                ...
            }
        }
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确定日期
            if diff_date:
                target_date = diff_date
            else:
                cur.execute("SELECT max(diff_date) AS d FROM biz.daily_diff_summary")
                row = cur.fetchone()
                if not row or not row["d"]:
                    return {"ok": True, "diff_date": None, "available_sectors": [],
                            "available_tiers": [], "categories": {}}
                latest = row["d"]
                if date_offset and date_offset > 0:
                    target_date = str(latest)
                    # 往前推 offset 天，找到最近的有数据的日期
                    cur.execute(
                        "SELECT max(diff_date) AS d FROM biz.daily_diff_summary WHERE diff_date <= %s::DATE - %s * INTERVAL '1 day'",
                        (latest, date_offset),
                    )
                    offset_row = cur.fetchone()
                    if offset_row and offset_row["d"]:
                        target_date = str(offset_row["d"])
                else:
                    target_date = str(latest)

            cat_filter = ""
            params: list = [target_date]
            if categories:
                placeholders = ",".join(["%s"] * len(categories))
                cat_filter = f" AND category IN ({placeholders})"
                params.extend(categories)

            # 赛道筛选（从 detail_json 里取 primary_sector 字段）
            sector_filter = ""
            if sectors:
                placeholders = ",".join(["%s"] * len(sectors))
                sector_filter = f" AND d.detail_json->>'primary_sector' IN ({placeholders})"
                params.extend(sectors)

            # 市值分层筛选
            tier_filter = ""
            if mcap_tiers:
                placeholders = ",".join(["%s"] * len(mcap_tiers))
                tier_filter = f" AND d.detail_json->>'mcap_tier' IN ({placeholders})"
                params.extend(mcap_tiers)

            # 自选观察列表过滤
            watchlist_join = ""
            if watchlist_only:
                watchlist_join = "JOIN biz.opportunity_watchlist w ON w.asset_id = d.asset_id"

            # CCKLINE-P1R-B4：代币化股票/TradFi/稳定币的结构化类别判定（与催化剂闸门单一真相）
            from catalyst.asset_class import ASSET_CLASS_SQL, CRYPTO_NATIVE_FILTER_SQL

            # 噪音过滤：稳定币 + 上线不足7天的新币（小市值才过滤，避免误伤头部新币）
            noise_filter = ""
            if filter_noise:
                noise_filter = (
                    f" AND {CRYPTO_NATIVE_FILTER_SQL}"
                    " AND NOT ("
                    "   a.created_at > NOW() - INTERVAL '7 days'"
                    "   AND COALESCE(a.market_cap_rank, 999999) > 200"
                    " )"
                )

            cur.execute(
                f"""
                SELECT
                    d.category,
                    d.direction,
                    d.rank,
                    d.metric_value,
                    d.metric_label,
                    d.detail_json,
                    a.asset_id,
                    a.canonical_symbol,
                    a.canonical_name,
                    a.market_cap_rank,
                    a.primary_sector,
                    {ASSET_CLASS_SQL} AS asset_class,
                    -- 同名 symbol 可能对应多个项目
                    (SELECT ac.chain
                     FROM core.asset_contract ac
                     WHERE ac.asset_id = a.asset_id
                     ORDER BY ac.is_primary DESC NULLS LAST
                     LIMIT 1) AS chain
                FROM biz.daily_diff_summary d
                JOIN core.asset a ON a.asset_id = d.asset_id
                {watchlist_join}
                WHERE d.diff_date = %s
                  {cat_filter}
                  {sector_filter}
                  {tier_filter}
                  {noise_filter}
                ORDER BY d.category, d.direction, d.rank
                """,
                tuple(params),
            )
            rows = cur.fetchall()

            # 跨日连板（读取侧派生，不落库）：截至 target_date 的连续上榜天数
            streak_map = _fetch_streak_map(cur, target_date)

            # 收集当日可用的赛道和分层（不卡 category/sector/tier 过滤，取全量去重）
            avail_params: list = [target_date]
            avail_cat_filter = ""
            if categories:
                placeholders = ",".join(["%s"] * len(categories))
                avail_cat_filter = f" AND category IN ({placeholders})"
                avail_params.extend(categories)
            cur.execute(
                f"""
                SELECT DISTINCT
                    d.detail_json->>'primary_sector' AS sector,
                    d.detail_json->>'mcap_tier' AS tier
                FROM biz.daily_diff_summary d
                WHERE d.diff_date = %s
                  {avail_cat_filter}
                  AND d.detail_json->>'primary_sector' IS NOT NULL
                """,
                tuple(avail_params),
            )
            avail_rows = cur.fetchall()
            available_sectors = sorted({r["sector"] for r in avail_rows if r["sector"]})
            available_tiers = sorted({r["tier"] for r in avail_rows if r["tier"]},
                                     key=lambda x: int(x.replace("top", "")) if x.replace("top", "").isdigit() else 9999)

            result: dict = {}
            for r in rows:
                cat = r["category"]
                direction = r["direction"]
                if cat not in result:
                    result[cat] = {"up": [], "down": []}
                detail = r["detail_json"] or {}
                streak = streak_map.get((r["asset_id"], cat, direction), {})
                result[cat][direction].append({
                    "asset_id": r["asset_id"],
                    "symbol": r["canonical_symbol"],
                    "name": r["canonical_name"],
                    "asset_class": r["asset_class"],
                    "chain": r["chain"],
                    "market_cap_rank": r["market_cap_rank"],
                    "primary_sector": r["primary_sector"] or detail.get("primary_sector"),
                    "mcap_tier": detail.get("mcap_tier"),
                    "rank": r["rank"],
                    "metric_value": float(r["metric_value"]) if r["metric_value"] is not None else None,
                    "metric_label": r["metric_label"],
                    "detail": detail,
                    "streak_days": streak.get("streak_days", 1),
                    "streak_first_date": streak.get("first_date"),
                    "streak_start_ambiguous": bool(streak.get("ambiguous_start")),
                })

            return {
                "ok": True,
                "diff_date": target_date,
                "available_sectors": available_sectors,
                "available_tiers": available_tiers,
                "categories": result,
                "macro": _fetch_diff_macro(cur),
            }


def get_fund_flow_rank(diff_date: str | None = None, limit: int = 10,
                       date_offset: int = 0,
                       watchlist_only: bool = False,
                       filter_noise: bool = False) -> dict:
    """资金流向榜：赛道级 + 币种级两层。

    Args:
        diff_date: 指定日期，None 取最新
        limit: 每侧返回 Top N
        date_offset: 相对最新日期的偏移天数，diff_date 为 None 时生效
        watchlist_only: 仅返回机会观察列表中的币种（币种级）
        filter_noise: 过滤噪音（稳定币、新币等）

    Returns:
        {
            "ok": True,
            "metric_date": "2026-08-20",
            "sectors": {
                "inflow": [{sector_key, sector_label, mcap_change_1d_pct, market_cap, leaders}, ...],
                "outflow": [...]
            },
            "coins": {
                "inflow": [{asset_id, symbol, name, market_cap, change_24h, market_cap_change_usd, primary_sector, mcap_tier, rank}, ...],
                "outflow": [...]
            }
        }
    """
    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 确定日期（优先用 daily_diff_summary 的最新日期，确保一致性）
            if diff_date:
                target_date = diff_date
            else:
                cur.execute("SELECT max(diff_date) AS d FROM biz.daily_diff_summary")
                row = cur.fetchone()
                if not row or not row["d"]:
                    return {"ok": True, "metric_date": None, "sectors": {"inflow": [], "outflow": []},
                            "coins": {"inflow": [], "outflow": []}}
                latest = row["d"]
                if date_offset and date_offset > 0:
                    target_date = str(latest)
                    cur.execute(
                        "SELECT max(diff_date) AS d FROM biz.daily_diff_summary WHERE diff_date <= %s::DATE - %s * INTERVAL '1 day'",
                        (latest, date_offset),
                    )
                    offset_row = cur.fetchone()
                    if offset_row and offset_row["d"]:
                        target_date = str(offset_row["d"])
                else:
                    target_date = str(latest)

            result = {"ok": True, "metric_date": target_date}

            # ── 1. 赛道级：从 biz.sector_flow_daily 取 12 赛道 ──
            try:
                cur.execute("""
                    SELECT sector_key, sector_label, market_cap, mcap_change_1d_pct,
                           mcap_change_7d_pct, coin_count, composite_score
                    FROM biz.sector_flow_daily
                    WHERE metric_date = (
                        SELECT MAX(metric_date) FROM biz.sector_flow_daily
                        WHERE metric_date <= %s::DATE
                    )
                      AND sector_type = 'sector_12'
                    ORDER BY mcap_change_1d_pct DESC NULLS LAST
                """, (target_date,))
                all_sectors = [dict(r) for r in cur.fetchall()]

                # 每个赛道取领涨币 TOP3
                for s in all_sectors:
                    try:
                        cur.execute("""
                            SELECT a.canonical_symbol AS symbol, a.canonical_name AS name,
                                   q.market_cap, q.percent_change_24h, q.percent_change_7d
                            FROM biz.asset_sector s2
                            JOIN core.asset a ON s2.asset_id = a.asset_id
                            JOIN core.asset_source_map asm
                              ON a.asset_id = asm.asset_id AND asm.source_code = 'cmc'
                            JOIN (
                                SELECT DISTINCT ON (cmc_id) cmc_id, market_cap,
                                       percent_change_24h, percent_change_7d,
                                       quote_time::date as qdate
                                FROM src_cmc.cmc_asset_quote_snapshot
                                WHERE market_cap IS NOT NULL
                                  AND quote_time::date <= %s::DATE
                                ORDER BY cmc_id, quote_time DESC
                            ) q ON asm.source_asset_key::bigint = q.cmc_id
                            WHERE s2.sector = %s AND s2.is_primary = TRUE
                              AND q.market_cap >= 10000000
                            ORDER BY q.percent_change_24h DESC NULLS LAST
                            LIMIT 3
                        """, (target_date, s["sector_key"]))
                        s["leaders"] = [dict(r) for r in cur.fetchall()]
                    except Exception:
                        s["leaders"] = []

                inflow_sectors = [s for s in all_sectors if (s.get("mcap_change_1d_pct") or 0) > 0][:limit]
                outflow_sectors = list(reversed([s for s in all_sectors if (s.get("mcap_change_1d_pct") or 0) < 0]))[:limit]
                result["sectors"] = {"inflow": inflow_sectors, "outflow": outflow_sectors}
            except Exception:
                result["sectors"] = {"inflow": [], "outflow": []}

            # ── 2. 币种级：从 daily_diff_summary 的 market_cap_mover 取（按市值变动绝对值排序）──
            try:
                coin_params: list = [target_date]
                watchlist_join_coin = ""
                noise_filter_coin = ""
                if watchlist_only:
                    watchlist_join_coin = "JOIN biz.opportunity_watchlist w ON w.asset_id = d.asset_id"
                if filter_noise:
                    noise_filter_coin = (
                        " AND a.asset_type <> 'stablecoin'"
                        " AND NOT ("
                        "   a.created_at > NOW() - INTERVAL '7 days'"
                        "   AND COALESCE(a.market_cap_rank, 999999) > 200"
                        " )"
                    )
                coin_params.append(limit * 2)
                cur.execute(f"""
                    SELECT
                        d.asset_id,
                        a.canonical_symbol AS symbol,
                        a.canonical_name AS name,
                        a.market_cap_rank,
                        a.primary_sector,
                        d.metric_value,
                        d.metric_label,
                        d.rank,
                        d.direction,
                        d.detail_json
                    FROM biz.daily_diff_summary d
                    JOIN core.asset a ON a.asset_id = d.asset_id
                    {watchlist_join_coin}
                    WHERE d.diff_date = %s
                      AND d.category = 'market_cap_mover'
                      {noise_filter_coin}
                    ORDER BY d.rank
                    LIMIT %s
                """, tuple(coin_params))
                all_coins = [dict(r) for r in cur.fetchall()]

                inflow_coins = []
                outflow_coins = []
                for c in all_coins:
                    detail = c.get("detail_json") or {}
                    coin_data = {
                        "asset_id": c["asset_id"],
                        "symbol": c["symbol"],
                        "name": c["name"],
                        "market_cap_rank": c["market_cap_rank"],
                        "primary_sector": c["primary_sector"],
                        "metric_value": float(c["metric_value"]) if c["metric_value"] is not None else None,
                        "metric_label": c["metric_label"],
                        "rank": c["rank"],
                        "market_cap": detail.get("market_cap"),
                        "market_cap_change_usd": detail.get("market_cap_change_usd"),
                        "change_24h": detail.get("change_24h"),
                        "mcap_tier": detail.get("mcap_tier"),
                        "chain": detail.get("chain"),
                    }
                    if c["direction"] == "up":
                        inflow_coins.append(coin_data)
                    else:
                        outflow_coins.append(coin_data)

                result["coins"] = {
                    "inflow": inflow_coins[:limit],
                    "outflow": outflow_coins[:limit],
                }
            except Exception:
                result["coins"] = {"inflow": [], "outflow": []}

            return result


def get_diff_attribution(asset_id: int, diff_date: str | None = None,
                         date_offset: int = 0) -> dict:
    """异动归因：给定币种和日期，返回可能导致异动的原因。

    覆盖三类原因：
    1. catalysts — 近 7 天催化剂事件（币安公告、新闻等）
    2. unlocks — 近 3 天已解锁 + 未来 7 天即将解锁
    3. large_tx — 大额转账（如有数据，近 24h 单笔 > 100 万 USD）

    Args:
        asset_id: 资产 ID
        diff_date: 异动日期（YYYY-MM-DD），None 取最新
        date_offset: 相对最新日期的偏移天数，diff_date 为 None 时生效

    Returns:
        {ok, asset_id, symbol, diff_date, catalysts: [], unlocks: [], large_tx: []}
    """
    from datetime import datetime, timedelta

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 先拿 symbol 和日期
            cur.execute("SELECT canonical_symbol AS symbol FROM core.asset WHERE asset_id = %s", (asset_id,))
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "asset not found", "asset_id": asset_id}
            symbol = row["symbol"]

            if diff_date:
                target_date = diff_date
            else:
                cur.execute("SELECT max(diff_date) AS d FROM biz.daily_diff_summary")
                d_row = cur.fetchone()
                latest = d_row["d"] if d_row and d_row["d"] else datetime.now().date()
                if date_offset and date_offset > 0:
                    cur.execute(
                        "SELECT max(diff_date) AS d FROM biz.daily_diff_summary WHERE diff_date <= %s::DATE - %s * INTERVAL '1 day'",
                        (latest, date_offset),
                    )
                    offset_row = cur.fetchone()
                    if offset_row and offset_row["d"]:
                        target_date = str(offset_row["d"])
                    else:
                        target_date = str(latest)
                else:
                    target_date = str(latest)

            result = {
                "ok": True,
                "asset_id": asset_id,
                "symbol": symbol,
                "diff_date": target_date,
                "catalysts": [],
                "unlocks": [],
                "large_tx": [],
            }

            # ── 1. 催化剂事件：异动日期前后 3 天 ──
            try:
                cur.execute("""
                    SELECT
                        source_code,
                        title,
                        event_category,
                        event_subcategory,
                        published_at,
                        body_text,
                        source_article_code
                    FROM biz.asset_catalyst
                    WHERE asset_id = %s
                      AND published_at BETWEEN %s::DATE - INTERVAL '3 days'
                                           AND %s::DATE + INTERVAL '3 days'
                    ORDER BY published_at DESC
                    LIMIT 20
                """, (asset_id, target_date, target_date))
                rows = cur.fetchall()
                result["catalysts"] = [
                    {
                        "source": r["source_code"],
                        "title": r["title"],
                        "category": r["event_category"],
                        "subcategory": r["event_subcategory"],
                        "published_at": str(r["published_at"]) if r["published_at"] else None,
                        "summary": (r["body_text"] or "")[:200] if r["body_text"] else "",
                        "article_code": r["source_article_code"],
                    }
                    for r in rows
                ]
            except Exception:
                result["catalysts"] = []

            # ── 2. 解锁事件：近 3 天已解锁 + 未来 7 天即将解锁 ──
            try:
                cur.execute("""
                    SELECT
                        unlock_date,
                        unlock_value_usd,
                        unlock_pct_supply,
                        description
                    FROM biz.v_unlock_event_canonical
                    WHERE asset_id = %s
                      AND unlock_date BETWEEN %s::DATE - INTERVAL '3 days'
                                          AND %s::DATE + INTERVAL '7 days'
                    ORDER BY unlock_date ASC
                    LIMIT 20
                """, (asset_id, target_date, target_date))
                rows = cur.fetchall()
                result["unlocks"] = [
                    {
                        "unlock_date": str(r["unlock_date"]) if r["unlock_date"] else None,
                        "value_usd": float(r["unlock_value_usd"]) if r["unlock_value_usd"] is not None else None,
                        "pct_supply": float(r["unlock_pct_supply"]) if r["unlock_pct_supply"] is not None else None,
                        "description": r["description"],
                    }
                    for r in rows
                ]
            except Exception:
                result["unlocks"] = []

            # ── 3. 大额转账：暂不实现（需要专门的链上数据接入），返回空数组占个位
            # 后续有数据后可以从 onchain_holder_snapshot 或专门的大额转账表取
            result["large_tx"] = []

            return result


def get_cm_mvrv_dashboard() -> dict:
    """CM MVRV 多币分位仪表盘。读取 cm_onchain_percentile_full 最新日各币分位。
    返回 {ok, cm_mvrv: [{symbol, value, pct_full, extreme}]}。"""
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 先检查表结构，使用安全的列名
            cur.execute("""
                SELECT column_name 
                FROM information_schema.columns 
                WHERE table_schema='biz' 
                  AND table_name='cm_onchain_percentile_full'
                  AND column_name IN ('cap_mvrv_cur', 'mvrv_pct_full', 'mvrv')
            """)
            available_cols = {r['column_name'] for r in cur.fetchall()}
            
            # 根据可用列构建查询
            if 'cap_mvrv_cur' in available_cols:
                mvrv_col = 'p.cap_mvrv_cur'
                need_d_in_cte = False
            elif 'mvrv' in available_cols:
                mvrv_col = 'p.mvrv'
                need_d_in_cte = False
            else:
                # Fallback: 真 MVRV 在 cm_asset_onchain_daily.cap_mvrv_cur。
                # 历史 bug：曾用 cap_mrkt_cur_usd / sply_cur（= 价格 USD/币）充当 MVRV，
                # 导致 BTC 显示 49214.60 而非 0.995（CCKLINE-P1-1）。
                mvrv_col = "d.cap_mvrv_cur"
                need_d_in_cte = True
            
            if 'mvrv_pct_full' in available_cols:
                pct_col = 'p.mvrv_pct_full'
            else:
                pct_col = 'NULL'
            
            # CTE 内 JOIN 条件（fallback 需要 d 别名可见）
            cte_join = """
                JOIN biz.cm_asset_onchain_daily d
                    ON p.asset_id = d.asset_id AND p.metric_date = d.metric_date
            """ if need_d_in_cte else ""
            
            cur.execute(f"""
                WITH latest AS (
                    SELECT p.asset_id, p.metric_date,
                           {mvrv_col} AS cap_mvrv_cur,
                           {pct_col} AS mvrv_pct_full,
                           CASE
                               WHEN {pct_col} > 90 THEN 'HIGH'
                               WHEN {pct_col} < 10 THEN 'LOW'
                               ELSE 'NONE'
                           END AS extreme
                    FROM biz.cm_onchain_percentile_full p
                    {cte_join}
                    WHERE p.metric_date = (SELECT MAX(metric_date) FROM biz.cm_asset_onchain_daily)
                )
                SELECT l.asset_id, d2.cm_symbol, l.cap_mvrv_cur, l.mvrv_pct_full, l.extreme, l.metric_date
                FROM latest l
                JOIN biz.cm_asset_onchain_daily d2
                    ON l.asset_id = d2.asset_id AND l.metric_date = d2.metric_date
                WHERE l.mvrv_pct_full IS NOT NULL
                ORDER BY l.mvrv_pct_full DESC NULLS LAST
            """)
            rows = cur.fetchall()

    cm_mvrv = []
    metric_date = None
    for r in rows:
        if metric_date is None and r.get("metric_date"):
            metric_date = r["metric_date"].isoformat() if hasattr(r["metric_date"], "isoformat") else str(r["metric_date"])
        mvrv_val = float(r["cap_mvrv_cur"]) if r["cap_mvrv_cur"] is not None else None
        # 语义护栏：MVRV = 市值/已实现市值，正常 0~100；价格等异常量纲一律不输出
        if mvrv_val is not None and not (0 < mvrv_val < 100):
            mvrv_val = None
        cm_mvrv.append({
            "symbol": r["cm_symbol"],
            "value": mvrv_val,
            "pct_full": float(r["mvrv_pct_full"]) if r["mvrv_pct_full"] is not None else None,
            "extreme": r["extreme"] or "NONE",
        })

    return {"ok": True, "metric_date": metric_date, "cm_mvrv": cm_mvrv}


def get_cm_activity_dashboard() -> dict:
    """CM 链上活跃度仪表盘。读取 cm_onchain_percentile_full 最新日各币活跃度分位。
    返回 {ok, cm_activity: [{symbol, adr_pct, tx_pct, roi_30d, roi_1yr, roi_30d_pct, roi_1yr_pct, signals}]}。"""
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                WITH latest AS (
                    SELECT p.asset_id, p.metric_date,
                           p.adr_pct_full, p.tx_pct_full,
                           p.roi_30d_pct_full, p.roi_1yr_pct_full
                    FROM biz.cm_onchain_percentile_full p
                    WHERE p.metric_date = (SELECT MAX(metric_date) FROM biz.cm_asset_onchain_daily)
                )
                SELECT d.cm_symbol,
                       l.adr_pct_full, l.tx_pct_full,
                       l.roi_30d_pct_full, l.roi_1yr_pct_full,
                       d.adr_act_cnt, d.tx_tfr_cnt,
                       d.roi_30d, d.roi_1yr, l.metric_date
                FROM latest l
                JOIN biz.cm_asset_onchain_daily d
                    ON l.asset_id = d.asset_id AND l.metric_date = d.metric_date
                ORDER BY l.adr_pct_full DESC NULLS LAST
            """)
            rows = cur.fetchall()

    cm_activity = []
    for r in rows:
        adr_pct = float(r["adr_pct_full"]) if r["adr_pct_full"] is not None else None
        tx_pct = float(r["tx_pct_full"]) if r["tx_pct_full"] is not None else None
        roi_30d = float(r["roi_30d"]) if r["roi_30d"] is not None else None
        roi_1yr = float(r["roi_1yr"]) if r["roi_1yr"] is not None else None
        roi_30d_pct = float(r["roi_30d_pct_full"]) if r["roi_30d_pct_full"] is not None else None
        roi_1yr_pct = float(r["roi_1yr_pct_full"]) if r["roi_1yr_pct_full"] is not None else None

        # 信号规则
        signals = []
        if adr_pct is not None and adr_pct < 20:
            signals.append("活跃地址历史低位")
        if tx_pct is not None and tx_pct < 20:
            signals.append("交易数历史低位")
        if roi_30d is not None and roi_30d < 0:
            signals.append("近30日持币亏损")
        if roi_1yr_pct is not None and roi_1yr_pct > 80:
            signals.append("一年收益历史高位")
        if roi_1yr_pct is not None and roi_1yr_pct < 20:
            signals.append("一年收益历史低位")

        cm_activity.append({
            "symbol": r["cm_symbol"],
            "adr_pct": adr_pct,
            "tx_pct": tx_pct,
            "roi_30d": roi_30d,
            "roi_1yr": roi_1yr,
            "roi_30d_pct": roi_30d_pct,
            "roi_1yr_pct": roi_1yr_pct,
            "signals": signals,
        })

    metric_date = None
    if rows and rows[0].get("metric_date"):
        metric_date = rows[0]["metric_date"].isoformat() if hasattr(rows[0]["metric_date"], "isoformat") else str(rows[0]["metric_date"])

    return {"ok": True, "metric_date": metric_date, "cm_activity": cm_activity}


def get_cm_valuation_dashboard() -> dict:
    """CM 估值锚仪表盘。读取 cm_asset_onchain_daily 最新日各币市值/供应/价格 + 一致性校验。
    返回 {ok, cm_valuation: [{symbol, price_usd, market_cap, supply, market_cap_est, supply_ex, mvrv, cap_gap_pct, cap_consistency}]}。"""
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                SELECT cm_symbol, price_usd, cap_mrkt_cur_usd, sply_cur,
                       cap_mrkt_est_usd, sply_ex_usd, cap_mvrv_cur, metric_date
                FROM biz.cm_asset_onchain_daily
                WHERE metric_date = (SELECT MAX(metric_date) FROM biz.cm_asset_onchain_daily)
                ORDER BY cap_mrkt_cur_usd DESC NULLS LAST
            """)
            rows = cur.fetchall()

    cm_valuation = []
    for r in rows:
        price = float(r["price_usd"]) if r["price_usd"] is not None else None
        mcap = float(r["cap_mrkt_cur_usd"]) if r["cap_mrkt_cur_usd"] is not None else None
        supply = float(r["sply_cur"]) if r["sply_cur"] is not None else None
        mcap_est = float(r["cap_mrkt_est_usd"]) if r["cap_mrkt_est_usd"] is not None else None
        supply_ex = float(r["sply_ex_usd"]) if r["sply_ex_usd"] is not None else None
        mvrv = float(r["cap_mvrv_cur"]) if r["cap_mvrv_cur"] is not None else None

        # 一致性校验：implied_cap = price × supply
        cap_gap_pct = None
        cap_consistency = "unknown"
        if price is not None and supply is not None and supply > 0 and mcap is not None:
            implied_cap = price * supply
            if implied_cap > 0:
                cap_gap_pct = round((mcap - implied_cap) / implied_cap * 100, 2)
                cap_consistency = "ok" if abs(cap_gap_pct) <= 5 else "mismatch"

        cm_valuation.append({
            "symbol": r["cm_symbol"],
            "price_usd": price,
            "market_cap": mcap,
            "supply": supply,
            "market_cap_est": mcap_est,
            "supply_ex": supply_ex,
            "mvrv": mvrv,
            "cap_gap_pct": cap_gap_pct,
            "cap_consistency": cap_consistency,
        })

    metric_date = None
    if rows and rows[0].get("metric_date"):
        metric_date = rows[0]["metric_date"].isoformat() if hasattr(rows[0]["metric_date"], "isoformat") else str(rows[0]["metric_date"])

    return {"ok": True, "metric_date": metric_date, "cm_valuation": cm_valuation}


# ══════════════════════════════════════════════════════════════
# P1 链上历史极值（onchain_extremes / onchain_thermometer）
# ══════════════════════════════════════════════════════════════

ONCHAIN_METRIC_META = {
    "mvrv":      {"name": "MVRV 估值",       "unit": "倍",    "desc": "市值 / 已实现市值，衡量估值高低", "inverse": False},
    "adr_act":   {"name": "活跃地址数",      "unit": "个",    "desc": "每日活跃地址数，反映链上活跃度", "inverse": False},
    "tx_tfr":    {"name": "转账交易数",      "unit": "笔",    "desc": "每日转账交易笔数",                "inverse": False},
    "flow_in":   {"name": "交易所流入",      "unit": "USD",   "desc": "流入交易所的链上金额（潜在抛压）", "inverse": True},
    "flow_out":  {"name": "交易所流出",      "unit": "USD",   "desc": "流出交易所的链上金额（潜在惜售）", "inverse": False},
    "roi1yr":    {"name": "1 年 ROI",       "unit": "%",     "desc": "近 365 天持有收益率",              "inverse": False},
    "roi30d":    {"name": "30 天 ROI",      "unit": "%",     "desc": "近 30 天持有收益率",               "inverse": False},
}


def get_onchain_extremes(asset_id: int) -> dict:
    """单个币种的链上历史极值卡片数据。

    从 biz.cm_onchain_percentile（长表视图）读取最新日的所有指标：
    - 当前值
    - 全历史百分位（0-100）
    - 滚动 365 天百分位
    - 极值标记（HIGH / LOW / NONE）

    返回 {ok, metric_date, asset_id, symbol, name, metrics: [{metric, name, value, unit, pct_full, pct_roll_365d, flag, desc}], summary}
    """
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            # 1. 查最新日期（该币有数据的最近一天）
            cur.execute("""
                SELECT MAX(metric_date) AS latest_date
                FROM biz.cm_onchain_percentile
                WHERE asset_id = %s
            """, (asset_id,))
            date_row = cur.fetchone()
            if not date_row or not date_row["latest_date"]:
                return {"ok": False, "error": "该币种无链上历史数据（CoinMetrics 社区档未覆盖）"}

            latest_date = date_row["latest_date"]

            # 2. 查该币基本信息（兜底显示用）
            cur.execute("""
                SELECT canonical_symbol, canonical_name, cm_symbol
                FROM core.asset
                WHERE asset_id = %s
            """, (asset_id,))
            info_row = cur.fetchone()
            cm_symbol = info_row["cm_symbol"] if info_row else None
            canonical_symbol = info_row["canonical_symbol"] if info_row else None
            canonical_name = info_row["canonical_name"] if info_row else None

            # 3. 如果 asset_id 直接查不到数据，尝试按 cm_symbol 映射查
            cur.execute("""
                SELECT COUNT(*) AS cnt
                FROM biz.cm_onchain_percentile
                WHERE asset_id = %s AND metric_date = %s
            """, (asset_id, latest_date))
            has_direct = cur.fetchone()["cnt"] > 0

            query_asset_id = asset_id
            if not has_direct and cm_symbol:
                # 用 cm_symbol 找对应的 asset_id
                cur.execute("""
                    SELECT asset_id
                    FROM biz.cm_asset_onchain_daily
                    WHERE cm_symbol = %s
                    LIMIT 1
                """, (cm_symbol.lower(),))
                mapped = cur.fetchone()
                if mapped:
                    query_asset_id = mapped["asset_id"]
                    cur.execute("""
                        SELECT MAX(metric_date) AS latest_date
                        FROM biz.cm_onchain_percentile
                        WHERE asset_id = %s
                    """, (query_asset_id,))
                    new_date = cur.fetchone()
                    if new_date and new_date["latest_date"]:
                        latest_date = new_date["latest_date"]

            # 4. 查询该日所有指标的百分位
            cur.execute("""
                SELECT p.metric, p.value, p.pct_full, p.pct_roll_365d, p.flag_full
                FROM biz.cm_onchain_percentile p
                WHERE p.asset_id = %s
                  AND p.metric_date = %s
                ORDER BY p.metric
            """, (query_asset_id, latest_date))
            rows = cur.fetchall()

    if not rows:
        return {"ok": False, "error": "无链上百分位数据"}

    metrics = []
    high_count = 0
    low_count = 0
    for r in rows:
        metric = r["metric"]
        meta = ONCHAIN_METRIC_META.get(metric, {"name": metric, "unit": "", "desc": ""})
        value = float(r["value"]) if r["value"] is not None else None
        pct_full = float(r["pct_full"]) if r["pct_full"] is not None else None
        pct_roll = float(r["pct_roll_365d"]) if r["pct_roll_365d"] is not None else None
        flag = r["flag_full"] or "NONE"

        if flag == "HIGH":
            high_count += 1
        elif flag == "LOW":
            low_count += 1

        # 格式化 value
        value_display = None
        if value is not None:
            if meta["unit"] == "USD":
                if value >= 1e9:
                    value_display = f"{value/1e9:.2f}B"
                elif value >= 1e6:
                    value_display = f"{value/1e6:.2f}M"
                elif value >= 1e3:
                    value_display = f"{value/1e3:.2f}K"
                else:
                    value_display = f"{value:.2f}"
            elif meta["unit"] == "%":
                value_display = f"{value:.2f}"
            elif meta["unit"] == "倍":
                value_display = f"{value:.3f}"
            elif meta["unit"] == "个" or meta["unit"] == "笔":
                if value >= 1e6:
                    value_display = f"{value/1e6:.2f}M"
                elif value >= 1e3:
                    value_display = f"{value/1e3:.2f}K"
                else:
                    value_display = f"{value:,.0f}"
            else:
                value_display = f"{value:.4f}"

        metrics.append({
            "metric": metric,
            "name": meta["name"],
            "unit": meta["unit"],
            "desc": meta["desc"],
            "value": value,
            "value_display": value_display,
            "pct_full": pct_full,
            "pct_roll_365d": pct_roll,
            "flag": flag,
            "inverse": meta.get("inverse", False),
        })

    # 综合评估
    if high_count >= 3:
        summary = {
            "level": "overheated",
            "label": "链上过热",
            "icon": "🔥",
            "text": f"{high_count} 项指标处于历史高位，警惕回调风险"
        }
    elif low_count >= 3:
        summary = {
            "level": "cold",
            "label": "链上冰冻",
            "icon": "❄️",
            "text": f"{low_count} 项指标处于历史低位，可能是底部区域"
        }
    elif high_count >= 2:
        summary = {
            "level": "warm",
            "label": "偏热",
            "icon": "🌡️",
            "text": f"{high_count} 项指标偏高，关注估值压力"
        }
    elif low_count >= 2:
        summary = {
            "level": "cool",
            "label": "偏冷",
            "icon": "💧",
            "text": f"{low_count} 项指标偏低，关注左侧机会"
        }
    else:
        summary = {
            "level": "neutral",
            "label": "中性",
            "icon": "⚖️",
            "text": "链上指标大多处于历史中间区间"
        }

    return {
        "ok": True,
        "metric_date": latest_date.isoformat() if hasattr(latest_date, "isoformat") else str(latest_date),
        "asset_id": asset_id,
        "query_asset_id": query_asset_id,
        "symbol": cm_symbol or canonical_symbol,
        "name": canonical_name,
        "metrics": metrics,
        "summary": summary,
        "data_note": "CoinMetrics 社区档历史数据（冻结），用于历史极值参考，不代表实时状态"
    }


def get_onchain_thermometer(limit: int = 10) -> dict:
    """主流币链上估值温度计。

    从 biz.cm_onchain_percentile_full 宽表读取市值前 N 个币的核心指标百分位，
    计算综合温度（0-100），用于宏观看板快速扫描主流币估值冷热。

    综合温度 = 0.35 * mvrv_pct + 0.25 * roi_1yr_pct + 0.20 * adr_pct + 0.20 * tx_pct

    返回 {ok, metric_date, tokens: [{symbol, name, market_cap, temperature, level,
            mvrv_pct, roi_1yr_pct, adr_pct, tx_pct, mvrv_value, roi_1yr_value}]}
    """
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)

    with get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("""
                WITH latest AS (
                    SELECT p.asset_id, p.metric_date,
                           p.mvrv_pct_full,
                           p.roi_1yr_pct_full,
                           p.adr_pct_full,
                           p.tx_pct_full
                    FROM biz.cm_onchain_percentile_full p
                    WHERE p.metric_date = (
                        SELECT MAX(metric_date) FROM biz.cm_asset_onchain_daily
                    )
                )
                SELECT d.cm_symbol,
                       d.cap_mrkt_cur_usd AS market_cap,
                       d.cap_mvrv_cur AS mvrv_value,
                       d.roi_1yr AS roi_1yr_value,
                       d.adr_act_cnt AS adr_value,
                       d.tx_tfr_cnt AS tx_value,
                       l.mvrv_pct_full,
                       l.roi_1yr_pct_full,
                       l.adr_pct_full,
                       l.tx_pct_full,
                       l.metric_date
                FROM latest l
                JOIN biz.cm_asset_onchain_daily d
                    ON l.asset_id = d.asset_id AND l.metric_date = d.metric_date
                WHERE d.cap_mrkt_cur_usd IS NOT NULL
                ORDER BY d.cap_mrkt_cur_usd DESC
                LIMIT %s
            """, (limit,))
            rows = cur.fetchall()

    if not rows:
        return {"ok": False, "error": "无链上百分位数据"}

    tokens = []
    for r in rows:
        mvrv_pct = float(r["mvrv_pct_full"]) if r["mvrv_pct_full"] is not None else None
        roi_pct = float(r["roi_1yr_pct_full"]) if r["roi_1yr_pct_full"] is not None else None
        adr_pct = float(r["adr_pct_full"]) if r["adr_pct_full"] is not None else None
        tx_pct = float(r["tx_pct_full"]) if r["tx_pct_full"] is not None else None

        # 计算综合温度（权重：MVRV 35% / ROI-1Y 25% / 活跃地址 20% / 交易数 20%）
        parts = []
        weights = []
        if mvrv_pct is not None:
            parts.append(mvrv_pct * 0.35)
            weights.append(0.35)
        if roi_pct is not None:
            parts.append(roi_pct * 0.25)
            weights.append(0.25)
        if adr_pct is not None:
            parts.append(adr_pct * 0.20)
            weights.append(0.20)
        if tx_pct is not None:
            parts.append(tx_pct * 0.20)
            weights.append(0.20)

        temperature = None
        level = "unknown"
        if parts and sum(weights) > 0:
            temperature = round(sum(parts) / sum(weights), 1)
            if temperature >= 85:
                level = "extreme_hot"
            elif temperature >= 70:
                level = "hot"
            elif temperature >= 55:
                level = "warm"
            elif temperature >= 40:
                level = "neutral"
            elif temperature >= 20:
                level = "cool"
            else:
                level = "cold"

        mvrv_val = float(r["mvrv_value"]) if r["mvrv_value"] is not None else None
        roi_val = float(r["roi_1yr_value"]) if r["roi_1yr_value"] is not None else None
        mcap = float(r["market_cap"]) if r["market_cap"] is not None else None

        tokens.append({
            "symbol": r["cm_symbol"].upper() if r["cm_symbol"] else None,
            "market_cap": mcap,
            "market_cap_display": f"${mcap/1e9:.2f}B" if mcap and mcap >= 1e9 else (f"${mcap/1e6:.1f}M" if mcap else None),
            "temperature": temperature,
            "level": level,
            "mvrv_pct": mvrv_pct,
            "roi_1yr_pct": roi_pct,
            "adr_pct": adr_pct,
            "tx_pct": tx_pct,
            "mvrv_value": round(mvrv_val, 3) if mvrv_val is not None else None,
            "roi_1yr_value": round(roi_val, 2) if roi_val is not None else None,
        })

    metric_date = rows[0]["metric_date"]
    return {
        "ok": True,
        "metric_date": metric_date.isoformat() if hasattr(metric_date, "isoformat") else str(metric_date),
        "tokens": tokens,
        "data_note": "CoinMetrics 社区档历史数据（冻结），用于历史极值对比参考",
        "methodology": "综合温度 = MVRV 35% + 1年ROI 25% + 活跃地址 20% + 交易数 20%"
    }


# ══════════════════════════════════════════════════════════════
# P2-① 长尾轻量初筛（long_tail_screen）
# ══════════════════════════════════════════════════════════════

def get_long_tail_screen(limit: int = 50, min_score: float = 0) -> dict:
    """查询长尾初筛结果。返回 {ok, count, results: [...]}。"""
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT screen_id, asset_id, symbol, chain, screen_date,
                           holder_score, social_score, momentum_score,
                           composite_lowfi, mvrv_bonus, signals_json, created_at
                    FROM biz.long_tail_screen
                    WHERE composite_lowfi >= %s
                    ORDER BY composite_lowfi DESC
                    LIMIT %s
                """, (min_score, limit))
                rows = [dict(r) for r in cur.fetchall()]
        return {"ok": True, "count": len(rows), "results": rows}
    except Exception as e:
        return {"ok": False, "error": str(e), "results": []}


# ══════════════════════════════════════════════════════════════
# P1 机会观察列表（opportunity_watchlist）
# ══════════════════════════════════════════════════════════════

def _ensure_opportunity_watchlist_table(cur) -> None:
    """确保观察列表表存在。"""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS biz.opportunity_watchlist (
            watch_id SERIAL PRIMARY KEY,
            asset_id INTEGER NOT NULL,
            symbol TEXT,
            trigger_rule TEXT DEFAULT 'conviction_upgrade',
            added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_alerted_at TIMESTAMPTZ,
            alert_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE (asset_id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_opportunity_watchlist_asset_id
        ON biz.opportunity_watchlist(asset_id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_opportunity_watchlist_added_at
        ON biz.opportunity_watchlist(added_at DESC)
    """)


def toggle_opportunity_watch(asset_id: int, symbol: str | None = None) -> dict:
    """切换观察状态：已在表中就删除，不在就插入。返回当前状态。"""
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                _ensure_opportunity_watchlist_table(cur)
                cur.execute(
                    "SELECT watch_id FROM biz.opportunity_watchlist WHERE asset_id = %s",
                    (asset_id,),
                )
                row = cur.fetchone()
                if row:
                    cur.execute(
                        "DELETE FROM biz.opportunity_watchlist WHERE asset_id = %s",
                        (asset_id,),
                    )
                    watching = False
                else:
                    cur.execute("""
                        INSERT INTO biz.opportunity_watchlist (asset_id, symbol, trigger_rule)
                        VALUES (%s, %s, 'conviction_upgrade')
                        ON CONFLICT (asset_id) DO NOTHING
                    """, (asset_id, symbol or ""))
                    watching = True
                conn.commit()
        return {"ok": True, "watching": watching, "asset_id": asset_id}
    except Exception as e:
        return {"ok": False, "error": str(e), "asset_id": asset_id}


def list_opportunity_watchlist() -> dict:
    """返回当前观察列表。"""
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                _ensure_opportunity_watchlist_table(cur)
                cur.execute("""
                    SELECT watch_id, asset_id, symbol, trigger_rule, added_at,
                           last_alerted_at, alert_count
                    FROM biz.opportunity_watchlist
                    ORDER BY added_at DESC
                """)
                rows = [dict(r) for r in cur.fetchall()]
        return {"ok": True, "count": len(rows), "items": rows}
    except Exception as e:
        return {"ok": False, "error": str(e), "items": []}


def check_opportunity_watchlist_alerts(current_opportunities: list[dict]) -> dict:
    """检查观察列表中资产的 conviction 升级，返回应告警列表。

    规则：当前 opportunities 中 conviction_tier 为 HIGH/MED 且 asset_id 在 watchlist 中。
    """
    try:
        with get_db() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                _ensure_opportunity_watchlist_table(cur)
                cur.execute("""
                    SELECT asset_id, symbol, last_alerted_at, alert_count
                    FROM biz.opportunity_watchlist
                """)
                watched = {r["asset_id"]: dict(r) for r in cur.fetchall()}

        alerts = []
        for opp in current_opportunities or []:
            aid = opp.get("asset_id")
            tier = opp.get("conviction_tier")
            if aid is None or tier not in ("HIGH", "MED"):
                continue
            if aid not in watched:
                continue
            info = watched[aid]
            alerts.append({
                "asset_id": aid,
                "symbol": info.get("symbol") or opp.get("target"),
                "tier": tier,
                "conviction_score": opp.get("conviction_score"),
                "trigger_logic": opp.get("trigger_logic"),
            })

        # 更新告警时间/次数
        if alerts:
            with get_db() as conn:
                with conn.cursor() as cur:
                    for a in alerts:
                        cur.execute("""
                            UPDATE biz.opportunity_watchlist
                            SET last_alerted_at = NOW(), alert_count = alert_count + 1
                            WHERE asset_id = %s
                        """, (a["asset_id"],))
                    conn.commit()

        return {"ok": True, "alerts": alerts, "count": len(alerts)}
    except Exception as e:
        return {"ok": False, "error": str(e), "alerts": []}
