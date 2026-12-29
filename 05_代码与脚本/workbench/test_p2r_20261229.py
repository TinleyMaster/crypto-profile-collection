"""CCKLINE-P2R-20261229 残留补刀验收：R1~R6 + 附带小项 + 挂起证据。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2r_20261229.py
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

os.environ["OPS_API_TOKEN"] = "p2r-test-token-strong-32chars-at-least"
os.environ["APP_COMMIT"] = "f8de51d"
os.environ["APP_DEPLOYED_AT"] = "2026-12-29T03:10:47Z"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from ai_ref_guard import (  # noqa: E402
    build_ref_table, make_program_template, render_ai_text, render_references_inline,
)
from catalyst.direction_guard import (  # noqa: E402
    _proposal_codes, _title_stems, converge_direction_conflicts,
)
from changelog_view import deploy_status_banner, render_markdown  # noqa: E402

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


def node_assert(js_expr):
    stub = "\n".join([
        "var noop = function () {};",
        "global.document = {",
        "  head: { appendChild: noop },",
        "  createElement: function () { return { getContext: function () { return { measureText: function (t) { return { width: String(t).length * 7 }; } }; } }; },",
        "  getElementById: function () { return null; }",
        "};",
        "global.location = { pathname: '/', origin: 'https://cckline.online', search: '' };",
        "global.window = global;",
    ])
    script = stub + "\n" + (HERE / "static" / "p2_common.js").read_text(encoding="utf-8") \
        + "\n(function(){\n" + js_expr + "\n})();\nprocess.exit(0);"
    p = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8")
    return p.returncode == 0, (p.stdout + p.stderr).strip()


client = APP.app.test_client()

print("== R1 changelog 状态措辞与提交链 ==")
md = (HERE / "CHANGELOG.md").read_text(encoding="utf-8")
html = client.get("/changelog").get_data(as_text=True)
check(client.get("/changelog").status_code == 200, "/changelog 可达")
check("部署实时对账" in html and "f8de51d" in html and "11:10:47 CST" in html,
      "/changelog 动态展示线上部署 commit 与时间")
check("已部署 <code>f8de51d</code>" in html, "P2 条目标注已部署 commit")
check(not any(x in md + html for x in ("已修待部署", "线上尚未部署")),
      "正文与页面无过期静态部署状态词")
check("03dd28b" in md and "e1e2172" in md and "f8de51d" in md and "提交链对账" in md,
      "解释 03dd28b/e1e2172 与 f8de51d 的提交链关系")
banner = deploy_status_banner("f8de51d", "2026-12-29T03:10:47Z")
check("2026-12-29 11:10:47 CST" in banner and "/api/version" in banner,
      "deploy_status_banner 输出 CST/UTC 双时区与来源")
check("部署实时对账" in render_markdown(md, "f8de51d", "2026-12-29T03:10:47Z"),
      "render_markdown 注入部署对账条")

print("== R2/R3 类别徽章全站点与 API asset_class ==")
r = client.get("/api/catalysts?limit=50")
d = r.get_json()
events = d["data"]["events"]
spcx = [e for e in events if any(a.get("symbol") == "SPCX" for a in (e.get("related_assets") or []))]
check(r.status_code == 200 and bool(spcx) and spcx[0]["related_assets"][0].get("asset_class") == "tokenized_equity",
      "API SPCX 带 tokenized_equity 类别")
ok, detail = node_assert("""
  var out = P2.renderRelatedAssets([
    {symbol:'SPCX', asset_class:'tokenized_equity', asset_name:'SPACEX4200'},
    {symbol:'BTC', asset_class:'crypto_native'}
  ], {max:8, tagClass:'top-cat-asset', showNativeBadge:true});
  if (out.html.indexOf('代币化股票') === -1) throw new Error('missing tokenized badge');
  if (out.html.indexOf('原生加密') === -1) throw new Error('missing native badge');
  if (out.html.indexOf('p2-isolated-zone') === -1) throw new Error('missing isolated zone');
  if (out.html.indexOf('[object Object]') !== -1) throw new Error('object leak');
""")
check(ok, "P2.renderRelatedAssets 全类别徽章 + 非原生隔离 + 无对象原文", detail)
for path, marker in (("static/workbench.js", "P2.renderRelatedAssets"),
                     ("templates/catalyst.html", "P2.assetClassBadge(x, true)")):
    txt = (HERE / path).read_text(encoding="utf-8")
    check(marker in txt, f"{path} 已接入统一类别渲染")
r = client.get("/api/onchain-alert/ranking?view=net_inflow&hours=24")
rows = r.get_json().get("ranking") or []
non_native = [x for x in rows if x.get("asset_class") != "crypto_native"]
check(r.status_code == 200 and non_native and all(x["asset_class"] == "tokenized_equity" for x in non_native),
      "链上净流入榜带 asset_class 且 SOXLx/MUx 结构化识别", [(x["symbol"], x["asset_class"]) for x in non_native])
r2 = client.get("/api/onchain-alert/token?asset_id=10477&hours=24")
d2 = r2.get_json()
check(r2.status_code == 200 and d2.get("symbol") == "SOXLx" and d2.get("asset_class") == "tokenized_equity"
      and (d2.get("history") or [{}])[0].get("asset_class") == "tokenized_equity",
      "链上异动流水/详情同源 asset_class")
oa = (HERE / "templates" / "onchain_alert.html").read_text(encoding="utf-8")
check("p2-noncrypto-row" in oa and "P2.assetClassBadge" in oa,
      "链上异动页榜单/流水/图表绘制类别徽章与隔离行")

print("== R4/R5 超时失败态 / NaN 清零 / 附带小项 ==")
ok, detail = node_assert("""
  if (P2.safePct(undefined) !== '无数据') throw new Error('undefined pct');
  if (P2.safePct(NaN) !== '无数据') throw new Error('NaN pct');
  if (P2.safePct(0.5) !== '50%') throw new Error('valid pct broken');
  if (P2.safeText('N/A') !== '无数据' || P2.safeText('undefined') !== '无数据') throw new Error('safeText');
  var f = P2.prettyFilter('/api/onchain-alert/ranking?view=net_inflow&hours=24&sort=amount');
  if (f.indexOf('/api/') !== -1 || f.indexOf('净流入') === -1 || f.indexOf('24h') === -1)
    throw new Error('prettyFilter: ' + f);
  var ids = P2.SECTION_WATCH.map(function(x){return x[0]});
  if (ids.indexOf('backtest-container') === -1 || ids.indexOf('cat-portal-list') === -1)
    throw new Error('watchdog missing sections');
  P2.installSectionWatchdog();
  if (!window.__p2WatchdogInstalled) throw new Error('watchdog not installed');
""")
check(ok, "safePct/safeText/prettyFilter/板块看门狗 JS 运行时断言", detail)
js = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
check("P2.safePct(emotion.available_weight)" in js and "P2.safePct(structure.available_weight)" in js,
      "情绪/结构覆盖度不再直接 toFixed（NaN% 根因关闭）")
check("P2.safeText(emotionScore)" in js and "P2.safeText(structureScore)" in js,
      "情绪/结构子分缺测显示「无数据」而非 N/A")
check("emotion.available_weight * 100).toFixed" not in js and "structure.available_weight * 100).toFixed" not in js,
      "全站覆盖度公式无裸 toFixed")
check("板块加载策略" in (HERE / "templates" / "index.html").read_text(encoding="utf-8"),
      "首屏披露首屏以下板块加载与 20s 超时策略")
check("P2.prettyFilter" in (HERE / "templates" / "catalyst.html").read_text(encoding="utf-8")
      and "P2.prettyFilter" in oa, "两处 PNG 筛选行不再暴露原始 API URL")
brief = client.get("/api/overview-brief").get_json()
ag = brief.get("ai_guard") or {}
check("[R1]" in ag.get("program_rendered_refs", "") and ag.get("disclaimer") == "AI 可能看错，不是买卖建议",
      "AI 句内编号引用与免责声明上线返回")
rt = build_ref_table(brief["refs"])
check("[#R99]" not in ag["program_template"] and render_ai_text("BTC [#R99]", rt)["dropped"] is True,
      "失效编号引用仍自动丢弃")
check(render_references_inline("BTC [#R1]", rt).endswith("[R1]"), "render_references_inline 句内编号")
check("p2-ref-table" in js and "句内编号引用对照" in js, "页面展示编号引用对照表")

print("== R6 同事件收敛与来源数 ==")
from datetime import datetime, timezone  # noqa: E402

def card(title, asset=2747, src="kol_news_media_binance_square_9", sentiment="neutral"):
    return {
        "catalyst_id": 1, "asset_id": asset, "symbol": "METIS",
        "catalyst_title": title, "source": src,
        "ai_sentiment": sentiment, "published_at": datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        "entry_price": None, "stop_loss": None, "take_profit": None,
    }

variants = [
    card("Metis Ecosystem Grant Program 启动，资助生态开发者", src="en_src"),
    card("METIS ECOSYSTEM GRANT PROGRAM 启动，资助生态开发者", src="cn_src"),
    card("据 ChainCatcher 消息，Metis Ecosystem Grant Program 启动，资助生态开发者", src="cc"),
]
out, merged = converge_direction_conflicts(variants)
check(len(out) == 1 and merged == 2, "中英/大小写/媒体署名变体收敛为单卡", (len(out), merged,
                                                                out[0].get("convergence_key_kind") if out else None))
check(len(out[0]["merged_sources"]) >= 2 and "来源 2 个" in out[0]["convergence_note"]
      or len(out[0]["merged_sources"]) == 3 and "来源 3 个" in out[0]["convergence_note"],
      "merged_sources 回退 source 字段，收敛注来源数 > 0", out[0]["convergence_note"])
erc = card("Protocol adopts ERC-20 standard for tokenized assets")
bip = card("Community votes on ERC-20 treasury migration")
check(not (_proposal_codes(erc) & _proposal_codes(bip)) and converge_direction_conflicts([erc, bip])[1] == 0,
      "ERC-20 不再误当提案号导致过度合并", (_proposal_codes(erc), _proposal_codes(bip)))
check(bool(_proposal_codes(card("Influencer proposes IIP-729 upgrade")) & {"IIP-729"}),
      "真实治理提案编号 IIP-729 仍可识别")
check(bool(_title_stems(card("Metis 生态资助计划启动"))), "标题归一化指纹非空")

print("== 挂起跟踪只读证据 ==")
import psycopg  # noqa: E402
with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=20) as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT split_part(name,' - ',1), max(started_at) FILTER (WHERE status='done')
            FROM sys.task
            WHERE name ~* 'catalyst_run_all|chain_holder_snapshot_base|derivatives_batch|catalyst_outcome_collect'
            GROUP BY 1 ORDER BY 1
        """)
        tasks = dict(cur.fetchall())
        cur.execute("SELECT count(*), max(created_at) FROM biz.catalyst_outcome")
        outcome_cnt, outcome_max = cur.fetchone()
        cur.execute("""
            SELECT count(*) FILTER (WHERE co.outcome_id IS NULL),
                   count(*) FILTER (WHERE cs.status='open' AND co.outcome_id IS NOT NULL)
            FROM biz.catalyst_signal cs
            JOIN biz.asset_catalyst ac ON ac.catalyst_id=cs.catalyst_id
            LEFT JOIN biz.catalyst_outcome co ON co.catalyst_id=cs.catalyst_id AND co.asset_id=cs.asset_id
        """)
        pending, open_resolved = cur.fetchone()
print(f"  A1 chain_holder_snapshot_base last_done={tasks.get('[调度] chain_holder_snapshot_base')}")
print(f"  A2 outcome={outcome_cnt} max={outcome_max} pending={pending} open_resolved={open_resolved}")
check(str(tasks.get("[调度] chain_holder_snapshot_base"))[:10] == "2026-12-27",
      "A1 chain_holder_snapshot_base 仍停 12-27（挂起未关闭）")
check(pending > 20000 and open_resolved == 0, "A2 积压未清、open 结算仍 0（挂起未关闭）")

print(f"RESULT pass={PASS} fail={FAIL}")
sys.exit(0 if FAIL == 0 else 1)
