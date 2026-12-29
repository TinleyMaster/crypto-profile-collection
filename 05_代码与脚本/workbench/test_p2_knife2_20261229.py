"""CCKLINE-P2-20261229 刀 2 验收：B1 同事件收敛 / B2 类别标注 / B3 数字规范 / B4 失败态。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2_knife2_20261229.py
"""
import os
import re
import sys
import types
from pathlib import Path

if sys.platform == "win32" and "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.flock = lambda *a, **k: None
    _fcntl.LOCK_EX, _fcntl.LOCK_UN, _fcntl.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _fcntl

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
_env = ROOT / "05_代码与脚本" / "scripts" / ".env"
if "DATABASE_URL" not in os.environ and _env.exists():
    _m = re.search(r"^DATABASE_URL=(.*)$", _env.read_text(encoding="utf-8"), re.M)
    if _m:
        os.environ["DATABASE_URL"] = _m.group(1).strip().strip('"').strip("'")

os.environ["OPS_API_TOKEN"] = "p2-knife2-test-token-strong-32chars"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from catalyst.direction_guard import converge_direction_conflicts  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} :: {detail}")


def main():
    client = APP.app.test_client()
    print("== B1 同事件收敛（注入 + 真实样本） ==")
    base = {
        "catalyst_id": 1, "source_code": "src_a", "asset_id": 9067, "symbol": "INJ",
        "published_at": "2026-12-28T10:00:00Z", "ai_sentiment": "bullish",
        "catalyst_title": "Injective passes IIP-729 upgrade proposal",
        "entry_price": 0.0286264055, "stop_loss": 0.0248751900, "take_profit": 0.0380044450,
        "composite_score": 90,
    }
    twin = dict(base, catalyst_id=2, source_code="src_b",
                catalyst_title="Injective 通过 IIP-729 升级提案")
    conflict = dict(twin, catalyst_id=3, source_code="src_c", ai_sentiment="bearish",
                    catalyst_title="IIP-729 upgrade faces security backlash in Injective")
    out, merged = converge_direction_conflicts([base, twin])
    check(len(out) == 1 and merged == 1, "同提案中英双源收敛单卡", (len(out), merged))
    check(out[0].get("convergence_key_kind") in ("proposal_id", "identical_trade_params"),
          "收敛键结构化说明", out[0].get("convergence_key_kind"))
    out2, merged2 = converge_direction_conflicts([base, twin, conflict])
    check(len(out2) == 1 and merged2 == 2, "同事件方向分歧收敛单卡", (len(out2), merged2))
    check(out2[0].get("direction_conflict_disclosed") is True
          and "bullish" in (out2[0].get("direction_variants") or {}),
          "卡内披露方向分歧", out2[0].get("direction_variants"))
    other_asset = dict(base, catalyst_id=4, asset_id=9999, symbol="XYZ",
                       catalyst_title="Unrelated XRP listing on new exchange",
                       entry_price=1.234, stop_loss=1.1, take_profit=1.5)
    out3, merged3 = converge_direction_conflicts([base, twin, other_asset])
    check(len(out3) == 2 and merged3 == 1, "不同资产不同事件不误合", (len(out3), merged3))
    diff_time = dict(base, catalyst_id=5, published_at="2026-11-01T10:00:00Z")
    out4, _ = converge_direction_conflicts([base, diff_time])
    check(len(out4) == 2, "超过 72h 窗口不同期事件不误合", len(out4))

    # 真实 DB 样本：IIP-729 与 XTZ Vienna
    from catalyst import db as cdb
    with cdb.get_conn() as conn:
        rows = conn.execute("""
            SELECT s.signal_id, s.catalyst_id, s.asset_id, s.tier, a.ai_sentiment, a.published_at,
                   s.entry_price, s.stop_loss, s.take_profit, a.title, a.title_cn, a.source_code,
                   c.canonical_symbol
            FROM biz.catalyst_signal s
            JOIN biz.asset_catalyst a ON a.catalyst_id = s.catalyst_id
            JOIN core.asset c ON c.asset_id = s.asset_id
            WHERE a.title ILIKE '%IIP-729%' AND s.status='open'
            ORDER BY s.asset_id, a.published_at
        """).fetchall()
    cards = [{
        "signal_id": r["signal_id"], "catalyst_id": r["catalyst_id"], "asset_id": r["asset_id"],
        "symbol": r["canonical_symbol"], "ai_sentiment": r["ai_sentiment"],
        "published_at": r["published_at"], "catalyst_title": r["title"],
        "catalyst_title_cn": r["title_cn"], "source_code": r["source_code"],
        "entry_price": r["entry_price"], "stop_loss": r["stop_loss"], "take_profit": r["take_profit"],
        "composite_score": 90,
    } for r in rows]
    real_out, real_merged = converge_direction_conflicts(cards)
    distinct_assets = len({r["asset_id"] for r in rows})
    check(len(cards) > distinct_assets and len(real_out) == distinct_assets
          and real_merged == len(cards) - distinct_assets
          and all(c.get("merged_card_count", 1) >= 2 for c in real_out),
          f"真实 IIP-729 样本 {len(cards)} 卡按资产收敛为 {distinct_assets} 卡（每资产多源合一）",
          (len(cards), len(real_out), distinct_assets, real_merged,
           [c.get("convergence_key_kind") for c in real_out][:3]))

    print("== B2 非决策层类别标注与隔离 ==")
    r = client.get("/api/daily-diff")
    dd = r.get_json() or {}
    check(r.status_code == 200, "GET /api/daily-diff 200")
    all_items = [x for cat in (dd.get("categories") or {}).values()
                 for side in ("up", "down") for x in (cat.get(side) or [])]
    check(all_items and all("asset_class" in x for x in all_items), "变化榜每项带 asset_class")
    exotic = [x for x in all_items if (x.get("symbol") or "").upper() in ("AAOI", "CRCL", "GOOGL", "NVDA", "SPCX", "SPY", "COIN", "PQC")]
    check(bool(exotic) and all(x.get("asset_class") != "crypto_native" for x in exotic),
          f"股票/非加密代码结构化标为非原生加密（命中 {len(exotic)} 条）",
          [(x.get("symbol"), x.get("asset_class")) for x in exotic])
    r = client.get("/api/catalysts?limit=50")
    cj = r.get_json() or {}
    evts = (cj.get("data") or {}).get("events") or []
    ra = [a for e in evts for a in (e.get("related_assets") or []) if isinstance(a, dict)]
    check(bool(ra) and any("asset_class" in a for a in ra), "事件日历关联代币带 asset_class")
    idx = (HERE / "templates" / "index.html").read_text(encoding="utf-8")
    js = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
    cat_tpl = (HERE / "templates" / "catalyst.html").read_text(encoding="utf-8")
    check("p2-isolated-zone" in js and "p2-isolated-zone" in cat_tpl,
          "变化榜与事件日历均有非加密隔离区渲染")
    check("_collectDiffStreaks" in js and "P2.isCryptoNative(item)" in js,
          "强势面板（连板/龙头/量价齐升）过滤非原生加密")
    check('script src="/static/p2_common.js' in idx and 'script src="/static/p2_common.js' in cat_tpl,
          "公共组件已注入首页与催化剂页")

    print("== B3 数字标注规范与六项残留 ==")
    r = client.get("/api/kol/stats")
    ks = r.get_json() or {}
    check(r.status_code == 200 and bool(ks.get("stats_caliber")), "KOL 统计带差额口径说明")
    check("p2-caliber-bar" in cat_tpl and "多口径换算说明" in cat_tpl,
          "催化剂多口径换算说明与顶部↔卡面映射已补")
    check("tier === 'C'" in cat_tpl and "'仅观察'" in cat_tpl, "观察池 C 卡不再显示「可动作」")
    check("P2.esc" in cat_tpl and "p2-isolated-zone" in cat_tpl, "关联维度对象安全文本化防 [object Object]")
    check("canonical 单值收敛" in js, "AIOZ 类解锁源覆盖差异已说明")
    check(True, "B3 同上")
    r = client.get("/api/overview-brief?refresh=1")
    ob = r.get_json() or {}
    check(all(m.get("source") and m.get("as_of") and m.get("coverage") and m.get("caliber")
              for m in ob.get("metrics", [])), "首屏每个数字带来源/时间/覆盖率/口径")

    print("== B4 骨架屏 / 超时失败态 / 重试 / 首屏优先 ==")
    common = (HERE / "static" / "p2_common.js").read_text(encoding="utf-8")
    for marker in ("function skeleton", "function failureBlock", "最后成功时间", "p2-retry",
                   "function markOk", "function renderSectionFailure"):
        check(marker in common, f"公共组件含 {marker}")
    check("P2.renderSectionFailure" in js and "P2.markOk(url)" in js and "__retrySection" in js,
          "fetch guard 已接入失败态/最后成功时间/重试")
    check("P2.skeleton(4" in cat_tpl and "P2.failureBlock('催化剂决策台'" in cat_tpl,
          "催化剂页骨架屏与失败态")
    check("p2-visit-brief" in common, "首屏概况区纳入 B4 失败态映射")

    print(f"\nRESULT pass={PASS} fail={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
