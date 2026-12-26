#!/usr/bin/env python3
"""回归测试：多源共识评分对 24h 极端涨幅做过热扣分（审计 2026-12-26）。

固定持有 T+7 实证（1010 个 contract+chain 精确匹配样本）：
  24h 涨幅 ≥50% 组均值 -16.00% / 中位 -14.75% / 胜率 34.6%（n=52），
  其余组均值 -0.08%~+2.05%。原 min(100, c_change+50) 把 +50%~+210% 截断满分，
  导致已暴涨票排到推荐榜前列；现 >+30% 递减、>+50% 逐级扣分。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cross_market

passed = 0
failed = 0


def check(cond, name, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name} {detail}")


def _tok(sym, chg, rank=100):
    return {
        "symbol": sym,
        "contract": "0x" + sym.lower().ljust(40, "0"),
        "chain": "ETH",
        "change_24h": chg,
        "volume_24h": 1_000_000.0,
        "price": 1.0,
        "market_cap": 100_000_000.0,
        "score": 50.0,  # Binance 侧固定中性分，隔离 CMC 涨幅项
        "cmc_rank": rank,
    }


b = {"AAA": _tok("AAA", 20), "BBB": _tok("BBB", 150), "CCC": _tok("CCC", 80)}
c = {"AAA": _tok("AAA", 20), "BBB": _tok("BBB", 150), "CCC": _tok("CCC", 80)}
res = {r["symbol"]: r for r in cross_market._compute_consensus(b, c, {})}

check(res["AAA"]["composite_score"] == 65.0,
      "≤+30% 涨幅保持旧口径 (c_rank 90*0.5 + chg 70*0.5 = 80, 综合 0.5*50+0.5*80=65)",
      f"got {res['AAA']['composite_score']}")
check(res["AAA"]["composite_score"] > res["CCC"]["composite_score"] > res["BBB"]["composite_score"],
      "过热惩罚单调：+20% > +80% > +150%",
      f"{res['AAA']['composite_score']} / {res['CCC']['composite_score']} / {res['BBB']['composite_score']}")
check(res["AAA"]["overheat"] is False and res["BBB"]["overheat"] is True,
      "overheat 标记正确（≥50% 为 True）",
      f"{res['AAA']['overheat']} / {res['BBB']['overheat']}")

print(f"\n{'=' * 46}\n通过 {passed}/{passed + failed}")
sys.exit(0 if failed == 0 else 1)
