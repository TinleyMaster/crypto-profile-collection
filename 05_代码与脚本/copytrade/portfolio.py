"""每账户持仓与盈亏重建（只按我方成交口径，FIFO）。

为什么单独一个模块：
  `mirror_position.realized_pnl` 是**交易员**的原始数字（千万级账户口径），
  直接拿来展示会得到荒谬结果（见 tools_paper_pnl.py 的对照段）。
  邮件里要说「我的账户现在持有什么、浮盈浮亏多少」，
  只能从 `exec_order` + `follow_signal` 的**我方** filled_qty / avg_price 重建。

口径：
  - 数量单位是「张」，名义 = 张数 × 每张价格（与下单/止损同口径）。
  - 已实现盈亏 = FIFO 平仓配对后的价格差 × 数量（不加杠杆倍数：
    qty 本身已按杠杆放大过，再乘就是重复放大）。
  - 保证金 = 名义 / 杠杆；保证金收益率 = 浮动盈亏 / 保证金。
  - 取不到现价时不下结论：mark_price=None，浮盈字段为 None，
    渲染层显示「—」而不是 0（0 会被读成"不赚不亏"）。

纯逻辑，不碰网络/DB/凭证；取价由调用方注入，便于离线回归。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable


@dataclass
class Fill:
    """一笔我方成交（已按账户过滤）。"""

    symbol: str
    action: str          # OPEN_LONG / ADD_SHORT / REDUCE_LONG / CLOSE_SHORT ...
    qty: float
    price: float
    created_at: str = ""
    # 成交当时的实际杠杆。None = 未知（旧数据/未记录），到 lot 化时回退到账户级杠杆。
    # 不能用 1.0 做默认值——那会把「未知」误当成「真 1x」，历史成交的保证金白白算大 10 倍。
    leverage: float | None = None


@dataclass
class OpenLot:
    """未平仓批次（同一品种同方向可有多批）。"""

    qty: float
    price: float
    leverage: float = 1.0


@dataclass
class PositionView:
    symbol: str
    side: str                    # LONG / SHORT
    qty: float
    avg_entry: float
    mark_price: float | None = None
    notional: float = 0.0        # 按现价（无现价时按成本）计的名义
    unrealized: float | None = None
    unrealized_pct: float | None = None   # 相对保证金的收益率
    margin: float = 0.0
    leverage: float = 1.0        # 该持仓的实际杠杆（按批次加权，不是配置值）
    mark_ts: float | None = None  # 现价来源时间（毫秒）；None = 实时行情
    lots: int = 1
    opened_at: str = ""
    # 止损触发价（成本 × (1∓stop_loss_pct)）。0/None = 未启用止损。
    # 为什么要显示：用户只看到浮亏 -2%，不知道跌到哪儿会被平仓。
    stop_price: float | None = None
    stop_pct: float = 0.0
    # 【2026-12-24】止损价是否来自保本损（已上移到成本上方/下方）。
    stop_is_breakeven: bool = False

    @property
    def price_is_approx(self) -> bool:
        """现价是否只是「最近一笔成交价」而不是实时行情。

        paper 模式没有行情源，只能拿成交价近似；邮件必须明说，
        否则用户会把几天前的成交价当成当前价来判断盈亏。
        """
        return self.mark_ts is not None


@dataclass
class AccountPortfolio:
    account: str
    positions: list[PositionView] = field(default_factory=list)
    realized_pnl: float = 0.0
    open_notional: float = 0.0
    margin_used: float = 0.0
    unrealized_pnl: float | None = 0.0
    allocated_capital: float = 0.0
    leverage: float = 1.0        # 配置的目标杠杆（仅展示参考）
    # 实际敞口杠杆 = 持仓名义 / 占用保证金；无持仓时回退到配置值。
    # 与 leverage 分开展示，因为配置改了（1x→10x）不代表存量仓位变了。
    effective_leverage: float = 1.0
    closed_trades: int = 0
    missing_price: list[str] = field(default_factory=list)
    # 内部累加器：建仓名义合计（算账户级实际杠杆用，不对外展示）
    _entry_notional: float = 0.0

    @property
    def equity(self) -> float:
        """权益估算：分配资金 + 已实现 + 浮盈。"""
        un = self.unrealized_pnl or 0.0
        return self.allocated_capital + self.realized_pnl + un


def _side_of(action: str) -> str | None:
    a = (action or "").upper()
    if a.endswith("_LONG"):
        return "LONG"
    if a.endswith("_SHORT"):
        return "SHORT"
    return None


def _is_closing(action: str) -> bool:
    a = (action or "").upper()
    return a.startswith("CLOSE") or a.startswith("REDUCE")


def rebuild_fifo(fills: Iterable[Fill],
                 fallback_leverage: float = 1.0) -> tuple[dict[tuple[str, str], list[OpenLot]], float, int]:
    """按 FIFO 配对，返回 (剩余 lots, 已实现盈亏合计, 平仓成交笔数)。

    fallback_leverage 只在 Fill.leverage 为 None 时生效。
    """
    books: dict[tuple[str, str], list[OpenLot]] = {}
    realized = 0.0
    closed = 0
    fb = max(1.0, float(fallback_leverage or 1.0))
    for f in fills:
        side = _side_of(f.action)
        if side is None or f.qty <= 0:
            continue
        key = (f.symbol, side)
        if not _is_closing(f.action):
            lev = fb if f.leverage is None else max(1.0, float(f.leverage))
            books.setdefault(key, []).append(
                OpenLot(qty=f.qty, price=f.price, leverage=lev))
            continue
        remain = f.qty
        book = books.get(key, [])
        while remain > 1e-12 and book:
            lot = book[0]
            take = min(remain, lot.qty)
            realized += (f.price - lot.price) * take * (1 if side == "LONG" else -1)
            lot.qty -= take
            remain -= take
            if lot.qty <= 1e-12:
                book.pop(0)
        if remain < f.qty:
            closed += 1
    return books, realized, closed


def build_portfolio(
    account: str,
    fills: Iterable[Fill],
    price_lookup: Callable[[str], float | None] | None = None,
    allocated_capital: float = 0.0,
    leverage: float = 1.0,
    stop_loss_pct: float = 0.0,
) -> AccountPortfolio:
    """构建单账户持仓视图。price_lookup 返回 None 时该品种浮盈留空。"""
    fills = list(fills)
    books, realized, closed = rebuild_fifo(fills, fallback_leverage=leverage)

    # 每个 (symbol, side) 的最早建仓时间：用于"持仓多久"的展示
    opened_at: dict[tuple[str, str], str] = {}
    for f in fills:
        side = _side_of(f.action)
        if side is None or _is_closing(f.action):
            continue
        k = (f.symbol, side)
        if k not in opened_at and f.created_at:
            opened_at[k] = f.created_at

    lev = max(1.0, float(leverage or 1.0))
    pf = AccountPortfolio(account=account, realized_pnl=realized,
                          allocated_capital=float(allocated_capital or 0.0),
                          leverage=lev, closed_trades=closed)

    any_missing = False
    for (symbol, side), lots in sorted(books.items()):
        qty = sum(l.qty for l in lots)
        if abs(qty) <= 1e-9:
            continue
        cost = sum(l.qty * l.price for l in lots)
        avg_entry = cost / qty if qty > 0 else 0.0
        # 每笔批次按各自成交时的杠杆加权得出保证金，不能用当前配置倒推：
        # 历史成交可能是 1x，当前配置是 10x，混算会把历史保证金低估 10 倍。
        margin_qty = sum(l.qty * l.price / max(1.0, float(l.leverage or 1.0)) for l in lots)
        mark = None
        if price_lookup is not None:
            try:
                got = price_lookup(symbol)
            except Exception:  # noqa: BLE001 取价失败不阻塞其余账户
                got = None
            # 兼容两种返回：float（实时价，无时间）或 (price, ts_ms)（成交价近似）
            mark_ts = None
            if isinstance(got, (tuple, list)) and len(got) >= 2:
                mark, mark_ts = got[0], got[1]
            else:
                mark = got
            if mark is not None:
                try:
                    if float(mark) <= 0:
                        mark = None
                except (TypeError, ValueError):
                    mark = None
            if mark is None:
                mark_ts = None
        if mark is None:
            any_missing = True
            pf.missing_price.append(symbol)
        mark_f = float(mark) if mark is not None else None
        ref_price = mark_f if mark_f is not None else avg_entry
        notional = qty * ref_price
        # 保证金按【建仓名义/当时杠杆】汇总：开仓时占用多少保证金就是多少，
        # 用现价做分母会让保证金随价格浮动，收益率跟着算错。
        margin = margin_qty
        unrealized = None
        unrealized_pct = None
        if mark_f is not None:
            unrealized = (mark_f - avg_entry) * qty * (1 if side == "LONG" else -1)
            unrealized_pct = (unrealized / margin * 100.0) if margin > 0 else None
        # 止损触发价：多头在成本下方，空头在上方（与 protective.trigger_price 同口径）
        stop_pct = max(0.0, float(stop_loss_pct or 0.0))
        stop_price: float | None = None
        if stop_pct > 0 and avg_entry > 0:
            stop_price = (avg_entry * (1.0 - stop_pct) if side == "LONG"
                          else avg_entry * (1.0 + stop_pct))
        pf.positions.append(PositionView(
            symbol=symbol, side=side, qty=qty, avg_entry=avg_entry,
            mark_price=mark_f, notional=notional, unrealized=unrealized,
            unrealized_pct=unrealized_pct, margin=margin,
            # 实际杠杆 = 建仓名义 / 建仓保证金（批次加权）；存量 1x 仓位不能因配置改 10x 就显示 10x
            leverage=(qty * avg_entry / margin) if margin > 0 else lev,
            mark_ts=mark_ts, lots=len(lots),
            opened_at=opened_at.get((symbol, side), ""),
            stop_price=stop_price, stop_pct=stop_pct,
        ))
        pf.open_notional += notional
        pf.margin_used += margin
        pf._entry_notional += qty * avg_entry

    # 账户级实际杠杆同理：建仓名义合计 / 占用保证金合计
    pf.effective_leverage = ((pf._entry_notional / pf.margin_used)
                             if pf.margin_used > 0 else lev)

    # 任一品种缺价 → 合计浮盈不下结论（部分求和会被误读成"总浮亏"）
    if pf.positions and not any_missing:
        pf.unrealized_pnl = sum(p.unrealized or 0.0 for p in pf.positions)
    elif pf.positions:
        pf.unrealized_pnl = None
    else:
        pf.unrealized_pnl = 0.0
    return pf
