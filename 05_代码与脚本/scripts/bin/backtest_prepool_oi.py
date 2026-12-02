#!/usr/bin/env python3
"""候选池 × OI 关系回测（只读；尺子按 2026-11-28 影子报告复核意见修正）。

问题
-----------------------------------------------------------------
  候选池（chg24∈[10%,30%) + 1h 量比≥3 + 收盘破前 4h 高点）是新入场源。
  本脚本回答：信号时刻可观测的 OI 变化率，对候选池后续收益有没有区分力？
    有 → OI 可作候选池的二次筛选（转正依据）
    无 → 候选池只做母池扩张，OI 不参与

  同时对照全 A/B 事件池（chg24≥30%/50%），看 OI 区分力是候选池特有还是全池共性。

候选池口径（严格镜像 scan_gainer_prepool.py / scan_gainers_v2.py）
-----------------------------------------------------------------
  chg24 = c[k]/c[24h前最近bar] − 1（回看上限 36h）
  vr    = quote_vol[k] / 前 20 根 1h 均量
  破前高 = close[k] > max(high[k−4:k])
  冷却  = 同币 24h

尺子（v2 复核四缺陷全部规避）
-----------------------------------------------------------------
  ① 方向混淆：候选池本身是涨幅榜 → 全 LONG，无方向分层问题；仍显式输出方向标签。
  ② 出场规则混淆：并列两套口径——
       EMA7+SL10%+24h（实盘现行 simulate）
       12h 固定持有（与历史回测对齐，signal bar 收盘进 → 第 12 根 1h 收盘出）
  ③ ret_gross 冒充 MFE：真 MFE 用 [t_sig, +24h] 1h high 极值（LONG 取 max）。
  ④ 单笔主导：输出最大单笔贡献占比 + 去掉后 PF/胜率 + 独立符号数。
  外加：OOS 三段必标跨度天数（短窗口 → 同一段行情切三刀警示）；Cliff's d。

OI 源（无前视：所有桶 ≤ t_sig）
-----------------------------------------------------------------
  binance = biz.oi_cvd_snapshot（5m，2026-08 起，约 68 天）
  cg      = biz.cg_oi_hist     （12h，2025-10~2026-10，约 360 天）

用法
-----------------------------------------------------------------
  python bin/backtest_prepool_oi.py --selftest       # 纯本地自检（不连库）
  python bin/backtest_prepool_oi.py                   # 全量，两源
  python bin/backtest_prepool_oi.py --oi-source cg   # 只跑长窗口源
  python bin/backtest_prepool_oi.py --limit 80       # 小样本自测
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

# 复用现成口径函数（单一事实来源，不重写）
from backtest_pre_signal import (  # noqa: E402
    read_1h, chg24_series, vr_series, hi_prev, pre_mask, dedupe,
    rich, line, load_ab,
)
from backtest_exit_variants import simulate  # noqa: E402
from backtest_prescreen_dims import (  # noqa: E402
    fetch_oi_features_sql, fetch_oi_features_cg, seg3_detail, tstat,
    DATA_1H, CFG, N_H, COOL, COST, HOUR,
)

# 候选池阈值（与 scan_gainer_prepool.py 完全一致）
CHG_LO, CHG_HI = 0.10, 0.30
VR_MIN, BRK_H = 3.0, 4
HOLD12_BARS = 12
MFE_WINDOW_H = 24


# ----------------------------------------------------------------- 12h 固定持有 + 真 MFE
def exit12_and_mfe(arr: dict, k: int, entry: float) -> tuple[float | None, float | None] | None:
    """signal bar 收盘进 → 第 12 根 1h 收盘出；真 MFE = 24h 内 high 极值。

    返回 (ret_12h_gross, mfe_true) 或 None（数据不足）。
    """
    t, c, h = arr["t"], arr["c"], arr["h"]
    n = len(t)
    j12 = k + HOLD12_BARS
    if j12 >= n:
        return None
    # 无前视：入场在 signal bar 收盘（t[k]+1h），第 12 根收盘在 t[k]+12h
    if t[j12] - t[k] != HOLD12_BARS * HOUR:
        return None
    ret12 = float(c[j12] / entry - 1.0)
    j_end = min(n, k + MFE_WINDOW_H + 1)
    hi_seg = h[k + 1:j_end]
    mfe_true = float(np.max(hi_seg) / entry - 1.0) if len(hi_seg) else None
    return ret12, mfe_true


# ----------------------------------------------------------------- 事件重建
def build_prepool_events(files: list[Path]) -> tuple[list[dict], dict[str, dict]]:
    """扫本地 1h K 线重建候选池命中事件。返回 (事件列表, symbol→arr 缓存)。"""
    rows: list[dict] = []
    arr_cache: dict[str, dict] = {}
    for fi, path in enumerate(files, 1):
        sym = path.stem.replace("-", "")
        arr = read_1h(path)
        if arr is None or len(arr["t"]) < 60:
            continue
        t, c, h = arr["t"], arr["c"], arr["h"]
        chg = chg24_series(t, c)
        vr = vr_series(arr["q"])
        hi = hi_prev(h, BRK_H)
        m = pre_mask(chg, vr, hi, c, CHG_LO, CHG_HI, VR_MIN, BRK_H)
        ks = dedupe(np.nonzero(m)[0], t, COOL)
        if not ks:
            continue
        arr_cache[sym] = arr  # 供后续 exit12/MFE 复用
        for k in ks:
            t_sig = int(t[k]) + HOUR
            entry = float(c[k])
            e = {"sym": sym, "t_sig": t_sig, "eo": int(t[k]),
                 "entry": entry, "chg24": float(chg[k]), "vr": float(vr[k])}
            # EMA7+SL+24h（实盘口径）
            nl = simulate(arr, k, entry, N_H, CFG, "PRE")
            if nl:
                e["ret"], e["reason"], e["hold"], e["_sim_mfe"] = nl[0], nl[1], nl[2], nl[3]
            # 12h 固定持有 + 真 MFE
            x = exit12_and_mfe(arr, k, entry)
            if x:
                e["ret_12h"], e["mfe_true"] = x
            rows.append(e)
        if fi % 200 == 0:
            print(f"  .. 扫 {fi}/{len(files)} 币  候选事件 {len(rows):,}", flush=True)
    return rows, arr_cache


# ----------------------------------------------------------------- 统计输出
def pf(net: np.ndarray) -> float:
    loss = -net[net < 0].sum()
    return float(net[net > 0].sum() / loss) if loss > 0 else float("inf")


def stat_block(recs: list[dict], tag: str, key_ret: str = "ret") -> dict | None:
    """一组统计：n/胜/均/PF/单笔敏感/OOS三段（带跨度）。"""
    if not recs:
        print(f"  {tag:30s} n=0 —— 无样本")
        return None
    net = np.array([r[key_ret] - COST for r in recs if key_ret in r])
    if len(net) == 0:
        print(f"  {tag:30s} n=0 —— 该口径无样本")
        return None
    kk = max(1, len(recs) // 3)
    segs = []
    for g in (recs[:kk], recs[kk:2 * kk], recs[2 * kk:]):
        sub = [r[key_ret] - COST for r in g if key_ret in r]
        segs.append(float(np.mean(sub)) if sub else 0.0)
    tt = tstat(net)
    pos = net[net > 0]
    top = float(net.max()) if len(net) else 0.0
    contrib = float(top / pos.sum()) if pos.sum() > 0 else 0.0
    ex = net[net != top]
    d = {
        "n": len(net), "win": 100 * float((net > 0).mean()),
        "mean": 100 * float(net.mean()), "med": 100 * float(np.median(net)),
        "PF": pf(net), "t": tt, "segs": segs,
        "top": 100 * top, "contrib": 100 * contrib,
        "ex_pf": pf(ex) if len(ex) else float("inf"),
        "ex_win": 100 * float((ex > 0).mean()) if len(ex) else 0.0,
        "n_sym": len({r["sym"] for r in recs}),
    }
    print(f"  {tag:30s} n={d['n']:5d} 胜={d['win']:5.1f}% 均={d['mean']:+6.2f}% "
          f"中位={d['med']:+6.2f}% PF={d['PF']:5.2f} t={tt:+5.2f}")
    print(f"  {'':30s}   单笔: 最大{d['top']:+.1f}% 贡献{d['contrib']:.0f}% "
          f"→ 去掉后 PF={d['ex_pf']:.2f} 胜={d['ex_win']:.1f}% (符号{d['n_sym']}/{d['n']})")
    return d


def print_oos(recs: list[dict], tag: str, key_ret: str) -> None:
    det = seg3_detail([{"eo": r["t_sig"], "ret": r[key_ret]} for r in recs])
    if len(det) < 3:
        print(f"    {tag} OOS: 样本不足（{len(det)} 段）")
        return
    tot = (max(r["t_sig"] for r in recs) - min(r["t_sig"] for r in recs)) / 86400.0
    means = [d["mean"] for d in det]
    flag = "✅同号" if all(m > 0 for m in means) or all(m < 0 for m in means) else "⚠不同号"
    print(f"    {tag} OOS 三段: " + " / ".join(
        f"n{d['n']} {d['mean'] * 100:+.2f}%({d['span_days']:.0f}天)" for d in det)
        + f"  {flag} 总跨度{tot:.0f}天"
        + ("  ⚠⚠短窗口切三刀，非跨环境泛化" if tot < 120 else ""))


def strat_oi(rows: list[dict], key: str, tag: str, key_ret: str = "ret") -> None:
    """按 OI 特征四分位分层，看收益是否单调 + Cliff's d。"""
    vals = [(r[key], r) for r in rows if key in r and np.isfinite(r[key])]
    if len(vals) < 40:
        print(f"\n  [skip] {key} 样本不足（{len(vals)}）")
        return
    arr_v = np.array([v for v, _ in vals])
    qs = np.percentile(arr_v, [25, 50, 75])
    edges = [-np.inf] + list(qs) + [np.inf]
    print(f"\n  ── {tag} {key}（n={len(vals)}，四分位切点 "
          f"{qs[0]*100:+.2f}/{qs[1]*100:+.2f}/{qs[2]*100:+.2f}%）")
    for i in range(4):
        lo, hi = edges[i], edges[i + 1]
        m = (arr_v > lo) & (arr_v <= hi) if i > 0 else (arr_v <= hi)
        sub = [r for (v, r), keep in zip(vals, m) if keep]
        if len(sub) < 8:
            print(f"    Q{i+1} n={len(sub):4d} 样本不足")
            continue
        net = np.array([r[key_ret] - COST for r in sub if key_ret in r])
        if len(net) == 0:
            continue
        print(f"    Q{i+1} n={len(net):4d} 胜={100*(net>0).mean():5.1f}% "
              f"均={100*net.mean():+6.2f}% PF={pf(net):5.2f} "
              f"OI中位={100*np.median([r[key] for r in sub]):+.2f}%")
    # Cliff's d：Q4 vs Q1（高 OI vs 低 OI）
    q1 = [r for (v, r), k in zip(vals, (arr_v <= edges[1])) if k]
    q4 = [r for (v, r), k in zip(vals, (arr_v > edges[3])) if k]
    if len(q1) >= 10 and len(q4) >= 10:
        n1 = np.array([r[key_ret] - COST for r in q1 if key_ret in r])
        n4 = np.array([r[key_ret] - COST for r in q4 if key_ret in r])
        if len(n1) < 10 or len(n4) < 10:
            return
        gt = float(np.sign(n4[:, None] - n1[None, :]).mean())
        print(f"    Q4−Q1 Cliff's d = {gt:+.3f} "
              f"({'★有区分度' if abs(gt)>=0.10 else '弱' if abs(gt)>=0.05 else '无区分力'})")


# ----------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true", help="纯本地自检，不连库")
    ap.add_argument("--limit", type=int, default=0, help="只扫前 N 个币（自测）")
    ap.add_argument("--oi-source", choices=["binance", "cg", "both"], default="both")
    ap.add_argument("--no-ab", action="store_true", help="跳过 A/B 对照池")
    args = ap.parse_args()

    if args.selftest:
        assert CHG_LO == 0.10 and CHG_HI == 0.30 and VR_MIN == 3.0 and BRK_H == 4
        assert HOLD12_BARS == 12 and MFE_WINDOW_H == 24
        # 造一段合成数据验 pre_mask + exit12
        t = np.arange(60, dtype=np.int64) * HOUR
        c = np.linspace(90, 120, 60)
        h = c * 1.01
        arr = {"t": t, "c": c, "h": h, "l": c * 0.99, "q": np.ones(60) * 1e6}
        chg = chg24_series(t, c)
        vr = vr_series(arr["q"])
        hi = hi_prev(h, BRK_H)
        m = pre_mask(chg, vr, hi, c, CHG_LO, CHG_HI, VR_MIN, BRK_H)
        assert m.dtype == bool and len(m) == 60
        x = exit12_and_mfe(arr, 30, float(c[30]))
        assert x is not None and np.isfinite(x[0]) and np.isfinite(x[1])
        print(f"[selftest] 候选池阈值 chg24∈[10%,30%) vr≥{VR_MIN} 破前{BRK_H}h；"
              f"pre_mask/exit12/MFE 纯函数通过；未连库")
        return 0

    t0 = time.time()
    files = sorted(DATA_1H.glob("*.csv"))
    if args.limit:
        files = files[:args.limit]
    print(f"[data] 1h 文件 {len(files):,}；候选池 chg24∈[10%,30%) vr≥{VR_MIN} 破前{BRK_H}h")
    print("[data] 重建候选池事件（本地 K 线，不连库）...", flush=True)
    rows, arr_cache = build_prepool_events(files)
    print(f"[data] 候选池命中事件 {len(rows):,}（覆盖 {len(arr_cache):,} 币），"
          f"用时 {time.time()-t0:.0f}s", flush=True)
    if len(rows) < 40:
        print("[warn] 候选池事件不足 40，分层检验无意义")
        return 1

    t_sig_lo = min(r["t_sig"] for r in rows)
    t_sig_hi = max(r["t_sig"] for r in rows)
    print(f"[data] 信号时间窗 {datetime.fromtimestamp(t_sig_lo, timezone.utc):%Y-%m-%d} ~ "
          f"{datetime.fromtimestamp(t_sig_hi, timezone.utc):%Y-%m-%d}")

    # ── Q0 基准（候选池全样本，两种出场口径）──
    print()
    print("=" * 128)
    print("Q0 候选池基准（全命中事件；成本 0.3%/笔）")
    print("=" * 128)
    stat_block(rows, "EMA7+SL10%+24h（实盘口径）", "ret")
    stat_block([r for r in rows if "ret_12h" in r], "12h 固定持有（回测口径）", "ret_12h")
    print_oos(rows, "EMA24h", "ret")
    print_oos([r for r in rows if "ret_12h" in r], "12h", "ret_12h")

    # ── OI 特征（两源）──
    ev_pairs = [(r["sym"], r["t_sig"]) for r in rows]
    sources = []
    if args.oi_source in ("binance", "both"):
        sources.append(("binance", "oi_chg_6h/12h/24h", fetch_oi_features_sql(ev_pairs)))
    if args.oi_source in ("cg", "both"):
        sources.append(("cg", "oi_chg_24h/48h/72h", fetch_oi_features_cg(ev_pairs)))

    for src_name, src_desc, feats in sources:
        enriched = []
        for r in rows:
            f = feats.get((r["sym"], r["t_sig"]))
            if f and any(k.startswith("oi_chg_") for k in f):
                enriched.append({**r, **f})
        print()
        print("=" * 128)
        print(f"Q1 候选池 × OI（{src_name}：{src_desc}）—— 有 OI 特征样本 {len(enriched):,}/{len(rows):,}")
        print("=" * 128)
        if len(enriched) < 40:
            print("  ⚠ 样本不足 40，无法分层；跳过")
            continue
        # 覆盖率按窗口
        for key in [k for k in enriched[0] if k.startswith("oi_chg_")]:
            n = sum(1 for r in enriched if key in r)
            print(f"  {key:14s} 覆盖 {n:,}/{len(enriched):,} ({100*n/len(enriched):.0f}%)")
        oi_keys = [k for k in enriched[0] if k.startswith("oi_chg_")]
        for key in oi_keys:
            strat_oi(enriched, key, f"{src_name} 候选池", "ret")
            strat_oi(enriched, key, f"{src_name} 候选池", "ret_12h")

        # 与 A/B 对照池比较同一 OI 源的区分力（若未跳过）
        if not args.no_ab:
            ab = load_ab()
            ab_events = []
            for sym, evs in ab.items():
                for e in evs:
                    if e["sig"] in ("A", "B"):
                        ab_events.append((sym, e["eo"] + HOUR))
            print(f"\n  [A/B对照] 事件 {len(ab_events):,}，拉同一 OI 源特征...")
            ab_feats = (fetch_oi_features_sql(ab_events) if src_name == "binance"
                        else fetch_oi_features_cg(ab_events))
            print(f"  [A/B对照] 得到 {len(ab_feats):,} 个事件点")
            # A/B 池 strat 需要 ret 字段，用 prescreen_dims 的口径重算太重；
            # 这里只比较 OI 分布与覆盖，区分力结论以历史 backtest_prescreen_dims.py 为准
            for key in oi_keys:
                vv = np.array([f[key] for f in ab_feats.values() if key in f])
                cv = np.array([r[key] for r in enriched if key in r])
                if len(vv) > 20 and len(cv) > 20:
                    print(f"  {key:14s} A/B中位={100*np.median(vv):+.2f}% "
                          f"候选池中位={100*np.median(cv):+.2f}% "
                          f"(候选池较高? {'是' if np.median(cv)>np.median(vv) else '否'})")

    print(f"\n[done] 总用时 {time.time()-t0:.0f}s。回测只读，未改任何数据。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
