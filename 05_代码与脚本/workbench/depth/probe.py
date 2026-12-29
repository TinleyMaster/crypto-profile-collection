#!/usr/bin/env python3
"""刀 0 · 生产出口 IP 只读探针闸门（CCKLINE-DEPTH-20261229）。

在**容器内**实测各免费公开 API 的可达性/档位/限频，用于部署后确认生产服务器 IP
是否被交易所地区限制或限频，从而决定「换所 / 降所数 / 标注覆盖」。

只读公开 GET/POST(info)，不写库、不接交易、无 key、无代理依赖。
CLI:
    python depth/probe.py --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_TIMEOUT = 12.0
DEFAULT_RETRIES = 2
MAX_BYTES = 8_000_000
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
# 全量排行榜 ≈ 40.5MB / 30s，禁止整包下载；流式前缀只取 TopN
_ROW_RE = re.compile(r'"ethAddress"\s*:\s*"(0x[0-9a-fA-F]{40})"\s*,\s*"accountValue"\s*:\s*"([0-9.]+)"')
UA = "Mozilla/5.0 (compatible; cckline-depth-probe/1.0)"


def fetch_top_addresses(n: int = 200, timeout: float = 20.0) -> tuple[list[dict], int]:
    """流式读取 Hyperliquid 公开排行榜前 N 个地址，读够即断连（≈200KB / 2.4s）。

    返回 (rows, bytes_read)；每行为 {address, account_value}。
    """
    rows: list[dict] = []
    buf = ""
    got = 0
    with urllib.request.urlopen(
        urllib.request.Request(LEADERBOARD_URL, headers={"User-Agent": UA}),
        timeout=timeout,
    ) as r:
        while len(rows) < n:
            chunk = r.read(32768)
            if not chunk:
                break
            got += len(chunk)
            buf += chunk.decode("utf-8", "replace")
            for m in _ROW_RE.finditer(buf):
                rows.append({"address": m.group(1), "account_value": float(m.group(2))})
                if len(rows) >= n:
                    break
            tail = buf.rfind('"ethAddress"')
            buf = buf[max(0, tail - 80):] if tail != -1 else ""
    return rows, got

# 主源：Bybit / OKX / Hyperliquid（Binance 共享出口权重高，仅作可选补充）
PRIMARY_EXCHANGES = ("bybit", "okx", "hyperliquid")

TARGETS = [
    {"name": "bybit_linear_depth", "exchange": "bybit", "kind": "depth",
     "url": "https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=1000",
     "expect_levels": 1000},
    {"name": "okx_swap_books", "exchange": "okx", "kind": "depth",
     "url": "https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=400",
     "expect_levels": 400},
    {"name": "binance_fapi_depth", "exchange": "binance", "kind": "depth",
     "url": "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000",
     "expect_levels": 1000},
    {"name": "hyperliquid_l2Book", "exchange": "hyperliquid", "kind": "depth",
     "url": "https://api.hyperliquid.xyz/info",
     "body": {"type": "l2Book", "coin": "BTC"}, "expect_levels": 20},
    {"name": "okx_filled_liquidations", "exchange": "okx", "kind": "liquidation_filled",
     "url": "https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&instFamily=BTC-USDT&state=filled&limit=100"},
    {"name": "hyperliquid_metaAndAssetCtxs", "exchange": "hyperliquid", "kind": "meta",
     "url": "https://api.hyperliquid.xyz/info", "body": {"type": "metaAndAssetCtxs"}},
    {"name": "hyperliquid_leaderboard_stream", "exchange": "hyperliquid", "kind": "whale_pool",
     "url": LEADERBOARD_URL, "stream_rows": 20},
]


def _exit_ip(timeout: float = 5.0) -> str | None:
    """可选：读取容器实际出口 IP（ipify 免费公开服务；失败不影响探针）。"""
    try:
        req = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read(64).decode("ascii", "replace").strip()
            return txt or None
    except Exception:
        return None


def _extract_levels(target: dict, data) -> int | None:
    kind = target.get("kind")
    if kind == "depth":
        if target["exchange"] == "bybit":
            res = (data or {}).get("result") or {}
            return min(len(res.get("a") or []), len(res.get("b") or [])) or None
        if target["exchange"] == "okx":
            arr = (data or {}).get("data") or []
            if not arr:
                return None
            return min(len(arr[0].get("asks") or []), len(arr[0].get("bids") or [])) or None
        if isinstance(data, dict):
            if isinstance(data.get("levels"), list) and len(data["levels"]) >= 2:
                return min(len(data["levels"][0] or []), len(data["levels"][1] or [])) or None
            return min(len(data.get("asks") or []), len(data.get("bids") or [])) or None
    elif kind == "liquidation_filled":
        arr = (data or {}).get("data") or []
        return sum(len(x.get("details") or []) for x in arr if isinstance(x, dict)) or None
    elif kind == "whale_pool":
        rows = data.get("leaderboardRows") if isinstance(data, dict) else data
        return len(rows or []) or None
    return None


def probe_one(target: dict, timeout: float = DEFAULT_TIMEOUT,
              retries: int = DEFAULT_RETRIES) -> dict:
    """单次探测（含瞬时 WAF 抖动重试）；任何异常归一化为 ok=False。"""
    last_err = "unknown"
    for attempt in range(max(1, retries)):
        started = time.monotonic()
        if target.get("stream_rows"):
            try:
                rows, got = fetch_top_addresses(target["stream_rows"], timeout=timeout)
                return {
                    "name": target["name"], "exchange": target["exchange"],
                    "kind": target["kind"], "ok": len(rows) >= target["stream_rows"],
                    "http_status": 200, "latency_ms": int((time.monotonic() - started) * 1000),
                    "levels": len(rows), "expect_levels": target["stream_rows"],
                    "bytes_read": got, "rate_limit_headers": {}, "error": None,
                }
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {str(e)[:120]}"
                if attempt + 1 < retries:
                    time.sleep(0.5 * (attempt + 1))
                continue
        body = target.get("body")
        headers = {"User-Agent": UA, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(
                target["url"],
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                headers=headers,
                method="POST" if body is not None else "GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(MAX_BYTES)
                latency_ms = int((time.monotonic() - started) * 1000)
                data = json.loads(raw.decode("utf-8"))
                levels = _extract_levels(target, data)
                expect = target.get("expect_levels")
                # 交易所可能静默截断档位（如 Bitget limit=1000 实回 100）⇒ 按实数记录，不伪造
                ok = levels is None or expect is None or levels >= min(expect, 20)
                return {
                    "name": target["name"], "exchange": target["exchange"],
                    "kind": target["kind"], "ok": ok,
                    "http_status": resp.status, "latency_ms": latency_ms,
                    "levels": levels, "expect_levels": expect,
                    "rate_limit_headers": {
                        k: v for k, v in resp.headers.items()
                        if any(t in k.lower() for t in ("ratelimit", "used-weight", "remain-limit", "retry-after"))
                    },
                    "error": None,
                }
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read(160).decode('utf-8', 'replace')[:120]}"
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
        if attempt + 1 < retries:
            time.sleep(0.5 * (attempt + 1))
    return {
        "name": target["name"], "exchange": target["exchange"],
        "kind": target["kind"], "ok": False,
        "http_status": None, "latency_ms": None, "levels": None,
        "expect_levels": target.get("expect_levels"),
        "rate_limit_headers": {}, "error": last_err,
    }


def run_probe(timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES,
              with_ip: bool = True) -> dict:
    """按序探测全部目标并汇总覆盖率/降级结论。"""
    results = [probe_one(t, timeout=timeout, retries=retries) for t in TARGETS]
    by_exchange: dict[str, dict] = {}
    for r in results:
        ex = r["exchange"]
        slot = by_exchange.setdefault(ex, {"ok": 0, "total": 0, "kinds": []})
        slot["total"] += 1
        if r["ok"]:
            slot["ok"] += 1
            slot["kinds"].append(r["kind"])
    depth_ok = sorted({r["exchange"] for r in results if r["ok"] and r["kind"] == "depth"})
    primary_ok = [e for e in PRIMARY_EXCHANGES if e in depth_ok]
    liquidation_filled_ok = any(r["ok"] and r["kind"] == "liquidation_filled" for r in results)
    hl_positions_ok = all(
        r["ok"] for r in results
        if r["exchange"] == "hyperliquid" and r["kind"] in ("meta", "whale_pool")
    )
    if not depth_ok:
        verdict = "blocked: 所有盘口源不可达，须换所或停止采集并标注覆盖 0 所"
    elif len(primary_ok) < 2:
        verdict = f"degraded: 主源仅 {len(primary_ok)} 个可达（{','.join(primary_ok)}），盘口覆盖 {len(depth_ok)} 所，需标注"
    else:
        verdict = f"ok: 盘口覆盖 {len(depth_ok)} 所（{','.join(depth_ok)}）；本金/清算轨另见下方"
    return {
        "ok": bool(depth_ok),
        "probed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exit_ip": _exit_ip() if with_ip else None,
        "source_policy": "全免费公开 REST，轮询快照；无 key、无代理、无 WS",
        "depth_exchanges_ok": depth_ok,
        "depth_exchanges_failed": sorted({r["exchange"] for r in results
                                          if not r["ok"] and r["kind"] == "depth"}),
        "okx_filled_liquidation_ok": liquidation_filled_ok,
        "hyperliquid_position_track_ok": hl_positions_ok,
        "by_exchange": by_exchange,
        "verdict": verdict,
        "targets": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CCKLINE-DEPTH 生产出口只读探针")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    ap.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    args = ap.parse_args()
    res = run_probe(timeout=args.timeout, retries=args.retries)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"出口 IP: {res['exit_ip'] or '未获取'} · 判定: {res['verdict']}")
        for t in res["targets"]:
            flag = "OK " if t["ok"] else "FAIL"
            print(f"  [{flag}] {t['name']:32s} {t['latency_ms']}ms levels={t['levels']} err={t['error']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
