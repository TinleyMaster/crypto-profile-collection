#!/usr/bin/env python3
"""刀 1 · BTC 单点盘口深度 + 清算双轨采集器（CCKLINE-DEPTH-20261229）。

硬约束：
- 全免费公开 REST，轮询快照优先于 WebSocket；无 key、无数据商、无代理、无新服务器。
- 单所失败只标记覆盖率降级，不导致整轮采集失败（不补 0、不伪造深度）。
- 三类数据分轨入库：挂单观测 / Hyperliquid 仓位推算 / OKX 已发生强平。
- 只写新增的 5 张 biz.depth_* / biz.hl_liquidation_position 表，不触碰第四刀与存量表。

CLI（见 scripts/bin/collect_depth_snapshot.py）：
    python collect_depth_snapshot.py --probe-gate            # 盘口 + OKX 强平（先做可达性闸门）
    python collect_depth_snapshot.py --hl-only --top-n 200   # HL 大户仓位清算价（慢频）
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import psycopg as _pg
    _PG_DICT_ROW = _pg.rows.dict_row
except ImportError:  # 本地部分环境仅装 psycopg2
    _pg = None
    _PG_DICT_ROW = None
    import psycopg2  # noqa: F401

_THIS = Path(__file__).resolve()
# 本地 .../05_代码与脚本/workbench/depth/collector.py → parents[3] 为项目根；
# 容器内 bind-mount 为 /app/depth/collector.py（只有 /app、/ 两级父目录），不可硬取 parents[3]。
WORKSPACE_ROOT = next(
    (p for p in _THIS.parents if (p / "05_代码与脚本" / "scripts").is_dir()),
    _THIS.parents[min(3, len(_THIS.parents) - 1)],
)
CODE_ROOT = WORKSPACE_ROOT / "05_代码与脚本" if (WORKSPACE_ROOT / "05_代码与脚本").is_dir() else Path("/app/scripts")
UA = "Mozilla/5.0 (compatible; cckline-depth-collector/1.0)"

# OKX BTC-USDT-SWAP 合约规格（/api/v5/public/instruments）：ctVal=0.01 BTC, ctValCcy=BTC, ctMult=1
# ⇒ books 与 liquidation-orders 返回的 sz 单位是「合约张数」，1 张 = 0.01 BTC；
#   直接 px*sz 会把 USD 名义放大 100 倍，必须乘 ctVal 换算成 BTC 数量。
OKX_CT_VAL_BTC = 0.01

SYMBOL = "BTCUSDT"
BUCKET_USD = 25.0
MAX_DISTANCE_PCT = 2.0
HTTP_TIMEOUT = 10.0
HTTP_RETRIES = 2
REQUEST_GAP = 0.25
HL_ADDRESS_GAP = 0.12
MAX_BYTES = 8_000_000

# 主源在前，Binance（共享出口高权重）放最后作可选补充
DEPTH_SOURCES = [
    {"exchange": "bybit", "market_type": "perp",
     "url": "https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=1000"},
    {"exchange": "okx", "market_type": "perp",
     "url": "https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=400"},
    {"exchange": "binance", "market_type": "perp",
     "url": "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000"},
    {"exchange": "hyperliquid", "market_type": "perp",
     "url": "https://api.hyperliquid.xyz/info", "body": {"type": "l2Book", "coin": "BTC"}},
]
OKX_LIQ_URL = ("https://www.okx.com/api/v5/public/liquidation-orders"
               "?instType=SWAP&instFamily=BTC-USDT&state=filled&limit=100")
HL_INFO_URL = "https://api.hyperliquid.xyz/info"


def _db_url() -> str:
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    for p in (CODE_ROOT / "scripts" / ".env", Path("/app/scripts/.env")):
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.startswith("DATABASE_URL="):
                    return line.split("=", 1)[1].strip()
    raise RuntimeError("DATABASE_URL not set")


class Conn:
    """psycopg / psycopg2 通用的最小连接包装（上下文管理 + dict 行）。"""

    def __init__(self):
        url = _db_url()
        if _pg is not None:
            self._conn = _pg.connect(url, row_factory=_PG_DICT_ROW)
            self._dict = True
        else:
            import psycopg2
            import psycopg2.extras
            self._conn = psycopg2.connect(url)
            self._dict = False

    def execute(self, sql, params=None) -> int:
        """仅写操作；返回 rowcount（psycopg3 无 RETURNING 时为 -1）。"""
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount

    def executemany(self, sql, seq):
        with self._conn.cursor() as cur:
            cur.executemany(sql, seq)

    def fetchone(self, sql, params=None):
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if (row is not None and self._dict) else row

    def fetchall(self, sql, params=None) -> list[dict]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            return [dict(r) for r in rows] if self._dict else rows

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()


def http_json(url: str, body: dict | None = None, timeout: float = HTTP_TIMEOUT,
              retries: int = HTTP_RETRIES) -> tuple[dict, int, dict]:
    """只读公开 REST；瞬时 403/429/418 退避重试，失败抛最后异常。"""
    last = None
    for attempt in range(max(1, retries)):
        headers = {"User-Agent": UA, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                headers=headers,
                method="POST" if body is not None else "GET",
            )
            started = time.monotonic()
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read(MAX_BYTES).decode("utf-8"))
                latency = int((time.monotonic() - started) * 1000)
                rate = {k: v for k, v in r.headers.items()
                        if any(t in k.lower() for t in ("ratelimit", "used-weight", "remain-limit"))}
                return data, latency, rate
        except urllib.error.HTTPError as e:
            last = RuntimeError(f"HTTP {e.code}: {e.read(120).decode('utf-8', 'replace')[:100]}")
            if e.code in (418, 429, 503) or attempt + 1 < retries:
                time.sleep(0.6 * (attempt + 1))
        except Exception as e:  # noqa: BLE001
            last = RuntimeError(f"{type(e).__name__}: {str(e)[:100]}")
            if attempt + 1 < retries:
                time.sleep(0.4 * (attempt + 1))
    raise last or RuntimeError("http_json failed")


def parse_depth(source: dict, data: dict) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """返回 (bids, asks)，每项 (price, qty)。"""
    ex = source["exchange"]
    if ex == "bybit":
        res = (data or {}).get("result") or {}
        bids = [(float(x[0]), float(x[1])) for x in (res.get("b") or []) if len(x) >= 2]
        asks = [(float(x[0]), float(x[1])) for x in (res.get("a") or []) if len(x) >= 2]
    elif ex == "okx":
        arr = (data or {}).get("data") or []
        if not arr:
            raise ValueError("OKX books 空响应")
        # OKX sz 为合约张数，乘 ctVal(0.01 BTC) 统一换算为 BTC 数量，与 Bybit/Binance/HL 同量纲
        bids = [(float(x[0]), float(x[1]) * OKX_CT_VAL_BTC) for x in (arr[0].get("bids") or []) if len(x) >= 2]
        asks = [(float(x[0]), float(x[1]) * OKX_CT_VAL_BTC) for x in (arr[0].get("asks") or []) if len(x) >= 2]
    elif ex == "binance":
        bids = [(float(x[0]), float(x[1])) for x in (data.get("bids") or []) if len(x) >= 2]
        asks = [(float(x[0]), float(x[1])) for x in (data.get("asks") or []) if len(x) >= 2]
    elif ex == "hyperliquid":
        levels = data.get("levels") or [[], []]
        bids = [(float(x["px"]), float(x["sz"])) for x in levels[0] if x.get("px") and x.get("sz")]
        asks = [(float(x["px"]), float(x["sz"])) for x in levels[1] if x.get("px") and x.get("sz")]
    else:
        raise ValueError(f"unknown exchange {ex}")
    if not bids or not asks:
        raise ValueError(f"{ex} 盘口缺边")
    return bids, asks


def aggregate_buckets(entries: list[tuple[float, float]], mid_px: float,
                      bucket_size: float = BUCKET_USD,
                      max_dist_pct: float = MAX_DISTANCE_PCT) -> dict[float, float]:
    """按价格桶累加挂单 USD（静态存量）；超出 ±max_dist_pct 的档位丢弃。"""
    limit = mid_px * max_dist_pct / 100.0
    out: dict[float, float] = {}
    for px, qty in entries:
        if px <= 0 or qty <= 0 or abs(px - mid_px) > limit:
            continue
        b = math.floor(px / bucket_size) * bucket_size
        out[b] = out.get(b, 0.0) + px * qty
    return out


def collect_depth(conn: Conn, snapshot_ts: datetime, exchanges: list[str] | None = None,
                  skip_binance: bool = False) -> dict:
    """盘口墙快照：逐所串行、单所失败降级，全部结果写 biz.depth_source_snapshot。"""
    sources = [s for s in DEPTH_SOURCES
               if (exchanges is None or s["exchange"] in exchanges)
               and not (skip_binance and s["exchange"] == "binance")]
    ok_ex, fail_ex = [], []
    for s in sources:
        ex = s["exchange"]
        time.sleep(REQUEST_GAP)
        try:
            data, latency, rate = http_json(s["url"], s.get("body"))
            bids, asks = parse_depth(s, data)
            best_bid = max(p for p, _ in bids)
            best_ask = min(p for p, _ in asks)
            mid = (best_bid + best_ask) / 2.0
            spread_bps = (best_ask - best_bid) / mid * 10000.0 if mid > 0 else None
            levels = min(len(bids), len(asks))
            conn.execute(
                """INSERT INTO biz.depth_source_snapshot
                   (snapshot_ts, exchange, market_type, symbol, levels, best_bid, best_ask,
                    spread_bps, latency_ms, ok, error)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE,NULL)
                   ON CONFLICT (snapshot_ts, exchange, market_type, symbol) DO UPDATE SET
                     levels=EXCLUDED.levels, best_bid=EXCLUDED.best_bid, best_ask=EXCLUDED.best_ask,
                     spread_bps=EXCLUDED.spread_bps, latency_ms=EXCLUDED.latency_ms,
                     ok=TRUE, error=NULL, fetched_at=NOW()""",
                (snapshot_ts, ex, s["market_type"], SYMBOL, levels, best_bid, best_ask,
                 spread_bps, latency),
            )
            conn.execute(
                "DELETE FROM biz.depth_wall_bucket "
                "WHERE snapshot_ts=%s AND exchange=%s AND market_type=%s AND symbol=%s",
                (snapshot_ts, ex, s["market_type"], SYMBOL),
            )
            rows = []
            for side, entries in (("bid", bids), ("ask", asks)):
                for b, usd in aggregate_buckets(entries, mid).items():
                    rows.append((snapshot_ts, ex, s["market_type"], SYMBOL, side, b, round(usd, 2), levels))
            if rows:
                conn.executemany(
                    """INSERT INTO biz.depth_wall_bucket
                       (snapshot_ts, exchange, market_type, symbol, side, price_bucket, usd, levels_raw)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    rows,
                )
            ok_ex.append(ex)
            print(f"[depth] {ex:12s} OK levels={levels} spread={spread_bps:.2f}bps "
                  f"buckets={len(rows)} latency={latency}ms rate={rate}", flush=True)
        except Exception as e:  # noqa: BLE001
            err = str(e)[:200]
            conn.execute(
                """INSERT INTO biz.depth_source_snapshot
                   (snapshot_ts, exchange, market_type, symbol, levels, ok, error)
                   VALUES (%s,%s,%s,%s,NULL,FALSE,%s)
                   ON CONFLICT (snapshot_ts, exchange, market_type, symbol) DO UPDATE SET
                     ok=FALSE, error=EXCLUDED.error, fetched_at=NOW()""",
                (snapshot_ts, ex, s["market_type"], SYMBOL, err),
            )
            fail_ex.append(ex)
            print(f"[depth] {ex:12s} FAIL {err}（降级，不中断整轮）", flush=True)
    conn.commit()
    return {"ok_exchanges": ok_ex, "failed_exchanges": fail_ex,
            "coverage": f"{len(ok_ex)}/{len(sources)}"}


def collect_okx_filled(conn: Conn) -> dict:
    """OKX 已发生强平明细（事后观测轨），按主键幂等去重。"""
    try:
        data, latency, _ = http_json(OKX_LIQ_URL)
        details = []
        for blk in (data or {}).get("data") or []:
            details.extend(blk.get("details") or [])
        rows = []
        for d in details:
            px = float(d["bkPx"]); sz = float(d["sz"])
            # OKX sz 同样为合约张数（ctVal=0.01 BTC），名义 USD = px * sz * 0.01
            rows.append(("BTC-USDT", int(d["ts"]), px, str(d.get("posSide") or ""),
                         str(d.get("side") or ""), sz, round(px * sz * OKX_CT_VAL_BTC, 2),
                         float(d.get("bkLoss") or 0)))
        if rows:
            conn.executemany(
                """INSERT INTO biz.depth_liq_filled
                   (inst_family, event_ms, bk_px, pos_side, side, sz, usd, bk_loss)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (inst_family, event_ms, pos_side, sz, bk_px) DO NOTHING""",
                rows,
            )
        conn.commit()
        print(f"[okx_liq] OK details={len(rows)} latency={latency}ms", flush=True)
        return {"ok": True, "rows": len(rows), "latency_ms": latency}
    except Exception as e:  # noqa: BLE001
        print(f"[okx_liq] FAIL {str(e)[:160]}", flush=True)
        return {"ok": False, "error": str(e)[:200]}


def collect_hl_positions(conn: Conn, snapshot_ts: datetime, top_n: int = 200) -> dict:
    """Hyperliquid 大户仓位清算价（仓位推算轨）；流式 TopN + metaAndAssetCtxs OI 分母。"""
    from .probe import fetch_top_addresses
    try:
        raw_addrs, lb_bytes = fetch_top_addresses(top_n + 20, timeout=20.0)
        # 排行榜同一 ethAddress 可能重复出现（子账户/重复行）⇒ 按地址去重取首次排名
        seen: set[str] = set()
        addrs = []
        for a in raw_addrs:
            if a["address"] in seen:
                continue
            seen.add(a["address"])
            addrs.append(a)
            if len(addrs) >= top_n:
                break
        meta, _, _ = http_json(HL_INFO_URL, {"type": "metaAndAssetCtxs"}, timeout=15.0)
        universe, ctxs = meta[0]["universe"], meta[1]
        btc_i = next((i for i, u in enumerate(universe) if u.get("name") == "BTC"), None)
        if btc_i is None:
            raise ValueError("HL meta 无 BTC")
        ctx = ctxs[btc_i]
        oracle_px = float(ctx.get("oraclePx") or ctx.get("markPx") or 0)
        oi_usd = float(ctx.get("openInterest") or 0) * oracle_px
        if oracle_px <= 0 or oi_usd <= 0:
            raise ValueError("HL BTC OI/oracle 缺失，覆盖率分母不可算")
        rows = []
        ok_addrs, failed_addrs, with_px = 0, 0, 0
        for a in addrs:
            time.sleep(HL_ADDRESS_GAP)
            try:
                state, _, _ = http_json(HL_INFO_URL,
                                        {"type": "clearinghouseState", "user": a["address"]},
                                        timeout=8.0, retries=1)
            except Exception:  # noqa: BLE001
                failed_addrs += 1
                continue
            ok_addrs += 1
            acct = float((state.get("marginSummary") or {}).get("accountValue") or 0)
            for ap in (state.get("assetPositions") or []):
                pos = ap.get("position") or {}
                if pos.get("coin") != "BTC":
                    continue
                szi = float(pos.get("szi") or 0)
                if szi == 0:
                    continue
                liq_px = pos.get("liquidationPx")
                liq_px = float(liq_px) if liq_px not in (None, "") else None
                if liq_px is not None:
                    with_px += 1
                lev = pos.get("leverage") or {}
                rows.append((
                    snapshot_ts, a["address"], "BTC", szi,
                    float(pos["entryPx"]) if pos.get("entryPx") not in (None, "") else None,
                    liq_px,
                    float(pos["positionValue"]) if pos.get("positionValue") not in (None, "") else None,
                    str(lev.get("type") or ""),
                    float(lev["value"]) if lev.get("value") not in (None, "") else None,
                    acct, round(oi_usd, 2),
                ))
        conn.execute(
            "DELETE FROM biz.hl_liquidation_position WHERE snapshot_ts=%s AND coin='BTC'",
            (snapshot_ts,),
        )
        if rows:
            conn.executemany(
                """INSERT INTO biz.hl_liquidation_position
                   (snapshot_ts, address, coin, szi, entry_px, liquidation_px,
                    position_value_usd, leverage_type, leverage_value, account_value_usd, oi_usd)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (snapshot_ts, address, coin) DO UPDATE SET
                     szi=EXCLUDED.szi, entry_px=EXCLUDED.entry_px,
                     liquidation_px=EXCLUDED.liquidation_px,
                     position_value_usd=EXCLUDED.position_value_usd,
                     leverage_type=EXCLUDED.leverage_type,
                     leverage_value=EXCLUDED.leverage_value,
                     account_value_usd=EXCLUDED.account_value_usd,
                     oi_usd=EXCLUDED.oi_usd, fetched_at=NOW()""",
                rows,
            )
        conn.commit()
        cov = (sum(r[5] * abs(r[3]) for r in rows if r[5] is not None) / oi_usd) if oi_usd else 0
        summary = {
            "ok": True, "addresses": len(addrs), "ok_addrs": ok_addrs,
            "failed_addrs": failed_addrs, "btc_positions": len(rows),
            "with_liq_px": with_px, "lb_bytes": lb_bytes,
            "oi_usd": round(oi_usd, 2), "position_notional_cov_pct": round(cov * 100, 4),
            "caliber": "仅 Hyperliquid 公开大户池 TopN；cross 仓位 liquidationPx 为账户级组合清算等效价",
        }
        print(f"[hl_pos] OK addrs={ok_addrs}/{len(addrs)} btc_pos={len(rows)} "
              f"with_liq_px={with_px} oi=${oi_usd/1e9:.2f}B cov={cov*100:.2f}%", flush=True)
        return summary
    except Exception as e:  # noqa: BLE001
        print(f"[hl_pos] FAIL {str(e)[:180]}", flush=True)
        return {"ok": False, "error": str(e)[:200]}


def prune_old(conn: Conn, now: datetime) -> dict:
    """保留策略：盘口/仓位 7 天、OKX 强平明细 30 天；不触碰其他表。"""
    cuts = [
        ("depth_wall_bucket", "DELETE FROM biz.depth_wall_bucket WHERE snapshot_ts < %s", now - timedelta(days=7)),
        ("depth_source_snapshot", "DELETE FROM biz.depth_source_snapshot WHERE snapshot_ts < %s", now - timedelta(days=7)),
        ("hl_liquidation_position", "DELETE FROM biz.hl_liquidation_position WHERE snapshot_ts < %s", now - timedelta(days=7)),
        ("depth_liq_filled", "DELETE FROM biz.depth_liq_filled WHERE batch_ts < %s", now - timedelta(days=30)),
    ]
    removed = {}
    for tbl, sql, before in cuts:
        n = conn.execute(sql, (before,))
        # psycopg3 未声明 RETURNING 时 rowcount 为 -1，不以 -1 冒充删除行数
        removed[tbl] = n if n is not None and n >= 0 else "ok"
    conn.commit()
    return removed


def run_once(exchanges: list[str] | None = None, skip_binance: bool = False,
             hl_only: bool = False, include_okx_liq: bool = True, include_hl: bool = True,
             top_n: int = 200, probe_gate: bool = False, prune: bool = True) -> dict:
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    ex_list = exchanges
    probe_summary = None
    if probe_gate:
        from .probe import run_probe
        probe_summary = run_probe(with_ip=False)
        if not probe_summary["ok"]:
            return {"ok": False, "probed_at": probe_summary["probed_at"],
                    "verdict": probe_summary["verdict"], "probe": probe_summary}
        ex_list = probe_summary["depth_exchanges_ok"]
    with Conn() as conn:
        out: dict = {"snapshot_ts": now.isoformat(), "probe_verdict": (probe_summary or {}).get("verdict")}
        if not hl_only:
            out["depth"] = collect_depth(conn, now, exchanges=ex_list, skip_binance=skip_binance)
            if include_okx_liq and (probe_summary is None or probe_summary["okx_filled_liquidation_ok"]):
                out["okx_filled"] = collect_okx_filled(conn)
        if include_hl and (hl_only or (probe_summary is None or probe_summary["hyperliquid_position_track_ok"])):
            out["hl_positions"] = collect_hl_positions(conn, now, top_n=top_n)
        if prune:
            out["pruned"] = prune_old(conn, now)
        out["ok"] = bool(out.get("depth", {}).get("ok_exchanges")) or bool(
            (out.get("hl_positions") or {}).get("ok")) or bool((out.get("okx_filled") or {}).get("ok"))
        return out


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="CCKLINE-DEPTH 免费公开盘口/清算采集")
    ap.add_argument("--probe-gate", action="store_true", help="先跑只读探针，按可达交易所采集")
    ap.add_argument("--skip-binance", action="store_true", help="跳过高权重 Binance")
    ap.add_argument("--hl-only", action="store_true", help="只采 Hyperliquid 大户仓位清算价")
    ap.add_argument("--no-okx-liq", action="store_true", help="跳过 OKX 已发生强平")
    ap.add_argument("--no-hl", action="store_true", help="跳过 HL 大户仓位（5min 高频任务用）")
    ap.add_argument("--top-n", type=int, default=200, help="HL 排行榜 TopN 地址数")
    ap.add_argument("--exchanges", default="", help="显式逗号分隔交易所白名单")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = run_once(
        exchanges=[x.strip() for x in args.exchanges.split(",") if x.strip()] or None,
        skip_binance=args.skip_binance, hl_only=args.hl_only,
        include_okx_liq=not args.no_okx_liq, include_hl=not args.no_hl, top_n=args.top_n,
        probe_gate=args.probe_gate,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
