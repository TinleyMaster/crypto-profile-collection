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
from datetime import datetime, timedelta, timezone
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


# ---------------------------------------------------------------------------
# 【2026-12-03 可读性改造】技术字段 → 人话
# 用户原话「完全看不懂」：裸的 ADD_SHORT / p2_short_sell / high / SHORT+SELL /
# sub1 / dedup_key 全是内部标识符；870.32 与 0.131122 不写单位；邮件头窗口
# 14:30–14:35 与表格成交时间 01:27 差 13 小时却无解释。以下映射只用于展示，
# 不改任何信号/决策逻辑，原始代码值全部沉到小字区供排查。
# ---------------------------------------------------------------------------
_ACTION_ZH = {
    "OPEN_LONG": "开仓做多", "OPEN_SHORT": "开仓做空",
    "ADD_LONG": "加仓做多", "ADD_SHORT": "加仓做空",
    "REDUCE_LONG": "减仓做多", "REDUCE_SHORT": "减仓做空",
    "CLOSE_LONG": "平仓做多", "CLOSE_SHORT": "平仓做空",
    "HOLD": "挂起（等对账）",
}
_CONF_ZH = {"high": "高", "medium": "中", "low": "低"}
_RULE_ZH = {
    "p1_reduce_short": "成交单显式标记减空",
    "p1_reduce_long": "成交单显式标记减多",
    "p1_reduce_buy": "成交单显式标记减多（买入平多）",
    "p1_reduce_sell": "成交单显式标记减空（卖出平空）",
    "p2_long_buy": "多头持仓上买入 = 加仓做多",
    "p2_long_sell": "多头持仓上卖出 = 减仓做多",
    "p2_short_sell": "空头持仓上卖出 = 加仓做空",
    "p2_short_buy": "空头持仓上买入 = 减仓做空",
    "p3_long_add": "镜像净持仓推断：加仓做多",
    "p3_long_reduce": "镜像净持仓推断：减仓做多",
    "p3_short_add": "镜像净持仓推断：加仓做空",
    "p3_short_reduce": "镜像净持仓推断：减仓做空",
    "p3_flat_open_long": "镜像空仓 + 买入 = 开仓做多",
    "p3_flat_open_short": "镜像空仓 + 卖出 = 开仓做空",
    "p2_missing_mirror_reduce": "反向成交但镜像无仓，挂起等对账",
}


def _action_zh(action: Any) -> str:
    return _ACTION_ZH.get(str(action), str(action))


def _conf_zh(conf: Any) -> str:
    return _CONF_ZH.get(str(conf).lower(), str(conf))


def _rule_zh(rule: Any) -> str:
    return _RULE_ZH.get(str(rule), str(rule))


def _fmt_qty(qty: float) -> str:
    """数量自适应精度：小数量不能被四舍五入成 0。

    旧实现统一用 .2f，我方跟随量 0.0022 张会显示成「0.00 张」，
    看起来像没下单，比不显示更误导。
    """
    q = float(qty or 0)
    a = abs(q)
    if a >= 1000:
        return f"{q:,.2f}"
    if a >= 1:
        return f"{q:,.4f}".rstrip("0").rstrip(".")
    if a >= 0.001:
        return f"{q:.6f}".rstrip("0").rstrip(".")
    if a > 0:
        return f"{q:.8f}".rstrip("0").rstrip(".")
    return "0"


def _qty_with_unit(qty: float, symbol: str) -> str:
    """张数 + 基础币换算；数量单位必须写清，否则 870.32 与 0.13 无法对照。"""
    mult = _contract_multiplier(symbol)
    base = re.sub(r"USDT$", "", symbol.upper())
    if mult > 1:
        return f"{_fmt_qty(qty)} 张 ≈ {qty * mult:,.0f} {base}"
    return f"{_fmt_qty(qty)} 张"


def _mode_banner(mode: str) -> str:
    """把 paper/live 摆到最显眼位置——「到底下没下真单」是用户第一关心项。"""
    if str(mode).strip().lower() == "paper":
        return ("<div style='background:#eff6ff;border-left:4px solid #3b82f6;"
                "padding:10px 14px;margin:10px 0 16px;font-size:14px'>"
                "🔵 <b>模拟盘</b>：以下均为模拟记录，<b>没有下真实单</b>。</div>")
    return ("<div style='background:#fef2f2;border-left:4px solid #dc2626;"
            "padding:10px 14px;margin:10px 0 16px;font-size:14px'>"
            "🔴 <b>实盘</b>：以下操作会真实下单，请核对。</div>")


_ACCT_CN = {"sub1": "账户1", "sub2": "账户2", "default": "账户"}


def _acct_cn(acct: Any) -> str:
    """子账户名说人话：sub1/sub2 这类内部标识符不对外展示。"""
    a = str(acct or "").strip()
    return _ACCT_CN.get(a, a)


_EXEC_STATUS_CN = {
    "paper_filled": "模拟成交",
    "live_submitted": "实盘已提交",
    "live_filled": "实盘已成交",
    "rejected": "已拒绝",
    "skipped": "已跳过",
}


def _exec_status_cn(status: Any) -> str:
    """执行状态码说人话：paper_filled 这类字眼收件人看不懂。"""
    s = str(status or "").strip()
    if not s:
        return ""
    return _EXEC_STATUS_CN.get(s, s.replace("_", " "))


def _leader_line(leader_name: str) -> str:
    """跟单对象：收件人必须一眼看出跟的是谁，否则看不懂这封邮件在说什么。"""
    name = str(leader_name or "").strip()
    if not name:
        return ""
    return ("<p style='margin:0 0 6px;font-size:15px'>跟单对象："
            f"<b style='color:#1d4ed8'>{html.escape(name)}</b></p>")


def _lag_seconds(order_time_ms: Any, window_end: float) -> float | None:
    """成交时间 → 邮件发出时刻的滞后秒数；时间戳异常返回 None。"""
    try:
        return window_end - float(order_time_ms) / 1000.0
    except (TypeError, ValueError, OverflowError):
        return None


def _lag_hint(order_time_ms: Any, window_end: float) -> str:
    """历史补录 / 时间戳异常提示——不解释 13 小时差，邮件永远看不懂。"""
    lag = _lag_seconds(order_time_ms, window_end)
    if lag is None:
        return ""
    if lag < -300:
        return "⚠ 成交时间晚于邮件窗口，时间戳可能异常"
    if lag >= 3600:
        hours = lag / 3600.0
        return f"⚠ 历史成交补录：滞后约 {hours:.1f} 小时，非实时信号"
    if lag >= 900:
        return f"⏱ 延迟送达：滞后约 {lag / 60.0:.0f} 分钟"
    return ""


def _reconstruct_rounds(orders: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """把单品种原始成交还原成「一轮完整持仓」列表（只读展示，不改决策）。

    合约对冲模式下 LONG / SHORT 是独立仓位：买入+多 = 开多，卖出+多 = 平多，
    卖出+空 = 开空，买入+空 = 平空。一轮从净仓 0 → 开仓积累 → 净仓回到 0。
    净仓未归零的（还在持仓）保留为未平仓轮次。
    """
    rounds: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for o in orders or []:
        ps = str(o.get("position_side") or "").upper()
        side = str(o.get("side") or "").upper()
        if ps not in ("LONG", "SHORT"):
            continue
        is_open = (side == "BUY") == (ps == "LONG")
        if cur is None or cur["position_side"] != ps:
            if cur is not None and cur["opens"]:
                rounds.append(cur)
            cur = {"position_side": ps, "opens": [], "closes": [],
                   "net": 0.0, "pnl": 0.0,
                   "start": o.get("order_time", 0), "end": o.get("order_time", 0)}
        cur["end"] = o.get("order_time", cur["end"])
        if is_open:
            cur["opens"].append(o)
            cur["net"] += float(o.get("qty") or 0)
        else:
            cur["closes"].append(o)
            cur["net"] -= float(o.get("qty") or 0)
            cur["pnl"] += float(o.get("pnl") or 0)
        if abs(cur["net"]) < 1e-8 and cur["opens"]:
            rounds.append(cur)
            cur = None
    if cur is not None and cur["opens"]:
        rounds.append(cur)
    return rounds


def _wavg(items: list[dict[str, Any]]) -> tuple[float, float]:
    """加权均价 + 总量；空列表返回 (0, 0)。"""
    q = sum(float(i.get("qty") or 0) for i in items)
    if q <= 0:
        return 0.0, 0.0
    v = sum(float(i.get("qty") or 0) * float(i.get("price") or 0) for i in items)
    return v / q, q


def _holds_text(ms: float) -> str:
    """持仓时长：40 分钟 / 2.3 小时 / 3.1 天。"""
    try:
        mins = float(ms) / 60000.0
    except (TypeError, ValueError):
        return ""
    if mins < 1:
        return "1 分钟内"
    if mins < 90:
        return f"{mins:.0f} 分钟"
    hours = mins / 60.0
    if hours < 36:
        return f"{hours:.1f} 小时"
    return f"{hours / 24.0:.1f} 天"


def _mark_price_for_symbol(portfolios: list[Any] | None, symbol: str) -> float | None:
    """从「当前持仓」里取该品种现价，供仓位历史估算未平仓浮盈亏。

    取不到就返回 None——渲染层会显示「—（未结算）」，绝不用已平部分的实现
    盈亏冒充当前浮盈亏（2026-12-08 实拍 bug）。
    """
    for pf in portfolios or []:
        for pos in getattr(pf, "positions", []) or []:
            if str(getattr(pos, "symbol", "")) != symbol:
                continue
            try:
                v = float(getattr(pos, "mark_price", None))
            except (TypeError, ValueError):
                return None
            return v if v > 0 else None
    return None


def _rounds_html(orders: list[dict[str, Any]] | None, symbol: str,
                 cur_order_time: Any = None, max_rounds: int = 3,
                 mark_price: float | None = None) -> str:
    """该品种仓位历史（币安 App 时间线口径）：标出本单所在轮次。

    用户要求「再加上此单的仓位历史」——单看一笔开仓看不出后来赚了还是亏了，
    只有把同品种的完整轮次摆出来，才能判断这笔跟单值不值得跟。
    只展示最近 max_rounds 轮，避免邮件过长。

    ⚠ 盈亏口径（2026-12-08 修正）：`pnl` 来自平仓单 totalPnl，只在【平仓】时累加，
    未平仓轮次的它只代表「已平部分的实现盈亏」，绝不能当当前盈亏显示。
    未平仓轮次有现价时按现价 × 剩余张数算浮盈亏，无现价则显示「—（未结算）」。
    """
    rounds = _reconstruct_rounds(orders)
    if not rounds:
        return ""
    e = html.escape
    bj = timezone(timedelta(hours=8))

    def ts(ms: Any) -> str:
        try:
            return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc) \
                .astimezone(bj).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError):
            return "—"

    cur_ts = None
    try:
        cur_ts = float(cur_order_time)
    except (TypeError, ValueError):
        pass

    sel = rounds[-max_rounds:]
    total = len(rounds)
    head_note = (f"最近 {len(sel)} 轮（共 {total} 轮）" if total > len(sel)
                 else f"共 {total} 轮")

    cards: list[str] = []
    # 信号时间戳与原始成交时间可能有几百毫秒偏差，直接比较区间会漏掉本单
    tol = 120000.0
    for idx, r in enumerate(sel):
        is_cur = (cur_ts is not None and
                  r["start"] - tol <= cur_ts <= r["end"] + tol)
        long_side = r["position_side"] == "LONG"
        dir_zh = "做多" if long_side else "做空"
        dir_color = "#dc2626" if long_side else "#16a34a"
        open_qty = sum(float(o.get("qty") or 0) for o in r["opens"])
        open_px, _ = _wavg(r["opens"])
        close_qty = sum(float(o.get("qty") or 0) for o in r["closes"])
        close_px, _ = _wavg(r["closes"])
        closed = abs(r["net"]) < 1e-8 and bool(r["closes"])
        # pnl 只在平仓单出现时累加 ⇒ 对未平仓轮次它只是「已平部分的实现盈亏」。
        realized = float(r["pnl"] or 0)
        remaining = abs(float(r["net"] or 0))

        if closed:
            pnl_label = "对方盈亏"
            pnl_text = (f"{realized:+,.2f} USDT" if abs(realized) > 1e-12
                        else "—（未平仓）")
            pnl_color = ("#dc2626" if realized > 0
                         else ("#16a34a" if realized < 0 else "#6b7280"))
        else:
            # 🔴 2026-12-08 实拍 bug：做多开仓 134.9891 / 现价 132.938，
            # 邮件却显示「对方盈亏 +35,285.55」——那是已平部分实现盈亏，
            # 被当成当前浮盈亏，方向都反了。主数字必须按现价 × 剩余张数重算。
            mp = float(mark_price) if mark_price else 0.0
            if mp > 0 and open_px > 0 and remaining > 1e-9:
                cur_pnl = (mp - open_px) * remaining * (1 if long_side else -1)
                pnl_label = (f"对方浮盈亏（现价 {mp:,.4f} × 剩余 "
                             f"{remaining:,.2f} 张）")
                pnl_text = f"{cur_pnl:+,.2f} USDT"
                pnl_color = ("#dc2626" if cur_pnl > 0
                             else ("#16a34a" if cur_pnl < 0 else "#6b7280"))
            else:
                pnl_label = "对方盈亏"
                pnl_text = "—（未结算）"
                pnl_color = "#6b7280"
            if abs(realized) > 1e-12:
                pnl_text += f"；已平部分实现 {realized:+,.2f} USDT"

        border = "#f59e0b" if is_cur else "#e5e7eb"
        bg = "#fffbeb" if is_cur else "#fff"
        badge = ("<span style='background:#f59e0b;color:#fff;font-size:11px;"
                 "padding:1px 6px;border-radius:9px;margin-left:6px'>本单</span>"
                 if is_cur else "")

        open_line = f"开仓 {_fmt_qty(open_qty)} 张 @ {open_px:,.4f}"
        if not closed and close_qty > 1e-9:
            open_line += (f"（累计；已平 {_fmt_qty(close_qty)} 张，"
                          f"剩余 {_fmt_qty(remaining)} 张）")
        close_line = (f"平仓 {_fmt_qty(close_qty)} 张 @ {close_px:,.4f}"
                      if closed else "<b style='color:#b45309'>持仓中</b>（尚未平仓）")
        cards.append(
            f"<div style='border:1px solid {border};border-radius:7px;padding:9px 12px;"
            f"margin:7px 0;background:{bg}'>"
            f"<div style='font-size:13px;font-weight:bold;color:{dir_color}'>"
            f"{e(dir_zh)}{badge}"
            f"<span style='color:#6b7280;font-weight:normal;font-size:12px;margin-left:8px'>"
            f"{e(ts(r['start']))} 开仓"
            + (f" → {e(ts(r['end']))} 平仓 · 持仓 {e(_holds_text(r['end'] - r['start']))}"
               if closed else "")
            + "</span></div>"
            "<div style='font-size:12px;color:#374151;line-height:1.85;margin-top:4px'>"
            f"{open_line}<br>"
            f"{close_line}<br>"
            f"{pnl_label} <b style='color:{pnl_color}'>{e(pnl_text)}</b>"
            "</div></div>"
        )

    return (
        "<div style='margin-top:18px;padding-top:12px;border-top:2px solid #e5e7eb'>"
        "<div style='font-size:14px;font-weight:bold;margin-bottom:2px'>"
        f"📊 {e(str(symbol))} 仓位历史</div>"
        f"<div style='font-size:11px;color:#6b7280;margin-bottom:6px'>{e(head_note)}；"
        "已平轮次为对方实际盈亏；持仓中轮次按现价估算浮盈亏，"
        "并单列已平部分实现盈亏。</div>"
        + "".join(cards) +
        "</div>"
    )


def _money(v: float | None, sign: bool = True) -> str:
    """金额展示：None 必须是「—」而不是 0，否则会被读成"不赚不亏"。"""
    if v is None:
        return "—"
    return f"{v:+,.2f}" if sign else f"{v:,.2f}"


def _pnl_color(v: float | None) -> str:
    if v is None:
        return "#6b7280"
    return "#dc2626" if v > 0 else ("#16a34a" if v < 0 else "#6b7280")


def _portfolio_html(portfolios: list[Any] | None, mode: str = "paper") -> str:
    """各账户当前持仓与盈亏（按我方成交口径 FIFO 重建）。

    为什么必须按账户分开：sub1/sub2 资金、成交、幂等键全独立，
    合并成一个数字会让用户误判「两个账户加起来赚了多少」。
    为什么盈亏不直接取 mirror_position：那是交易员的千万级口径。
    """
    if not portfolios:
        return ""
    e = html.escape
    blocks: list[str] = []
    for pf in portfolios:
        acct_label = _acct_cn(getattr(pf, "account", ""))
        un = getattr(pf, "unrealized_pnl", None)
        realized = float(getattr(pf, "realized_pnl", 0.0) or 0.0)
        lev = float(getattr(pf, "leverage", 1.0) or 1.0)
        # 展示实际敞口杠杆（持仓建仓名义/占用保证金），而不是配置里的目标杠杆：
        # 配置从 1x 改到 10x 时存量仓位仍是 1x，写 10x 会与保证金数字自相矛盾。
        eff_lev = float(getattr(pf, "effective_leverage", lev) or lev)
        rows: list[str] = []
        for p in getattr(pf, "positions", []):
            side_zh = "做多" if p.side == "LONG" else "做空"
            side_color = "#dc2626" if p.side == "LONG" else "#16a34a"
            if p.mark_price is not None:
                price_txt = f"{p.mark_price:,.6g}"
                ts = getattr(p, "mark_ts", None)
                if ts:
                    # paper 无行情：现价只是最近一笔成交价，必须标截止时间
                    try:
                        bj = timezone(timedelta(hours=8))
                        label = datetime.fromtimestamp(float(ts) / 1000, tz=timezone.utc) \
                            .astimezone(bj).strftime("%m-%d %H:%M")
                        price_txt += (f"<div style='font-size:10px;color:#b45309'>"
                                      f"近似价·截至 {label}</div>")
                    except (ValueError, TypeError, OSError, OverflowError):
                        price_txt += "<div style='font-size:10px;color:#b45309'>近似价</div>"
            else:
                price_txt = "<span style='color:#b45309'>取价失败</span>"
            pos_lev = float(getattr(p, "leverage", 1.0) or 1.0)
            # 止损触发价：只给浮亏百分比，用户不知道「跌到哪儿会被平仓」
            stop_txt = "<span style='color:#9ca3af'>未启用</span>"
            sp = getattr(p, "stop_price", None)
            if sp:
                spct = float(getattr(p, "stop_pct", 0) or 0)
                stop_txt = f"{sp:,.6g}"
                if getattr(p, "stop_is_breakeven", False) and p.avg_entry > 0:
                    bpct = ((sp / p.avg_entry - 1.0) * 100.0
                            if p.side == "LONG" else (1.0 - sp / p.avg_entry) * 100.0)
                    stop_txt += (f"<div style='font-size:10px;color:#059669'>"
                                 f"保本 {bpct:+.1f}%</div>")
                elif spct > 0:
                    stop_txt += (f"<div style='font-size:10px;color:#6b7280'>"
                                 f"成本{-spct * 100:+.1f}%</div>")
                if p.mark_price is not None and p.mark_price > 0:
                    gap = ((p.mark_price - sp) if p.side == "LONG"
                           else (sp - p.mark_price)) / p.mark_price * 100.0
                    gap_color = "#dc2626" if gap <= 0.5 else "#6b7280"
                    gap_word = "已越过" if gap <= 0 else "距"
                    stop_txt += (f"<div style='font-size:10px;color:{gap_color}'>"
                                 f"{gap_word}{abs(gap):.2f}%</div>")
            rows.append(
                "<tr>"
                f"<td style='padding:5px 8px;border:1px solid #eee'><b>{e(str(p.symbol))}</b></td>"
                f"<td style='padding:5px 8px;border:1px solid #eee;color:{side_color}'>"
                f"<b>{side_zh}</b></td>"
                f"<td style='padding:5px 8px;border:1px solid #eee'>{_qty_with_unit(p.qty, str(p.symbol))}</td>"
                f"<td style='padding:5px 8px;border:1px solid #eee'>{p.avg_entry:,.6g}</td>"
                f"<td style='padding:5px 8px;border:1px solid #eee'>{price_txt}</td>"
                f"<td style='padding:5px 8px;border:1px solid #eee'>{stop_txt}</td>"
                f"<td style='padding:5px 8px;border:1px solid #eee'>{_money(p.unrealized)}</td>"
                f"<td style='padding:5px 8px;border:1px solid #eee;color:{_pnl_color(p.unrealized)}'>"
                f"{('%.2f%%' % p.unrealized_pct) if p.unrealized_pct is not None else '—'}</td>"
                "</tr>"
            )
        if not rows:
            body = ("<div style='font-size:13px;color:#6b7280;padding:6px 2px'>"
                    "当前无持仓（已全部平仓）</div>")
        else:
            body = (
                "<table style='border-collapse:collapse;width:100%;font-size:12px'>"
                "<tr style='background:#f5f5f5'>"
                "<th style='padding:5px 8px;border:1px solid #eee'>品种</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>方向</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>持仓量</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>成本价</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>现价</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>止损价</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>浮动盈亏</th>"
                "<th style='padding:5px 8px;border:1px solid #eee'>保证金收益率</th>"
                "</tr>" + "".join(rows) + "</table>"
            )
        missing = getattr(pf, "missing_price", []) or []
        missing_note = ("" if not missing else
                        f"<div style='font-size:11px;color:#b45309;margin-top:4px'>"
                        f"⚠ 以下品种取不到现价，浮动盈亏不参与合计："
                        f"{e('、'.join(missing))}</div>")
        equity = getattr(pf, "equity", None)
        body += (
            "<div style='font-size:12px;color:#374151;margin-top:6px;line-height:1.9'>"
            f"已实现盈亏 <b style='color:{_pnl_color(realized)}'>{_money(realized)} USDT</b>"
            f" · 浮动盈亏 <b style='color:{_pnl_color(un)}'>{_money(un)} USDT</b><br>"
            f"占用保证金 {_money(float(getattr(pf, 'margin_used', 0) or 0), sign=False)} USDT"
            f" · 持仓名义 {_money(float(getattr(pf, 'open_notional', 0) or 0), sign=False)} USDT"
            f" · 实际杠杆 {eff_lev:.2f}x"
            + (f"<br>权益估算 {_money(equity, sign=False)} USDT"
               f"（分配资金 {_money(float(getattr(pf, 'allocated_capital', 0) or 0), sign=False)}"
               f" + 已实现 + 浮动）" if equity is not None else "")
            + "</div>"
            + missing_note
        )
        blocks.append(
            "<div style='border:1px solid #dbeafe;border-radius:8px;padding:10px 12px;"
            "margin:10px 0;background:#f8fafc'>"
            f"<div style='font-size:14px;font-weight:bold;margin-bottom:6px'>"
            f"💼 {e(acct_label)} 当前持仓</div>"
            + body + "</div>"
        )
    mode_note = ("模拟盘按我方模拟成交价重建" if str(mode).strip().lower() == "paper"
                 else "实盘按我方真实成交价重建")
    return (
        "<div style='margin-top:18px;padding-top:12px;border-top:2px solid #e5e7eb'>"
        "<div style='font-size:15px;font-weight:bold;margin-bottom:2px'>"
        "📊 账户当前持仓与盈亏</div>"
        f"<div style='font-size:11px;color:#6b7280;margin-bottom:4px'>"
        f"{mode_note}（FIFO 配对，单位 USDT）；持仓量已含杠杆放大，盈亏不再乘倍数。</div>"
        + "".join(blocks) +
        "</div>"
    )


def build_open_signal_html(sig: Any, outcomes: list[AccountOutcome],
                           mode: str, note: str = "",
                           leader_name: str = "",
                           orders: list[dict[str, Any]] | None = None,
                           portfolios: list[Any] | None = None) -> str:
    """构建开仓信号提醒 HTML（所有外部字段转义，防注入/破版）。"""
    e = html.escape
    side = "开多" if getattr(sig, "direction", 0) > 0 else "开空"
    color = "#dc2626" if side == "开多" else "#16a34a"  # A股惯例：多红空绿
    price = float(getattr(sig, "price", 0) or 0)
    qty = float(getattr(sig, "qty", 0) or 0)
    action = e(str(getattr(sig, "action", "")))
    action_zh = _action_zh(action)
    symbol = e(str(getattr(sig, "symbol", "")))
    conf = e(str(getattr(getattr(sig, "confidence", None), "value",
                         getattr(sig, "confidence", ""))))
    conf_zh = _conf_zh(conf)
    rule = e(str(getattr(sig, "rule", "")))
    rule_zh = _rule_zh(rule)
    reason = e(str(getattr(sig, "reason", "")))
    pnl = getattr(sig, "realized_pnl", None)
    pnl_text = (f"{float(pnl):+.6f} USDT" if pnl is not None else "0（开仓单）")
    # 张数 → 基础币换算（对齐币安页面口径）；单位必须写在邮件里
    qty_text = _qty_with_unit(qty, str(getattr(sig, "symbol", "")))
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
        detail = o.exec_reason or o.reason or _exec_status_cn(o.exec_status) or "—"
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

    return f"""
    <div style="font-family:sans-serif;max-width:680px;margin:auto;color:#111827">
      <h2 style="color:{color}">📢 跟单开仓新信号 · {side}</h2>
      {_leader_line(leader_name)}
      {_mode_banner(str(mode))}
      <p style="font-size:15px"><b style="font-size:16px">{symbol}</b>
         <b style="color:{color}">{e(action_zh)}</b></p>
      <table style="border-collapse:collapse;width:100%;font-size:14px">
        <tr><td style="padding:6px;border:1px solid #eee">交易员成交价</td>
            <td style="padding:6px;border:1px solid #eee">{price:.8g} USDT/张</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">交易员成交量</td>
            <td style="padding:6px;border:1px solid #eee">{e(qty_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">已实现盈亏</td>
            <td style="padding:6px;border:1px solid #eee">{e(pnl_text)}</td></tr>
        <tr><td style="padding:6px;border:1px solid #eee">置信度 / 判定依据</td>
            <td style="padding:6px;border:1px solid #eee">
              <b>{e(conf_zh)}</b> / {e(rule_zh)}</td></tr>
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
      {_portfolio_html(portfolios, mode)}
      {_rounds_html(orders, str(getattr(sig, "symbol", "")),
                    getattr(sig, "order_time", None),
                    mark_price=_mark_price_for_symbol(
                        portfolios, str(getattr(sig, "symbol", ""))))}
      {f'<p style="color:#b45309">{e(note)}</p>' if note else ''}
      <p style="color:#888;font-size:12px">本邮件仅提醒，不影响交易执行；同一笔成交只通知一次。</p>
    </div>
    """


def build_action_digest_html(symbol: str, events: list[OpenSignalEvent],
                             mode: str, window_start: float, window_sec: int,
                             note: str = "", leader_name: str = "",
                             orders: list[dict[str, Any]] | None = None,
                             portfolios: list[Any] | None = None) -> str:
    """构建「同品种 N 分钟汇总」HTML（2026-12-03 可读性重做）。

    用户反馈「完全看不懂」，根因不是排版而是口径缺失：
      - 裸内部标识符 ADD_SHORT / p2_short_sell / high / SHORT+SELL / sub1 / dedup_key；
      - 交易员张数(870.32) 与 我方映射张数(0.131122) 均无单位、无对照；
      - 邮件头「14:30–14:35」是发信窗口，表格「01:27」是成交时间，差 13h 却无解释。
    现改为卡片式：人话动作 + 单位/名义金额 + 逐笔跟随结果 + 延迟提示，
    原始技术标识沉到页脚小字（保留排查能力，不占主视觉）。所有外部字段仍转义。
    """
    from datetime import datetime, timedelta, timezone
    e = html.escape
    e_symbol = e(str(symbol))
    n = len(events)
    bj = timezone(timedelta(hours=8))
    window_end = window_start + window_sec
    try:
        w_start = datetime.fromtimestamp(window_start, tz=timezone.utc)
        w_end = datetime.fromtimestamp(window_end, tz=timezone.utc)
        window_text = (f"{w_start.astimezone(bj).strftime('%m-%d %H:%M')}–"
                       f"{w_end.astimezone(bj).strftime('%m-%d %H:%M')} 北京时间")
    except (ValueError, TypeError, OSError, OverflowError):
        window_text = f"近 {window_sec} 秒"

    # 顶部概览：这一批到底发生了什么（人话）
    counts: dict[str, int] = {}
    for ev in events:
        a = _action_zh(getattr(ev.signal, "action", ""))
        counts[a] = counts.get(a, 0) + 1
    summary = "、".join(f"{a} {c} 笔" for a, c in counts.items())

    cards: list[str] = []
    tech_bits: list[str] = []
    for idx, ev in enumerate(events, 1):
        sig = ev.signal
        action = str(getattr(sig, "action", ""))
        action_zh = _action_zh(action)
        color = "#dc2626" if getattr(sig, "direction", 0) > 0 else "#16a34a"
        price = float(getattr(sig, "price", 0) or 0)
        qty = float(getattr(sig, "qty", 0) or 0)
        notional = price * qty
        conf = _conf_zh(getattr(getattr(sig, "confidence", None), "value",
                                getattr(sig, "confidence", "")))
        rule_raw = str(getattr(sig, "rule", ""))
        rule_zh = _rule_zh(rule_raw)
        ts = getattr(sig, "order_time", 0)
        try:
            utc_dt = datetime.fromtimestamp(float(ts) / 1000, tz=timezone.utc)
            when = utc_dt.astimezone(bj).strftime("%m-%d %H:%M:%S")
            when_utc = utc_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
        except (ValueError, TypeError, OSError, OverflowError):
            when, when_utc = str(ts), ""

        lag = _lag_hint(ts, window_end)
        lag_html = (f"<div style='margin-top:6px;background:#fffbeb;border-left:3px solid #f59e0b;"
                    f"padding:6px 10px;font-size:12px;color:#92400e'>{e(lag)}</div>") if lag else ""

        outs: list[str] = []
        for o in ev.outcomes:
            verdict = ("✅ 已跟随" if o.executed else
                       "✓ 已批准" if o.approved else "✗ 未跟随")
            vcolor = "#16a34a" if (o.approved or o.executed) else "#dc2626"
            detail = o.exec_reason or o.reason or _exec_status_cn(o.exec_status) or ""
            outs.append(
                "<div style='padding:5px 0;font-size:13px'>"
                f"<span style='color:#555'>👤 {e(_acct_cn(o.account))}</span>"
                f" <b style='color:{vcolor}'>{verdict}</b> · "
                f"{e(_qty_with_unit(o.qty, str(symbol)))} ≈ <b>{o.notional:,.2f} USDT</b>"
                + (f"<div style='color:#888;font-size:12px'>{e(detail[:140])}</div>"
                   if detail else "")
                + "</div>"
            )
        out_html = ("".join(outs) if outs else
                    "<div style='font-size:13px;color:#888'>⏸ 信号挂起，未进入账户决策</div>")

        cards.append(
            "<div style='border:1px solid #e5e7eb;border-radius:8px;"
            "padding:12px 14px;margin:10px 0;background:#fff'>"
            f"<div style='font-size:15px;font-weight:bold;color:{color}'>"
            f"{idx}. {e(when)} · {e(action_zh)}"
            "</div>"
            "<div style='margin-top:6px;color:#374151;font-size:13px;line-height:1.9'>"
            f"交易员成交：<b>{price:.8g} USDT/张</b> · "
            f"<b>{e(_qty_with_unit(qty, str(symbol)))}</b> · "
            f"名义 <b>≈{notional:,.2f} USDT</b><br>"
            f"判定依据：{e(rule_zh)}；置信度 <b>{e(conf)}</b>"
            + (f"<br><span style='color:#999;font-size:11px'>UTC 时间：{e(when_utc)}</span>"
               if when_utc else "")
            + "</div>"
            + lag_html
            + "<div style='margin-top:8px;padding-top:8px;border-top:1px dashed #e5e7eb'>"
            "<b style='font-size:13px'>👥 我方跟随</b>"
            + out_html + "</div></div>"
        )
        tech_bits.append(f"{action}/{rule_raw}/{getattr(sig, 'dedup_key', '')}")

    return f"""
    <div style="font-family:sans-serif;max-width:760px;margin:auto;color:#111827">
      <h2 style="color:#1d4ed8">📋 跟单操作汇总 · {e_symbol}</h2>
      {_leader_line(leader_name)}
      {_mode_banner(mode)}
      <p style="font-size:15px;line-height:1.7"><b>{n} 笔操作</b>：{e(summary)}。
        每笔列出成交时间、价格、数量单位和我方跟随结果。</p>
      {''.join(cards)}
      {_portfolio_html(portfolios, mode)}
      {_rounds_html(orders, e_symbol,
                    events[0].signal.order_time if events else None,
                    mark_price=_mark_price_for_symbol(portfolios, str(symbol)))}
      <p style="color:#888;font-size:12px;margin-top:14px;border-top:1px solid #eee;padding-top:10px;line-height:1.8">
        邮件汇总窗口：{e(window_text)}。<b>这是发信窗口，不是成交时间</b>；逐笔成交时间见上方卡片。<br>
        本邮件仅提醒，不影响交易执行；同一品种同一时段只发一封。{e(note) if note else ''}</p>
    </div>
    """


class OpenSignalNotifier:
    """开仓信号通知器：开关 → 去重 → 发信 → 记状态，全程异常隔离。"""

    def __init__(self, cfg: Config, store: Any, log: Callable[[str], None],
                 portfolio_provider: Callable[[], list[Any]] | None = None):
        self.cfg = cfg
        self.store = store
        self.log = log
        # 持仓/盈亏提供者（daemon 注入：它才知道账户列表、分配资金与现价来源）。
        # 为 None 时不展示该段——宁可少一块，也不在邮件里编造持仓。
        self.portfolio_provider = portfolio_provider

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
            mode_tag = "模拟盘" if str(self.cfg.mode).strip().lower() == "paper" else "实盘"
            subject = (f"[跟单][{mode_tag}] {getattr(sig, 'symbol', '')} "
                       f"{_action_zh(getattr(sig, 'action', ''))}（{side}）")
            body = build_open_signal_html(sig, event.outcomes, self.cfg.mode, note,
                                          leader_name=getattr(self.cfg, "leader_name", ""),
                                          orders=self._symbol_orders(getattr(sig, "symbol", "")),
                                          portfolios=self._portfolios())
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

    def _portfolios(self) -> list[Any]:
        """各账户当前持仓/盈亏；取不到就返回空列表（邮件少一段，绝不报错）。"""
        fn = self.portfolio_provider
        if fn is None:
            return []
        try:
            return fn() or []
        except Exception as ex:  # noqa: BLE001
            self.log(f"⚠ [邮件] 持仓重建失败: {type(ex).__name__}: {str(ex)[:120]}")
            return []

    def _symbol_orders(self, symbol: str) -> list[dict[str, Any]]:
        """取单品种历史成交给邮件展示；任何失败都返回空，绝不影响发信/交易。"""
        if not symbol:
            return []
        fn = getattr(self.store, "iter_symbol_orders", None)
        if fn is None:
            return []
        try:
            return fn(symbol)
        except Exception as ex:  # noqa: BLE001
            self.log(f"⚠ [邮件] 仓位历史查询失败 {symbol}: {type(ex).__name__}")
            return []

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
            mode_tag = "模拟盘" if str(self.cfg.mode).strip().lower() == "paper" else "实盘"
            subject = f"[跟单][{mode_tag}] {symbol} 操作汇总 {len(events)} 笔"
            body = build_action_digest_html(symbol, events, self.cfg.mode,
                                            window_start, window_sec,
                                            leader_name=getattr(self.cfg, "leader_name", ""),
                                            orders=self._symbol_orders(symbol),
                                            portfolios=self._portfolios())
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
