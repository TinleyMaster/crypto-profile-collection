"""CCKLINE-P1-1 / P1-2 注入测试：MVRV 量纲 + 运维端点鉴权。
只读/本地 test_client，不启动真实任务。
"""
import os
import re
import sys
import types
from pathlib import Path

# 生产容器为 Linux；本机 Windows 测试时提供 fcntl 空桩（仅 locked_db 使用）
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "src"))

import app as APP  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"✓ {name}")
    else:
        FAIL += 1
        print(f"✗ {name}  {detail}")


# ── P1-1: MVRV fallback 量纲 ────────────────────────────────────────────
import db_stats  # noqa: E402
d = db_stats.get_cm_mvrv_dashboard()
check(d.get("ok") is True, "get_cm_mvrv_dashboard ok")
by_sym = {str(x["symbol"]).lower(): x for x in d.get("cm_mvrv", [])}
btc = by_sym.get("btc") or {}
check(btc.get("value") is not None and 0 < btc["value"] < 10,
      "BTC MVRV 为真比值而非价格 49214.60", f"got={btc.get('value')}")
eth = by_sym.get("eth") or {}
check(eth.get("value") is not None and 0 < eth["value"] < 10,
      "ETH MVRV 为真比值而非价格 1560.82", f"got={eth.get('value')}")
check(all((x["value"] is None or 0 < x["value"] < 100) for x in d.get("cm_mvrv", [])),
      "全部币种 MVRV 值在合理量纲 0~100", str([x for x in d.get("cm_mvrv", []) if x["value"] and x["value"] >= 100][:3]))

# ── P1-2: 运维端点鉴权 ──────────────────────────────────────────────────
TOKEN = "p1-inject-test-token"
orig = APP.OPS_API_TOKEN
APP.OPS_API_TOKEN = TOKEN
c = APP.app.test_client()
H = {"X-Ops-Token": TOKEN}

for method, ep, body in [
    ("get", "/api/task_defs", None),
    ("get", "/api/tasks", None),
    ("get", "/api/task_progress", None),
    ("post", "/api/tasks/start", {"task_key": "check_wallet"}),
    ("post", "/api/tasks/fake-123/stop", None),
    ("post", "/api/cm/exec_sql", {"sql_file": "x.sql"}),
]:
    r = getattr(c, method)(ep, json=body) if body is not None else getattr(c, method)(ep)
    check(r.status_code == 403 and (r.get_json() or {}).get("code") == "OPS_AUTH_REQUIRED",
          f"未授权 {method.upper()} {ep} = 403", f"got {r.status_code} {r.get_data(as_text=True)[:100]}")

r = c.get("/api/task_defs", headers=H)
check(r.status_code == 200 and (r.get_json() or {}).get("ok"), "携带 OPS_API_TOKEN 可读 task_defs", f"got {r.status_code}")
defs = (r.get_json() or {}).get("defs") or {}
check("execute_gainers_v2_apply" not in defs, "hidden 真实下单任务不在任务定义中")

r = c.post("/api/tasks/start", json={"task_key": "execute_gainers_v2_apply"}, headers=H)
check(r.status_code == 400, "hidden 真实下单任务禁止启动", f"got {r.status_code}")

r = c.post("/api/tasks/start", json={"task_key": "execute_gainers_v2", "args": ["--apply"]}, headers=H)
check(r.status_code == 400 and "危险开关" in str(r.get_json()),
      "custom_args 传入 --apply 被堵死（不再绕过 hidden）", f"got {r.status_code} {r.get_json()}")

ok_safe, err_safe = APP._validate_custom_args(["--limit", "1"])
check(ok_safe, "安全 custom_args 通过白名单", err_safe)
ok_bad, err_bad = APP._validate_custom_args(["--apply"])
check(not ok_bad and "危险开关" in err_bad, "参数白名单单独拦截 --apply", err_bad)

r = c.post("/api/tasks/start", json={"task_key": "__nonexistent__"}, headers=H)
check(r.status_code == 400, "未知任务被拒")

html = (Path(__file__).resolve().parent / "templates" / "index.html").read_text(encoding="utf-8")
check("实盘·币安子账户 API 探针" not in html and "查 API Key 权限" not in html,
      "首页模板不内嵌运维任务清单与内部说明")
check('id="ops-auth-gate"' in html and 'id="ops-private-body"' in html,
      "首页含运维鉴权门控且默认隐藏内部区块")

APP.OPS_API_TOKEN = orig
print(f"\nRESULT: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
