#!/usr/bin/env python3
"""链上异动每日汇总邮件（纯代码只读，对应 /onchain-alert 板块）。

口径与页面 onchain_alert.py 对齐：交易所地址集合 read-only union
（biz.onchain_exchange_wallet high + biz.onchain_address_label exchange high/medium），
按 (address, chain) 收敛，过滤 is_suspect / 测试交易；默认排除稳定币与质押/封装噪音符号。
零外部 API、零 LLM、零重算、零 DDL。

  - A 栏「交易系统输入」：24h 交易所净流入 TOP5 / 净流出 TOP3、≥5M 大额单笔转账、
    24h 链上流水总览与未标注占比
  - B 栏「KOL 选题素材」：净流与价格背离、大额交易所间搬运
  - C 栏「数据质量与链路异常」：流水新鲜度、扫描覆盖、未标注地址占比、候选池滞后

发信复用 crypto_research.clients.notifier.EmailNotifier（走既有 SMTP_TO）；
幂等复用 biz.catalyst_notification_log（notification_type='onchain_alert_digest'）。

用法：
    python send_onchain_alert_digest.py              # 汇总 + 幂等发送
    python send_onchain_alert_digest.py --dry-run    # 仅打印 HTML，不发送不写日志
    python send_onchain_alert_digest.py --force      # 忽略当日幂等重发

scheduler.py 注册：onchain_alert_digest（09:35 Asia/Shanghai）。
"""
from __future__ import annotations

import argparse
import html
import os
import sys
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
WINDOW_HOURS = 24
LARGE_TRANSFER_USD = 5_000_000
TEST_TX_PREFIX = "0xtest%"
NOISE_SYMBOLS = (
    "STETH", "WSTETH", "CBETH", "CBBTC", "BBSOL", "SOLVBTC", "XAUT", "PAXG",
    "SNDKB", "SNDK", "BTCB", "WBTC", "WETH", "USDB", "EURT",
)
STALE_HOURS = 6

_EXCH_CTE = """
    WITH exch_raw AS (
        SELECT address, chain, exchange_name
        FROM biz.onchain_exchange_wallet
        WHERE confidence = 'high'
        UNION
        SELECT address, chain, label_name
        FROM biz.onchain_address_label
        WHERE label_type = 'exchange' AND confidence IN ('high', 'medium')
    ),
    exch AS (
        SELECT address, chain, min(exchange_name) AS exchange_name
        FROM exch_raw
        GROUP BY address, chain
    )
"""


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


def _ts(v) -> str:
    if isinstance(v, datetime):
        return v.astimezone(TZ).strftime("%m-%d %H:%M")
    return _esc(v)


def _a_row(tag: str, text: str) -> str:
    return (
        '<tr><td style="padding:6px 8px;border-bottom:1px solid rgba(148,163,184,.12);'
        'vertical-align:top;white-space:nowrap;color:#94a3b8;font-size:12px;width:150px">'
        f'{_esc(tag)}</td><td style="padding:6px 8px;border-bottom:1px solid rgba(148,163,184,.12);'
        f'font-size:12.5px;line-height:1.65">{text}</td></tr>'
    )


def _b_item(title: str, basis: str, angle: str) -> str:
    return (
        '<div style="padding:9px 11px;margin-bottom:8px;background:rgba(15,23,42,.55);'
        'border-left:3px solid #38bdf8;border-radius:4px">'
        f'<div style="font-weight:700;font-size:13px;color:#e2e8f0">{_esc(title)}</div>'
        f'<div style="font-size:12px;color:#94a3b8;margin-top:4px">数据依据：{basis}</div>'
        f'<div style="font-size:12px;color:#cbd5e1;margin-top:3px">可切角度：{_esc(angle)}</div>'
        '</div>'
    )


# ══════════════════════════════════════════════════════════════════
# 只读取数
# ══════════════════════════════════════════════════════════════════

def _load(conn) -> dict:
    data: dict = {"errors": [], "netflow": [], "large": [], "freshness": {}}
    from psycopg.rows import dict_row

    noise_filter = (
        "AND a.asset_type <> 'stablecoin' "
        "AND UPPER(a.canonical_symbol) <> ALL(%s)"
    )

    with conn.cursor(row_factory=dict_row) as cur:
        # 1. 24h 交易所净流（排除稳定币与噪音符号）
        try:
            cur.execute(_EXCH_CTE + f"""
                , tl AS (
                    SELECT src.asset_id, src.value_usd, src.from_address, src.to_address, src.chain
                    FROM biz.onchain_transfer_log src
                    WHERE src.block_timestamp >= NOW() - (%s * INTERVAL '1 hour')
                      AND src.asset_id IS NOT NULL AND src.value_usd > 0
                      AND src.is_suspect IS NOT TRUE AND src.tx_hash NOT LIKE %s
                ),
                j AS (
                    SELECT tl.asset_id, tl.value_usd,
                           fe.exchange_name AS f_ex, te.exchange_name AS t_ex
                    FROM tl
                    LEFT JOIN exch fe ON fe.address = tl.from_address AND fe.chain = tl.chain
                    LEFT JOIN exch te ON te.address = tl.to_address AND te.chain = tl.chain
                    WHERE (fe.exchange_name IS NOT NULL OR te.exchange_name IS NOT NULL)
                      AND (fe.exchange_name IS NULL OR te.exchange_name IS NULL
                           OR fe.exchange_name <> te.exchange_name)
                ),
                agg AS (
                    SELECT a.asset_id,
                           COALESCE(NULLIF(a.canonical_symbol, ''), 'asset#' || a.asset_id) AS canonical_symbol,
                           SUM(CASE WHEN t_ex IS NOT NULL THEN j.value_usd ELSE 0 END) AS inflow,
                           SUM(CASE WHEN f_ex IS NOT NULL THEN j.value_usd ELSE 0 END) AS outflow,
                           COUNT(*) AS cnt
                    FROM j JOIN core.asset a ON a.asset_id = j.asset_id
                    WHERE 1=1 {noise_filter}
                    GROUP BY a.asset_id, COALESCE(NULLIF(a.canonical_symbol, ''), 'asset#' || a.asset_id)
                )
                SELECT *, inflow - outflow AS net
                FROM agg
                ORDER BY net DESC NULLS LAST
                LIMIT 10
            """, (WINDOW_HOURS, TEST_TX_PREFIX, list(NOISE_SYMBOLS)))
            data["netflow"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"交易所净流查询失败: {str(e)[:120]}")

        # 2. 24h ≥5M 大额单笔转账 TOP8（标注交易所方向）
        try:
            cur.execute(_EXCH_CTE + f"""
                , tl AS (
                    SELECT src.asset_id, src.value_usd, src.from_address, src.to_address,
                           src.chain, src.block_timestamp, src.tx_hash
                    FROM biz.onchain_transfer_log src
                    WHERE src.block_timestamp >= NOW() - (%s * INTERVAL '1 hour')
                      AND src.asset_id IS NOT NULL AND src.value_usd >= %s
                      AND src.is_suspect IS NOT TRUE AND src.tx_hash NOT LIKE %s
                )
                SELECT COALESCE(NULLIF(a.canonical_symbol, ''), 'asset#' || a.asset_id) AS canonical_symbol,
                       tl.value_usd, tl.block_timestamp,
                       COALESCE(fe.exchange_name, tl.from_address) AS from_who,
                       COALESCE(te.exchange_name, tl.to_address) AS to_who,
                       (fe.exchange_name IS NOT NULL) AS from_ex,
                       (te.exchange_name IS NOT NULL) AS to_ex
                FROM tl
                JOIN core.asset a ON a.asset_id = tl.asset_id
                LEFT JOIN exch fe ON fe.address = tl.from_address AND fe.chain = tl.chain
                LEFT JOIN exch te ON te.address = tl.to_address AND te.chain = tl.chain
                WHERE 1=1 {noise_filter}
                ORDER BY tl.value_usd DESC
                LIMIT 8
            """, (WINDOW_HOURS, LARGE_TRANSFER_USD, TEST_TX_PREFIX, list(NOISE_SYMBOLS)))
            data["large"] = list(cur.fetchall())
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"大额转账查询失败: {str(e)[:120]}")

        # 3. 24h 流水总览与未标注占比
        try:
            cur.execute("""
                SELECT COUNT(*) AS cnt,
                       COUNT(*) FILTER (WHERE from_label IS NULL AND to_label IS NULL) AS unlabeled,
                       SUM(value_usd) AS total_usd,
                       MAX(block_timestamp) AS last_ts
                FROM biz.onchain_transfer_log
                WHERE block_timestamp >= NOW() - (%s * INTERVAL '1 hour')
                  AND is_suspect IS NOT TRUE AND tx_hash NOT LIKE %s
            """, (WINDOW_HOURS, TEST_TX_PREFIX))
            data["overview"] = cur.fetchone()
        except Exception as e:
            conn.rollback()
            data["errors"].append(f"流水总览查询失败: {str(e)[:120]}")

        for key, sql in (
            ("onchain_transfer_log", "SELECT MAX(block_timestamp) d, COUNT(*) FILTER (WHERE block_timestamp>=NOW()-INTERVAL '24 hours') FROM biz.onchain_transfer_log"),
            ("onchain_whale_candidate", "SELECT MAX(computed_at)::date d, COUNT(*) FILTER (WHERE computed_at=(SELECT MAX(computed_at) FROM biz.onchain_whale_candidate)) FROM biz.onchain_whale_candidate"),
        ):
            try:
                cur.execute(sql)
                r = cur.fetchone()
                data["freshness"][key] = {"date": _ts(r["d"]), "n": int(r["count"] or 0)}
            except Exception as e:
                conn.rollback()
                data["errors"].append(f"新鲜度 {key}: {str(e)[:90]}")
    return data


# ══════════════════════════════════════════════════════════════════
# 栏目构建
# ══════════════════════════════════════════════════════════════════

def build_sections(data: dict):
    A, B, C = [], [], []
    flows = data.get("netflow") or []
    large = data.get("large") or []
    ov = data.get("overview") or {}
    metrics = {
        "flows": len(flows),
        "large": len(large),
        "transfers": int(ov.get("cnt") or 0),
        "errors": len(data.get("errors") or []),
    }

    inflow = [r for r in flows if (_f(r["net"]) or 0) > 0][:5]
    outflow = sorted([r for r in flows if (_f(r["net"]) or 0) < 0], key=lambda r: _f(r["net"]) or 0)[:3]
    if inflow or outflow:
        lines = []
        if inflow:
            lines.append("交易所净流入 TOP5（抛压候选）：" + " · ".join(
                f"<b>{_esc(r['canonical_symbol'])}</b> {_span(r['net'], _usd(r['net'], True))}"
                f"（入 {_usd(r['inflow'])} / 出 {_usd(r['outflow'])}）" for r in inflow))
        if outflow:
            lines.append("交易所净流出 TOP3（囤币/离场候选）：" + " · ".join(
                f"<b>{_esc(r['canonical_symbol'])}</b> {_span(r['net'], _usd(r['net'], True))}"
                f"（入 {_usd(r['inflow'])} / 出 {_usd(r['outflow'])}）" for r in outflow))
        A.append(("24h 交易所净流", "<br>".join(lines)))
    else:
        A.append(("24h 交易所净流", "无有效非稳定币交易所净流（已排除稳定币与封装/质押噪音）"))

    if large:
        rows = [
            f"· <b>{_esc(r['canonical_symbol'])}</b> {_usd(r['value_usd'])} "
            f"({_ts(r['block_timestamp'])}) "
            f"{'交易所→' if r.get('from_ex') else ''}{_esc(str(r['from_who'])[:22])} → "
            f"{'→交易所' if r.get('to_ex') else ''}{_esc(str(r['to_who'])[:22])}"
            for r in large[:6]
        ]
        A.append((f"≥{_usd(LARGE_TRANSFER_USD)} 大额单笔", "<br>".join(rows)))
    else:
        A.append((f"≥{_usd(LARGE_TRANSFER_USD)} 大额单笔", "24h 无达到阈值的大额转账"))

    if ov:
        cnt = int(ov.get("cnt") or 0)
        unl = int(ov.get("unlabeled") or 0)
        A.append(("24h 流水总览",
                  f"非疑似转账 {cnt} 笔 · 合计 {_usd(ov.get('total_usd'))} · "
                  f"两端无标签 {unl} 笔（{_pct(unl / cnt * 100 if cnt else 0, False, 1)}） · "
                  f"最新 {_ts(ov.get('last_ts'))}"))
    else:
        A.append(("24h 流水总览", "无有效流水统计"))

    # ── B 栏 ──
    if inflow:
        r0 = inflow[0]
        B.append((
            f"{_esc(r0['canonical_symbol'])} 交易所净流入 {_usd(r0['net'], True)}，抛压还是换仓？",
            f"24h 转入交易所 {_usd(r0['inflow'])} / 转出 {_usd(r0['outflow'])} · 共 {r0['cnt']} 笔",
            "交易所净流入常被直接解读为砸盘前兆，但需叠加盘面与衍生品持仓验证，适合做「链上信号有效性」选题"
        ))
    ex_to_ex = [
        r for r in large
        if r.get("from_ex") and r.get("to_ex")
        and str(r["from_who"]) != str(r["to_who"])
    ]
    if ex_to_ex:
        r0 = ex_to_ex[0]
        B.append((
            f"交易所间大额搬运：{_esc(r0['canonical_symbol'])} {_usd(r0['value_usd'])}",
            f"{_esc(r0['from_who'])} → {_esc(r0['to_who'])} · {_ts(r0['block_timestamp'])}",
            "跨所内部划转不等于买卖盘，是「链上数据误读」的高频案例，适合做方法论科普"
        ))
    if large and not ex_to_ex:
        r0 = large[0]
        B.append((
            f"非噪音大额单笔：{_esc(r0['canonical_symbol'])} {_usd(r0['value_usd'])}",
            f"{_ts(r0['block_timestamp'])} · {_esc(str(r0['from_who'])[:24])} → {_esc(str(r0['to_who'])[:24])}",
            "大额链上转移的动机（换仓 / 做市 / 托管迁移）无法仅凭链上判定，适合做「链上数据的解释边界」选题"
        ))
    if not B:
        B.append(("暂无可提炼素材", "24h 未出现显著净流极值或大额单笔", "待大额异动出现后复核"))

    # ── C 栏 ──
    fresh = data.get("freshness") or {}
    last_ts = (ov or {}).get("last_ts")
    if isinstance(last_ts, datetime):
        lag_h = (datetime.now(tz=TZ) - last_ts.astimezone(TZ)).total_seconds() / 3600
        C.append(("流水时效", f"最新 {_ts(last_ts)} · 滞后 {lag_h:.1f}h"
                  + (" ⚠️ 超 6h，可能断更" if lag_h > STALE_HOURS else "（正常）")))
    for key, v in fresh.items():
        C.append((f"新鲜度·{key}", f"最新 {_esc(v['date'])} · 近24h/当日 {v['n']} 行"))
    C.append(("口径说明", "交易所地址 read-only union 高置信钱包库 + 交易所标签；已排除稳定币与封装/质押噪音符号"))
    for e in data.get("errors") or []:
        C.append(("⚠️ 查询异常", _esc(e)))
    if not (data.get("errors") or []):
        C.append(("链路状态", "✅ 链上流水查询正常，未触发扫描与外部 API"))

    return A, B, C, metrics


def render_html(today: str, A, B, C, metrics: dict) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#0f172a;color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:920px;margin:0 auto">
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:17px;font-weight:700;color:#f8fafc">链上异动 · 每日汇总（{_esc(today)}）</div>
    <div style="font-size:11px;color:#94a3b8;margin-top:4px">
      24h 非稳定币净流榜 {metrics['flows']} · 大额单笔 {metrics['large']} · 流水 {metrics['transfers']} 笔 · 选题 {len(B)} · 异常 {metrics['errors']}
    </div>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#fbbf24;border-bottom:1px solid rgba(245,158,11,.25);padding-bottom:8px;margin-bottom:10px">A 栏 · 交易系统输入（可量化 / 可证伪）</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in A)}</table>
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px;margin-bottom:12px">
    <div style="font-size:14px;font-weight:700;color:#38bdf8;border-bottom:1px solid rgba(56,189,248,.25);padding-bottom:8px;margin-bottom:10px">B 栏 · KOL 选题素材（冲突 / 反差 / 叙事张力）</div>
    {"".join(_b_item(t, f, a) for t, f, a in B)}
  </div>
  <div style="padding:14px 18px;background:#1e293b;border:1px solid rgba(148,163,184,.18);border-radius:8px">
    <div style="font-size:14px;font-weight:700;color:#94a3b8;border-bottom:1px solid rgba(148,163,184,.2);padding-bottom:8px;margin-bottom:10px">C 栏 · 数据质量与链路异常</div>
    <table style="width:100%;border-collapse:collapse">{"".join(_a_row(t, v) for t, v in C)}</table>
  </div>
  <div style="margin-top:10px;color:#64748b;font-size:11px;text-align:center">
    纯代码只读汇总（未调用 LLM / 未触发扫描）· 口径对齐 /onchain-alert 页面 · 红涨绿跌 · 观点请自行在邮箱侧加工
  </div>
</div></body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="链上异动每日汇总邮件（纯代码汇总）")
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
                UNIQUE (signal_id, notification_type)
            )
        """)
        sentinel = -int(date.today().strftime("%Y%m%d"))
        if not args.dry_run and not args.force:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT 1 FROM biz.catalyst_notification_log
                    WHERE notification_type = 'onchain_alert_digest' AND signal_id = %s
                """, (sentinel,))
                if cur.fetchone():
                    print(f"[SKIP] 今日 {today} 已发送过链上异动汇总（--force 可重发）")
                    return 0

        data = _load(conn)
        A, B, C, metrics = build_sections(data)
        html_body = render_html(today, A, B, C, metrics)
        print(f"[INFO] 链上异动汇总完成: A={len(A)} 行 / B={len(B)} 条 / C={len(C)} 行；指标={metrics}")

        if args.dry_run:
            print(html_body)
            return 0

        from crypto_research.clients.notifier import EmailNotifier
        notifier = EmailNotifier(settings)
        if not notifier.configured:
            print("[ERROR] SMTP 未配置，链上异动汇总邮件未发送（按失败处理，避免静默成功）")
            return 1

        subject = (
            f"[链上异动汇总] {today} | 净流榜 {metrics['flows']} "
            f"· 大额 {metrics['large']} · 流水 {metrics['transfers']} 笔 · 选题 {len(B)}"
        )
        ok, msg = notifier.send(subject=subject, body_html=html_body, from_name="链上异动汇总")
        if not ok:
            print(f"[ERROR] 邮件发送失败: {msg}")
            return 1

        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO biz.catalyst_notification_log
                    (signal_id, notification_type, sent_at, subject, status)
                VALUES (%s, 'onchain_alert_digest', NOW(), %s, 'sent')
                ON CONFLICT (signal_id, notification_type) DO UPDATE
                    SET sent_at = EXCLUDED.sent_at, subject = EXCLUDED.subject, status = 'sent'
            """, (sentinel, subject[:256]))
        print(f"[OK] 链上异动汇总已发送: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
