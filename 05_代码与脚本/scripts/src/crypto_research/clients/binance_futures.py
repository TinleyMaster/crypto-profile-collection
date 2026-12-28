"""Binance USD-M 永续合约签名客户端（子账户自动开单）。

职责：
- 签名请求（HMAC-SHA256）+ 服务器时间偏移校准（避免本地时钟漂移）
- 子账户 API Key 直接可用（子账户开启合约交易权限即可）
- 下单前自动查 exchangeInfo 的 LOT_SIZE / PRICE_FILTER，做数量与价格精度规整
- 支持一键设置杠杆、仓位查询、挂单/市价单、止损止盈（STOP_MARKET / TAKE_PROFIT_MARKET）

安全约定（重要）：
- 只做下单/撤单/查询，绝不提供提现相关能力
- 子账户 Key 应只开「合约交易」权限，不开提现权限
"""
from __future__ import annotations

import decimal
import hashlib
import hmac
import time
import urllib.parse
from typing import Any

import requests

FAPI_BASE = "https://fapi.binance.com"
TIMEOUT = 15
RECV_WINDOW = 5000


class BinanceFuturesError(Exception):
    """Binance API 错误（含业务码）。"""


# ── 错误分类（供调用方决定「重试」还是「熔断」）────────────────────
# 永久性错误：重试一万次也不会成功 → 调用方应立即熔断，停止死循环
PERMANENT_ERR_CODES = (
    "-1022",   # Signature not valid（签名不匹配）
    "-1121",   # Invalid symbol（合约不存在）
    "-1102",   # Mandatory parameter was not sent
    "-1104",   # Unknown param sent
    "-2011",   # Unknown order
    "-2013",   # Order does not exist
    "-2014",   # Unknown order format
    "-4046",   # No such order
)
PERMANENT_ERR_KEYWORDS = (
    "signature not valid", "invalid symbol", "unknown param",
    "mandatory parameter", "unknown order", "order does not exist",
    "no such order", "unsupported",
)


def is_permanent_binance_error(err: BaseException) -> bool:
    """判断 Binance 错误是否为【永久性】（重试无意义 → 应熔断）。

    临时性（网络抖动 / 418 / 429 / 5xx）不在此列 → 调用方继续重试。
    """
    msg = str(err).lower()
    if any(code in msg for code in PERMANENT_ERR_CODES):
        return True
    return any(k in msg for k in PERMANENT_ERR_KEYWORDS)


def _round_down_to_step(value: float, step: float) -> float:
    """向下规整到 stepSize 的整数倍（数量必须向下，避免超限被拒）。"""
    d = decimal.Decimal(str(value))
    s = decimal.Decimal(str(step))
    if s <= 0:
        return float(d)
    return float((d / s).to_integral_value(rounding=decimal.ROUND_DOWN) * s)


def _round_price_to_tick(value: float, tick: float) -> float:
    """价格四舍五入到 tickSize 的整数倍。"""
    d = decimal.Decimal(str(value))
    t = decimal.Decimal(str(tick))
    if t <= 0:
        return float(d)
    return float((d / t).to_integral_value(rounding=decimal.ROUND_HALF_UP) * t)


class BinanceFuturesClient:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = FAPI_BASE,
        timeout: int = TIMEOUT,
        recv_window: int = RECV_WINDOW,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.recv_window = recv_window
        self.session = requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": api_key})
        self._time_offset_ms: int | None = None
        self._exchange_info: dict[str, dict] = {}
        self._exchange_all: dict[str, dict] = {}  # 全量合约原始条目（按 symbol 建索引）
        self._position_mode: str | None = None  # "dual" | "oneway"

    # ───────────────────────── 基础设施 ─────────────────────────
    def _query_string(self, params: dict) -> str:
        """构造待签名的查询串（**必须与实际传输的串完全一致**）。

        ⚠ 2026-11-18 修复 P0：非 ASCII symbol 全部 -1022 Signature not valid。
        根因：本函数此前直接拼 `f"{k}={v}"`（原始中文），签名基于原始串；
        而 requests 构造 URL 时会把中文 percent-encode（龙虾 → %E9%BE%99%E8%99%BE），
        服务端拿 %XX 串验签 → 与原始串签名不一致 → -1022。
        连带后果：POST 下单的 body 不经 URL 重编码（能下单成功），但 GET 查单走 URL
        （必炸）→ 限价单状态机永久卡在 limit_pending，每 60s 重试烧 API 配额，
        且真实成交/亏损不入库（对账失真）。

        修复：统一走 urllib.parse.urlencode，签名串与传输串同为 %XX 编码。
        · quote_via=quote：空格编成 %20（而非 +），与 Binance 文档一致，
          避免 form-urlencoded 语境下 +/空格 的歧义。
        · 纯 ASCII 数字/字母路径输出逐字节不变 → 现有行为零影响。
        · sorted() 保留：Binance 要求参数按【键名字母序】签名，不可改。
        """
        items = [(k, v) for k, v in sorted(params.items()) if v is not None]
        return urllib.parse.urlencode(items, quote_via=urllib.parse.quote)

    def _sign(self, qs: str) -> str:
        return hmac.new(
            self.api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _sync_time(self) -> None:
        """用服务器时间校准本地时钟偏移，只在首次需要时执行一次。"""
        if self._time_offset_ms is not None:
            return
        ts = self._public_request("/fapi/v1/time")["serverTime"]
        self._time_offset_ms = int(ts) - int(time.time() * 1000)

    def _request(self, method: str, path: str, params: dict | None = None,
                 signed: bool = False) -> dict:
        """发请求。

        参数位置遵循 Binance 约定：
        - GET：参数进 URL 查询串
        - POST / DELETE：参数进请求体（application/x-www-form-urlencoded），
          签名同样基于该 body 串
        """
        params = dict(params or {})
        headers = dict(self.session.headers)
        body: str | None = None

        if signed:
            self._sync_time()
            params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            params["recvWindow"] = self.recv_window
            qs = self._query_string(params)
            qs += f"&signature={self._sign(qs)}"
            if method == "GET":
                url = f"{self.base_url}{path}?{qs}"
            else:
                url = f"{self.base_url}{path}"
                body = qs
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            url = f"{self.base_url}{path}"
            if params:
                url += f"?{self._query_string(params)}"

        req = requests.Request(method, url, headers=headers, data=body)
        prepared = self.session.prepare_request(req)
        try:
            resp = self.session.send(prepared, timeout=self.timeout)
        except requests.RequestException as e:
            # 网络层错误（连接重置/超时/断连等）统一包装，调用方可优雅降级
            raise BinanceFuturesError(f"[network] {path} {e}") from e
        if resp.status_code >= 400:
            raise BinanceFuturesError(
                f"[{resp.status_code}] {path} {resp.text[:300]}"
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise BinanceFuturesError(f"[parse] {path} 非JSON响应: {resp.text[:200]}") from e
        # 【2026-12-24 修复】binance 部分端点（如 DELETE /fapi/v1/algoOrder 撤条件单）
        # 成功返回 {"code": "200", "msg": "success"}，code 是字符串而非 200。
        # 旧写法 `!= 200` 把成功当异常抛出 → 撤保护止损被判失败 → 本轮不挂新单，
        # 下一轮撤单返回 -2013 再重挂，止损单每 2 分钟抖动、期间裸奔。
        # 统一按字符串比较（200 / "200" 都算成功）。
        if (isinstance(data, dict) and data.get("code") is not None
                and str(data["code"]) != "200"):
            raise BinanceFuturesError(f"[{data.get('code')}] {data.get('msg')}")
        return data

    def _public_request(self, path: str, params: dict | None = None) -> dict:
        return self._request("GET", path, params, signed=False)

    # ───────────────────────── 行情与账户 ─────────────────────────
    def ping(self) -> bool:
        try:
            self._public_request("/fapi/v1/ping")
            return True
        except Exception:
            return False

    def get_price(self, symbol: str) -> float:
        data = self._public_request("/fapi/v1/ticker/price", {"symbol": symbol})
        return float(data["price"])

    def get_exchange_info(self, symbol: str) -> dict:
        """返回 symbol 的过滤规则（缓存）。

        ⚠️ 不能依赖 /fapi/v1/exchangeInfo 的 symbol 过滤（2026-10-11 实测）：该端点
        会忽略 symbol 参数、恒返回全量合约，且 symbols[0] 是 BTCUSDT。原实现直接取
        symbols[0]，于是**所有合约都套用了 BTCUSDT 的 stepSize/tickSize** —— 例如
        STRKUSDT 真实 step=0.1（quantityPrecision=1），却被当成 BTC 的 0.001，算出
        数量 531.914（3 位小数）后被币安以 -1111「Precision is over the maximum」
        拒单。改为一次性缓存全量映射后按 symbol 精确取名，端点是否过滤都不影响结果。
        """
        if symbol not in self._exchange_info:
            if not self._exchange_all:
                data = self._public_request("/fapi/v1/exchangeInfo")
                self._exchange_all = {s.get("symbol"): s for s in data.get("symbols", [])}
            sym = self._exchange_all.get(symbol)
            if sym is None:
                raise BinanceFuturesError(f"exchangeInfo 无此合约: {symbol}")
            filters = {f["filterType"]: f for f in sym["filters"]}
            info = {
                "quantity_precision": sym.get("quantityPrecision", 8),
                "price_precision": sym.get("pricePrecision", 8),
                "min_qty": float(filters.get("LOT_SIZE", {}).get("minQty", 0) or 0),
                "step_size": float(filters.get("LOT_SIZE", {}).get("stepSize", 1) or 1),
                "tick_size": float(filters.get("PRICE_FILTER", {}).get("tickSize", 1) or 1),
                "min_notional": float(filters.get("MIN_NOTIONAL", {}).get("notional", 0) or 0),
            }
            self._exchange_info[symbol] = info
        return self._exchange_info[symbol]

    def get_account(self) -> dict:
        return self._request("GET", "/fapi/v2/account", signed=True)

    def get_balance(self, asset: str = "USDT") -> float:
        """子账户**可用**余额（USDT）—— 开仓前保证金校验用这个。

        ⚠️ 2026-11-02：原实现返回 walletBalance（钱包余额，含被持仓占用的
        保证金），实测 wallet 2789 而可用仅 1107，余额校验会高估 2.5 倍 →
        信号被放行后由交易所拒绝。改用 availableBalance。
        """
        account = self.get_account()
        for b in account.get("assets", []):
            if b["asset"] == asset:
                return float(b.get("availableBalance", 0))
        return 0.0

    def get_equity(self, asset: str = "USDT") -> float:
        """子账户**总权益**（USDT）= marginBalance（钱包余额 + 未实现盈亏）。

        用于风控硬顶换算（单笔亏损 ≤ 权益 × N%）。与 get_balance 的区别：
        equity 是账户净值，不因持仓占用保证金而减少；availableBalance 才是
        当前能动的钱。两者不可互换。
        """
        account = self.get_account()
        for b in account.get("assets", []):
            if b["asset"] == asset:
                return float(b.get("marginBalance", 0))
        return 0.0

    def get_position_risk(self, symbol: str | None = None) -> list[dict]:
        params = {"symbol": symbol} if symbol else None
        return self._request("GET", "/fapi/v2/positionRisk", params=params, signed=True)

    def get_position_amt(self, symbol: str) -> float:
        """当前持仓数量（含符号，负数为空单）。"""
        for p in self.get_position_risk(symbol):
            if p.get("symbol") == symbol:
                return float(p.get("positionAmt", 0))
        return 0.0

    def get_income(self, symbol: str | None = None,
                   start_ms: int | None = None, end_ms: int | None = None,
                   limit: int = 500) -> list[dict]:
        """已实现收益流水（USER_DATA /fapi/v1/income）。

        incomeType: REALIZED_PNL（平仓盈亏）、COMMISSION（手续费）等。
        用于实盘胜率对账：按 symbol + 时间窗拉取已平仓的盈亏与手续费。
        """
        params: dict = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if start_ms:
            params["startTime"] = start_ms
        if end_ms:
            params["endTime"] = end_ms
        return self._request("GET", "/fapi/v1/income", params=params, signed=True)

    def get_position_mode(self) -> str:
        """双开模式检测：dual=双向持仓，oneway=单向持仓。"""
        if self._position_mode is None:
            data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
            self._position_mode = "dual" if data.get("dualSidePosition") else "oneway"
        return self._position_mode

    # ───────────────────────── 交易操作 ─────────────────────────
    def set_leverage(self, symbol: str, leverage: int) -> dict:
        return self._request("POST", "/fapi/v1/leverage",
                             {"symbol": symbol, "leverage": int(leverage)}, signed=True)

    def place_order(
        self,
        symbol: str,
        side: str,  # BUY / SELL
        order_type: str,  # LIMIT / MARKET / STOP_MARKET / TAKE_PROFIT_MARKET / TRAILING_STOP_MARKET
        quantity: float | None = None,
        price: float | None = None,
        time_in_force: str = "GTC",
        reduce_only: bool = False,
        close_position: bool = False,
        stop_price: float | None = None,
        position_side: str | None = None,
        new_client_order_id: str | None = None,
        callback_rate: float | None = None,
    ) -> dict:
        """下单（自动规整数量/价格精度）。

        Args:
            symbol: 合约代码，如 BTCUSDT
            side: BUY / SELL（开多 BUY、开空 SELL；平仓单用相反方向）
            order_type: LIMIT / MARKET / STOP_MARKET / TAKE_PROFIT_MARKET / TRAILING_STOP_MARKET
            quantity: 数量（必填，除非 close_position=True）
            price: 限价单价格
            time_in_force: GTC / IOC / FOK / POST_ONLY
            reduce_only: 只减仓
            close_position: 全部平仓（用于止损止盈单）
            stop_price: 触发价（STOP_MARKET / TAKE_PROFIT_MARKET 必填）
            position_side: 双向持仓模式下的持仓方向（LONG/SHORT）。单向模式传 None。
                          平仓单方向与开仓相反：平多=SELL+LONG，平空=BUY+SHORT。
            callback_rate: 跟踪止盈回调比例（TRAILING_STOP_MARKET 必填，单位 %，如 3.0 = 3%）
        """
        info = self.get_exchange_info(symbol)
        params: dict[str, Any] = {"symbol": symbol, "side": side, "type": order_type}

        # 双向持仓模式必须显式指定 positionSide（单向模式不可传）
        dual_mode = self.get_position_mode() == "dual"
        if dual_mode:
            if not position_side:
                raise BinanceFuturesError(
                    "双向持仓模式下必须显式指定 position_side（LONG/SHORT）"
                )
            params["positionSide"] = position_side

        if close_position:
            params["closePosition"] = "true"
        elif quantity is not None:
            params["quantity"] = _round_down_to_step(float(quantity), info["step_size"])

        if order_type in ("LIMIT", "STOP", "TAKE_PROFIT", "STOP_MARKET", "TAKE_PROFIT_MARKET"):
            if stop_price is not None:
                params["stopPrice"] = _round_price_to_tick(float(stop_price), info["tick_size"])
            if order_type == "LIMIT":
                params["price"] = _round_price_to_tick(float(price), info["tick_size"])
                params["timeInForce"] = time_in_force

        if order_type == "TRAILING_STOP_MARKET":
            if callback_rate is None:
                raise BinanceFuturesError("TRAILING_STOP_MARKET 必须传 callback_rate（%）")
            params["callbackRate"] = f"{callback_rate:.1f}"
            params["workingType"] = "CONTRACT_PRICE"  # 用合约价格触发（非标记价格）

        # 【2026-12-27 P0】双向持仓模式币安不接受 reduceOnly（-1106
        # "Parameter 'reduceonly' sent when not required."）；positionSide 已限定
        # 平仓方向，此处防御性丢弃，避免任何调用方再触发同类拒单。
        if reduce_only and not dual_mode:
            params["reduceOnly"] = "true"
        if new_client_order_id:
            params["newClientOrderId"] = new_client_order_id

        return self._request("POST", "/fapi/v1/order", params, signed=True)

    def cancel_order(self, symbol: str, order_id: int | str) -> dict:
        return self._request("DELETE", "/fapi/v1/order",
                             {"symbol": symbol, "orderId": order_id}, signed=True)

    # ─────────────────────── Algo Order API（条件单）───────────────────────
    # 背景（2026-10-12 实盘复现 + 官方确认）：
    # 2025-12-09 起币安把所有条件单（STOP/STOP_MARKET/TAKE_PROFIT/
    # TRAILING_STOP_MARKET）从经典 /fapi/v1/order 迁移到 Algo Service——
    # 旧端点返回 -4120 "Please use the Algo Order API endpoints instead."。
    # 正确端点是 **POST/DELETE /fapi/v1/algoOrder**（官方文档
    # developers.binance.com/docs/derivatives/usds-margined-futures/trade/
    # rest-api/New-Algo-Order）。⚠️ 不是 /fapi/v1/algo/order（404，本机曾误用）。
    # 要点：必带 algoType=CONDITIONAL；触发价字段是 triggerPrice（非 stopPrice）；
    # 标识是 clientAlgoId（非 newClientOrderId）；TRAILING_STOP_MARKET 不支持
    # closePosition（必须 quantity + activatePrice + callbackRate）。
    def place_algo_order(
        self,
        symbol: str,
        side: str,  # BUY / SELL
        order_type: str,  # STOP_MARKET / TAKE_PROFIT_MARKET / TRAILING_STOP_MARKET
        quantity: float | None = None,
        stop_price: float | None = None,
        close_position: bool = False,
        position_side: str | None = None,
        callback_rate: float | None = None,
        activation_price: float | None = None,
        new_client_order_id: str | None = None,
        working_type: str = "CONTRACT_PRICE",
    ) -> dict:
        """通过 Algo Order API 挂条件单（closePosition 与 quantity 二选一）。

        STOP_MARKET / TAKE_PROFIT_MARKET 可用 closePosition=true（Close-All）；
        TRAILING_STOP_MARKET 不支持 closePosition，必须传 quantity。

        响应含 algoId / clientAlgoId / algoStatus；挂出的条件单触发后才是普通订单。
        """
        info = self.get_exchange_info(symbol)
        params: dict[str, Any] = {"algoType": "CONDITIONAL",
                                  "symbol": symbol, "side": side, "type": order_type}
        # 双向持仓模式必须显式指定 positionSide（单向模式不可传）
        if self.get_position_mode() == "dual":
            if not position_side:
                raise BinanceFuturesError("双向持仓模式下必须显式指定 position_side")
            params["positionSide"] = position_side
        if close_position:
            params["closePosition"] = "true"
        elif quantity is not None:
            params["quantity"] = _round_down_to_step(float(quantity), info["step_size"])
        if order_type in ("STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT"):
            if stop_price is not None:
                params["triggerPrice"] = _round_price_to_tick(float(stop_price), info["tick_size"])
        if order_type == "TRAILING_STOP_MARKET":
            if callback_rate is None:
                raise BinanceFuturesError("TRAILING_STOP_MARKET 必须传 callback_rate（%）")
            params["callbackRate"] = f"{callback_rate:.1f}"
            if activation_price is not None:
                # 激活价：价格达到该值后跟踪止盈才生效。用于「涨过入场价 X% 后才开始
                # 跟踪」，避免入场后 3% 回调就把跟踪止盈打掉（2026-10-13 原生 TR 启用）。
                params["activationPrice"] = _round_price_to_tick(
                    float(activation_price), info["tick_size"])
        if working_type:
            params["workingType"] = working_type
        if new_client_order_id:
            params["clientAlgoId"] = new_client_order_id
        return self._request("POST", "/fapi/v1/algoOrder", params, signed=True)

    def cancel_algo_order(self, algo_id: int | str | None = None,
                          client_algo_id: str | None = None) -> dict:
        """按 algoId 或 clientAlgoId 撤销条件单（DELETE /fapi/v1/algoOrder）。

        ⚠️ **只传其中一个**（algoId 优先）：两个同时传可能被判参数冲突而整单失败。
        撤单失败却继续挂新单，是 2026-10-12 DOSUSDT 裸奔事故的放大器——旧止损未撤时
        新 closePosition 单会 -4130 冲突；调用方必须把「撤失败」当作分支终止条件
        （见 execute_gainers_v2._ensure_protective）。
        """
        if not algo_id and not client_algo_id:
            raise BinanceFuturesError("cancel_algo_order 需要 algoId 或 clientAlgoId 至少一个")
        params: dict[str, Any] = {"algoId": algo_id} if algo_id else {"clientAlgoId": client_algo_id}
        return self._request("DELETE", "/fapi/v1/algoOrder", params, signed=True)

    def get_open_orders(self, symbol: str | None = None) -> list[dict]:
        params = {"symbol": symbol} if symbol else None
        return self._request("GET", "/fapi/v1/openOrders", params=params, signed=True)

    def get_order(self, symbol: str, order_id: int | str) -> dict:
        """按 orderId 查单笔订单（含 avgPrice / executedQty / status）。

        MARKET 单的 POST ACK 里 avgPrice 常为 0，需回查本接口拿真实成交均价与成交量。
        """
        return self._request("GET", "/fapi/v1/order",
                             {"symbol": symbol, "orderId": order_id}, signed=True)

    def get_user_trades(self, symbol: str, order_id: int | str | None = None,
                        start_ms: int | None = None, limit: int = 500) -> list[dict]:
        """成交明细（USER_DATA /fapi/v1/userTrades），可按 orderId 精确过滤。

        每条含 realizedPnl / commission / price / qty。用于把盈亏**精确定位到本笔订单**，
        避免 get_income(symbol) 把同币的手动单一起算进来（污染复验口径）。
        """
        params: dict = {"symbol": symbol, "limit": limit}
        if order_id is not None:
            params["orderId"] = order_id
        if start_ms:
            params["startTime"] = start_ms
        return self._request("GET", "/fapi/v1/userTrades", params=params, signed=True)

    # ───────────────────────── 组合下单辅助 ─────────────────────────
    def place_trailing_stop(
        self,
        symbol: str,
        direction: str,  # long / short
        callback_rate: float,  # 回调比例 %，如 3.0 = 3%
        quantity: float | None = None,
        activation_price: float | None = None,
    ) -> dict:
        """挂跟踪止盈平仓单（TRAILING_STOP_MARKET，走 Algo Order API）。

        跟踪逻辑：做多时价格创新高后回落 callback_rate% 触发平仓；
                  做空时价格创新低后反弹 callback_rate% 触发平仓。

        ⚠️ 2025-12-09 起币安条件单全量走 /fapi/v1/algoOrder（普通接口 -4120）；
        TRAILING_STOP_MARKET **不支持 closePosition**（-4136 / 官方文档），
        必须传 quantity（配合 positionSide + 反向 side 表达平仓）。
        ⚠️ 2026-10-13 修正：本方法此前默认 close_position=True 传给 place_algo_order，
        而 place_algo_order 里 closePosition 分支优先于 quantity → 实际发出的仍是
        closePosition=true（会被 -4136 拒）。因 2026-10-12 起原生 TR 未启用（死代码）
        从未暴露；现启用原生 TR 必须先保证 close_position=False 走 quantity 分支。

        activation_price：价格达到该值后跟踪止盈才激活（否则不触发）。配合
        「涨过入场价 5% 才开始跟踪」的语义，避免入场后小幅回调打掉 TR。

        Args:
            symbol: 合约代码
            direction: long / short（持仓方向，平仓 side 与之相反）
            callback_rate: 回调比例 %（如 3.0 表示 3%）
            quantity: 平仓数量（必须传，TRAILING 不支持 closePosition）
            activation_price: 激活价（可选）；达到后才开始跟踪
        """
        if quantity is None:
            raise BinanceFuturesError(
                "TRAILING_STOP_MARKET 必须传 quantity（该类型不支持 closePosition）"
            )
        close_side = "SELL" if direction == "long" else "BUY"
        position_side = "LONG" if direction == "long" else "SHORT"
        # ⚠️ clientAlgoId 唯一（同 place_sltp）：追加毫秒后缀，避免撤旧重挂同 ID 被拒
        cid = f"trl{direction[:1]}{callback_rate:.0f}{int(time.time() * 1000) % 10 ** 7}"
        return self.place_algo_order(
            symbol=symbol, side=close_side, order_type="TRAILING_STOP_MARKET",
            quantity=quantity, position_side=position_side,
            callback_rate=callback_rate, activation_price=activation_price,
            new_client_order_id=cid, close_position=False,
        )

    def open_position(
        self,
        symbol: str,
        direction: str,  # long / short
        notional_usdt: float,
        entry_price: float | None = None,
        leverage: int = 5,
        stop_loss_pct: float = 0.0,
        stop_price: float | None = None,
        take_profit_pct: float = 0.0,
        trailing_stop_pct: float = 0.0,
        trailing_activation_pct: float = 0.0,
    ) -> dict:
        """开仓（做多/做空）。

        - direction=long  -> BUY（position_side=LONG）
        - direction=short -> SELL（position_side=SHORT）
        - entry_price 为空时用市价单，否则用限价单挂在进场价
        - 自动设置杠杆；可选附带固定止损/止盈/跟踪止盈
        - stop_price：初始止损直传触发价（如 EMA 初始止损线）——与 stop_loss_pct
          推导值取**更紧者**（多单 max / 空单 min），保证 pct 风险帽不被突破；
          只传 pct 不传线时行为不变
        - 传入的止损、跟踪止盈、止盈**全部挂出**（互不排斥）：固定止损走
          STOP_MARKET(closePosition)，跟踪止盈走 TRAILING_STOP_MARKET
          （quantity + 可选 activation_price，TR 不支持 closePosition）
        - trailing_activation_pct：跟踪止盈激活价 = 入场价 × (1±pct/100)
          （2026-10-13 原生 TR 重启：涨过入场价 5% 后才开始跟踪，避免入场后
          小幅回调打掉 TR，同时让交易所侧即时接住闪崩——软件 _trail_check
          轮询式 TR 对 5 分钟级崩盘无能为力）
        """
        side = "BUY" if direction == "long" else "SELL"
        position_side = "LONG" if direction == "long" else "SHORT"
        self.set_leverage(symbol, leverage)

        info = self.get_exchange_info(symbol)
        cur: float | None = None
        if entry_price is not None:
            price = _round_price_to_tick(entry_price, info["tick_size"])
            qty = _round_down_to_step(notional_usdt / price, info["step_size"])
            order_type, order_price = "LIMIT", price
        else:
            # 市价单：先查最新价估算数量（无法用 notional 参数，只能按现价换算）
            cur = self.get_price(symbol)
            qty = _round_down_to_step(notional_usdt / cur, info["step_size"])
            order_type, order_price = "MARKET", None

        if qty <= 0:
            raise BinanceFuturesError(
                f"计算下单数量为 0（notional={notional_usdt}, price={order_price or cur}）"
            )

        result = self.place_order(
            symbol=symbol, side=side, order_type=order_type,
            quantity=qty, price=order_price, position_side=position_side,
        )
        result["_qty"] = qty
        result["_price"] = order_price or cur
        entry_used = order_price or cur

        # ⚠️ 市价单真实成交价/量可能偏离下单前 ticker（暴涨币滑点大，BTWUSDT 2026-10-14
        # 实测 ticker 2.4763 → 成交 2.6029，+5.1%）：回查成交均价 + 真实成交量，
        # 作为保护单基准价和 TR 平仓数量（关键！TRAILING_STOP_MARKET 不支持 closePosition，
        # 必须按 quantity 平仓；用下单前估算 qty 会导致平仓后残留 dust 持仓，
        # 2026-10-27 实盘复现：4 笔平仓后残留 dust → account_positions 算满仓 →
        # max_positions 跳过 16 个 LIVE 信号持续 31 小时）。
        # ⚠️ 2026-11-13（-4509 修复）：限价单也必须回查成交——LIMIT 挂出后通常**尚未成交**，
        #    executedQty=0 时交易所没有持仓，GTE 条件的 algo 保护单必被
        #    -4509「TIF GTE can only be used with open positions」拒绝。此时不能当成
        #    保护单失败去回滚（敞口为 0，回滚毫无意义且会让策略长期停摆），而是标记
        #    _unfilled 直接返回，止损由成交后的状态机补挂
        #    （execute_gainers_v2._process_limit_entries → _ensure_fill_stop）。
        entry_for_protect = entry_used
        qty_for_protect = qty  # 默认下单前估算量，回查成交后用真实量覆盖
        if result.get("orderId"):
            try:
                fo = self.get_order(symbol, result["orderId"])
                avg_fill = float(fo.get("avgPrice") or 0)
                exec_qty = float(fo.get("executedQty") or 0)
                result["_status"] = str(fo.get("status") or "")
                if order_type == "LIMIT" and exec_qty <= 0:
                    result["_unfilled"] = True  # 未成交：无持仓，不挂保护单
                    return result
                if avg_fill > 0:
                    entry_for_protect = avg_fill
                if exec_qty > 0:
                    qty_for_protect = exec_qty
                    result["_qty"] = exec_qty  # 同步更新 result 里的成交量
            except Exception as e:  # noqa: BLE001  best-effort 回查，失败不阻断开仓
                print(f"  [warn] {symbol} 回查成交明细失败，保护单用下单前估值: {e}")

        # 保护性平仓单：固定止损 / 跟踪止盈 / 固定止盈 —— 三者**相互独立、全部挂出**。
        # ⚠️ 2026-10-12 防裸奔：任一保护单失败**不得静默**——失败信息汇总到
        #    result["_protective_error"]（不抛出，由调用方决定回滚/告警），
        #    禁止「开仓成功但无保护单」裸奔落地。
        p_errs: list[str] = []
        if stop_loss_pct and stop_loss_pct > 0:
            try:
                # stop_price 与 pct 推导取更紧者（多单 max / 空单 min）：
                # EMA 初始线比硬止损更紧才生效，硬止损作为风险帽始终兜底
                trig = None
                if stop_price is not None:
                    cap = (entry_for_protect * (1 - stop_loss_pct / 100)
                           if direction == "long"
                           else entry_for_protect * (1 + stop_loss_pct / 100))
                    trig = (max(float(stop_price), cap) if direction == "long"
                            else min(float(stop_price), cap))
                    # 价格瞬移防护（get_price 守卫与成交之间跳空）：触发价落到入场价
                    # 错误一侧会成交即触发市价卖出 → 回退 pct 推导
                    if ((direction == "long" and trig >= entry_for_protect)
                            or (direction == "short" and trig <= entry_for_protect)):
                        trig = None
                sl = self.place_sltp(symbol, direction, entry_for_protect, stop_loss_pct,
                                     is_stop=True, stop_price=trig)
                result["_stop_loss"] = sl
            except BinanceFuturesError as e:
                result["_stop_loss"] = {"error": str(e)}
                p_errs.append(f"stop_loss: {e}")
        if trailing_stop_pct and trailing_stop_pct > 0:
            try:
                act = None
                if trailing_activation_pct and trailing_activation_pct > 0:
                    act = entry_for_protect * (1 + trailing_activation_pct / 100) \
                        if direction == "long" \
                        else entry_for_protect * (1 - trailing_activation_pct / 100)
                trl = self.place_trailing_stop(symbol, direction, trailing_stop_pct,
                                               quantity=qty_for_protect, activation_price=act)
                result["_trailing_stop"] = trl
            except BinanceFuturesError as e:
                result["_trailing_stop"] = {"error": str(e)}
                p_errs.append(f"trailing_stop: {e}")
        if take_profit_pct and take_profit_pct > 0:
            try:
                tp = self.place_sltp(symbol, direction, entry_for_protect, take_profit_pct,
                                     is_stop=False)
                result["_take_profit"] = tp
            except BinanceFuturesError as e:
                result["_take_profit"] = {"error": str(e)}
                p_errs.append(f"take_profit: {e}")
        if p_errs:
            result["_protective_error"] = "; ".join(p_errs)
        # 限价单未成交兜底：若上面回查失败仍走到这里，-4509 就是「交易所无持仓」的
        # 等价信号（未成交 → 没有仓位可挂 GTE 条件单），同样交给成交后补挂。
        if order_type == "LIMIT" and "-4509" in (result.get("_protective_error") or ""):
            result["_unfilled"] = True
            result.pop("_protective_error", None)
            result.pop("_stop_loss", None)

        return result

    def place_sltp(
        self,
        symbol: str,
        direction: str,  # long / short（持仓方向）
        entry_price: float,
        pct: float,
        is_stop: bool,  # True=止损(STOP_MARKET 全平) / False=止盈(TAKE_PROFIT_MARKET 全平)
        stop_price: float | None = None,  # 直传触发价（覆盖 pct 推导；浮盈保本止损可高于入场价）
    ) -> dict:
        """挂止损/止盈平仓单（closePosition 全平，方向与开仓相反）。

        ⚠️ 必须用 closePosition=true（Close-All），**不要传 quantity**（2026-10-12）：
        按数量的 reduce-only 条件单（closePosition=false）虽然同样能平仓，但币安 App/Web
        的「仓位」行只认 Close-All 型条件单来填充「止损价/止盈价」列 —— 数量型只出现在
        「当前委托 → 条件委托」里，仓位页显示「--」，误判为没有止损（WUSDT id=5 实盘复现）。
        另 closePosition 会自动跟随仓位实际数量，不会因仓位变动而残留旧数量。

        价格方向（相对进场价，未传 stop_price 时按 pct 推导）：
        - 空单止损：进场价上方 pct%，平空 → BUY + SHORT
        - 空单止盈：进场价下方 pct%，平空 → BUY + SHORT
        - 多单止损：进场价下方 pct%，平多 → SELL + LONG
        - 多单止盈：进场价上方 pct%，平多 → SELL + LONG

        ⚠️ 2025-12-09 起币安条件单全量走 /fapi/v1/algoOrder（普通接口 -4120），
        本方法直接走 Algo Order API，固定 closePosition=true（Close-All）。

        ⚠️ stop_price 直传：pct 推导只能把止损挂在入场价一侧（多单下方/空单上方），
        浮盈保本止损要挂在**入场价上方**（多单，覆盖成本后净保本），必须直传触发价。
        """
        info = self.get_exchange_info(symbol)
        # 平仓 side 与开仓相反
        close_side = "BUY" if direction == "short" else "SELL"
        position_side = "SHORT" if direction == "short" else "LONG"
        # 止损在亏损方向（反向），止盈在盈利方向（同向于价格对你不利/有利）
        if is_stop:
            trigger_price = entry_price * (1 + pct / 100) if direction == "short" else entry_price * (1 - pct / 100)
            order_type = "STOP_MARKET"
        else:
            trigger_price = entry_price * (1 - pct / 100) if direction == "short" else entry_price * (1 + pct / 100)
            order_type = "TAKE_PROFIT_MARKET"
        if stop_price is not None:
            trigger_price = float(stop_price)  # 直传触发价优先（浮盈保本止损）

        trigger_price = _round_price_to_tick(trigger_price, info["tick_size"])
        tag = "sl" if is_stop else "tp"
        # ⚠️ clientAlgoId 必须唯一（2026-10-12 DOSUSDT 裸奔事故修正）：原实现
        # f"{tag}{direction[:1]}{int(trigger_price)}" 对低价币 int(trigger_price) 恒为 0
        # （DOSUSDT 首挂 0.3799 与浮盈保本重挂 0.4227 都 → "sll0"），撤旧单后重挂
        # **同一个 ID**，可能被币安判重拒绝 → 新止损挂不上而旧止损已撤 = 裸奔。
        # 追加毫秒后缀保证每次挂单 ID 唯一（长度 11 位，远小于上限 36）。
        cid = f"{tag}{direction[:1]}{int(trigger_price)}{int(time.time() * 1000) % 10 ** 7}"
        return self.place_algo_order(
            symbol=symbol, side=close_side, order_type=order_type,
            stop_price=trigger_price,
            close_position=True,  # Close-All：仓位页「止损/止盈价」列可见 + 自动跟随仓位数量
            position_side=position_side,
            new_client_order_id=cid,
        )
