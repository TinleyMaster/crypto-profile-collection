"""P2 刀 4 / C3：公开更新日志的安全轻量 Markdown 渲染（单一真相：workbench/CHANGELOG.md）。"""
from __future__ import annotations

import html
import re

_INLINE_CODE = re.compile(r"`([^`]{1,120})`")
_INLINE_BOLD = re.compile(r"\*\*([^*]{1,200})\*\*")


def _inline(s: str) -> str:
    s = html.escape(s)
    s = _INLINE_CODE.sub(lambda m: f"<code>{m.group(1)}</code>", s)
    s = _INLINE_BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", s)
    return s


def render_markdown(md: str) -> str:
    out: list[str] = []
    in_list = False
    for raw in (md or "").splitlines():
        line = raw.rstrip()
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(line[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line.strip():
            continue
        if line.startswith("### "):
            out.append(f"<h3>{_inline(line[4:])}</h3>")
        elif line.startswith("## "):
            out.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("# "):
            out.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.startswith("> "):
            out.append(f"<blockquote>{_inline(line[2:])}</blockquote>")
        else:
            out.append(f"<p>{_inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)
