#!/usr/bin/env python3
"""跨所聚合 OI 采集 → biz.cg_oi_hist（sop 开关的 coinglass_oi 源）。

为什么有这个脚本
----------------
与 `biz.cg_taker_volume_hist`（OFI）完全同型的断更事故：

  · 表内 922,890 行，ts 覆盖 2025-10-11 ~ 2026-10-07（整整一年）
  · fetched_at 全部落在 2026-10-06 07:28 ~ 10-07 06:11 这 **8 小时**内
  · 全仓库**没有任何写入方**（grep `INSERT INTO biz.cg_oi_hist` 无结果）

⇒ 一次性历史回填，从未接入定时采集。表停在 10-07，7 个 sop 开关（coinglass_oi）
  拿到的是两周前的 OI。

接口边界（实测，勿重复探测）
--------------------------
  · 端点 `/api/futures/open-interest/aggregated-history`
  · `symbol` 传**币种基码**（`AAVE`），不是合约码（`AAVEUSDT`）
  · 返回 `[{time(ms), open, high, low, close}]`，OHLC 均为**字符串**
  · 单位 USD（实测 AAVE close=388,877,806，与表内历史 494,502,262 同量级）

增量策略
--------
先查出各 symbol 的 `max(ts)`，只插入更新的点。`--full` 跳过该优化。

用法
----
    python bin/ingest_cg_oi.py --dry-run           # 只算规模
    python bin/ingest_cg_oi.py --limit 20          # 小批量试跑
    python bin/ingest_cg_oi.py                     # 常态增量
    python bin/ingest_cg_oi.py --full              # 全量回填
    python bin/ingest_cg_oi.py --symbols AAVEUSDT,BTCUSDT
    python bin/ingest_cg_oi.py --stale             # 只补断更 >1 天的币

退出码：0 = 无真实失败；1 = 有真实取数失败
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from crypto_research.clients.coinglass_client import CoinGlassClient, CoinGlassError  # noqa: E402
from crypto_research.config import get_settings  # noqa: E402
from crypto_research.db.conn import get_connection  # noqa: E402

INTERVAL = "4h"
DEFAULT_MIN_GAP = 2.5
RETRY_BACKOFFS = (1, 2, 4, 8)
MAX_RETRIES = 3
POOL_LOOKBACK_DAYS = 7
DEFAULT_LIMIT_POINTS = 200
FULL_LIMIT_POINTS = 2000


def _ts_from_ms(ms) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _to_num(v):
    """API 返回字符串数值；空串/None/非法 → None（不写 0 冒充数据）。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _base(sym: str) -> str:
    """AAVEUSDT → AAVE（CoinGlass OI 接口要基码）。"""
    s = str(sym or "").upper()
    return s[:-4] if s.endswith("USDT") else s


def fetch_with_retry(fn, *args, **kwargs):
    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            return fn(*args, **kwargs), None
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt >= MAX_RETRIES:
                break
            time.sleep(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])
    return None, last_err


def is_unsupported_symbol(err) -> bool:
    if isinstance(err, CoinGlassError) and err.code == "400":
        return "supported symbol" in str(err)
    return False


def pool_symbols(conn, lookback_days: int = POOL_LOOKBACK_DAYS) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT symbol FROM biz.liquidation_snapshot "
            "WHERE ts >= NOW() - make_interval(days => %s) ORDER BY symbol",
            (lookback_days,))
        return [r[0] for r in cur.fetchall()]


def last_ts_map(conn, interval: str) -> dict[str, datetime]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, max(ts) FROM biz.cg_oi_hist "
            "WHERE interval = %s GROUP BY symbol", (interval,))
        return {r[0]: r[1] for r in cur.fetchall()}


def stale_symbols(conn, interval: str, max_lag_hours: int = 24) -> list[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_lag_hours)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.symbol
            FROM (SELECT DISTINCT symbol FROM biz.liquidation_snapshot
                  WHERE ts >= NOW() - make_interval(days => %s)) s
            LEFT JOIN (SELECT symbol, max(ts) AS mx FROM biz.cg_oi_hist
                       WHERE interval = %s GROUP BY symbol) h
              ON h.symbol = s.symbol
            WHERE h.mx IS NULL OR h.mx < %s
            ORDER BY s.symbol
            """, (POOL_LOOKBACK_DAYS, interval, cutoff))
        return [r[0] for r in cur.fetchall()]


def build_rows(symbol: str, interval: str, raw: list[dict],
               since: datetime | None) -> tuple[list[tuple], int]:
    """API 原始记录 → DB 行。仅保留比 since 更新的点。"""
    rows, skipped = [], 0
    for r in raw or []:
        ts = _ts_from_ms(r.get("time"))
        if ts is None:
            skipped += 1
            continue
        if since is not None and ts <= since:
            skipped += 1
            continue
        o, h, l, c = (_to_num(r.get(k)) for k in ("open", "high", "low", "close"))
        if c is None and o is None:
            skipped += 1
            continue
        rows.append((symbol, interval, ts, o, h, l, c))
    return rows, skipped


UPSERT_SQL = """
INSERT INTO biz.cg_oi_hist
    (symbol, interval, ts, oi_open, oi_high, oi_low, oi_close, fetched_at)
VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
ON CONFLICT (symbol, interval, ts) DO UPDATE SET
    oi_open   = COALESCE(EXCLUDED.oi_open,   biz.cg_oi_hist.oi_open),
    oi_high   = COALESCE(EXCLUDED.oi_high,   biz.cg_oi_hist.oi_high),
    oi_low    = COALESCE(EXCLUDED.oi_low,    biz.cg_oi_hist.oi_low),
    oi_close  = COALESCE(EXCLUDED.oi_close,  biz.cg_oi_hist.oi_close),
    fetched_at = NOW()
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="跨所聚合 OI 采集（sop coinglass_oi 源）")
    ap.add_argument("--limit", type=int, default=0, help="只采前 N 币（调试）")
    ap.add_argument("--symbols", default="", help="指定币（逗号分隔，合约码）")
    ap.add_argument("--full", action="store_true", help="全量回填，忽略增量边界")
    ap.add_argument("--stale", action="store_true", help="只补断更 >1 天的币")
    ap.add_argument("--dry-run", action="store_true", help="只算规模，不请求不写库")
    ap.add_argument("--min-gap", type=float, default=DEFAULT_MIN_GAP)
    ap.add_argument("--interval", default=INTERVAL)
    args = ap.parse_args()

    iv = args.interval
    settings = get_settings(require_database=True)

    with get_connection(settings.database_url) as conn:
        if args.symbols:
            symbols = sorted({s.strip().upper() for s in args.symbols.split(",") if s.strip()})
        elif args.stale and not args.full:
            symbols = stale_symbols(conn, iv)
        else:
            symbols = pool_symbols(conn)
        if args.limit:
            symbols = symbols[: args.limit]

        known = {} if args.full else last_ts_map(conn, iv)
        n_missing = sum(1 for s in symbols if s not in known)
        limit_points = FULL_LIMIT_POINTS if args.full else DEFAULT_LIMIT_POINTS
        est_min = len(symbols) * max(args.min_gap, 0.0) / 60.0

        print(f"[cg-oi] interval={iv} 宇宙 {len(symbols)} 币 "
              f"（其中 {n_missing} 币从未采过）｜{'全量' if args.full else '增量'} "
              f"｜limit={limit_points} 点 ｜ 预计 {est_min:.1f} 分钟")

        if args.dry_run:
            print("[cg-oi] dry-run：未发起请求、未写库")
            return 0
        if not symbols:
            print("[cg-oi] 无待采币种")
            return 0

        client = CoinGlassClient(settings.coinglass_api_key, min_request_gap=args.min_gap)

        ok = failed = empty = unsupported = 0
        rows_written = 0
        failures: list[dict] = []
        t0 = time.time()

        for i, sym in enumerate(symbols, 1):
            raw, err = fetch_with_retry(
                client.open_interest_aggregated_history,
                _base(sym), interval=iv, limit=limit_points)

            if err is not None:
                if is_unsupported_symbol(err):
                    unsupported += 1
                else:
                    failed += 1
                    failures.append({"symbol": sym, "error": f"{type(err).__name__}: {err}"})
                continue

            rows, _ = build_rows(sym, iv, raw, known.get(sym))
            if not rows:
                empty += 1
                continue

            try:
                with conn.cursor() as cur:
                    cur.executemany(UPSERT_SQL, rows)
                conn.commit()
                rows_written += len(rows)
                ok += 1
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                failed += 1
                failures.append({"symbol": sym, "error": f"DB {type(e).__name__}: {e}"})

            if i % 25 == 0 or i == len(symbols):
                el = (time.time() - t0) / 60.0
                print(f"[cg-oi] {i}/{len(symbols)} 币，写入 {rows_written} 行，已用 {el:.1f} 分钟")

        elapsed = round((time.time() - t0) / 60.0, 1)
        print(f"[cg-oi] 完成：写入 {rows_written} 行 ｜ ok={ok} empty={empty} "
              f"unsupported={unsupported} failed={failed} ｜ 用时 {elapsed} 分钟")
        for f in failures[:10]:
            print(f"  ✗ {f['symbol']}: {f['error']}")
        return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
