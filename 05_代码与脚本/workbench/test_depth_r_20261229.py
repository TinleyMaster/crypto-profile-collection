#!/usr/bin/env python3
"""CCKLINE-DEPTH-R-20261229 补刀注入测试（①新鲜度 ②统一陈旧 ③OKX 单位 + 小瑕）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE_ROOT = HERE.parent
if sys.platform == "win32" and "fcntl" not in sys.modules:
    _f = types.ModuleType("fcntl")
    _f.flock = lambda *a, **k: None
    _f.LOCK_EX, _f.LOCK_UN, _f.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _f

env = {}
for line in (CODE_ROOT / "scripts" / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, v = line.strip().split("=", 1)
        env[k] = v
os.environ["DATABASE_URL"] = env["DATABASE_URL"]
os.environ["OPS_API_TOKEN"] = "depth-r-token"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(CODE_ROOT / "scripts" / "src"))

import app as APP  # noqa: E402
from depth import collector as C  # noqa: E402
from depth import routes as R  # noqa: E402
from depth import probe as P  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} | {detail}")


print("=== R1 容器路径解析（bin 入口 + collector） ===")
with tempfile.TemporaryDirectory() as td:
    root = Path(td).resolve()
    (root / "scripts" / "bin").mkdir(parents=True)
    shutil.copytree(HERE / "depth", root / "depth")
    for fn in ("collect_depth_snapshot.py", "collect_depth_outcome.py"):
        shutil.copy(CODE_ROOT / "scripts" / "bin" / fn, root / "scripts" / "bin" / fn)
        code = compile((root / "scripts" / "bin" / fn).read_text(encoding="utf-8"), fn, "exec")
        ns = {"__file__": str(root / "scripts" / "bin" / fn), "__name__": "container_probe"}
        exec(code, ns)
        check(Path(ns["_WORKBENCH"]).resolve() == root, f"{fn} 容器内定位 /app 根", ns["_WORKBENCH"])
    sys.path.insert(0, str(root))
    import depth.collector as DC_sim
    check(DC_sim.OKX_CT_VAL_BTC == 0.01, "模拟容器形态 collector 可导入且 ctVal 正确")
    sys.path.remove(str(root))
    sys.modules.pop("depth.collector", None)
    sys.modules.pop("depth.probe", None)
    sys.modules.pop("depth", None)

print("=== R2 OKX 合约张数单位换算 ===")
okx_src = next(s for s in C.DEPTH_SOURCES if s["exchange"] == "okx")
okx_resp = {"data": [{"bids": [["49000", "1000"], ["48990", "200"]],
                      "asks": [["49010", "500"], ["49020", "100"]]}]}
bids, asks = C.parse_depth(okx_src, okx_resp)
check(bids == [(49000.0, 10.0), (48990.0, 2.0)] and asks == [(49010.0, 5.0), (49020.0, 1.0)],
      "OKX books sz 按 ctVal=0.01 换算为 BTC", (bids, asks))
agg = C.aggregate_buckets(bids, 49000.0)
check(abs(agg[49000.0] - 490000.0) < 0.01, "OKX 买盘 USD = px * sz * 0.01", agg)


class FakeConn:
    def __init__(self):
        self.executemany_calls = []
        self.commits = 0

    def executemany(self, sql, seq):
        self.executemany_calls.append((sql, list(seq)))

    def commit(self):
        self.commits += 1


orig_http = C.http_json
fc = FakeConn()
C.http_json = lambda url, body=None, timeout=10.0, retries=2: (
    {"data": [{"details": [{"ts": 1767000000000, "bkPx": "49000", "posSide": "long",
                           "side": "buy", "sz": "1000", "bkLoss": "0"}]}]}, 100, {})
try:
    res = C.collect_okx_filled(fc)
finally:
    C.http_json = orig_http
row = fc.executemany_calls[0][1][0]
check(res["ok"] and row[6] == 490000.0, "OKX 强平明细 usd = bkPx * sz * 0.01", row)

print("=== R3 统一陈旧判定（46min 三轨一致 + 真实文案） ===")
d = APP.app.test_client().get("/api/depth/overview").get_json()
check(d.get("ok") and d.get("data_as_of") and d.get("generated_at"),
      "接口区分数据时间与生成时间", (d.get("data_as_of"), d.get("generated_at")))
check(d.get("stale_threshold_min") == R.STALE_MAX_AGE_MIN == 45.0, "统一陈旧阈值 45min",
      d.get("stale_threshold_min"))
for k in ("wall", "hl_position", "okx_filled"):
    m = d[k]["metric"]
    check(m.get("age_min") is not None and m.get("stale_threshold_min") == 45.0,
          f"{k} 带真实数据年龄与阈值", m)
    check((m["age_min"] > 45.0) == m["stale"], f"{k} stale 与统一阈值一致", m)
check(all(s.get("band_pct") is not None for s in d["wall"]["sources"] if s["ok"]),
      "盘口分所实际覆盖带宽已给出", d["wall"]["sources"])

# 注入 46min 同龄三轨快照，验证判定一致（不依赖线上实时刷新时间）
now = datetime.now(timezone.utc)
old = (now - timedelta(minutes=46)).replace(microsecond=0).isoformat()
inj = json.loads(json.dumps(d))
for k, ts_key in (("wall", "as_of"), ("hl_position", "snapshot_ts"), ("okx_filled", "as_of")):
    inj[k]["metric"]["as_of"] = old
    inj[k]["metric"]["age_min"] = 46.0
    inj[k]["metric"]["stale"] = R._age_min(old, now) > R.STALE_MAX_AGE_MIN
    if ts_key == "snapshot_ts" and "snapshot_ts" in inj[k]:
        inj[k]["snapshot_ts"] = old
    if ts_key == "as_of" and "as_of" in inj[k]:
        inj[k]["as_of"] = old
check(all(inj[k]["metric"]["stale"] for k in ("wall", "hl_position", "okx_filled")),
      "46 分钟同龄三轨一致判陈旧")

p2_src = (HERE / "static" / "p2_common.js").read_text(encoding="utf-8")
check("stale_threshold_min" in p2_src and "分钟陈旧" in p2_src,
      "P2 徽章不再写死 48h 文案")

print("=== R4 Node 真跑 P2 徽章 + 三图水印/来源/标签坐标 ===")
p2_path = str((HERE / "static" / "p2_common.js").resolve()).replace("\\", "\\\\")
mod_path = str((HERE / "static" / "depth_module.js").resolve()).replace("\\", "\\\\")
js = r"""
const PAYLOAD = __PAYLOAD__;
const texts = [];
const ctxStub = {
  fillStyle:'', strokeStyle:'', lineWidth:1, font:'', textAlign:'left',
  fillRect(){}, strokeRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, setLineDash(){},
  fillText(t, x, y){ texts.push({t:String(t), x:x||0, y:y||0}); }
};
ctxStub.canvas = { width:1160, height:440 };
const els = {};
global.window = {};
global.document = {
  addEventListener: () => {},
  getElementById: id => id === 'p2-common-style' ? null : (els[id] || (els[id] = {
    innerHTML:'', textContent:'', width:1160, height:440,
    getContext: () => ctxStub, addEventListener: () => {}, toDataURL: () => 'data:image/png;base64,x'
  })),
  createElement: () => ({ style:{}, setAttribute(){}, appendChild(){} }),
  head: { appendChild(){} }
};
global.setInterval = () => 0;
eval(require('fs').readFileSync('__P2__', 'utf8'));
global.P2 = global.window.P2;
const badge = window.P2.metricBadgeHtml({
  value: 173089795, unit:'USD', source:'各所公开 L2 盘口', as_of: PAYLOAD.data_as_of,
  coverage:'4/4 所', caliber:'挂单观测', stale:true, age_min:46.0, stale_threshold_min:45.0
});
eval(require('fs').readFileSync('__MOD__', 'utf8'));
global.fetch = () => Promise.resolve({ ok:true, status:200, json: () => Promise.resolve(PAYLOAD) });
window.loadDepthOverview(true).then(() => setTimeout(() => {
  const all = texts.map(o => o.t).join(' | ');
  const dataTag = String(PAYLOAD.data_as_of).replace('T',' ').slice(0,16) + ' UTC';
  const midLabel = texts.find(o => o.t.startsWith('中间价 '));
  const bidLabel = texts.find(o => o.t.includes('买盘挂单（bid）'));
  const hasOverlap = midLabel && bidLabel && Math.abs(midLabel.y - bidLabel.y) < 12;
  const watermarks = texts.filter(o => o.t.startsWith('cckline.online · 数据 '));
  console.log(JSON.stringify({
    badge_ok: badge.includes('超过 45 分钟陈旧') && badge.includes('数据年龄 46 分钟') && !badge.includes('48h'),
    watermark_count: watermarks.length,
    watermark_data_ok: watermarks.length === 3 && watermarks.every(o => o.t.includes(dataTag)),
    status_data_ok: (els['depth-overview'] || {}).innerHTML.includes('数据时间：' + dataTag),
    kline_src_ok: all.includes('来源：' + PAYLOAD.wall.coverage),
    wall_caliber_ok: all.includes('各所实际带宽') && all.includes('0.01BTC/张'),
    no_overlap: !hasOverlap,
    mid_y: midLabel && midLabel.y, bid_y: bidLabel && bidLabel.y,
    text_count: texts.length
  }));
}, 10));
""".replace("__PAYLOAD__", json.dumps(inj, ensure_ascii=False)).replace("__P2__", p2_path).replace("__MOD__", mod_path)
proc = subprocess.run(["node"], input=js, text=True, capture_output=True, timeout=30)
try:
    res = json.loads(proc.stdout.strip().splitlines()[-1])
except Exception as e:
    res = {}
    print("NODE ERR:", proc.stdout, proc.stderr, e)
check(res.get("badge_ok"), "P2 徽章显示真实分钟阈值与年龄，无 48h", res)
check(res.get("watermark_data_ok"), "三图水印均含数据时间（非加载时间）", res)
check(res.get("status_data_ok"), "状态栏显示数据时间", res)
check(res.get("kline_src_ok"), "K 线图注数据来源所", res)
check(res.get("wall_caliber_ok"), "墙图标注带宽差异与 OKX 换算", res)
check(res.get("no_overlap"), "墙图中间价与买盘标签无重叠", res)

print(f"RESULT: {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
