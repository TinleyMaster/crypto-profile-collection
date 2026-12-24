"""价格止损模块（2026-12-08，用户主动要求，推翻原「不挂止损」设计）。

纯逻辑，不碰网络/DB/凭证，便于离线回归。daemon 每轮把持仓与当前价喂进来，
返回需要 reduceOnly 平仓的事件；价格拿不到就跳过（不误触发）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class Position:
    symbol: str
    side: str          # LONG / SHORT
    qty: float
    entry_price: float
    # 【2026-12-24】保本损等「已上移的止损价」：非 None 时按此价判定触发，
    # 而不是 -threshold_pct。None = 保持原阈值行为（旧逻辑零变化）。
    stop_price: float | None = None


@dataclass
class StopLossEvent:
    symbol: str
    side: str
    qty: float
    entry_price: float
    current_price: float
    loss_pct: float
    reason: str


def pnl_pct(entry: float, current: float, side: str) -> float:
    """浮盈比例：正数盈利、负数亏损。LONG 价格涨赚，SHORT 价格跌赚。"""
    if entry <= 0:
        return 0.0
    direction = 1 if side == "LONG" else -1
    return (current - entry) / entry * direction


class StopLossGuard:
    """阈值触发型止损：浮亏 >= threshold_pct 时给出平仓事件。"""

    def __init__(self, threshold_pct: float, log: Callable[[str], None] | None = None):
        self.threshold_pct = float(threshold_pct)
        self.log = log or (lambda m: None)
        # 幂等：同一持仓（品种/方向/成本/数量）只触发一次。
        # 加仓或换仓后 key 变化 → 允许重新评估，避免"止损一次后永久失明"。
        self._fired: set[tuple[str, str, float, float]] = set()

    def scan(self, positions: list[Position],
             price_getter: Callable[[str], float | None]) -> list[StopLossEvent]:
        if self.threshold_pct <= 0:
            return []  # 阈值 <=0 视为关闭止损，不误触发
        out: list[StopLossEvent] = []
        for p in positions:
            if p.qty <= 0 or p.entry_price <= 0:
                self.log(f"[止损] 跳过无效持仓 {p.symbol} {p.side} "
                         f"qty={p.qty} entry={p.entry_price}")
                continue
            key = (p.symbol, p.side, round(p.entry_price, 8), round(p.qty, 8))
            if key in self._fired:
                continue
            try:
                price = price_getter(p.symbol)
            except Exception as ex:  # noqa: BLE001 取价失败 = 跳过，绝不误平仓
                self.log(f"[止损] 取价失败 {p.symbol}: {type(ex).__name__}，跳过")
                continue
            if price is None or float(price) <= 0:
                self.log(f"[止损] 无有效价格 {p.symbol}，跳过（不误触发）")
                continue
            price = float(price)
            loss = pnl_pct(p.entry_price, price, p.side)
            if p.stop_price is not None and p.stop_price > 0:
                crossed = (price <= p.stop_price if p.side.upper() == "LONG"
                           else price >= p.stop_price)
                if not crossed:
                    continue
                self._fired.add(key)
                out.append(StopLossEvent(
                    symbol=p.symbol, side=p.side, qty=p.qty,
                    entry_price=p.entry_price, current_price=price,
                    loss_pct=loss,
                    reason=(f"保本止损：{p.side} 触及 {p.stop_price:.8g} "
                            f"(成本 {p.entry_price:.8g} → 现价 {price:.8g})"),
                ))
                self.log(f"🛑 [止损] {p.symbol} {p.side} {out[-1].reason}")
                continue
            if loss > -self.threshold_pct:
                continue  # 未达阈值
            self._fired.add(key)
            out.append(StopLossEvent(
                symbol=p.symbol, side=p.side, qty=p.qty,
                entry_price=p.entry_price, current_price=price,
                loss_pct=loss,
                reason=(f"价格止损：{p.side} 持仓浮亏 {loss*100:.2f}% "
                        f"≥ 阈值 {self.threshold_pct*100:.2f}% "
                        f"(成本 {p.entry_price:.8g} → 现价 {price:.8g})"),
            ))
            self.log(f"🛑 [止损] {p.symbol} {p.side} {out[-1].reason}")
        return out
