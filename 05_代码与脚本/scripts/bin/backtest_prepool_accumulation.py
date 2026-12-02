#!/usr/bin/env python3
"""吸筹结构叠加过滤：能否提纯候选池？（只读；复用 backtest_prepool_oi 那把修好的尺子）

问题
-----------------------------------------------------------------
  候选池命中（chg24∈[10%,30%)+vr≥3+破前4h高点）本身负期望（PF 0.80/0.89）。
  本脚本回答：命中之前若有"吸筹结构"（蓄势形态），能否把池内好的那部分挑出来？

  ★ 关键前置（副官 2026-12-02 提醒）：吸筹与 OI 大概率不正交——
    OI 因子测的是"增仓膨胀幅度"，吸筹期的定义恰是"增仓温和、价格没动"。
    两者可能是同一变量的不同时间截面。所以本脚本不只测"提纯效果"，
    必须同时测三层：
      ① 提纯效果：吸筹组 vs 非吸筹组的后续收益 + Cliff's d
      ② 正交性：吸筹标记 vs oi_chg_24h 的点二列相关 + 两组 OI 分布对比
      ③ 增量信息：吸筹组内 OI 分层 d vs 全样本 d；双重过滤 vs 单纯高 OI
    若②高度相关或③无增量 → 吸筹只是低 OI 的近义词，"叠加过滤"是双重确认，
    测出来再好看也不该上。

吸筹判据（无前视：只用命中前 [−72h,−24h] 蓄势窗口，排除拉升段 [−24h,0]）
-----------------------------------------------------------------
  amp       = (max high − min low) / mean close   over 蓄势窗口   → 越小越窄幅蓄势
  low_lift  = min(low[后半]) / min(low[前半]) − 1                → >0 不破前低
  q_ratio   = mean(q[后半]) / mean(q[前半])                       → <1 缩量
  命中 = amp≤AMP_MAX 且 low_lift≥LOW_LIFT_MIN 且 q_ratio≤Q_RATIO_MAX

  阈值敏感性网格会扫多组 AMP_MAX / Q_RATIO_MAX，避免单一阈值拍脑袋。

尺子（全部沿用 backtest_prepool_oi，v2 四缺陷规避）
-----------------------------------------------------------------
  全 LONG 显式标注 / 双出场口径(EMA7+SL24h + 12h固定持有) / 真MFE(1h high极值)
  / 单笔敏感 / OOS三段带跨度 / Cliff's d

用法
-----------------------------------------------------------------
  python bin/backtest_prepool_accumulation.py --selftest
  python bin/backtest_prepool_accumulation.py --oi-source cg       # 长窗口源（默认）
  python bin/backtest_prepool_accumulation.py --oi-source binance
  python bin/backtest_prepool_accumulation.py --limit 200          # 小样本自测
"""
from __future__ import annotations

import argparse
import sys
import time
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

# 复用已验证的口径（单一事实来源，不重写）
from backtest_prepool_oi import (  # noqa: E402
    build_prepool_events, stat_block, print_oos, pf,
    CHG_LO, CHG_HI, VR_MIN, BRK_H, HOLD12_BARS, MFE_WINDOW_H,
)
from backtest_prescreen_dims import (  # noqa: E402
    fetch_oi_features_cg, fetch_oi_features_sql, COST, HOUR,
)

# 吸筹默认阈值
AMP_MAX = 0.15          # 蓄势 48h 振幅 ≤ 15%
LOW_LIFT_MIN = 0.0      # 低点不破前低
Q_RATIO_MAX = 1.0       # 后半段均量 ≤ 前半段（缩量/平量）
ACC_LOOKBACK_H = 72     # 回看起点
ACC_EXCLUDE_H = 24      # 排除最近 24h 拉升段

# 敏感性网格
AMP_GRID = (0.10, 0.15, 0.20)
QR_GRID = (0.8, 1.0, 1.3)


# ----------------------------------------------------------------- 吸筹特征（无前视）
def accum_features(arr: dict, k: int) -> dict | None:
    """信号 bar k 之前 [−72h,−24h] 蓄势窗口的吸筹特征；不碰 k 及其后任何 bar。"""
    t, h, l, c, q = arr["t"], arr["h"], arr["l"], arr["c"], arr["q"]
    t_sig_bar = int(t[k])
    lo_t, hi_t = t_sig_bar - ACC_LOOKBACK_H * HOUR, t_sig_bar - ACC_EXCLUDE_H * HOUR
    js = np.nonzero((t >= lo_t) & (t < hi_t))[0]
    if len(js) < 24:  # 蓄势窗口至少 24 根 1h bar
        return None
    seg_h, seg_l, seg_c, seg_q = h[js], l[js], c[js], q[js]
    mid = len(js) // 2
    base = float(np.mean(seg_c))
    if base <= 0:
        return None
    amp = float((np.max(seg_h) - np.min(seg_l)) / base)
    low_a, low_b = float(np.min(seg_l[:mid])), float(np.min(seg_l[mid:]))
    low_lift = low_b / low_a - 1.0 if low_a > 0 else np.nan
    qa, qb = float(np.mean(seg_q[:mid])), float(np.mean(seg_q[mid:]))
    q_ratio = qb / qa if qa > 0 else np.nan
    return {"acc_amp": amp, "acc_low_lift": low_lift, "acc_q_ratio": q_ratio,
            "acc_bars": len(js)}


def is_acc(f: dict, amp_max: float = AMP_MAX, low_min: float = LOW_LIFT_MIN,
           q_max: float = Q_RATIO_MAX) -> bool:
    return (np.isfinite(f["acc_amp"]) and f["acc_amp"] <= amp_max
            and np.isfinite(f["acc_low_lift"]) and f["acc_low_lift"] >= low_min
            and np.isfinite(f["acc_q_ratio"]) and f["acc_q_ratio"] <= q_max)


# ----------------------------------------------------------------- 统计量
def cliffs_d(a, b) -> float | None:
    """Cliff's d = P(a>b) − P(a<b)；a=吸筹组, b=非吸筹组（收益数组）。"""
    a = np.asarray(a, float)
    b = np.asarray(b, float)
    if len(a) < 10 or len(b) < 10:
        return None
    return float(np.sign(a[:, None] - b[None, :]).mean())


def point_biserial(binary, cont) -> float | None:
    """点二列相关：吸筹标记(0/1) vs 连续变量(oi_chg)。"""
    x = np.asarray(binary, float)
    y = np.asarray(cont, float)
    ok = np.isfinite(y)
    if ok.sum() < 30 or x[ok].std() == 0 or y[ok].std() == 0:
        return None
    return float(np.corrcoef(x[ok], y[ok])[0, 1])


def acc_nets(rows: list[dict], key_ret: str) -> tuple[np.ndarray, np.ndarray]:
    a = np.array([r[key_ret] - COST for r in rows if r.get("is_acc") and key_ret in r])
    b = np.array([r[key_ret] - COST for r in rows if not r.get("is_acc") and key_ret in r])
    return a, b


def oi_quartile_d(rows: list[dict], key: str, key_ret: str) -> float | None:
    """给定子样本内做 OI 四分位，返回 Q4−Q1 的 Cliff's d。"""
    vals = [(r[key], r) for r in rows if key in r and np.isfinite(r[key]) and key_ret in r]
    if len(vals) < 60:
        return None
    arr_v = np.array([v for v, _ in vals])
    q25, q75 = np.percentile(arr_v, [25, 75])
    q1 = [r for v, r in vals if v <= q25]
    q4 = [r for v, r in vals if v > q75]
    n1 = np.array([r[key_ret] - COST for r in q1])
    n4 = np.array([r[key_ret] - COST for r in q4])
    if len(n1) < 15 or len(n4) < 15:
        return None
    return float(np.sign(n4[:, None] - n1[None, :]).mean())


def head(title: str) -> None:
    print()
    print("=" * 120)
    print(title)
    print("=" * 120)


# ----------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true", help="纯本地自检，不连库")
    ap.add_argument("--limit", type=int, default=0, help="只扫前 N 个币（自测）")
    ap.add_argument("--oi-source", choices=["binance", "cg", "both"], default="cg")
    args = ap.parse_args()

    if args.selftest:
        assert CHG_LO == 0.10 and CHG_HI == 0.30 and VR_MIN == 3.0
        assert AMP_MAX == 0.15 and LOW_LIFT_MIN == 0.0 and Q_RATIO_MAX == 1.0
        assert ACC_EXCLUDE_H == 24 and ACC_LOOKBACK_H == 72
        # 合成：96 根 1h。bar[0:56] 窄幅横盘缩量(吸筹)，bar[56:96] 才拉升。
        # 信号 k=80 → 蓄势窗口 [t[80]-72h, t[80]-24h] = bar[8:56]，全在拉升之前。
        t = np.arange(96, dtype=np.int64) * HOUR
        rng = np.random.default_rng(42)
        c_pre = 100 + np.arange(56) * 0.01 + rng.normal(0, 0.2, 56)
        c = np.concatenate([c_pre, np.linspace(c_pre[-1], c_pre[-1] * 1.18, 40)])
        h = c + 0.3
        l = c - 0.3
        q = np.concatenate([np.ones(56) * 1e6, np.ones(40) * 3e6])
        arr = {"t": t, "c": c, "h": h, "l": l, "q": q}
        f = accum_features(arr, 80)
        assert f is not None and f["acc_bars"] >= 24
        assert np.isfinite(f["acc_amp"]) and np.isfinite(f["acc_q_ratio"])
        assert is_acc(f), f
        # 纯窄幅横盘币应命中；拉升段不能被算进 amp（若计入，amp 会显著变大）
        assert cliffs_d(list(range(1, 11)), list(range(10))) > 0
        rb = point_biserial([1, 0] * 20, [0.1, 0.9] * 20)  # 40 样本，强负相关
        assert rb is not None and -1 <= rb <= 1 and rb < -0.5, rb
        print("[selftest] 吸筹判据(无前视窗口)/Cliff's d/点二列 纯函数通过；未连库")
        return 0

    t0 = time.time()
    from backtest_prescreen_dims import DATA_1H
    files = sorted(DATA_1H.glob("*.csv"))
    if args.limit:
        files = files[:args.limit]
    print(f"[data] 1h 文件 {len(files):,}；重建候选池事件（本地 K 线，不连库）...", flush=True)
    rows, arr_cache = build_prepool_events(files)
    if len(rows) < 40:
        print("[warn] 候选池事件不足 40，检验无意义")
        return 1
    print(f"[data] 候选池事件 {len(rows):,}（{len(arr_cache):,} 币），用时 {time.time()-t0:.0f}s", flush=True)

    # 给每个事件打吸筹特征（无前视：只用 arr_cache 中 k 之前的 bar）
    n_feat = 0
    for r in rows:
        arr = arr_cache.get(r["sym"])
        if arr is None:
            continue
        k = int(np.searchsorted(arr["t"], r["eo"]))
        if k >= len(arr["t"]) or int(arr["t"][k]) != r["eo"]:
            continue
        f = accum_features(arr, k)
        if f is None:
            continue
        r.update(f)
        r["is_acc"] = is_acc(f)
        n_feat += 1
    rows = [r for r in rows if "is_acc" in r]
    print(f"[data] 吸筹特征覆盖 {n_feat:,}/{len(rows):,}；命中吸筹 {sum(r['is_acc'] for r in rows):,} "
          f"({100*sum(r['is_acc'] for r in rows)/len(rows):.1f}%)", flush=True)

    # ── ① 提纯效果 ──
    head("① 提纯效果：吸筹组 vs 非吸筹组（全样本，双出场口径）")
    acc = [r for r in rows if r["is_acc"]]
    non = [r for r in rows if not r["is_acc"]]
    d_ema = cliffs_d(*acc_nets(rows, "ret"))
    d_12h = cliffs_d(*acc_nets(rows, "ret_12h"))
    print(f"  Cliff's d (吸筹−非吸筹): EMA24h={d_ema:+.3f}  12h={d_12h:+.3f}")
    for key_ret, tag in (("ret", "EMA7+SL10%+24h"), ("ret_12h", "12h 固定持有")):
        print(f"\n  ── {tag} ──")
        stat_block(acc, f"吸筹组", key_ret)
        stat_block(non, f"非吸筹组", key_ret)
    print("\n  OOS 三段（吸筹组，看是否稳定）：")
    print_oos(acc, "吸筹EMA24h", "ret")
    print_oos([r for r in acc if "ret_12h" in r], "吸筹12h", "ret_12h")

    # ── OI 特征（两源）──
    ev_pairs = [(r["sym"], r["t_sig"]) for r in rows]
    sources = []
    if args.oi_source in ("binance", "both"):
        sources.append(("binance", "oi_chg_24h", fetch_oi_features_sql(ev_pairs)))
    if args.oi_source in ("cg", "both"):
        sources.append(("cg", "oi_chg_24h", fetch_oi_features_cg(ev_pairs)))

    for src_name, oi_key, feats in sources:
        enriched = []
        for r in rows:
            f = feats.get((r["sym"], r["t_sig"]))
            if f and oi_key in f:
                enriched.append({**r, **f})
        head(f"②③④ 吸筹 × OI（{src_name}：{oi_key}）—— 有 OI 特征 {len(enriched):,}/{len(rows):,}")
        if len(enriched) < 60:
            print("  ⚠ 样本不足 60，跳过")
            continue
        ea = [r for r in enriched if r["is_acc"]]
        en = [r for r in enriched if not r["is_acc"]]
        print(f"  吸筹组 n={len(ea):,}  非吸筹组 n={len(en):,}")

        # ② 正交性
        v_all = np.array([r[oi_key] for r in enriched])
        rb = point_biserial([1.0 if r["is_acc"] else 0.0 for r in enriched], v_all)
        med_a = float(np.median([r[oi_key] for r in ea])) if ea else float("nan")
        med_n = float(np.median([r[oi_key] for r in en])) if en else float("nan")
        print(f"\n  ── ② 正交性检验 ──")
        print(f"  点二列相关(吸筹标记 vs {oi_key}) = {rb:+.3f}" if rb is not None else "  点二列相关 = N/A")
        print(f"  OI 中位: 吸筹组={100*med_a:+.2f}%  非吸筹组={100*med_n:+.2f}%  差={100*(med_a-med_n):+.2f}pp")
        if rb is not None and abs(rb) >= 0.20:
            print("  ⚠⚠ 中度以上相关 → 吸筹与该 OI 特征不正交，叠加过滤可能是双重确认")
        elif rb is not None and abs(rb) >= 0.10:
            print("  ⚠ 弱相关 → 部分重叠，需看③增量信息定夺")
        else:
            print("  ✅ 近似正交 → 吸筹携带独立信息")

        # ③ 增量信息
        print(f"\n  ── ③ 增量信息：{oi_key} 在两组内的区分力 ──")
        for key_ret, tag in (("ret", "EMA24h"), ("ret_12h", "12h")):
            d_all = oi_quartile_d(enriched, oi_key, key_ret)
            d_acc = oi_quartile_d(ea, oi_key, key_ret)
            d_non = oi_quartile_d(en, oi_key, key_ret)
            fmt = lambda x: f"{x:+.3f}" if x is not None else "N/A"
            print(f"  {tag:8s} 全样本 d={fmt(d_all)}  吸筹组内 d={fmt(d_acc)}  非吸筹组内 d={fmt(d_non)}")

        # 双重过滤 vs 单纯高 OI
        print(f"\n  ── ③b 双重过滤（吸筹 ∩ 高OI）vs 单纯高OI ──")
        q75 = float(np.percentile(v_all, 75))
        hi_all = [r for r in enriched if r[oi_key] > q75]
        hi_acc = [r for r in enriched if r[oi_key] > q75 and r["is_acc"]]
        hi_non = [r for r in enriched if r[oi_key] > q75 and not r["is_acc"]]
        for key_ret, tag in (("ret", "EMA24h"), ("ret_12h", "12h")):
            print(f"    [{tag}]")
            for label, grp in (("单纯高OI(全部)", hi_all), ("吸筹∩高OI", hi_acc), ("非吸筹∩高OI", hi_non)):
                net = np.array([r[key_ret] - COST for r in grp if key_ret in r])
                if len(net) < 8:
                    print(f"      {label:16s} n={len(net):4d} 样本不足")
                    continue
                print(f"      {label:16s} n={len(net):4d} 胜={100*(net>0).mean():5.1f}% "
                      f"均={100*net.mean():+6.2f}% PF={pf(net):5.2f}")

    # ── ④ 阈值敏感性 ──
    head("④ 阈值敏感性：不同吸筹定义下的提纯效果（EMA24h / 12h 均净差，吸筹−非吸筹）")
    print("  AMP_MAX  Q_RATIO  吸筹n    占比     ΔEMA24h     Δ12h     d(EMA)")
    for amp in AMP_GRID:
        for qr in QR_GRID:
            flags = [is_acc(r, amp_max=amp, q_max=qr) for r in rows]
            sub = [dict(r, is_acc=fl) for r, fl in zip(rows, flags)]
            na = sum(flags)
            a_ret, n_ret = acc_nets(sub, "ret")
            a12, n12 = acc_nets(sub, "ret_12h")
            de = float(a_ret.mean() - n_ret.mean()) if len(a_ret) and len(n_ret) else float("nan")
            d12 = float(a12.mean() - n12.mean()) if len(a12) and len(n12) else float("nan")
            dd = cliffs_d(a_ret, n_ret)
            print(f"  {amp:7.2f}  {qr:7.2f}  {na:6d}  {100*na/len(rows):5.1f}%  "
                  f"{100*de:+8.2f}pp {100*d12:+7.2f}pp  {dd:+.3f}" if dd is not None else
                  f"  {amp:7.2f}  {qr:7.2f}  {na:6d}  {100*na/len(rows):5.1f}%  "
                  f"{100*de:+8.2f}pp {100*d12:+7.2f}pp  N/A")

    print(f"\n[done] 总用时 {time.time()-t0:.0f}s。回测只读，未改任何数据。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
