#!/usr/bin/env python3
"""盘面变化与触发每日汇总邮件（纯代码只读，替代静态「大盘定调」读数）。

设计原则（2026-12-26 实证校准）：
  - 不报日间不变的静态分数：情绪/结构子分、BTC 周期 phase、温度计日常读数、
    M0_tldr.bias/action、M0_alert_quality 滚动胜率、M0_signal_track 累积命中率
    均不进日报（116~546 天回测确认：无前瞻力或状态空间几乎不变化）。
  - 只报「变化量 + 阈值触发」：信号池 M0_delta、资金流日差、每日变化榜 TOP3、
    DXY/US10Y 20d 趋势跨阈、稳定币 30d 供应 regime、温度计 ≥90 极热越界、
    BTC 周期 phase 切换。无触发则不占版面。
  - 真实 T+1 兑现闭环：取昨日新增可匹配资产的信号，用 asset_market_daily 计算
    实际收益与方向命中（不沿用全 pending 的 M0_yesterday_review）。

实证依据（前瞻回测）：
  - DXY 20d 变化 vs BTC 未来 30d：r=-0.253 (t=-5.9, n=546)；<-2% 时 +7.31%
  - US10Y 20d 变化 vs BTC 未来 30d：r=+0.230 (t=+5.3)，方向反直觉，仅作 regime 标注
  - 稳定币 30d 供应变化 >+2%：BTC 未来 30d +7.56%（n=1707）；日度净流额无预测力
  - 估值温度计综合分位 ≥90（n=76）：BTC 未来 90d -37.26%；0~90 分位无单调性

发信复用 crypto_research.clients.notifier.EmailNotifier（既有 SMTP_TO）；
幂等复用 biz.catalyst_notification_log（notification_type='market_change_digest'）。

用法：
    python send_market_change_digest.py              # 汇总 + 幂等发送
    python send_market_change_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_market_change_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：market_change_digest（09:05 Asia/Shanghai）。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
from collections import defaultdict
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
DXY_TRIGGER_PCT = 2.0       # DXY 20d 跨 ±2% 触发
US10Y_TRIGGER_BP = 10.0     # US10Y 20d 跨 ±10bp 标注（仅 28/546 天）
SC_TRIGGER_PCT = 2.0        # 稳定币 30d 供应变化 ±2% 触发 regime
THERMO_EXTREME = 90.0       # 估值温度计仅 ≥90 极热触发
MACRO_CAL_CACHE = os.path.join(_code_root, "workbench", "output", "macro_calendar_cache.json")
MACRO_CAL_MAX_AGE_DAYS = 2  # 官方日历缓存超过 2 天视为陈旧，本邮件不引用
MACRO_EVENT_ALERT_DAYS = 7  # 未来 7 天高影响宏观事件提前提示
MAX_DELTA_ITEMS = 8
MAX_T1_ITEMS = 5
MAX_FLOW_ITEMS = 3


# ══════════════════════════════════════════════════════════════════
# 格式化工具（中国习惯：涨红跌绿；全字段 escape）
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


def _usd(v, signed: bool = True) -> str:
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
    f = _f(v)
    if f is None:
        return "#64748b"
    if f > 0:
        return "#dc2626"   # 红涨
    if f < 0:
        return "#16a34a"   # 绿跌
    return "#334155"


def _span(v, text: str | None = None, bold: bool = False) -> str:
    t = text if text is not None else _pct(v)
    w = "font-weight:700;" if bold else ""
    return f'<span style="color:{_cls(v)};{w}">{_esc(t)}</span>'


def _a_row(tag: str, text: str) -> str:
    return (f'<tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;'
            f'vertical-align:top;white-space:nowrap;color:#334155;font-size:12px;width:130px">'
            f'{_esc(tag)}</td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;'
            f'font-size:12px;color:#1f2937;line-height:1.55">{text}</td></tr>')


def _b_item(title: str, basis: str, angle: str) -> str:
    return (f'<div style="padding:8px 10px;margin-bottom:8px;background:#f0f9ff;'
            f'border-left:3px solid #0284c7;border-radius:4px">'
            f'<div style="font-size:12px;font-weight:700;color:#111827">{_esc(title)}</div>'
            f'<div style="font-size:11px;color:#334155;margin-top:3px">{basis}</div>'
            f'<div style="font-size:11px;color:#64748b;margin-top:3px">选题角度：{_esc(angle)}</div></div>')


def _safe(label: str, fn, C: list, A: list | None = None):
    """单板块隔离：异常只降级本块并记入 C 栏，不阻断整封邮件。"""
    try:
        return fn()
    except Exception as e:
        C.append((label, f"读取失败（已降级）：{_esc(str(e)[:140])}"))
        return None


# ══════════════════════════════════════════════════════════════════
# 数据加载（只读，SQL 端裁剪 JSON 子树与行数，避免拖大 payload）
# ══════════════════════════════════════════════════════════════════

def _macro_calendar_snapshot() -> dict:
    """只读 macro_calendar.py 生成的官方日程缓存；不发网络请求、不臆造日期。"""
    try:
        with open(MACRO_CAL_CACHE, "r", encoding="utf-8") as f:
            c = json.load(f)
        gen = datetime.fromisoformat(c["generated_at"])
        age = (datetime.now() - gen).total_seconds() / 86400.0
        return {
            "status": "ok" if age <= MACRO_CAL_MAX_AGE_DAYS else "stale",
            "age_days": round(age, 1),
            "generated_at": c["generated_at"],
            "events": c.get("events") or [],
            "warnings": c.get("warnings") or [],
        }
    except (OSError, ValueError, KeyError) as e:
        return {"status": "missing", "age_days": None, "generated_at": None,
                "events": [], "warnings": [f"缓存不可用: {type(e).__name__}"]}


def _load(conn) -> dict:
    import psycopg.rows
    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    data: dict = {}

    cur.execute("""
        SELECT brief_date,
               payload->'M0_delta'           AS delta,
               payload->'M0_yesterday_review' AS yrev,
               payload->'M3_highlights'      AS highlights,
               payload->'M4_risks'           AS risks,
               payload->'M0_tldr'            AS tldr,
               payload->'data_quality'       AS dq,
               payload->'M9_degraded'        AS degraded,
               payload->'M2_etf_flow'        AS etf,
               payload->'M2_exchange_flow'   AS exflow,
               payload->'M2_liquidation'     AS liq,
               payload->'M2_whale_moves'     AS whale
        FROM biz.daily_brief_snapshot ORDER BY brief_date DESC LIMIT 2
    """)
    brows = list(cur.fetchall())
    data["brief"] = brows[0] if brows else {}
    data["prev_brief"] = brows[1] if len(brows) > 1 else {}

    cur.execute("""
        SELECT metric_date, dxy, us10y FROM biz.macro_market_daily
        ORDER BY metric_date DESC LIMIT 45
    """)
    data["macro"] = list(cur.fetchall())

    cur.execute("""
        SELECT metric_date, total_supply_usd FROM biz.stablecoin_supply_daily
        WHERE total_supply_usd IS NOT NULL ORDER BY metric_date DESC LIMIT 40
    """)
    data["stablecoin"] = list(cur.fetchall())

    cur.execute("SELECT MAX(diff_date) AS d FROM biz.daily_diff_summary")
    r = cur.fetchone()
    diff_date = r["d"] if r else None
    data["diff_date"] = diff_date
    if diff_date:
        cur.execute("""
            SELECT dd.category, dd.asset_id, COALESCE(a.canonical_symbol, '#'||dd.asset_id) AS symbol,
                   dd.metric_value, dd.rank, dd.detail_json
            FROM biz.daily_diff_summary dd
            LEFT JOIN core.asset a ON a.asset_id = dd.asset_id
            WHERE dd.diff_date = %s
              AND dd.rank <= 3
              AND COALESCE((dd.detail_json->>'volume_24h')::NUMERIC, 0) >= 1000000
              AND (dd.category <> 'price_change_24h' OR ABS(dd.metric_value) >= 20)
            ORDER BY dd.category, dd.rank
        """, (diff_date,))
        data["diff_rows"] = list(cur.fetchall())
    else:
        data["diff_rows"] = []

    # 资产映射（仅 canonical_symbol，不做模糊匹配）
    cur.execute("SELECT asset_id, canonical_symbol FROM core.asset WHERE canonical_symbol IS NOT NULL")
    data["sym2id"] = {str(r["canonical_symbol"]).upper(): r["asset_id"] for r in cur.fetchall()}

    # 最新两日日频价格（只取全量小范围：BTC 及候选资产按需在 build 中再查）
    cur.execute("""
        SELECT DISTINCT ON (asset_id, market_date) asset_id, market_date, price_usd, change_24h
        FROM biz.asset_market_daily
        WHERE asset_id = 2 AND source_code = 'cmc' AND price_usd > 0
        ORDER BY asset_id, market_date DESC LIMIT 2
    """)
    data["btc_px"] = list(cur.fetchall())

    # 估值温度计越界：主流币最新日综合分位（MVRV+ROI+ADR 均值，同既有温度计口径）
    cur.execute("""
        SELECT cm_symbol, asset_id, metric_date,
               mvrv_pct_roll365, adr_pct_roll365, roi_1yr_pct_roll365
        FROM biz.cm_onchain_percentile_roll365
        WHERE metric_date = (SELECT MAX(metric_date) FROM biz.cm_onchain_percentile_roll365)
          AND asset_id IN (2, 1209, 1127, 1173, 1348, 1372)
        ORDER BY asset_id
    """)
    data["thermo"] = list(cur.fetchall())
    return data


def _delta_items(delta: dict | None) -> dict[str, list]:
    if not isinstance(delta, dict):
        return {}
    out: dict[str, list] = {}
    for k in ("新增", "维持", "越阈", "新增风险", "方向反转", "消失"):
        v = delta.get(k)
        if isinstance(v, list):
            out[k] = v
    return out


def _signal_items(rows: list | None) -> list[dict]:
    return [s for s in (rows or []) if isinstance(s, dict)]


def _T1_realized(conn, data: dict, A: list, B: list, C: list, metrics: dict):
    """真实 T+1 兑现：取昨日新增/高亮信号中可精确匹配资产的标的，算今日实际收益。"""
    prev = data.get("prev_brief") or {}
    prev_delta = _delta_items(prev.get("delta"))
    cand: list[tuple[str, str]] = []
    for it in prev_delta.get("新增", []) + prev_delta.get("越阈", []):
        if isinstance(it, dict) and it.get("target"):
            cand.append((str(it["target"]), str(it.get("direction") or "")))
    for s in _signal_items(prev.get("highlights")):
        if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0 and s.get("target"):
            cand.append((str(s["target"]), str(s.get("direction") or "")))

    sym2id = data.get("sym2id") or {}
    unmatched = []
    id_dir: dict[int, tuple[str, str]] = {}
    for target, direction in cand:
        sym = target.strip().upper()
        # 只接受精确资产符号（排除「恐贪指数极度恐惧」「5 币 24h 暴跌」等聚合文案）
        if sym in sym2id and sym.isalnum() and 2 <= len(sym) <= 12:
            aid = sym2id[sym]
            id_dir.setdefault(aid, (sym, direction))
        else:
            unmatched.append(target)
    metrics["t1_unmatched"] = len(unmatched)

    if not id_dir:
        A.append(("观察信号 T+1 复核", f"无精确匹配资产的标的（非标的文案 {len(unmatched)} 条，不伪造兑现）"))
        C.append(("T+1 闭环", f"昨日候选 {len(cand)} 条中可精确匹配 asset_id = 0；"
                             "建议 signal 表直接落 asset_id 以支持逐条兑现"))
        return

    aids = sorted(id_dir)
    import psycopg.rows
    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    cur.execute("""
        SELECT DISTINCT ON (asset_id, market_date) asset_id, market_date, price_usd, change_24h
        FROM biz.asset_market_daily
        WHERE asset_id = ANY(%s) AND source_code = 'cmc' AND price_usd > 0
        ORDER BY asset_id, market_date DESC
    """, (aids,))
    latest = {r["asset_id"]: r for r in cur.fetchall()}

    hits = 0
    valid = 0
    rets: list[float] = []
    lines = []
    for aid in aids:
        r = latest.get(aid)
        if not r:
            continue
        ret = _f(r.get("change_24h"))
        if ret is None:
            continue
        sym, direction = id_dir[aid]
        d = str(direction).lower()
        if d not in ("long", "short"):
            continue  # watch/neutral 等无方向信号不进命中率分母
        ok = (d == "long" and ret > 0) or (d == "short" and ret < 0)
        valid += 1
        hits += int(ok)
        rets.append(ret)
        if len(lines) < MAX_T1_ITEMS:
            lines.append(f"{_esc(sym)} {_esc(direction or '?')} 今日 {_span(ret)} "
                         f"<span style='color:{'#dc2626' if ok else '#16a34a'}'>{'✅' if ok else '✗'}</span>")
    if valid:
        hit_pct = 100.0 * hits / valid
        A.append(("观察信号 T+1 复核",
                  f"可匹配 {valid} 条 · 方向命中 {hit_pct:.1f}% · 均值 {_span(sum(rets)/len(rets))}"
                  " · 仅质量跟踪，非入场依据"
                  + ("<br>" + " · ".join(lines) if lines else "")))
        metrics["t1_valid"] = valid
        metrics["t1_hit"] = round(hit_pct, 1)
        if hit_pct < 40:
            B.append(("观察信号低命中",
                      f"T+1 方向命中 {hit_pct:.1f}%（n={valid}）",
                      "历史回测已证实高亮信号无显著正向预测力；按类型降权并复核触发口径，不作为入场依据"))
    else:
        A.append(("观察信号 T+1 复核", "匹配到资产但无当日 CMC 价格，暂不可兑现"))


# ══════════════════════════════════════════════════════════════════
# 板块组装
# ══════════════════════════════════════════════════════════════════

def build_sections(conn, data: dict) -> tuple[list, list, list, dict]:
    A: list[tuple[str, str]] = []
    B: list[tuple[str, str, str]] = []
    C: list[tuple[str, str]] = []
    metrics: dict = {}

    brief = data.get("brief") or {}
    bdate = brief.get("brief_date")
    metrics["brief_date"] = str(bdate) if bdate else "N/A"
    payload = brief or {}

    # ── A1 信号池日变化（M0_delta，真正每天变化的部分）──
    def _a_delta():
        d = _delta_items(payload.get("delta"))
        metrics["delta_new"] = len(d.get("新增", []))
        bits = []
        for key in ("新增", "越阈", "方向反转", "新增风险", "消失"):
            items = d.get(key) or []
            if items:
                bits.append(f"{key} {len(items)}")
        if not bits:
            A.append(("信号池变化", "无新增/越阈/反转/消失"))
            return
        shown = []
        for key in ("新增", "越阈", "方向反转"):
            for it in (d.get(key) or [])[:MAX_DELTA_ITEMS]:
                if isinstance(it, dict):
                    shown.append(f"{_esc(key)}:{_esc(it.get('target'))} {_esc(it.get('direction') or '')}")
        A.append(("信号池变化", " · ".join(bits) + ("<br>" + " / ".join(shown[:MAX_DELTA_ITEMS])
                                             if shown else "")))
    _safe("信号池变化", _a_delta, C)

    # ── A2 真实 T+1 兑现（替代全 pending 的 M0_yesterday_review）──
    _safe("T+1 兑现", lambda: _T1_realized(conn, data, A, B, C, metrics), C)

    # ── A3 资金流日差（流量而非存量分数）──
    def _a_flow():
        etf = payload.get("etf") or {}
        eassets = etf.get("assets") or []
        flow_now = None
        flow_prev = None
        for a in eassets:
            if str(a.get("symbol", "")).upper() == "BTC":
                dd = a.get("daily_data") or []
                if len(dd) >= 1:
                    flow_now = _f(dd[-1].get("net_flow_usd"))
                if len(dd) >= 2:
                    flow_prev = _f(dd[-2].get("net_flow_usd"))
                break
        if flow_now is not None:
            txt = f"BTC ETF 净流 {_span(flow_now, _usd(flow_now))}"
            if flow_prev is not None:
                txt += f"（前一日 {_span(flow_prev, _usd(flow_prev))}，日差 {_span(flow_now-flow_prev, _usd(flow_now-flow_prev))}）"
            A.append(("ETF 净流日差", txt))
            metrics["etf_flow"] = flow_now
        liq = payload.get("liq") or {}
        lq = _f(liq.get("liq_usd_24h"))
        if lq is not None:
            A.append(("24h 爆仓", f"{_esc(liq.get('ts') or '')} · {_esc(liq.get('scope') or '')} · {_usd(lq, False)}"))
        whale = payload.get("whale") or {}
        wexn = _f(whale.get("net_exchange_usd"))
        if wexn is not None:
            A.append(("巨鲸交易所净流", f"{_span(wexn, _usd(wexn))}（{_esc(whale.get('hours'))}h · "
                                      f"转入 {_usd(whale.get('exchange_in_usd'), False)} / 转出 {_usd(whale.get('exchange_out_usd'), False)}）"))
    _safe("资金流日差", _a_flow, C)

    # ── A4 宏观 20d 趋势触发（仅跨阈值才写；日度读数不进日报）──
    def _a_macro():
        # 两列各自独立取最近 21 条有效值：FRED 兜底补的 us10y 新行 dxy 为 NULL，
        # 若直接取最后一行算 DXY 会得到 None（2026-12-26 dry-run 实测坑）。
        rows = sorted(data.get("macro") or [], key=lambda r: str(r["metric_date"]))
        dxy_s = [(str(r["metric_date"]), _f(r["dxy"])) for r in rows if _f(r["dxy"]) is not None][-21:]
        u10_s = [(str(r["metric_date"]), _f(r["us10y"])) for r in rows if _f(r["us10y"]) is not None][-21:]
        dxy_chg = None
        u10_bp = None
        if len(dxy_s) >= 21:
            dxy_now, dxy_old = dxy_s[-1][1], dxy_s[-21][1]
            dxy_chg = (dxy_now / dxy_old - 1) * 100 if dxy_old else None
            metrics["dxy_date"] = dxy_s[-1][0]
            metrics["dxy_now"] = round(dxy_now, 2)
        else:
            metrics["dxy_date"] = dxy_s[-1][0] if dxy_s else "N/A"
        if len(u10_s) >= 21:
            u10_now, u10_old = u10_s[-1][1], u10_s[-21][1]
            u10_bp = (u10_now - u10_old) * 100
            metrics["u10y_date"] = u10_s[-1][0]
            metrics["u10y_now"] = round(u10_now, 2)
        metrics["dxy_20d"] = round(dxy_chg, 2) if dxy_chg is not None else None
        metrics["u10y_20d_bp"] = round(u10_bp, 1) if u10_bp is not None else None
        if len(dxy_s) < 21 or len(u10_s) < 21:
            C.append(("宏观趋势", f"有效样本不足（DXY {len(dxy_s)} / US10Y {len(u10_s)} 天），无法算 20d 变化"))
        if dxy_chg is not None and abs(dxy_chg) >= DXY_TRIGGER_PCT:
            tag = "美元走弱·风险资产顺风" if dxy_chg < 0 else "美元走强·风险资产逆风"
            note = "（546 天回测：DXY 20d<-2% 时 BTC 未来 30d +7.31%）" if dxy_chg < 0 else ""
            A.append(("DXY 20d 触发", f"DXY {metrics['dxy_now']:.2f} · 20d {_span(dxy_chg)} · {tag}{note}"))
            if dxy_chg < 0 and (metrics.get("tldr_btc_chg") or 0) < 0:
                B.append(("美元顺风但 BTC 未跟",
                          f"DXY 20d {_pct(dxy_chg)}，而 BTC 24h {_pct(metrics.get('tldr_btc_chg'))}",
                          "宏观流动性与价格背离，做「传导时滞」选题"))
        if u10_bp is not None and abs(u10_bp) >= US10Y_TRIGGER_BP:
            A.append(("美债 20d 标注",
                      f"US10Y {metrics['u10y_now']:.2f}% · 20d {_span(u10_bp, f'{u10_bp:+.0f}bp')} · "
                      "历史越界仅 28/546 天且方向反直觉（上行期 BTC 30d 偏强），仅作 regime 标注"))
    _safe("宏观触发", _a_macro, C)

    # ── A4b 未来 7 天高影响宏观日程（官方源已核验，仅作波动风险观察，非方向信号）──
    def _a_macro_events():
        mc = _macro_calendar_snapshot()
        if mc["status"] != "ok":
            return
        today = date.today()
        end = today + timedelta(days=MACRO_EVENT_ALERT_DAYS)
        items = []
        for ev in mc["events"]:
            if ev.get("impact") != "high":
                continue
            try:
                d = date.fromisoformat(str(ev["date"])[:10])
            except ValueError:
                continue
            if today <= d <= end:
                items.append(ev)
        if items:
            txt = " · ".join(
                f"{_esc(e['date'])} {_esc(e['event'])}（{_esc(e.get('time_note') or '官方日程')}）"
                for e in items[:3]
            )
            A.append(("未来7日宏观日程", txt + " · 仅作波动风险观察，非方向信号"))
    _safe("宏观日程触发", _a_macro_events, C)

    # ── A5 稳定币供应 regime（仅 30d 跨 ±2% 触发，不报每日净流美元数）──
    def _a_stablecoin():
        rows = sorted(data.get("stablecoin") or [], key=lambda r: str(r["metric_date"]))
        if len(rows) < 31:
            C.append(("稳定币 regime", f"样本不足（{len(rows)} 天）"))
            return
        last, old = rows[-1], rows[-31]
        s30 = (_f(last["total_supply_usd"]) / _f(old["total_supply_usd"]) - 1) * 100
        metrics["sc_30d"] = round(s30, 2)
        metrics["sc_date"] = str(last["metric_date"])
        if abs(s30) >= SC_TRIGGER_PCT:
            tag = "供应扩张·增量流动性" if s30 > 0 else "供应收缩·流动性退潮"
            note = "（3310 天回测：30d 扩张 >+2% 时 BTC 未来 30d +7.56%）" if s30 > 0 else ""
            A.append(("稳定币 regime", f"总供应 {_usd(last['total_supply_usd'], False)} · "
                                     f"30d {_span(s30)} · {tag}{note}"))
    _safe("稳定币 regime", _a_stablecoin, C)

    # ── A6 每日变化榜 TOP3 + 赛道共振 ──
    def _a_diff():
        by_cat: dict[str, list] = defaultdict(list)
        sector_hits: dict[str, set] = defaultdict(set)
        for r in data.get("diff_rows") or []:
            by_cat[r["category"]].append(r)
            sec = (r["detail_json"] or {}).get("primary_sector") if isinstance(r["detail_json"], dict) else None
            if sec:
                sector_hits[sec].add(r["category"])
        for cat, items in sorted(by_cat.items()):
            txt = "; ".join(
                f"{_esc(r['symbol'])} "
                f"{_pct(float(r['metric_value'])) if 'price_change' in str(cat) or 'ratio' in str(cat) else _num(r['metric_value'], 1)}"
                for r in items[:MAX_FLOW_ITEMS]
            )
            A.append(("异动 " + str(cat), txt))
        metrics["diff_items"] = sum(len(v) for v in by_cat.values())
        for sec, cats in sorted(sector_hits.items(), key=lambda x: -len(x[1])):
            if len(cats) >= 3:
                B.append(("赛道多维共振：" + sec,
                          f"{data.get('diff_date')} 同时触发 {len(cats)} 类异动（{', '.join(sorted(cats))}）",
                          "结合资金流与链上数据讲赛道轮动，或作为板块轮动因子样本"))
    _safe("每日变化榜", _a_diff, C)

    # ── A7 风控越阈：温度计 ≥90 极热 / 恐贪极值 / 周期 phase 切换（仅触发）──
    def _a_thresholds():
        for r in data.get("thermo") or []:
            vals = [_f(r.get("mvrv_pct_roll365")), _f(r.get("adr_pct_roll365")),
                    _f(r.get("roi_1yr_pct_roll365"))]
            vals = [v for v in vals if v is not None]
            if not vals:
                continue
            comp = sum(vals) / len(vals)
            if comp >= THERMO_EXTREME:
                A.append(("估值极热越界",
                          f"{_esc(r['cm_symbol'])} 综合分位 {comp:.1f}（≥90）· "
                          "长历史回测 ≥90 档 BTC 未来 90d -37.26%，禁止追高"))
        tldr = payload.get("tldr") or {}
        fg = _f(tldr.get("fear_greed"))
        metrics["tldr_btc_chg"] = _f(tldr.get("btc_change_24h"))
        if fg is not None and (fg <= 15 or fg >= 85):
            A.append(("恐贪极值", f"恐贪 {fg:.0f}（{'极度恐慌' if fg <= 15 else '极度贪婪'}）· "
                                f"BTC 24h {_pct(metrics.get('tldr_btc_chg'))}"))
        # BTC 周期相位不报：116 天里仅 neutral/early_top 两档来回抖动，已证伪无前瞻力
    _safe("风控越阈", _a_thresholds, C)

    # ── A8 高亮信号「真正新增」（ai_endorsed + 昨日未出现）──
    def _a_new_highlights():
        prev_hl = {str(s.get("target")) for s in _signal_items((data.get("prev_brief") or {}).get("highlights"))}
        now = [s for s in _signal_items(payload.get("highlights"))
               if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0
               and str(s.get("target")) not in prev_hl]
        now.sort(key=lambda s: {"high": 3, "medium": 2, "low": 1}.get(str(s.get("confidence", "")).lower(), 0),
                 reverse=True)
        metrics["new_highlights"] = len(now)
        for s in now[:MAX_DELTA_ITEMS]:
            A.append(("高亮新增",
                      f"{_esc(s.get('target'))} · {_esc(s.get('direction'))} · {_esc(s.get('confidence'))} · "
                      f"{_esc(s.get('key_metric'))} ｜ {_esc(s.get('action_hint'))}（观察素材）"))
    _safe("高亮新增", _a_new_highlights, C)

    # ── B 多空打架（按 ai_endorsed 去重后再比对）──
    def _b_conflicts():
        hl = {str(s.get("target")): s.get("direction")
              for s in _signal_items(payload.get("highlights"))
              if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0}
        rk = [s for s in _signal_items(payload.get("risks"))
              if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0]
        for s in rk:
            t = str(s.get("target"))
            if t in hl and hl[t] != s.get("direction"):
                B.append(("同一信号多空打架：" + t,
                          f"高亮判 {hl[t]} / 高危判 {s.get('direction')}",
                          "拆解信号口径与权重，做「模型自相矛盾」的方法论复盘"))
    _safe("多空打架", _b_conflicts, C)

    # ── C 数据质量与链路异常（只报变化/滞后/错误，不报固定清单）──
    def _c_quality():
        if bdate:
            lag = (date.today() - date.fromisoformat(str(bdate))).days
            C.append(("快照时效", f"daily_brief_snapshot 最新 {bdate}（滞后 {lag} 天）"))
            if lag > 2:
                C.append(("⚠️ 快照过期", f"滞后 {lag} 天 > 2 天，当日 M0_delta / 异动榜均为旧数据"))
        mdate = metrics.get("dxy_date")
        if mdate:
            mlag = (date.today() - date.fromisoformat(mdate)).days
            C.append(("宏观时效", f"DXY 最新 {mdate}（滞后 {mlag} 天）；"
                                 "Yahoo 429 时由 ingest_macro_market.py 的 FRED DGS10 兜底补 us10y，"
                                 "DXY 无同口径无 key 备用源"))
            if mlag > 3:
                C.append(("⚠️ DXY 断更", f"滞后 {mlag} 天，宏观 20d 触发基于旧值，请勿据此开仓"))
        mc = _macro_calendar_snapshot()
        if mc["status"] == "ok":
            C.append(("宏观日程", f"FOMC/FRED 官方日历已核验 · 未来 30 天 {len(mc['events'])} 条 · "
                                  f"缓存 {mc['generated_at'][:10]}；BLS CPI/NFP 官网不可达未列，不臆造"))
        elif mc["status"] == "stale":
            C.append(("⚠️ 宏观日程缓存陈旧",
                      f"缓存生成于 {mc['generated_at'][:10]}（{mc['age_days']} 天前 > {MACRO_CAL_MAX_AGE_DAYS} 天），"
                      "本邮件不引用；需刷新 macro_calendar_cache.json"))
        else:
            C.append(("⚠️ 宏观日程未就绪", "无官方日历缓存，本邮件不引用（不臆造）"))
        deg = payload.get("degraded") or []
        if deg:
            C.append(("快照降级模块", f"{len(deg)} 项：" + "、".join(_esc(str(x)) for x in deg[:5])))
        dq = payload.get("dq") or []
        bad = [x for x in dq if isinstance(x, dict) and str(x.get("status", "")).lower() == "error"]
        for x in bad[:4]:
            C.append((f"分项异常 {x.get('section')}",
                      f"coverage={_esc(x.get('coverage'))} · {_esc(str(x.get('note') or x.get('error'))[:120])}"))
        C.append(("diff_date", f"每日变化榜 {_esc(data.get('diff_date'))} · 有效去噪行 {metrics.get('diff_items', 0)}"))
    _safe("数据质量", _c_quality, C)

    return A, B, C, metrics


def _num(v, d: int = 2) -> str:
    f = _f(v)
    return f"{f:.{d}f}" if f is not None else "—"


# ══════════════════════════════════════════════════════════════════
# HTML 渲染与发信
# ══════════════════════════════════════════════════════════════════

def render_html(today: str, A: list, B: list, C: list, metrics: dict) -> str:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:16px;background:#ffffff;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:920px;margin:0 auto">
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:17px;font-weight:700;color:#111827">盘面变化与触发 · 每日汇总（{_esc(today)}）</div>
    <div style="font-size:11px;color:#64748b;margin-top:4px">
      快照 {_esc(metrics.get('brief_date'))} · 信号池新增 {metrics.get('delta_new', 0)} · 高亮新增 {metrics.get('new_highlights', 0)}
      · T+1 兑现 {metrics.get('t1_valid', 0)} · DXY20d {_esc(_pct(metrics.get('dxy_20d')))} · 稳定币30d {_esc(_pct(metrics.get('sc_30d')))}
      · 选题 {len(B)} · 异常 {len(C)}
    </div>
    <div style="font-size:11px;color:#64748b;margin-top:4px">
      只报变化量与阈值触发，不报情绪/结构/周期/温度计日常读数（116~546 天回测无稳定前瞻力）
    </div>
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#b45309;border-bottom:1px solid #fde68a;padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（变化 / 触发 / 可证伪）</div>
    <table style="width:100%;border-collapse:collapse">
      {"".join(_a_row(t, v) for t, v in A)}
    </table>
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#0284c7;border-bottom:1px solid #bae6fd;padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_item(t, f, a) for t, f, a in B) or '<div style="color:#64748b;font-size:12px">今日无显著冲突</div>'}
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#64748b;border-bottom:1px solid #e2e8f0;padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse">
      {"".join(_a_row(t, v) for t, v in C)}
    </table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 红涨绿跌 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="盘面变化与触发每日汇总邮件（纯代码汇总）")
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
                    WHERE notification_type = 'market_change_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过盘面变化汇总（--force 可重发）")
                    return 0

        data = _load(conn)
        A, B, C, metrics = build_sections(conn, data)
        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 盘面变化与触发汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，盘面变化汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[盘面变化与触发汇总] {today} | 快照 {metrics['brief_date']} "
            f"· 信号新增 {metrics.get('delta_new', 0)} · T+1 {metrics.get('t1_valid', 0)} "
            f"· 选题 {len(B)} · 异常 {len(C)}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="盘面变化与触发汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'market_change_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 盘面变化与触发汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
