"""CCKLINE-P2-20261229 刀 4 验收：C3 公开更新日志 + C4 AI 编号引用护栏。

运行：
  cd 05_代码与脚本/workbench
  /c/python/python311/python.exe test_p2_knife4_20261229.py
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

os.environ["OPS_API_TOKEN"] = "p2-knife4-test-token-strong-32chars"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "05_代码与脚本" / "scripts" / "src"))

import app as APP  # noqa: E402
from ai_ref_guard import (  # noqa: E402
    DISCLAIMER, build_ref_table, make_program_template, render_ai_text, validate_ai_comments,
)
from changelog_view import render_markdown  # noqa: E402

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
    print("== C3 公开更新日志 ==")
    r = client.get("/changelog")
    html = r.get_data(as_text=True)
    check(r.status_code == 200 and "公开更新日志" in html, "GET /changelog 200 可达")
    # P2R-R1：正文不再写死静态部署状态词，改由页首实时部署对账 + 已部署条目标注 commit
    for marker in ("2026-12-26", "2026-12-28", "2026-12-29", "以前：", "影响范围：",
                   "部署实时对账", "已部署 <code>f8de51d</code>", "挂起", "chain_holder_snapshot_base"):
        check(marker in html, f"日志含真实记录要素 {marker}")
    check("<script>" not in render_markdown("# x\n<script>alert(1)</script>"),
          "Markdown 渲染 HTML 转义防 XSS")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    check("/changelog" in readme and "CHANGELOG.md" in readme, "README 与站内日志同步")
    md = (HERE / "CHANGELOG.md").read_text(encoding="utf-8")
    check("只追加、不删改历史" in md and "已部署 `ed89525`" in md, "修正项只追加口径与部署态标注")

    print("== C4 AI 编号引用护栏（10 条逐条对账 + 失效注入） ==")
    r = client.get("/api/overview-brief?refresh=1")
    d = r.get_json() or {}
    refs = d.get("refs") or {}
    table = build_ref_table(refs)
    check(len(table) >= 6 and all(r["formatted"] for r in table.values()),
          "程序填数表由 /api/overview-brief.refs 单源派生")
    tpl = make_program_template(table)
    check("[#R" in tpl and not re.search(r"\$\s?\d|\d+\.\d+%", tpl),
          "程序模板只含编号、无硬编码数字", tpl)
    rendered = render_ai_text(tpl, table)
    check(rendered["ok"] and rendered["disclaimer"] == DISCLAIMER
          and "AI 可能看错，不是买卖建议" in rendered["disclaimer"],
          "程序填数渲染成功且带免责声明", rendered)

    # 抽 10 条 AI 评语逐条对账引用数字
    patterns = [
        "BTC 现价 [#R1]，24h 涨跌 [#R2]。",
        "恐惧贪婪 [#R3]，总市值 [#R4]。",
        "未来 72h 解锁 [#R5]，近 24h 新增信号 [#R6]。",
        "观测：[#R2] 且 [#R3]。",
        "金额 [#R4]；解锁 [#R5]。",
        "价格 [#R1] 对照 [#R4]。",
        "信号 [#R6]，情绪 [#R3]。",
        "解锁 [#R5] 与信号 [#R6] 同步观察。",
        "BTC [#R1] / 涨跌 [#R2] / 恐贪 [#R3]。",
        "全量：[#R1] [#R2] [#R3] [#R4] [#R5] [#R6]。",
    ]
    batch = validate_ai_comments(patterns, table)
    check(batch["total"] == 10 and batch["passed"] == 10, "10 条合法 AI 评语全部对账通过", batch["dropped"])
    for idx, res in enumerate(batch["results"]):
        expected = re.findall(r"\[#(R\d+)\]", patterns[idx])
        mism = [rid for rid in expected if table["#" + rid]["formatted"] not in res["text"]]
        check(not mism, f"评语 #{idx + 1} 引用数字与程序填数表一致", str(mism))

    bad_ref = render_ai_text("BTC 现价 [#R99]，请核对", table)
    check(bad_ref["dropped"] is True
          and "引用失效已丢弃" in (bad_ref["drop_reason"] or "") and "#R99" in bad_ref["invalid_refs"]
          and bad_ref["text"] == "",
          "注入失效引用 [#R99] → 标注引用失效已丢弃且不展示旧数字", bad_ref)
    unbacked = render_ai_text("BTC 现价 $48966.06，建议买入", table)
    check(unbacked["dropped"] is True and "未绑定编号" in (unbacked["drop_reason"] or "")
          and "$48966.06" not in unbacked["text"],
          "AI 自报未绑定编号数字被丢弃", unbacked)
    stale_ref = dict(table)
    stale_ref["#R1"] = dict(stale_ref["#R1"], value=None, formatted="无数据")
    missing = render_ai_text("BTC 现价 [#R1]", stale_ref)
    check(missing["dropped"] is True and "引用失效已丢弃" in (missing["drop_reason"] or ""),
          "引用指标缺测同样标注失效丢弃")

    idx_html = (HERE / "templates" / "index.html").read_text(encoding="utf-8")
    js = (HERE / "static" / "workbench.js").read_text(encoding="utf-8")
    common = (HERE / "static" / "p2_common.js").read_text(encoding="utf-8")
    check("ai_guard" in d and "AI 可能看错，不是买卖建议" in (d.get("ai_guard") or {}).get("disclaimer", ""),
          "概况接口输出 AI 护栏与免责声明")
    check("AI 可能看错" in idx_html and "AI 可能看错" in js
          and "program_rendered" in js and "renderAiText" in common,
          "前端概况展示程序填数解读、固定免责声明与护栏组件")

    print(f"\nRESULT pass={PASS} fail={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
