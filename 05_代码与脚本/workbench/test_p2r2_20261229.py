"""CCKLINE-P2R2-20261229 小补刀注入验收：S1(R2 类别徽章) + S2(R6 同文漏连主资产收敛)。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2r2_20261229.py
"""
import json
import os
import re
import subprocess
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

os.environ["OPS_API_TOKEN"] = "p2r2-test-token-strong-32chars-at-least"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from catalyst import db  # noqa: E402
from catalyst.direction_guard import converge_direction_conflicts  # noqa: E402
from catalyst.routes import _build_signal_query, _guarded_signal_pool  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, name, detail=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" :: {detail}" if detail is not None else ""))


client = APP.app.test_client()

print("== S1 / R2：/catalyst 卡片关联代币徽章与全站同组件 ==")
cat_html = (HERE / "templates" / "catalyst.html").read_text(encoding="utf-8")
check("P2.renderRelatedAssets" in cat_html and "function symbolsHtml" in cat_html,
      "催化剂决策台信号卡复用 P2.renderRelatedAssets")
check("资产类别：${esc(r.asset_class)}" not in cat_html,
      "不再输出裸英文 asset_class 徽章")
check("function isolatedAssetsHtml" in cat_html and "${isolatedAssetsHtml(r)}" in cat_html,
      "非原生加密关联代币进独立隔离区")

# 抽取前端真实函数体在 Node 中运行，用 P2 公共组件渲染带类别的卡片徽章
fn_src = "\n".join(
    re.search(rf"function {name}\([\s\S]*?\n        \}}", cat_html).group(0)
    for name in ("relatedAssetItems", "symbolsHtml", "isolatedAssetsHtml", "renderEventCard")
)
node_code = """
var noop = function () {};
global.document = {
  head: { appendChild: noop },
  createElement: function () { return { getContext: function () { return { measureText: function (t) { return { width: String(t).length * 7 }; } }; } }; },
  getElementById: function () { return null; }
};
global.location = { pathname: '/catalyst', origin: 'https://cckline.online', search: '' };
global.window = global;
""" + (HERE / "static" / "p2_common.js").read_text(encoding="utf-8") + "\n" + fn_src + """
function esc(s) { return String(s == null ? '' : s); }
function safeUrl() { return ''; }
function isJunkTitle() { return false; }
function headlineOf(r) { return r.title || ''; }
function relTime() { return '刚刚'; }
var r = {
  catalyst_id: 1, symbol: 'ARB', asset_class: 'crypto_native', composite_score: 60,
  related_assets: [
    { symbol: 'ARB', asset_class: 'crypto_native', asset_name: 'Arbitrum' },
    { symbol: 'SPCX', asset_class: 'tokenized_equity', asset_name: 'SpaceX Tokenized' },
    { symbol: 'USDC', asset_class: 'stablecoin', asset_name: 'USD Coin' }
  ]
};
var sig = symbolsHtml(r) + isolatedAssetsHtml(r);
var evt = renderEventCard(Object.assign({}, r, { title: '测试事件', category: 'listing' }));
console.log(JSON.stringify({ sig: sig, evt: evt }));
"""
p = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, encoding="utf-8")
check(p.returncode == 0, "Node 执行催化剂徽章渲染函数", (p.stdout + p.stderr)[:400])
if p.returncode == 0:
    rendered = json.loads(p.stdout.strip().splitlines()[-1])
    for label, html in (("信号卡", rendered["sig"]), ("事件卡", rendered["evt"])):
        check("原生加密" in html, f"{label}原生加密带中文类别徽章")
        check("代币化股票" in html and "p2-isolated-zone" in html,
              f"{label}代币化股票标注类别并进隔离区")
        check("稳定币" in html, f"{label}稳定币带中文类别徽章")

r = client.get("/api/catalyst/signals?status=open&hours=0&group_by_event=1&limit=30")
d = r.get_json()
cards = d.get("data") or []
check(r.status_code == 200 and bool(cards) and all("related_assets" in c for c in cards),
      "信号接口每张卡带 related_assets")
check(any(
    a.get("asset_class") == "crypto_native"
    for c in cards for a in (c.get("related_assets") or [])
), "related_assets 带 crypto_native 类别")
r2 = client.get("/api/catalyst/signals?status=open&hours=0&limit=10")
check(r2.status_code == 200 and all("related_assets" in c for c in (r2.get_json().get("data") or [])),
      "非分组信号卡同样带 related_assets")

# 事件日历 / 首页 / 链上页展示面同组件口径核查
wb = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
check(wb.count("P2.renderRelatedAssets") >= 2 and "P2.assetClassBadge" in wb,
      "首页最新催化剂事件与大盘事件日历同组件")
check("P2.assetClassBadge" in (HERE / "templates" / "onchain_alert.html").read_text(encoding="utf-8"),
      "链上异动页沿用 P2.assetClassBadge")

print("== S2 / R6：资产键子集兼容收敛与已合并组+第四源 ==")


def card(cid, source, symbols, title, ts, extra=None):
    c = {
        "catalyst_id": cid, "source": source, "symbols": symbols,
        "catalyst_title": title, "published_at": ts,
        "ai_sentiment": "neutral", "composite_score": 54, "signal_count": 12,
        "symbol": "ARB", "asset_id": 2748,
        # 与真实 DB 一致：同一事件跨源交易参数三元组完全相同
        "entry_price": 4.12, "stop_loss": 3.88, "take_profit": 5.02,
        "related_assets": [{"symbol": s, "asset_class": "crypto_native"} for s in symbols],
    }
    if extra:
        c.update(extra)
    return c


SYMS_8 = ["ARB", "IMX", "METIS", "OKB", "OP", "PROM", "STRK", "ZK"]
SYMS_6 = ["ARB", "IMX", "OKB", "OP", "STRK", "ZK"]
T_EN = "Metis plans to upgrade its existing METIS asset model, moving from a native/ERC-20 dual model to standard EVM architecture."
T_FS = "Foresight News 消息，Metis 发推表示，其计划升级现有 METIS 资产模型，从当前的「原生—ERC20 双重模型」过渡至标准 EVM 架构。..."
T_CC = "ChainCatcher 消息，Metis 在 X 平台发文表示，其计划升级现有 METIS 资产模型，从当前的 “原生—ERC-20 双重模型” 过渡至标准 ..."
T_HQ = "火星财经消息，Metis 在 X 平台发文表示，其计划升级现有 METIS 资产模型，从当前的 “原生—ERC-20 双重模型” 过渡至标准 EVM 架构。升级..."
TS = "2026-12-28T12:00:00+00:00"

four = [
    card(127890, "kol_catalyst_binance_square_7", SYMS_8, T_EN, "2026-12-28T11:57:26+00:00"),
    card(127895, "kol_news_media_binance_square_9", SYMS_8, T_FS, "2026-12-28T11:57:39+00:00"),
    card(127916, "kol_news_media_binance_square_12", SYMS_8, T_CC, "2026-12-28T12:12:59+00:00"),
    card(127925, "kol_news_media_binance_square_11", SYMS_6, T_HQ, "2026-12-28T12:21:54+00:00"),
]
out, merged = converge_direction_conflicts(four)
check(len(out) == 1 and merged == 3, "同文四源（第四源漏连 METIS）收敛为单卡", (len(out), merged))
if len(out) == 1:
    c = out[0]
    check(c.get("merged_card_count") == 4 and len(c.get("merged_sources") or []) == 4,
          "合并 4 卡 / 来源 4 个不倒退", (c.get("merged_card_count"), c.get("merged_sources")))
    check("来源 4 个" in (c.get("convergence_note") or ""), "收敛注显示来源 4 个")
    check("METIS" in (c.get("symbols") or []), "主资产 METIS 并入收敛卡 symbols")
    check(len(c.get("related_assets") or []) == 8, "related_assets 并入全部关联代币")

# 「已合并组 + 同文第四源」：lead 已带前 3 源元数据，第四源为子集资产
premerged = card(127916, "kol_news_media_binance_square_12", SYMS_8, T_CC, "2026-12-28T12:12:59+00:00", {
    "merged_card_count": 3,
    "merged_catalyst_ids": [127890, 127895, 127916],
    "merged_sources": [
        "kol_catalyst_binance_square_7", "kol_news_media_binance_square_9",
        "kol_news_media_binance_square_12",
    ],
    "signal_count": 36,
    "convergence_note": "同事件收敛为单卡：合并 3 张卡（收敛键：identical_trade_params，来源 3 个）",
})
out2, merged2 = converge_direction_conflicts([premerged, four[3]])
check(len(out2) == 1 and merged2 == 3, "已合并组 + 同文第四源再次收敛", (len(out2), merged2))
if len(out2) == 1:
    c = out2[0]
    check(c.get("merged_card_count") == 4 and "来源 4 个" in (c.get("convergence_note") or ""),
          "已合并组元数据累积而非覆盖", c.get("convergence_note"))
    check(len(c.get("merged_catalyst_ids") or []) == 4 and len(c.get("merged_sources") or []) == 4,
          "merged_catalyst_ids 与 merged_sources 均累积 4 项",
          (c.get("merged_catalyst_ids"), c.get("merged_sources")))

# 负例：资产严格子集但标题与交易参数均不同，不得误合
diff_event = card(999999, "kol_news_media_binance_square_11", SYMS_6,
                  "Comet Foundation announces a brand new cross-chain liquidity incentive program for 2027.",
                  "2026-12-28T12:21:54+00:00", {
                      "entry_price": 9.99, "stop_loss": 8.50, "take_profit": 12.00,
                  })
out3, merged3 = converge_direction_conflicts([premerged, diff_event])
check(len(out3) == 2 and merged3 == 0, "子集资产但不同事件不误合", (len(out3), merged3))

# 负例：资产集合不相交，同文也不得合并
disjoint = card(888888, "kol_news_media_binance_square_11", ["BTC", "ETH"], T_HQ, TS)
out4, merged4 = converge_direction_conflicts([premerged, disjoint])
check(len(out4) == 2 and merged4 == 0, "资产不相交不同事件不误合", (len(out4), merged4))

# prod 真实数据回放
with db.get_conn() as conn:
    spec = _build_signal_query({
        "status": "open", "hours": "0", "group_by_event": "1",
        "q": "METIS", "limit": "200",
    })
    real_cards, _ = _guarded_signal_pool(conn, spec)
real_out, _ = converge_direction_conflicts(real_cards)
metis = [c for c in real_out if "资产模型" in (c.get("catalyst_title") or "")]
check(len(metis) == 1 and metis[0].get("merged_card_count") == 4
      and len(metis[0].get("merged_sources") or []) == 4,
      "prod 真实 Metis 资产模型事件四源收敛单卡",
      [(c.get("catalyst_id"), c.get("merged_card_count"), c.get("merged_sources")) for c in metis])
check(bool(metis) and all(
    a.get("asset_class") in ("crypto_native", "stablecoin", "tokenized_equity", "tradfi_derivative", "non_crypto")
    for a in (metis[0].get("related_assets") or [])
), "真实事件卡 related_assets 全部带 asset_class")

print(f"\nTOTAL: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
