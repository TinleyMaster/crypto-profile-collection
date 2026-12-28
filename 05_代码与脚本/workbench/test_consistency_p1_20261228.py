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

print(f"\n结果: {PASS} passed / {FAIL} failed")
sys.exit(1 if FAIL else 0)
