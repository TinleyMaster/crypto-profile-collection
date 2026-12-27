"""L4 执行层：paper 只记单不下单；live 复用系统已有的 BinanceFuturesClient。

安全铁律：
  - 默认 paper，绝不因配置缺失静默转 live
  - live 必须 CT_MODE=live 且凭证齐全（Config.validate 已校验）
  - clientOrderId 幂等键含账户名，双账户不冲突
  - 【2026-12-08 用户拍板】live 开/加仓后，在**交易所侧**挂 STOP_MARKET
    （closePosition=true）做保护：进程崩溃/断网时仓位仍由币安执行止损。
    进程内止损（stoploss.py，每 15 秒扫一遍）保留为第二道。
    触发价 = 成本 × (1∓CT_STOP_LOSS_PCT)，与进程内止损同口径。
  - 杠杆放大 fail-closed：CT_FOLLOW_LEVERAGE>1 时名义按倍数放大，
    若 set_leverage 失败必须拒单，否则 1x 保证金下 3x 名义 → 爆仓。

关键：不另造轮子——直接复用
  scripts/src/crypto_research/clients/binance_futures.py::BinanceFuturesClient
  （HMAC 签名 + 服务器时间校准 + LOT_SIZE/PRICE_FILTER 精度 + 双开模式检测）
"""
from __future__ import annotations

import hashlib
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from config import AccountConfig, Config
from decision import Decision
import atr
import breakeven
import protective

# 复用系统已有开仓客户端（经多个实盘事故修复的成熟实现）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "src"))
from crypto_research.clients.binance_futures import (  # noqa: E402
    BinanceFuturesClient,
    _round_down_to_step,
    is_permanent_binance_error,
)


def verify_symbol_listed(client: Any, symbol: str) -> tuple[bool, dict, str]:
    """【2026-12-03 P0】下单前校验 symbol 是币安 U 本位真实存在的合约（fail-closed）。

    漏洞背景：交易员做代币化股票永续（实测 CRCLUSDT / SKHYNIXUSDT），
    decision 的 `_VALID_SYMBOL_RE` 只挡中文/格式，这类 ASCII 合法品种能过闸，
    原样进 place_order → -1121 拒单，或更坏：撞上币安同名真实标的而下错品种。
    客户端 `get_exchange_info()` 本身对不存在合约抛「exchangeInfo 无此合约」，
    但 execute() 旧实现 try/except 吞掉后 info={} 继续下单——这道闸就是补这个洞。

    返回 (listed, info, reason)：
      - 有 get_exchange_info 且返回 dict → 放行，附带 info 供 MIN_NOTIONAL 复用
      - 抛「无此合约」→ 拒单（结构性不可跟，非临时故障）
      - 抛其他异常 / 返回空 → 拒单（fail-closed，拿不到资质绝不下盲单）
      - 无 get_exchange_info 属性的旧桩 → 放行但 info={}（离线单测兼容；真实客户端必有）
    只查询不修改客户端状态，缓存命中时无额外网络请求。
    """
    getter = getattr(client, "get_exchange_info", None)
    if not callable(getter):
        return True, {}, "旧桩无 get_exchange_info（离线单测兼容）"
    try:
        info = getter(symbol)
    except Exception as ex:  # noqa: BLE001 — 校验失败一律拒单，绝不放行
        msg = str(ex)
        if "无此合约" in msg or "exchangeInfo" in msg:
            return False, {}, f"币安 U 本位无此合约 {symbol}（代币化股票/未知标的，不下盲单）"
        return False, {}, (f"合约资质校验失败（fail-closed）: "
                           f"{type(ex).__name__}: {msg[:120]}")
    if not isinstance(info, dict) or not info:
        return False, {}, f"合约资质返回空（fail-closed）: {symbol}"
    return True, info, ""


def effective_min_notional(client: Any, symbol: str, floor: float) -> float:
    """交易所真实 MIN_NOTIONAL 与本地保守下限取大者。

    client 无 get_exchange_info（离线 mock）或取数失败时退回 floor，绝不静默放过。
    floor <= 0 时仍以交易所门槛为准（不关闭真实门槛）。
    """
    exchange_min = 0.0
    getter = getattr(client, "get_exchange_info", None)
    if callable(getter):
        try:
            exchange_min = float(getter(symbol).get("min_notional", 0) or 0)
        except Exception:  # noqa: BLE001 取不到就退回本地下限，不因查询失败下盲单
            exchange_min = 0.0
    return max(exchange_min, floor, 0.0)


def check_min_notional(qty: float, price: float, min_notional: float,
                       step_size: float = 0.0) -> tuple[bool, float, str]:
    """纯函数：按【LOT_SIZE 向下取整后的实际数量】校验名义价值。

    关键：币安先按 stepSize 截数量、再校验 notional。若用未取整的 qty 校验，
    '刚好达标' 的单会被截小后被交易所拒（-1013）。故这里先取整再算。
    """
    real_qty = _round_down_to_step(qty, step_size) if step_size > 0 else qty
    notional = real_qty * price
    if min_notional > 0 and notional < min_notional:
        return False, notional, (f"取整后名义 {notional:.4f} USDT "
                                 f"(qty {qty:.6f}→{real_qty:.6f} @ {price}) "
                                 f"< MIN_NOTIONAL {min_notional:.4f} USDT")
    return True, notional, ""


@dataclass
class ExecResult:
    ok: bool
    client_order_id: str
    status: str
    filled_qty: float = 0.0
    avg_price: float | None = None
    exchange_order_id: str = ""
    reason: str = ""


class BaseExecutor:
    def __init__(self, cfg: Config, store: Any, logger: Callable[[str], None] | None = None,
                 account: str = "default"):
        self.cfg = cfg
        self.store = store
        self.log = logger or (lambda m: None)
        self.account = account or "default"

    def client_order_id(self, dec: Decision) -> str:
        """幂等键：含账户名，双账户同信号也不撞主键。"""
        raw = (f"ct_{self.account}_{dec.signal.dedup_key}_{dec.signal.action}_"
               f"{int(time.time()*1000)}")
        return "ct_" + hashlib.sha1(raw.encode()).hexdigest()[:20]

    def execute(self, dec: Decision) -> ExecResult:
        raise NotImplementedError


class PaperExecutor(BaseExecutor):
    """纸面执行：只写 exec_order 表，不下真实单。默认且安全。"""

    def execute(self, dec: Decision) -> ExecResult:
        cid = self.client_order_id(dec)
        self.store.insert_exec_order({
            "client_order_id": cid,
            "account": self.account,
            "signal_id": dec.signal_id,
            "exchange_order_id": "",
            "status": "paper_filled",
            "filled_qty": dec.qty,
            "avg_price": dec.signal.price,
            "leverage": float(getattr(dec, "leverage", 1.0) or 1.0),
        })
        self.log(f"[PAPER/{self.account}] {dec.signal.symbol} {dec.signal.action} "
                 f"qty={dec.qty:.6f} @ {dec.signal.price} lev={dec.leverage}x | {dec.reason}")
        return ExecResult(True, cid, "paper_filled", dec.qty, dec.signal.price,
                          reason="paper 模式：仅记录，未下真实单")


def build_order_params(dec: Decision, client_order_id: str) -> dict[str, Any]:
    """纯函数：构造币安 U 本位下单参数（离线可测，不含网络/凭证）。

    修三个真实下单才会爆的坑：
      - 双向持仓 LONG/SHORT 下不能传 reduceOnly（币安 -1106），positionSide 已限定平仓
      - 单向持仓 BOTH 下平/减仓必须 reduceOnly=True，否则可能反向开仓
      - 单向持仓 BOTH 不传 positionSide（传了会 400）
      - 杠杆由 live 执行层显式设置（跟随降级后的值）
    """
    params: dict[str, Any] = {"newClientOrderId": client_order_id}
    pos_side = (dec.signal.position_side or "BOTH").upper()
    is_closing = dec.signal.action.startswith(("CLOSE", "REDUCE"))
    # 【2026-12-27 P0】双向持仓（positionSide=LONG/SHORT）下币安禁止传 reduceOnly：
    # 2026-12-24 17:55 实盘 ETH 平仓 8 单全被拒 -1106
    # "Parameter 'reduceonly' sent when not required."，仓位一整晚没平掉。
    # 双向模式用 positionSide 自带的仓位方向即可限定平仓；reduceOnly 仅单向模式需要。
    if is_closing and pos_side not in ("LONG", "SHORT"):
        params["reduceOnly"] = True
    if pos_side in ("LONG", "SHORT"):
        params["positionSide"] = pos_side
    return params


class LiveExecutor(BaseExecutor):
    """真实执行：复用 BinanceFuturesClient（系统已有实现）。

    仅在 CT_MODE=live + 凭证齐全时由工厂返回；默认 paper 不会实例化。
    实盘启用前须由用户自行确认：①凭证 ②策略期望收益 ③资金规模。AI 不代开。
    """

    def __init__(self, cfg: Config, store: Any,
                 logger: Callable[[str], None] | None = None,
                 account: str = "default",
                 acct_cfg: AccountConfig | None = None,
                 client: BinanceFuturesClient | None = None):
        super().__init__(cfg, store, logger, account)
        if client is not None:
            # 依赖注入：离线单测用 mock client，不发网络
            self.client = client
        else:
            acct = acct_cfg or AccountConfig(
                name=account, api_key=cfg.api_key, api_secret=cfg.api_secret,
                allocated_capital=cfg.allocated_capital,
            )
            if not acct.api_key or not acct.api_secret:
                raise ValueError(f"live 账户 {acct.name} 缺凭证（不输出密钥）")
            # ✅ 复用系统已有开仓客户端，不另造轮子
            self.client = BinanceFuturesClient(acct.api_key, acct.api_secret)
        self._leverage_set: set[str] = set()

    def _set_leverage(self, symbol: str, leverage: int) -> bool:
        """每品种只设一次杠杆，返回是否成功。

        【2026-12-08 P0】fail-closed：名义按杠杆放大后，若杠杆没真正设上
        （停在 1x）就下单，保证金占用会是预期的 N 倍 → 爆仓风险。
        故设置失败必须拒单，绝不能像旧版只记日志放行。
        币安 -4028「No need to change leverage」= 已是目标杠杆，视为成功。
        """
        leverage = int(leverage)
        if symbol in self._leverage_set:
            return True
        try:
            self.client.set_leverage(symbol, leverage)
            self._leverage_set.add(symbol)
            self.log(f"[LIVE/{self.account}] 设置 {symbol} 杠杆 {leverage}x")
            return True
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            # 币安重复设置同一杠杆返回 -4028，属"已达目标"，不是失败
            if "-4028" in msg or "No need to change" in msg.lower():
                self._leverage_set.add(symbol)
                self.log(f"[LIVE/{self.account}] {symbol} 杠杆已是 {leverage}x（-4028，跳过）")
                return True
            self.log(f"[LIVE/{self.account}] ✗ 设置杠杆失败 {symbol}: "
                     f"{type(e).__name__}: {msg[:80]}（fail-closed，拒单）")
            return False

    def _cancel_protective(self, symbol: str, position_side: str) -> bool:
        """撤掉该方向已有的保护性止损单。

        用 clientAlgoId 幂等撤单：不存在（-2011/-2013）视为已撤，返回 True。
        其他错误返回 False——调用方据此决定是否继续挂新单（旧单还在，仍有保护）。
        """
        cid = protective.client_algo_id(self.account, symbol, position_side)
        try:
            self.client.cancel_algo_order(client_algo_id=cid)
            self.log(f"[LIVE/{self.account}] 已撤保护止损 {symbol} {position_side}")
            return True
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if any(k in msg for k in ("-2011", "-2013", "Unknown order", "unknown order")):
                return True
            self.log(f"[LIVE/{self.account}] ⚠ 撤保护止损失败 {symbol} {position_side}: "
                     f"{type(e).__name__}: {msg[:100]}")
            return False

    def _sync_protective_stop(self, symbol: str, position_side: str) -> bool:
        """按交易所真实持仓挂/刷新保护性止损（STOP_MARKET + closePosition）。

        为什么必须查真实持仓而不信 dec.qty：加仓后成本变了，止损触发价必须跟着变；
        closePosition=true 由交易所按「触发时的实际持仓」全平，天然适配加减仓，
        所以数量不用我们管，只需要触发价正确。

        返回是否处于「有保护」状态（无持仓时撤掉即算成功）。
        """
        try:
            risk = self.client.get_position_risk(symbol)
        except Exception as e:  # noqa: BLE001 查不到就不动，下轮自愈
            self.log(f"[LIVE/{self.account}] ⚠ 查持仓失败，保护止损本轮跳过 {symbol}: "
                     f"{type(e).__name__}")
            return False

        amt = 0.0
        entry = 0.0
        for p in risk:
            if p.get("symbol") != symbol:
                continue
            ps = str(p.get("positionSide") or "").upper()
            # 单向模式 positionSide 返回 BOTH，不能按 LONG/SHORT 过滤掉
            if position_side in ("LONG", "SHORT") and ps not in ("", "BOTH", position_side):
                continue
            a = float(p.get("positionAmt") or 0)
            if abs(a) > 1e-12:
                amt, entry = abs(a), float(p.get("entryPrice") or 0)
                break

        if amt <= 0 or entry <= 0:
            breakeven.clear(self.store, self.account, symbol, position_side)
            self._cancel_protective(symbol, position_side)
            return True

        pct = float(getattr(self.cfg, "stop_loss_pct", 0) or 0)
        if pct <= 0:
            self.log(f"[LIVE/{self.account}] 止损已关闭（stop_loss_pct<=0），不挂保护单")
            return True

        try:
            cur = float(self.client.get_price(symbol))
        except Exception:  # noqa: BLE001 取不到现价就不判断越位，照常挂
            cur = None

        # 【2026-12-24】保本损：价格曾达到 +trigger 线后，止损从「成本 −pct」抬到
        # 「成本 +buffer」。arm 状态落 meta，跨轮保持（价格回落不解除）。
        # trigger<=0 = 关闭，行为与旧版逐字节一致。
        # 触发线按品种 4h ATR 自适应（mult×ATR%，夹 min/max）；ATR 取不到回退固定值。
        be_trig = atr.effective_trigger_pct(symbol, self.cfg)
        be_buf = float(getattr(self.cfg, "breakeven_buffer_pct", 0) or 0)
        armed = False
        if be_trig > 0:
            armed = breakeven.update(self.store, self.account, symbol,
                                     position_side, entry, cur, be_trig)
            trig = breakeven.effective_stop(entry, position_side, pct,
                                            armed, be_buf)
        else:
            trig = protective.trigger_price(entry, position_side, pct)
        if cur is not None and protective.would_trigger_immediately(trig, cur, position_side):
            # 已越过止损位：挂单会被 -2021 拒，交给进程内止损立即平仓
            self.log(f"[LIVE/{self.account}] ⚠ {symbol} {position_side} 现价 {cur:.8g} "
                     f"已越过止损 {trig:.8g}，不挂单（进程内止损将立即平仓）")
            return False

        # 先撤旧再挂新：同一 clientAlgoId 重复挂会 -4130 冲突。
        # 撤失败且旧单可能仍在 → 不挂新（保留旧的保护，避免两边都没有）。
        if not self._cancel_protective(symbol, position_side):
            self.log(f"[LIVE/{self.account}] ⚠ 旧止损未确认撤掉，本轮不挂新单 "
                     f"{symbol} {position_side}（沿用旧保护）")
            return False

        mode = self.client.get_position_mode()
        algo_id = None
        last_err: Exception | None = None
        # 挂失败重试一次：旧单已撤，此刻无交易所侧保护，不能只试一次就放弃
        for attempt in (1, 2):
            try:
                r = self.client.place_algo_order(
                    symbol=symbol,
                    side=protective.close_side(position_side),
                    order_type="STOP_MARKET",
                    close_position=True,
                    stop_price=trig,
                    position_side=position_side if mode == "dual" else None,
                    new_client_order_id=protective.client_algo_id(
                        self.account, symbol, position_side),
                )
                algo_id = r.get("algoId")
                last_err = None
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt == 1:
                    self.log(f"[LIVE/{self.account}] 挂保护止损失败，立即重试一次 "
                             f"{symbol} {position_side}: {type(e).__name__}")
                    time.sleep(0.5)

        if last_err is None:
            label = f"保本 成本{'+' if position_side.upper() == 'LONG' else '-'}" \
                    f"{be_buf*100:.1f}%" if armed else f"成本 {entry:.8g} {pct*100:.1f}%"
            self.log(f"[LIVE/{self.account}] 🛡 保护止损已挂 {symbol} {position_side} "
                     f"触发 {trig:.8g}（{label}）algoId={algo_id}")
            return True

        # 挂单失败必须响亮记录：仓位此刻无交易所侧保护，只能靠进程内止损
        self.log(f"[LIVE/{self.account}] ✗✗ 挂保护止损失败（已重试）{symbol} {position_side} "
                 f"触发 {trig:.8g}: {type(last_err).__name__}: {str(last_err)[:140]}"
                 f"（仓位暂时只靠进程内止损，下轮会重试）")
        return False

    def cancel_protective(self, symbol: str, position_side: str) -> bool:
        """对外入口：清仓后撤保护单（daemon 止损平仓后调用）。"""
        return self._cancel_protective(symbol, position_side)

    def execute(self, dec: Decision) -> ExecResult:
        cid = self.client_order_id(dec)
        try:
            symbol = dec.signal.symbol
            # ✅【2026-12-03 P0】资质闸先于一切：symbol 必须是币安真实 U 本位合约。
            # 必须在 _set_leverage / place_order 之前——否则代币化股票（CRCLUSDT 等）
            # 会先被设置杠杆（可能失败但不阻断），再把未知标的透传给交易所。
            # fail-closed：校验失败一律拒单，不因"平仓优先"放行（平仓标的须先有仓，
            # 有仓说明之前建仓成功，理论上必在 exchangeInfo 里；若仍失败说明数据源异常）。
            listed, info, why = verify_symbol_listed(self.client, symbol)
            if not listed:
                self.log(f"[LIVE/{self.account}] ✗ 拒单 {symbol} {dec.signal.action}: {why}")
                self.store.insert_exec_order({
                    "client_order_id": cid, "account": self.account,
                    "signal_id": dec.signal_id, "status": "rejected_symbol_not_listed",
                    "filled_qty": 0, "avg_price": None,
                })
                return ExecResult(False, cid, "rejected_symbol_not_listed", reason=why)

            params = build_order_params(dec, cid)
            is_close_order = dec.signal.action.startswith(("CLOSE", "REDUCE"))
            # 【2026-12-27】平/减仓不设杠杆：退场优先，不能因 set_leverage 失败被拒；
            # 且止损路径 leverage=1.0 曾可能把已有仓位杠杆降到 1x。
            # 【2026-12-08 P0】fail-closed：名义已按杠杆放大，杠杆必须设成功才能下单。
            # 否则订单以 1x 保证金占用下出 N 倍名义 → 保证金瞬间变 N 倍 → 爆仓。
            if not is_close_order and not self._set_leverage(symbol, int(dec.leverage or 1)):
                self.log(f"[LIVE/{self.account}] ✗ 拒单 {symbol} {dec.signal.action}: "
                         f"杠杆设置失败（{dec.leverage}x），不放行放大名义订单")
                self.store.insert_exec_order({
                    "client_order_id": cid, "account": self.account,
                    "signal_id": dec.signal_id,
                    "status": "rejected_leverage_setup_failed",
                    "filled_qty": 0, "avg_price": None,
                })
                return ExecResult(False, cid, "rejected_leverage_setup_failed",
                                  reason="杠杆设置失败，拒绝放大名义订单（fail-closed）")
            # direction 是成交方向（+1 BUY / -1 SELL）；平多=SELL、平空=BUY，直接用
            side = "BUY" if dec.signal.direction > 0 else "SELL"
            pos_side = params.get("positionSide")  # LONG/SHORT 或 None(BOTH)

            # ✅ MIN_NOTIONAL 终检：交易所真实门槛 vs 本地保守下限取大者。
            # 开仓/加仓：不足门槛 → 硬拒（避免必被 -1013 拒掉的无谓请求）。
            # 平仓/减仓：只告警放行——"能退场优先"，硬拒会留下"仓位永远平不掉"
            # 的更大隐患（交易员继续平仓时映射 qty 仍可能低于门槛，形成死循环）。
            # 注意币安 reduceOnly 单同样受 MIN_NOTIONAL 约束，小单可能被拒，
            # 该风险以告警显式暴露，不静默吞掉。
            # info 由资质闸已取回（缓存命中无额外请求）。
            step_size = float(info.get("step_size", 0) or 0)
            required = effective_min_notional(
                self.client, symbol, float(self.cfg.risk.min_notional_floor))
            ok, notional, why = check_min_notional(
                dec.qty, dec.signal.price, required, step_size)
            is_closing = dec.signal.action.startswith(("CLOSE", "REDUCE"))
            if not ok and not is_closing:
                self.log(f"[LIVE/{self.account}] ✗ 拒单 {symbol} {dec.signal.action}: {why}")
                self.store.insert_exec_order({
                    "client_order_id": cid, "account": self.account,
                    "signal_id": dec.signal_id, "status": "rejected_min_notional",
                    "filled_qty": 0, "avg_price": None,
                })
                return ExecResult(False, cid, "rejected_min_notional", reason=why)
            if not ok and is_closing:
                self.log(f"[LIVE/{self.account}] ⚠ 平/减仓名义过小仍放行（能退场优先）: "
                         f"{symbol} {dec.signal.action}: {why}")

            # ✅ 走系统已有的 place_order：自动 LOT_SIZE 精度规整 + 双开模式检测
            order = self.client.place_order(
                symbol=symbol, side=side, order_type="MARKET",
                quantity=dec.qty, position_side=pos_side,
                reduce_only=bool(params.get("reduceOnly", False)),
                new_client_order_id=cid,
            )
            oid = str(order.get("orderId", ""))
            # 回查真实成交均价/量（市价单 ACK 里 avgPrice 常为 0）
            filled_qty, avg_price = dec.qty, dec.signal.price
            if oid:
                try:
                    fo = self.client.get_order(symbol, oid)
                    avg_price = float(fo.get("avgPrice") or 0) or avg_price
                    filled_qty = float(fo.get("executedQty") or 0) or filled_qty
                except Exception as e:  # noqa: BLE001 best-effort，不阻断开仓记录
                    self.log(f"[LIVE/{self.account}] {symbol} 回查成交失败: {type(e).__name__}")
            self.store.insert_exec_order({
                "client_order_id": cid, "account": self.account,
                "signal_id": dec.signal_id, "exchange_order_id": oid,
                "status": "live_submitted", "filled_qty": filled_qty,
                "avg_price": avg_price,
                "leverage": float(getattr(dec, "leverage", 1.0) or 1.0),
            })
            self.log(f"[LIVE/{self.account}] 提交 {symbol} {side} qty={filled_qty:.6f} "
                     f"@ {avg_price} reduceOnly={bool(params.get('reduceOnly'))}")

            # 🛡 交易所侧保护止损：按真实持仓重新同步（开/加仓刷新触发价，
            # 清仓则撤单）。失败只告警不回头改订单——订单已成交，
            # 这里再报失败也挽不回，下一轮 sweep 会自愈。
            # 方向取自 action 后缀（OPEN_LONG/CLOSE_SHORT…），这是全库统一口径；
            # 不能用 position_side（单向模式常为空），也不能用成交方向（平仓时相反）。
            act = (dec.signal.action or "").upper()
            ps_for_sl = "LONG" if act.endswith("_LONG") else (
                "SHORT" if act.endswith("_SHORT") else "")
            if ps_for_sl:
                try:
                    self._sync_protective_stop(symbol, ps_for_sl)
                except Exception as sl_err:  # noqa: BLE001 保护单异常不得影响下单结果
                    self.log(f"[LIVE/{self.account}] ⚠ 保护止损同步异常 {symbol}: "
                             f"{type(sl_err).__name__}: {str(sl_err)[:120]}")

            return ExecResult(True, cid, "live_submitted", filled_qty, avg_price, oid,
                              "live 已提交")
        except Exception as e:  # noqa: BLE001
            self.store.insert_exec_order({
                "client_order_id": cid, "account": self.account,
                "status": "failed", "filled_qty": 0,
            })
            permanent = is_permanent_binance_error(e)
            return ExecResult(False, cid, "failed",
                              reason=f"{'永久性' if permanent else '临时性'}错误: "
                                     f"{type(e).__name__}: {str(e)[:200]}")


def build_executor(cfg: Config, store: Any, logger=None, account: str = "default") -> BaseExecutor:
    """工厂（单账户语义，兼容旧测试）：只有显式 live 模式才返回 LiveExecutor。"""
    if cfg.is_live:
        return LiveExecutor(cfg, store, logger, account)
    return PaperExecutor(cfg, store, logger, account)


def build_account_executors(cfg: Config, store: Any, logger=None) -> dict[str, BaseExecutor]:
    """多账户工厂：为每个子账户建独立执行器（各带自己的凭证与分配资金）。

    paper 模式下无凭证也会建 PaperExecutor（用账户名做 key），便于双账户纸面验证。
    """
    accounts = cfg.active_accounts
    if not accounts:
        # 无账户配置：回退单账户（paper 用 default，live 会因 validate 提前拒绝）
        return {"default": build_executor(cfg, store, logger, "default")}
    out: dict[str, BaseExecutor] = {}
    for a in accounts:
        if cfg.is_live:
            out[a.safe_name()] = LiveExecutor(cfg, store, logger, a.safe_name(), acct_cfg=a)
        else:
            out[a.safe_name()] = PaperExecutor(cfg, store, logger, a.safe_name())
    return out
