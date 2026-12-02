#!/usr/bin/env python3
"""涨幅榜池 · 每日信号清单邮件（当天 A/B/C 全部信号 → SMTP_TO）。

做什么
------
读 `biz.scan_gainer_signal` 的**当天自然日（Asia/Shanghai）全部信号**，按类型
（A 短线做多 / B 次档做多 / C 诱多做空）整理成 HTML 表格发一封邮件。与现有
两套邮件的区别（避免重复）：
  * `scan_gainers_v2 --alert`：每 30min 实时告警，只推 A 档新信号；
  * `build_gainer_daily_report.py`：每天 08:20 策略绩效日报（结算/成交/PF）；
  * **本脚本**：每天一次，当天全池**信号流水清单**（A/B/C 全列，含 OI 影子特征）。

口径
----
* 日期按北京时间自然日：scan_ts ∈ [当日 00:00 CST, 次日 00:00 CST)，用
  `>= %s AND < %s`（TIMESTAMPTZ 带时区参数）走 idx_scan_gainer_signal_ts 索引。
* 全部 signal_type 都列（含 C 研究信号，明确标注「非实盘」）；不并入任何绩效统计。
* `params` JSONB 取 chg1h_pct / vr_1h / wick_r / dd_24h_pct / oi_chg_12h / oi_bucket / oi_cov。
* 收件人：`to` 留空 → EmailNotifier 自动用 settings.smtp_to（沿用现有 SMTP_TO）。

用法
----
    python send_gainer_signal_brief.py                  # 发今天（北京时间）
    python send_gainer_signal_brief.py --date 2026-12-01  # 补发某天
    python send_gainer_signal_brief.py --skip-empty     # 无信号时不发
    python send_gainer_signal_brief.py --dry-run        # 只打印 HTML 不发送
    python send_gainer_signal_brief.py --selftest       # 纯本地自检（不连库）
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

SH = timezone(timedelta(hours=8))

TYPE_LABEL = {
    "SHORT_LONG": ("A 短线做多", "#1e40af"),
    "MID_LONG": ("B 次档做多", "#7c3aed"),
    "TRAP_SHORT": ("C 诱多做空（研究/非实盘）", "#6b7280"),
}
TYPE_ORDER = {"SHORT_LONG": 0, "MID_LONG": 1, "TRAP_SHORT": 2}


def _num(v, fmt: str = ".2f", suffix: str = "") -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):{fmt}}{suffix}"
    except (TypeError, ValueError):
        return "-"


def _parse_params(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def render_html(rows: list[dict], day: date) -> str:
    """rows 为 dict_row；按类型分组渲染。"""
    cnt = Counter(r["signal_type"] for r in rows)
    n_sym = len({r["symbol"] for r in rows})
    head = (
        f'<h2 style="margin:0 0 4px">涨幅榜池 · 当日信号清单</h2>'
        f'<p style="margin:0 0 12px;color:#666;font-size:13px">'
        f'{day:%Y-%m-%d}（北京时间） · 共 {len(rows)} 条 / {n_sym} 个币 · '
        f'A {cnt.get("SHORT_LONG", 0)} / B {cnt.get("MID_LONG", 0)} / C {cnt.get("TRAP_SHORT", 0)}'
        f'（C 为研究信号，非实盘）</p>'
    )
    if not rows:
        body = '<p style="color:#999">当日池内无信号。</p>'
    else:
        groups: dict[str, list[dict]] = {}
        for r in rows:
            groups.setdefault(r["signal_type"], []).append(r)
        parts = []
        for typ in sorted(groups, key=lambda t: TYPE_ORDER.get(t, 9)):
            label, color = TYPE_LABEL.get(typ, (typ, "#333"))
            sub = groups[typ]
            trs = []
            for r in sub:
                p = _parse_params(r.get("params"))
                bucket = p.get("oi_bucket")
                oi_s = "-"
                if p.get("oi_chg_12h") is not None:
                    tag = {1: "放行", 0: "拦截", -1: "无数据"}.get(bucket, "")
                    oi_s = f'{_num(p.get("oi_chg_12h"), ".2%")} {tag}'
                ts = r["scan_ts"]
                ts_bj = ts.astimezone(SH).strftime("%H:%M") if hasattr(ts, "astimezone") else str(ts)[11:16]
                trs.append(
                    "<tr>"
                    f"<td>{ts_bj}</td>"
                    f"<td><b>{r['symbol']}</b></td>"
                    f"<td>{_num(r.get('price_usd'), '.4f')}</td>"
                    f"<td>{_num(r.get('chg_24h_pct'), '+.1f', '%')}</td>"
                    f"<td>{_num(p.get('chg1h_pct'), '+.1f', '%')}</td>"
                    f"<td>{_num(r.get('vol_ratio_7d'), '.1f', 'x')}</td>"
                    f"<td>{_num(r.get('funding_rate'), '.4%')}</td>"
                    f"<td>{_num(p.get('dd_24h_pct'), '.1f', '%')}</td>"
                    f"<td>{oi_s}</td>"
                    f"<td>{r.get('status') or '-'}</td>"
                    "</tr>"
                )
            parts.append(
                f'<h3 style="color:{color};font-size:15px;margin:14px 0 6px">{label} · {len(sub)} 条</h3>'
                '<table border="1" cellspacing="0" cellpadding="5" '
                'style="border-collapse:collapse;font-size:12px;width:100%">'
                '<tr style="background:#f5f5f5">'
                '<th>时间</th><th>币种</th><th>价格</th><th>chg24</th><th>chg1h</th>'
                '<th>量比7d</th><th>资金费</th><th>回撤24h</th><th>OI 12h(影子)</th><th>状态</th>'
                '</tr>' + "".join(trs) + '</table>'
            )
        body = "".join(parts)
    foot = (
        '<p style="color:#999;font-size:12px;margin-top:12px">'
        'OI 12h 为影子闸门特征（只记录不拦截，阈值 1.0）；A/B 为实盘白名单，C 仅研究。'
        '本邮件为数据分析参考，不构成投资建议。</p>'
    )
    return f'<html><body style="font-family:Arial,\'Microsoft YaHei\',sans-serif">{head}{body}{foot}</body></html>'


def main() -> int:
    ap = argparse.ArgumentParser(description="涨幅榜池当日信号清单邮件")
    ap.add_argument("--date", type=str, default="", help="补发某天（YYYY-MM-DD，北京时间；默认今天）")
    ap.add_argument("--skip-empty", action="store_true", help="当日无信号时不发邮件")
    ap.add_argument("--dry-run", action="store_true", help="只打印 HTML 不发送")
    ap.add_argument("--selftest", action="store_true", help="纯本地自检，不连库")
    args = ap.parse_args()

    if args.selftest:
        from datetime import datetime as _dt
        fake = [{
            "scan_ts": _dt.now(SH), "symbol": "BTCUSDT", "price_usd": 60000,
            "chg_24h_pct": 55.2, "vol_ratio_7d": 6.1, "funding_rate": 0.0001,
            "signal_type": "SHORT_LONG", "status": "active",
            "params": json.dumps({"chg1h_pct": 3.2, "dd_24h_pct": 5.1,
                                  "oi_chg_12h": 1.23, "oi_bucket": 1}),
        }]
        html = render_html(fake, date.today())
        assert "BTCUSDT" in html and "放行" in html and "A 短线做多" in html
        print("[selftest] render_html OK（含符号/OI分档/类型标签），未连库")
        return 0

    day = date.fromisoformat(args.date) if args.date else datetime.now(SH).date()
    start = datetime.combine(day, time.min, tzinfo=SH)
    end = start + timedelta(days=1)

    from crypto_research.config import get_settings
    from crypto_research.db.conn import get_connection
    import psycopg.rows

    settings = get_settings(require_database=True)
    with get_connection(settings.database_url) as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                """
                SELECT scan_ts, symbol, price_usd, chg_24h_pct, vol_ratio_7d,
                       funding_rate, signal_type, signal_window, direction, status, params
                  FROM biz.scan_gainer_signal
                 WHERE scan_ts >= %s AND scan_ts < %s
                 ORDER BY scan_ts
                """,
                (start, end),
            )
            rows = cur.fetchall()

    html = render_html(rows, day)
    cnt = Counter(r["signal_type"] for r in rows)
    n_sym = len({r["symbol"] for r in rows})
    print(f"[gainer-brief] {day:%Y-%m-%d} CST：{len(rows)} 条 / {n_sym} 币 "
          f"(A {cnt.get('SHORT_LONG', 0)} B {cnt.get('MID_LONG', 0)} C {cnt.get('TRAP_SHORT', 0)})")
    if args.dry_run:
        print(html)
        return 0
    if not rows and args.skip_empty:
        print("[gainer-brief] 当日无信号且 --skip-empty，跳过发送")
        return 0

    from crypto_research.clients.notifier import EmailNotifier
    notifier = EmailNotifier(settings)
    if not notifier.configured:
        print("[WARN] SMTP 未配置，跳过发送")
        print(html)
        return 0
    subject = (f"📈 涨幅榜池信号清单（{day:%m-%d} · "
               f"A{cnt.get('SHORT_LONG', 0)}/B{cnt.get('MID_LONG', 0)}/C{cnt.get('TRAP_SHORT', 0)} · {n_sym}币）")
    ok, msg = notifier.send(subject, html, from_name="涨幅榜信号扫描")
    print(f"[gainer-brief] 发送结果: {'成功' if ok else '失败'} - {msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
