"""L3 决策层：资金映射（B2）+ 风控闸门 + 降级杠杆（C3）。

原则：宁可拒单，不可越闸。所有拦截都返回结构化 Decision，写 follow_signal.reason。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from config import Config
from state_machine import Confidence, FollowSignal, SignalStatus

# 币安 U 本位永续合约名：大写字母/数字 + USDT（如 BTCUSDT、1000PEPEUSDT）。
# 交易员会做代币化股票永续，部分品种名带中文或其它非 ASCII（实测：牛来USDT），
# 这类名称在交易所侧永远不存在，属于结构性不可跟，必须前置拦截。
_VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,30}USDT$")


@dataclass
class Decision:
    approved: bool
    signal: FollowSignal
    qty: float = 0.0
    leverage: float = 1.0
    notional: float = 0.0
    reason: str = ""
    signal_id: int | None = None
    # 拒单分类码：用于把「结构性不可跟的微单」与「真拒单」分开统计。
    # 只有明确原因才填；未填的拒单一律按 rejected 处理，保持旧口径。
    reject_code: str = ""


class DecisionEngine:
    def __init__(self, cfg: Config, leader_aum: float | None = None,
                 allocated_capital: float | None = None):
        self.cfg = cfg
        self.leader_aum = leader_aum  # 来自 position-history/detail；None 时无法用 B2，降级拒单
        self.gates = cfg.risk
        # 多账户：每账户用各自分配资金做 B2 映射；None 时回退全局（单账户兼容）
        self.capital = allocated_capital if allocated_capital is not None else cfg.allocated_capital

    def decide(self, sig: FollowSignal, current_exposure: float, symbol_exposure: float,
               kill_switch: bool = False, reconciliation_bad: bool = False) -> Decision:
        # 0. 状态/熔断/对账闸门
        if sig.status is not SignalStatus.READY:
            return Decision(False, sig, reason=f"信号未放行: {sig.status.value} ({sig.reason})")
        if kill_switch:
            return Decision(False, sig, reason="手动熔断开启：拒绝新单（仅允许平仓）")
        if reconciliation_bad:
            return Decision(False, sig, reason="镜像仓位对账偏差超限：暂停新单")

        # 0.5 交易对名合法性（结构性拦截，先于 B2）
        # 中文/非 ASCII 或格式不合法的品种名在交易所侧不存在，任何资金规模都
        # 无法下单，也不可调参修复；前置拒单并单独归类，避免污染真拒单统计。
        if not _VALID_SYMBOL_RE.match(sig.symbol or ""):
            return Decision(
                False, sig,
                reason=(f"非法交易对名 {sig.symbol!r}（币安永续须匹配 [A-Z0-9]+USDT）"
                        "→ 拒单"),
                reject_code="BAD_SYMBOL",
            )
        # 1. B2 比例映射：需要对方 AUM，缺失则拒单（不猜）
        #    关键：开仓 AND 减仓都要按同一比例映射，否则减仓用交易员原始 qty
        #    会造成巨量平仓单（我方仓位远小于对方）。
        if not self.leader_aum or self.leader_aum <= 0:
            return Decision(False, sig, reason="缺少交易员 AUM，B2 比例映射无法计算 → 拒单")
        leader_notional = sig.qty * sig.price
        weight = leader_notional / self.leader_aum
        target_notional = self.capital * weight
        mapped_qty = target_notional / sig.price if sig.price > 0 else 0.0

        if sig.action.startswith("CLOSE") or sig.action.startswith("REDUCE"):
            # 平/减仓不受开仓闸门限制，优先放行（风控第一原则是能退场）
            # 但数量必须按 B2 同比例映射，且不得超过我方镜像持仓（execution 层再 clamp）
            if mapped_qty <= 0:
                return Decision(False, sig, reason="减仓映射数量 ≤ 0（价格为 0？）")
            return Decision(True, sig, qty=mapped_qty, leverage=1.0, notional=target_notional,
                            reason=f"减仓/平仓直通（按 B2 映射 {sig.qty}→{mapped_qty:.6f}，不受开仓闸限制）")


        # 2. 单笔上限
        cap_single = self.capital * self.gates.max_single_notional_ratio
        if target_notional > cap_single:
            target_notional = cap_single
            reason_note = f"单笔超限截尾至 {cap_single:.2f}"
        else:
            reason_note = ""

        # 3. 总敞口上限
        cap_total = self.capital * self.gates.max_total_exposure_ratio
        if current_exposure + target_notional > cap_total:
            room = max(0.0, cap_total - current_exposure)
            if room <= 0:
                return Decision(False, sig, reason=f"总敞口已满 {current_exposure:.2f}/{cap_total:.2f}")
            target_notional = room
            reason_note += f"；总敞口截尾至 {room:.2f}"

        # 4. 单品种集中度
        cap_symbol = self.capital * self.gates.max_symbol_concentration
        if symbol_exposure + target_notional > cap_symbol:
            room = max(0.0, cap_symbol - symbol_exposure)
            if room <= 0:
                return Decision(False, sig, reason=f"{sig.symbol} 集中度已满 {symbol_exposure:.2f}/{cap_symbol:.2f}")
            target_notional = room
            reason_note += f"；集中度截尾至 {room:.2f}"

        if target_notional <= 0:
            return Decision(False, sig, reason="闸门截尾后目标名义 ≤ 0")

        # 4.5 MIN_NOTIONAL 保守下限（决策层预检）
        # 决策层不碰网络，拿不到交易所 exchangeInfo，先用配置下限拦截：
        # 闸门截尾（单笔/总敞口/集中度）后极易剩几 USDT，交易所一律 -1013 拒单。
        # 仅拦开仓/加仓；平/减仓走"能退场优先"，由执行层用真实门槛终检。
        floor = float(getattr(self.gates, "min_notional_floor", 0) or 0)
        if floor > 0 and target_notional < floor:
            return Decision(
                False, sig,
                reason=(f"目标名义 {target_notional:.4f} USDT < MIN_NOTIONAL 保守下限 {floor:.2f} USDT"
                        f"（{reason_note or 'B2 映射'}），交易所会拒单 → 拒单；"
                        f"可调 CT_MIN_NOTIONAL_FLOOR"),
                # 结构性不可跟：交易员原始名义太小，B2 映射后必然低于门槛，
                # 任何现实资金都救不了。单独归类，不污染真拒单统计。
                reject_code="MIN_NOTIONAL",
            )

        # 5. 杠杆：交易员杠杆字段未接入（FollowSignal 无 leverage、成交流水也无），
        #    因此固定 1x——这是安全的保守值，不是「跟随降级」的结果。
        #    旧代码 `float(sig.direction and 1 or 1)` 恒为 1 却写成「杠杆降级至 1x」，
        #    加上 CT_MAX_LEVERAGE=3.0 从无调用点，让人误以为跟了 3x 或做了降级。
        #    2026-12-07 显式化：行为不变（仍 1x），但 reason 讲清真相，消除配置误导。
        lev = 1.0
        lev_note = "杠杆固定1x（交易员杠杆未接入，CT_MAX_LEVERAGE 暂不生效）"

        qty = target_notional / sig.price if sig.price > 0 else 0
        if qty <= 0:
            return Decision(False, sig, reason="映射后数量 ≤ 0（价格为 0？）")

        return Decision(
            True, sig, qty=qty, leverage=lev, notional=target_notional,
            reason=(reason_note or "B2 比例映射通过") + f"；{lev_note}",
        )

    @staticmethod
    def apply_leader_leverage(dec: Decision, leader_leverage: float, max_leverage: float) -> Decision:
        """C3：min(他杠杆, 我方上限)，把占位 1x 替换为真实降级结果。"""
        if not dec.approved:
            return dec
        dec.leverage = min(float(leader_leverage or 1), max_leverage, dec.leverage or max_leverage)
        dec.reason += f"；跟随杠杆降级 min({leader_leverage},{max_leverage})={dec.leverage}"
        return dec
