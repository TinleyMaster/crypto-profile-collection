"""交易所侧保护性止损单（2026-12-08）。

为什么需要它：daemon 每 15 秒扫一次持仓的进程内止损，只在进程活着时有效。
进程崩溃/容器重启/断网时，仓位完全失去保护——这正是用户说的「防止程序崩溃」
要做的事。所以 live 模式下开仓成功后，必须在**交易所**挂一张 STOP_MARKET
（closePosition=true），让币安自己执行，不依赖我们的进程。

纯逻辑放这里（算触发价、判断方向、判断是否会立即触发），IO 在 executor/daemon。
不碰网络/DB/凭证，可离线回归。
"""
from __future__ import annotations


def trigger_price(entry: float, position_side: str, pct: float) -> float:
    """止损触发价：多头在成本下方 pct，空头在成本上方 pct。

    pct 是**标的价格变动比例**（与 CT_STOP_LOSS_PCT 同口径），不是保证金比例。
    """
    if entry <= 0:
        raise ValueError(f"entry 必须 > 0，收到 {entry}")
    if pct <= 0:
        raise ValueError(f"pct 必须 > 0，收到 {pct}")
    side = position_side.upper()
    if side == "LONG":
        return entry * (1.0 - pct)
    if side == "SHORT":
        return entry * (1.0 + pct)
    raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")


def close_side(position_side: str) -> str:
    """平仓方向：多仓卖出、空仓买入。"""
    side = position_side.upper()
    if side == "LONG":
        return "SELL"
    if side == "SHORT":
        return "BUY"
    raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")


def would_trigger_immediately(trigger: float, current: float,
                              position_side: str) -> bool:
    """触发价已在市价「错误一侧」时，币安会以 -2021 拒单。

    多仓止损：现价 <= 触发价 → 立刻触发
    空仓止损：现价 >= 触发价 → 立刻触发
    这种情形说明已经越过了止损位，应交给进程内止损（会立刻平仓），
    而不是挂一张必被拒的单。
    """
    side = position_side.upper()
    if side == "LONG":
        return current <= trigger
    if side == "SHORT":
        return current >= trigger
    raise ValueError(f"position_side 必须是 LONG/SHORT，收到 {position_side}")


def client_algo_id(account: str, symbol: str, position_side: str) -> str:
    """保护单幂等键：同账户同品种同方向只有一张，重挂可覆盖。

    上限 36 字符（币安 clientAlgoId 限制），故截断并哈希尾串防止撞车。
    """
    import hashlib
    raw = f"ctsl:{account}:{symbol}:{position_side.upper()}"
    if len(raw) <= 36:
        return raw
    h = hashlib.sha1(raw.encode()).hexdigest()[:8]
    return f"{raw[:27]}:{h}"[:36]
