"""开仓新信号邮件通知.

触发：L2 状态机产出 **OPEN_LONG / OPEN_SHORT** 的新信号（sig.action.startswith("OPEN_")）。
不通知平/减仓——那是退出动作，本工单只要"开仓新信号"提醒。

设计要点：
  - 复用系统 EmailNotifier（scripts/src/crypto_research/clients/notifier.py），
    SMTP_* 从系统环境变量读；本模块不硬编码任何凭证、不另造发信轮子。
  - CT_EMAIL_NOTIFY_OPEN=1 才启用（默认关闭），避免 paper 回放把邮箱打爆。
  - 幂等：notify_key = "open:" + dedup_key，store.notify_log 唯一键；
    进程重启 / 重复轮次不会重发同一信号。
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


def signal_tag(sig: Any) -> str:
    return f"{getattr(sig, 'symbol', '?')} {getattr(sig, 'action', '?')}"
