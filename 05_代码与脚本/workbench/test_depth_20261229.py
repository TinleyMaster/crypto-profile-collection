"""CCKLINE-DEPTH-20261229 注入验收：刀 0~4 全链路（只读 prod + 内存假响应）。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_depth_20261229.py
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.platform == "win32" and "fcntl" not in sys.modules:
    _f = types.ModuleType("fcntl")
    _f.flock = lambda *a, **k: None
    _f.LOCK_EX, _f.LOCK_UN, _f.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _f

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
_env = ROOT / "05_代码与脚本" / "scripts" / ".env"
if "DATABASE_URL" not in os.environ and _env.exists():
    _m = re.search(r"^DATABASE_URL=(.*)$", _env.read_text(encoding="utf-8"), re.M)
    if _m:
        os.environ["DATABASE_URL"] = _m.group(1).strip().strip('"').strip("'")

os.environ["OPS_API_TOKEN"] = "depth-test-token-strong-32chars-at-least"
os.environ["OPS_ALLOW_LOOPBACK"] = "0"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from depth import collector as C  # noqa: E402
from depth import outcome as O  # noqa: E402
from depth import probe as P  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, label, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} :: {detail}")


class FakeConn:
    """内存假连接：捕获 SQL 写入，隔离 prod。"""

    def __init__(self, fetchone=None, fetchall=None, pending=None, klines=None):
        self._one = fetchone or {}
        self._all = fetchall or []
        self._pending = pending or []
        self._klines = klines or []
        self.executemany_calls = []
        self.execute_calls = []
        self.commits = 0

    def execute(self, sql, params=None):
        self.execute_calls.append((sql, params))
        return 1

    def executemany(self, sql, seq):
        self.executemany_calls.append((sql, list(seq)))

    def fetchone(self, sql, params=None):
        return self._one

    def fetchall(self, sql, params=None):
        if "FROM biz.depth_level_outcome" in sql:
            return self._pending
        if "FROM biz.asset_klines" in sql:
            return self._klines
        return self._all

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


print("=== T1 盘口解析（4 所格式） ===")
check(len(C.parse_depth({"exchange": "bybit"}, {"result": {"b": [["49000", "1"]], "a": [["49010", "2"]]}})[0]) == 1, "bybit")
check(len(C.parse_depth({"exchange": "okx"}, {"data": [{"bids": [["49000", "1"]], "asks": [["49010", "2"]]}]})[1]) == 1, "okx")
check(len(C.parse_depth({"exchange": "binance"}, {"bids": [["49000", "1"]], "asks": [["49010", "2"]]})[0]) == 1, "binance")
check(len(C.parse_depth({"exchange": "hyperliquid"}, {"levels": [[{"px": "49000", "sz": "1"}], [{"px": "49010", "sz": "2"}]]})[0]) == 1, "hyperliquid")

print("=== T2 价格桶聚合与 ±2% 过滤 ===")
b = C.aggregate_buckets([(49120, 1.0), (49124, 1.0), (60000, 5.0)], mid_px=49200)
check(abs(b.get(49100.0, 0) - (49120 + 49124)) < 0.01, "同桶 USD 累加", b)
check(60000.0 not in b, "超 ±2% 档位丢弃", b)

print("=== T3 单所失败降级（不整轮中断） ===")
orig_http = C.http_json
orig_gap = C.REQUEST_GAP
C.REQUEST_GAP = 0


def fake_http(url, body=None, timeout=10.0, retries=2):
    if "okx.com/api/v5/market/books" in url:
        raise RuntimeError("HTTP 403: geo-blocked")
    if "bybit.com" in url:
        return ({"result": {"b": [["49190", "1"]], "a": [["49210", "1"]]}}, 100, {})
    if "hyperliquid" in url:
        return ({"levels": [[{"px": "49190", "sz": "1"}], [{"px": "49210", "sz": "1"}]]}, 100, {})
    return ({"bids": [["49190", "1"]], "asks": [["49210", "1"]]}, 100, {})


C.http_json = fake_http
try:
    fc = FakeConn()
    res = C.collect_depth(fc, datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc))
    check("okx" in res["failed_exchanges"] and set(res["ok_exchanges"]) == {"bybit", "binance", "hyperliquid"},
          "单所失败其余所继续", res)
    err_rows = [p for s, p in fc.execute_calls if "depth_source_snapshot" in s and "FALSE" in s]
    check(any(p and "geo-blocked" in str(p[-1]) for p in err_rows), "失败原因落库不补 0", err_rows)
finally:
    C.http_json = orig_http
    C.REQUEST_GAP = orig_gap

print("=== T4 HL 排行榜重复地址去重 ===")
orig_top = P.fetch_top_addresses
orig_meta = C.http_json
orig_hl_gap = C.HL_ADDRESS_GAP
addr = "0x" + "ab" * 20
P.fetch_top_addresses = lambda n, timeout: ([
    {"address": addr, "account_value": 100.0},
    {"address": addr, "account_value": 100.0},
], 4096)


def fake_hl_http(url, body=None, timeout=10.0, retries=2):
    if body and body.get("type") == "metaAndAssetCtxs":
        return ([{"universe": [{"name": "BTC"}]},
                 [{"oraclePx": "49000", "openInterest": "100"}]], 50, {})
    return ({"marginSummary": {"accountValue": "100"},
             "assetPositions": [{"position": {"coin": "BTC", "szi": "1", "entryPx": "49000",
                                              "liquidationPx": "46000", "positionValue": "49000",
                                              "leverage": {"type": "cross", "value": 3}}}]}, 50, {})


C.http_json = fake_hl_http
C.HL_ADDRESS_GAP = 0
try:
    fc = FakeConn()
    hr = C.collect_hl_positions(fc, datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc), top_n=2)
    check(hr["ok"] and hr["ok_addrs"] == 1 and len(fc.executemany_calls) == 1,
          "重复地址去重且仅 1 次仓位写入", hr)
    check(len(fc.executemany_calls[0][1]) == 1, "无重复主键行", fc.executemany_calls[0][1])
finally:
    P.fetch_top_addresses = orig_top
    C.http_json = orig_meta
    C.HL_ADDRESS_GAP = orig_hl_gap

print("=== T5 探针端点 fail-closed ===")
c = APP.app.test_client()
check(c.get("/api/depth/probe").status_code == 403, "无 token 403")
check(c.get("/api/depth/probe", headers={"X-Ops-Token": "wrong"}).status_code == 403, "错 token 403")
orig_run = P.run_probe
P.run_probe = lambda with_ip=True: {"ok": True, "exit_ip": "stub", "verdict": "ok: stub"}
try:
    r = c.get("/api/depth/probe", headers={"X-Ops-Token": os.environ["OPS_API_TOKEN"]})
    check(r.status_code == 200 and r.get_json().get("ok"), "强 token 200")
finally:
    P.run_probe = orig_run

print("=== T6 /api/depth/overview 与 /depth 页面 ===")
r = c.get("/api/depth/overview")
d = r.get_json()
check(r.status_code == 200 and d.get("ok"), "overview 200", d.get("error"))
for k in ("wall", "hl_position", "okx_filled"):
    m = d[k].get("metric") or {}
    check(all(m.get(x) is not None for x in ("source", "as_of", "coverage", "caliber", "stale")),
          f"{k} MetricBadge 四要素", m)
check("非确定支撑" in d.get("disclaimer", "") and "事后观测" in d.get("disclaimer", ""),
      "推断标注护栏存在", d.get("disclaimer"))
check(d["hl_position"].get("metric", {}).get("caliber", "").find("账户级组合清算等效价") >= 0,
      "HL 仓位账户级等效口径")
check(d["okx_filled"].get("metric", {}).get("caliber", "").find("事后观测") >= 0,
      "OKX 事后观测口径")
r2 = c.get("/depth")
ht = r2.get_data(as_text=True)
check(r2.status_code == 200 and all(x in ht for x in
      ("depth-wall-canvas", "liq-cluster-canvas", "kline-wall-canvas", "depth_module.js?v=d2", "p2d3")),
      "/depth 独立页三画布与版本")

print("=== T7 Node 真跑前端三图渲染与水印 ===")
js_test = r"""
const PAYLOAD = __PAYLOAD__;
const texts = [];
const ctxStub = {
  fillStyle:'', strokeStyle:'', lineWidth:1, font:'', textAlign:'left',
  fillRect(){}, strokeRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, setLineDash(){},
  fillText(t){ texts.push(String(t)); }
};
ctxStub.canvas = { width:1160, height:440 };
const els = {};
global.window = {
  P2: {
    metricBadgeHtml: m => '<b>' + m.value + '</b>',
    markOk: () => {}, renderSectionFailure: () => {}, installSectionWatchdog: () => {},
    utcStamp: () => '2026-12-29 06:00 UTC', downloadPng: () => {}, renderPng: () => 'data:image/png;base64,x'
  },
  loadDepthOverview: null, downloadDepthPng: null
};
global.document = {
  addEventListener: () => {},
  getElementById: id => {
    if (!els[id]) els[id] = { innerHTML:'', textContent:'', width:1160, height:440,
      getContext: () => ctxStub, addEventListener: () => {}, toDataURL: () => 'data:image/png;base64,x' };
    return els[id];
  }
};
global.fetch = () => Promise.resolve({ ok:true, status:200, json: () => Promise.resolve(PAYLOAD) });
global.setInterval = () => 0;
global.P2 = global.window.P2;  // 浏览器内 window.P2 === 全局 P2
const fs = require('fs');
eval(fs.readFileSync('__MODULE__', 'utf8'));
window.loadDepthOverview(true).then(() => setTimeout(() => {
  const all = texts.join(' | ');
  const ok = all.includes('cckline.online') && all.includes('买盘挂单') && all.includes('轨道 A') && all.includes('轨道 B') && all.includes('HL等效');
  console.log(JSON.stringify({ ok, text_count: texts.length, has_watermark: all.includes('cckline.online') }));
}, 10));
""".replace("__PAYLOAD__", json.dumps(d, ensure_ascii=False)).replace(
    "__MODULE__", str(HERE / "static" / "depth_module.js").replace("\\", "\\\\"))
proc = subprocess.run(["node"], input=js_test, text=True, capture_output=True, timeout=30)
try:
    node_res = json.loads(proc.stdout.strip().splitlines()[-1])
    check(node_res.get("ok") and node_res.get("text_count", 0) > 15, "三图绘制调用 + 水印", proc.stdout + proc.stderr)
except Exception as e:
    check(False, "三图绘制调用 + 水印", f"{proc.stdout} {proc.stderr} {e}")

print("=== T8 后验 now 到期闸门（纯内存） ===")
now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
kl = []
for i in range(0, 26 * 12):  # 26h × 5m
    t = now - timedelta(hours=26) + timedelta(minutes=5 * i)
    kl.append({"open_time": t, "high_px": 49300.0, "low_px": 49100.0, "close_px": 49200.0})
check(O.close_at(O.load_klines(FakeConn(klines=kl), now - timedelta(hours=26)), now - timedelta(hours=1)) == 49200.0,
      "close_at 精确取窗口收盘")
check(O.close_at(O.load_klines(FakeConn(klines=kl), now - timedelta(hours=26)), now + timedelta(hours=1)) == 49200.0,
      "close_at 超过最新仍取最后收盘价")

# 观测 2h 前：仅 1h 窗口到期，4h/24h 必须 NULL 且 pending
recent = [{"level_id": 1, "side": "bid", "level_price": 49150.0,
           "observe_ts": now - timedelta(hours=2), "base_px": 49200.0}]
fc = FakeConn(pending=recent, klines=[k for k in kl if k["open_time"] >= now - timedelta(hours=3)])
res = O.settle_outcomes(fc, now)
upd = [p for s, p in fc.execute_calls if s.startswith("UPDATE")]
check(res == {"pending": 1, "resolved": 0, "no_data": 0}, "未到期不结算", res)
check(len(upd) == 1 and upd[0][1] is not None and upd[0][2] is None and upd[0][3] is None and upd[0][6] == "pending",
      "1h 已算 / 4h、24h 留 NULL / pending", upd)

# 观测 25h 前：三窗口全部到期，resolved 且 max_gain/max_drawdown 非空
old = [{"level_id": 2, "side": "bid", "level_price": 49150.0,
        "observe_ts": now - timedelta(hours=25), "base_px": 49200.0}]
fc2 = FakeConn(pending=old, klines=kl)
res2 = O.settle_outcomes(fc2, now)
upd2 = [p for s, p in fc2.execute_calls if s.startswith("UPDATE")]
check(res2 == {"pending": 1, "resolved": 1, "no_data": 0}, "24h 到期结算 resolved", res2)
check(len(upd2) == 1 and all(upd2[0][i] is not None for i in (1, 2, 3, 4, 5)) and upd2[0][6] == "resolved",
      "三收益 + max_gain/drawdown 非空", upd2)

# 无 K 线：no_data，严禁补 0
fc3 = FakeConn(pending=old, klines=[])
res3 = O.settle_outcomes(fc3, now)
upd3 = [p for s, p in fc3.execute_calls if s.startswith("UPDATE")]
check(res3["no_data"] == 1 and upd3[0][6] == "no_data" and upd3[0][3] is None, "缺 K 线标 no_data 不补 0", res3)

print("=== T9 探针流式解析结构 ===")
check(P._ROW_RE.search('"ethAddress": "0x' + 'ab' * 20 + '", "accountValue": "123.45"') is not None,
      "排行榜流式正则")

print(f"\nRESULT: PASS={PASS} FAIL={FAIL}")
sys.exit(0 if FAIL == 0 else 1)
