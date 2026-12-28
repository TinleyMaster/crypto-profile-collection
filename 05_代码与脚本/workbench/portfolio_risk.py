"""
组合风控体检（Portfolio Risk Checkup）蓝图。

背景（2026-12-22 研究结论，探针见 Downloads/_probe_comove_risk.py、_probe_enb_forward.py）：
  - 板块标签几乎无相关性区分力（同板块均值 0.387 vs 跨板块 0.390）；
  - 同板块等权篮子 ENB 极低（DeFi 138 币 ENB≈2.6，L1 61 币≈2.3）；
  - 滚动 90d 相关矩阵对前瞻 20d 波动预测校准良好（实际/预测≈0.91），
    忽略相关性会低估组合波动约 1.95 倍；
  - 相邻 90d 相关矩阵不稳定（元素相关 0.43、top3 邻居保持率 7.5%），
    因此本模块用「滚动相关矩阵 + ENB + 预测波动 + 风险贡献」，不输出静态共动簇标签。

接口：
  GET  /portfolio-risk                     页面
  GET  /api/portfolio-risk/universe        可选资产 + 数据元信息
  POST /api/portfolio-risk/analyze         组合体检（positions/window/residual）
  GET  /api/portfolio-risk/market          全市场共动快照（板块 ENB / 跨板块高相关对）

数据源：biz.asset_klines interval='1d'（UTC 日线，只取已收盘的完整日，不含当日未收盘 bar），
       进程内缓存（默认 600s TTL）。
"""
from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
import time as _time
from contextlib import contextmanager
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path

import numpy as np
import psycopg.rows
from flask import Blueprint, jsonify, render_template, request

def _db_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    from crypto_research.config import get_settings
    return get_settings(require_database=True).database_url


@contextmanager
def _get_db():
    """直连（不走连接池）：短 connect_timeout + keepalive，远程 PG 抖动时可快速失败并重试。"""
    conn = psycopg.connect(
        _db_url(), connect_timeout=15,
        keepalives=1, keepalives_idle=20, keepalives_interval=5, keepalives_count=3,
        options="-c statement_timeout=240000",
    )
    try:
        yield conn
    finally:
        conn.close()


portfolio_risk_bp = Blueprint("portfolio_risk", __name__)
logger = logging.getLogger(__name__)

UTC = timezone.utc
CACHE_TTL = float(os.environ.get("PORTFOLIO_RISK_CACHE_TTL", "600"))
LOOKBACK_DAYS = 220          # 取数回看天数（覆盖最长 180 日窗口 + 收益差分）
MAX_POSITIONS = 60           # 单次体检最大持仓数（相关矩阵上限）
TRADING_DAYS_PER_YEAR = 365  # 加密 7x24 交易

STABLE_KW = {"usdt", "usdc", "busd", "dai", "tusd", "fdusd", "pyusd",
             "usde", "usdd", "usdp", "usd1", "euri", "eurt", "usdm", "usdt0"}

_PANEL_LOCK = threading.Lock()
_PANEL_CACHE: dict = {"ts": 0.0, "data": None}
_SNAP_LOCK = threading.Lock()
_SNAP_CACHE: dict = {"key": None, "data": None}


# ============================================================
# 资产宇宙（与 backtest_linkage_oot.load_universe 同口径）
# ============================================================

def _root_entity(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    s = s.lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    for kw in ("tokenized", "prestock", "pre-stock", "b-stock", "bstock",
               "xstock", "wrapped", "bridged", "peg", "derivative",
               "tokenized stock", "tokenized etf"):
        s = s.replace(kw, " ")
    s = re.sub(r"\s+", " ", s).strip(" -:.")
    for tail in (" stock", " etf", " token", " coin", " perpetuals", " lp",
                 " (binance)", " binance"):
        if s.endswith(tail):
            s = s[: -len(tail)].strip()
    return s[:40]


def _build_universe(asset_rows: list[dict], kline_symbols: set[str],
                    sector_map: dict[int, str]) -> list[dict]:
    """core.asset ∩ 有日线的合约 → 排除稳定币/同合约/同根实体，保留市值最大主资产。"""
    cands: list[dict] = []
    for r in asset_rows:
        if r["status"] != "active":
            continue
        sym = (r["canonical_symbol"] or "").upper() + "USDT"
        if sym not in kline_symbols:
            continue
        name = r["canonical_name"] or r["canonical_symbol"]
        base = sym.rsplit("USDT", 1)[0].lower()
        if base in STABLE_KW:
            continue
        cands.append({
            "asset_id": r["asset_id"], "symbol": sym, "name": name,
            "cap": float(r["market_cap"]) if r["market_cap"] else 0.0,
        })

    # 同一 kline 合约只保留市值最大主资产
    by_sym: dict[str, dict] = {}
    for c in cands:
        old = by_sym.get(c["symbol"])
        if old is None or c["cap"] > old["cap"]:
            by_sym[c["symbol"]] = c

    # 同根实体去重（剥包装/桥接形态，保留市值最大主资产）
    keep: list[dict] = []
    seen: dict[str, int] = {}
    for c in by_sym.values():
        sym_base = c["symbol"].rsplit("USDT", 1)[0]
        low = c["name"].lower()
        wrapped = any(k in low for k in (
            "tokenized", "xstock", "bstock", "b-stock", "wrapped", "bridged",
            "prestock", "pre-stock", "derivative"))
        if wrapped:
            root = re.sub(r"(on|x|b|w|e|z)$", "", sym_base, flags=re.I)
            if len(root) < 2:
                root = _root_entity(c["name"])
        else:
            root = _root_entity(c["name"])
        if not root:
            keep.append(c)
            continue
        if root in seen:
            idx = seen[root]
            if c["cap"] > keep[idx]["cap"]:
                keep[idx] = c
        else:
            seen[root] = len(keep)
            keep.append(c)

    for c in keep:
        c["sector"] = sector_map.get(c["asset_id"], "unknown")
    keep.sort(key=lambda c: -c["cap"])
    return keep


# ============================================================
# 数据面板加载（biz.asset_klines interval='1d'，完整日线）
# ============================================================

def _load_panel_raw() -> dict:
    today = datetime.now(UTC).date()
    end = datetime.combine(today, dt_time.min, tzinfo=UTC)   # 不含今日未收盘 bar
    start = end - timedelta(days=LOOKBACK_DAYS)
    with _get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT asset_id, canonical_symbol, canonical_name, market_cap, status "
                "FROM core.asset"
            )
            asset_rows = cur.fetchall()

            cur.execute("SELECT asset_id, sector FROM biz.asset_sector WHERE is_primary = true")
            sector_map: dict[int, str] = {}
            for r in cur.fetchall():
                sector_map.setdefault(r["asset_id"], r["sector"])

            # 候选合约（active 非稳定币）→ 走 (symbol, interval, open_time) 主键索引，避免按 interval 全表扫
            cand_syms = sorted({
                (r["canonical_symbol"] or "").strip().upper() + "USDT"
                for r in asset_rows
                if r["status"] == "active" and (r["canonical_symbol"] or "").strip()
                and (r["canonical_symbol"] or "").strip().lower() not in STABLE_KW
            })
            cur.execute(
                """
                SELECT symbol, (open_time AT TIME ZONE 'UTC')::date AS d, close_px
                FROM biz.asset_klines
                WHERE interval = '1d' AND close_px > 0 AND symbol = ANY(%s)
                  AND open_time >= %s AND open_time < %s
                ORDER BY symbol, open_time
                """,
                (cand_syms, start, end),
            )
            krows = cur.fetchall()

    if not krows:
        raise RuntimeError("日线查询结果为空")

    kline_symbols = {r["symbol"] for r in krows}
    assets = _build_universe(asset_rows, kline_symbols, sector_map)
    symbols = [a["symbol"] for a in assets]
    if not symbols:
        raise RuntimeError("资产宇宙为空：日线表无匹配资产")
    keep_set = set(symbols)
    krows = [r for r in krows if r["symbol"] in keep_set]

    # 保留覆盖足够的交易日（剔除个别孤立日期）
    day_count: dict = {}
    for r in krows:
        day_count[r["d"]] = day_count.get(r["d"], 0) + 1
    min_cov = max(5, int(len(symbols) * 0.2))
    dates = sorted(d for d, c in day_count.items() if c >= min_cov)
    if len(dates) < 5:
        raise RuntimeError(f"有效交易日不足（{len(dates)} 天）")

    date_idx = {d: i for i, d in enumerate(dates)}
    sym_idx = {s: j for j, s in enumerate(symbols)}
    T, N = len(dates), len(symbols)
    close = np.full((T, N), np.nan, dtype=np.float64)
    for r in krows:
        i = date_idx.get(r["d"])
        if i is not None:
            close[i, sym_idx[r["symbol"]]] = float(r["close_px"])

    R = np.full_like(close, np.nan)
    R[1:] = close[1:] / close[:-1] - 1.0

    assets_meta = {
        a["symbol"]: {"name": a["name"], "sector": a["sector"], "cap": a["cap"]}
        for a in assets
    }
    return {
        "as_of": dates[-1].isoformat(),
        "dates": [d.isoformat() for d in dates[1:]],
        "symbols": symbols,
        "sym_idx": sym_idx,
        "R": R,
        "assets": assets_meta,
        "btc_idx": sym_idx.get("BTCUSDT", -1),
    }


def _get_panel() -> dict:
    """带 TTL 的内存缓存面板；DB 连接抖动时重试 3 次。"""
    now = _time.monotonic()
    with _PANEL_LOCK:
        cached = _PANEL_CACHE["data"]
        if cached is not None and now - _PANEL_CACHE["ts"] < CACHE_TTL:
            return cached
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                panel = _load_panel_raw()
                _PANEL_CACHE["data"] = panel
                _PANEL_CACHE["ts"] = _time.monotonic()
                logger.info("portfolio_risk panel loaded: as_of=%s symbols=%d days=%d",
                            panel["as_of"], len(panel["symbols"]), len(panel["dates"]))
                return panel
            except Exception as e:  # 远程 PG 偶发 connect timeout / connection lost
                last_err = e
                logger.warning("portfolio_risk panel load failed (%d/4): %s", attempt + 1, e)
                if attempt < 3:
                    _time.sleep(3.0)
        raise RuntimeError(f"加载日线面板失败: {last_err}")


# ============================================================
# 统计工具
# ============================================================

def pairwise_corr(X: np.ndarray, min_overlap: int) -> np.ndarray:
    """逐对完整观测相关矩阵（NaN 感知），与 backtest_linkage_oot 同实现。"""
    T, N = X.shape
    valid = np.isfinite(X)
    V = valid.astype(np.float64)
    X0 = np.where(valid, X, 0.0)
    mu = np.nansum(X0, axis=0) / np.maximum(V.sum(axis=0), 1)
    Xc = np.where(valid, X - mu, 0.0)
    count = V.T @ V
    sxy = Xc.T @ Xc
    sx2 = (Xc * Xc).T @ V
    sy2 = V.T @ (Xc * Xc)
    denom = np.sqrt(sx2 * sy2)
    corr = np.where(denom > 0, sxy / np.maximum(denom, 1e-12), np.nan)
    corr[count < min_overlap] = np.nan
    np.fill_diagonal(corr, 1.0)
    return np.clip(corr, -1.0, 1.0)


def _nanstd_cols(x: np.ndarray) -> np.ndarray:
    """按列样本标准差（ddof=1）；有效点不足 2 的列返回 NaN（避免全 NaN 列告警）。"""
    cnt = np.isfinite(x).sum(axis=0)
    out = np.full(x.shape[1], np.nan)
    ok = cnt >= 2
    if ok.any():
        out[ok] = np.nanstd(x[:, ok], axis=0, ddof=1)
    return out


def _clamp_int(v, lo: int, hi: int, default: int) -> int:
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, iv))


def _pct(x: float, nd: int = 2) -> float:
    return round(float(x) * 100.0, nd)


def _resolve_symbol(raw: str, sym_set: set[str]) -> str | None:
    s = (raw or "").strip().upper()
    if not s:
        return None
    if s in sym_set:
        return s
    if s + "USDT" in sym_set:
        return s + "USDT"
    if s.endswith("USDT") and s[:-4] in sym_set:
        return s[:-4]
    return None


def _normalize_positions(body: dict, panel: dict) -> tuple[list[dict], list[dict], str | None]:
    """解析输入持仓 → (有效列表[{symbol, weight}], dropped, error)。

    支持格式：
      - {"positions": [{"symbol": "BTCUSDT", "weight": 0.4}, ...]}
      - {"positions": ["BTC", "ETH"]}                （等权）
      - {"weights": {"BTC": 40, "ETH": 60}}          （自动归一）
      - {"symbols": ["BTC", "ETH"]}                  （等权）
    """
    raw = body.get("positions")
    if raw is None and isinstance(body.get("weights"), dict):
        raw = [{"symbol": k, "weight": v} for k, v in body["weights"].items()]
    if raw is None and isinstance(body.get("symbols"), list):
        raw = [{"symbol": s, "weight": 1} for s in body["symbols"]]
    if not isinstance(raw, list) or not raw:
        return [], [], "缺少持仓输入（positions / weights / symbols）"

    sym_set = set(panel["symbols"])
    merged: dict[str, float] = {}
    dropped: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            sym_raw, w = item, 1.0
        elif isinstance(item, dict):
            sym_raw = item.get("symbol", "")
            w = item.get("weight", 1.0)
        else:
            dropped.append({"symbol": str(item), "reason": "格式非法"})
            continue
        sym = _resolve_symbol(str(sym_raw), sym_set)
        if sym is None:
            dropped.append({"symbol": str(sym_raw), "reason": "不在资产宇宙（无日线或已剔除）"})
            continue
        try:
            wf = float(w)
        except (TypeError, ValueError):
            dropped.append({"symbol": sym_raw, "reason": "权重非法（非数值）"})
            continue
        if not math.isfinite(wf) or wf < 0:
            dropped.append({"symbol": sym_raw, "reason": "权重必须为非负有限数"})
            continue
        if wf == 0:
            continue
        merged[sym] = merged.get(sym, 0.0) + wf

    if not merged:
        return [], dropped, "没有可用的有效持仓（全部被剔除）"
    if len(merged) > MAX_POSITIONS:
        return [], dropped, f"有效持仓数 {len(merged)} 超过上限 {MAX_POSITIONS}，请先精简"
    total = sum(merged.values())
    if total <= 0:
        return [], dropped, "权重总和必须大于 0"
    positions = [{"symbol": s, "weight": merged[s] / total} for s in merged]
    return positions, dropped, None


# ============================================================
# 组合体检核心计算
# ============================================================

def analyze_portfolio(panel: dict, positions: list[dict], window: int,
                      residual: bool, min_obs: int) -> dict:
    R = panel["R"]
    syms_all = panel["symbols"]
    assets = panel["assets"]
    W = min(window, R.shape[0])
    btc_idx = panel["btc_idx"]
    if residual and btc_idx < 0:
        raise ValueError("日线面板缺少 BTCUSDT，无法做扣 BTC 残差相关性")

    Xw = R[-W:]
    if residual:
        Xw = Xw - Xw[:, btc_idx:btc_idx + 1]

    syms = [p["symbol"] for p in positions]
    w_raw = np.array([p["weight"] for p in positions], dtype=np.float64)
    idx = np.array([panel["sym_idx"][s] for s in syms], dtype=int)
    x = Xw[:, idx]
    n_fin = np.isfinite(x).sum(axis=0)
    recent = np.isfinite(x[-min(3, W):]).any(axis=0)
    sig = _nanstd_cols(x)

    keep = np.isfinite(sig) & (sig > 0) & (n_fin >= min_obs) & recent
    dropped: list[dict] = []
    if not keep.all():
        for j, s in enumerate(syms):
            if not keep[j]:
                if not recent[j]:
                    reason = f"最近 {min(3, W)} 日无有效行情（疑似停牌/下架）"
                elif n_fin[j] < min_obs:
                    reason = f"近 {W} 日有效收益仅 {int(n_fin[j])} 天，不足门槛 {min_obs}"
                elif residual and s == "BTCUSDT":
                    reason = "扣 BTC 残差后 BTC 自身残差收益恒为 0（即市场因子本身），残差口径下自动剔除"
                else:
                    reason = "窗口内波动为 0（价格无变化）"
                dropped.append({"symbol": s, "reason": reason})
        syms = [s for j, s in enumerate(syms) if keep[j]]
        x = x[:, keep]
        sig = sig[keep]
        w_raw = w_raw[keep]
    if len(syms) == 0:
        raise ValueError("所有持仓均不满足历史数据门槛")

    n = len(syms)
    w = w_raw / w_raw.sum()

    min_overlap = max(10, min(40, W // 2))
    Craw = pairwise_corr(x, min_overlap)
    C = np.where(np.isfinite(Craw), Craw, 0.0)
    np.fill_diagonal(C, 1.0)
    n_nan_pairs = int((~np.isfinite(Craw)).sum()) // 2

    wCw = float(w @ C @ w)
    enb = (1.0 / wCw) if wCw > 0 else 0.0
    w_eq = np.full(n, 1.0 / n)
    enb_eq = float(n * n / C.sum()) if C.sum() > 0 else 0.0

    Cov = C * np.outer(sig, sig)
    port_var = float(w @ Cov @ w)
    port_vol = math.sqrt(max(port_var, 0.0))           # 日波动（小数）
    indep_vol = math.sqrt(float(np.sum((w * sig) ** 2)))
    sigma = sig * math.sqrt(TRADING_DAYS_PER_YEAR)      # 年化波动（小数）
    vol_ann = port_vol * math.sqrt(TRADING_DAYS_PER_YEAR)
    indep_vol_ann = indep_vol * math.sqrt(TRADING_DAYS_PER_YEAR)

    # 风险贡献：RC_i = w_i * (Σw)_i / (w'Σw)（占组合方差比例）
    mcr_var = Cov @ w                                   # 边际方差贡献（对权重求导 /2 已省略常数）
    rc = (w * mcr_var / port_var) if port_var > 0 else np.zeros(n)
    mcr_vol = (mcr_var / port_vol) if port_vol > 0 else np.zeros(n)  # 边际波动贡献（日，小数）

    off_mask = ~np.eye(n, dtype=bool)
    off_vals = C[off_mask] if n > 1 else np.array([])
    avg_corr = float(off_vals.mean()) if off_vals.size else float("nan")
    max_pair_corr = float(off_vals.max()) if off_vals.size else float("nan")

    rows = []
    for i, s in enumerate(syms):
        row_c = C[i].copy()
        row_c[i] = np.nan
        if n > 1:
            avg_i = float(np.nanmean(row_c))
            j_best = int(np.nanargmax(row_c))
            top_sym, top_val = syms[j_best], float(C[i, j_best])
        else:
            avg_i, top_sym, top_val = float("nan"), s, 1.0
        weight_pct = _pct(w[i])
        risk_pct = _pct(rc[i])
        meta = assets.get(s, {})
        rows.append({
            "symbol": s,
            "name": meta.get("name", s),
            "sector": meta.get("sector", "unknown"),
            "weight": round(float(w[i]), 6),
            "weight_pct": weight_pct,
            "vol_ann_pct": _pct(sigma[i]),
            "risk_share": round(float(rc[i]), 6),
            "risk_share_pct": risk_pct,
            "overweight_pp": round(risk_pct - weight_pct, 2),
            "mcr_vol_ann_pct": round(float(mcr_vol[i]) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100, 3),
            "avg_corr": round(avg_i, 3) if math.isfinite(avg_i) else None,
            "top_corr_symbol": top_sym,
            "top_corr": round(top_val, 3),
        })
    rows.sort(key=lambda r: -r["risk_share"])

    # 高相关对（仅展示前 10）
    pairs = []
    for i in range(n):
        for j in range(i + 1, n):
            pairs.append({"a": syms[i], "b": syms[j], "corr": round(float(C[i, j]), 3)})
    pairs.sort(key=lambda p: -p["corr"])
    top_pairs = pairs[:10]

    # 等权基准
    eq_var = float(w_eq @ Cov @ w_eq)
    eq_vol_ann = math.sqrt(max(eq_var, 0.0)) * math.sqrt(TRADING_DAYS_PER_YEAR)

    alerts = _build_alerts(
        rows=rows, n=n, w=w, enb=enb, avg_corr=avg_corr,
        max_pair_corr=max_pair_corr, vol_ann=vol_ann,
        indep_vol_ann=indep_vol_ann, top_pairs=top_pairs,
        dropped=dropped, n_nan_pairs=n_nan_pairs, assets=assets,
        as_of=panel["as_of"],
    )

    return {
        "meta": {
            "as_of": panel["as_of"],
            "window": W,
            "min_obs": min_obs,
            "residual": residual,
            "data_source": "biz.asset_klines(1d) 完整 UTC 日线",
        },
        "portfolio": {
            "n_assets": n,
            "enb": round(enb, 2),
            "enb_equal_weight": round(enb_eq, 2),
            "enb_perf_ratio": round(enb / n, 3) if n else 0,
            "effective_n_by_weight": round(1.0 / float(np.sum(w * w)), 2),
            "vol_daily_pct": _pct(port_vol),
            "vol_20d_pct": _pct(port_vol * math.sqrt(20)),
            "vol_ann_pct": _pct(vol_ann),
            "vol_indep_ann_pct": _pct(indep_vol_ann),
            "vol_underestimate_ratio": round(vol_ann / indep_vol_ann, 2) if indep_vol_ann > 0 else None,
            "diversification_ratio": round(float(np.sum(w * sigma)) / vol_ann, 3) if vol_ann > 0 else None,
            "var95_1d_pct": _pct(1.645 * port_vol),
            "avg_corr": round(avg_corr, 3) if math.isfinite(avg_corr) else None,
            "max_pair_corr": round(max_pair_corr, 3) if math.isfinite(max_pair_corr) else None,
        },
        "equal_weight_benchmark": {
            "enb": round(enb_eq, 2),
            "vol_ann_pct": _pct(eq_vol_ann),
        },
        "risk_contributions": rows,
        "corr_matrix": {
            "symbols": syms,
            "values": [[round(float(C[i, j]), 3) for j in range(n)] for i in range(n)],
        },
        "top_pairs": top_pairs,
        "alerts": alerts,
        "dropped": dropped,
    }


def _build_alerts(*, rows: list[dict], n: int, w: np.ndarray, enb: float,
                  avg_corr: float, max_pair_corr: float, vol_ann: float,
                  indep_vol_ann: float, top_pairs: list[dict], dropped: list[dict],
                  n_nan_pairs: int, assets: dict, as_of: str) -> list[dict]:
    alerts: list[dict] = []

    def add(level: str, code: str, title: str, message: str):
        alerts.append({"level": level, "code": code, "title": title, "message": message})

    # 1) 有效独立仓位数 ENB
    if enb < 2.5:
        add("high", "ENB_LOW", "有效独立仓位过低",
            f"等权化后 ENB 仅 {enb:.2f} / {n} 个持仓，组合几乎同涨同跌，分散化基本失效。")
    elif enb < 4.0:
        add("medium", "ENB_LOW", "有效独立仓位偏低",
            f"ENB 为 {enb:.2f} / {n}，实际独立敞口约 {enb:.1f} 个；如需更高分散度需引入低相关资产。")
    else:
        add("ok", "ENB_OK", "有效独立仓位尚可",
            f"ENB 为 {enb:.2f} / {n}，占持仓数 {enb / n * 100:.0f}%。")

    # 2) 平均相关 / 最大相关对
    if math.isfinite(avg_corr):
        if avg_corr >= 0.65:
            add("high", "AVG_CORR_HIGH", "组合内部高度同向",
                f"持仓间平均相关系数 {avg_corr:.2f}（≥0.65），视为单一 beta 敞口更合适。")
        elif avg_corr >= 0.45:
            add("medium", "AVG_CORR_MID", "组合内部相关性偏高",
                f"持仓间平均相关系数 {avg_corr:.2f}（≥0.45）。")
    if math.isfinite(max_pair_corr) and max_pair_corr >= 0.85:
        dup = [p for p in top_pairs if p["corr"] >= 0.85][:3]
        detail = "、".join(f"{p['a']}~{p['b']}({p['corr']:.2f})" for p in dup)
        add("medium", "PAIR_COLLINEAR", "存在近乎同一敞口的持仓对",
            f"最高相关对达 {max_pair_corr:.2f}：{detail}，同时持有≈同一仓位。")

    # 3) 风险贡献集中 / 超配提示
    for r in rows[:3]:
        if r["risk_share"] >= 0.35:
            add("high", "RISK_CONCENTRATION", "单一资产主导组合风险",
                f"{r['symbol']} 权重 {r['weight_pct']:.1f}% 却贡献 {r['risk_share_pct']:.1f}% 风险（超配 {r['overweight_pp']:+.1f}pp）。")
        elif r["risk_share"] >= 0.25:
            add("medium", "RISK_CONCENTRATION", "单一资产风险占比偏高",
                f"{r['symbol']} 权重 {r['weight_pct']:.1f}%，风险占比 {r['risk_share_pct']:.1f}%（超配 {r['overweight_pp']:+.1f}pp）。")

    over = [r for r in rows if r["overweight_pp"] >= 8.0 and r["weight"] > 0 and r["risk_share"] > 0]
    for r in over[:4]:
        target = r["weight"] * r["weight"] / r["risk_share"] if r["risk_share"] > 0 else r["weight"]
        add("medium", "OVERWEIGHT_TRIM", "超配（风险 > 权重）提示",
            f"{r['symbol']}：权重 {r['weight_pct']:.1f}% / 风险 {r['risk_share_pct']:.1f}%；"
            f"若要风险占比回落到权重占比，参考权重约 {target * 100:.1f}%（约减配 {(r['weight'] - target) * 100:.1f}pp）或增加对冲。")

    # 4) 权重集中度
    w_sorted = np.sort(w)[::-1]
    top1 = float(w_sorted[0]) if n else 0.0
    top3 = float(w_sorted[:3].sum()) if n else 0.0
    if top1 >= 0.4:
        add("high", "WEIGHT_CONCENTRATION", "第一大持仓权重过高",
            f"最大单一权重 {top1 * 100:.1f}%（≥40%）。")
    elif top1 >= 0.25:
        add("medium", "WEIGHT_CONCENTRATION", "第一大持仓权重偏高",
            f"最大单一权重 {top1 * 100:.1f}%（≥25%）。")
    if n >= 4 and top3 >= 0.8:
        add("medium", "TOP3_WEIGHT", "前三大持仓占比过高",
            f"前三大权重合计 {top3 * 100:.1f}%（≥80%），其余持仓对组合影响有限。")

    # 5) 名义板块集中（注意：研究显示板块标签对相关性几乎无区分力）
    sec_w: dict[str, float] = {}
    for r in rows:
        sec_w[r["sector"]] = sec_w.get(r["sector"], 0.0) + r["weight"]
    top_sec = max(sec_w.items(), key=lambda kv: kv[1]) if sec_w else None
    if top_sec and top_sec[1] >= 0.6 and n >= 3:
        add("low", "SECTOR_LABEL_CONCENTRATION", "名义板块集中（参考）",
            f"{top_sec[0]} 板块合计权重 {top_sec[1] * 100:.0f}%。注意：历史统计显示同板块 vs 跨板块平均相关几乎没有差异"
            f"（0.387 vs 0.390），板块标签仅作名义提示，真实集中度请看相关矩阵与 ENB。")

    # 6) 忽略相关性的低估倍数
    if indep_vol_ann > 0:
        ratio = vol_ann / indep_vol_ann
        if ratio >= 1.5:
            add("low", "CORR_UNDERESTIMATE", "忽略相关性会显著低估波动",
                f"按相关矩阵预测年化波动 {vol_ann * 100:.1f}%，若按各资产独立（忽略相关）仅 {indep_vol_ann * 100:.1f}%，"
                f"低估约 {ratio:.2f} 倍。")

    # 7) 数据问题
    if n_nan_pairs > 0:
        add("low", "PAIR_OVERLAP", "部分持仓对历史重叠不足",
            f"有 {n_nan_pairs} 对因共同交易日不足门槛，相关按 0 处理（可能低估真实联动）。")
    for d in dropped[:6]:
        add("low", "DROPPED", "持仓被剔除", f"{d['symbol']}：{d['reason']}")
    try:
        as_of_d = datetime.fromisoformat(as_of).date()
        lag = (datetime.now(UTC).date() - as_of_d).days
        if lag > 3:
            add("low", "STALE_DATA", "日线数据滞后",
                f"最新完整日线为 {as_of}（滞后 {lag} 天），体检结论基于该日之前数据。")
    except ValueError:
        pass
    return alerts


# ============================================================
# 全市场共动快照（滚动 90d 相关矩阵 → 板块 ENB / 跨板块高相关对）
# ============================================================

def _fill_corr(C: np.ndarray, fill: float) -> np.ndarray:
    Cf = np.where(np.isfinite(C), C, fill)
    np.fill_diagonal(Cf, 1.0)
    return np.clip(Cf, -1.0, 1.0)


def _enb_from_C(C: np.ndarray) -> float:
    n = C.shape[0]
    s = float(C.sum())
    return (n * n / s) if s > 0 else 0.0


def market_snapshot(panel: dict, window: int, min_obs: int) -> dict:
    R = panel["R"]
    W = min(window, R.shape[0])
    x = R[-W:]
    n_fin = np.isfinite(x).sum(axis=0)
    recent = np.isfinite(x[-min(3, W):]).any(axis=0)
    sig = _nanstd_cols(x)
    valid = np.isfinite(sig) & (sig > 0) & (n_fin >= min_obs) & recent
    syms_v = [s for j, s in enumerate(panel["symbols"]) if valid[j]]
    xv = x[:, valid]
    nv = len(syms_v)
    if nv < 5:
        raise ValueError(f"有效资产仅 {nv} 个，无法生成市场快照")

    overlap = max(10, min(40, W // 2))
    Craw = pairwise_corr(xv, overlap)
    iu = np.triu_indices(nv, 1)
    off_all = Craw[iu]
    off_fin = off_all[np.isfinite(off_all)]
    avg_all = float(off_fin.mean()) if off_fin.size else 0.0
    Cf_raw = _fill_corr(Craw, avg_all)

    Cf_res = None
    btc_idx = panel["btc_idx"]
    if btc_idx >= 0:
        xr = xv - R[-W:, btc_idx:btc_idx + 1]
        Cres = pairwise_corr(xr, overlap)
        off_res = Cres[iu]
        off_res_fin = off_res[np.isfinite(off_res)]
        avg_res = float(off_res_fin.mean()) if off_res_fin.size else 0.0
        Cf_res = _fill_corr(Cres, avg_res)
    else:
        avg_res = float("nan")

    sec_arr = np.array([panel["assets"].get(s, {}).get("sector", "unknown") for s in syms_v])
    caps = np.array([panel["assets"].get(s, {}).get("cap", 0.0) for s in syms_v])

    # 板块内 vs 跨板块平均相关（仅已知板块）
    pair_vals = off_all
    pair_fin = np.isfinite(pair_vals)
    same = (sec_arr[iu[0]] == sec_arr[iu[1]])
    known = (sec_arr[iu[0]] != "unknown") & (sec_arr[iu[1]] != "unknown")
    within_vals = pair_vals[pair_fin & known & same]
    cross_vals = pair_vals[pair_fin & known & ~same]
    within_avg = float(within_vals.mean()) if within_vals.size else float("nan")
    cross_avg = float(cross_vals.mean()) if cross_vals.size else float("nan")

    # 板块 ENB（n>=5）
    sectors: list[dict] = []
    leaders: list[int] = []
    for sec in sorted(set(sec_arr)):
        if sec == "unknown":
            continue
        g = np.flatnonzero(sec_arr == sec)
        n = int(g.size)
        if n < 5:
            continue
        sub_raw = Cf_raw[np.ix_(g, g)]
        sub_vals = Craw[np.ix_(g, g)][~np.eye(n, dtype=bool)]
        sub_fin = sub_vals[np.isfinite(sub_vals)]
        item = {
            "sector": sec,
            "n": n,
            "avg_corr": round(float(sub_fin.mean()), 3) if sub_fin.size else None,
            "enb_raw": round(_enb_from_C(sub_raw), 2),
            "enb_res": None,
        }
        if Cf_res is not None:
            item["enb_res"] = round(_enb_from_C(Cf_res[np.ix_(g, g)]), 2)
        sectors.append(item)
        leaders.append(int(g[np.argmax(caps[g])]))
    sectors.sort(key=lambda d: -d["n"])

    # 跨板块龙头等权篮子（每个 n>=5 板块取市值最大者）
    leaders = sorted(set(leaders))
    leaders_payload = None
    if len(leaders) >= 3:
        li = np.array(leaders, dtype=int)
        sub_raw = Cf_raw[np.ix_(li, li)]
        lv = Craw[np.ix_(li, li)][~np.eye(len(li), dtype=bool)]
        lv_fin = lv[np.isfinite(lv)]
        leaders_payload = {
            "symbols": [syms_v[i] for i in leaders],
            "n": len(leaders),
            "enb_raw": round(_enb_from_C(sub_raw), 2),
            "avg_corr_raw": round(float(lv_fin.mean()), 3) if lv_fin.size else None,
            "enb_res": round(_enb_from_C(Cf_res[np.ix_(li, li)]), 2) if Cf_res is not None else None,
        }

    # 跨板块高相关对（>=0.85，取前 15）
    hi_mask = pair_fin & known & ~same & (pair_vals >= 0.85)
    hi_idx = np.flatnonzero(hi_mask)
    order = hi_idx[np.argsort(-pair_vals[hi_idx])][:15]
    top_pairs = [{
        "a": syms_v[iu[0][k]], "b": syms_v[iu[1][k]],
        "sa": str(sec_arr[iu[0][k]]), "sb": str(sec_arr[iu[1][k]]),
        "corr": round(float(pair_vals[k]), 3),
    } for k in order]

    return {
        "meta": {
            "as_of": panel["as_of"],
            "window": W,
            "min_obs": min_obs,
            "n_assets": nv,
            "n_unknown_sector": int((sec_arr == "unknown").sum()),
            "data_source": "biz.asset_klines(1d) 完整 UTC 日线",
        },
        "summary": {
            "avg_corr": round(avg_all, 3),
            "median_corr": round(float(np.median(off_fin)), 3) if off_fin.size else None,
            "p90_corr": round(float(np.percentile(off_fin, 90)), 3) if off_fin.size else None,
            "share_ge_06": round(float((off_fin >= 0.6).mean()), 3) if off_fin.size else None,
            "share_ge_08": round(float((off_fin >= 0.8).mean()), 3) if off_fin.size else None,
            "avg_corr_ex_btc": round(avg_res, 3) if math.isfinite(avg_res) else None,
            "within_sector_avg_corr": round(within_avg, 3) if math.isfinite(within_avg) else None,
            "cross_sector_avg_corr": round(cross_avg, 3) if math.isfinite(cross_avg) else None,
            "n_within_pairs": int(within_vals.size),
            "n_cross_pairs": int(cross_vals.size),
            "leaders_basket": leaders_payload,
        },
        "sectors": sectors,
        "top_cross_pairs": top_pairs,
        "notes": [
            "ENB = n² / ΣC（等权篮子有效独立仓位数），越低说明板块内部分散越无效。",
            "相关矩阵与 ENB 随窗口滚动变化（相邻 90d 相关矩阵元素相关约 0.43），仅反映当前状态，不是静态簇标签。",
            "同板块 vs 跨板块平均相关差异极小（约 0.387 vs 0.390），板块标签几乎不能代表相关性。",
        ],
    }


# ============================================================
# 路由
# ============================================================

@portfolio_risk_bp.route("/portfolio-risk")
def portfolio_risk_page():
    return render_template("portfolio_risk.html", active="portfolio")


@portfolio_risk_bp.route("/api/portfolio-risk/universe")
def api_universe():
    try:
        panel = _get_panel()
        R = panel["R"]
        W = min(90, R.shape[0])
        x = R[-W:]
        dates = panel["dates"][-W:]
        n_fin = np.isfinite(x).sum(axis=0)
        items = []
        for j, s in enumerate(panel["symbols"]):
            if n_fin[j] <= 0:
                continue
            meta = panel["assets"].get(s, {})
            last_idx = np.flatnonzero(np.isfinite(x[:, j]))
            items.append({
                "symbol": s,
                "name": meta.get("name", s),
                "sector": meta.get("sector", "unknown"),
                "cap": meta.get("cap", 0.0),
                "days": int(n_fin[j]),
                "last_date": dates[int(last_idx[-1])] if last_idx.size else None,
            })
        items.sort(key=lambda d: -d["cap"])
        return jsonify({
            "ok": True,
            "meta": {
                "as_of": panel["as_of"],
                "n_assets": len(items),
                "window": W,
                "max_positions": MAX_POSITIONS,
            },
            "items": items,
        })
    except Exception as e:
        logger.exception("portfolio risk universe failed")
        return jsonify({"ok": False, "error": f"加载资产列表失败: {e}"}), 500


@portfolio_risk_bp.route("/api/portfolio-risk/analyze", methods=["POST"])
def api_analyze():
    try:
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "请求体需为 JSON 对象"}), 400
        panel = _get_panel()
        window = _clamp_int(body.get("window"), 30, 180, 90)
        default_min_obs = max(30, int(round(window * 2 / 3)))
        min_obs = _clamp_int(body.get("min_obs"), 10, window, default_min_obs)
        residual = bool(body.get("residual"))
        positions, dropped_in, err = _normalize_positions(body, panel)
        if err:
            return jsonify({"ok": False, "error": err}), 400
        result = analyze_portfolio(panel, positions, window, residual, min_obs)
        result["ok"] = True
        result["dropped"] = dropped_in + result.get("dropped", [])
        return jsonify(result)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        logger.exception("portfolio risk analyze failed")
        return jsonify({"ok": False, "error": f"分析失败: {e}"}), 500


@portfolio_risk_bp.route("/api/portfolio-risk/market")
def api_market():
    try:
        panel = _get_panel()
        window = _clamp_int(request.args.get("window"), 30, 180, 90)
        min_obs = max(30, int(round(window * 2 / 3)))
        key = (panel["as_of"], window, min_obs)
        with _SNAP_LOCK:
            if _SNAP_CACHE.get("key") == key and _SNAP_CACHE.get("data") is not None:
                return jsonify(_SNAP_CACHE["data"])
        data = market_snapshot(panel, window, min_obs)
        data["ok"] = True
        with _SNAP_LOCK:
            _SNAP_CACHE["key"] = key
            _SNAP_CACHE["data"] = data
        return jsonify(data)
    except Exception as e:
        logger.exception("portfolio risk market snapshot failed")
        return jsonify({"ok": False, "error": f"市场快照失败: {e}"}), 500

