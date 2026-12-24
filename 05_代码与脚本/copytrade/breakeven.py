"""保本损（2026-12-24 用户要求）：盈利后把止损抬到成本上方。

为什么单独一个模块：
  保本损 = 两件事——「何时算盈利够了（arming）」与「arm 后止损挂在哪」。
  两者都是纯价格计算，但 arming 需要跨轮记忆（价格曾到过触发线，之后回落也要
  保持已 arm），所以状态落 meta 表，按 (账户, 品种, 方向) 一行。

口径与 stop_loss_pct 一致：全部是【标的价格相对成本的百分比】。
  - trigger_pct = 0.025 → 价格 +2.5% 时 arm（5x 杠杆下约保证金 +12.5%）
  - buffer_pct  = 0.002 → 止损挂在成本 ± 0.2%（覆盖双边 taker 手续费约 0.1%）
  - trigger_pct <= 0 → 关闭保本损，行为与旧版完全一致
"""
from __future__ import annotations

import json

_STATE_PREFIX = "be_state:"


def trigger_level(entry: float, position_side: str, trigger_pct: float) -> float:
    """盈利达到 trigger_pct 对应的价格水平。"""
    side = position_side.upper()
    if side == "LONG":
        return entry * (1.0 + trigger_pct)
    if side == "SHORT":
        return entry * (1.0 - trigger_pct)
    raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")


def stop_level(entry: float, position_side: str, buffer_pct: float) -> float:
    """保本止损价：多仓在成本上方 buffer，空仓在成本下方 buffer。"""
    side = position_side.upper()
    if side == "LONG":
        return entry * (1.0 + buffer_pct)
    if side == "SHORT":
        return entry * (1.0 - buffer_pct)
    raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")


def effective_stop(entry: float, position_side: str, stop_pct: float,
                   armed: bool, buffer_pct: float) -> float:
    """实际应挂的止损价：arm 后取「原止损」与「保本止损」中更贴近现价的那个。

    只收紧不放宽：多仓取 max，空仓取 min，保证保本损永远不会比原止损更差。
    """
    side = position_side.upper()
    if side == "LONG":
        base = entry * (1.0 - stop_pct)
    elif side == "SHORT":
        base = entry * (1.0 + stop_pct)
    else:
        raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")
    if not armed:
        return base
    be = stop_level(entry, side, buffer_pct)
    return max(base, be) if side == "LONG" else min(base, be)


def state_key(account: str, symbol: str, position_side: str) -> str:
    return f"{_STATE_PREFIX}{account}:{symbol}:{position_side.upper()}"


def _has_meta(store) -> bool:
    return callable(getattr(store, "get_meta", None)) and callable(
        getattr(store, "set_meta", None))


def _read(store, key: str) -> tuple[float, bool]:
    if not _has_meta(store):
        return 0.0, False
    try:
        raw = store.get_meta(key)
        if not raw:
            return 0.0, False
        d = json.loads(raw)
        return float(d.get("entry") or 0), bool(d.get("armed"))
    except Exception:  # noqa: BLE001 状态坏了按未 arm 处理（退回原止损，不误动仓位）
        return 0.0, False


def is_armed(store, account: str, symbol: str, position_side: str,
             entry: float) -> bool:
    """查当前是否已 arm（成本变了就作废——加仓后成本抬高，旧的 arm 不适用）。"""
    old_entry, armed = _read(store, state_key(account, symbol, position_side))
    if old_entry <= 0 or entry <= 0 or not armed:
        return False
    return abs(old_entry - entry) / entry <= 0.005


def update(store, account: str, symbol: str, position_side: str,
           entry: float, price: float | None, trigger_pct: float) -> bool:
    """每轮调用：价格达到触发线就持久化 arm，返回当前是否 armed。

    只升不降：一旦 arm，除非成本明显变化（加仓）或清仓，不会自己解除。
    """
    if trigger_pct <= 0 or entry <= 0 or not _has_meta(store):
        return False
    key = state_key(account, symbol, position_side)
    old_entry, old_armed = _read(store, key)
    # 成本变化（加仓/换仓）→ 旧 arm 作废，按新成本重新判定
    if old_entry <= 0 or abs(old_entry - entry) / entry > 0.005:
        old_armed = False
    reached = False
    if price is not None and price > 0:
        lvl = trigger_level(entry, position_side, trigger_pct)
        reached = (price >= lvl) if position_side.upper() == "LONG" else (price <= lvl)
    armed = bool(old_armed or reached)
    if armed != old_armed or abs(old_entry - entry) > 1e-12:
        try:
            store.set_meta(key, json.dumps({"entry": entry, "armed": armed}))
        except Exception:  # noqa: BLE001 落库失败不影响本轮按 reached 使用
            pass
    return armed


def clear(store, account: str, symbol: str, position_side: str) -> None:
    """清仓后清除 arm 状态（否则下次开仓会被旧状态带上保本损）。"""
    if not _has_meta(store):
        return
    try:
        store.set_meta(state_key(account, symbol, position_side),
                       json.dumps({"entry": 0, "armed": False}))
    except Exception:  # noqa: BLE001
        pass
