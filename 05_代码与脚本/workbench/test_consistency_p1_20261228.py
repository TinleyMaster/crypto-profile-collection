"""刀 F 注入测试：分位口径统一、解锁 canonical 去重、后验缺口前置（2026-12-28）。"""
from __future__ import annotations

import os
import re
import sys
import types
from pathlib import Path

if sys.platform == "win32" and "fcntl" not in sys.modules:
    _m = types.ModuleType("fcntl")
    _m.flock = lambda *a, **k: None
    _m.LOCK_EX, _m.LOCK_UN, _m.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _m

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts" / "src"))

s = (HERE.parent / "scripts" / ".env").read_text(encoding="utf-8")
os.environ["DATABASE_URL"] = re.search(r"^DATABASE_URL=(.*)$", s, re.M).group(1).strip().strip('"').strip("'")

import psycopg  # noqa: E402
from crypto_research.config import get_settings  # noqa: E402

PASS = FAIL = 0


def check(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


settings = get_settings(require_database=True)
with psycopg.connect(settings.database_url) as conn:
    print("=== 1. 全历史 / 滚动分位双表口径一致（fix_122） ===")
    full_pairs = [("mvrv_pct_full", "mvrv"), ("adr_pct_full", "adr_act"),
                  ("tx_pct_full", "tx_tfr"), ("flow_in_pct_full", "flow_in"),
                  ("flow_out_pct_full", "flow_out"), ("roi_30d_pct_full", "roi30d"),
                  ("roi_1yr_pct_full", "roi1yr")]
    roll_pairs = [("mvrv_pct_roll365", "mvrv"), ("adr_pct_roll365", "adr_act"),
                  ("tx_pct_roll365", "tx_tfr"), ("flow_in_pct_roll365", "flow_in"),
                  ("flow_out_pct_roll365", "flow_out"), ("roi_30d_pct_roll365", "roi30d"),
                  ("roi_1yr_pct_roll365", "roi1yr")]
    for view, pairs, long_col in [
        ("biz.cm_onchain_percentile_full", full_pairs, "pct_full"),
        ("biz.cm_onchain_percentile_roll365", roll_pairs, "pct_roll_365d"),
    ]:
        for col, metric in pairs:
            n = conn.execute(f"""
                SELECT COUNT(*) FROM (
                  SELECT w.asset_id, w.metric_date, w.{col} AS wide_v,
                         MAX(CASE WHEN l.metric = %s THEN l.{long_col} END) AS long_v
                  FROM {view} w
                  JOIN biz.cm_onchain_percentile l
                    ON l.asset_id = w.asset_id AND l.metric_date = w.metric_date
                  WHERE w.metric_date >= CURRENT_DATE - 7
                  GROUP BY 1, 2, 3
                ) t WHERE long_v IS DISTINCT FROM wide_v
            """, (metric,)).fetchone()[0]
            check(n == 0, f"{view}.{col} 与长表一致", f"mismatch={n}")

    print("=== 2. 解锁事件 canonical 去重（fix_123） ===")
    dup = conn.execute("""
        SELECT COUNT(*) FROM (
          SELECT asset_id, unlock_date, unlock_type
          FROM biz.v_unlock_event_canonical GROUP BY 1,2,3 HAVING COUNT(*) > 1
        ) t
    """).fetchone()[0]
    check(dup == 0, "canonical 视图同日同解锁类型唯一", f"dup={dup}")
    srcs = conn.execute("""
        SELECT DISTINCT source_code FROM biz.v_unlock_event_canonical
        WHERE asset_id = 11070 AND unlock_date = DATE '2026-12-27'
    """).fetchall()
    check([r[0] for r in srcs] == ["tokenomics.com"], "AEON 12-27 仅保留 tokenomics.com", str(srcs))
    ratio = conn.execute("""
        SELECT unlock_ratio_mcap FROM biz.v_unlock_event_canonical
        WHERE asset_id = 11070 AND unlock_date = DATE '2026-12-27'
    """).fetchone()[0]
    check(ratio is not None and abs(float(ratio) - 12.7517) < 0.001,
          "AEON 解锁占比收敛为 12.75%", str(ratio))

print("=== 3. 后验覆盖与缺口前置 ===")
from flask import Flask  # noqa: E402
import catalyst.routes as CR  # noqa: E402
import app as APP  # noqa: E402

c = Flask(__name__)
c.register_blueprint(CR.catalyst_bp)
pf = c.test_client().get("/api/catalyst/performance").get_json()["performance"]
cov = pf["coverage"]
check(isinstance(cov.get("gap_events"), int) and cov["gap_events"] >= 0,
      "performance.coverage 含 gap_events", str(cov))
check(f"{cov.get('gap_events', 0):,}" in (pf.get("note_coverage") or ""),
      "note_coverage 显式标注缺口数", pf.get("note_coverage"))
idx = APP.app.test_client().get("/").get_data(as_text=True)
check('id="cat-coverage-banner"' in idx, "首页统计卡含后验缺口横幅容器")
check("cat-coverage-banner" in (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
      and "gap_events" in (HERE / "static" / "workbench.js").read_text(encoding="utf-8"),
      "前端渲染覆盖边界与缺口数")

js = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
check("const lowItems = riskList.filter" in js and "collapsedCount = total - renderList.length" in js,
      "高危信号折叠不丢弃 low 条目且计数与展示一致")

print("=== 4. 刀 G：同名代理资产守卫 + 主资产兜底 ===")
from catalyst.direction_guard import (  # noqa: E402
    guard_signal, is_equity_news_proxy_asset,
)

check(is_equity_news_proxy_asset("SPACEX4200", "SpaceX launched Starship's 16th test flight"),
      "SPACEX4200 + 星舰新闻判为同名代理误连")
check(is_equity_news_proxy_asset("MSTR2100", "Strategy bought an additional 500 Bitcoin"),
      "MSTR2100 + Strategy 购币新闻判为同名代理误连")
check(is_equity_news_proxy_asset("Metadium", "LG 电子与 Meta 合作开发芯片"),
      "Metadium + Meta 公司新闻判为同名代理误连")
check(is_equity_news_proxy_asset("SpaceX tokenized stock (Backpack)", "SpaceX IPO 估值上升"),
      "代币化股票 + 公司新闻判为同名代理误连")
check(not is_equity_news_proxy_asset("SPACEX4200", "SPACEX4200 代币空投并上线交易所"),
      "代币自身链上事件不被误拦")
check(not is_equity_news_proxy_asset("Bitcoin", "Bitcoin rebounded to $47,300"),
      "正常加密资产不被误拦")

sig = {
    "asset_name": "MSTR2100", "tier": "A", "entry_price": 0.01304,
    "stop_loss": 0.0122, "take_profit": 0.0152, "rr_ratio": 2.0,
    "catalyst_title": "Strategy bought an additional 500 Bitcoin",
}
gs = guard_signal(sig)
check(gs["tier"] == "C" and gs["tier_raw"] == "A" and gs["proxy_stock_guard"],
      "A 级同名代理信号降级为 C", str({k: gs.get(k) for k in ("tier", "tier_raw", "proxy_stock_guard")}))
check(gs["entry_price"] is None and gs["stop_loss"] is None and gs["take_profit"] is None
      and gs["rr_ratio"] is None, "同名代理信号交易参数清空")
check("同名" in (gs.get("tier_guard_reason") or ""), "守卫原因可审计")

cat = APP.app.test_client().get("/api/catalysts?limit=50").get_json()["data"]["events"]
c46888 = next((e for e in cat if e.get("catalyst_id") == 46888), None)
check(c46888 is not None and any(a.get("symbol") == "AIOZ" for a in c46888.get("related_assets") or []),
      "无代币名解锁事件补齐主资产 AIOZ", str(c46888 and c46888.get("related_assets")))

check("const fetchedSec = Number(data.fetched_at || 0);" in js
      and "数据截至 " in js and "刷新于 " in js,
      "大盘新鲜度使用服务端 fetched_at，刷新时刻与数据时刻分离")

css = (HERE / "static" / "workbench.css").read_text(encoding="utf-8")
check("@media (max-width: 600px)" in css and "flex-wrap: wrap;" in css
      and ".oa-kol {" in css and ".top-nav {" in css,
      "P2-15 窄视口主资产行换行与导航两行布局")

# ── 刀 J：KOL 无标的幽灵方向信号 ──────────────────────────────
from kol.runner import sanitize_ghost_signal_direction  # noqa: E402

_ghost = {"post_id": 321307, "asset_id": None, "direction": "long", "post_type": "analysis"}
check(sanitize_ghost_signal_direction(_ghost) is True and _ghost["direction"] is None,
      "无标的 + 有方向的幽灵信号被清方向（保留行避免重复分类）")
_valid = {"post_id": 1, "asset_id": 1127, "direction": "long"}
check(sanitize_ghost_signal_direction(_valid) is False and _valid["direction"] == "long",
      "正常有标的信号方向不受影响")
_no_dir = {"post_id": 2, "asset_id": None, "direction": None}
check(sanitize_ghost_signal_direction(_no_dir) is False, "无方向噪声行不被改动")

_kol_db = (HERE / "kol" / "db.py").read_text(encoding="utf-8")
_kol_routes = (HERE / "kol" / "routes.py").read_text(encoding="utf-8")
check("NOT (s.asset_id IS NULL AND s.direction IS NOT NULL)" in _kol_db,
      "KOL 列表层过滤存量幽灵方向信号")
check("NOT (asset_id IS NULL AND direction IS NOT NULL)" in _kol_routes,
      "KOL 统计计数与列表口径一致")
check("AND s.asset_id IS NOT NULL " in _kol_db and "AND s.direction IN ('long', 'short')" in _kol_db,
      "邮件告警/实盘链路已有资产与方向双守卫（无误发风险）")

_app_src = (HERE / "app.py").read_text(encoding="utf-8")
check("_NON_TOKEN_ABBREVIATIONS as NON_TOKEN_SYMBOLS" in _app_src
      and "<> ALL(%s)" in _app_src,
      "催化剂展示层复用写入口非代币黑名单，历史 BRCA/DEX 错连不外泄")

_cat_after = APP.app.test_client().get("/api/catalysts?limit=50").get_json()["data"]
_bad = [a["symbol"] for e in _cat_after["events"] for a in e.get("related_assets", [])
        if a.get("symbol") in ("BRCA", "DEX", "CEX", "ETF", "GDP", "CPI", "FOMC")]
check(not _bad, "线上同 DB 事件流无非代币缩写错连标的", str(_bad[:5]))

print(f"\n结果: {PASS} passed / {FAIL} failed")
sys.exit(1 if FAIL else 0)
