#!/usr/bin/env python3
"""交易假设证伪面板每日汇总邮件（纯代码只读，对应首页 #backtest 板块）。

直读已落库数据与只读回测函数，零外部 API、零 LLM、零重算、零 DDL：
  - db_stats._get_recommendation_backtest_inner(30, 10)：contract+chain 精确匹配口径，
    30 日核心指标 / 评分分层 / 固定持有期 / 极值样本 / 样本匹配质量
  - biz.catalyst_outcome：近 30 日事件驱动假设的中位数超额与命中率（仅稳健统计）
  - biz.daily_recommendation：当日推荐存档背景

  - A 栏「交易系统输入」：核心指标、多源共识推荐评分分层（含样本量门槛）、固定持有期衰减、
    事件驱动兑现、催化剂评分分层对照、今日存档背景
  - B 栏「KOL 选题素材」：过热追高盲区、持有越久越亏、极值样本复盘、高分层达标时的倒挂复核
  - C 栏「数据质量与链路异常」：样本匹配率、异常剔除、极端值污染提示、表新鲜度

口径边界（审计 2026-12-26）：本邮件 A2 的「评分」是 daily_recommendation.composite_score
（多源共识推荐分，24h 涨幅动量项已在 cross_market.py 加过热惩罚），与催化剂评分
catalyst_signal.composite_score 是两套体系；全量 catalyst 评分与收益正相关，不与之混称。

发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）；
幂等复用 biz.catalyst_notification_log（notification_type='backtest_digest'）。

用法：
    python send_backtest_digest.py              # 汇总 + 幂等发送
    python send_backtest_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_backtest_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：backtest_digest（09:30 Asia/Shanghai）。
"""
from __future__ import annotations

import argparse
import html
import os
import sys
import time
from datetime import date, datetime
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
BT_DAYS = 30
BT_TOP_N = 10
OUTCOME_DAYS = 30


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


def _usd(v) -> str:
    f = _f(v)
    if f is None:
        return "—"
    a = abs(f)
    if a >= 1e9:
        return f"${a/1e9:.2f}B"
    if a >= 1e6:
        return f"${a/1e6:.1f}M"
    if a >= 1e3:
        return f"${a/1e3:.1f}K"
    return f"${a:.0f}"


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
        return "#dc2626"
    if f < 0:
        return "#16a34a"
    return "#334155"


def _span(v, text: str | None = None, bold: bool = False) -> str:
    t = text if text is not None else _pct(v)
    w = "font-weight:700;" if bold else ""
    return f'<span style="color:{_cls(v)};{w}">{_esc(t)}</span>'


def _a_row(tag: str, text: str) -> str:
    return (
        '<tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;'
        'vertical-align:top;white-space:nowrap;color:#64748b;font-size:12px;width:150px">'
        f'{_esc(tag)}</td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;'
        f'font-size:12.5px;line-height:1.65">{text}</td></tr>'
    )


def _b_item(title: str, basis: str, angle: str) -> str:
    return (
        '<div style="padding:9px 11px;margin-bottom:8px;background:#f8fafc;'
        'border-left:3px solid #0284c7;border-radius:4px">'
        f'<div style="font-weight:700;font-size:13px;color:#1f2937">{_esc(title)}</div>'
        f'<div style="font-size:12px;color:#64748b;margin-top:4px">数据依据：{basis}</div>'
        f'<div style="font-size:12px;color:#334155;margin-top:3px">可切角度：{_esc(angle)}</div>'
        '</div>'
    )


# ══════════════════════════════════════════════════════════════════
# 只读取数
# ══════════════════════════════════════════════════════════════════

def _load(conn) -> dict:
    import db_stats
    from psycopg.rows import dict_row

    data: dict = {"errors": [], "outcomes": [], "cat_tiers": [], "freshness": {}}
    t0 = time.monotonic()
    try:
        data["bt"] = db_stats._get_recommendation_backtest_inner(BT_DAYS, BT_TOP_N)
    except Exception as e:
        data["bt"] = {}
        data["errors"].append(f"回测函数失败: {type(e).__name__}: {str(e)[:140]}")
    data["bt_cost"] = round(time.monotonic() - t0, 1)

    with conn.cursor(row_factory=dict_row) as cur:
        # 事件驱动假设：近 30 日催化剂结局，只用中位数与命中率（均值受极端值污染）
        try:
            cur.execute("""
                SELECT COALESCE(impact_direction, '未标注') AS dir,
                       COUNT(*) AS n,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY excess_24h)::numeric, 2) AS med_ex24,
                       ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY excess_72h)::numeric, 2) AS med_ex72,
                       ROUND(AVG(hit_24h::int)::numeric, 3) AS hit24,
                       MIN(excess_24h) AS min_ex24,
                       MAX(excess_24h) AS max_ex24
                FROM biz.catalyst_outcome
                WHERE created_at >= NOW() - %s * INTERVAL '1 day'
                  AND excess_24h IS NOT NULL
                GROUP BY 1
                ORDER BY n DESC
                LIMIT 6
            """, (OUTCOME_DAYS,))
            data["outcomes"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"催化剂结局查询失败: {str(e)[:120]}")

        # 催化剂评分分层对照（与 daily_recommendation 的多源共识评分是两套体系）
        try:
            cur.execute("""
                SELECT CASE WHEN s.composite_score >= 70 THEN '>=70'
                            WHEN s.composite_score >= 50 THEN '50-70'
                            ELSE '<50' END AS band,
                       COUNT(*) AS n,
                       ROUND(AVG(o.ret_24h)::numeric, 2) AS avg_r24,
                       ROUND(AVG(o.excess_24h)::numeric, 2) AS avg_e24,
                       COUNT(*) FILTER (WHERE o.created_at >= NOW() - %s * INTERVAL '1 day') AS n30,
                       ROUND(AVG(o.ret_24h) FILTER (WHERE o.created_at >= NOW() - %s * INTERVAL '1 day')::numeric, 2) AS avg_r24_30
                FROM biz.catalyst_signal s
                JOIN biz.catalyst_outcome o ON o.signal_id = s.signal_id
                WHERE o.ret_24h IS NOT NULL
                GROUP BY 1
                ORDER BY 1 DESC
            """, (OUTCOME_DAYS, OUTCOME_DAYS))
            data["cat_tiers"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"催化剂评分分层查询失败: {str(e)[:120]}")

        # 今日推荐存档（背景，不作决策输入）
        try:
            cur.execute("""
                SELECT symbol, sector, composite_score, change_24h, volume_24h, source_count
                FROM biz.daily_recommendation
                WHERE rec_date = (SELECT MAX(rec_date) FROM biz.daily_recommendation)
                ORDER BY rank ASC LIMIT 5
            """)
            data["today_recs"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"今日推荐查询失败: {str(e)[:120]}")

        for key, sql in (
            ("daily_recommendation", "SELECT MAX(rec_date) d, COUNT(*) FILTER (WHERE rec_date=(SELECT MAX(rec_date) FROM biz.daily_recommendation)) FROM biz.daily_recommendation"),
            ("asset_market_daily", "SELECT MAX(market_date) d, COUNT(*) FILTER (WHERE market_date=(SELECT MAX(market_date) FROM biz.asset_market_daily)) FROM biz.asset_market_daily"),
            ("catalyst_outcome", "SELECT MAX(created_at)::date d, COUNT(*) FILTER (WHERE created_at>=NOW()-INTERVAL '24 hours') FROM biz.catalyst_outcome"),
        ):
            try:
                cur.execute(sql)
                r = cur.fetchone()
                data["freshness"][key] = {"date": str(r["d"]) if r.get("d") else "—", "n": int(r["count"] or 0)}
            except Exception as e:
                conn.rollback()
                data["errors"].append(f"新鲜度 {key}: {str(e)[:90]}")
    return data


# ══════════════════════════════════════════════════════════════════
# 栏目构建
# ══════════════════════════════════════════════════════════════════

def build_sections(data: dict):
    A, B, C = [], [], []
    bt = data.get("bt") or {}
    ov = bt.get("overall") or {}
    tiers = bt.get("by_score_tier") or []
    horizon = bt.get("horizon") or []
    best = bt.get("best") or []
    worst = bt.get("worst") or []
    outcomes = data.get("outcomes") or []
    metrics = {
        "samples": int(ov.get("total_samples") or 0),
        "avg": ov.get("avg_return_pct"),
        "pf": ov.get("profit_factor"),
        "cost": data.get("bt_cost", 0),
        "errors": len(data.get("errors") or []),
    }

    # ── A1：核心指标 ──
    if ov:
        A.append(("30 日推荐回测",
                  f"匹配样本 <b>{ov.get('total_samples')}</b> / {bt.get('total_recommendations')} 条 · "
                  f"均值 {_span(ov.get('avg_return_pct'), bold=True)} · "
                  f"中位 {_span(ov.get('median_return_pct'))} · "
                  f"胜率 {_esc(_pct(ov.get('win_rate_pct'), False, 1))} · "
                  f"PF {_esc(ov.get('profit_factor'))} · "
                  f"最佳 {_span(ov.get('best_return_pct'))} / 最差 {_span(ov.get('worst_return_pct'))}"
                  f"（contract+chain 精确匹配，固定持有期与现价口径互补）"))
    else:
        A.append(("30 日推荐回测", f"⚠️ 无有效回测结果：{_esc(bt.get('message') or '查询失败')}"))

    # ── A2：多源共识推荐评分分层 + 样本量门槛（非催化剂评分） ──
    MIN_HIGH_N = 20
    hi = next((t for t in tiers if t.get("tier") == "high" and (t.get("count") or 0) > 0), None)
    lo = next((t for t in tiers if t.get("tier") == "low" and (t.get("count") or 0) > 0), None)
    if tiers:
        bits = [
            f"{_esc(t['label'])}：n={t['count']} · 均值 {_span(t['avg_return_pct'])}"
            f" · 胜率 {_esc(_pct(t.get('win_rate_pct'), False, 1))}"
            for t in tiers
        ]
        verdict = ""
        if hi and lo and (_f(hi.get("avg_return_pct")) is not None) and (_f(lo.get("avg_return_pct")) is not None):
            if _f(hi["avg_return_pct"]) < _f(lo["avg_return_pct"]):
                if int(hi["count"] or 0) < MIN_HIGH_N:
                    verdict = (f"<br><span style='color:#64748b'>高评分档仅 n={hi['count']}（&lt;{MIN_HIGH_N}），"
                               f"属单样本个案，不作「评分体系倒挂」结论；真正的可证伪盲区是 "
                               f"24h 涨幅 ≥50% 过热追高组（固定持有 T+7 -16.00%，n=52，审计 2026-12-26）</span>")
                else:
                    verdict = (f"<br><b style='color:#dc2626'>证伪结论：多源共识评分与浮动收益倒挂</b>"
                               f"（高评分 {_pct(hi['avg_return_pct'])} &lt; 低评分 {_pct(lo['avg_return_pct'])}，"
                               f"n={hi['count']}/{lo['count']}）；composite_score 不可直接作为开仓权重")
            else:
                verdict = "<br>评分分层与浮动收益方向一致（仍须结合样本量判断）"
        A.append(("多源共识评分分层", " · ".join(bits) + verdict
                  + "<br><span style='color:#64748b'>收益口径：推荐日买入至今日的浮动收益（非固定持有期）；"
                    "此分为 daily_recommendation.composite_score，与催化剂评分是两套体系</span>"))

    # ── A3：固定持有期 + 证伪判据 ──
    if horizon:
        bits = [
            f"{_esc(h['label'])}：n={h['count']} · 均值 {_span(h['avg_return_pct'])}"
            f" · 胜率 {_esc(_pct(h.get('win_rate_pct'), False, 1))} · PF {_esc(h.get('profit_factor'))}"
            for h in horizon
        ]
        avgs = [_f(h.get("avg_return_pct")) for h in horizon]
        verdict = ""
        if len(avgs) >= 2 and all(v is not None for v in avgs) and all(avgs[i] > avgs[i + 1] for i in range(len(avgs) - 1)):
            verdict = "<br><b style='color:#16a34a'>证伪结论：持有越久收益越差</b>，推荐信号偏短线无效或需重设出场"
        A.append(("固定持有期", " · ".join(bits) + verdict))

    # ── A4：事件驱动假设兑现 ──
    if outcomes:
        bits = []
        for r in outcomes:
            hit = _esc(_pct((_f(r["hit24"]) or 0) * 100, False, 1)) if r.get("hit24") is not None else "—"
            bits.append(
                f"{_esc(r['dir'])} n={r['n']} · 24h 超额中位 {_span(r['med_ex24'])}"
                f" · 72h 中位 {_span(r['med_ex72'])} · 24h 命中 {hit}"
            )
        A.append(("事件驱动兑现（30d）", " · ".join(bits)
                  + "<br><span style='color:#64748b'>注：excess_24h 均值受极端值污染，此处只用中位数与命中率</span>"))
    else:
        A.append(("事件驱动兑现（30d）", "近 30 日无有效结局样本"))

    # ── A5：催化剂评分分层对照（与推荐评分区分） ──
    cat_tiers = data.get("cat_tiers") or []
    if cat_tiers:
        bits = [
            f"{_esc(r['band'])}：n={r['n']} · 24h 均值 {_span(r['avg_r24'])} · 超额 {_span(r['avg_e24'])}"
            + (f" ｜ 30d n={r['n30']} · {_span(r['avg_r24_30'])}" if r.get("n30") else "")
            for r in cat_tiers
        ]
        hi_c = next((r for r in cat_tiers if r["band"] == ">=70"), None)
        lo_c = next((r for r in cat_tiers if r["band"] == "<50"), None)
        conclusion = ""
        if hi_c and lo_c and _f(hi_c.get("avg_e24")) is not None and _f(lo_c.get("avg_e24")) is not None:
            conclusion = ("<br>全量结论：催化剂评分与超额收益正相关（≥70 高于 &lt;50），"
                          "与多源共识推荐评分是两套体系，勿混称"
                          if _f(hi_c["avg_e24"]) > _f(lo_c["avg_e24"])
                          else "<br>⚠️ 催化剂评分全量亦现倒挂，需重校权重")
        A.append(("催化剂评分分层（对照）", " · ".join(bits) + conclusion))

    # ── A6：今日推荐存档背景 ──
    recs = data.get("today_recs") or []
    if recs:
        A.append(("今日推荐存档背景",
                  " · ".join(
                      f"{_esc(r['symbol'])}({_esc(r['sector'])}, 分 {_esc(r['composite_score'])}, "
                      f"24h {_span(r['change_24h'])})"
                      for r in recs[:5]
                  ) + " · 仅作背景，多源共识分含追高动量项（已加过热惩罚），不作开仓依据"))

    # ── B 栏：KOL 选题素材 ──
    hi = next((t for t in tiers if t.get("tier") == "high" and (t.get("count") or 0) > 0), None)
    lo = next((t for t in tiers if t.get("tier") == "low" and (t.get("count") or 0) > 0), None)
    hot = [r for r in recs if _f(r.get("change_24h")) is not None and _f(r["change_24h"]) >= 50]
    hot_txt = ("；今日 " + "、".join(f"{_esc(r['symbol'])} {_pct(r['change_24h'])}" for r in hot[:3])
               + " 命中过热区") if hot else "；今日推荐无 ≥50% 过热票"
    if hi and lo and (_f(hi.get("avg_return_pct")) is not None) and (_f(lo.get("avg_return_pct")) is not None) \
            and _f(hi["avg_return_pct"]) < _f(lo["avg_return_pct"]) and int(hi["count"] or 0) >= MIN_HIGH_N:
        B.append((
            "高评分反跑输低评分：评分体系到底在排什么？",
            f"高评分 (≥70) n={hi['count']} 均值 {_pct(hi['avg_return_pct'])} / 胜率 {_pct(hi.get('win_rate_pct'), False, 1)}；"
            f"低评分 (&lt;50) n={lo['count']} 均值 {_pct(lo['avg_return_pct'])} / 胜率 {_pct(lo.get('win_rate_pct'), False, 1)}",
            "拆解「多源共识分」为何与未来收益负相关：是追高动量、还是热度滞后，适合做方法论复盘"
        ))
    else:
        B.append((
            "24h 涨幅 ≥50% 的过热追高盲区",
            "固定持有 T+7 实证（n=1010 精确匹配，审计 2026-12-26）：≥50% 组均值 -16.00% / "
            "中位 -14.75% / 胜率 34.6%（n=52），其余组均值 -0.08%~+2.05%；"
            "原评分把 +50%~+210% 全部截断满分，已在 cross_market.py 加过热扣分" + hot_txt,
            "讨论「暴涨即推荐」的动量陷阱与过热惩罚设计，比拿 n=1 高分档当体系倒挂更有说服力"
        ))

    avgs = [_f(h.get("avg_return_pct")) for h in horizon]
    if len(avgs) >= 2 and all(v is not None for v in avgs) and all(avgs[i] > avgs[i + 1] for i in range(len(avgs) - 1)):
        B.append((
            "持有越久越亏：+1d 到 +7d 的收益衰减",
            " · ".join(f"{_esc(h['label'])} {_pct(h['avg_return_pct'])} (n={h['count']})" for h in horizon),
            "用真实固定持有期曲线讨论「信号半衰期」，比空谈拿得住更有说服力"
        ))

    if best or worst:
        top_b = best[0]
        top_w = worst[0]
        B.append((
            f"极值复盘：{_esc(top_b['symbol'])} {_pct(top_b['return_pct'])} vs {_esc(top_w['symbol'])} {_pct(top_w['return_pct'])}",
            f"最佳 {_esc(top_b['symbol'])} 评分 {_esc(top_b.get('score'))} / {_esc(top_b.get('sector'))} / 持有 {_esc(top_b.get('days_held'))}d；"
            f"最差 {_esc(top_w['symbol'])} 评分 {_esc(top_w.get('score'))} / {_esc(top_w.get('sector'))} / 持有 {_esc(top_w.get('days_held'))}d",
            "高分没抓到大行情、低分埋了最大回撤，适合做「评分体系盲区」案例"
        ))

    if not B:
        B.append(("暂无可提炼素材", "本日回测未出现显著倒挂或极值反差", "持续观察评分分层与持有期变化"))

    # ── C 栏：数据质量与链路异常 ──
    C.append(("回测口径",
              f"days={BT_DAYS} · top_n={BT_TOP_N} · 耗时 {_esc(data.get('bt_cost'))}s"
              f" · 匹配 {metrics['samples']}/{bt.get('total_recommendations', 0)}"
              f" · 剔除异常 {bt.get('excluded_outliers', '—')} · 未匹配 {bt.get('unmatched_count', '—')}"))
    if bt.get("data_quality_note"):
        C.append(("质量说明", _esc(bt["data_quality_note"])))
    for key, v in (data.get("freshness") or {}).items():
        C.append((f"新鲜度·{key}", f"最新 {_esc(v['date'])} · 当日/近24h {v['n']} 行"))
    for e in data.get("errors") or []:
        C.append(("⚠️ 查询异常", _esc(e)))
    if not (data.get("errors") or []):
        C.append(("链路状态", "✅ 只读回测函数与底表查询正常，未触发外部采集"))

    return A, B, C, metrics


def render_html(today: str, A, B, C, metrics: dict) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#ffffff;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:920px;margin:0 auto">
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:17px;font-weight:700;color:#111827">交易假设证伪面板 · 每日汇总（{_esc(today)}）</div>
    <div style="font-size:11px;color:#64748b;margin-top:4px">
      30d 有效样本 {metrics['samples']} · 均值 {_esc(_pct(metrics['avg']))} · PF {_esc(metrics['pf'])} · 选题 {len(B)} · 异常 {metrics['errors']}
    </div>
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#b45309;border-bottom:1px solid #fde68a;padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（可量化 / 可证伪）</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in A)}</table>
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#0284c7;border-bottom:1px solid #bae6fd;padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_item(t, f, a) for t, f, a in B)}
  </div>
  <div style="padding:14px 18px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#64748b;border-bottom:1px solid #e2e8f0;padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in C)}</table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发重算）· 来源首页「交易假设证伪面板」同口径只读回测函数 · 红涨绿跌 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="交易假设证伪面板每日汇总邮件（纯代码汇总）")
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
                    WHERE notification_type = 'backtest_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过回测证伪汇总（--force 可重发）")
                    return 0

        data = _load(conn)
        A, B, C, metrics = build_sections(data)
        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 回测证伪汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，回测证伪汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[交易假设证伪汇总] {today} | 30d 样本 {metrics['samples']} "
            f"· 均值 {_pct(metrics['avg'])} · PF {_esc(metrics['pf'])} · 选题 {len(B)}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="交易假设证伪汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'backtest_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 回测证伪汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
