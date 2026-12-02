#!/usr/bin/env python3
"""涨幅榜候选池 · 每日命中清单邮件（当天 biz.gainer_prepool → SMTP_TO）。

做什么
------
读 `biz.gainer_prepool`（候选池预筛旁路表，见 fix_120 / scan_gainer_prepool.py）
当天自然日（Asia/Shanghai）的命中，按命中时间倒序整理成 HTML 表发一封邮件。
这是**候选池观察**，不是实盘信号：行内币尚未走 A/B 事件检测与闸门下单。

口径
----
* 日期按北京时间自然日：bar_ts ∈ [当日 00:00 CST, 次日 00:00 CST)，走索引。
* 收件人：`to` 留空 → EmailNotifier 自动用 settings.smtp_to。
* 无命中也发一封（证明任务在跑），`--skip-empty` 可关。

用法
----
    python send_prepool_brief.py                    # 发今天
    python send_prepool_brief.py --date 2026-12-01  # 补发某天
    python send_prepool_brief.py --dry-run          # 只打印 HTML 不发送
    python send_prepool_brief.py --selftest         # 纯本地自检（不连库）
"""
from __future__ import annotations

import argparse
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


def _num(v, fmt: str = ".2f", suffix: str = "") -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):{fmt}}{suffix}"
    except (TypeError, ValueError):
        return "-"


def render_html(rows: list[dict], day: date) -> str:
    n_sym = len({r["symbol"] for r in rows})
    # 按命中 bar 的小时分布（观察每 30min 预筛的命中节奏）
    hours = Counter(r["bar_ts"].astimezone(SH).strftime("%H") for r in rows)
    head = (
        '<h2 style="margin:0 0 4px">涨幅榜池 · 候选池预筛命中</h2>'
        f'<p style="margin:0 0 12px;color:#666;font-size:13px">'
        f'{day:%Y-%m-%d}（北京时间） · 命中 {len(rows)} 条 / {n_sym} 个币 · '
        f'条件 chg24∈[10%,30%) + 1h量比≥3 + 收盘破前4h高点 · '
        f'<b>候选池观察，非实盘信号</b></p>'
    )
    if not rows:
        body = '<p style="color:#999">当日候选池无命中。</p>'
    else:
        trs = []
        for r in rows:
            ts = r["bar_ts"].astimezone(SH).strftime("%m-%d %H:%M")
            seen = r["first_seen"].astimezone(SH).strftime("%H:%M") if r.get("first_seen") else "-"
            trs.append(
                "<tr>"
                f"<td>{ts}</td>"
                f"<td><b>{r['symbol']}</b></td>"
                f"<td>{_num(r.get('chg_24h_pct'), '+.2f', '%')}</td>"
                f"<td>{_num(r.get('vr_1h'), '.2f', 'x')}</td>"
                f"<td>{_num(r.get('close_px'), '.4f')}</td>"
                f"<td>{_num(r.get('high_4h_prev'), '.4f')}</td>"
                f"<td>{_num(r.get('quote_vol') and float(r['quote_vol'])/1e6, '.1f', 'M')}</td>"
                f"<td>{seen}</td>"
                "</tr>"
            )
        body = (
            '<table border="1" cellspacing="0" cellpadding="5" '
            'style="border-collapse:collapse;font-size:12px;width:100%">'
            '<tr style="background:#f5f5f5">'
            '<th>命中bar(北京)</th><th>币种</th><th>chg24</th><th>1h量比</th>'
            '<th>收盘价</th><th>前4h高点</th><th>成交额</th><th>首次扫到</th>'
            '</tr>' + "".join(trs) + '</table>'
        )
    foot = (
        '<p style="color:#999;font-size:12px;margin-top:12px">'
        f'小时分布：{" ".join(f"{h}时×{n}" for h, n in sorted(hours.items()))}。<br>'
        '候选池只作观察与母池扩大：池内币继续走现有 A/B 事件检测，触发后再走全套闸门下单；'
        '本清单不落信号、不告警、不下单。本邮件为数据分析参考，不构成投资建议。</p>'
    )
    return f'<html><body style="font-family:Arial,\'Microsoft YaHei\',sans-serif">{head}{body}{foot}</body></html>'


def main() -> int:
    ap = argparse.ArgumentParser(description="涨幅榜候选池命中清单邮件")
    ap.add_argument("--date", type=str, default="", help="补发某天（YYYY-MM-DD，北京时间；默认今天）")
    ap.add_argument("--skip-empty", action="store_true", help="当日无命中时不发邮件")
    ap.add_argument("--dry-run", action="store_true", help="只打印 HTML 不发送")
    ap.add_argument("--selftest", action="store_true", help="纯本地自检，不连库")
    args = ap.parse_args()

    if args.selftest:
        fake = [{
            "bar_ts": datetime(2026, 12, 2, 10, tzinfo=SH),
            "first_seen": datetime(2026, 12, 2, 10, 3, tzinfo=SH),
            "symbol": "BTCUSDT", "chg_24h_pct": 18.5, "vr_1h": 4.2,
            "close_px": 60000, "high_4h_prev": 58000, "quote_vol": 12_000_000,
        }]
        html = render_html(fake, date(2026, 12, 2))
        assert "BTCUSDT" in html and "候选池" in html and "非实盘信号" in html
        print("[selftest] render_html OK（含符号/候选池标注/非实盘声明），未连库")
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
                SELECT symbol, bar_ts, first_seen, close_px, chg_24h_pct,
                       vr_1h, high_4h_prev, quote_vol
                  FROM biz.gainer_prepool
                 WHERE bar_ts >= %s AND bar_ts < %s
                 ORDER BY bar_ts DESC
                """,
                (start, end),
            )
            rows = cur.fetchall()

    html = render_html(rows, day)
    n_sym = len({r["symbol"] for r in rows})
    print(f"[prepool-brief] {day:%Y-%m-%d} CST：{len(rows)} 条命中 / {n_sym} 币")
    if args.dry_run:
        print(html)
        return 0
    if not rows and args.skip_empty:
        print("[prepool-brief] 当日无命中且 --skip-empty，跳过发送")
        return 0

    from crypto_research.clients.notifier import EmailNotifier
    notifier = EmailNotifier(settings)
    if not notifier.configured:
        print("[WARN] SMTP 未配置，跳过发送")
        print(html)
        return 0
    subject = f"📋 涨幅榜候选池命中（{day:%m-%d} · {len(rows)}条/{n_sym}币 · 观察非实盘）"
    ok, msg = notifier.send(subject, html, from_name="涨幅榜候选池预筛")
    print(f"[prepool-brief] 发送结果: {'成功' if ok else '失败'} - {msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
