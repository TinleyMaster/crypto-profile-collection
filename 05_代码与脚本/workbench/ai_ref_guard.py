"""P2 刀 4 / C4：AI 解读编号引用护栏（程序填数，AI 只引用编号）。

契约：
- 价格、金额、时间、覆盖率等一切具体数字由程序构造 refs 表并格式化填入；
  AI 文本只允许出现 `[#R1]` 这类编号引用，不允许自行写数字。
- 引用编号不存在、对应指标缺测、或来源/时点与当前 refs 表对不上时：
  自动标注「引用失效已丢弃」并移除该片段，绝不把旧数字或幻觉数字展示给用户。
- 页面固定展示「AI 可能看错，不是买卖建议」。
"""
from __future__ import annotations

import re
from typing import Any

DISCLAIMER = "AI 可能看错，不是买卖建议"
_REF_RE = re.compile(r"\[#(R\d{1,3})\]")
# AI 自报数字（价格 $x / 百分比 x% / 金额 $xM|B / 明确时间）检测，防止绕过编号契约
_UNBACKED_NUM_RE = re.compile(
    r"(?:\$\s?\d[\d,.]*(?:\s?[MBK])?|\d+(?:\.\d+)?\s?%|20\d{2}-\d{2}-\d{2})"
)


def fmt_value(m: dict | None) -> str:
    if not m or m.get("value") is None:
        return "无数据"
    v = float(m["value"])
    unit = m.get("unit") or ""
    if unit == "%":
        return f"{v:.2f}%"
    if unit == "USD" or abs(v) >= 1e8:
        a = abs(v)
        if a >= 1e12:
            return f"${v / 1e12:.2f}T"
        if a >= 1e9:
            return f"${v / 1e9:.2f}B"
        if a >= 1e6:
            return f"${v / 1e6:.2f}M"
        return f"${v:,.2f}"
    if abs(v) >= 1e4:
        return f"{v:,.0f}"
    return f"{v:g}"


def build_ref_table(refs: dict[str, dict]) -> dict[str, dict]:
    """由 /api/overview-brief.refs 派生程序填数表（单源，不另算）。"""
    out = {}
    for rid, r in (refs or {}).items():
        if not isinstance(r, dict):
            continue
        out[rid] = {
            "id": rid,
            "label": r.get("label"),
            "value": r.get("value"),
            "formatted": fmt_value(r),
            "source": r.get("source"),
            "as_of": r.get("as_of"),
            "coverage": r.get("coverage"),
            "stale": bool(r.get("stale")),
        }
    return out


def make_program_template(ref_table: dict[str, dict]) -> str:
    """程序侧一句话模板：只用编号，不含任何硬编码数字。"""
    order = ["#R1", "#R2", "#R3", "#R5", "#R6"]
    if not all(r in ref_table for r in order[:3]):
        return "暂无可用观测数据"
    parts = [
        "BTC 现价 [#R1]、24h 涨跌 [#R2]、恐惧贪婪 [#R3]；",
        "未来 72h 解锁 [#R5]，近 24h 新增原生加密信号 [#R6]。",
    ]
    return "".join(parts)


def render_ai_text(text: str | None, ref_table: dict[str, dict]) -> dict:
    """按编号填真实数值；失效引用丢弃并标注；未用编号的自报数字同样丢弃。"""
    raw = str(text or "").strip()
    if not raw or raw.lower() in ("null", "none", "undefined"):
        return {"text": "", "ok": False, "invalid_refs": [], "dropped": True,
                "drop_reason": "空文本", "disclaimer": DISCLAIMER}

    invalid: list[str] = []
    unbacked = bool(_UNBACKED_NUM_RE.search(_REF_RE.sub("", raw)))

    def _sub(m):
        rid = "#" + m.group(1)
        r = ref_table.get(rid)
        # 引用失效：编号不存在 / 数值缺测 / 来源缺失
        if not r or r.get("value") is None or not r.get("source"):
            invalid.append(rid)
            return ""
        return r["formatted"]

    rendered = _REF_RE.sub(_sub, raw)
    # 抹去失效引用残留的标点与空句
    rendered = re.sub(r"[；;，,、\s]{2,}", " ", rendered).strip()
    dropped = bool(invalid) or unbacked
    note_parts = []
    if invalid:
        note_parts.append("引用失效已丢弃（" + ", ".join(sorted(set(invalid))) + "）")
    if unbacked:
        note_parts.append("AI 自行写出未绑定编号的数字，已丢弃该段")
    if dropped:
        # 任一失效即不展示未经核验的整段文本，仅保留标注（宁缺毋滥）
        return {
            "text": "", "ok": False, "invalid_refs": sorted(set(invalid)),
            "unbacked_numbers": unbacked, "dropped": True,
            "drop_reason": "；".join(note_parts), "disclaimer": DISCLAIMER,
        }
    return {
        "text": rendered, "ok": True, "invalid_refs": [], "unbacked_numbers": False,
        "dropped": False, "drop_reason": None, "disclaimer": DISCLAIMER,
    }


def render_references_inline(text: str | None, ref_table: dict[str, dict]) -> str:
    """P2R 小项：句内编号引用上页面——程序填数后附可见 [R#] 编号，读者可对账下方编号表。

    只在引用有效时附编号；失效引用仍按 render_ai_text 契约丢弃，不输出失效编号。
    """
    raw = str(text or "").strip()
    if not raw or raw.lower() in ("null", "none", "undefined"):
        return ""
    checked = render_ai_text(raw, ref_table)
    if not checked["ok"]:
        return ""
    return _REF_RE.sub(lambda m: f"{ref_table['#' + m.group(1)]['formatted']}[R{m.group(1)[1:]}]", raw)


def validate_ai_comments(comments: list[str], ref_table: dict[str, dict]) -> dict:
    """批量对账（验收：抽 10 条 AI 评语逐条核数）。"""
    results = []
    for i, c in enumerate(comments):
        r = render_ai_text(c, ref_table)
        results.append({"index": i, **r})
    return {
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "dropped": sum(1 for r in results if r["dropped"]),
        "results": results,
        "disclaimer": DISCLAIMER,
    }
