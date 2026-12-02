"""跟单操作邮件通知.

两种模式：
  - 旧模式（CT_EMAIL_NOTIFY_ALL=0，默认）：只通知 OPEN_ 新信号，逐笔即时发。
  - 全动作模式（CT_EMAIL_NOTIFY_ALL=1）：OPEN/ADD/REDUCE/CLOSE/HOLD 全纳入，
    按「品种 + N 分钟窗口」聚合成一封，逐笔列明细。避免平仓潮刷屏
    （实测 PEPE 高峰 225 笔/小时，逐笔发会打爆邮箱并触发 SMTP 限流）。

设计要点：
  - 复用系统 EmailNotifier（scripts/src/crypto_research/clients/notifier.py），
    SMTP_* 从系统环境变量读；本模块不硬编码任何凭证、不另造发信轮子。
  - CT_EMAIL_NOTIFY_OPEN=1 才启用（默认关闭），避免 paper 回放把邮箱打爆。
  - 幂等：单笔 "open:"+dedup_key；汇总 "digest:"+symbol+":"+窗口起点 Unix 秒。
    store.notify_log 唯一键，进程重启 / 重复轮次不会重发。
  - 失败隔离：任何异常只记日志，绝不冒泡打断交易主链（下单先于通知）。
"""
from __future__ import annotations

import html
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from config import Config

# 复用系统已有发信通道（与解锁提醒/运维告警同一套 SMTP 配置）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "src"))
from crypto_research.clients.notifier import EmailNotifier  # noqa: E402
from crypto_research.config import Settings, load_local_env_file  # noqa: E402


def _smtp_settings() -> Settings:
    """只构造邮件所需字段。

    不能用 get_settings()：它强制要求 CMC_API_KEY / DATABASE_URL，
    跟单环境未必配这两项，会因无关依赖让通知整体失效。
    load_local_env_file() 用 setdefault，不会覆盖已有环境变量。
    """
    load_local_env_file()
    return Settings(
        cmc_api_key="",  # EmailNotifier 不读它
        smtp_host=os.getenv("SMTP_HOST", "").strip() or None,
        smtp_port=int(os.getenv("SMTP_PORT", "465") or 465),
        smtp_user=os.getenv("SMTP_USER", "").strip() or None,
        smtp_pass=os.getenv("SMTP_PASS", "").strip() or None,
        smtp_to=os.getenv("SMTP_TO", "").strip() or None,
        smtp_from=os.getenv("SMTP_FROM", "").strip() or None,
        admin_email=os.getenv("ADMIN_EMAIL", "").strip() or None,
    )


@dataclass
class AccountOutcome:
    """单个账户对同一开仓信号的处理结果（邮件里逐账户展示）。"""

    account: str
    approved: bool = False
    reason: str = ""
    qty: float = 0.0
    notional: float = 0.0
    executed: bool = False
    exec_status: str = ""
    exec_reason: str = ""


@dataclass
class OpenSignalEvent:
    """一条开仓新信号 + 各账户结果。"""

    signal: Any                       # FollowSignal（duck typing，避免循环 import）
    outcomes: list[AccountOutcome] = field(default_factory=list)


def _contract_multiplier(symbol: str) -> int:
    """币安 U 本位币种前缀乘数：1000PEPEUSDT → 1000，BTCUSDT → 1。

    用于把「张数」换算成页面显示的基础币数量（截图 106609 张 = 106,609,100 PEPE）。
    只认已知前缀，其余按 1 处理，避免误标。
    """
    m = re.match(r"^(\d{2,4})[A-Z]+USDT$", symbol.upper())
    return int(m.group(1)) if m else 1


def build_open_signal_html(sig: Any, outcomes: list[AccountOutcome],
                           mode: str, note: str = "") -> str:
    """构建开仓信号提醒 HTML（所有外部字段转义，防注入/破版）。"""
    e = html.escape
    side = "开多" if getattr(sig, "direction", 0) > 0 else "开空"
    color = "#dc2626" if side == "开多" else "#16a34a"  # A股惯例：多红空绿
    price = float(getattr(sig, "price", 0) or 0)
    qty = float(getattr(sig, "qty", 0) or 0)
    action = e(str(getattr(sig, "action", "")))
    symbol = e(str(getattr(sig, "symbol", "")))
    conf = e(str(getattr(getattr(sig, "confidence", None), "value",
                         getattr(sig, "confidence", ""))))
    rule = e(str(getattr(sig, "rule", "")))
    reason = e(str(getattr(sig, "reason", "")))
    pnl = getattr(sig, "realized_pnl", None)
    pnl_text = (f"{float(pnl):+.6f} USDT" if pnl is not None else "0（开仓单）")
    # 张数 → 基础币换算（对齐币安页面口径）
    mult = _contract_multiplier(str(getattr(sig, "symbol", "")))
    coins = qty * mult
    qty_text = (f"{qty:.0f} 张 ≈ {coins:,.0f} {re.sub('USDT$', '', str(getattr(sig, 'symbol', '')))}"
                if mult > 1 else f"{qty:.6f} 张")
    # 时间：固定北京时间（UTC+8），与币安 App 页面一致；同时给 UTC 备查
    from datetime import datetime, timedelta, timezone
    ts = getattr(sig, "order_time", 0)
    try:
        utc_dt = datetime.fromtimestamp(float(ts) / 1000, tz=timezone.utc)
        bj = utc_dt.astimezone(timezone(timedelta(hours=8)))
        when = bj.strftime("%Y-%m-%d %H:%M:%S") + " 北京时间 (UTC+8)"
        when_utc = utc_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, TypeError, OSError):
        when, when_utc = str(ts), ""

    rows = []
    for o in outcomes:
        verdict = ("✅ 已执行" if o.executed else
                   "✓ 批准" if o.approved else "✗ 拒绝")
        vcolor = "#16a34a" if o.approved else "#dc2626"
        detail = o.exec_reason or o.reason or o.exec_status or "—"
        rows.append(
            "<tr>"
            f"<td style='padding:6px;border:1px solid #eee'>{e(o.account)}</td>"
            f"<td style='padding:6px;border:1px solid #eee;color:{vcolor}'>{verdict}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{o.qty:.6f}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{o.notional:.2f}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{e(detail[:200])}</td>"
            "</tr>"
        )
    if not rows:
        rows.append(
            "<tr><td colspan='5' style='padding:6px;border:1px solid #eee'>"
            "信号挂起（HOLD），未进入账户决策</td></tr>"
        )

    return f"""
    <div style="font-family:sans-serif;max-width:680px;margin:auto">
      <h2 style="color:{color}">📢 跟单开仓新信号 · {side}</h2>
      <p><b style="font-size:16px">{symbol}</b> <b style="color:{color}">{action}</b>
         <span style="color:#666">（{mode} 模式）</span></p>
      <table style="border-collapse:collapse;width:100%;font-size:14px">
        <tr><td style="padding:6px;border:1px solid #eee">交易员成交价</td>
            <td style="padding:6px;border:1px solid #eee">{price:.8g}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">交易员成交量</td>
            <td style="padding:6px;border:1px solid #eee">{e(qty_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">已实现盈亏</td>
            <td style="padding:6px;border:1px solid #eee">{e(pnl_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">置信度 / 判据</td>
            <td style="padding:6px;border:1px solid #eee">{conf} / {rule}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">成交时间</td>
            <td style="padding:6px;border:1px solid #eee">{e(when)}</td></tr>
      </table>
      <p style="color:#666;font-size:12px;margin:6px 0">
        判据说明：{reason or '—'}{f' · {e(when_utc)}' if when_utc else ''}</p>
      <h3 style="margin-top:18px">各账户处理</h3>
      <table style="border-collapse:collapse;width:100%;font-size:13px">
        <tr style="background:#f5f5f5">
          <th style="padding:6px;border:1px solid #eee">账户</th>
          <th style="padding:6px;border:1px solid #eee">结果</th>
          <th style="padding:6px;border:1px solid #eee">数量</th>
          <th style="padding:6px;border:1px solid #eee">名义(USDT)</th>
          <th style="padding:6px;border:1px solid #eee">说明</th>
        </tr>
        {''.join(rows)}
      </table>
      {f'<p style="color:#b45309">{e(note)}</p>' if note else ''}
      <p style="color:#888;font-size:12px">本邮件仅通知，不影响交易执行；重复信号已按 dedup_key 去重。</p>
    </div>
    """


def build_action_digest_html(symbol: str, events: list[OpenSignalEvent],
                             mode: str, window_start: float, window_sec: int,
                             note: str = "") -> str:
    """构建「同品种 N 分钟汇总」HTML：逐笔列动作/价格/数量/判据/各账户结果。

    所有外部字段转义。窗口起点用 UTC epoch 秒，展示时转北京时间；
    逐笔成交时间沿用单笔口径（北京时间 + UTC 备查）。
    """
    from datetime import datetime, timedelta, timezone
    e = html.escape
    e_symbol = e(str(symbol))
    n = len(events)
    try:
        w_start = datetime.fromtimestamp(window_start, tz=timezone.utc)
        w_end = w_start + timedelta(seconds=window_sec)
        bj = timezone(timedelta(hours=8))
        window_text = (f"{w_start.astimezone(bj).strftime('%H:%M')}–"
                       f"{w_end.astimezone(bj).strftime('%H:%M')} 北京时间")
    except (ValueError, TypeError, OSError, OverflowError):
        window_text = f"近 {window_sec} 秒"

    rows: list[str] = []
    for ev in events:
        sig = ev.signal
        action = str(getattr(sig, "action", ""))
        is_open = action.startswith("OPEN_")
        color = "#dc2626" if getattr(sig, "direction", 0) > 0 else "#16a34a"
        price = float(getattr(sig, "price", 0) or 0)
        qty = float(getattr(sig, "qty", 0) or 0)
        conf = str(getattr(getattr(sig, "confidence", None), "value",
                           getattr(sig, "confidence", "")))
        rule = str(getattr(sig, "rule", ""))
        reason = str(getattr(sig, "reason", ""))
        ts = getattr(sig, "order_time", 0)
        try:
            utc_dt = datetime.fromtimestamp(float(ts) / 1000, tz=timezone.utc)
            when = utc_dt.astimezone(timezone(timedelta(hours=8))).strftime("%H:%M:%S")
        except (ValueError, TypeError, OSError):
            when = str(ts)
        mult = _contract_multiplier(str(symbol))
        coins = qty * mult
        qty_text = (f"{qty:.0f} 张≈{coins:,.0f}" if mult > 1 else f"{qty:.6f}")
        # 各账户结果压成一行：sub1 ✓执行 0.13 / sub2 ✗拒绝
        outs = []
        for o in ev.outcomes:
            verdict = ("✓执行" if o.executed else ("✓批准" if o.approved else "✗拒绝"))
            detail = o.exec_reason or o.reason or o.exec_status or ""
            outs.append(f"{e(str(o.account))} {verdict} {o.qty:.6g}"
                        + (f"（{e(detail[:60])}）" if detail else ""))
        out_text = " / ".join(outs) if outs else "挂起（HOLD，未进账户决策）"
        rows.append(
            "<tr>"
            f"<td style='padding:5px;border:1px solid #eee;white-space:nowrap'>{e(when)}</td>"
            f"<td style='padding:5px;border:1px solid #eee;color:{color};font-weight:bold'>"
            f"{'📢 ' if is_open else ''}{e(action)}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{price:.8g}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{e(qty_text)}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{e(conf)} / {e(rule)}</td>"
            f"<td style='padding:5px;border:1px solid #eee;font-size:12px'>{out_text}</td>"
            "</tr>"
            + (f"<tr><td colspan='6' style='padding:2px 6px;border:1px solid #eee;"
               f"color:#888;font-size:11px'>{e(reason[:160])}</td></tr>" if reason else "")
        )

    return f"""
    <div style="font-family:sans-serif;max-width:760px;margin:auto">
      <h2 style="color:#1d4ed8">📋 跟单操作汇总 · {e_symbol}</h2>
      <p>{n} 笔操作 · {e(window_text)} · <b>{e(mode)} 模式</b></p>
      <table style="border-collapse:collapse;width:100%;font-size:13px">
        <tr style="background:#f5f5f5">
          <th style="padding:5px;border:1px solid #eee">时间</th>
          <th style="padding:5px;border:1px solid #eee">动作</th>
          <th style="padding:5px;border:1px solid #eee">成交价</th>
          <th style="padding:5px;border:1px solid #eee">数量</th>
          <th style="padding:5px;border:1px solid #eee">置信度/判据</th>
          <th style="padding:5px;border:1px solid #eee">各账户处理</th>
        </tr>
        {''.join(rows)}
      </table>
      <p style="color:#888;font-size:12px;margin-top:10px">
        动作口径：OPEN=首仓 / ADD=加仓 / REDUCE=减仓 / CLOSE=平仓 / HOLD=挂起。
        本邮件仅通知，不影响交易执行；同一品种同一窗口只发一封，重复信号按 dedup_key 去重。
        {e(note) if note else ''}</p>
    </div>
    """


class OpenSignalNotifier:
    """开仓信号通知器：开关 → 去重 → 发信 → 记状态，全程异常隔离。"""

    def __init__(self, cfg: Config, store: Any, log: Callable[[str], None]):
        self.cfg = cfg
        self.store = store
        self.log = log

    def send(self, event: OpenSignalEvent, note: str = "") -> bool:
        """返回是否真正发出了邮件。任何异常都吞掉，绝不打断交易。"""
        if not self.cfg.email_notify_open:
            return False
        sig = event.signal
        key = "open:" + str(getattr(sig, "dedup_key", ""))
        if self.store.has_notified(key):
            return False
        try:
            settings = _smtp_settings()
            notifier = EmailNotifier(settings)
            if not notifier.configured:
                self.log("⚠ [邮件通知] SMTP 未配置，跳过（不影响交易）")
                self.store.mark_notified(key, "open_signal", "skipped", "SMTP 未配置")
                return False
            to = self.cfg.email_notify_to or settings.admin_email or settings.smtp_to
            side = "开多" if getattr(sig, "direction", 0) > 0 else "开空"
            subject = (f"[跟单] 开仓新信号 {getattr(sig, 'symbol', '')} "
                       f"{getattr(sig, 'action', '')}（{side} / {self.cfg.mode}）")
            body = build_open_signal_html(sig, event.outcomes, self.cfg.mode, note)
            ok, info = notifier.send(subject, body, from_name="跟单开仓提醒", to=to)
            self.store.mark_notified(key, "open_signal",
                                     "sent" if ok else "failed", info)
            self.log(f"{'✓' if ok else '✗'} [邮件通知] {signal_tag(sig)}: {info}")
            return ok
        except Exception as ex:  # noqa: BLE001 — 通知绝不能影响交易
            self.log(f"✗ [邮件通知] 异常 {type(ex).__name__}: {str(ex)[:160]}")
            try:
                self.store.mark_notified(key, "open_signal", "failed",
                                         f"{type(ex).__name__}: {str(ex)[:200]}")
            except Exception:  # noqa: BLE001
                pass
            return False

    def send_digest(self, symbol: str, events: list[OpenSignalEvent],
                    window_start: float, window_sec: int) -> bool:
        """全动作汇总邮件：同品种同窗口一封。异常隔离，绝不打断交易。"""
        if not self.cfg.email_notify_open:
            return False
        if not events:
            return False
        key = f"digest:{symbol}:{int(window_start)}"
        if self.store.has_notified(key):
            return False
        try:
            settings = _smtp_settings()
            notifier = EmailNotifier(settings)
            if not notifier.configured:
                self.log("⚠ [操作汇总] SMTP 未配置，跳过（不影响交易）")
                self.store.mark_notified(key, "action_digest", "skipped", "SMTP 未配置")
                return False
            to = self.cfg.email_notify_to or settings.admin_email or settings.smtp_to
            subject = (f"[跟单] 操作汇总 {symbol} · {len(events)} 笔"
                       f"（{self.cfg.mode}）")
            body = build_action_digest_html(symbol, events, self.cfg.mode,
                                            window_start, window_sec)
            ok, info = notifier.send(subject, body, from_name="跟单操作汇总", to=to)
            self.store.mark_notified(key, "action_digest",
                                     "sent" if ok else "failed", info)
            self.log(f"{'✓' if ok else '✗'} [操作汇总] {symbol} {len(events)} 笔: {info}")
            return ok
        except Exception as ex:  # noqa: BLE001 — 通知绝不能影响交易
            self.log(f"✗ [操作汇总] 异常 {type(ex).__name__}: {str(ex)[:160]}")
            try:
                self.store.mark_notified(key, "action_digest", "failed",
                                         f"{type(ex).__name__}: {str(ex)[:200]}")
            except Exception:  # noqa: BLE001
                pass
            return False


def signal_tag(sig: Any) -> str:
    return f"{getattr(sig, 'symbol', '?')} {getattr(sig, 'action', '?')}"
