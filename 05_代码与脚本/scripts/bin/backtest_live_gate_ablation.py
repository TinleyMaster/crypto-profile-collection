#!/usr/bin/env python3
"""实盘口径入场闸门消融回测（2026-12-19）。

背景：2026-11-11~12 实盘 46 笔成交中 31 笔亏损，实盘归因发现候选闸门（vr_1h 上限、
24h 成交额下限、资金费率拥挤度、chg1h 垂直加速、组合）在 31 笔小样本上有效。
本脚本在**全历史 5,009 事件**上、当前实盘口径（限价 +0.5% 放弃 / SL10 / EMA7 线破 /
同币不叠仓 / 0.3% 成本）下做逐因子消融与三段样本外检验，用来判定哪些闸门值得上线。

数据源（均为本地/一次性缓存，不调 API）：
  scripts/data/_green2_events.csv      事件级 lim_/nl_ 结果（backtest_momentum_gate.py 产物）
  scripts/data/_gate_features.csv      本脚本配套特征：vr/chg1h/vol24/dd/pre_pool/b_struct/funding
                                       （由 _build_gate_features.py 生成，字段口径见该脚本）

口径：
  - 入场/出场结果直接取 lim_*（信号价×0.995 GTC 限价，60min 未成交放弃，SL10 + EMA7 线破）
  - 同币不叠仓：同一 (sym, sig) 上一笔未平仓则跳过新事件
  - 基准（base）：仅同币不叠仓
  - 现行（live）：base + 现行闸门（5m 动量 + A 档 dd 弱动能档 + A 档 pre_pool + B 档 90d 结构位）
  - 候选闸门：在 live 基础上再叠加单因子/组合，输出放行组 vs 拦截组 + 分段 OOS 统计
  - a_chase 命中分组（2026-12-19 看板配套）：A 档 live 放行集按
    chg1h_only / vol24_only / funding_only / multi / none / fail_open 分组输出固定
    schema（GROUP_COLS），并写 CSV（默认 scripts/data/a_chase_hit_groups.csv）供周报读；
    另对 fail_open 行（特征缺失）输出缺失项分布，真实漏拦须补齐特征重算，线上 SQL 只做粗口径告警。

用法：
  python bin/backtest_live_gate_ablation.py
  python bin/backtest_live_gate_ablation.py --out C:\\Users\\SuperTing\\Downloads\\_gate_ablation_result.txt
  python bin/backtest_live_gate_ablation.py --group-csv ""     # 不写分组 CSV
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent.parent / "data"
FEAT = DATA / "_gate_features.csv"

DAY = 86400
PERIODS = [
    ("ALL", 0, 10**12),
    ("TRAIN(22-11~24-12)", 0, 1735689600),            # < 2025-01-01 UTC
    ("OOS1(2025)", 1735689600, 1767225600),           # 2025-01-01 ~ 2026-01-01
    ("OOS2(2026)", 1767225600, 10**12),               # >= 2026-01-01
]


def load() -> pd.DataFrame:
    if not FEAT.exists():
        raise SystemExit(f"缺少特征缓存 {FEAT}，先运行 _build_gate_features.py 生成")
    df = pd.read_csv(FEAT)
    df = df[df["lim_filled"].astype(str).str.lower().isin(["true", "1"])].copy()
    df["lim_ret"] = pd.to_numeric(df["lim_ret"], errors="coerce")
    df["lim_mfe"] = pd.to_numeric(df["lim_mfe"], errors="coerce")
    df = df.dropna(subset=["lim_ret"]).sort_values(["sym", "sig", "eo"]).reset_index(drop=True)
    return df


def weight(r) -> float:
    """相对名义权重：A 满 1.0 / A 半 0.5（chg24∈[50%,75%)）/ B 1/3。"""
    if r.sig == "A":
        return 0.5 if 0.50 <= r.chg24 < 0.75 else 1.0
    return 1.0 / 3.0


def no_overlap(df: pd.DataFrame, keep_mask: pd.Series) -> pd.DataFrame:
    """按被放行的事件流做同币不叠仓（拦截信号不占仓）。"""
    last_exit: dict[tuple, int] = {}
    keep = np.zeros(len(df), dtype=bool)
    for i, r in enumerate(df.itertuples(index=False)):
        if not keep_mask.iloc[i]:
            continue
        k = (r.sym, r.sig)
        if r.eo < last_exit.get(k, -1):
            continue
        keep[i] = True
        last_exit[k] = int(r.lim_exit) if pd.notna(r.lim_exit) else int(r.eo) + 86400
    return df[keep].copy()


def live_mask(df: pd.DataFrame) -> pd.Series:
    """现行实盘闸门（尽力按 1h/5m 特征复刻 execute_gainers_v2 的闸门链）。"""
    ok = pd.Series(True, index=df.index)
    # ③ 5m 动量闸门：r30>=0 或 上根 5m 涨幅>2%（特征缺失 fail-open）
    mom = (df["ret30"] >= 0) | (df["last5"] > 0.02) | df["ret30"].isna()
    ok &= mom.fillna(True)
    isA = df["sig"] == "A"
    # ④ A 档弱动能档回撤闸门：chg24∈[50,75) 且 dd>=5% → 拦截
    dd_block = isA & df["chg24"].between(0.50, 0.75, inclusive="left") & (df["dd"] >= 0.05)
    ok &= ~dd_block.fillna(False)
    # ⑤ A 档前置渐进形态闸门：数据不足 fail-open，否则需要 pre_hits>=1
    pre_block = isA & (df["pre_insuf"] == 0) & (df["pre_hits"] < 1)
    ok &= ~pre_block
    # ⑥ B 档 90d 结构位闸门：上市不足 90d fail-closed；未突破拦截
    b_block = (~isA) & ((df["b_insuf"] == 1) | (df["b_brk"] != 1))
    ok &= ~b_block
    return ok


def stats(d: pd.DataFrame, label: str) -> dict:
    if d.empty:
        return dict(label=label, n=0)
    r = d["lim_ret"].astype(float)
    pos = r[r > 0].sum()
    neg = -r[r < 0].sum()
    w = d.apply(weight, axis=1).to_numpy(float)
    cum = (r.to_numpy() * w).sum()
    curve = (r.to_numpy() * w).cumsum()
    mdd = float((curve - np.maximum.accumulate(curve)).min()) if len(curve) else 0.0
    reason = d["lim_reason"].astype(str)
    stop = reason.str.contains("sl", case=False).mean()
    rt = (d["lim_mfe"] >= 0.20).mean()
    return dict(
        label=label, n=len(d), win=float((r > 0).mean() * 100), mean=float(r.mean() * 100),
        med=float(r.median() * 100), pf=float(pos / neg) if neg > 0 else float("inf"),
        cum=float(cum * 100), mdd=float(mdd * 100), stop=float(stop * 100),
        rt=float(rt * 100),
    )


def fmt(rows: list[dict], cols: list[str]) -> str:
    head = " | ".join(f"{c:>18}" for c in cols)
    out = [head, "-" * len(head)]
    for r in rows:
        cells = []
        for c in cols:
            v = r.get(c, np.nan)
            if isinstance(v, str):
                cells.append(f"{v:>18}")
            elif v is None or (isinstance(v, float) and np.isnan(v)):
                cells.append(f"{'-':>18}")
            else:
                cells.append(f"{v:>18.2f}")
        out.append(" | ".join(cells))
    return "\n".join(out)


COLS = ["label", "n", "win", "mean", "med", "pf", "cum", "mdd", "stop", "rt"]

# a_chase 线上闸门常量（与 execute_gainers_v2.py 保持一致：chg1h 小数 0.30=30%）
A_CHG1H_SKIP = 0.30
A_VOL24_SKIP = 100e6
A_FUNDING_SKIP = 0.001
GROUP_ORDER = ["chg1h_only", "vol24_only", "funding_only", "multi", "none", "fail_open"]
GROUP_COLS = ["hit_group", "n_trade", "win_cnt", "gross_win", "gross_loss", "pnl_net",
              "pnl_mean", "pf", "winrate", "stop_loss_rate", "mfe_p50", "mfe_p90"]


def a_chase_group(d: pd.DataFrame) -> pd.Series:
    """按 execute_gainers_v2.a_chase_gate 口径给 A 档事件打命中分组（特征缺失 fail-open）。

    invariant（与线上一致）：hits 只收「特征非缺且满足阈值」的项；缺失只记 missing。
    分组：chg1h_only / vol24_only / funding_only / multi（≥2 项命中）；
          无命中且有缺失 → fail_open（粗口径：可能漏拦，真实漏拦需补齐特征重算）；
          无命中且无缺失 → none（放行）。
    """
    out = []
    for r in d.itertuples(index=False):
        h, ms = [], []
        if pd.isna(r.chg1h):
            ms.append("chg1h")
        elif r.chg1h >= A_CHG1H_SKIP:
            h.append("chg1h")
        if pd.isna(r.vol24):
            ms.append("vol24")
        elif r.vol24 < A_VOL24_SKIP:
            h.append("vol24")
        if pd.isna(r.funding):
            ms.append("funding")
        elif r.funding >= A_FUNDING_SKIP:
            h.append("funding")
        if len(h) > 1:
            out.append("multi")
        elif h:
            out.append(f"{h[0]}_only")
        elif ms:
            out.append("fail_open")
        else:
            out.append("none")
    return pd.Series(out, index=d.index)


def hit_group_table(d: pd.DataFrame) -> pd.DataFrame:
    """a_chase 命中分组统计（A 档 live 放行集，含拦截假想盈亏；单位 %，净收益已扣成本）。

    固定输出 schema 供周报直接读：GROUP_COLS。
    判定标尺（写进注释防漂移）：若 vol24_only 贡献「拦截减亏」≥80% 且 chg1h_only /
    funding_only 的 PF≤1.05，则 OR 组合本质等价 vol24 单闸，后续应单独评估 vol24
    阈值网格并考虑摘除另外两个条件。

    2026-12-19 审计复盘补充（观测期只观察不改逻辑）：
      - 调优提示线（非回滚线）：vol24_only 假想 pnl_mean 持续 > +1.2% 且 multi 组
        亏损贡献占总拦截收益 < 40% → 进入闸门重构评估窗口（评估路径 B 复合规则）。
      - chg1h_only n=44 统计不稳：周报单列 n/均值/PF，连续 2 周假想 pnl 转正 → 预警。
      - 硬回滚线：被拦假想净收益持续跑赢放行 >1pp；放行组 PF 跌破 0.8（窗口 2 周）。
      - 本表 pnl 为事件等权，与实盘仓位分层（chg24∈[50,75%) 半仓）有口径差，仅作归因。
    """
    rows = []
    for g in GROUP_ORDER:
        x = d[d["hit_group"] == g]
        r = x["lim_ret"].astype(float) * 100
        pos = float(r[r > 0].sum())
        neg = float(-r[r < 0].sum())
        mfe = x["lim_mfe"].astype(float) * 100
        stop = x["lim_reason"].astype(str).str.contains("sl", case=False).mean() if len(x) else np.nan
        rows.append({
            "hit_group": g,
            "n_trade": int(len(x)),
            "win_cnt": int((r > 0).sum()),
            "gross_win": round(pos, 2),
            "gross_loss": round(neg, 2),
            "pnl_net": round(float(r.sum()), 2),
            "pnl_mean": round(float(r.mean()), 2) if len(x) else np.nan,
            "pf": round(pos / neg, 2) if neg > 0 else (float("inf") if pos > 0 else np.nan),
            "winrate": round(float((r > 0).mean() * 100), 2) if len(x) else np.nan,
            "stop_loss_rate": round(float(stop * 100), 2) if len(x) else np.nan,
            "mfe_p50": round(float(mfe.quantile(0.5)), 2) if len(x) else np.nan,
            "mfe_p90": round(float(mfe.quantile(0.9)), 2) if len(x) else np.nan,
        })
    return pd.DataFrame(rows, columns=GROUP_COLS)


def evaluate(df: pd.DataFrame, base_live: pd.DataFrame, gate_fn, name: str) -> list[str]:
    """返回候选闸门在 live 基准上的逐段结果文本。"""
    lines = [f"\n### {name}"]
    for sig in ("A", "B"):
        sub = base_live[base_live["sig"] == sig]
        if sub.empty:
            continue
        m = gate_fn(sub).fillna(False)
        rowsp = []
        for pname, lo, hi in PERIODS:
            d = sub[(sub["eo"] >= lo) & (sub["eo"] < hi)]
            mm = m.loc[d.index]
            kept = no_overlap(d, ~mm)
            blocked = d[mm]
            # 参数平台/显著性：kept vs blocked 均值差与 Welch t
            a = kept["lim_ret"].to_numpy(float)
            b = blocked["lim_ret"].to_numpy(float)
            if len(a) > 1 and len(b) > 1:
                se = np.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
                t = (a.mean() - b.mean()) / se if se > 0 else np.nan
            else:
                t = np.nan
            s = stats(kept, f"{sig} {pname} kept")
            sb = stats(blocked, f"{sig} {pname} blocked")
            rowsp.append(dict(**s, t=t))
            rowsp.append(dict(**sb, t=np.nan))
        lines.append(fmt(rowsp, COLS + ["t"]))
    return lines


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--group-csv", default=str(DATA / "a_chase_hit_groups.csv"),
                    help="a_chase 命中分组 CSV 输出路径（空串则不写）")
    args = ap.parse_args()

    df = load()
    out: list[str] = []
    out.append(f"事件数（限价成交且有效）: {len(df)}  A={int((df.sig=='A').sum())} B={int((df.sig=='B').sum())}")

    # 基准：仅同币不叠仓
    base = no_overlap(df, pd.Series(True, index=df.index))
    # 现行闸门
    live_ok = live_mask(df)
    live = no_overlap(df, live_ok)

    out.append("\n## 基准对比（全历史）")
    out.append(fmt([stats(base, "base(同币不叠仓)"), stats(live, "live(现行闸门)")], COLS))
    out.append("\n## 基准分信号/分年")
    for sig in ("A", "B"):
        rows = []
        for pname, lo, hi in PERIODS:
            d = live[(live.sig == sig) & (live.eo >= lo) & (live.eo < hi)]
            rows.append(stats(d, f"live {sig} {pname}"))
        out.append(fmt(rows, COLS))

    # a_chase 命中分组（A 档 live 放行集；拦截事件不占仓，故不做同币不叠仓直接全量分组）
    a_live = df[(df["sig"] == "A") & live_ok].copy()
    a_live["hit_group"] = a_chase_group(a_live)
    gt = hit_group_table(a_live)
    out.append("\n## a_chase 命中分组（A 档 live 放行集，单位 %，净收益；none=放行，"
               "命中组=被拦假想盈亏）")
    out.append(gt.to_string(index=False))
    blk = gt[gt["hit_group"].isin(["chg1h_only", "vol24_only", "funding_only", "multi"])]
    avoided = (-blk.set_index("hit_group")["pnl_net"]).clip(lower=0)
    tot = float(avoided.sum())
    if tot > 0:
        share = {k: round(v / tot * 100, 1) for k, v in avoided.items()}
        out.append(f"拦截减亏贡献占比: {share}（vol24_only ≥80% 且 chg1h_only/funding_only "
                   f"PF≤1.05 → 等价 vol24 单闸）")
    fo = a_live[a_live["hit_group"] == "fail_open"]
    if not fo.empty:
        miss = fo[["chg1h", "vol24", "funding"]].isna()
        dist = {f"缺{c}": int(miss[c].sum()) for c in ("chg1h", "vol24", "funding")}
        out.append(f"fail_open 粗口径 n={len(fo)}（缺失项计数，可多项）：{dist}；"
                   f"真实漏拦需补齐特征重算 a_chase_gate")
    out.append("注：线上 SQL failopen_leak = gate='pass' 且 fail_open=true 的粗口径"
               "（无法区分无害缺失与真漏拦，仅作 >8% 告警阈值）")
    if args.group_csv:
        Path(args.group_csv).parent.mkdir(parents=True, exist_ok=True)
        gt.to_csv(args.group_csv, index=False, encoding="utf-8")
        out.append(f"分组 CSV → {args.group_csv}")

    # 单因子候选（在 live 放行集上再叠加）
    T = {
        "vr_lt": ("vr_1h 上限", [10, 12, 15, 20, 25, 30], lambda d, v: d["vr"] >= v),
        "vol_ge": ("vol_24h 下限", [30e6, 50e6, 80e6, 100e6, 150e6], lambda d, v: d["vol24"] < v),
        "fund_ge": ("funding 上限", [0.0001, 0.0003, 0.0005, 0.001],
                    lambda d, v: d["funding"].fillna(-1) >= v),
        "chg1h_ge": ("chg1h 上限", [0.25, 0.30, 0.35, 0.40], lambda d, v: d["chg1h"] >= v),
    }
    for key, (cn, grid, fn) in T.items():
        for v in grid:
            lbl = f"{cn} {v:g}" if key != "vol_ge" else f"{cn} {v/1e6:g}M"
            out += evaluate(df, live, lambda d, fn=fn, v=v: fn(d, v), f"{key}={lbl}")

    # 组合候选（仅 A 档：B 档在高 vr / 低成交额上表现更好，不套 A 档规则）
    def A(cond):
        return lambda d: (d["sig"] == "A") & cond(d)

    combos = {
        "A: chg1h>=0.30": A(lambda d: d["chg1h"] >= 0.30),
        "A: chg1h>=0.25": A(lambda d: d["chg1h"] >= 0.25),
        "A: vol<100M": A(lambda d: d["vol24"] < 100e6),
        "A: funding>=0.001": A(lambda d: d["funding"].fillna(-1) >= 0.001),
        "A: chg1h>=0.30 | vol<100M": A(lambda d: (d["chg1h"] >= 0.30) | (d["vol24"] < 100e6)),
        "A: chg1h>=0.30 | vol<100M | funding>=0.001": A(lambda d: (d["chg1h"] >= 0.30) | (d["vol24"] < 100e6) | (d["funding"].fillna(-1) >= 0.001)),
        "A: chg1h>=0.25 | vol<100M | funding>=0.001": A(lambda d: (d["chg1h"] >= 0.25) | (d["vol24"] < 100e6) | (d["funding"].fillna(-1) >= 0.001)),
        "A: chg1h>=0.30 | vol<150M | funding>=0.001": A(lambda d: (d["chg1h"] >= 0.30) | (d["vol24"] < 150e6) | (d["funding"].fillna(-1) >= 0.001)),
    }
    for name, fn in combos.items():
        out += evaluate(df, live, fn, f"combo: {name}")

    text = "\n".join(out)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
