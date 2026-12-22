#!/usr/bin/env python3
"""催化剂「幅度可预测性 vs 方向可预测性」只读实证（IS/OOS + Simpson 检验）。

背景（2026-12-22）：修复 hit_of 对 BTC 零超额的假阴性后，72h 方向命中率从
47.0% 修正到 50.73%——方向依旧是弱信号。本脚本回答真正有价值的问题：

  1. 哪些因子能稳定筛出「大波动」（而不是猜对方向）？
  2. 单因子与组合因子的幅度区分度在前/后半段（IS/OOS）是否稳定？
  3. 方向来源 A（现行 LLM 覆盖）/ B（纯默认方向）/ C（中性事件禁覆盖）
     是否真有差异？此前「impact 38.89% vs event_type 51.30%」的 12.4pp 差距
     是否只是时间/样本构成混杂（Simpson 悖论）？

全部为 DB 端聚合，只读、不落库、不拉取明细行（本机到 prod DB 链路拉明细极慢）。

用法：
    python analyze_catalyst_amplitude.py                # 可读报告
    python analyze_catalyst_amplitude.py --json         # 结构化 JSON
    python analyze_catalyst_amplitude.py --since 2026-09-01
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import psycopg  # noqa: E402

from crypto_research.config import get_settings  # noqa: E402

# 72h 相对 BTC 超额幅度分位阈值（2026-09 以来 L1 有效样本实测）
BIG13 = 13.36   # P90
BIG19 = 19.20   # P95
VALID = "o.data_tier = 'L1' AND o.excess_72h BETWEEN -100 AND 100"

# 与 collect_catalyst_outcome.EVENT_TYPE_DIRECTION 保持一致
DEFAULT_DIRECTION_SQL = """
    CASE COALESCE(ac.ai_event_type, ac.rule_event_type, 'other')
      WHEN 'listing' THEN 'bullish' WHEN 'airdrop' THEN 'bullish'
      WHEN 'partnership' THEN 'bullish' WHEN 'etf' THEN 'bullish'
      WHEN 'delisting' THEN 'bearish' WHEN 'tech_upgrade' THEN 'bearish'
      WHEN 'security' THEN 'bearish' WHEN 'unlock' THEN 'bearish'
      WHEN 'mint' THEN 'bearish'
      WHEN 'burn' THEN 'neutral' WHEN 'funding' THEN 'neutral'
      WHEN 'regulation' THEN 'neutral' WHEN 'market_update' THEN 'neutral'
      ELSE NULL END
"""

JOINS = """
    FROM biz.catalyst_outcome o
    JOIN biz.catalyst_grade g ON g.catalyst_id = o.catalyst_id
    JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
    LEFT JOIN biz.catalyst_impact ci
           ON ci.catalyst_id = o.catalyst_id AND ci.asset_id = o.asset_id
    LEFT JOIN biz.catalyst_signal cs
           ON cs.catalyst_id = o.catalyst_id AND cs.asset_id = o.asset_id
    LEFT JOIN biz.catalyst_resonance cr
           ON cr.catalyst_id = o.catalyst_id AND cr.asset_id = o.asset_id
"""

METRICS = f"""
    count(*) AS n,
    round(avg(abs(o.excess_72h))::numeric, 2) AS avg_abs72,
    round(100 * avg(CASE WHEN abs(o.excess_72h) >= {BIG13} THEN 1 ELSE 0 END)::numeric, 1) AS big13_pct,
    round(100 * avg(CASE WHEN abs(o.excess_72h) >= {BIG19} THEN 1 ELSE 0 END)::numeric, 1) AS big19_pct,
    round(avg(o.excess_72h)::numeric, 2) AS avg72,
    round(avg(o.hit_72h::int)::numeric, 4) AS hit72
"""

# 单因子分档：显式拆出 NULL 桶，避免 CASE ... ELSE 把 NULL 混进最高档
SINGLE_FACTORS = {
    "prelaunch_ret_24h": """CASE WHEN g.prelaunch_ret_24h IS NULL THEN 'NULL'
        WHEN g.prelaunch_ret_24h < -5 THEN '<-5'
        WHEN g.prelaunch_ret_24h < 0 THEN '-5..0'
        WHEN g.prelaunch_ret_24h < 5 THEN '0..5'
        WHEN g.prelaunch_ret_24h < 15 THEN '5..15' ELSE '>=15' END""",
    "resonance_score": """CASE WHEN cr.resonance_score IS NULL THEN 'NULL'
        WHEN cr.resonance_score < 40 THEN '0-39'
        WHEN cr.resonance_score < 55 THEN '40-54'
        WHEN cr.resonance_score < 70 THEN '55-69' ELSE '70-100' END""",
    "impact_strength": "COALESCE(ci.impact_strength, 'NULL')",
    "mcap_score": """CASE WHEN g.mcap_score IS NULL THEN 'NULL'
        WHEN g.mcap_score < 30 THEN '0-29'
        WHEN g.mcap_score < 60 THEN '30-59' ELSE '60-100' END""",
    "base_strength": """CASE WHEN g.base_strength IS NULL THEN 'NULL'
        WHEN g.base_strength < 40 THEN '0-39'
        WHEN g.base_strength < 55 THEN '40-54'
        WHEN g.base_strength < 70 THEN '55-69'
        WHEN g.base_strength < 85 THEN '70-84' ELSE '85-100' END""",
    "composite_score": """CASE WHEN cs.composite_score IS NULL THEN 'NULL'
        WHEN cs.composite_score < 40 THEN '0-39'
        WHEN cs.composite_score < 55 THEN '40-54'
        WHEN cs.composite_score < 70 THEN '55-69' ELSE '70-100' END""",
    "authority_score": """CASE WHEN g.authority_score IS NULL THEN 'NULL'
        WHEN g.authority_score < 40 THEN '0-39'
        WHEN g.authority_score < 60 THEN '40-59'
        WHEN g.authority_score < 80 THEN '60-79' ELSE '80-100' END""",
    "event_weight": """CASE WHEN g.event_weight IS NULL THEN 'NULL'
        WHEN g.event_weight < 30 THEN '0-29'
        WHEN g.event_weight < 50 THEN '30-49'
        WHEN g.event_weight < 70 THEN '50-69' ELSE '70-100' END""",
}

# 四个稳定幅度因子（0/1 计分）；命中率单调性不参与入选
AMP_SCORE_SQL = """
    (CASE WHEN g.mcap_score >= 60 THEN 1 ELSE 0 END) +
    (CASE WHEN ci.impact_strength = 'strong' THEN 1 ELSE 0 END) +
    (CASE WHEN cr.resonance_score >= 70 THEN 1 ELSE 0 END) +
    (CASE WHEN g.prelaunch_ret_24h >= 15 THEN 1 ELSE 0 END)
"""


def get_conn():
    settings = get_settings(require_database=True)
    return psycopg.connect(settings.database_url, connect_timeout=15,
                           options="-c lock_timeout=30000")


def rows_to_list(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def analyze(conn, since: str) -> dict:
    out: dict = {"since": since, "thresholds": {"big13": BIG13, "big19": BIG19}}
    with conn.cursor() as cur:
        # 1) 分位数
        cur.execute(f"""
            SELECT percentile_cont(ARRAY[0.5,0.75,0.9,0.95,0.99])
                     WITHIN GROUP (ORDER BY abs(o.excess_72h)) AS abs72_q,
                   percentile_cont(ARRAY[0.5,0.75,0.9,0.95,0.99])
                     WITHIN GROUP (ORDER BY o.max_gain_24h) AS mg24_q,
                   count(*) AS n
            FROM biz.catalyst_outcome o
            WHERE {VALID} AND o.base_time >= %s
        """, (since,))
        r = rows_to_list(cur)[0]
        out["quantiles"] = {
            "abs72": [round(x, 2) for x in r["abs72_q"]],
            "max_gain_24h": [round(x, 2) for x in r["mg24_q"]],
            "n": r["n"],
        }

        # 2) 单因子全期
        out["factors"] = {}
        for name, expr in SINGLE_FACTORS.items():
            cur.execute(f"SELECT {expr} AS bucket, {METRICS} {JOINS} "
                        f"WHERE {VALID} AND o.base_time >= %s GROUP BY 1 ORDER BY 1",
                        (since,))
            out["factors"][name] = rows_to_list(cur)

        # 3) 单因子 IS/OOS（四个强幅度因子）
        out["factors_is_oos"] = {}
        for name in ("prelaunch_ret_24h", "resonance_score", "impact_strength", "mcap_score"):
            expr = SINGLE_FACTORS[name]
            out["factors_is_oos"][name] = {}
            for period, cond in (("IS", " AND o.base_time < '2026-11-01'"),
                                 ("OOS", " AND o.base_time >= '2026-11-01'")):
                cur.execute(f"SELECT {expr} AS bucket, {METRICS} {JOINS} "
                            f"WHERE {VALID} AND o.base_time >= %s {cond} "
                            f"GROUP BY 1 ORDER BY 1", (since,))
                out["factors_is_oos"][name][period] = rows_to_list(cur)

        # 4) 方向来源 A/B/C 分时段对照
        cur.execute(f"""
            WITH base AS (
              SELECT CASE WHEN o.base_time < '2026-11-01' THEN 'IS' ELSE 'OOS' END AS period,
                     o.excess_72h, o.impact_direction,
                     {DEFAULT_DIRECTION_SQL} AS def_dir
              FROM biz.catalyst_outcome o
              JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
              WHERE {VALID} AND abs(o.excess_72h) >= 1e-9 AND o.base_time >= %s
            ), strat AS (
              SELECT period, excess_72h, s.strategy, s.dir
              FROM base
              CROSS JOIN LATERAL (VALUES
                ('A_current', impact_direction),
                ('B_default', def_dir),
                ('C_hybrid', CASE WHEN def_dir IS NULL THEN NULL ELSE impact_direction END)
              ) AS s(strategy, dir)
              WHERE s.dir IN ('bullish','bearish')
            )
            SELECT period, strategy, count(*) AS n,
                   round(avg(CASE WHEN (dir='bullish' AND excess_72h>0)
                                    OR (dir='bearish' AND excess_72h<0)
                                  THEN 1 ELSE 0 END)::numeric, 4) AS hit72,
                   round(avg(CASE WHEN dir='bullish' THEN excess_72h
                                  ELSE -excess_72h END)::numeric, 3) AS aligned72,
                   round(avg(abs(excess_72h))::numeric, 2) AS abs72
            FROM strat GROUP BY 1,2 ORDER BY 1,2
        """, (since,))
        out["direction_ab"] = rows_to_list(cur)

        # 5) Simpson 检验：同月内 direction_src 命中率
        cur.execute(f"""
            SELECT to_char(o.base_time, 'YYYY-MM') AS ym,
                   count(*) FILTER (WHERE o.direction_src='impact') AS n_impact,
                   round(avg(o.hit_72h::int) FILTER (WHERE o.direction_src='impact')::numeric, 4) AS hit_impact,
                   count(*) FILTER (WHERE o.direction_src='event_type') AS n_et,
                   round(avg(o.hit_72h::int) FILTER (WHERE o.direction_src='event_type')::numeric, 4) AS hit_et,
                   round(avg(o.excess_72h) FILTER (WHERE o.direction_src='impact')::numeric, 2) AS avg_impact,
                   round(avg(o.excess_72h) FILTER (WHERE o.direction_src='event_type')::numeric, 2) AS avg_et
            FROM biz.catalyst_outcome o
            WHERE {VALID} AND abs(o.excess_72h) >= 1e-9
              AND o.hit_72h IS NOT NULL AND o.base_time >= %s
            GROUP BY 1 ORDER BY 1
        """, (since,))
        out["simpson_by_month"] = rows_to_list(cur)

        # 6) amp_score 组合分层（IS/OOS）
        cur.execute(f"""
            WITH f AS (
              SELECT CASE WHEN o.base_time < '2026-11-01' THEN 'IS' ELSE 'OOS' END AS period,
                     o.excess_72h, o.hit_72h, {AMP_SCORE_SQL} AS amp_score
              {JOINS}
              WHERE {VALID} AND o.base_time >= %s
            )
            SELECT period, amp_score, count(*) AS n,
                   round(avg(abs(excess_72h))::numeric, 2) AS avg_abs72,
                   round(100 * avg(CASE WHEN abs(excess_72h) >= {BIG13} THEN 1 ELSE 0 END)::numeric, 1) AS big13_pct,
                   round(100 * avg(CASE WHEN abs(excess_72h) >= {BIG19} THEN 1 ELSE 0 END)::numeric, 1) AS big19_pct,
                   round(avg(excess_72h)::numeric, 2) AS avg72,
                   round(avg(hit_72h::int)::numeric, 4) AS hit72
            FROM f GROUP BY 1,2 ORDER BY 1,2
        """, (since,))
        out["amp_score_layers"] = rows_to_list(cur)

        # 7) 当前 open 池覆盖度
        cur.execute(f"""
            SELECT count(*) AS open_n,
                   count(*) FILTER (WHERE g.mcap_score >= 60) AS mcap60,
                   count(*) FILTER (WHERE ci.impact_strength = 'strong') AS strong,
                   count(*) FILTER (WHERE cr.resonance_score >= 70) AS res70,
                   count(*) FILTER (WHERE g.prelaunch_ret_24h >= 15) AS pre15,
                   count(*) FILTER (WHERE {AMP_SCORE_SQL} >= 3) AS amp_ge3
            FROM biz.catalyst_signal s
            JOIN biz.catalyst_grade g ON g.catalyst_id = s.catalyst_id
            LEFT JOIN biz.catalyst_impact ci
                   ON ci.catalyst_id = s.catalyst_id AND ci.asset_id = s.asset_id
            LEFT JOIN biz.catalyst_resonance cr
                   ON cr.catalyst_id = s.catalyst_id AND cr.asset_id = s.asset_id
            WHERE s.status = 'open'
        """)
        out["open_coverage"] = rows_to_list(cur)[0]
    return out


def fmt_rows(rows: list[dict]) -> str:
    if not rows:
        return "  (无数据)"
    cols = list(rows[0].keys())
    lines = ["  " + " | ".join(f"{c:<14}" for c in cols)]
    for r in rows:
        lines.append("  " + " | ".join(f"{str(r[c]):<14}" for c in cols))
    return "\n".join(lines)


def print_report(d: dict) -> None:
    q = d["quantiles"]
    print(f"== 幅度分位数 (since {d['since']}, n={q['n']}) ==")
    print(f"  |excess_72h| P50/75/90/95/99 = {q['abs72']}")
    print(f"  max_gain_24h P50/75/90/95/99 = {q['max_gain_24h']}")
    print("\n== 单因子分层（全期）==")
    for name, rows in d["factors"].items():
        print(f"-- {name} --")
        print(fmt_rows(rows))
    print("\n== 强幅度因子 IS/OOS 稳定性 ==")
    for name, periods in d["factors_is_oos"].items():
        print(f"-- {name} --")
        for p, rows in periods.items():
            print(f"  [{p}]")
            print(fmt_rows(rows))
    print("\n== 方向来源 A/B/C 分时段 ==")
    print(fmt_rows(d["direction_ab"]))
    print("\n== Simpson 检验：同月 direction_src 命中率 ==")
    print(fmt_rows(d["simpson_by_month"]))
    print("\n== amp_score 组合分层（IS/OOS）==")
    print(fmt_rows(d["amp_score_layers"]))
    print("\n== 当前 open 池幅度因子覆盖 ==")
    print(fmt_rows([d["open_coverage"]]))


def main() -> int:
    ap = argparse.ArgumentParser(description="催化剂幅度/方向可预测性只读实证")
    ap.add_argument("--since", default="2026-09-01", help="样本起始日期 YYYY-MM-DD")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()
    conn = get_conn()
    try:
        data = analyze(conn, args.since)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print_report(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
