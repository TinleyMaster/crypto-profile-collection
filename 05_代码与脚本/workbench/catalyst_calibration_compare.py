# -*- coding: utf-8 -*-
"""催化剂评分校准效果对比（只读、纯代码、零 LLM，可随时重跑）。

用途：输出「改动前 vs 改动后」的真实运行产出 + 同一样本公平重放对照，
供后期继续优化权重/阈值。所有重算与聚合下推 PostgreSQL，秒级完成。

口径
----
1. 真实运行对照：直接读 biz.catalyst_signal 实际入库的 tier/composite_score，
   按线上公式切换时点分成旧口径期 / 新口径期，比较 A/B/C 产出与空转天数。
2. 公平重放对照：把旧口径（权重 .25/.30/.15/.15/.15，A≥80/B≥60）与
   新口径（权重 .20/.10/.25/.15/.30，A≥62/B≥55）同时作用于同一批已结算
   信号（biz.catalyst_outcome.excess_72h 非空且 resolved），并复刻 d6 方向
   闸门与价格完整性闸门，得到同市场窗口、同 72h 持有期的收益对照。
3. 新口径上线后短期实盘：用 1h K 线自算已到期 24h 相对 BTC 超额收益
   （outcome 表因 14d 完整窗口结算滞后，暂未覆盖新口径信号），仅作方向参考。

用法：
    python catalyst_calibration_compare.py [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "src"))
from crypto_research.config import get_settings  # noqa: E402
import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

OLD_W = {"kind_strength": 0.25, "resonance": 0.30, "persistence": 0.15,
         "fundamental": 0.15, "technical": 0.15}
OLD_T = {"A": 80, "B": 60, "C": 40}
NEW_W = {"kind_strength": 0.20, "resonance": 0.10, "persistence": 0.25,
         "fundamental": 0.15, "technical": 0.30}
NEW_T = {"A": 62, "B": 55, "C": 40}

# 与 catalyst_rules.yaml 保持一致的维度映射
P_MAP = {"structural": 90, "one_off": 60, "decaying": 30}
F_MAP = {"pass": 85, "fail": 20, "unknown": 50}
T_MAP = {"up": 85, "range": 55, "down": 25, "unknown": 50}


def _score_expr(w: dict) -> str:
    """PostgreSQL 侧复刻 signal.py 的 composite_score 公式。"""
    return (
        f"LEAST(100, GREATEST(0, ROUND("
        f"COALESCE(s.base_strength,0)::numeric * {w['kind_strength']} + "
        f"COALESCE(s.resonance_score,0)::numeric * {w['resonance']} + "
        f"COALESCE(CASE s.persistence WHEN 'structural' THEN {P_MAP['structural']} "
        f"WHEN 'one_off' THEN {P_MAP['one_off']} WHEN 'decaying' THEN {P_MAP['decaying']} "
        f"ELSE 50 END,50)::numeric * {w['persistence']} + "
        f"(CASE WHEN s.fundamental_pass IS NULL THEN {F_MAP['unknown']} "
        f"WHEN s.fundamental_pass::text IN ('t','true','1','yes','pass') THEN {F_MAP['pass']} "
        f"ELSE {F_MAP['fail']} END)::numeric * {w['fundamental']} + "
        f"COALESCE(CASE s.technical_state WHEN 'up' THEN {T_MAP['up']} "
        f"WHEN 'range' THEN {T_MAP['range']} WHEN 'down' THEN {T_MAP['down']} "
        f"ELSE {T_MAP['unknown']} END,50)::numeric * {w['technical']}"
        f")::int))"
    )


OLD_EXPR = _score_expr(OLD_W)
NEW_EXPR = _score_expr(NEW_W)


def _tier_expr(score_expr: str, thr: dict, prefix: str) -> str:
    """PostgreSQL 侧复刻分数→档位 + d6 方向闸门 + 价格完整性闸门。"""
    base = (f"CASE WHEN {score_expr} >= {thr['A']} THEN 'A' "
            f"WHEN {score_expr} >= {thr['B']} THEN 'B' "
            f"WHEN {score_expr} >= {thr['C']} THEN 'C' ELSE NULL END")
    # 方向非 bullish/bearish → 封顶 C；价格不完整 → 封顶 C
    non_bull = "COALESCE(LOWER(TRIM(o.impact_direction)),'') NOT IN ('bullish','bearish')"
    bad_price = ("s.entry_price IS NULL OR s.stop_loss IS NULL OR s.take_profit IS NULL "
                 "OR s.entry_price <= 0 OR s.stop_loss <= 0 OR s.take_profit <= 0")
    return (f"CASE WHEN ({base}) IN ('A','B') AND (({non_bull}) OR ({bad_price})) "
            f"THEN 'C' ELSE {base} END AS {prefix}_tier, {score_expr} AS {prefix}_score")


def stats(vals):
    vals = [float(v) for v in vals if v is not None]
    if not vals:
        return {"n": 0, "mean": None, "median": None, "win": None}
    return {
        "n": len(vals),
        "mean": round(statistics.mean(vals), 2),
        "median": round(statistics.median(vals), 2),
        "win": round(100 * sum(1 for v in vals if v > 0) / len(vals), 1),
    }


def fetch_daily():
    """按日聚合真实入库 tier/分数 + 旧/新公式匹配率（返回 100 余行）。"""
    sql = f"""
    SELECT s.created_at::date AS d,
           count(*) AS total,
           count(*) FILTER (WHERE s.tier='A') AS a,
           count(*) FILTER (WHERE s.tier='B') AS b,
           count(*) FILTER (WHERE s.tier='C') AS c,
           round(avg(s.composite_score)::numeric,2) AS avg_score,
           count(*) FILTER (WHERE s.composite_score = {OLD_EXPR}) AS old_match,
           count(*) FILTER (WHERE s.composite_score = {NEW_EXPR}) AS new_match
    FROM biz.catalyst_signal s
    GROUP BY 1 ORDER BY 1
    """
    with psycopg.connect(get_settings().database_url, connect_timeout=15, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()


def fetch_replay(days: int | None = None):
    """同批已结算样本上重算旧/新档位与分数段，返回聚合行。"""
    cond = f"AND s.created_at >= now() - INTERVAL '{days} days'" if days else ""
    sql = f"""
    WITH scored AS (
      SELECT s.created_at::date AS d,
             o.excess_72h::float8 AS exc72,
             o.excess_24h::float8 AS exc24,
             {OLD_EXPR} AS old_score,
             {NEW_EXPR} AS new_score,
             {_tier_expr(OLD_EXPR, OLD_T, 'old')},
             {_tier_expr(NEW_EXPR, NEW_T, 'new')}
      FROM biz.catalyst_signal s
      JOIN biz.catalyst_outcome o ON o.signal_id = s.signal_id
      WHERE o.excess_72h IS NOT NULL AND o.outcome_state='resolved' {cond}
    )
    SELECT * FROM scored
    """
    with psycopg.connect(get_settings().database_url, connect_timeout=15, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()


def fetch_live_24h(switch_day: str):
    """新口径上线后已到期 24h 信号：用 1h K 线自算相对 BTC 超额。"""
    sw = datetime.fromisoformat(switch_day).replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    sql = f"""
    SELECT s.signal_id, s.created_at, s.asset_id, s.base_strength, s.resonance_score,
           s.persistence, s.fundamental_pass, s.technical_state, s.entry_price,
           s.stop_loss, s.take_profit, o.impact_direction,
           {OLD_EXPR} AS old_score,
           {NEW_EXPR} AS new_score,
           {_tier_expr(OLD_EXPR, OLD_T, 'old')},
           {_tier_expr(NEW_EXPR, NEW_T, 'new')}
    FROM biz.catalyst_signal s
    LEFT JOIN biz.catalyst_outcome o ON o.signal_id = s.signal_id
    WHERE s.created_at >= %s AND s.created_at + INTERVAL '24 hours' <= now()
    """
    with psycopg.connect(get_settings().database_url, connect_timeout=15, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (sw,))
            sigs = cur.fetchall()
            cur.execute("SELECT asset_id, canonical_symbol FROM core.asset WHERE canonical_symbol IS NOT NULL")
            id2sym = {r["asset_id"]: r["canonical_symbol"] for r in cur.fetchall()}
        needed = [(id2sym.get(r["asset_id"]) or "") + "USDT"
                  for r in sigs if r["created_at"]]
        needed = {p for p in needed if p != "USDT"} | {"BTCUSDT"}
        t0s = [r["created_at"].replace(minute=0, second=0, microsecond=0) for r in sigs]
        lo_t, hi_t = min(t0s), max(t0s) + timedelta(hours=24)
        with conn.cursor() as cur:
            cur.execute("SELECT symbol, open_time, close_px FROM biz.asset_klines "
                        "WHERE interval='1h' AND open_time >= %s AND open_time <= %s",
                        (lo_t, hi_t))
            kl = defaultdict(dict)
            for r in cur.fetchall():
                if r["symbol"] in needed:
                    kl[r["symbol"]][r["open_time"]] = float(r["close_px"])
    btc = kl.get("BTCUSDT", {})
    out = defaultdict(lambda: defaultdict(list))
    for r in sigs:
        sym = id2sym.get(r["asset_id"])
        series = kl.get((sym or "") + "USDT")
        if not series:
            continue
        t0 = r["created_at"].replace(minute=0, second=0, microsecond=0)
        t1 = t0 + timedelta(hours=24)
        p0, p1 = series.get(t0), series.get(t1)
        b0, b1 = btc.get(t0), btc.get(t1)
        if not (p0 and p1 and b0 and b1):
            continue
        exc = (p1 / p0 - 1) * 100 - (b1 / b0 - 1) * 100
        for c in ("old", "new"):
            if r[f"{c}_tier"]:
                out[c][r[f"{c}_tier"]].append(exc)
    return {c: {t: stats(v[t]) for t in ("A", "B", "C")} for c, v in out.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="输出 JSON 文件路径")
    args = ap.parse_args()

    cfg = yaml.safe_load((Path(__file__).resolve().parent / "catalyst" / "catalyst_rules.yaml").read_text(encoding="utf-8"))
    assert cfg["composite_score_weights"] == NEW_W, "catalyst_rules.yaml 权重已变更，请同步脚本常量"
    assert cfg["tier_thresholds"] == NEW_T, "catalyst_rules.yaml 阈值已变更，请同步脚本常量"

    daily = fetch_daily()
    days = [r["d"] for r in daily]
    # 取「末段连续 >80% 匹配新公式」的起始日（排除早期偶然重合）
    i = len(daily) - 1
    while i > 0 and daily[i]["new_match"] / max(1, daily[i]["total"]) > 0.80:
        i -= 1
    switch_day = days[i + 1].isoformat() if i + 1 < len(daily) else None
    print(f"[切换时点] 线上新公式稳定生效起始日：{switch_day}")
    print("[近10日公式匹配] 日期 | 旧公式% | 新公式% | 行数")
    for r in daily[-10:]:
        t = r["total"]
        print(f"  {r['d']} | {100*r['old_match']/t:5.1f}% | {100*r['new_match']/t:5.1f}% | {t}")

    # 1. 真实运行产出
    real = {}
    if switch_day:
        sw = datetime.fromisoformat(switch_day).date()
        for label, lo, hi in [
            ("旧口径·切换前14天", sw - timedelta(days=14), sw),
            ("新口径·切换后至今", sw, datetime.now(timezone.utc).date() + timedelta(days=1)),
        ]:
            sub = [r for r in daily if lo <= r["d"] < hi]
            ndays = len(sub)
            real[label] = {
                "天数": ndays,
                "总信号": sum(r["total"] for r in sub),
                "A": sum(r["a"] for r in sub), "B": sum(r["b"] for r in sub), "C": sum(r["c"] for r in sub),
                "A日均": round(sum(r["a"] for r in sub) / max(1, ndays), 2),
                "B日均": round(sum(r["b"] for r in sub) / max(1, ndays), 2),
                "A空转天数": sum(1 for r in sub if r["a"] == 0),
                "日均分": round(statistics.mean([r["avg_score"] for r in sub if r["avg_score"] is not None]), 2) if sub else None,
            }
    print("\n[真实运行产出]")
    for k, v in real.items():
        print(f"  {k}: {v}")

    # 2. 同一样本公平重放
    replay = {}
    for sname, days_arg in [("全量已结算", None), ("近30天已结算", 30)]:
        rows = fetch_replay(days_arg)
        out = {}
        for cname, pfx, edges in [
            ("旧口径", "old", [(40, 50), (50, 60), (60, 70), (70, 80), (80, 101)]),
            ("新口径", "new", [(40, 55), (55, 62), (62, 101)]),
        ]:
            by_t = {t: defaultdict(list) for t in ("A", "B", "C")}
            by_s = {f"{lo}-{hi-1}": [] for lo, hi in edges}
            for r in rows:
                t = r[f"{pfx}_tier"]
                if t:
                    by_t[t]["v"].append(r["exc72"])
                sc = r[f"{pfx}_score"]
                for lo, hi in edges:
                    if lo <= sc < hi:
                        by_s[f"{lo}-{hi-1}"].append(r["exc72"])
                        break
            out[cname] = {t: stats(by_t[t]["v"]) for t in ("A", "B", "C")}
            out[cname]["_score_buckets"] = {k: stats(v) for k, v in by_s.items()}
        replay[sname] = out
        print(f"\n[公平重放·{sname}] 同批样本 n={len(rows)}（72h 超额收益 %）")
        for cname in ("旧口径", "新口径"):
            print(f"  {cname}:")
            for t in ("A", "B", "C"):
                print(f"    {t}: {out[cname][t]}")
            print(f"    分数段: {out[cname]['_score_buckets']}")

    # 3. 新口径上线后 24h 实盘
    live = fetch_live_24h(switch_day) if switch_day else {}
    print("\n[新口径上线后 24h 实盘 · 1h K 线自算相对 BTC 超额]")
    for c in ("old", "new"):
        print(f"  {c}: {live.get(c)}")

    result = {"switch_day": switch_day, "real_run": real, "replay_72h": replay, "live_24h": live}
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"\n[JSON] {args.json}")
    return result


if __name__ == "__main__":
    main()
