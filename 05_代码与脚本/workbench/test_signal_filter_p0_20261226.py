"""P0-3 三道入列前闸门 —— 注入测试（工单 CCKLINE-P0-20261226）。

构造 ①2026-10-15 过期 Seed 融资事件 ②USD1/RLUSD 稳定币转入交易所
③AI 评语方向互斥，验证被过滤且 `biz.signal_filter_log` 可查。

运行: C:/python/python311/python.exe test_signal_filter_p0_20261226.py
"""
import os
import sys
from datetime import date

_here = os.path.dirname(os.path.abspath(__file__))
_src = os.path.abspath(os.path.join(_here, "..", "scripts", "src"))
for _p in (_here, _src):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import macro_market as MM  # noqa: E402
import ai_signal_analyzer as AI  # noqa: E402
from signal_filter_guard import (  # noqa: E402
    ai_verdict_conflict, filter_expired_opportunities, get_filter_log_summary, log_filter,
)

passed = 0
failed = 0


def check(cond, name, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [OK] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name} {detail}")


def _db_rows(stage, target=None, limit=20):
    from signal_filter_guard import _get_conn
    with _get_conn() as conn:
        with conn.cursor() as cur:
            if target:
                cur.execute(
                    "SELECT count(*), max(days_old), max(expire_days) FROM biz.signal_filter_log "
                    "WHERE stage=%s AND target=%s AND expire_days=3 "
                    "AND ts >= NOW() - interval '5 minutes'",
                    (stage, target),
                )
            else:
                cur.execute(
                    "SELECT count(*), max(days_old), max(expire_days) FROM biz.signal_filter_log "
                    "WHERE stage=%s AND ts >= NOW() - interval '5 minutes'",
                    (stage,),
                )
            return cur.fetchone()


print("=== 注入测试 1：过期融资事件（AERO / PONS 2026-10-15 Seed）===")
stale = [
    {"target": "AERO", "signal_type": "funding", "direction": "long",
     "event_date": "2026-10-15", "signal_date": "2026-10-15",
     "conviction_score": 77, "asset_id": 4608,
     "trigger_logic": "AERO Seed 轮融资落地 金额未披露（领投 unknown，2026-10-15）"},
    {"target": "PONS", "signal_type": "funding", "direction": "long",
     "event_date": "2026-10-15", "signal_date": "2026-10-15",
     "conviction_score": 77, "asset_id": 5797,
     "trigger_logic": "PONS Seed 轮融资落地 金额未披露（领投 unknown，2026-10-15）"},
]
log_filter("pre_entry_expired", "[注入测试] 过期融资事件", action="drop",
           signal_type="funding", target="AERO", event_date="2026-10-15",
           days_old=(date.today() - date(2026, 10, 15)).days, expire_days=3,
           detail={"injected_test": True})
_T = {"signal_horizon_map": MM.OPPORTUNITY_THRESHOLDS_DEFAULT["signal_horizon_map"]}
kept = filter_expired_opportunities(stale, MM._signal_horizon_info, _T)
check(len(kept) == 0, "过期融资信号被拦（0 条入列）", f"got {len(kept)}")
cnt, max_days, max_exp = _db_rows("pre_entry_expired", "AERO")
check(cnt >= 1 and max_days > 3 and max_exp == 3,
      "过滤日志可查 stage=pre_entry_expired / days_old>3 / expire_days=3",
      f"got {(cnt, max_days, max_exp)}")

fresh = [{"target": "FRESH", "signal_type": "funding", "direction": "long",
          "event_date": date.today().isoformat(), "conviction_score": 80}]
kept_fresh = filter_expired_opportunities(fresh, MM._signal_horizon_info, _T)
check(len(kept_fresh) == 1 and kept_fresh[0]["signal_date"] == date.today().isoformat(),
      "当日新鲜融资信号不被误杀")
_annotated = MM._annotate_horizon(
    {"target": "AERO", "signal_type": "funding", "signal_date": "2026-10-15",
     "event_date": "2026-10-15", "conviction_score": 77}, {})
check(_annotated["signal_date"] == "2026-10-15" and _annotated["days_old"] > 3,
      "_annotate_horizon 不覆盖真实事件日期",
      f"got signal_date={_annotated['signal_date']} days_old={_annotated['days_old']}")

print("=== 注入测试 2：稳定币转入交易所（USD1 / RLUSD）===")
whales = MM._recent_whale_flow_targets(hours=24, usd_min=1_000_000, limit=20)
stable_syms = {"USD1", "RLUSD", "USDT", "USDC", "DAI", "USDS", "FDUSD"}
hit = [w[1] for w in whales if str(w[1]).upper() in stable_syms]
check(len(hit) == 0, "近 24h 巨鲸榜不含稳定币", f"got {hit}")
cnt2, _, _ = _db_rows("pre_entry_stablecoin")
check(cnt2 >= 1, "过滤日志可查 stage=pre_entry_stablecoin", f"got {cnt2}")

print("=== 注入测试 3：AI 评语方向与信号互斥 ===")
cases = [
    ("AERO 融资 long vs AI neutral 暂不入池",
     {"direction": "neutral", "should_highlight": False,
      "reason_summary": "唯一亮点但属低位反弹而非趋势确立，暂不入池。"},
     "long", "should_highlight", True, "drop"),
    ("USD1 巨鲸 short vs AI neutral 非真抛压",
     {"direction": "neutral", "should_risk": False,
      "reason_summary": "本质多为申赎/做市回流，非真抛压；结论中性观望。"},
     "short", "should_risk", True, "drop"),
    ("反向冲突 long vs AI short",
     {"direction": "short", "should_highlight": False, "reason_summary": "偏空"},
     "long", "should_highlight", True, "drop"),
    ("同向未背书 short vs AI short should_risk=False",
     {"direction": "short", "should_risk": False, "reason_summary": "短期承压但建议等待"},
     "short", "should_risk", True, "downgrade"),
    ("AI 背书 long 不冲突",
     {"direction": "long", "should_highlight": True, "reason_summary": "共振向上"},
     "long", "should_highlight", False, ""),
    ("AI 报错不拦（只做减法）",
     {"error": "timeout"}, "long", "should_highlight", False, ""),
]
for name, ai_res, sig_dir, dkey, want_conflict, want_action in cases:
    c, a, r = ai_verdict_conflict(ai_res, sig_dir, dkey)
    check(c == want_conflict and a == want_action,
          name, f"got conflict={c} action={a} reason={r}")

# 端到端：ai_enrich_signals_v2 用受控 AI 结果，验证卡片被剔出且日志落库
_orig = AI.analyze_asset_v2
_ai_map = {
    4608: {"direction": "neutral", "should_highlight": False, "overall_score": 58,
           "reason_summary": "唯一触发为 10 月种子轮（已过时），暂不入池。"},
    7447: {"direction": "neutral", "should_risk": False, "overall_score": 43,
           "reason_summary": "稳定币转入交易所非真抛压，中性观望。"},
    9999: {"direction": "long", "should_highlight": True, "overall_score": 80,
           "reason_summary": "多维共振看多。"},
}
AI.analyze_asset_v2 = lambda aid, sigs: _ai_map.get(aid, {"error": "no fixture"})
try:
    sigs = [
        {"target": "AERO", "asset_id": 4608, "direction": "long", "signal_type": "funding",
         "conviction_score": 77, "conviction_tier": "MED"},
        {"target": "USD1", "asset_id": 7447, "direction": "short", "signal_type": "whale_flow",
         "conviction_score": 74, "conviction_tier": "MED"},
        {"target": "OK", "asset_id": 9999, "direction": "long", "signal_type": "catalyst",
         "conviction_score": 81, "conviction_tier": "HIGH"},
    ]
    out = AI.ai_enrich_signals_v2([dict(s) for s in sigs], direction="long", max_ai_review=10)
    targets = [s.get("target") for s in out]
    check(targets == ["OK"], "ai_enrich_signals_v2 剔出互斥卡、保留背书卡", f"got {targets}")
    cnt3, _, _ = _db_rows("ai_verdict_conflict")
    check(cnt3 >= 2, "过滤日志可查 stage=ai_verdict_conflict", f"got {cnt3}")
finally:
    AI.analyze_asset_v2 = _orig

summary = get_filter_log_summary(limit=5, days=1)
print(f"=== DB biz.signal_filter_log 总行数={summary['total']} / 近 1 天={summary['recent_total']} ===")
for row in summary["by_reason"][:5]:
    print(f"  {row['stage']} | {row['action']} | {row['count']} 条 | {row['reason'][:70]}")
print(f"\n结果: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
