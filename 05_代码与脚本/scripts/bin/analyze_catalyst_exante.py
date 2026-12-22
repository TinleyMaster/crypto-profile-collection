#!/usr/bin/env python3
"""催化剂「大行情事前可识别性」实证（只读，DB 端聚合）。

回答的问题：在信号生成时点（base_time = catalyst_signal.created_at）之前，
能否仅用当时可得的信息，提前识别后续 72h 容易出大行情（|excess_72h| >= P90）的事件？

口径纪律（防未来信息泄漏）：
  - 所有特征严格取自 base_time 之前的 biz.asset_market_daily（market_date < base_time::date）
    或事件自带的事前字段（mcap_score / prelaunch_ret_24h / impact_strength / event_type）。
  - biz.catalyst_resonance.resonance_score 用事件后 1h/4h/24h/72h 超额 + 量能 z-score，
    属事后共振确认，仅作对照组，绝不混入事前分。
  - IS = 2026-09~10 月，OOS = 2026-11~12 月；L1 + excess_72h BETWEEN -100 AND 100。
  - big13 = |excess_72h| >= 13.41%（P90），big19 = >= 19.26%（P95）。

用法：
    python analyze_catalyst_exante.py             # 打印可读报告
    python analyze_catalyst_exante.py --json      # 输出结构化 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "src"))

from crypto_research.config import get_settings  # noqa: E402
from crypto_research.db.conn import get_connection  # noqa: E402


def _rows(cur, sql: str) -> list[tuple]:
    cur.execute(sql)
    return cur.fetchall()


def _dicts(cur, sql: str) -> list[dict]:
    cur.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def main() -> int:
    ap = argparse.ArgumentParser(description="催化剂大行情事前可识别性实证")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    settings = get_settings(require_database=True)
    out: dict = {"elapsed_sec": None, "sections": {}}
    t0 = time.time()

    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE tmp_md ON COMMIT DROP AS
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
            cur.execute("CREATE INDEX ON tmp_md(asset_id, market_date DESC)")

            # 事前市场环境（严格早于 base_time）：BTC(asset_id=2) 前 30 日累计涨幅
            # >= +10% 牛市 / <= -10% 熊市 / 其余震荡，用于检验 pre2 跨 regime 是否失效
            cur.execute("""
                CREATE TEMP TABLE tmp_btc ON COMMIT DROP AS
                WITH d AS (
                  SELECT DISTINCT ON (market_date) market_date, price_usd
                  FROM biz.asset_market_daily
                  WHERE asset_id = 2 AND is_anomaly IS NOT TRUE
                  ORDER BY market_date, source_code
                ), lagged AS (
                  SELECT market_date, price_usd,
                         lag(price_usd, 30) OVER (ORDER BY market_date) AS px30
                  FROM d
                )
                SELECT market_date,
                       CASE WHEN price_usd IS NOT NULL AND px30 > 0
                            THEN (price_usd / px30 - 1) * 100 END AS btc_ret30,
                       CASE WHEN price_usd IS NOT NULL AND px30 > 0 THEN
                            CASE WHEN (price_usd / px30 - 1) * 100 >= 10 THEN 'bull'
                                 WHEN (price_usd / px30 - 1) * 100 <= -10 THEN 'bear'
                                 ELSE 'range' END END AS regime
                FROM lagged
            """)

            cur.execute("""
                CREATE TEMP TABLE tmp_base ON COMMIT DROP AS
                SELECT CASE WHEN o.base_time < '2026-11-01' THEN 'IS' ELSE 'OOS' END AS p,
                       to_char(o.base_time, 'YYYY-MM') AS ym,
                       o.outcome_id, o.asset_id, o.base_time, o.excess_72h, o.hit_72h,
                       g.mcap_score, g.prelaunch_ret_24h, ci.impact_strength,
                       cr.resonance_score,
                       COALESCE(ac.ai_event_type, ac.rule_event_type, 'other') AS et,
                       md.vol20, md.market_cap,
                       md.volume_24h / NULLIF(md.avgvol20, 0) AS vratio,
                       bt.regime
                FROM biz.catalyst_outcome o
                JOIN biz.catalyst_grade g ON g.catalyst_id = o.catalyst_id
                JOIN biz.asset_catalyst ac ON ac.catalyst_id = o.catalyst_id
                LEFT JOIN biz.catalyst_impact ci
                  ON ci.catalyst_id = o.catalyst_id AND ci.asset_id = o.asset_id
                LEFT JOIN biz.catalyst_resonance cr
                  ON cr.catalyst_id = o.catalyst_id AND cr.asset_id = o.asset_id
                LEFT JOIN LATERAL (
                  SELECT * FROM tmp_md
                  WHERE asset_id = o.asset_id AND market_date < o.base_time::date
                  ORDER BY market_date DESC LIMIT 1
                ) md ON TRUE
                LEFT JOIN LATERAL (
                  SELECT regime FROM tmp_btc
                  WHERE market_date < o.base_time::date
                  ORDER BY market_date DESC LIMIT 1
                ) bt ON TRUE
                WHERE o.data_tier = 'L1'
                  AND o.excess_72h BETWEEN -100 AND 100
                  AND o.base_time >= '2026-09-01'
            """)

            out["sections"]["sample"] = _dicts(cur, """
                SELECT p, count(*) AS n, count(vol20) AS with_md
                FROM tmp_base GROUP BY 1 ORDER BY 1
            """)

            def layer(expr: str, label: str, key: str) -> None:
                out["sections"][key] = _dicts(cur, f"""
                    SELECT p, {expr} AS bucket, count(*) AS n,
                           round(avg(abs(excess_72h))::numeric, 2) AS abs72,
                           round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                           round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                    FROM tmp_base GROUP BY 1,2 ORDER BY 1,2
                """)
                out["sections"][key + "_label"] = label

            layer("""CASE WHEN vol20 IS NULL THEN 'NULL' WHEN vol20<3 THEN '<3'
                          WHEN vol20<5 THEN '3-5' WHEN vol20<8 THEN '5-8' ELSE '>=8' END""",
                  "事件前20日日收益波动率 vol20", "vol20")
            layer("""CASE WHEN vratio IS NULL THEN 'NULL' WHEN vratio<0.8 THEN '<0.8'
                          WHEN vratio<1.5 THEN '0.8-1.5' WHEN vratio<3 THEN '1.5-3' ELSE '>=3' END""",
                  "事件前量比 vratio", "vratio")
            layer("""CASE WHEN market_cap IS NULL THEN 'NULL' WHEN market_cap<1e8 THEN '<1e8'
                          WHEN market_cap<1e9 THEN '1e8-1e9' WHEN market_cap<5e9 THEN '1e9-5e9'
                          ELSE '>=5e9' END""",
                  "事件前市值", "mcap")
            layer("""CASE WHEN prelaunch_ret_24h IS NULL THEN 'NULL'
                          WHEN abs(prelaunch_ret_24h)<3 THEN '<3'
                          WHEN abs(prelaunch_ret_24h)<8 THEN '3-8'
                          WHEN abs(prelaunch_ret_24h)<15 THEN '8-15' ELSE '>=15' END""",
                  "事件前24h涨跌幅绝对值", "prelaunch_abs")

            out["sections"]["pre2"] = _dicts(cur, """
                WITH f AS (
                  SELECT p, excess_72h,
                         (CASE WHEN vol20>=8 THEN 1 ELSE 0 END) +
                         (CASE WHEN vratio>=3 THEN 1 ELSE 0 END) AS s
                  FROM tmp_base)
                SELECT p, s, count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                       round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                FROM f GROUP BY 1,2 ORDER BY 1,2
            """)

            out["sections"]["pre4"] = _dicts(cur, """
                WITH f AS (
                  SELECT p, excess_72h,
                         (CASE WHEN vol20>=8 THEN 1 ELSE 0 END) +
                         (CASE WHEN vratio>=3 THEN 1 ELSE 0 END) +
                         (CASE WHEN market_cap<1e9 THEN 1 ELSE 0 END) +
                         (CASE WHEN abs(prelaunch_ret_24h)>=15 THEN 1 ELSE 0 END) AS s
                  FROM tmp_base)
                SELECT p, s, count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                       round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                FROM f GROUP BY 1,2 ORDER BY 1,2
            """)

            out["sections"]["exante_vs_expost"] = _dicts(cur, """
                WITH f AS (
                  SELECT p, excess_72h,
                         CASE WHEN vol20>=8 AND vratio>=3 THEN 'exante_pre2'
                              WHEN resonance_score>=70 THEN 'expost_res70'
                              ELSE 'other' END AS kind
                  FROM tmp_base)
                SELECT p, kind, count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13
                FROM f WHERE kind<>'other' GROUP BY 1,2 ORDER BY 1,2
            """)

            out["sections"]["open_coverage"] = _dicts(cur, """
                WITH o AS (
                  SELECT cs.catalyst_id, cs.asset_id, cs.tier,
                         md.vol20, md.volume_24h/NULLIF(md.avgvol20,0) AS vratio
                  FROM biz.catalyst_signal cs
                  LEFT JOIN LATERAL (
                    SELECT * FROM tmp_md
                    WHERE asset_id=cs.asset_id AND market_date < cs.created_at::date
                    ORDER BY market_date DESC LIMIT 1
                  ) md ON TRUE
                  WHERE cs.status='open'
                )
                SELECT COALESCE(tier,'ALL') AS tier, count(*) AS n,
                       count(*) FILTER (WHERE vol20>=8 AND vratio>=3) AS pre2_hit,
                       count(*) FILTER (WHERE vol20>=8) AS v8,
                       count(*) FILTER (WHERE vratio>=3) AS vr3
                FROM o GROUP BY GROUPING SETS ((tier), ()) ORDER BY 1 NULLS LAST
            """)

            out["sections"]["signal_lag"] = _dicts(cur, """
                SELECT round(percentile_cont(0.5) WITHIN GROUP
                  (ORDER BY extract(epoch FROM (cs.created_at - ac.published_at))/3600)::numeric,1) AS p50h,
                       round(percentile_cont(0.9) WITHIN GROUP
                  (ORDER BY extract(epoch FROM (cs.created_at - ac.published_at))/3600)::numeric,1) AS p90h
                FROM biz.catalyst_signal cs
                JOIN biz.asset_catalyst ac ON ac.catalyst_id=cs.catalyst_id
                WHERE cs.status='open'
            """)

            # P2 对照 1：单因子独立命中 vs 未命中，以及三者叠加
            out["sections"]["single_factors"] = _dicts(cur, """
                SELECT p, c.cond, c.hit AS matched, count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                       round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                FROM tmp_base
                CROSS JOIN LATERAL (VALUES
                    ('vol20>=8', vol20>=8),
                    ('vratio>=3', vratio>=3),
                    ('|prelaunch|>=15', abs(prelaunch_ret_24h)>=15),
                    ('triple_all3', vol20>=8 AND vratio>=3 AND abs(prelaunch_ret_24h)>=15)
                ) AS c(cond, hit)
                GROUP BY 1,2,3 ORDER BY 1,2,3 DESC
            """)

            # P2 对照 2：市值分层交叉验证（小市值组 pre2 稳定性）
            out["sections"]["mcap_cross"] = _dicts(cur, """
                SELECT p,
                       CASE WHEN market_cap<1e9 THEN 'small<1B'
                            WHEN market_cap>=1e9 THEN 'large>=1B' ELSE 'NULL' END AS mcap_group,
                       (CASE WHEN vol20>=8 THEN 1 ELSE 0 END) +
                       (CASE WHEN vratio>=3 THEN 1 ELSE 0 END) AS pre2,
                       count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                       round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                FROM tmp_base GROUP BY 1,2,3 ORDER BY 1,2,3
            """)

            # P2 对照 3：分市场环境切片（BTC 前 30 日涨幅定义牛/震荡/熊，严格事前）
            out["sections"]["regime_slice"] = _dicts(cur, """
                SELECT p, COALESCE(regime,'NULL') AS regime,
                       CASE WHEN vol20>=8 AND vratio>=3 THEN 2 ELSE 0 END AS pre2_hi,
                       count(*) AS n,
                       round(avg(abs(excess_72h))::numeric,2) AS abs72,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13,
                       round(100*avg(CASE WHEN abs(excess_72h)>=19.26 THEN 1 ELSE 0 END)::numeric,1) AS big19
                FROM tmp_base GROUP BY 1,2,3 ORDER BY 1,2,3
            """)

            # P2 对照 4：按月样本外衰减评估
            monthly = _dicts(cur, """
                SELECT ym, count(*) AS n,
                       count(*) FILTER (WHERE vol20>=8 AND vratio>=3) AS n_pre2,
                       round(100*avg(CASE WHEN abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)::numeric,1) AS big13_all,
                       round(100*avg(CASE WHEN vol20>=8 AND vratio>=3 AND abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)
                            FILTER (WHERE vol20>=8 AND vratio>=3)::numeric,1) AS big13_pre2,
                       round(100*avg(CASE WHEN NOT (vol20>=8 AND vratio>=3) AND abs(excess_72h)>=13.41 THEN 1 ELSE 0 END)
                            FILTER (WHERE NOT (vol20>=8 AND vratio>=3))::numeric,1) AS big13_rest
                FROM tmp_base GROUP BY 1 ORDER BY 1
            """)
            for m in monthly:
                m["lift"] = (round(float(m["big13_pre2"]) / float(m["big13_rest"]), 2)
                             if m["big13_pre2"] is not None and m["big13_rest"] not in (None, 0) else None)
            out["sections"]["oos_decay"] = monthly

    out["elapsed_sec"] = round(time.time() - t0, 2)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0

    print("=" * 72)
    print("催化剂大行情事前可识别性实证（只读 / DB 端聚合 / 无未来信息）")
    print("=" * 72)
    print("样本:", out["sections"]["sample"], " 耗时:", out["elapsed_sec"], "s")
    for key in ("vol20", "vratio", "mcap", "prelaunch_abs"):
        print("\n---", out["sections"][key + "_label"], "---")
        for r in out["sections"][key]:
            print(" ", r["p"], r["bucket"], "n=", r["n"], "abs=", r["abs72"],
                  "big13=", r["big13"], "big19=", r["big19"])
    for key, title in (("pre2", "纯事前 2 因子 vol20>=8 + vratio>=3"),
                       ("pre4", "纯事前 4 因子"),
                       ("exante_vs_expost", "事前2因子 vs 事后共振>=70"),
                       ("open_coverage", "open 池覆盖与 tier 交集"),
                       ("signal_lag", "信号生成滞后 published_at"),
                       ("single_factors", "P2 单因子独立命中 vs 未命中 / 三者叠加"),
                       ("mcap_cross", "P2 市值分层交叉验证"),
                       ("regime_slice", "P2 分市场环境切片（BTC 前30日，事前）"),
                       ("oos_decay", "P2 按月样本外衰减评估")):
        print("\n---", title, "---")
        for r in out["sections"][key]:
            print(" ", r)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
