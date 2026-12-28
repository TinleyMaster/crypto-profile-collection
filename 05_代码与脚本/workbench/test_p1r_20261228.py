"""CCKLINE-P1R-20261228 三通道验收：刀 1~4 源码 + 注入 + 本地只读 runtime。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p1r_20261228.py

说明：只读本地 test_client + 纯函数注入，不触发任何写操作（POST verify 仅发空 body 测 403/400）。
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

ROOT = Path(__file__).resolve().parent.parent.parent
_env = ROOT / "05_代码与脚本" / "scripts" / ".env"
if "DATABASE_URL" not in os.environ and _env.exists():
    _m = re.search(r"^DATABASE_URL=(.*)$", _env.read_text(encoding="utf-8"), re.M)
    if _m:
        os.environ["DATABASE_URL"] = _m.group(1).strip().strip('"').strip("'")

# 刀 1：设置强 token 后验证 fail-closed（无 token 一律 403）
os.environ["OPS_API_TOKEN"] = "p1r-test-token-strong-32chars-xxxx"

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from catalyst.asset_class import (  # noqa: E402
    ASSET_CLASS_SQL, CRYPTO_NATIVE, CRYPTO_NATIVE_FILTER_SQL, classify_asset,
)
from catalyst.direction_guard import (  # noqa: E402
    converge_direction_conflicts, guard_signal, has_direction_price_conflict,
    is_displayable_title,
)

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


cl = APP.app.test_client()

# ══════════════════════════════════════════════════════════════════
# 刀 1：B1 运维残留面
# ══════════════════════════════════════════════════════════════════
OPS_ENDPOINTS = [
    ("GET", "/api/task_defs"),
    ("GET", "/api/task_progress"),
    ("GET", "/api/tasks?limit=1"),
    ("POST", "/api/cm/exec_sql"),
    ("GET", "/api/exchange-wallets/pending?limit=1"),
    ("GET", "/api/exchange-wallets/stats"),
    ("GET", "/api/scheduler/feed?limit=1"),
    ("POST", "/api/exchange-wallets/verify"),
]
for method, path in OPS_ENDPOINTS:
    r = cl.open(path, method=method)
    body = r.get_json(silent=True) or {}
    check(r.status_code == 403 and body.get("code") == "OPS_AUTH_REQUIRED",
          f"B1 无 token {method} {path} → 403",
          f"got {r.status_code} {str(body)[:120]}")

r = cl.get("/api/scheduler/feed?limit=1", headers={"X-Ops-Token": os.environ["OPS_API_TOKEN"]})
check(r.status_code == 200, "B1 带正确 token 的 /api/scheduler/feed → 200", str(r.status_code))
r = cl.post("/api/exchange-wallets/verify", json={},
            headers={"X-Ops-Token": os.environ["OPS_API_TOKEN"]})
check(r.status_code == 400, "B1 带 token 的 verify 空 body → 400（未触发写操作）", str(r.status_code))
r = cl.get("/")
html = r.get_data(as_text=True)
check('id="wallet-sidebar"' in html and 'id="scheduler-sidebar"' in html
      and "ops-unlocked" not in html,
      "B1 首页未登录不含 ops-unlocked 解锁态")
js = (Path(__file__).resolve().parent / "static" / "workbench.js").read_text(encoding="utf-8")
check("if (res.status === 403) return res;" in js, "B1 全局 fetch 403 静默")
check("opsHeaders()" in js and "opsHeaders({ 'Content-Type': 'application/json' })" in js,
      "B1 运维/验证请求均携带 token 头")
css = (Path(__file__).resolve().parent / "static" / "workbench.css").read_text(encoding="utf-8")
check(".main-layout:not(.ops-unlocked) .wallet-sidebar" in css
      and ".main-layout:not(.ops-unlocked) .scheduler-sidebar" in css,
      "B1 两侧私有栏受 ops-unlocked 控制")

# ══════════════════════════════════════════════════════════════════
# 刀 2：B4 类别闸门 / 稳定币 / 方向一致性 / null 标题 / 冲突收敛
# ══════════════════════════════════════════════════════════════════
# 换一批非加密标的（未出现在旧点名名单）+ 稳定币 + 原生加密
INJECT_ASSETS = [
    ("token", "Tesla Inc Tokenized Stock (Robinhood)", "TSLA", "tokenized_equity"),
    ("token", "Apple Inc (Dinari Tokenized Stock)", "AAPL", "tokenized_equity"),
    ("coin", "Sandisk Corp • Robinhood Token", "SNDK", "tokenized_equity"),
    ("token", "NVIDIA (Derivatives)", "NVDA", "tradfi_derivative"),
    ("coin", "Crude Oil Futures (Derivatives)", "WTI", "tradfi_derivative"),
    ("meme", "GME4200", "GME", "tokenized_equity"),
    ("stablecoin", "USD Coin", "USDC", "stablecoin"),
    ("stablecoin", "Dai", "DAI", "stablecoin"),
    ("coin", "Ethereum", "ETH", "crypto_native"),
    ("token", "Sei", "SEI", "crypto_native"),
]
for atype, name, sym, expected in INJECT_ASSETS:
    got = classify_asset(atype, name, sym)
    check(got == expected, f"B4 类别注入 {sym}/{name[:30]} → {expected}", f"got {got}")


def _sig(**kw):
    base = {
        "signal_id": 1, "catalyst_id": 2, "symbol": "SEI", "asset_name": "Sei",
        "asset_type": "coin", "asset_class": "crypto_native", "tier": "A",
        "status": "open", "ai_sentiment": "bullish",
        "catalyst_title": "Sei 主网升级带动生态活跃度提升",
        "entry_price": 0.5, "stop_loss": 0.45, "take_profit": 0.65,
        "entry_trigger": "突破 0.52", "rr_ratio": 3.0,
    }
    base.update(kw)
    return base


s = guard_signal(_sig(symbol="USDC", asset_name="USD Coin", asset_type="stablecoin",
                      entry_price=0.9998, stop_loss=0.9997, take_profit=1.000026,
                      entry_trigger="突破 $0.9998"))
check(all(s.get(k) is None for k in
          ("entry_price", "stop_loss", "take_profit", "entry_trigger", "rr_ratio"))
      and s.get("tier") == "C" and s.get("stablecoin_guard") is True,
      "B4 稳定币 USDC 清空全部 5 项交易参数并降 C", str({k: s.get(k) for k in ("tier", "entry_trigger", "take_profit", "stablecoin_guard")}))

s = guard_signal(_sig(symbol="TSLA", asset_name="Tesla Inc Tokenized Stock (Robinhood)",
                      asset_type="token", asset_class=None))
check(s.get("tier") == "C" and s.get("asset_class") == "tokenized_equity"
      and s.get("entry_price") is None and s.get("entry_trigger") is None,
      "B4 新代币化股票注入降 C 并清参")

# POL 方向矛盾（bullish 但 stop 在 entry 上方 +29.2%、目标 -73.1%）
s = guard_signal(_sig(symbol="POL", asset_name="Polygon (prev. MATIC)",
                      entry_price=0.5, stop_loss=0.646, take_profit=0.1345))
check(s.get("direction_price_conflict") is True and s.get("tier") == "C"
      and s.get("entry_price") is None and s.get("direction_price_conflict_reason"),
      "B4 POL 方向↔价格矛盾降级并标注原因")
check(has_direction_price_conflict("bearish", 1.0, 0.8, 1.3) is True
      and has_direction_price_conflict("bearish", 1.0, 1.3, 0.8) is False,
      "B4 bearish 一致性双向校验")

s = guard_signal(_sig(catalyst_title="null", catalyst_title_cn="null"))
check(s.get("catalyst_title") is None and s.get("catalyst_title_cn") is None
      and is_displayable_title("null") is False and is_displayable_title("[object Object]") is False,
      "B4 字面 null / [object Object] 标题拦截")

# 同一事件方向冲突收敛（Launchnodes/Lido 双语改写，不含点名）
conflict_cards = [
    {"catalyst_id": 125728, "catalyst_title": "PANews 12月25日消息，Lido发文表示基础设施遭到入侵，Launchnodes采取预防措施保护验证者", "ai_sentiment": "bearish", "composite_score": 90},
    {"catalyst_id": 125732, "catalyst_title": "Most ETH being withdrawn from Launchnodes validators on the Lido protocol is expected", "ai_sentiment": "bullish", "composite_score": 85},
    {"catalyst_id": 125841, "catalyst_title": "PANews 12月26日消息，Launchnodes基础设施发生安全事件，涉及与Lido Finance合作运行的验证者", "ai_sentiment": "bearish", "composite_score": 80},
]
converged, merged = converge_direction_conflicts(conflict_cards)
check(len(converged) == 1 and merged == 2
      and converged[0].get("direction_conflict_disclosed") is True
      and "bullish" in converged[0].get("direction_variants", {}),
      "B4 同事件跨标题方向冲突收敛单卡并披露分歧", str(converged[0].get("direction_variants") if converged else None))

# 真实 DB：SQL 类别表达式与 Python 判定零漂移
import psycopg2  # noqa: E402
with psycopg2.connect(os.environ["DATABASE_URL"]) as dbc:
    with dbc.cursor() as cur:
        cur.execute(f"""SELECT a.asset_id, a.canonical_symbol, a.canonical_name, a.asset_type,
                               a.categories, {ASSET_CLASS_SQL} AS ac
                        FROM core.asset a
                        WHERE UPPER(COALESCE(a.canonical_symbol,'')) = ANY(%s)""",
                    (["SPCX", "META", "MSTR", "AAOI", "CRCL", "GOOGL", "NVDA", "USDC", "USDT",
                      "DAI", "SEI", "POL", "HYPE", "RAIN", "AIOZ", "AEON", "COIN", "HPP"],))
        mism = [
            (r[1], r[2], classify_asset(r[3], r[2], r[1], r[4]), r[5])
            for r in cur.fetchall()
            if classify_asset(r[3], r[2], r[1], r[4]) != r[5]
        ]
check(not mism, "B4 ASSET_CLASS_SQL 与 Python classify_asset 零漂移", str(mism[:3]))

# 本地 runtime：overview 与可动作列表严格同源
ov = cl.get("/api/catalyst/overview").get_json()["overview"]
act = cl.get("/api/catalyst/signals?status=open&tier=A,B&hours=0&group_by_event=1&limit=30").get_json()
check(ov["actionable_events"] == act["total"],
      "B4 页签计数与实际加载数严格同源", f"overview={ov['actionable_events']} list={act['total']}")
check(all(x.get("tier") in ("A", "B") and x.get("asset_class") == CRYPTO_NATIVE
          for x in act["data"]),
      "B4 可动作列表零 C 卡 / 零非加密标的")
check(all(x.get("entry_price") is None or (x["entry_price"] and not 0.90 <= float(x["entry_price"]) <= 1.10)
          for x in act["data"]),
      "B4 可动作列表零稳定币锚定价参数")
ev = cl.get("/api/catalysts?limit=50&window_days=2").get_json()["data"]["events"]
check(all(str(x.get("title") or "").strip().lower() != "null" for x in ev),
      "B4 事件日历 API 层零字面 null 标题")
check(any(x.get("category") == "unlock" for x in ev) and
      any(x.get("related_assets") and x["related_assets"][0].get("asset_name") for x in ev),
      "B4 事件日历含 unlock 类型且带代币全名")

# ══════════════════════════════════════════════════════════════════
# 刀 3：B6 解锁同源
# ══════════════════════════════════════════════════════════════════
wl = cl.get("/api/watchlist?days=60").get_json()
check(wl.get("ok") and wl.get("source") == "biz.v_unlock_event_canonical" and len(wl["data"]) > 100,
      "B6 追踪页默认全站近期解锁（canonical 同源）", f"rows={len(wl.get('data', []))}")
by_key = {(x["symbol"], str(x["target_unlock_date"])): x for x in wl["data"]}
hype = by_key.get(("HYPE", "2026-12-29")) or {}
aeon = by_key.get(("AEON", "2026-12-27")) or {}
rain = next((x for x in wl["data"]
             if x["symbol"] == "RAIN" and x["name"] == "Rain"
             and str(x["target_unlock_date"]) == "2027-01-10"), {})
check(hype.get("name") == "Hyperliquid" and abs(float(hype.get("unlock_value_usd") or 0) - 924700000) < 1,
      "B6 HYPE 12-29 金额与全名同源一致", str(hype))
check(abs(float(aeon.get("target_unlock_pct") or 0) - 12.7517) < 0.001,
      "B6 AEON 同日冲突已收敛 canonical 单值 12.7517%", str(aeon))
check(rain.get("unlock_value_usd") is not None,
      "B6 RAIN 带全名与金额", str(rain))
check(all(x.get("name") for x in wl["data"]), "B6 全部解锁条目带代币全名")
wl_only = cl.get("/api/watchlist?days=60&watchlist_only=1").get_json()
with psycopg2.connect(os.environ["DATABASE_URL"]) as dbc:
    with dbc.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM biz.unlock_watchlist")
        manual_cnt = cur.fetchone()[0]
check(len(wl_only["data"]) == manual_cnt,
      "B6 手工追踪过滤与 unlock_watchlist 行数一致", f"api={len(wl_only['data'])} db={manual_cnt}")

# ══════════════════════════════════════════════════════════════════
# 刀 4：版本标识
# ══════════════════════════════════════════════════════════════════
ver = cl.get("/api/version").get_json()
check(ver.get("ok") and ver.get("commit_short") and ver.get("static_js_md5"),
      "P1R-4 /api/version 暴露 commit 与静态指纹", str(ver))

print(f"\nRESULT pass={PASS} fail={FAIL}")
sys.exit(1 if FAIL else 0)
