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


def _fmt_deploy_time(ts: str | None) -> str:
    if not ts:
        return "时间未记录"
    try:
        from datetime import datetime, timezone, timedelta
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        cst = d.astimezone(timezone(timedelta(hours=8)))
        return f"{cst:%Y-%m-%d %H:%M:%S} CST / {d:%Y-%m-%d %H:%M:%S} UTC"
    except ValueError:
        return str(ts)[:40]


def deploy_status_banner(commit: str | None, deployed_at: str | None) -> str:
    """P2R-R1：部署状态由 /api/version 运行时对账生成，正文不写死过期措辞。"""
    c = (commit or "").strip()
    deployed = bool(c)
    cls = "deploy-ok" if deployed else "deploy-unknown"
    state = f"线上当前部署 commit <code>{html.escape(c)}</code>" if deployed else "未读取到部署 commit（以 /api/version 为准）"
    return (
        f'<div class="deploy-status {cls}" role="status">'
        f'<b>◈ 部署实时对账：</b>{state}'
        f' · 部署时间 {html.escape(_fmt_deploy_time(deployed_at))}'
        f' · 自动同步自 <code>/api/version</code>（日志正文不写静态部署状态词，避免随部署过期）'
        f'</div>'
    )


def render_markdown(md: str, deploy_commit: str | None = None, deployed_at: str | None = None) -> str:
    out: list[str] = []
    if deploy_commit is not None or deployed_at is not None:
        out.append(deploy_status_banner(deploy_commit, deployed_at))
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
