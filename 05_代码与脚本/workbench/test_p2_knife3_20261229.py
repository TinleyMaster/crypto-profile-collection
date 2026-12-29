"""CCKLINE-P2-20261229 刀 3 验收：C1 首屏概况 + C2 三处出图/展示快照表/过期提示。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2_knife3_20261229.py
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

os.environ["OPS_API_TOKEN"] = "p2-knife3-test-token-strong-32chars"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from display_snapshot import RETENTION_DAYS  # noqa: E402
from catalyst import db as cdb  # noqa: E402

PASS = 0
FAIL = 0
CREATED = []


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
    print("== C2 展示快照 API（只存展示字段 / 90 天 / 过期 410） ==")
    check(RETENTION_DAYS == 90, "保留上限设为 90 天")
    payload = {
        "headline": "BTC 周期：顶部风险（早期）",
        "cards": [{"symbol": "BTC", "tier": "A", "title": "测试展示卡", "entry_price": 100.0}],
        "raw_response": "SHOULD_BE_STRIPPED", "body_html": "<b>x</b>", "sql": "DROP TABLE x",
        "junk": "[object Object]",
    }
    r = client.post("/api/snapshot", json={
        "scope": "catalyst", "payload": payload,
        "source_urls": ["/api/catalyst/signals", "https://evil.example/x"],
        "caliber_note": "测试口径", "as_of": "2026-12-29T02:00:00Z",
    })
    j = r.get_json() or {}
    check(r.status_code == 201 and j.get("ok") and j.get("retention_days") == 90,
          "POST /api/snapshot 返回 201 与 90 天保留", str(j)[:200])
    sid = j.get("snap_id")
    if sid:
        CREATED.append(sid)
        g = client.get(f"/api/snapshot/{sid}?scope=catalyst")
        gj = g.get_json() or {}
        check(g.status_code == 200 and gj.get("ok") and gj.get("payload", {}).get("headline") == payload["headline"],
              "GET /api/snapshot/<id> 回读展示 payload", str(gj)[:200])
        p = gj.get("payload") or {}
        check("raw_response" not in p and "body_html" not in p and "sql" not in p
              and "https://evil.example/x" not in (gj.get("source_urls") or []),
              "非展示字段与外部 URL 被剥离", str(p)[:200])
        check("SHOULD_BE_STRIPPED" not in str(p), "原始响应不入快照")
        mismatch = client.get(f"/api/snapshot/{sid}?scope=unlock")
        check(mismatch.status_code == 404 and mismatch.get_json().get("expired") is False,
              "scope 不符不返回他板块内容")

        # 过期场景：直接把 created_at/expires_at 置为 91 天前，验证 410 + 明确提示 + 不回退当前值
        with cdb.get_conn() as conn:
            conn.execute("UPDATE biz.display_snapshot SET created_at = NOW() - INTERVAL '91 days', "
                         "expires_at = NOW() - INTERVAL '1 day' WHERE snap_id = %s", (sid,))
        exp = client.get(f"/api/snapshot/{sid}?scope=catalyst")
        ej = exp.get_json() or {}
        check(exp.status_code == 410 and ej.get("expired") is True and "不会显示当前数值" in (ej.get("message") or ""),
              "过期链接返回 410 + 明确失效提示，不静默回退当前值", str(ej)[:250])
        check("payload" not in ej, "过期响应不含任何数值 payload")

    nf = client.get("/api/snapshot/999999999?scope=catalyst")
    check(nf.status_code == 404 and "不会显示当前数值" in (nf.get_json() or {}).get("message", ""),
          "不存在快照 404 + 明确提示")

    # 保留上限清理机制：先插一条 95 天前的旧行，再触发一次 POST，验证被清理
    with cdb.get_conn() as conn:
        old = conn.execute("""
            INSERT INTO biz.display_snapshot (scope, created_at, expires_at, payload)
            VALUES ('onchain', NOW() - INTERVAL '95 days', NOW() - INTERVAL '5 days', '{"label":"old"}'::jsonb)
            RETURNING snap_id
        """).fetchone()["snap_id"]
    r2 = client.post("/api/snapshot", json={"scope": "unlock", "payload": {"items": [{"symbol": "HYPE"}]}})
    if r2.status_code == 201:
        CREATED.append(r2.get_json()["snap_id"])
    with cdb.get_conn() as conn:
        left = conn.execute("SELECT count(*) FROM biz.display_snapshot WHERE snap_id = %s", (old,)).fetchone()["count"]
    check(left == 0, "写入时按 90 天上限清理过期快照（95 天旧行已删除）", left)

    print("== C1 首屏一句话概况 ==")
    r = client.get("/api/overview-brief?refresh=1")
    ob = r.get_json() or {}
    check(r.status_code == 200 and bool(ob.get("headline")) and len(ob.get("metrics", [])) >= 5,
          "概况接口提供一句话结论与 ≥5 个标注数字")
    idx_tpl = (HERE / "templates" / "index.html").read_text(encoding="utf-8")
    js = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
    check('id="p2-visit-brief"' in idx_tpl and "loadOverviewBrief" in js and "exportBriefPng" in js,
          "首页首屏概况区与优先加载/PNG 已接入")
    check("P2.metricBadgeHtml" in js and "p2-brief-metrics" in js, "概况数字经统一 MetricBadge 渲染")

    print("== C2 三处出图与复制链接（同一次读取 / 水印 / 回看） ==")
    common = (HERE / "static" / "p2_common.js").read_text(encoding="utf-8")
    for marker in ("renderPng", "cckline.online · ", "saveSnapshot", "loadSnapshot",
                   "expiredNoticeHtml", "footnote", "downloadPng"):
        check(marker in common, f"公共出图/快照组件含 {marker}")
    for name, path, logic in (("催化剂决策台", "templates/catalyst.html", "templates/catalyst.html"),
                              ("解锁日历", "templates/index.html", "static/workbench.js"),
                              ("链上异动", "templates/onchain_alert.html", "templates/onchain_alert.html")):
        txt = (HERE / path).read_text(encoding="utf-8")
        ltxt = (HERE / logic).read_text(encoding="utf-8")
        check("p2_common.js" in txt and "📷 导出 PNG" in txt and "🔗 复制此刻链接" in txt,
              f"{name} 含 PNG 出图与复制此刻链接按钮")
        check(("snap" in ltxt) and ("expiredNoticeHtml" in ltxt or "不会显示当前数值" in ltxt),
              f"{name} 含 snap 回看与失效提示")
    check("_catalystRead" in (HERE / "templates" / "catalyst.html").read_text(encoding="utf-8")
          and "_watchlistData" in js
          and "window._onchainRead" in (HERE / "templates" / "onchain_alert.html").read_text(encoding="utf-8"),
          "三处出图/快照均取同一次读取快照")
    check("renderSkeletonFor" in common and "p2-visit-brief" in common,
          "首屏概况纳入 B4 骨架/失败态映射")

    print(f"\nRESULT pass={PASS} fail={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        if CREATED:
            try:
                with cdb.get_conn() as conn:
                    conn.execute("DELETE FROM biz.display_snapshot WHERE snap_id = ANY(%s)", (CREATED,))
            except Exception:
                pass
