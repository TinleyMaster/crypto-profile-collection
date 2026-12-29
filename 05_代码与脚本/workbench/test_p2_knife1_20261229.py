"""CCKLINE-P2-20261229 刀 1 验收：/api/overview-brief + MetricBadge 契约 + 模板层拆分。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2_knife1_20261229.py
"""
import os
import re
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.platform == "win32" and "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.flock = lambda *a, **k: None
    _fcntl.LOCK_EX, _fcntl.LOCK_UN, _fcntl.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _fcntl

ROOT = Path(__file__).resolve().parent.parent.parent
_env = ROOT / "05_代码与脚本" / "scripts" / ".env"
if "DATABASE_URL" not in os.environ and _env.exists():
    _m = re.search(r"^DATABASE_URL=(.*)$", _env.read_text(encoding="utf-8"), re.M)
    if _m:
        os.environ["DATABASE_URL"] = _m.group(1).strip().strip('"').strip("'")

os.environ["OPS_API_TOKEN"] = "p2-knife1-test-token-strong-32chars"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from overview_brief import metric_badge  # noqa: E402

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
    print("== 1. MetricBadge 纯函数契约 ==")
    now = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
    b_none = metric_badge(None, source="src", as_of=now, now=now)
    check(b_none["value"] is None, "缺测值保持 None（不写 0）", b_none)
    b_fresh = metric_badge(123.456, source="src", as_of=now, coverage="c", caliber="k", now=now)
    check(b_fresh["value"] == 123.456 and not b_fresh["stale"], "正常值新鲜且带全字段", b_fresh)
    check(b_fresh["source"] == "src" and b_fresh["coverage"] == "c" and b_fresh["caliber"] == "k",
          "来源/覆盖率/口径齐全")
    b_old = metric_badge(10, source="src", as_of=now - timedelta(hours=49), now=now)
    check(b_old["stale"] is True, "超过 48h 自动 stale=True")
    b_border = metric_badge(10, source="src", as_of=now - timedelta(hours=47), now=now)
    check(b_border["stale"] is False, "47h 内不降级")

    print("== 2. 模板层拆分（访客/运维） ==")
    r = client.get("/")
    html = r.get_data(as_text=True)
    check(r.status_code == 200, "GET / 200")
    for marker in ['id="main-layout"', 'id="wallet-sidebar"', 'id="scheduler-sidebar"',
                   'id="wallet-verify-modal"', '请输入服务端 OPS_API_TOKEN']:
        check(marker in html, f"DOM 保留 {marker}")
    css = (Path(__file__).resolve().parent / "static" / "workbench.css").read_text(encoding="utf-8")
    js = (Path(__file__).resolve().parent / "static" / "workbench.js").read_text(encoding="utf-8")
    check(".main-layout:not(.ops-unlocked)" in css and "ops-unlocked" in js,
          "CSS/JS 运维门控未被拆分破坏")
    check(html.index('id="wallet-sidebar"') < html.index('class="main-content"') < html.index('id="scheduler-sidebar"'),
          "三列 DOM 顺序与拆分前完全一致")
    tmpl = (Path(__file__).resolve().parent / "templates" / "_ops_private.html")
    check(tmpl.exists() and "macro ops_left" in tmpl.read_text(encoding="utf-8")
          and "macro ops_right" in tmpl.read_text(encoding="utf-8"),
          "运维私有区已独立为 _ops_private.html 的两个宏")
    check("wallet-sidebar" not in (Path(__file__).resolve().parent / "templates" / "index.html").read_text(encoding="utf-8"),
          "index.html 不再内联私有侧栏")

    print("== 3. /api/overview-brief 单源与耗时 ==")
    t0 = time.time()
    r = client.get("/api/overview-brief?refresh=1")
    cold = time.time() - t0
    d = r.get_json() or {}
    check(r.status_code == 200 and d.get("ok"), "GET /api/overview-brief 200", str(d)[:200])
    check(bool(d.get("headline")) and d.get("headline_source") == "biz.daily_brief_snapshot.payload.M0_tldr.summary",
          "一句话结论复用早报快照单一真相", d.get("headline_source"))
    check(len(d.get("metrics", [])) >= 5, "至少 5 个关键数字（含 72h 解锁/催化剂摘要）")
    for m in d.get("metrics", []):
        ok = all(k in m for k in ("value", "source", "as_of", "coverage", "caliber", "stale", "label"))
        check(ok, f"指标 {m.get('label')} 标注契约齐全", str(m))
    check(d.get("unlock_72h", {}).get("source") == "biz.v_unlock_event_canonical",
          "72h 解锁与追踪/日历同源 canonical")
    check(all(rid in d.get("refs", {}) for rid in ("#R1", "#R2", "#R3", "#R4", "#R5", "#R6")),
          "编号引用表供 C4 护栏复用")
    check(cold < 8.0, f"首次请求耗时 {cold:.2f}s（线上同内网预期 <5s）", f"{cold:.2f}s")
    t0 = time.time()
    r2 = client.get("/api/overview-brief")
    warm = time.time() - t0
    check(r2.status_code == 200 and warm < 0.5, f"20s 缓存命中 {warm:.3f}s", f"{warm:.3f}s")

    print("== 4. 决策台 overview 缓存 ==")
    r3 = client.get("/api/catalyst/overview")
    check(r3.status_code == 200 and r3.get_json().get("ok"), "GET /api/catalyst/overview 200")
    t0 = time.time()
    r4 = client.get("/api/catalyst/overview")
    cached = time.time() - t0
    check(r4.status_code == 200 and cached < 0.5, f"overview 60s 缓存命中 {cached:.3f}s", f"{cached:.3f}s")
    r5 = client.get("/api/overview-brief?refresh=1")
    dec = (r5.get_json() or {}).get("decision_counters")
    check(isinstance(dec, dict) and dec.get("source") == "/api/catalyst/overview (guarded)",
          "缓存就绪时首屏同源带入决策台精确计数", str(dec))

    print(f"\nRESULT pass={PASS} fail={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
