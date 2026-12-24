#!/usr/bin/env python3
"""每日信号汇总邮件（纯代码汇总，单文件只读）。

设计依据：04_架构与代码方案/每日信号汇总设计_cckline_2026-12-24.md
定位：服务单人交易系统迭代 + Web3 数据 KOL 选题，不调 LLM、不重算、不触发采集。
  - A 栏「交易系统输入」：可量化、可证伪、能写进规则
  - B 栏「KOL 选题素材」：冲突/反差/叙事张力
  - C 栏「数据质量与链路异常」：脏数据、口径错误、任务停摆

数据源均为已落库快照/底表；#assets 资料板块不进汇总。
发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）。

用法：
    python send_daily_signal_digest.py              # 汇总 + 幂等发送
    python send_daily_signal_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_daily_signal_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：daily_signal_digest（09:10 Asia/Shanghai，08:30 快照之后）。
"""
from __future__ import annotations

import argparse
import html
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

_here = os.path.dirname(os.path.abspath(__file__))
_code_root = os.path.dirname(os.path.dirname(_here))
for cand in (os.path.join(_code_root, "workbench"), "/app", _code_root):
    if cand and os.path.isdir(cand) and cand not in sys.path:
        sys.path.insert(0, cand)
_scripts_src = os.path.join(_code_root, "scripts", "src")
if os.path.isdir(_scripts_src) and _scripts_src not in sys.path:
    sys.path.insert(0, _scripts_src)

MAX_A = 25
MAX_B = 10
MAX_C = 10


# ══════════════════════════════════════════════════════════════════
# 格式化工具（全字段过 escape，避免脏文本破坏 HTML）
# ══════════════════════════════════════════════════════════════════

def _esc(v) -> str:
    if v is None:
        return "—"
    return html.escape(str(v), quote=True)


def _num(v, d: int = 2) -> str:
    try:
        return f"{float(v):,.{d}f}"
    except (TypeError, ValueError):
        return "—"


def _usd(v) -> str:
    try:
        f = float(v)
        if f >= 1e9:
            return f"${f/1e9:.2f}B"
        if f >= 1e6:
            return f"${f/1e6:.2f}M"
        if f >= 1e3:
            return f"${f/1e3:.1f}K"
        return f"${f:.2f}"
    except (TypeError, ValueError):
        return "—"


def _pct(v, signed: bool = True) -> str:
    try:
        return f"{float(v):+.2f}%" if signed else f"{float(v):.2f}%"
    except (TypeError, ValueError):
        return "—"


def _ts(v) -> str:
    if v is None:
        return "—"
    try:
        return v.strftime("%m-%d %H:%M")
    except Exception:
        return str(v)[:16]


def _a_row(tag: str, text: str) -> str:
    return f"<tr><td style='white-space:nowrap;color:#94a3b8;font-size:11px'>{_esc(tag)}</td><td>{text}</td></tr>"


def _b_item(title: str, basis: str, angle: str) -> str:
    return (
        "<li style='margin-bottom:8px'>"
        f"<b>{_esc(title)}</b> "
        f"<span style='color:#94a3b8;font-size:11px'>｜依据：{_esc(basis)}</span>"
        f"<div style='color:#cbd5e1;font-size:12px;margin-top:2px'>可切角度：{_esc(angle)}</div>"
        "</li>"
    )


def _c_row(tag: str, text: str) -> str:
    return f"<tr><td style='white-space:nowrap;color:#fbbf24;font-size:11px'>{_esc(tag)}</td><td>{text}</td></tr>"


def _safe(label: str, fn, C: list[str], A: list[str] | None = None,
          B: list[str] | None = None, C_list: list[str] | None = None):
    """单板块隔离：异常只降级本板块并记入 C 栏，不阻断整封邮件。"""
    try:
        return fn()
    except Exception as e:
        (C_list if C_list is not None else C).append(
            (label, f"汇总失败（已降级）：{_esc(type(e).__name__)}: {_esc(str(e)[:160])}")
        )
        return None


# ══════════════════════════════════════════════════════════════════
# 1. #overview 大盘概览
# ══════════════════════════════════════════════════════════════════

def _collect_overview(cur, A: list, B: list, C: list, metrics: dict):
    cur.execute("""
        SELECT brief_date, payload FROM biz.daily_brief_snapshot
        ORDER BY brief_date DESC LIMIT 1
    """)
    row = cur.fetchone()
    payload = (row["payload"] or {}) if row else {}
    metrics["brief_date"] = str(row["brief_date"]) if row else "N/A"

    # 1.1 昨日信号兑现（策略闭环，最高优先级）
    track = payload.get("M0_signal_track") or {}
    if track:
        for h in ("1d", "7d"):
            t = track.get(h) or {}
            if t.get("n"):
                A.append(("信号兑现 " + h,
                          f"n={_num(t['n'],0)} · 命中 {_pct(float(t.get('hit',0))*100,False)}"
                          f" · 均值 {_pct(t.get('mean_pct'))}"))
    yrev = payload.get("M0_yesterday_review") or {}
    settled = [it for it in (yrev.get("items") or []) if it.get("status") != "pending"]
    for it in settled[:5]:
        mark = "✅" if str(it.get("status", "")).lower() in ("hit", "win", "tp", "true") else "✗"
        A.append(("昨日复盘", f"{mark} {_esc(it.get('target'))} ({_esc(it.get('direction'))}, 分{_esc(it.get('score'))})"))
    metrics["yesterday_settled"] = len(settled)

    # 1.2 高亮 / 高危信号 + 矛盾对
    hl = [s for s in (payload.get("M3_highlights") or [])
          if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0]
    rk = [s for s in (payload.get("M4_risks") or [])
          if s.get("ai_endorsed") and (s.get("days_old") or 0) == 0]
    conf = {"high": 3, "medium": 2, "low": 1}
    hl.sort(key=lambda s: conf.get(str(s.get("confidence", "")).lower(), 0), reverse=True)
    for s in hl[:5]:
        A.append(("高亮信号",
                  f"{_esc(s.get('target'))} · {_esc(s.get('direction'))} · "
                  f"{_esc(s.get('key_metric'))} ｜ {_esc(s.get('action_hint'))}"))
    for s in rk[:4]:
        A.append(("高危信号", f"{_esc(s.get('target'))} · {_esc(s.get('key_metric'))}"))
    hl_dir = {str(s.get("target")): s.get("direction") for s in hl}
    conflicts = [s for s in rk if str(s.get("target")) in hl_dir
                 and hl_dir.get(str(s.get("target"))) != s.get("direction")]
    for s in conflicts[:3]:
        B.append(_b_item(
            f"同一信号多空打架：{s.get('target')}",
            f"高亮判 {hl_dir.get(str(s.get('target')))} / 高危判 {s.get('direction')}",
            "拆解信号口径与权重，做「模型自相矛盾」的方法论复盘",
        ))
    metrics["highlights"] = len(hl[:5])

    # 1.3 每日异动（纯底表 + 流动性去噪 + 赛道聚合）
    cur.execute("SELECT MAX(diff_date) AS d FROM biz.daily_diff_summary")
    drow = cur.fetchone()
    diff_date = drow["d"] if drow else None
    sector_hits = defaultdict(set)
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
        by_cat = defaultdict(list)
        for r in cur.fetchall():
            d = r["detail_json"] or {}
            sec = d.get("primary_sector")
            if sec:
                sector_hits[sec].add(r["category"])
            by_cat[r["category"]].append(r)
        for cat, items in sorted(by_cat.items()):
            txt = "; ".join(
                f"{_esc(r['symbol'])} {_pct(float(r['metric_value'])) if 'price_change' in str(cat) or 'ratio' in str(cat) else _num(r['metric_value'],1)}"
                for r in items[:3]
            )
            A.append(("异动 " + str(cat), txt))
            metrics["diff_items"] = metrics.get("diff_items", 0) + len(items)
        for sec, cats in sorted(sector_hits.items(), key=lambda x: -len(x[1])):
            if len(cats) >= 3:
                B.append(_b_item(
                    f"赛道多维共振：{sec}",
                    f"{diff_date} 同时触发 {len(cats)} 类异动（{', '.join(sorted(cats))}）",
                    "结合资金流与链上数据讲赛道轮动，或作为板块轮动因子样本",
                ))
    metrics["diff_date"] = str(diff_date) if diff_date else "N/A"

    # 1.4 链上估值温度计（只报越界）
    try:
        import db_stats
        thermo = db_stats.get_onchain_thermometer(limit=10)
        for it in (thermo.get("items") or thermo.get("results") or [])[:10]:
            pctl = it.get("percentile") or it.get("composite_percentile") or it.get("score")
            if pctl is None:
                continue
            p = float(pctl)
            if p >= 90 or p <= 10:
                A.append(("估值越界", f"{_esc(it.get('symbol') or it.get('canonical_symbol'))} 综合分位 {_num(p,1)}"))
    except Exception as e:
        C.append(("链上温度计", f"读取失败（已降级）：{_esc(str(e)[:120])}"))

    # 1.5 资金流与宏观（结构化提取关键数值，不 dump 原始 dict）
    etf = payload.get("M2_etf_flow") or {}
    if isinstance(etf, dict):
        per_asset = []
        for a in (etf.get("assets") or []):
            dd = a.get("daily_data") or []
            if dd and dd[-1].get("net_flow_usd") is not None:
                per_asset.append((a.get("symbol"), float(dd[-1]["net_flow_usd"])))
        if per_asset:
            per_asset.sort(key=lambda x: -abs(x[1]))
            top = ", ".join(f"{_esc(s)} {_usd(v)}" for s, v in per_asset[:3])
            A.append(("ETF 净流", f"合计 {_usd(sum(v for _, v in per_asset))} · {top}"))
    inst = payload.get("M2_institutional") or {}
    if isinstance(inst, dict):
        layers = inst.get("mvrv_layers") or {}
        bits = [f"{k}:{_num((v or {}).get('count', len((v or {}).get('coins') or [])),0)}"
                for k, v in layers.items() if isinstance(v, dict)]
        if bits:
            A.append(("机构 MVRV 分层", " · ".join(_esc(b) for b in bits)))
    liq = payload.get("M2_liquidation") or {}
    if isinstance(liq, dict) and (liq.get("long_24h") is not None or liq.get("short_24h") is not None):
        A.append(("24h 爆仓", f"多单 {_usd(liq.get('long_24h'))} · 空单 {_usd(liq.get('short_24h'))} · {_esc(liq.get('ts'))}"))

    # 扫描快照中所有顶层 error 模块（含已知 M6_upcoming_unlocks 裸 % 报错）
    for k, v in payload.items():
        if isinstance(v, dict) and str(v.get("status", "")).lower() == "error":
            C.append((f"快照 {k}", f"模块报错：{_esc(str(v.get('error'))[:140])}"))


# ══════════════════════════════════════════════════════════════════
# 2. #market 行情（客观榜单 + 多源共振；综合评分不进汇总）
# ══════════════════════════════════════════════════════════════════

def _collect_market(cur, A: list, B: list, C: list, metrics: dict):
    cur.execute("SELECT MAX(rec_date) AS d FROM biz.daily_recommendation")
    r = cur.fetchone()
    rec_date = r["d"] if r else None
    if not rec_date:
        return
    cur.execute("""
        SELECT symbol, sector, source_count, composite_score, change_24h, volume_24h
        FROM biz.daily_recommendation
        WHERE rec_date = %s AND volume_24h >= 1000000
        ORDER BY change_24h DESC NULLS LAST
    """, (rec_date,))
    recs = cur.fetchall()
    gainers = sorted(recs, key=lambda x: float(x["change_24h"] or -999), reverse=True)[:3]
    vols = sorted(recs, key=lambda x: float(x["volume_24h"] or 0), reverse=True)[:3]
    for x in gainers:
        A.append(("24h 涨幅", f"{_esc(x['symbol'])} {_pct(x['change_24h'])} · {_usd(x['volume_24h'])} · {_esc(x['sector'])}"))
    for x in vols:
        A.append(("24h 交易量", f"{_esc(x['symbol'])} {_usd(x['volume_24h'])} · {_pct(x['change_24h'])}"))

    # 多源共振：推荐存档 ∩ daily_diff 多类异动
    diff_date = metrics.get("diff_date")
    if diff_date:
        cur.execute("""
            SELECT dr.symbol, dr.source_count, COUNT(DISTINCT dd.category) AS diff_cats,
                   STRING_AGG(DISTINCT dd.category, ',') AS cats
            FROM biz.daily_recommendation dr
            JOIN core.asset a ON UPPER(a.canonical_symbol) = UPPER(dr.symbol)
            JOIN biz.daily_diff_summary dd
              ON dd.asset_id = a.asset_id AND dd.diff_date = %s AND dd.rank <= 5
            WHERE dr.rec_date = %s
            GROUP BY dr.symbol, dr.source_count
            HAVING COUNT(DISTINCT dd.category) >= 2
            ORDER BY COUNT(DISTINCT dd.category) DESC, dr.source_count DESC
            LIMIT 5
        """, (diff_date, rec_date))
        for x in cur.fetchall():
            A.append(("多源共振", f"{_esc(x['symbol'])} · diff命中{_num(x['diff_cats'],0)}类（{_esc(x['cats'])}）· 源数{_esc(x['source_count'])}"))
            metrics["resonance"] = metrics.get("resonance", 0) + 1

    # 长尾初筛 Top5 → B 栏
    try:
        import db_stats
        lt = db_stats.get_long_tail_screen(limit=50)
        seen = set()
        items = []
        for it in (lt.get("results") or []):
            sym = str(it.get("symbol") or "")
            if sym and sym not in seen:
                seen.add(sym)
                items.append(it)
            if len(items) >= 3:
                break
        for it in items:
            B.append(_b_item(
                f"长尾初筛：{it.get('symbol')}",
                f"三轴综合分 {_num(it.get('composite_lowfi'))}（{it.get('screen_date')}）",
                "低市值三维异动标的，适合做「链上数据挖黑马」选题或观察池候选",
            ))
    except Exception as e:
        C.append(("长尾初筛", f"读取失败（已降级）：{_esc(str(e)[:120])}"))


# ══════════════════════════════════════════════════════════════════
# 3. #unlock 解锁（直读底表，绕开 M6_upcoming_unlocks 已知报错）
# ══════════════════════════════════════════════════════════════════

def _collect_unlock(cur, A: list, B: list, C: list, metrics: dict):
    cur.execute("""
        SELECT a.canonical_symbol AS symbol, ue.unlock_date, ue.unlock_type,
               SUM(COALESCE(ue.unlock_value_usd, 0)) AS value_usd,
               MAX(ue.unlock_ratio_circulating) AS ratio_circ,
               MAX(ue.risk_level) AS risk_level
        FROM biz.asset_unlock_event ue
        JOIN core.asset a ON a.asset_id = ue.asset_id
        WHERE ue.unlock_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 7
        GROUP BY a.canonical_symbol, ue.unlock_date, ue.unlock_type
        HAVING SUM(COALESCE(ue.unlock_value_usd, 0)) >= 5000000
            OR MAX(ue.unlock_ratio_circulating) >= 5
        ORDER BY value_usd DESC NULLS LAST
        LIMIT 5
    """)
    rows = cur.fetchall()
    total_usd = sum(float(r["value_usd"] or 0) for r in rows)
    metrics["unlock_total"] = total_usd
    for x in rows:
        line = (f"{_esc(x['symbol'])} · {x['unlock_date']} · {_usd(x['value_usd'])}"
                + (f" · 流通占比{_pct(x['ratio_circ'],False)}" if x["ratio_circ"] is not None else ""))
        A.append(("7日解锁", line))
    for x in rows[:3]:
        B.append(_b_item(
            f"巨额解锁：{x['symbol']} {_usd(x['value_usd'])}",
            f"{x['unlock_date']} 解锁，占流通 {_pct(x['ratio_circ'],False)}",
            "结合代币释放表、持仓集中度与近期价格做「抛压前瞻」数据复盘",
        ))

    cur.execute("""
        SELECT a.canonical_symbol AS symbol, up.unlock_pct_7d, up.next_unlock_date, up.pressure_score
        FROM biz.asset_unlock_pressure up
        JOIN core.asset a ON a.asset_id = up.asset_id
        WHERE up.calculated_at >= NOW() - INTERVAL '24 hours'
          AND up.unlock_pct_7d >= 5
        ORDER BY up.pressure_score DESC NULLS LAST
        LIMIT 5
    """)
    for x in cur.fetchall():
        A.append(("抛压榜", f"{_esc(x['symbol'])} · 7日解锁{_pct(x['unlock_pct_7d'],False)} · 压力分{_num(x['pressure_score'],1)} · 下次{x['next_unlock_date']}"))


# ══════════════════════════════════════════════════════════════════
# 4. #backtest 回测（假设证伪器）
# ══════════════════════════════════════════════════════════════════

def _collect_backtest(A: list, B: list, C: list, metrics: dict):
    import db_stats
    r = db_stats._get_recommendation_backtest_inner(30, 10)
    ov = r.get("overall") or {}
    if r.get("data_quality_note"):
        C.append(("回测口径", _esc(r["data_quality_note"])))
    if ov.get("total_samples"):
        A.append(("回测总览",
                  f"n={_num(ov['total_samples'],0)} · 均值{_pct(ov.get('avg_return_pct'))} · "
                  f"中位{_pct(ov.get('median_return_pct'))} · 胜率{_pct(ov.get('win_rate_pct'),False)} · "
                  f"PF {_num(ov.get('profit_factor'))}"))
        metrics["bt_pf"] = ov.get("profit_factor")

    tiers = r.get("by_score_tier") or []
    tmap = {}
    for t in tiers:
        label = str(t.get("label") or t.get("tier") or "?")
        avg = t.get("avg_return_pct")
        tmap[str(t.get("tier") or label)] = avg
        A.append(("评分分层", f"{_esc(label)} · n={_num(t.get('count'),0)} · 均值{_pct(avg)} · "
                             f"胜率{_pct(t.get('win_rate_pct'),False)}"))
    # 代码证伪判据 1：高分均值 < 低分均值
    hi = tmap.get("high")
    lo = tmap.get("low")
    if hi is not None and lo is not None and hi < lo:
        A.append(("🔴 证伪结论", f"高评分档均值 {_pct(hi)} < 低评分档 {_pct(lo)} ⇒ 评分与收益负相关"))
        B.append(_b_item(
            "自家评分模型被回测证伪：高分不如低分",
            f"30 天高评分档 {_pct(hi)} vs 低评分档 {_pct(lo)}",
            "硬核公开方法论复盘：为什么多源热度评分会反向，如何改造底层打分逻辑",
        ))

    hz = r.get("horizon") or []
    h_means = []
    for h in hz:
        if h.get("count") and h.get("days") in (1, 3, 7):
            h_means.append(float(h.get("avg_return_pct") or 0))
            A.append((f"持有期 {h.get('label', str(h.get('days'))+'天')}",
                      f"n={_num(h['count'],0)} · 均值{_pct(h.get('avg_return_pct'))} · "
                      f"胜率{_pct(h.get('win_rate_pct'),False)} · PF {_num(h.get('profit_factor'))}"))
    if len(h_means) == 3 and h_means[0] > h_means[1] > h_means[2]:
        A.append(("🔴 证伪结论", "持有越久越亏（+1d → +3d → +7d 均值单调递减），无稳定正期望"))
        B.append(_b_item(
            "持有越久越亏：热度策略的衰减曲线",
            f"+1d {_pct(h_means[0])} → +3d {_pct(h_means[1])} → +7d {_pct(h_means[2])}",
            "用固定持有期收益曲线讲「追热点的衰减机制」，配真实样本数与 PF",
        ))

    for x in (r.get("best") or [])[:3]:
        B.append(_b_item(f"最佳样本：{x.get('symbol')} {_pct(x.get('return_pct'))}",
                         f"持有 {_esc(x.get('days_held'))} 天", "极端赢家复盘：是因子有效还是长尾幸存者偏差"))
    for x in (r.get("worst") or [])[:3]:
        B.append(_b_item(f"最差样本：{x.get('symbol')} {_pct(x.get('return_pct'))}",
                         f"持有 {_esc(x.get('days_held'))} 天", "极端亏损复盘：提取可作为止损/过滤规则的负向特征"))


# ══════════════════════════════════════════════════════════════════
# 5. #catalyst 催化剂概览
# ══════════════════════════════════════════════════════════════════

def _collect_catalyst(cur, A: list, B: list, C: list, metrics: dict):
    cur.execute("""
        SELECT cs.signal_id, a.canonical_symbol AS symbol, cs.kind, cs.tier,
               cs.composite_score, cs.entry_trigger, cs.rr_ratio, LEFT(COALESCE(cs.ai_reason,''), 90) AS reason
        FROM biz.catalyst_signal cs
        LEFT JOIN core.asset a ON a.asset_id = cs.asset_id
        WHERE cs.created_at >= NOW() - INTERVAL '24 hours'
          AND cs.tier IN ('A', 'B') AND cs.status = 'open'
        ORDER BY cs.composite_score DESC NULLS LAST
        LIMIT 5
    """)
    rows = cur.fetchall()
    if not rows:
        A.append(("催化剂", "近 24h 无 A/B 级 open 信号"))
    for x in rows:
        A.append((f"催化剂 {_esc(x['tier'])}级",
                  f"{_esc(x['symbol'])} · {_esc(x['kind'])} · 分{_esc(x['composite_score'])} · "
                  f"RR {_num(x['rr_ratio'])} · 触发 {_esc(x['entry_trigger'])}"))
        B.append(_b_item(
            f"{x['tier']}级催化剂：{x['symbol']} {x['kind']}",
            f"综合分 {x['composite_score']} · RR {_num(x['rr_ratio'])} · {x['reason'] or '无 AI 摘要'}",
            "结合事件影响力、入场触发与盘面反应做事件驱动复盘",
        ))
    metrics["catalyst_ab"] = len(rows)

    cur.execute("""
        SELECT impact_direction, COUNT(*) AS n,
               AVG(ret_24h) AS avg24, AVG(excess_24h) AS exc24
        FROM biz.catalyst_outcome
        WHERE base_time >= NOW() - INTERVAL '48 hours' AND ret_24h IS NOT NULL
        GROUP BY impact_direction
        ORDER BY n DESC LIMIT 5
    """)
    for x in cur.fetchall():
        A.append(("催化兑现", f"{_esc(x['impact_direction'])} · n={_num(x['n'],0)} · "
                            f"24h均值{_pct(x['avg24'])} · 超额{_pct(x['exc24'])}"))

    cur.execute("""
        SELECT notification_type, status, COUNT(*) AS n
        FROM biz.catalyst_notification_log
        WHERE sent_at >= NOW() - INTERVAL '24 hours'
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 8
    """)
    for x in cur.fetchall():
        C.append(("推送统计", f"{_esc(x['notification_type'])}/{_esc(x['status'])} · {_num(x['n'],0)} 条"))


# ══════════════════════════════════════════════════════════════════
# 6. #tasks 任务（只报异常）
# ══════════════════════════════════════════════════════════════════

def _collect_tasks(cur, payload: dict, C: list, metrics: dict):
    issues = 0
    cur.execute("""
        SELECT task, last_ok_at, LEFT(COALESCE(last_error,''), 140) AS err
        FROM biz.scan_heartbeat
        WHERE last_ok_at >= NOW() - INTERVAL '7 days'
          AND (last_ok_at < NOW() - INTERVAL '2 hours' OR last_error IS NOT NULL)
        ORDER BY last_ok_at NULLS FIRST LIMIT 6
    """)
    for x in cur.fetchall():
        C.append(("心跳异常", f"{_esc(x['task'])} · 最后成功 {_ts(x['last_ok_at'])} · {_esc(x['err'])}"))
        issues += 1

    cur.execute("""
        SELECT task_id, name, LEFT(COALESCE(error,''), 140) AS err
        FROM sys.task
        WHERE status = 'failed' AND ended_at >= NOW() - INTERVAL '24 hours'
        ORDER BY ended_at DESC LIMIT 6
    """)
    for x in cur.fetchall():
        C.append(("任务失败", f"{_esc(x['task_id'])} {_esc(x['name'])} · {_esc(x['err'])}"))
        issues += 1

    dq = payload.get("data_quality") or []
    for x in dq:
        if str(x.get("status", "ok")).lower() != "ok" or float(x.get("coverage") or 1) < 0.8 or (x.get("lag_days") or 0) >= 3:
            C.append(("数据质量", f"{_esc(x.get('section'))} · status={_esc(x.get('status'))} · "
                                 f"覆盖{_pct(float(x.get('coverage') or 0)*100,False)} · 滞后{_esc(x.get('lag_days'))}天"))
            issues += 1
    metrics["task_issues"] = issues


# ══════════════════════════════════════════════════════════════════
# 渲染
# ══════════════════════════════════════════════════════════════════

def _clip(items: list, cap: int) -> tuple[list, int]:
    return items[:cap], max(0, len(items) - cap)


_A_PRIORITY = (
    "🔴 证伪结论", "信号兑现", "昨日复盘", "高亮信号", "高危信号",
    "回测总览", "评分分层", "持有期", "多源共振", "催化剂", "催化兑现",
    "7日解锁", "抛压榜", "估值越界", "异动",
    "24h 涨幅", "24h 交易量", "ETF", "机构", "爆仓",
)


def _a_rank(tag: str) -> int:
    for i, p in enumerate(_A_PRIORITY):
        if str(tag).startswith(p):
            return i
    return len(_A_PRIORITY)


def _b_rank(item_html: str) -> int:
    t = str(item_html)
    if "证伪" in t or "打架" in t or "持有越久越亏" in t:
        return 0
    if "催化剂" in t:
        return 1
    if "巨额解锁" in t or "赛道多维共振" in t:
        return 2
    if "长尾初筛" in t:
        return 3
    return 4


def render_html(today: str, A: list, B: list, C: list, metrics: dict) -> str:
    A = sorted(A, key=lambda x: _a_rank(x[0]))
    B = sorted(B, key=_b_rank)
    a_show, a_omit = _clip(A, MAX_A)
    b_show, b_omit = _clip(B, MAX_B)
    c_show, c_omit = _clip(C, MAX_C)

    a_html = "".join(_a_row(t, v) for t, v in a_show) if a_show else \
        "<tr><td colspan='2' style='color:#94a3b8'>今日无交易输入</td></tr>"
    b_html = "".join(b_show) if b_show else "<li style='color:#94a3b8'>今日无高张力选题</li>"
    c_html = "".join(_c_row(t, v) for t, v in c_show) if c_show else \
        "<tr><td colspan='2' style='color:#4ade80'>✅ 全链路正常</td></tr>"

    brief = (
        f"快照 {_esc(metrics.get('brief_date','—'))} · "
        f"异动 {_esc(metrics.get('diff_items',0))} 条 · "
        f"共振 {_esc(metrics.get('resonance',0))} 个 · "
        f"A/B级催化 {_esc(metrics.get('catalyst_ab',0))} 个 · "
        f"7日解锁总额 {_usd(metrics.get('unlock_total',0))} · "
        f"回测 PF {_num(metrics.get('bt_pf'))} · "
        f"链路异常 {_esc(metrics.get('task_issues',0))} 项"
    )
    omit = "; ".join(x for x in [
        f"A 栏省略 {a_omit} 行" if a_omit else "",
        f"B 栏省略 {b_omit} 条" if b_omit else "",
        f"C 栏省略 {c_omit} 行" if c_omit else "",
    ] if x)

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head>
<body style="background:#0f172a;color:#e2e8f0;font-family:-apple-system,'Segoe UI',sans-serif;
             font-size:13px;line-height:1.55;margin:0;padding:20px">
<div style="max-width:940px;margin:0 auto">
  <h2 style="margin:0 0 4px;color:#f8fafc">🧭 每日信号汇总 · {_esc(today)}</h2>
  <div style="color:#94a3b8;font-size:12px;margin-bottom:16px">{brief}</div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px;margin-bottom:14px">
    <h3 style="margin:0 0 8px;color:#38bdf8;font-size:14px">A 栏 · 交易系统输入</h3>
    <table style="width:100%;border-collapse:collapse">{a_html}</table>
    {f'<div style="color:#94a3b8;font-size:11px;margin-top:6px">{_esc(omit)}</div>' if omit else ''}
  </div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px;margin-bottom:14px">
    <h3 style="margin:0 0 8px;color:#fbbf24;font-size:14px">B 栏 · KOL 选题素材</h3>
    <ol style="margin:0;padding-left:20px">{b_html}</ol>
  </div>

  <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px 18px">
    <h3 style="margin:0 0 8px;color:#f87171;font-size:14px">C 栏 · 数据质量与链路异常</h3>
    <table style="width:100%;border-collapse:collapse">{c_html}</table>
  </div>
  <div style="color:#64748b;font-size:11px;margin-top:12px">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 资料板块不纳入 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="每日信号汇总邮件（纯代码汇总）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印 HTML，不发送不写日志")
    ap.add_argument("--force", action="store_true", help="忽略当日幂等重发")
    args = ap.parse_args()

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    from psycopg.rows import dict_row

    settings = get_settings(require_database=True)
    today = date.today().isoformat()
    A: list[tuple[str, str]] = []
    B: list[str] = []
    C: list[tuple[str, str]] = []
    metrics: dict = {}

    with get_connection(settings.database_url) as conn:
        # 幂等：已发送当日则跳过（复用既有 notification_log 表，无需 DDL）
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
                    WHERE notification_type = 'daily_signal_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过每日信号汇总（--force 可重发）")
                    return 0

        with conn.cursor(row_factory=dict_row) as cur:
            payload: dict = {}
            # 先取快照 payload 供 _collect_tasks 复用（失败不阻断）
            try:
                cur.execute("SELECT payload FROM biz.daily_brief_snapshot ORDER BY brief_date DESC LIMIT 1")
                r = cur.fetchone()
                payload = (r["payload"] or {}) if r else {}
            except Exception:
                pass

            for label, fn in (
                ("#overview", lambda: _collect_overview(cur, A, B, C, metrics)),
                ("#market", lambda: _collect_market(cur, A, B, C, metrics)),
                ("#unlock", lambda: _collect_unlock(cur, A, B, C, metrics)),
                ("#backtest", lambda: _collect_backtest(A, B, C, metrics)),
                ("#catalyst", lambda: _collect_catalyst(cur, A, B, C, metrics)),
                ("#tasks", lambda: _collect_tasks(cur, payload, C, metrics)),
            ):
                _safe(label, fn, C)

        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = f"[每日信号汇总] {today} | 交易输入 {min(len(A), MAX_A)} · 选题 {min(len(B), MAX_B)} · 异常 {min(len(C), MAX_C)}"
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="每日信号汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'daily_signal_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 每日信号汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
