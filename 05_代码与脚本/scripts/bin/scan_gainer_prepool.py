#!/usr/bin/env python3
"""涨幅榜 · 候选池预筛扫描（旁路观察，不落信号/不告警/不下单）。

用户方案（2026-12-02，按杠杆排序第①项）
-----------------------------------------------------------------
  把「前置信号」改造成候选池预筛：扫描器每 30min 全市场扫一遍，凡满足
      chg24 ∈ [10%, 30%) + 1h 量比 ≥ 3 + 收盘破前 4h 高点
  的币写进 biz.gainer_prepool（**不落 scan_gainer_signal、不告警、不下单**）。
  池内币继续走现有 A/B 档事件检测，触发后再走全套闸门下单——实盘口径零改动、
  回测基准零破坏。收益：压低每 30min 全市场扫描的漏检率，扩大 A 档母池。

与现有 pre_pool_gate 的关系
-----------------------------------------------------------------
  execute_gainers_v2.pre_pool_gate 是「事后闸门」（先有 A 档信号再回看前 24h），
  阈值 chg24∈[15%,30%)。本脚本是「事前预筛」，口径按用户截图下界放宽到 10%，
  且上界 30% 一致。两者独立：本表只供观察/日报，执行器不读它。

口径（严格镜像 scan_gainers_v2.EVENT_SQL）
-----------------------------------------------------------------
  * 数据源 biz.asset_klines interval='1h' 的最后一根【已收盘】bar。
  * chg24 = 命中 bar 收盘 ÷ 24h 前最近 bar 收盘 − 1（回看上限 36h，容忍缺 bar）。
  * vr = 命中 bar quote_vol ÷ 前 20 根 1h 均量。
  * 破前 4h 高点 = close > max(high_px of 前 4 根)。
  * 幂等：PRIMARY KEY (symbol, bar_ts)，ON CONFLICT DO NOTHING，保留首次命中。

用法
-----------------------------------------------------------------
    python bin/scan_gainer_prepool.py --apply          # 落库（默认 dry-run）
    python bin/scan_gainer_prepool.py                   # dry-run 只打印
    python bin/scan_gainer_prepool.py --apply --lookback-days 5
    python bin/scan_gainer_prepool.py --selftest        # 纯本地自检（不连库）
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

# ── 候选池阈值（单一事实来源；日报读同一组常量）──────────────────
PREPOOL_CHG24_LO = 10.0       # chg24 下界（百分数）——用户截图
PREPOOL_CHG24_HI = 30.0       # 上界（不含）
PREPOOL_VR_MIN = 3.0          # 1h 量比下限
PREPOOL_BREAK_H = 4           # 破前 N 小时高点
PREPOOL_LOOKBACK_DAYS = 5     # K 线回看天数（覆盖 20 根均量 + 36h chg24 回看）

# 命中 SQL：镜像 scan_gainers_v2.EVENT_SQL，条件换成熟池形态（不带事件 chg1h≥3% 门槛）
HIT_SQL = """
WITH kl AS (
    SELECT symbol, open_time, close_px, high_px, quote_vol,
           AVG(quote_vol) OVER (PARTITION BY symbol ORDER BY open_time
               ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS avg20,
           MAX(high_px) OVER (PARTITION BY symbol ORDER BY open_time
               ROWS BETWEEN %(break_h)s PRECEDING AND 1 PRECEDING) AS hi_prev
    FROM biz.asset_klines
    WHERE interval = '1h' AND open_px > 0 AND close_px > 0 AND high_px > 0
      AND open_time >= date_trunc('hour', NOW()) - (%(lookback_days)s * INTERVAL '1 day')
),
lastc AS (
    SELECT symbol, MAX(open_time) AS eo
    FROM kl WHERE open_time < date_trunc('hour', NOW())
    GROUP BY symbol
),
cand AS (
    SELECT k.symbol, k.open_time AS eo, k.close_px, k.quote_vol,
           k.quote_vol / NULLIF(k.avg20, 0) AS vr,
           k.hi_prev
    FROM kl k
    JOIN lastc l ON l.symbol = k.symbol AND l.eo = k.open_time
    WHERE k.avg20 > 0
      AND k.quote_vol / NULLIF(k.avg20, 0) >= %(vr_min)s
      AND k.hi_prev IS NOT NULL
      AND k.close_px > k.hi_prev
),
dchg AS (
    SELECT DISTINCT ON (c.symbol, c.eo)
           c.symbol, c.eo, c.close_px / p.close_px - 1 AS chg24
    FROM cand c
    JOIN biz.asset_klines p
      ON p.symbol = c.symbol AND p.interval = '1h' AND p.close_px > 0
     AND p.open_time <= c.eo - INTERVAL '24 hours'
     AND p.open_time >  c.eo - INTERVAL '36 hours'
    ORDER BY c.symbol, c.eo, p.open_time DESC
)
SELECT c.symbol, c.eo, c.close_px, d.chg24, c.vr, c.hi_prev, c.quote_vol
FROM cand c
JOIN dchg d ON d.symbol = c.symbol AND d.eo = c.eo
WHERE d.chg24 >= %(lo)s AND d.chg24 < %(hi)s
ORDER BY c.symbol
"""


def get_params(lookback_days: int) -> dict:
    return {
        "break_h": PREPOOL_BREAK_H,
        "lookback_days": lookback_days,
        "vr_min": PREPOOL_VR_MIN,
        "lo": PREPOOL_CHG24_LO / 100.0,
        "hi": PREPOOL_CHG24_HI / 100.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="涨幅榜候选池预筛（旁路，不下单）")
    ap.add_argument("--apply", action="store_true", help="落库（默认 dry-run）")
    ap.add_argument("--lookback-days", type=int, default=PREPOOL_LOOKBACK_DAYS)
    ap.add_argument("--selftest", action="store_true", help="纯本地自检，不连库")
    args = ap.parse_args()

    if args.selftest:
        p = get_params(args.lookback_days)
        assert p["lo"] == 0.1 and p["hi"] == 0.3 and p["vr_min"] == 3.0 and p["break_h"] == 4
        assert all(k in HIT_SQL for k in p), "SQL 占位符与参数不匹配"
        print(f"[prepool-selftest] 阈值 chg24∈[{p['lo']:.0%},{p['hi']:.0%}) "
              f"vr≥{p['vr_min']} 破前{p['break_h']}h高点；SQL 占位符齐全；未连库")
        return 0

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)
    params = get_params(args.lookback_days)
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(HIT_SQL, params)
            hits = cur.fetchall()
            ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
            print(f"[prepool] {ts} 命中 {len(hits)} 币 "
                  f"(chg24∈[{PREPOOL_CHG24_LO:g}%,{PREPOOL_CHG24_HI:g}%) "
                  f"vr≥{PREPOOL_VR_MIN} 破前{PREPOOL_BREAK_H}h高点)")
            for sym, eo, close, chg24, vr, hi_prev, qv in hits[:40]:
                print(f"  {sym:<14} chg24={chg24*100:+6.2f}% vr={vr:5.1f} "
                      f"close={float(close):.4f} > hi4={float(hi_prev):.4f} "
                      f"vol=${float(qv)/1e6:.1f}M @ {eo}")
            if not args.apply:
                print("[prepool] dry-run，未落库（--apply 才写）")
                return 0
            ins = 0
            for sym, eo, close, chg24, vr, hi_prev, qv in hits:
                cur.execute(
                    "INSERT INTO biz.gainer_prepool "
                    "(symbol, bar_ts, close_px, chg_24h_pct, vr_1h, high_4h_prev, quote_vol) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (symbol, bar_ts) DO NOTHING",
                    (sym, eo, close, round(float(chg24) * 100, 4), round(float(vr), 4),
                     hi_prev, qv),
                )
                ins += cur.rowcount
        conn.commit()
    print(f"[prepool] 落库 {ins} 条新命中（重复 bar 跳过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
