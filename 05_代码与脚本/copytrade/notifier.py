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


# ---------------------------------------------------------------- 中文化词表
# 邮件面向人阅读，不暴露内部代号（OPEN_LONG / p2_long_buy / high）。
_ACTION_CN = {
    "OPEN_LONG": "开多", "OPEN_SHORT": "开空",
    "ADD_LONG": "加多", "ADD_SHORT": "加空",
    "REDUCE_LONG": "减多", "REDUCE_SHORT": "减空",
    "CLOSE_LONG": "平多", "CLOSE_SHORT": "平空",
    "HOLD": "挂起",
}
_CONF_CN = {"high": "高", "medium": "中", "low": "低"}
_ACCT_CN = {"sub1": "账户1", "sub2": "账户2", "default": "账户"}

# 判据码 → 人话。未命中的走通用兜底（去下划线 + 保留原码便于排查）。
_RULE_CN = {
    "p2_long_buy": "方向一致的开多成交",
    "p2_short_sell": "方向一致的开空成交",
    "p3_flat_open_long": "空仓开多",
    "p3_flat_open_short": "空仓开空",
    "p1_same_dir_add": "同向加仓",
    "p2_missing_mirror_reduce": "历史成交不全，挂起待对账",
}


def _action_cn(action: str) -> str:
    return _ACTION_CN.get(str(action or "").upper(), str(action or "—"))


def _conf_cn(conf: Any) -> str:
    c = str(getattr(conf, "value", conf) or "").lower()
    return _CONF_CN.get(c, c or "—")


def _rule_cn(rule: str) -> str:
    r = str(rule or "")
    if r in _RULE_CN:
        return _RULE_CN[r]
    return r.replace("_", " ") if r else "—"


def _acct_cn(acct: str) -> str:
    a = str(acct or "")
    return _ACCT_CN.get(a, a)


def _mode_cn(mode: str) -> str:
    """paper 是内部术语，收件人看不懂；直接说清楚是否真金白银。"""
    return "模拟盘（不真实下单）" if str(mode).lower() == "paper" else "实盘"


_EXEC_STATUS_CN = {
    "paper_filled": "模拟成交",
    "live_submitted": "实盘已提交",
    "live_filled": "实盘已成交",
    "rejected": "已拒绝",
    "skipped": "已跳过",
}


def _exec_status_cn(status: str) -> str:
    s = str(status or "")
    return _EXEC_STATUS_CN.get(s, s.replace("_", " ") if s else "")


def build_open_signal_html(sig: Any, outcomes: list[AccountOutcome],
                           mode: str, note: str = "",
                           leader_name: str = "") -> str:
    """构建开仓信号提醒 HTML（所有外部字段转义，防注入/破版）。"""
    e = html.escape
    side = "开多" if getattr(sig, "direction", 0) > 0 else "开空"
    color = "#dc2626" if side == "开多" else "#16a34a"  # A股惯例：多红空绿
    price = float(getattr(sig, "price", 0) or 0)
    qty = float(getattr(sig, "qty", 0) or 0)
    action = _action_cn(str(getattr(sig, "action", "")))
    symbol = e(str(getattr(sig, "symbol", "")))
    conf = _conf_cn(getattr(sig, "confidence", ""))
    rule = _rule_cn(str(getattr(sig, "rule", "")))
    reason = str(getattr(sig, "reason", ""))
    pnl = getattr(sig, "realized_pnl", None)
    pnl_text = (f"{float(pnl):+.6f} USDT" if pnl is not None else "—\uff08开仓单无盈亏\uff09")
    # 张数 → 基础币换算（对齐币安页面口径）
    mult = _contract_multiplier(str(getattr(sig, "symbol", "")))
    coins = qty * mult
    qty_text = (f"{qty:.0f} 张 ≈ {coins:,.0f} {re.sub('USDT$', '', str(getattr(sig, 'symbol', '')))}"
                if mult > 1 else f"{qty:.6f} 张")
    # 时间：固定北京时间（UTC+8），与币安 App 页面一致
    from datetime import datetime, timedelta, timezone
    ts = getattr(sig, "order_time", 0)
    try:
        utc_dt = datetime.fromtimestamp(float(ts) / 1000, tz=timezone.utc)
        bj = utc_dt.astimezone(timezone(timedelta(hours=8)))
        when = bj.strftime("%Y-%m-%d %H:%M:%S") + " 北京时间"
    except (ValueError, TypeError, OSError):
        when = str(ts)

    rows = []
    for o in outcomes:
        verdict = ("✅ 已执行" if o.executed else
                   "✓ 已批准" if o.approved else "✗ 已拒绝")
        vcolor = "#16a34a" if o.approved else "#dc2626"
        detail = str(o.exec_reason or o.reason or _exec_status_cn(o.exec_status) or "—")
        rows.append(
            "<tr>"
            f"<td style='padding:6px;border:1px solid #eee'>{e(_acct_cn(o.account))}</td>"
            f"<td style='padding:6px;border:1px solid #eee;color:{vcolor}'>{verdict}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{o.qty:.6f}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{o.notional:.2f}</td>"
            f"<td style='padding:6px;border:1px solid #eee'>{e(detail[:200])}</td>"
            "</tr>"
        )
    if not rows:
        rows.append(
            "<tr><td colspan='5' style='padding:6px;border:1px solid #eee'>"
            "信号挂起，未进入账户决策</td></tr>"
        )

    leader_line = (f"<p style='margin:4px 0 10px'><b>跟单对象：{e(leader_name)}</b>"
                   f"<span style='color:#666'>　模式：{e(_mode_cn(mode))}</span></p>"
                   if leader_name else
                   f"<p style='margin:4px 0 10px'><span style='color:#666'>模式：{e(_mode_cn(mode))}</span></p>")

    return f"""
    <div style="font-family:sans-serif;max-width:680px;margin:auto">
      <h2 style="color:{color}">📢 跟单开仓提醒 · {side}</h2>
      {leader_line}
      <p><b style="font-size:16px">{symbol}</b> <b style="color:{color}">{e(action)}</b></p>
      <table style="border-collapse:collapse;width:100%;font-size:14px">
        <tr><td style="padding:6px;border:1px solid #eee">对方成交价</td>
            <td style="padding:6px;border:1px solid #eee">{price:.8g}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">对方成交量</td>
            <td style="padding:6px;border:1px solid #eee">{e(qty_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">该笔已实现盈亏</td>
            <td style="padding:6px;border:1px solid #eee">{e(pnl_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">信号强度</td>
            <td style="padding:6px;border:1px solid #eee">{e(conf)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">成交时间</td>
            <td style="padding:6px;border:1px solid #eee">{e(when)}</td></tr>
      </table>
      <p style="color:#666;font-size:12px;margin:6px 0">判定依据：{e(rule)}</p>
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
      <p style="color:#888;font-size:12px">本邮件仅提醒，不影响交易执行；同一笔成交只通知一次。</p>
    </div>
    """


def build_action_digest_html(symbol: str, events: list[OpenSignalEvent],
                             mode: str, window_start: float, window_sec: int,
                             note: str = "", leader_name: str = "") -> str:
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
        action_raw = str(getattr(sig, "action", ""))
        action = _action_cn(action_raw)
        is_open = action_raw.startswith("OPEN_")
        color = "#dc2626" if getattr(sig, "direction", 0) > 0 else "#16a34a"
        price = float(getattr(sig, "price", 0) or 0)
        qty = float(getattr(sig, "qty", 0) or 0)
        conf = _conf_cn(getattr(sig, "confidence", ""))
        rule = _rule_cn(str(getattr(sig, "rule", "")))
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
        # 各账户结果压成一行：账户1 ✓已执行 0.13 / 账户2 ✗拒绝
        outs = []
        for o in ev.outcomes:
            verdict = ("✓已执行" if o.executed else ("✓已批准" if o.approved else "✗已拒绝"))
            detail = str(o.exec_reason or o.reason or _exec_status_cn(o.exec_status) or "")
            outs.append(f"{e(_acct_cn(o.account))} {verdict} {o.qty:.6g}"
                        + (f"（{e(detail[:60])}）" if detail else ""))
        out_text = " / ".join(outs) if outs else "挂起，未进账户决策"
        rows.append(
            "<tr>"
            f"<td style='padding:5px;border:1px solid #eee;white-space:nowrap'>{e(when)}</td>"
            f"<td style='padding:5px;border:1px solid #eee;color:{color};font-weight:bold'>"
            f"{'📢 ' if is_open else ''}{e(action)}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{price:.8g}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{e(qty_text)}</td>"
            f"<td style='padding:5px;border:1px solid #eee'>{e(conf)}</td>"
            f"<td style='padding:5px;border:1px solid #eee;font-size:12px'>{out_text}</td>"
            "</tr>"
            + (f"<tr><td colspan='6' style='padding:2px 6px;border:1px solid #eee;"
               f"color:#888;font-size:11px'>{e(rule)}{f' · {e(reason[:120])}' if reason else ''}</td></tr>")
        )

    leader_line = (f"<p style='margin:0 0 8px'><b>跟单对象：{e(leader_name)}</b>"
                   f"<span style='color:#666'>　模式：{e(_mode_cn(mode))}</span></p>"
                   if leader_name else
                   f"<p style='margin:0 0 8px'><span style='color:#666'>模式：{e(_mode_cn(mode))}</span></p>")

    return f"""
    <div style="font-family:sans-serif;max-width:760px;margin:auto">
      <h2 style="color:#1d4ed8">📋 跟单操作汇总 · {e_symbol}</h2>
      {leader_line}
      <p style="margin:0 0 10px">{n} 笔操作 · {e(window_text)}</p>
      <table style="border-collapse:collapse;width:100%;font-size:13px">
        <tr style="background:#f5f5f5">
          <th style="padding:5px;border:1px solid #eee">时间</th>
          <th style="padding:5px;border:1px solid #eee">动作</th>
          <th style="padding:5px;border:1px solid #eee">成交价</th>
          <th style="padding:5px;border:1px solid #eee">数量</th>
          <th style="padding:5px;border:1px solid #eee">信号强度</th>
          <th style="padding:5px;border:1px solid #eee">各账户处理</th>
        </tr>
        {''.join(rows)}
      </table>
      <p style="color:#888;font-size:12px;margin-top:10px">
        本邮件仅提醒，不影响交易执行；同一品种同一时段只发一封。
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
            leader = getattr(self.cfg, "leader_name", "") or ""
            subject = (f"[跟单·{leader}] 开仓提醒 {getattr(sig, 'symbol', '')} "
                       f"{_action_cn(getattr(sig, 'action', ''))}（{side}）"
                       if leader else
                       f"[跟单] 开仓提醒 {getattr(sig, 'symbol', '')} "
                       f"{_action_cn(getattr(sig, 'action', ''))}（{side}）")
            body = build_open_signal_html(sig, event.outcomes, self.cfg.mode, note,
                                          leader_name=leader)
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
            leader = getattr(self.cfg, "leader_name", "") or ""
            subject = (f"[跟单·{leader}] 操作汇总 {symbol} · {len(events)} 笔"
                       if leader else
                       f"[跟单] 操作汇总 {symbol} · {len(events)} 笔")
            body = build_action_digest_html(symbol, events, self.cfg.mode,
                                            window_start, window_sec,
                                            leader_name=leader)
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
