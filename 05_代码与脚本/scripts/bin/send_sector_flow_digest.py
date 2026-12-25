#!/usr/bin/env python3
"""板块资金净流入每日汇总邮件（纯代码只读，对应首页 #sector-flow-full-section）。

与首页「板块资金净流入」同源：优先读 biz.daily_brief_snapshot 最新快照中的
narrative_flow / chain_flow / M2_sector_flow / M2_stablecoin / M2_flow / data_quality
（即 overview dimensions['5板块'] 同口径落库结果），辅以 biz.stablecoin_supply_daily
算稳定币滚动净流与历史分位，零外部 API、零 LLM、零重算、零 DDL。

  - A 栏「交易系统输入」：1d/7d/30d 三窗叙事榜与链榜、成分币涨幅贡献度、
    稳定币滚动净流与分位、赛道日频榜、跨周期一致性检测
  - B 栏「KOL 选题素材」：单币权重集中度、市值/TVL 背离、稳定币与板块反差、
    1d/30d 方向反转、链 TVL 差值口径陷阱
  - C 栏「数据质量与链路异常」：快照滞后、分项 coverage、降级口径、底表新鲜度

发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）；
幂等复用 biz.catalyst_notification_log（notification_type='sector_flow_digest'）。

用法：
    python send_sector_flow_digest.py              # 汇总 + 幂等发送
    python send_sector_flow_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_sector_flow_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：sector_flow_digest（09:20 Asia/Shanghai，08:30 快照之后）。
"""
from __future__ import annotations

import argparse
import html
import os
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

_here = os.path.dirname(os.path.abspath(__file__))
_code_root = os.path.dirname(os.path.dirname(_here))
for cand in (os.path.join(_code_root, "workbench"), "/app", _code_root):
    if cand and os.path.isdir(cand) and cand not in sys.path:
        sys.path.insert(0, cand)
_scripts_src = os.path.join(_code_root, "scripts", "src")
if os.path.isdir(_scripts_src) and _scripts_src not in sys.path:
    sys.path.insert(0, _scripts_src)

TZ = ZoneInfo("Asia/Shanghai")
WINDOWS = ("1d", "7d", "30d")
TOP_N = 5
STALE_DAYS = 2
EXTREME_LOW = 10.0
EXTREME_HIGH = 90.0


# ══════════════════════════════════════════════════════════════════
# 格式化工具（中国习惯：涨/净流入红、跌/净流出绿；全字段 escape）
# ══════════════════════════════════════════════════════════════════

def _esc(v) -> str:
    if v is None:
        return "—"
    return html.escape(str(v), quote=True)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _usd(v, signed: bool = False) -> str:
    f = _f(v)
    if f is None:
        return "—"
    sign = ("+" if (signed and f > 0) else ("-" if f < 0 else ""))
    a = abs(f)
    if a >= 1e9:
        return f"{sign}${a/1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a/1e6:.1f}M"
    if a >= 1e3:
        return f"{sign}${a/1e3:.1f}K"
    return f"{sign}${a:.0f}"


def _pct(v, signed: bool = True, d: int = 2) -> str:
    f = _f(v)
    if f is None:
        return "—"
    return f"{f:+.{d}f}%" if signed else f"{f:.{d}f}%"


def _cls(v) -> str:
    """红涨绿跌（净流入为正视同涨）。"""
    f = _f(v)
    if f is None:
        return "#94a3b8"
    if f > 0:
        return "#f87171"
    if f < 0:
        return "#4ade80"
    return "#cbd5e1"


def _span(v, text: str | None = None, bold: bool = False) -> str:
    t = text if text is not None else _pct(v)
    w = "font-weight:700;" if bold else ""
    return f'<span style="color:{_cls(v)};{w}">{_esc(t)}</span>'


def _win_score(row: dict, win: str):
    """与前端 narrScore 同口径取三窗合成分。"""
    if win == "1d":
        return row.get("composite_score_1d") if row.get("composite_score_1d") is not None else row.get("composite_score")
    if win == "30d":
        return row.get("composite_score_30d") if row.get("composite_score_30d") is not None else row.get("composite_score")
    return row.get("composite_score")


def _coin_pct(coin: dict, win: str):
    """与前端 coinPct 同口径取成分币涨幅。"""
    if win == "1d":
        return coin.get("percent_change_24h")
    if win == "30d":
        return coin.get("percent_change_30d") if coin.get("percent_change_30d") is not None else coin.get("percent_change_7d")
    return coin.get("percent_change_7d")


def _contrib(coins: list[dict], win: str) -> list[tuple[dict, float | None]]:
    """成分币涨幅贡献度：权重×涨幅 / Σ(权重×涨幅)，与前端 renderNarrCoins 同口径。"""
    contribs = []
    for c in coins:
        p, w = _f(_coin_pct(c, win)), _f(c.get("weight_pct"))
        contribs.append((c, (w / 100.0) * p if (p is not None and w is not None) else None))
    abs_total = sum(abs(x[1] or 0.0) for x in contribs)
    total = sum(x[1] or 0.0 for x in contribs)
    if abs_total == 0:
        return [(c, None) for c, _ in contribs]
    denom = total if abs(total) >= 1e-9 else abs_total
    return [(c, (v / denom) * 100.0 if v is not None else None) for c, v in contribs]


def _window_degraded(narr: list[dict], win: str) -> bool:
    """判断叙事榜该窗是否缺独立市值腿（前端回落 composite_score，实为 1d 口径）。"""
    if win == "1d" or not narr:
        return False
    field = "mcap_change_7d_pct" if win == "7d" else "mcap_change_30d_pct"
    return all(r.get(field) is None for r in narr)


def _unique_protos(protos: list[dict], limit: int = 3) -> list[dict]:
    """同链头部协议按 symbol 去重，避免 AERO/JST 同标的重复刷屏。"""
    seen, out = set(), []
    for x in protos or []:
        key = x.get("symbol") or x.get("name") or x.get("slug")
        if key in seen:
            continue
        seen.add(key)
        out.append(x)
        if len(out) >= limit:
            break
    return out


def _chain_list(chain_flow: dict, win: str) -> list[dict]:
    return (chain_flow.get("ranked_by_window") or {}).get(win) or chain_flow.get("ranked") or []


def _chain_flow_val(row: dict, win: str):
    return row.get(f"flow_{win}")


def _chain_flow_pct(row: dict, win: str):
    f = _f(_chain_flow_val(row, win))
    tvl = _f(row.get("tvl"))
    if f is None or tvl is None or tvl == 0:
        return row.get(f"flow_{win}_pct")
    return 100.0 * f / tvl


def _a_row(tag: str, text: str) -> str:
    return (
        '<tr><td style="white-space:nowrap;color:#94a3b8;font-size:11px;'
        'padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);vertical-align:top">'
        f'{_esc(tag)}</td><td style="padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);'
        f'color:#cbd5e1;font-size:12px;line-height:1.6">{text}</td></tr>'
    )


def _b_item(title: str, fact: str, angle: str) -> str:
    return (
        '<div style="padding:8px 0;border-bottom:1px solid rgba(148,163,184,.1)">'
        f'<b style="color:#e2e8f0;font-size:12px">{_esc(title)}</b>'
        f'<div style="color:#cbd5e1;font-size:12px;margin-top:4px;line-height:1.6">{fact}</div>'
        f'<div style="color:#94a3b8;font-size:11px;margin-top:4px">💡 选题角度：{_esc(angle)}</div></div>'
    )


def _period_of(v) -> str:
    try:
        return v.strftime("%Y-%m-%d")
    except Exception:
        return str(v or "—")[:10]


# ══════════════════════════════════════════════════════════════════
# 只读数据加载
# ══════════════════════════════════════════════════════════════════

def _load(conn) -> dict:
    from psycopg.rows import dict_row

    data: dict = {"errors": []}
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT brief_date, payload FROM biz.daily_brief_snapshot ORDER BY brief_date DESC LIMIT 1")
        row = cur.fetchone()
        if row:
            p = row["payload"]
            if isinstance(p, str):
                import json
                p = json.loads(p)
            data["brief_date"] = _period_of(row["brief_date"])
            data["payload"] = p or {}
        else:
            data["brief_date"] = None
            data["payload"] = {}
            data["errors"].append("biz.daily_brief_snapshot 无快照")

        # 赛道日频完整字段（快照内 M2_sector_flow.sectors 缺 TVL 列，直接读底表补齐）
        cur.execute("""
            SELECT sector_label, sector_key, market_cap, mcap_change_1d_pct,
                   mcap_change_7d_pct, mcap_change_30d_pct, tvl, tvl_change_7d_pct,
                   flow_7d_usd, flow_7d_pct, composite_score, mode
            FROM biz.sector_flow_daily
            WHERE metric_date = (SELECT MAX(metric_date) FROM biz.sector_flow_daily)
            ORDER BY composite_score DESC NULLS LAST
        """)
        data["sector_rows"] = list(cur.fetchall())

        # 稳定币日频：算 1d/7d/30d 滚动净流与历史分位
        cur.execute("""
            SELECT metric_date, net_flow_usd, total_supply_usd
            FROM biz.stablecoin_supply_daily
            WHERE net_flow_usd IS NOT NULL
            ORDER BY metric_date DESC LIMIT 180
        """)
        data["stablecoin_rows"] = list(cur.fetchall())

        # 底表新鲜度
        for key, sql in (
            ("sector_flow_daily", "SELECT MAX(metric_date) d, COUNT(*) FILTER (WHERE metric_date=(SELECT MAX(metric_date) FROM biz.sector_flow_daily)) n FROM biz.sector_flow_daily"),
            ("chain_tvl_snapshot", "SELECT MAX(snapshot_date) d, COUNT(*) FILTER (WHERE snapshot_date=(SELECT MAX(snapshot_date) FROM src_dl.chain_tvl_snapshot)) n FROM src_dl.chain_tvl_snapshot"),
            ("stablecoin_supply_daily", "SELECT MAX(metric_date) d, COUNT(*) FILTER (WHERE metric_date=(SELECT MAX(metric_date) FROM biz.stablecoin_supply_daily)) n FROM biz.stablecoin_supply_daily"),
            ("sector_narrative_asset", "SELECT MAX(as_of_date) d, COUNT(*) FILTER (WHERE as_of_date=(SELECT MAX(as_of_date) FROM biz.sector_narrative_asset)) n FROM biz.sector_narrative_asset"),
        ):
            try:
                cur.execute(sql)
                r = cur.fetchone()
                data.setdefault("freshness", {})[key] = {
                    "date": _period_of(r["d"]) if r else "—",
                    "n": int(r["n"] or 0) if r else 0,
                }
            except Exception as e:
                data["errors"].append(f"底表新鲜度 {key}: {str(e)[:80]}")
    return data


def _sc_rolls(rows: list[dict]) -> dict:
    """稳定币滚动净流与历史分位（源行由新到旧）。"""
    if not rows:
        return {}
    out = {}
    for win, span in (("1d", 1), ("7d", 7), ("30d", 30)):
        vals = [_f(r["net_flow_usd"]) for r in rows[:span] if _f(r["net_flow_usd"]) is not None]
        roll = sum(vals) if len(vals) == span else None
        series = [_f(r["net_flow_usd"]) for r in rows if _f(r["net_flow_usd"]) is not None]
        series.reverse()  # 由旧到新，与首页 percentile_of 对齐
        pct = None
        if roll is not None and len(series) >= 2:
            pct = 100.0 * sum(1 for x in series if x <= roll) / len(series)
        out[win] = {"flow": roll, "pct": pct, "n": len(vals)}
    return out


# ══════════════════════════════════════════════════════════════════
# 组装 A / B / C 三栏
# ══════════════════════════════════════════════════════════════════

def build_sections(data: dict) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], list[tuple[str, str]], dict]:
    p = data.get("payload") or {}
    nf = p.get("narrative_flow") or {}
    cf = p.get("chain_flow") or {}
    sf = p.get("M2_sector_flow") or {}
    st = p.get("M2_stablecoin") or {}
    gm = p.get("M2_flow") or {}
    dq = p.get("data_quality") or []

    narr = nf.get("ranked") or []
    sectors = data.get("sector_rows") or sf.get("sectors") or []
    rolls = _sc_rolls(data.get("stablecoin_rows") or [])
    A: list[tuple[str, str]] = []
    B: list[tuple[str, str, str]] = []
    C: list[tuple[str, str]] = []
    metrics: dict = {
        "brief_date": data.get("brief_date"),
        "narrative": len(narr), "chain": len(cf.get("ranked") or []),
        "sectors": len(sectors), "errors": len(data.get("errors") or []),
    }

    # ── A0 总览 ──
    total_mcap = gm.get("total_market_cap")
    st_total = st.get("total_usd") or gm.get("stablecoin_total_usd")
    st_1d = st.get("change_1d_pct") if st.get("change_1d_pct") is not None else gm.get("stablecoin_change_1d_pct")
    st_7d = st.get("change_7d_pct") if st.get("change_7d_pct") is not None else gm.get("stablecoin_change_7d_pct")
    A.append((
        "盘面资金底色",
        f"快照 {_esc(data.get('brief_date'))} · 总市值 {_usd(total_mcap)}（24h {_span(gm.get('total_mcap_pct_chg'))}） · "
        f"BTC 占比 {_esc(_pct(gm.get('btc_dominance'), False, 1))} · "
        f"稳定币总供应 {_usd(st_total)}（1d {_span(st_1d)} / 7d {_span(st_7d)}） · "
        f"赛道 24h 成交 {_usd(sf.get('total_volume_24h'))}",
    ))

    # ── A1 叙事榜三窗 TOP5 ──
    degraded_wins = [w for w in ("7d", "30d") if _window_degraded(narr, w)]
    for win in WINDOWS:
        ranked = sorted(
            [r for r in narr if _win_score(r, win) is not None],
            key=lambda r: -float(_win_score(r, win)),
        )[:TOP_N]
        if not ranked:
            A.append((f"叙事榜 {win} TOP{TOP_N}", "⚠️ 无有效数据"))
            continue
        if _window_degraded(narr, win):
            A.append((f"叙事榜 {win} TOP{TOP_N}",
                      f"⚠️ 降级：该窗无独立市值腿（mcap_{win}_pct 全空），前端回落 composite_score（1d 口径），"
                      "故不重复列榜；待上游 7d/30d 市值恢复后自动补齐"))
            continue
        rows_html = []
        for i, r in enumerate(ranked, 1):
            coins = r.get("top_coins") or []
            contrib = _contrib(coins, win)
            top3 = sorted([x for x in contrib if x[1] is not None], key=lambda x: -x[1])[:3]
            drivers = "、".join(
                f"{_esc(c.get('symbol') or c.get('name'))} {_span(s, _pct(s, True, 1))}"
                for c, s in top3
            ) or "—"
            mode = "市值+TVL" if r.get("mode") == "blended" else "仅市值"
            rows_html.append(
                f"<div style='margin:3px 0'>#{i} <b>{_esc(r.get('narrative'))}</b> "
                f"综合 <b style='color:{_cls(_win_score(r, win))}'>{_esc(_pct(_win_score(r, win)))}</b> "
                f"· 市值 1d {_span(r.get('mcap_change_1d_pct'))} / 7d {_span(r.get('mcap_change_7d_pct'))} / "
                f"30d {_span(r.get('mcap_change_30d_pct'))} · TVL7d {_span(r.get('tvl_change_7d_pct'))} "
                f"({mode}) · 总市值 {_usd(r.get('market_cap'))} · 驱动 {drivers}</div>"
            )
        A.append((f"叙事榜 {win} TOP{TOP_N}（三窗联动）", "".join(rows_html)))

    # ── A2 链净流入三窗 TOP5 ──
    for win in WINDOWS:
        cl = _chain_list(cf, win)
        if not cl:
            A.append((f"链净流入 {win} TOP{TOP_N}", "⚠️ 无有效数据"))
            continue
        rows_html = []
        for i, r in enumerate(cl[:TOP_N], 1):
            flow = _chain_flow_val(r, win)
            fp = _chain_flow_pct(r, win)
            protos = _unique_protos(r.get("protocols"), 3)
            p_txt = "、".join(
                f"{_esc(x.get('symbol') or x.get('name'))} {_span(x.get('change_7d'), _pct(x.get('change_7d'), True, 1))}"
                for x in protos
            ) or "—"
            rows_html.append(
                f"<div style='margin:3px 0'>#{i} <b>{_esc(r.get('chain'))}</b> 净流 "
                f"<b style='color:{_cls(flow)}'>{_usd(flow, True)}</b>（{_span(fp, _pct(fp))}） "
                f"· TVL {_usd(r.get('tvl'))} · 头部协议 {p_txt}</div>"
            )
        A.append((f"链净流入 {win} TOP{TOP_N}（TVL 差值口径）", "".join(rows_html)))

    # ── A3 稳定币滚动净流与分位 ──
    sc_txt = []
    for win in WINDOWS:
        x = rolls.get(win) or {}
        pct = x.get("pct")
        pct_txt = "—" if pct is None else f"{pct:.1f}% 分位" + ("（极值）" if pct <= EXTREME_LOW or pct >= EXTREME_HIGH else "")
        sc_txt.append(f"{win} {_span(x.get('flow'), _usd(x.get('flow'), True))} · {pct_txt}")
    A.append(("稳定币滚动净流 / 历史分位", " · ".join(sc_txt) + "（基于 biz.stablecoin_supply_daily 180 日序列）"))

    # ── A4 赛道日频榜 ──
    if sectors:
        srt = sorted(sectors, key=lambda r: -(_f(r.get("composite_score")) if _f(r.get("composite_score")) is not None else -1e9))
        top = srt[:5]
        bot = srt[-3:][::-1]
        def _s_row(r):
            return (
                f"{_esc(r.get('sector_label') or r.get('sector_key'))} 综合 {_esc(_pct(_f(r.get('composite_score')), False, 1))} "
                f"· 市值1d {_span(r.get('mcap_change_1d_pct'))} / 7d {_span(r.get('mcap_change_7d_pct'))} "
                f"· TVL7d {_span(r.get('tvl_change_7d_pct'))}（{_usd(r.get('flow_7d_usd'), True)}）"
                f"（{_esc(r.get('mode'))}）"
            )
        A.append(("赛道日频 TOP5", "<br>".join("· " + _s_row(r) for r in top)))
        A.append(("赛道日频 BOTTOM3", "<br>".join("· " + _s_row(r) for r in bot)))
    else:
        A.append(("赛道日频", "⚠️ 无有效数据"))

    # ── A5 跨周期一致性 ──
    def _top_names(win: str, n: int = 3) -> list[str]:
        return [r.get("narrative") for r in sorted(
            [r for r in narr if _win_score(r, win) is not None],
            key=lambda r: -float(_win_score(r, win)))[:n]]
    t1, t7, t30 = _top_names("1d"), _top_names("7d"), _top_names("30d")
    overlap = sorted(set(t1) & set(t7))
    rev = [x for x in t1 if x in t30 and (_f(next((r.get("mcap_change_1d_pct") for r in narr if r.get("narrative") == x), None)) or 0)
           * (_f(next((r.get("mcap_change_30d_pct") for r in narr if r.get("narrative") == x), None)) or 0) < 0]
    A.append((
        "跨周期一致性",
        f"1d TOP3 {'/'.join(_esc(x) for x in t1) or '—'} · 7d TOP3 {'/'.join(_esc(x) for x in t7) or '—'} · "
        f"30d TOP3 {'/'.join(_esc(x) for x in t30) or '—'}<br>"
        + (f"⚠️ 仅 1d 有独立数据（{','.join(degraded_wins)} 降级回落），跨周期一致性暂不可判定"
           if degraded_wins else
           f"1d∩7d 重合 {len(overlap)} 个（{'、'.join(_esc(x) for x in overlap) or '无'}） · "
           f"1d 与 30d 方向反转 {len(rev)} 个（{'、'.join(_esc(x) for x in rev) or '无'}）"),
    ))

    # ── B 栏：KOL 选题素材 ──
    # B1 单币权重集中度（伪赛道）
    for r in narr[:TOP_N]:
        coins = r.get("top_coins") or []
        if not coins:
            continue
        top = max(coins, key=lambda c: _f(c.get("weight_pct")) or 0)
        w = _f(top.get("weight_pct"))
        if w is not None and w >= 50:
            B.append((
                f"「{r.get('narrative')}」实为 {_esc(top.get('symbol'))} 单币马甲（权重 {w:.1f}%）",
                f"叙事榜 #{narr.index(r)+1} 综合分 {_esc(_pct(_win_score(r, '7d')))}，"
                f"但 {_esc(top.get('name'))} 单币占 {w:.1f}%、24h {_span(top.get('percent_change_24h'))}；"
                f"赛道共 {_esc(r.get('total_coins'))} 币，头部集中度极高。",
                "拆开「赛道资金流入」与「单币拉动」的口径差异，做一篇赛道指数失真的实证",
            ))
    # B2 市值腿 vs TVL 腿背离
    blended_div = [r for r in narr if r.get("mode") == "blended"
                   and (_f(r.get("mcap_change_7d_pct")) or 0) * (_f(r.get("tvl_change_7d_pct")) or 0) < 0]
    for r in blended_div[:2]:
        B.append((
            f"背离：{r.get('narrative')} 市值 {_span(r.get('mcap_change_7d_pct'))} vs TVL {_span(r.get('tvl_change_7d_pct'))}",
            f"双源合成分 {_esc(_pct(_win_score(r, '7d')))}，TVL 规模 {_usd(r.get('tvl_usd'))}；"
            "价格与锁仓量方向相反，需分辨是币价效应还是真实 TVL 进出。",
            "用「市值/TVL 背离」讲清为什么要拆开价格与资金两条腿",
        ))
    # B3 稳定币与板块反差
    sc7 = _f(st_7d)
    top_narr = narr[0] if narr else {}
    if sc7 is not None and sc7 < 0 and _f(_win_score(top_narr, "1d")) and float(_win_score(top_narr, "1d")) > 0:
        B.append((
            "稳定币 7d 收缩 vs 叙事榜 1d 走强",
            f"稳定币 7d 供应 {_span(sc7)}（{_usd(st_total)}），而榜首 {_esc(top_narr.get('narrative'))} "
            f"1d 合成 {_span(_win_score(top_narr, '1d'))}；增量资金未进场下的存量轮动。",
            "存量博弈下「板块净流入」的可持续性验证，适合做反直觉选题",
        ))
    # B4 1d/30d 反转
    if rev and not degraded_wins:
        B.append((
            f"短长周期反转：{'、'.join(rev[:3])}",
            f"1d TOP3 中有 {len(rev)} 个与 30d 市值方向相反，短线脉冲尚未改变中期趋势。",
            "用三周期联动拆解「一日游行情」与「趋势启动」的判别条件",
        ))
    # B5 口径陷阱
    B.append((
        "链净流入是 TVL 差值，不是真实资金流",
        f"链榜口径为 TVL 变化估算（含币价波动），当前链榜 source={_esc(cf.get('source'))}、"
        f"扫描 {_esc(cf.get('scanned'))} 条链、降级 {_esc(cf.get('degraded_count'))} 条。"
        f"榜首 {_esc((_chain_list(cf, '7d') or [{}])[0].get('chain'))} 7d {_usd(_chain_flow_val((_chain_list(cf, '7d') or [{}])[0], '7d'), True)}。",
        "实测「链净流入」标题党如何误导，给读者一套正确的 TVL/币价拆分方法",
    ))
    if not B:
        B.append(("暂无可提炼素材", "本日快照数据不足或全部为中性", "待数据恢复后复核"))

    # ── C 栏：数据质量与链路 ──
    bd = None
    try:
        bd = date.fromisoformat(str(data.get("brief_date")))
    except Exception:
        pass
    lag = (date.today() - bd).days if bd else None
    C.append(("快照时效", f"最新 brief_date={_esc(data.get('brief_date'))}"
              + (f"（滞后 {lag} 天" + ("，⚠️ 超过 2 天" if lag and lag > STALE_DAYS else "") + "）" if lag is not None else "")))
    for item in dq:
        sec = item.get("section")
        if any(k in str(sec) for k in ("赛道", "大盘", "叙事", "链", "稳定")):
            C.append((f"质量·{sec}",
                      f"status={_esc(item.get('status'))} · as_of={_esc(item.get('as_of'))} · "
                      f"coverage={_esc(_pct(_f(item.get('coverage'))*100 if item.get('coverage') is not None else None, False, 0))} · "
                      f"lag={_esc(item.get('lag_days'))}天 · {_esc(item.get('usable'))}/{_esc(item.get('total'))}"))
    degraded_mcap = sorted({r.get("mcap_period") for r in narr if r.get("mcap_period")})
    C.append(("叙事榜口径", f"status={_esc(nf.get('status'))} · 降级项 {_esc(nf.get('degraded'))} · "
                        f"mcap_period={_esc('、'.join(str(x) for x in degraded_mcap if x) or '—')} · "
                        f"blended {sum(1 for r in narr if r.get('mode')=='blended')}/{len(narr)}"
                        + (f" · ⚠️ 缺独立市值腿窗口：{','.join(degraded_wins)}（回落 1d）" if degraded_wins else "")))
    C.append(("链榜口径", f"source={_esc(cf.get('source'))} · status={_esc(cf.get('status'))} · "
                       f"snapshot_date={_esc(cf.get('snapshot_date'))} · scanned={_esc(cf.get('scanned'))} · "
                       f"degraded={_esc(cf.get('degraded_count'))}"))
    for key, val in (data.get("freshness") or {}).items():
        C.append((f"底表·{key}", f"最新 {_esc(val['date'])} · 当日 {val['n']} 行"))
    if data.get("errors"):
        for e in data["errors"][:6]:
            C.append(("⚠️ 查询异常", _esc(e)))
    C.append(("异常汇总", f"叙事榜空={'是' if not narr else '否'} · 链榜空={'是' if not cf.get('ranked') else '否'} · "
                       f"稳定币序列 {len(data.get('stablecoin_rows') or [])} 日 · 查询异常 {len(data.get('errors') or [])} 项"))
    return A, B, C, metrics


# ══════════════════════════════════════════════════════════════════
# HTML 渲染（沿用既有汇总邮件 A/B/C 三栏风格，红涨绿跌）
# ══════════════════════════════════════════════════════════════════

def render_html(today: str, A, B, C, metrics: dict) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#0f172a;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:920px;margin:0 auto">
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:17px;font-weight:700;color:#f8fafc">板块资金净流入 · 每日汇总（{_esc(today)}）</div>
    <div style="font-size:11px;color:#94a3b8;margin-top:4px">
      快照 {_esc(metrics.get('brief_date'))} · 叙事榜 {metrics.get('narrative')} · 链榜 {metrics.get('chain')} · 赛道 {metrics.get('sectors')} · 异常 {metrics.get('errors')}
    </div>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#fbbf24;border-bottom:1px solid rgba(245,158,11,.25);padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（可量化 / 可证伪）</div>
    <table style="width:100%;border-collapse:collapse">
      {"".join(_a_row(t, v) for t, v in A)}
    </table>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#38bdf8;border-bottom:1px solid rgba(56,189,248,.25);padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_item(t, f, a) for t, f, a in B)}
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#94a3b8;border-bottom:1px solid rgba(148,163,184,.2);padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse">
      {"".join(_a_row(t, v) for t, v in C)}
    </table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 来源首页「板块资金净流入」同口径快照 biz.daily_brief_snapshot · 红涨绿跌 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="板块资金净流入每日汇总邮件（纯代码汇总）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印 HTML，不发送不写日志")
    ap.add_argument("--force", action="store_true", help="忽略当日幂等重发")
    args = ap.parse_args()

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection

    settings = get_settings(require_database=True)
    today = date.today().isoformat()

    with get_connection(settings.database_url) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS biz.catalyst_notification_log (
                log_id BIGSERIAL PRIMARY KEY,
                signal_id BIGINT NOT NULL,
                notification_type VARCHAR(32) NOT NULL,
                tier VARCHAR(4),
                sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                subject VARCHAR(256),
                status VARCHAR(16) NOT NULL DEFAULT 'sent',
                error_msg TEXT,
                UNIQUE (signal_id, notification_type)
            )
        """)
        sentinel = -int(date.today().strftime("%Y%m%d"))
        if not args.dry_run and not args.force:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT 1 FROM biz.catalyst_notification_log
                    WHERE notification_type = 'sector_flow_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过板块资金净流入汇总（--force 可重发）")
                    return 0

        data = _load(conn)
        A, B, C, metrics = build_sections(data)
        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 板块资金净流入汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，板块资金净流入汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[板块资金净流入汇总] {today} | 快照 {metrics['brief_date']} "
            f"· 叙事榜 {metrics['narrative']} · 链榜 {metrics['chain']} "
            f"· 选题 {len(B)} · 异常 {metrics['errors']}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="板块资金净流入汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'sector_flow_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 板块资金净流入汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
