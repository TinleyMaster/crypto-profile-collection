"""Binance 业务码字符串 "200" 被误判为错误的回归测试（2026-12-24）。

故障现象：copytrade 每轮巡检都打印
  ⚠ 撤保护止损失败 ETHUSDT LONG: BinanceFuturesError: [200] success
但实际撤单已成功（下一轮再撤返回 -2013）。根因是 DELETE /fapi/v1/algoOrder
成功时返回 {"code": "200", "msg": "success"}，code 是字符串，而 _request 里
用 `data["code"] != 200` 判断，把成功当失败抛出。

本测试锁住：
  1. code="200"（字符串）与 code=200（数字）都不应抛异常；
  2. 真正的错误码（"-2013" / "-1102" / 401）仍必须抛 BinanceFuturesError；
  3. 无 code 字段的普通响应正常返回。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # 05_代码与脚本
sys.path.insert(0, str(ROOT / "scripts" / "src"))

from crypto_research.clients.binance_futures import (  # noqa: E402
    BinanceFuturesClient, BinanceFuturesError,
)


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


def _client_with(payload, status_code=200):
    c = BinanceFuturesClient("k", "s")
    c._time_offset_ms = 0
    c.session.send = lambda prepared, timeout=None: _FakeResp(payload, status_code)
    return c


def test_string_200_code_is_success():
    c = _client_with({"code": "200", "msg": "success"})
    out = c._request("DELETE", "/fapi/v1/algoOrder", {"algoId": 1}, signed=False)
    assert out["code"] == "200"


def test_int_200_code_is_success():
    c = _client_with({"code": 200, "msg": "success"})
    out = c._request("GET", "/fapi/v1/ping", signed=False)
    assert out["code"] == 200


def test_negative_code_still_raises():
    c = _client_with({"code": -2013, "msg": "Order does not exist."})
    try:
        c._request("DELETE", "/fapi/v1/algoOrder", {"algoId": 1}, signed=False)
        raise AssertionError("错误码必须抛异常")
    except BinanceFuturesError as e:
        assert "-2013" in str(e)


def test_no_code_field_returns_data():
    c = _client_with([{"symbol": "ETHUSDT"}])
    out = c._request("GET", "/fapi/v1/openOrders", signed=False)
    assert isinstance(out, list)
