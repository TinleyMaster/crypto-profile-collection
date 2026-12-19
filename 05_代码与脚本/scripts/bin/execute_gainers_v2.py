#!/usr/bin/env python3
"""v2 盘面信号执行器：读取 scan_gainer_signal → 风控 → 币安子账户下单 → 审计落库。

依据（盘面异动扫描系统设计方案 v2 + 交易参数回测）：
  - 信号来自 scan_gainers_v2.py（涨幅榜定位 × 强度确认）
  - 方向：SHORT_LONG 做多；MID_LONG 仅 B 右上角（chg30~50% + vr≥5.6）；TRAP_SHORT 不实盘
  - 交易参数：N 持仓时间 / TP 固定止盈 / TR 跟踪止盈 / SL 固定止损（回测最优，见 PARAMS）
  - 100U 实验风控：V2_TRADE_ENABLED=1 才下单；分层杠杆/名义（A=3x/30U，其他 1x/20U）

用法：
    python bin/execute_gainers_v2.py --dry-run        # 只打印决策（默认）
    python bin/execute_gainers_v2.py --apply          # 真实下单（需 V2_TRADE_ENABLED=1）
    python bin/execute_gainers_v2.py --apply --watch --interval 600   # 常驻：下单 + 软件跟踪止盈 + 到期平仓

注意：本脚本在 Zeabur 容器内运行（子账户 API Key 绑定服务器 IP），本机仅 dry-run。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_SRC = SCRIPT_DIR.parent / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from crypto_research.clients.binance_futures import (  # noqa: E402
    BinanceFuturesClient, is_permanent_binance_error,
)
from crypto_research.config import get_settings  # noqa: E402
from crypto_research.db.conn import get_connection  # noqa: E402

# ── 限价单查单熔断（2026-11-18）────────────────────────────────
# 背景：_process_limit_entries 查单失败时原本只 print + continue → 无限重试。
#   触发场景：非 ASCII symbol 触发 -1022（签名不匹配）→ 每轮必炸 → 永久死循环，
#   持续消耗 Binance API 配额，且真实成交/亏损永不补录（对账失真）。
# 策略（分级）：
#   ① 永久性错误（-1022/-1121/签名无效/合约不存在…）→ 【立即熔断】
#      重试无意义，直接标 error 停止重试 + 告警人工介入。
#   ② 临时性错误（网络抖动/418/429/5xx）→ 连续 LIMIT_QUERY_FAIL_MAX 次才熔断
#      （避免 Binance 限流抖动误杀正常信号）。
LIMIT_QUERY_FAIL_MAX = 10

# ── 交易参数（2026-10-06 细分档回测定稿，含 0.2% 成本）──────────────
# SHORT_LONG = 短线做多（涨幅≥50%，TRAIL 3%，持仓 24h）
# MID_LONG   = 次档做多（涨幅 30~50% + vr≥5.6，TRAIL 3%，持仓 24h）
# TRAP_SHORT = 诱多做空（涨幅<5%，FIX 止盈 50% / 止损 15%，持仓 12h）
# 实盘硬止损 -10%（2026-11-11 回调：本地 1h 全历史 3,352 笔回测，见 bin/backtest_exit_variants.py）
#   15% → 10%：A档 均 -0.40%→-0.23%、PF 0.93→0.96、累计 -661→-403pp、回撤 -1152→-942pp；
#   近90天 A档 均 +0.71%→+0.86%、PF 1.11→1.15、回撤 -233→-154pp；B档 均值持平但回撤收窄。
#   8% 与 10% 基本等价（右尾被削更多），取 10%。15% 只保留为 TRAP_SHORT 等非 live 档。
#   注：2026-10-19 上调到 15% 的旧回测口径是「TRAIL 3% + act=0」，已被 EMA7 线破出场取代。
# ⚠️ 2026-11-06：做多+带 TR 的单，首小时初始止损改用 EMA20×(1-2%) 线（与 SL
#   取更紧者，SL 为风险帽）——统一口径回测 ema_init -0.88%/PF0.80 vs
#   固定-15% -1.60%/0.65；详见 EMA_INIT_* 常量处注释
# ⚠️ 2026-11-11：MID_LONG 持仓上限 N 168h → 24h（零成本规则简化，bin/backtest_b_attribution.py ⑤）
#   B 档全历史（n=1,644）实际持仓：中位 3.9h / 均值 4.8h / p90 9.6h / 最长 27.9h，
#   仅 1 笔超过 24h、到期出场 0 笔 ⇒ 168h 是从未生效的死参数，B 档实为日内动量、与 A 档同构。
#   改为 24h 只对齐「实际行为」并保留极端行情兜底，不依赖它作为主要出场方式。
PARAMS: dict[str, dict] = {
    "SHORT_LONG": {"N": 24,  "TP": None, "TR": 0.03, "SL": 0.10},
    "MID_LONG":   {"N": 24,  "TP": None, "TR": 0.03, "SL": 0.10},
    "TRAP_SHORT": {"N": 12,  "TP": 0.50, "TR": None, "SL": 0.15},
}

# 风控（100U 实验）
# ⚠️ 2026-11-03：MAX_POSITIONS 持仓上限取消（用户决策：策略信号本来就少，有多少信号开多少仓）。
#    实际约束改由「余额闸门」(bal < margin*1.2 即 skip) 自然限制：余额不足自然不开新仓。
#    保留的闸门：balance_low / 同币不叠仓(already_holding) / 持仓状态未知 fail-closed /
#    5m 动量衰减(momentum_decayed，2026-11-04 新增，见 momentum_gate) /
#    单笔风险预算(RISK_PER_TRADE_PCT) / A 档追高·流动性·拥挤(a_chase，2026-12-19) /
#    A 档前置渐进形态(pre_pool) / B 档 90d 结构位(b_struct)。
MAX_LOSS_EQUITY_PCT = 15.0  # 单笔最大亏损占总权益 %（硬顶，回测风险约束）

# 分层杠杆/名义（2026-10-07 决策：纯 A 高胜率高赔率 → 加杠杆重仓；其他信号 1x 不加杠杆）
# - SHORT_LONG（A）：3x 杠杆，名义 60U → **30U**（2026-11-13 用户决策，纯风险预算调整）：
#   60U×3x 下单笔 SL10% 亏 18U ≈ 权益 18%，已高于 MAX_LOSS_EQUITY_PCT 15% 的硬顶；
#   降到 30U 后同口径约 9%，给跳空/插针留出余量。仓位是线性缩放，PF/胜率/右尾占比
#   等方向性结论与名义无关，回测结论按比例缩放后同样成立。
# - MID_LONG（B）/TRAP_SHORT（C）：1x、20U 小仓试错（不加杠杆）；
#   B 档自 2026-11-11 起经 position_scale=0.5 实到 10U（见 B_POSITION_SCALE 注释）
# 未列出的信号类型回退到 env 兜底值。
LEVERAGE_BY_SIGNAL: dict[str, int] = {"SHORT_LONG": 3, "MID_LONG": 1, "TRAP_SHORT": 1}
NOTIONAL_BY_SIGNAL: dict[str, float] = {"SHORT_LONG": 30.0, "MID_LONG": 20.0, "TRAP_SHORT": 20.0}

# 单笔风险预算闸门（2026-12-07）：名义 ≤ 权益 × 3% / 有效止损；缩到 < 交易所最小名义则放弃。
# 背景：A=30U×SL10% 的配置本就按 100U 实验账户设计（单笔风险 3U=3% 权益），但 12-05~12-07
# 可用余额只有 0~8.55U——同样 30U 名义下这笔止损≈3U≈权益 35%，且 balance_low 反复跳过。
# 所以把「单笔风险 = 3% 权益」写成硬闸门：权益不足自动缩名义，缩不下去就不开仓（自动暂停）。
RISK_PER_TRADE_PCT = 3.0
MIN_NOTIONAL_USDT = 5.0

# A 档按 chg24 分档调仓（2026-11-11 回测拍板，bin/backtest_momentum_gate.py ④）
# 依据（本地 1h/5m 全历史、实盘口径 −0.5% 限价 + 同币不叠仓、SL10 + EMA7 出场）：
#   - A 档 chg24 ∈ [50%, 75%) 占 A 档 76.6%（1,314/1,715 笔），均净 −0.40%、累计 −532pp
#     → 纯亏损池；该档 t≈1.6（SE≈0.25pp），不显著为负 ⇒ 属风险预算决策，不是 alpha 提取。
#   - 该档半仓（当时基准 60U→30U，杠杆 3x 不变，只降名义本金）后 A 档：
#     累计 −319pp → −53pp，最大回撤 −933pp → −517pp，均净 −0.19% → −0.05%。
#   - 2026-11-13 基准降到 30U 后该档实到 15U（两档仍保持 2:1），回测结论按比例缩放成立。
#   - chg24 ≥ 75% 的右尾档位完全保留（不改出场规则，不削右尾利润）。
# 边界：恰好 75% 归满仓档（避免临界值随价格抖动反复跳变）。
# 单位：chg_24h_pct 落库为百分数（scan_gainers_v2.py 写入 chg24×100），故用 50/75 而非 0.5/0.75。
A_HALF_CHG24_RANGE = (50.0, 75.0)   # [50%, 75%) → 半仓
A_HALF_POSITION_SCALE = 0.5

# B 档整体名义减半（2026-11-11 回测拍板，bin/backtest_b_attribution.py）
# 依据（本地 1h/5m 全历史、实盘口径 −0.5% 限价 + 同币不叠仓、SL10 + EMA7 出场，B 档 n=1,644）：
#   - 全周期全档位负期望：PF 0.84、均净 −0.87%、累计 −2,660pp；chg24 四档
#     （30~35/35~40/40~45/45~50%）全为负，收益不单调（随机型），唯一单调的是止损率 17.7%→34.1%。
#   - 短板在**右尾**而非左尾：MFE≥20% 占 18.3% / +5,823pp，薄于 A 档 21.3% / +8,103pp；
#     左尾（MFE<20%）−7,065pp 反而比 A 档 −8,422pp 更薄 ⇒ 收紧止损只会削右尾，不动。
#   - 40~45% 档虽亏最多（均净 −1.68% / PF 0.68），但时间切片全翻转（前半 +0.53% / 后半 −3.80%、
#     2026 −3.70%）⇒ 判定样本内巧合，不做精准切档（同理 vr 分档非单调，不做过滤）。
#   - 名义 20U→10U（1x 不变，只降名义本金）后全账户（A半+B满 → A半+B半）：
#     PF 0.9447→0.9636、累计 −468→−261pp、最大回撤 −863→−610pp（累计 −44% / 回撤 −29%）。
# 实现：与 A 档同源，经 position_scale() 只作用于名义本金，落库 position_scale 字段留痕（0.5）。
B_POSITION_SCALE = 0.5

# A 档弱动能档回撤闸门（2026-11-11 回测拍板，bin/backtest_a_position.py ⑧）
# 特征口径：dd = 1 − 信号价 / 24h 阶段高点；高点 = 事件 bar 及其前 23 根 1h 的 high 最大值
#   （用 1h 而非 5m：小币 5m 插针极多，单根 5m 高点无趋势意义；1h 高点=资金共识的阶段顶）。
#   信号价 = 事件 1h bar 收盘 ≡ 该时刻 5m 收盘，与限价入场基准同源。
# 依据（本地 1h/5m 全历史、实盘口径 −0.5% 限价 + 同币不叠仓、SL10 + EMA7 出场，A 档 n=1,715）：
#   - dd 全局分档不单调（[0,1%) +1.68% 但 OOS 完全翻转；[3,5%) 反而 +0.50%）⇒ 不做全局选币。
#   - chg24 ∈ [50%,75%) 档内 dd≥5% 是稳定亏损池：n=405、均 −1.91%、PF 0.64、累计 −774pp；
#     2023~2026 各年全负（−0.57 / −1.38 / −2.34 / −2.09），t≈−2.5（SE 0.64pp）。
#   - chg24 ≥75% 档内 dd≥5% 反而 均 +0.97% / PF 1.16（+207pp）——强动能档的 5% 回撤是
#     洗盘换手而非见顶 ⇒ **该档严禁过滤**，否则误杀右尾（全局剔除 dd≥5% 会把它一起切掉）。
#   - 仅剔弱动能档 dd≥5% 后账户口径（A 半仓）：PF 1.05→1.13、累计 +264→+590pp、
#     最大回撤 −432→−285pp；阈值 3%~10% 平滑（PF 1.08~1.14），非 5% 单点突变。
# 定性：第三次左尾收缩（前两次 SL15%→10%、A 档 50~75% 半仓），只减亏、不提 alpha。
# 阈值单位：dd_24h_pct 落库为百分数（scan_gainers_v2.py 已 ×100），故用 5.0 而非 0.05。
DD_SKIP_MIN_PCT = 5.0

# A 档前置渐进形态闸门（2026-11-12 回测拍板，bin/backtest_pre_signal.py Q2b/Q2c）
# 动机：原提案是「chg24≥15% 观察池 → 5U 试错单 → 涨到 30%/50% 补仓」，回测否决该形态
#   （PRE 独立 n=14,406、均净 −0.51%、PF 0.83，27 组参数网格无一转正；加进账户后
#   总盈亏 −8.6U → −309.9U，回撤 −204U → −425U，前置腿时间加权仓位 44.4% 超 30% 约束）。
# 但同一特征改作 **A 档入场过滤器**（不新增任何仓位）效果稳定：
#   - 5m 限价口径 A 档 n=2,893：有前置均 +1.30% / PF 1.25 / 右尾 25.2%
#     vs 无前置 −1.36% / PF 0.77 / 右尾 21.4%；OOS 三段差 +0.71 / +1.98 / +3.56pp。
#   - 与现行 5m 动量闸门**正交**：闸门放行 84.2% 中再砍 49.0%（非重复过滤）。
#   - 两个 chg24 子档都有效，且强动能档右尾不受损（≥75%：28.1% vs 25.5%）
#     ⇒ 与 DD_SKIP_MIN_PCT 不同，本闸门**作用于 A 档全档位**（含 ≥75%）。
# 特征口径（与回测 pre_mask 逐项对齐，纯 1h bar，实时可算，无需额外状态表）：
#   存在 k ∈ [事件bar−24h, 事件bar] 使 ①chg24 = close[k]/close[k−24]−1 ∈ [15%,30%)
#   ②vr = quote_vol[k] ÷ 前 20 根均量 ≥ 3  ③close[k] > max(high[k−4:k])
# 定性：区分「渐进式上涨」（已进过观察池，可持续）vs「单根垂直拉升」（追高即套）。
# 单位：chg_24h_pct 落库为百分数，故用 15/30 而非 0.15/0.30。
PRE_POOL_CHG24_RANGE = (15.0, 30.0)   # 前置观察池 chg24 区间
PRE_POOL_VR_MIN = 3.0                  # 1h 量比门槛
PRE_POOL_BREAK_W = 4                   # 突破近 4h 高点
PRE_POOL_LOOKBACK_H = 24               # A 档信号前 24h 内

# A 档追高/低流动性/拥挤闸门（2026-12-19 回测拍板，bin/backtest_live_gate_ablation.py）
# 依据（全历史 4,789 限价成交事件、现行 live 闸门放行集 A 档 n=721 上再叠加、三段 OOS）：
#   - chg1h ≥30%：仅拦 52/721（7.2%）｜拦截组均净 −3.00%、PF 0.63、止损率 76.9%；
#     放行组均 +1.67%、PF 1.35、回撤 −139pp（live A 1.34 / 1.27 / −184pp）；
#     OOS1 拦截组 −8.77%（t=5.18）、OOS2 −3.65%（t=2.01），两段 OOS 一致；
#     TRAIN 拦截组 n=3（样本内不显著，方向不反向）→ 参数平台 25%~40% 单调。
#   - vol24 <100M：拦 221/721（30.7%）｜放行 500 笔均 +1.99%、PF 1.44、回撤 −129pp；
#     OOS1 放行 0.75 vs 拦截 −0.50，OOS2 放行 3.23 vs 拦截 +0.07。保留 69%（≥60% 门槛）。
#   - funding ≥0.001：仅拦 30/721（4.2%）｜拦截组均 −4.04%、PF 0.34、止损率 43.3%；
#     ALL t=3.29、OOS2 −7.26%（t=4.53）；OOS1 拦截组 50% 胜率但均 −0.55%。尾部保护。
#   - 三者 OR 合并：放行 451/721（62.6%），均 +2.39%、PF 1.56、回撤 −91.7pp、右尾 23.95%
#     （live A 23.44%）；OOS1 1.33（拦截 −1.37）、OOS2 4.35（拦截 −0.60），两段 OOS 一致改善。
#   - 否决项（全历史 / OOS 反转，不加）：vr_1h 上限（高 vr 的 B 档极强，按 vr 拦会伤收益）、
#     vol<50M、funding∈[0.0005,0.001)、chg1h≥25%/35%（保留交易或均值不如 30%）；B 档不套用。
# 特征口径：chg1h_pct 为百分数（scan_gainers_v2.py ×100），vol_24h_usd 与事件 SQL 的
#   k.vol24（近 24 根 1h quote_vol 之和）同源，funding_rate 为小数（0.001=0.1%/8h）。
# 失败策略：单项特征缺失 fail-open（不因管道缺字段停开）；命中任一项即拦截。
A_CHASE_CHG1H_SKIP_PCT = 30.0          # 1h 垂直加速上限 %
A_CHASE_VOL24_SKIP_USD = 100_000_000.0  # 24h 成交额下限 $（低于即拦）
A_CHASE_FUNDING_SKIP = 0.001           # 资金费率上限（小数，≥ 即拦）

# B 档 90d 结构位闸门（2026-11-12 回测拍板，bin/backtest_b_mid_optimize.py Q12/Q15/Q16/Q17）
# 依据（本地 1h 全历史、实盘口径 −0.5% 限价 + 同币不叠仓、SL10 + EMA7 出场，B 档 n=1,672）：
#   - 收盘价 ≥ 近 90 天最高价（不含事件 bar）→ 突破组 n=350：均净 +0.82%、PF 1.18、
#     右尾 20.0%、止损率 21.7%；未破组 n=1,025：均净 −1.04%、PF 0.79、右尾 18.6%。
#   - 窗口梯度 60/75/90/120/150d 突破组全为正（PF 1.08~1.42）⇒ 平台型因子非单点巧合；
#     其中仅 90d 与 120d 的 OOS 三段全正。取 90d，不挑 120d 的样本内最大值。
#   - 判定口径：收盘确认（+0.82%/PF1.18）优于「当根最高价破高」（+0.40%/1.09）；
#     再加 1% 幅度过滤无增益（+0.63%/1.14）⇒ 用纯收盘口径，不加幅度门槛。
#   - 上市不足 90 天（无 2160 根前置 1h）独立验证为稳定负期望：n=297、均 −1.71%、
#     PF 0.67、止损率 28.3% ⇒ **fail-closed 拦截**。与 A 档 pre_pool_gate 的 fail-open
#     刻意相反：那里是收益优化（管道故障不该停摆），这里数据缺失本身就是拦截理由。
#   - 叠加 X1 条件阶梯止损后账户口径 +31.5U（base +28.5U），OOS 三段全正。
# 落地：突破组维持 10U（20U × B_POSITION_SCALE），未破组与新股一律停开。
B_STRUCT_DAYS = 90
B_STRUCT_BARS = B_STRUCT_DAYS * 24     # 2160 根 1h（不含事件 bar）

# X1 条件阶梯止损（2026-11-12 回测拍板，同上 Q17）：只对 MID_LONG 生效。
#   - 初始硬止损 8%（未达 2% 浮盈前收紧左尾）；峰值浮盈 ≥2% 后放宽到 10%（让趋势有呼吸）；
#   - 单向不可逆：armed 状态持久化在 protective_orders.x1.armed，重启/重挂都不回退；
#   - 回测：突破组 base 均 +0.82%/PF1.18/回撤 −333pp → X1 均 +0.90%/PF1.21/回撤 −288pp，
#     右尾 20.0%→19.4%（−0.6pp，未触 1pp 红线），OOS 第二段 −1.3U 翻正 +1.4U。
#   - A/C 档不启用（A 档验证结论见 bin/backtest_a_struct_x1.py，未拍板前不动）。
X1_ARM_PCT = 0.02                      # 峰值浮盈 ≥2% 触发放宽
X1_TIGHT_SL = 0.08                     # 初始紧止损 8%
X1_LOOSE_SL = 0.10                     # armed 后宽止损 10%

# ── 影子市值分档（2026-11-13）：只记录、不下单、不改仓位 ─────────────────────
# 目的：实盘并行记录「成交额档 / 流通市值 / 市值排名 / 换手率」，验证 Q13 回测里
#   小市值组 +1.84% 的超额在扣除真实滑点后是否仍成立。零干预：不参与任何
#   if / 仓位 / 价格计算，只写 params.shadow_mcap（随审计 JSONB 落库，不新增列）。
# 为什么不能用成交额代替市值（两条正交轴）：
#   - 成交额 → 盘口深度/滑点（成本维度）；市值 → 弹性/右尾（收益空间维度）；
#   - B 档信号条件本身含 vr≥5.6，事件当天的 24h 成交额已被暴涨放大数倍，
#     单看成交额会把「小币暴涨」误分进大市值档，系统性剔除最该验证的样本。
# 口径：
#   - vol_tier 用信号自带 vol_24h_usd，与 Q13 回测严格对齐（唯一有回测先验的分层）；
#   - 市值 = src_cmc 快照的 circulating_supply × 信号价（流通盘才对应真实抛压）；
#     不用快照里的静态 market_cap：快照每天仅 3 次，价格滞后于信号时刻。
#   - turnover_pct = vol_24h_usd ÷ mcap_usd × 100（换手率百分数落库，免二次计算）。
# 数据源：src_cmc.cmc_asset_map（symbol→cmc_id，同 ticker 多候选取最新市值最大者）
#   + src_cmc.cmc_asset_quote_snapshot（2026-08-19 起，约 3 次/天，8,700+ 币）。
# 失败策略：映射不上/快照缺失 → tier='unknown'，fail-open，绝不影响下单。
SHADOW_VOL_SMALL_USD = 10_000_000.0     # 24h 成交额 <1000 万 → 小档（Q13 同口径）
SHADOW_VOL_LARGE_USD = 50_000_000.0     #      ≥5000 万 → 大档
# 市值阈值（2026-11-13 首轮回填后调整）：1 亿/5 亿 → 3000 万/1 亿。
#   依据：B 档 82 条实盘信号流通市值中位 $36.9M（p10 $15.3M / p90 $187M），
#   1 亿/5 亿 切法下分布 72%/24%/4%，large 仅 3 条 ⇒ 三档无法比较。
#   围绕中位切后三档约 40/45/15，且 large 恰好 ≡「≥1 亿美元」，二分类口径
#   （<1亿 vs ≥1亿）与 log(mcap) 连续回归可直接复用同一套字段，无需两套阈值。
#   原始 mcap_usd 已落库，历史信号的档位随时可从原始值重算，改阈值不损失信息。
SHADOW_MCAP_SMALL_USD = 30_000_000.0    # 流通市值 <3000 万美元 → 小市值
SHADOW_MCAP_LARGE_USD = 100_000_000.0   #      ≥1 亿美元 → 大市值
SHADOW_SNAP_MAX_AGE_H = 72.0            # 快照超过 3 天记 stale（仍记录，仅标注）

# 实盘信号白名单（2026-10-07 扩容决策 C3：A + B右上角并行）
# - SHORT_LONG（≥50% 做多）：胜率 71.1% / 期望 +5.6% / PF 14.2（含 0.3% 成本）→ 3x / 30U
# - MID_LONG 仅 B 右上角子集（chg30~50% + vr≥5.6，扫描器已过滤）：
#   1x / 名义 10U（20U × position_scale 0.5，不加杠杆）
# - TRAP_SHORT（<5% 做空）：滚动 24h 口径全周期负期望，不实盘
LIVE_SIGNALS = ("SHORT_LONG", "MID_LONG")

# 信号时效上限（小时）：常驻执行器停机/重建后重启时，仅执行该窗口内扫描到的新鲜信号，
# 避免把早已错过入场时点（scan_ts 陈旧）的信号当作真单打下。扫描器每 30min 一轮，
# 2h 窗口有 ~4 轮余量，正常抖动不会漏单。
MAX_SIGNAL_AGE_H = 2

# 浮盈保本止损（2026-10-12）：持仓浮盈 ≥ BREAKEVEN_TRIGGER_PCT% 时，把硬止损
# （STOP_MARKET）从原 -10% 上移到入场价附近（BREAKEVEN_COST_COVER_PCT），锁定盈利，
# 防跳空/闪崩把浮盈打回亏损。与跟踪止盈 TR 配合：正常回撤由 TR（峰值-3%）先触发，
# 本止损只在价格跌破保本线时兜底。
# ⚠️ 浮盈口径 = **入场后最高价**（峰值），不是轮询时刻的瞬时价（2026-10-12 修正）：
#   执行器 5min 轮询一次，瞬时价口径会漏掉插针。实盘复现：WUSDT id=5 入场 07:06 后
#   07:25 插针至 +5.32%（5m bar high）旋即回落到 +3~4%，此后各轮询点价格均 <+5%，
#   保本损始终未挂——用户看到「价格已超入场价 5% 却没有保本损」。
#   峰值取 biz.asset_klines 中 5m/15m/1h（任一可用）自入场起（open_time ≥ 入场时刻，
#   不含入场所在那根 bar，避免把入场前的高点算进来）的 MAX(high)，空单取 MIN(low)。
#   仍要求「当前价在保本线盈利侧」才上移（否则会立刻触发市价止损，见 _ensure_protective）。
# 阈值取 5% 的数学依据：浮盈 X% 时 TR 线 = 入场×(1+X)×0.97。要求 TR 线高于保本线
# （入场价上方 0.4%）→ (1+X)×0.97 > 1.004 → X > 3.51%。5% 时 TR 线 = 入场×1.0185，
# 比保本线（1.004）高 1.45%，SL/TR 不抢触发。5% 也高于放量大阳币的日间噪声。
# 保本线不是 0%（纯保本）：STOP_MARKET 触发为市价单有滑点 + 双边 taker 手续费，
# 停在入场价实际是亏损离场。0.4% = 0.1% 双边 taker（0.05%×2）+ 0.3% 滑点预算
# （与项目回测 COST=0.003 口径一致；放量大阳币急跌时盘口瞬时薄，保守给足）。
BREAKEVEN_TRIGGER_PCT = 5.0        # 浮盈 ≥5% 觻发止损上移
BREAKEVEN_COST_COVER_PCT = 0.4      # 保本线：入场价 +0.4%（多单）/ −0.4%（空单），覆盖手续费+滑点


# ── 5m 回撤限价入场（2026-11-11 回测拍板，bin/backtest_5m_entry.py）────────────
# 信号后不再追市价：挂 信号价×(1−0.5%) GTC 限价单等待回撤成交，1h 未成交撤单放弃。
# 依据（本地 1h/5m K 线全历史 5,272 事件、出场规则全变体一致）：
#   - 信号后 1h 内 95~96% 的概率回撤 ≥0.5%，限价几乎总能成交；
#   - 「限价+放弃」（V1s）配对提升 +49bp(A)/+57bp(B)，t≈9~12——近乎机械的入场价节省；
#   - 未成交的 4~5% 是继续暴拉的强势币，窗口末追入会把收益全部吃掉（V1 补入版配对归零）
#     → 宁可放弃也不追，这正是「放弃版 > 补入版」的原因；
#   - 附带消灭实盘实测 +52.8bp 追单滑点（回测按理想成交未计入，实盘改善更大）；
#   - 「30min 走强确认再追入」明确有害（配对 −420bp，t=−14），不做。
# 防裸奔：保护单（SL）在挂限价单的同一调用里同步布防——限价买单价必然高于止损
# 触发价，价格必须先穿过买价才能触及止损 → 成交必然先于触发，无「止损先于成交被
# 消耗」风险，也无成交后补挂的裸奔窗口。
LIMIT_ENTRY_DISCOUNT_PCT = 0.5   # 挂单价 = 信号价 ×(1−0.5%)（回测 V1s 口径）
LIMIT_ENTRY_WAIT_MIN = 60        # 成交等待窗口（分钟），超时撤单（含 SL/TP）放弃


def _fmt(t: datetime) -> str:
    return t.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def load_pending(conn, max_rows: int = 20) -> list[dict]:
    """读待执行信号（active 且未执行，仅限实盘白名单信号类型 + 时效窗口内）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, symbol, signal_type, signal_window, direction, "
            "       price_usd, chg_24h_pct, funding_rate, scan_ts, vol_24h_usd, params "
            "FROM biz.scan_gainer_signal "
            "WHERE status = 'active' AND exec_state IS NULL "
            "  AND signal_type = ANY(%s::text[]) "
            "  AND scan_ts >= NOW() - (%s * INTERVAL '1 hour') "
            # 同币存在未成交的限价挂单（limit_pending）时不再开第二张：
            # 等待期内持仓尚未成形，already_holding 闸门拦不住同币第二信号
            "  AND NOT EXISTS (SELECT 1 FROM biz.scan_gainer_signal lp "
            "                  WHERE lp.exec_state = 'limit_pending' "
            "                    AND lp.symbol = biz.scan_gainer_signal.symbol) "
            "ORDER BY scan_ts DESC LIMIT %s",
            (list(LIVE_SIGNALS), MAX_SIGNAL_AGE_H, max_rows),
        )
        return [dict(zip([d.name for d in cur.description], rr)) for rr in cur.fetchall()]


def account_positions(client) -> list[str]:
    """当前未平持仓的 symbol 列表（按币安账户实际持仓统计）。

    一次调用同时服务「总持仓数」与「同币不叠仓」两类校验。

    ⚠️ 2026-10-28 实盘教训：Binance TRAILING_STOP_MARKET 不支持 closePosition，
    平仓 quantity 挂单时按开仓估算量传入，市价单滑点会导致平仓后残留 dust 持仓
    （positionAmt 不为 0 但名义价值 < 1 USDT），被误判为"还在持仓"→ max_positions
    跳过后续信号。这里加了名义价值 >= 5 USDT 的过滤阈值，过滤掉 dust 持仓。
    """
    DUST_NOTIONAL_USD = 5.0  # 低于此名义价值的持仓视为 dust（平仓残留）
    try:
        pos = client.get_position_risk()
        held: list[str] = []
        seen: set[str] = set()
        for p in pos:
            amt = abs(float(p.get("positionAmt", 0)))
            if amt <= 0:
                continue
            sym = p.get("symbol")
            # 用 entryPrice * positionAmt 估算名义价值
            entry = float(p.get("entryPrice", 0))
            notional = amt * entry
            if notional < DUST_NOTIONAL_USD:
                print(f"  [dust-filter] {sym} amt={amt} notional~${notional:.2f} "
                      f"< ${DUST_NOTIONAL_USD}，视为 dust 持仓")
                continue
            # ⚠️ 2026-11-02 实盘教训：双向持仓模式(dual)下 /fapi/v2/positionRisk
            #    每个币返回多空**两条腿**，逐条 append 会把 3 个币数成 6 个持仓
            #    → len(held) >= MAX_POSITIONS 永久成立 → 所有新信号 skipped。
            #    实测：['KORUUSDT','KORUUSDT','GOOGLUSDT','GOOGLUSDT','BTCUSDT','BTCUSDT']
            #    按 symbol 去重，一个币只算一个持仓。
            if sym not in seen:
                seen.add(sym)
                held.append(sym)
        return held
    except Exception as exc:
        # ⚠️ 原实现 except: return [] 是 fail-open：API 抖动时返回空列表会让
        #    max_positions / already_holding 两道闸门全部放行，异常状态下开新仓。
        #    改为返回 None，由调用方拒绝下单（fail-closed）。
        print(f"  [account-positions] 查询失败，本次拒绝下单: {type(exc).__name__}: {exc}")
        return None


def bot_open_positions(settings) -> list[str] | None:
    """本执行器自己开的、尚未平仓的 symbol 列表（按 DB origin='bot' 统计）。

    与 account_positions() 的分工：
      - account_positions() 看币安账户**全量**持仓（含手工/其他系统开的），用于「同币不叠仓」
      - bot_open_positions() 只看机器人自己的持仓（2026-11-03 起仅作审计快照，
        MAX_POSITIONS 持仓上限已取消，不再用于闸门判断）

    ⚠️ 2026-11-02 实盘教训：账户里 3 个手工持仓（KORUU/GOOGLU/BTCU）把
    MAX_POSITIONS=3 永久占满，10-31~11-01 共 14 条 LIVE 信号全部 skipped。
    手工持仓不该占用机器人自己的开仓额度。
    查询失败返回 None，由调用方 fail-closed 拒绝下单。
    """
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT symbol FROM biz.v2_trade_log "
                    "WHERE close_ts IS NULL AND origin = 'bot'"
                )
                return [r[0] for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [bot-positions] 查询失败，本次拒绝下单: {type(exc).__name__}: {exc}")
        return None


# ───────────────────────── 防裸奔：保护单失败 → 回滚 + 告警 ─────────────────────────
# 2026-10-12 实盘教训（SUSDT/WUSDT）：子账户条件单（STOP_MARKET/TRAILING）在普通
# /fapi/v1/order 被 -4120/-4136 拒绝，而 open_position 把失败静默吞进 protective 字段
# → 开仓成功但无止损/追踪止盈，实盘裸奔。本组函数：保护单任一失败 → 回滚开仓 +
# 邮件告警，禁止裸奔落地。

def _prot_ok(v: dict | None) -> bool:
    """保护单是否**确实挂上了**：须为非空 dict、无 error 键、且有交易所标识。

    algo 条件单只有 algoId/clientAlgoId（没有 orderId）；经典挂单有 orderId。
    开仓后校验与运行期自愈共用本判定（2026-10-12 DOSUSDT 事故：DB 里留着
    已失效记录，看起来"有止损"实则裸奔，故判定必须落到标识的存在性上）。
    """
    if not v or "error" in v:
        return False
    return bool(v.get("orderId") or v.get("algoId") or v.get("clientAlgoId"))


def _cancel_protective_orders(client, symbol: str, prot: dict | None) -> None:
    """撤某单的保护单：先按普通接口撤（openOrders 里可见的），再按 clientAlgoId 撤残余
    Algo 条件单（子账户条件单可能不进 openOrders，须走 DELETE /fapi/v1/algo/order）。"""
    try:
        for o in client.get_open_orders(symbol):
            try:
                client.cancel_order(symbol, o["orderId"])
                print(f"    撤保护单 {symbol} {o.get('type')} id={o.get('orderId')}")
            except Exception as e:  # noqa: BLE001
                print(f"    撤单失败 {symbol} id={o.get('orderId')}: {type(e).__name__}: {e}")
    except Exception as e:  # noqa: BLE001
        print(f"    查询挂单失败 {symbol}: {type(e).__name__}: {e}")
    for key in ("stop_loss", "trailing_stop", "take_profit"):
        po = (prot or {}).get(key) or {}
        cid = po.get("clientAlgoId") or po.get("newClientOrderId")
        if cid:
            try:
                client.cancel_algo_order(client_algo_id=cid)
                print(f"    撤 Algo 条件单 {symbol} {key} clientAlgoId={cid}")
            except Exception as e:  # noqa: BLE001
                print(f"    撤 Algo 条件单失败 {symbol} {key}: {type(e).__name__}: {e}")


def _close_all_market(client, symbol: str, reason: str) -> tuple[bool, str]:
    """按当前持仓方向市价按数量全平（回滚用）。

    ⚠️ 2026-11-10 实盘事故（EDGEUSDT #72）：MARKET 单不支持 closePosition=true，
    币安拒绝 -4136 "Target strategy invalid for orderType MARKET,closePosition true"。
    双向持仓模式下平仓 = side + positionSide + quantity（不传 reduceOnly，hedge 禁用）。
    """
    try:
        amt = client.get_position_amt(symbol)
    except Exception as e:  # noqa: BLE001
        return False, f"持仓查询失败: {type(e).__name__}: {e}"
    if abs(amt) <= 0:
        return True, f"持仓为 0，无需平仓（{reason}）"
    pos_side = "LONG" if amt > 0 else "SHORT"
    close_side = "SELL" if amt > 0 else "BUY"
    try:
        r = client.place_order(symbol=symbol, side=close_side, order_type="MARKET",
                               quantity=abs(amt), position_side=pos_side)
        return True, f"市价全平成功（orderId={r.get('orderId')}，{reason}）"
    except Exception as e:  # noqa: BLE001
        return False, f"市价全平失败: {type(e).__name__}: {e}（{reason}）"


def _rollback_entry(client, symbol: str, order_id) -> tuple[bool, str]:
    """保护单失败后的开仓回滚：未成交撤单，已成交市价全平。

    返回 (是否成功, 说明)。MARKET 单 POST ACK 时多为 NEW，但实际几乎瞬间成交，
    故先查单状态：NEW → 撤单；FILLED/其他 → 按数量市价全平（见 _close_all_market）。
    """
    if not order_id:
        return False, "无开仓单 orderId 可回滚"
    try:
        o = client.get_order(symbol, order_id)
        status = str(o.get("status", ""))
    except Exception as e:  # noqa: BLE001
        # 查单失败（订单可能已不存在）→ 直接按当前持仓市价全平
        return _close_all_market(client, symbol, f"查单失败({type(e).__name__}: {e})")
    if status == "NEW":
        try:
            client.cancel_order(symbol, order_id)
            return True, f"开仓单未成交已撤（orderId={order_id}）"
        except Exception as e:  # noqa: BLE001
            return _close_all_market(client, symbol, f"撤单失败({type(e).__name__}: {e})")
    # 已成交（FILLED/PARTIALLY_FILLED）或状态不明 → 市价全平
    return _close_all_market(client, symbol, f"开仓单状态={status}")


def _alert_protective_failed(settings, sig: dict, p_err: str, rollback_msg: str) -> None:
    """保护单挂单失败 → 邮件告警（实盘防裸奔：绝不静默）。"""
    try:
        from crypto_research.clients.notifier import EmailNotifier
        nf = EmailNotifier(settings)
        if not nf.configured:
            print(f"  [ALERT] SMTP 未配置，无法邮件告警: {sig['symbol']} {p_err}")
            return
        subject = f"🚨 实盘保护单挂单失败已回滚 {sig['symbol']} {sig['signal_type']}"
        rows = "".join(
            f"<tr><td style='padding:6px;border:1px solid #ddd'>{k}</td>"
            f"<td style='padding:6px;border:1px solid #ddd'>{v}</td></tr>"
            for k, v in [("币种", sig["symbol"]), ("信号类型", sig["signal_type"]),
                         ("方向", sig["direction"]), ("开仓价", sig.get("price_usd")),
                         ("保护单错误", p_err), ("回滚结果", rollback_msg)]
        )
        body = (
            "<div style='font-family:sans-serif;font-size:14px;color:#171717'>"
            "<h3 style='margin:0 0 8px'>🚨 实盘保护单挂单失败，已自动回滚开仓</h3>"
            "<p>该实盘开仓的保护单（止损/追踪止盈）挂单失败，为避免裸奔已自动回滚"
            "（未成交撤单 / 已成交市价平仓）。请检查币安账户确认无残留持仓。</p>"
            f"<table style='border-collapse:collapse'>{rows}</table></div>"
        )
        ok, msg = nf.send(subject=subject, body_html=body, from_name="实盘保护单告警",
                          to=settings.admin_email or settings.smtp_to)
        print(f"  [ALERT] 保护单失败告警邮件 {'OK' if ok else 'FAIL'}: {msg}")
    except Exception as e:  # noqa: BLE001
        print(f"  [ALERT] 告警邮件发送异常: {type(e).__name__}: {e}")


def _momentum_bars(conn, symbol: str, anchor: datetime) -> list:
    """取锚点前 6h 的 5m K 线（[anchor−6h, anchor)，升序）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT open_time, open_px, close_px"
            "  FROM biz.asset_klines"
            " WHERE symbol = %s AND interval = '5m'"
            "   AND open_px > 0 AND close_px > 0"
            "   AND open_time >= %s AND open_time < %s"
            " ORDER BY open_time",
            (symbol, anchor - timedelta(hours=6), anchor),
        )
        return cur.fetchall()


def momentum_gate(settings, sig: dict, conn=None) -> tuple[bool, dict]:
    """5m 动量衰减入场闸门（2026-11-04 新增）。

    规则（前半段 88 条定规则、后半段 94 条冻结样本外验证：
    放行 81.2% / +11.1% vs 拦截 43.3% / 中位 −1.1%，Fisher p=0.0003）：
        放行 = (最近 30min 收益 ≥ 0) OR (上一根 5m 涨幅 > 2%)
    特征锚定**信号时刻 scan_ts**，取 [scan_ts−6h, scan_ts) 的 5m K 线——与验证口径
    完全一致（执行延迟 ≤ MAX_SIGNAL_AGE_H=2h，不改锚点以免引入未验证的分布偏移）。

    fail-open：数据不足（新币 5m 历史 <7 根）或查询异常 → 放行。本闸门是收益优化
    而非风控兜底，异常时保持旧行为（不因特征管道故障而停摆）。

    conn：可选的外部连接（日报复用同一连接批量重算，避免每信号新建连接）；
    不传则内部自建（执行器下单路径）。

    返回 (是否放行, 特征快照)，快照随审计写进 params JSON 便于事后归因。
    """
    anchor = sig.get("scan_ts")
    info: dict = {"anchor": anchor.isoformat() if anchor else None}
    if anchor is None:
        return True, {**info, "gate": "fail_open_no_anchor"}
    try:
        if conn is not None:
            bars = _momentum_bars(conn, sig["symbol"], anchor)
        else:
            with get_connection(settings.database_url) as own:
                bars = _momentum_bars(own, sig["symbol"], anchor)
    except Exception as e:  # noqa: BLE001 — 闸门故障不应阻断交易主流程
        print(f"  [gate] {sig['symbol']} 5m 查询失败(fail-open): "
              f"{type(e).__name__}: {e}")
        return True, {**info, "gate": "fail_open_error",
                      "error": f"{type(e).__name__}: {e}"}
    if len(bars) < 7:
        # 7 根 = 30min：不足则 R30 无法计算（上市极新的币），放行并留痕
        return True, {**info, "gate": "fail_open_insufficient_bars",
                      "bars": len(bars)}
    c_last = float(bars[-1][2])
    r30 = c_last / float(bars[-7][2]) - 1          # 最近 30min 收益（−7 根 = −30min）
    spke = c_last / float(bars[-1][1]) - 1          # 上一根 5m 涨幅（close/open − 1）
    passed = (r30 >= 0) or (spke > 0.02)
    info.update(gate="pass" if passed else "block",
                r30=round(r30, 5), spke=round(spke, 5), bars=len(bars))
    return passed, info


def _pre_pool_bars(conn, symbol: str, anchor: datetime, limit: int = 120) -> list:
    """取锚点前 limit 根已收盘 1h K 线（升序）：(open_time, close, high, quote_vol)。

    limit 默认 120 供 A 档前置形态闸门；B 档 90d 结构位闸门传 2161（2160 根前置 + 事件 bar）。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT open_time, close_px, high_px, quote_vol"
            "  FROM biz.asset_klines"
            " WHERE symbol = %s AND interval = '1h'"
            "   AND close_px > 0 AND high_px > 0 AND quote_vol > 0"
            "   AND open_time + interval '1 hour' <= %s"
            " ORDER BY open_time DESC LIMIT %s",
            (symbol, anchor, limit),
        )
        return cur.fetchall()[::-1]


def pre_pool_gate(settings, sig: dict, conn=None) -> tuple[bool, dict]:
    """A 档前置渐进形态闸门（2026-11-12，常量区有回测依据）。

    放行 = 事件 bar 及其前 24h 内存在满足以下三条的 bar：
        ① chg24 ∈ [15%, 30%)   ② 1h 量比 ≥ 3   ③ 收盘突破前 4h 高点
    只对 SHORT_LONG 生效；B 档该特征只改善不改符号（−1.34%→−0.40%），不动。

    fail-open：1h 历史不足（新币 <49 根）或查询异常 → 放行，保持旧行为。
    本闸门是收益优化而非风控兜底，不因特征管道故障而停摆。

    返回 (是否放行, 特征快照)；快照随审计写进 params JSON 便于事后归因。
    """
    if sig.get("signal_type") != "SHORT_LONG":
        return True, {"gate": "skip_not_a"}
    anchor = sig.get("scan_ts")
    info: dict = {"anchor": anchor.isoformat() if anchor else None}
    if anchor is None:
        return True, {**info, "gate": "fail_open_no_anchor"}
    try:
        if conn is not None:
            bars = _pre_pool_bars(conn, sig["symbol"], anchor)
        else:
            with get_connection(settings.database_url) as own:
                bars = _pre_pool_bars(own, sig["symbol"], anchor)
    except Exception as e:  # noqa: BLE001 — 闸门故障不应阻断交易主流程
        print(f"  [gate] {sig['symbol']} 1h 查询失败(fail-open): "
              f"{type(e).__name__}: {e}")
        return True, {**info, "gate": "fail_open_error",
                      "error": f"{type(e).__name__}: {e}"}
    n = len(bars)
    need = 24 + PRE_POOL_LOOKBACK_H + 1      # chg24 回看 24 + 观察窗 24 + 事件 bar
    if n < need:
        return True, {**info, "gate": "fail_open_insufficient_bars", "bars": n}
    c = [float(b[1]) for b in bars]
    h = [float(b[2]) for b in bars]
    q = [float(b[3]) for b in bars]
    lo, hi = PRE_POOL_CHG24_RANGE
    k_eo = n - 1
    hits: list[int] = []
    for k in range(max(24, k_eo - PRE_POOL_LOOKBACK_H), k_eo + 1):
        if c[k - 24] <= 0:
            continue
        chg24 = (c[k] / c[k - 24] - 1) * 100
        if not (lo <= chg24 < hi):
            continue
        avg = sum(q[k - 20:k]) / 20
        if avg <= 0 or q[k] / avg < PRE_POOL_VR_MIN:
            continue
        if c[k] <= max(h[k - PRE_POOL_BREAK_W:k]):
            continue
        hits.append(k)
    passed = bool(hits)
    info.update(gate="pass" if passed else "block", hits=len(hits), bars=n,
                last_hit_h=None if not hits else k_eo - hits[-1])
    return passed, info


def a_chase_gate(sig: dict) -> tuple[bool, dict]:
    """A 档追高/低流动性/拥挤闸门（2026-12-19，常量区有回测依据）。

    仅对 SHORT_LONG 生效；三条件 OR（任一命中即拦截）：
      chg1h_pct ≥ 30% ｜ vol_24h_usd < 1 亿 ｜ funding_rate ≥ 0.001
    特征缺失 fail-open；返回 (是否放行, 特征快照) 供 params JSONB 事后归因。

    invariant（看板 SQL 直接依赖，改动时勿破坏）：
      gate='block' ⇔ hits 非空；gate='pass' ⇔ hits=[]；
      缺失特征只进 missing、绝不写进 hits（fail-open 不产生命中项）。
      拦截组 hits 命中项数 >1 由 SQL 归为 multi_hit（如 hits ? 'chg1h' AND ? 'vol24'）。
    """
    if sig.get("signal_type") != "SHORT_LONG":
        return True, {"gate": "skip_not_a"}
    sp = sig.get("params") or {}
    chg1h = _as_float(sp.get("chg1h_pct"))
    vol24 = _as_float(sig.get("vol_24h_usd"))
    if vol24 is None:
        vol24 = _as_float(sp.get("vol_24h_usd"))
    funding = _as_float(sig.get("funding_rate"))
    hits: list[str] = []
    if chg1h is not None and chg1h >= A_CHASE_CHG1H_SKIP_PCT:
        hits.append("chg1h")
    if vol24 is not None and vol24 < A_CHASE_VOL24_SKIP_USD:
        hits.append("vol24")
    if funding is not None and funding >= A_CHASE_FUNDING_SKIP:
        hits.append("funding")
    # fail-open 显式留痕：监控「特征缺失放行」占比（任一特征缺失 → 该项无法拦截），
    # 周度占比 >8% 应补数据兜底而不是无条件放行（看板指标）。
    missing = [k for k, v in (("chg1h", chg1h), ("vol24", vol24),
                              ("funding", funding)) if v is None]
    passed = not hits
    return passed, {"gate": "pass" if passed else "block", "hits": hits,
                    "fail_open": bool(missing), "missing": missing,
                    "chg1h_pct": chg1h, "vol_24h_usd": vol24,
                    "funding_rate": funding}


def b_struct_gate(settings, sig: dict, conn=None) -> tuple[bool, dict]:
    """B 档 90d 结构位闸门（2026-11-12，常量区有回测依据）。

    放行 = 事件 bar 收盘价 ≥ 近 90 天最高价
           （近 2160 根已收盘 1h 的 high 最大值，不含事件 bar 本身）。
    只对 MID_LONG 生效；其他信号类型直接放行。

    **fail-closed**：1h 历史不足 2161 根（上市 <90 天的新股）或查询异常 → 拦截。
    与 A 档 pre_pool_gate 的 fail-open 刻意相反——新股/未破组已被独立验证为稳定
    负期望（−1.71% / PF 0.67、−1.04% / PF 0.79），数据缺失本身就是拦截理由，
    不存在「误拦优质信号」的问题。

    返回 (是否放行, 特征快照)；快照随审计写进 params JSONB，
    break_90d / high_90d 全量留痕，便于复盘与同步监控 120d 口径。
    """
    if sig.get("signal_type") != "MID_LONG":
        return True, {"gate": "skip_not_b"}
    anchor = sig.get("scan_ts")
    info: dict = {"gate": "block", "window_days": B_STRUCT_DAYS,
                  "anchor": anchor.isoformat() if anchor else None}
    if anchor is None:
        return False, {**info, "gate": "block_no_anchor", "reason": "no_anchor"}
    need = B_STRUCT_BARS + 1          # 2160 根前置 + 事件 bar
    try:
        if conn is not None:
            bars = _pre_pool_bars(conn, sig["symbol"], anchor, limit=need)
        else:
            with get_connection(settings.database_url) as own:
                bars = _pre_pool_bars(own, sig["symbol"], anchor, limit=need)
    except Exception as e:  # noqa: BLE001 — 数据故障一律拦截（fail-closed）
        print(f"  [gate] {sig['symbol']} 90d 结构位查询失败(fail-closed): "
              f"{type(e).__name__}: {e}")
        return False, {**info, "gate": "block_error", "reason": "struct_gate_error",
                       "error": f"{type(e).__name__}: {e}"}
    n = len(bars)
    if n < need:
        print(f"  [gate] {sig['symbol']} 1h 历史不足 {need} 根(fail-closed): bars={n}")
        return False, {**info, "gate": "block_insufficient_90d_history",
                       "reason": "insufficient_90d_history", "bars": n}
    close_eo = float(bars[-1][1])
    high_90d = max(float(b[2]) for b in bars[:-1])
    passed = bool(high_90d > 0 and close_eo >= high_90d)
    info.update(gate="pass" if passed else "block_not_break_90d",
                reason="pass" if passed else "not_break_90d",
                break_90d=passed,
                high_90d=high_90d,
                close_eo=close_eo,
                d90=round(close_eo / high_90d - 1, 6) if high_90d > 0 else None,
                bars=n)
    return passed, info


# ── 首小时初始止损 = EMA20 线（2026-11-06 统一口径回测拍板）──────────────────────
# 回测（66 组统一 immune 口径 / 72 事件，results_unified.json）：
#   ema_init(EMA20, ebuf2%) mean -0.88% / PF 0.80  vs  现行固定 -15% 的 -1.60% / 0.65
#   且首小时 0 单被 EMA 线打掉 —— 「贴线被噪音甩车」的顾虑在线离现价 5%+ 时不成立
# 规则：入场时初始 STOP_MARKET = 最后一根已收盘 1h（含信号 bar，对齐回测 pre_idx）
# EMA20 ×(1-2%)，与硬止损 entry×(1-SL) 取**更紧者**（见 open_position 的 stop_price
# 封顶逻辑：单根 +40% 大阳线时 EMA20 可落后 20%+，不封顶首小时最坏亏损会击穿 15%
# 风险帽；该封顶只在极端行情收紧，方向保守）。1h 后由 _hourly_trail_check 接管，
# 与 peak trail 取高者、只上移（回测 ema_init 即 max(EMA, peak) ratchet）。
EMA_INIT_PERIOD = 20
EMA_INIT_BUF = 0.02        # 线 = EMA20 ×(1-2%)（回测 ebuf=2% 最优）
EMA_INIT_MIN_GAP = 0.03    # 线须低于现价 ≥3%，否则回退固定 SL（防贴线即触发，
                           # 3% = 原生 TR 被甩车的回踩幅度）
EMA_INIT_MIN_BARS = 60     # 1h 收盘样本不足 → 回退固定 SL

# ── EMA7 线破出场（2026-11-09 用户拍板：「线破即市价出场」用 EMA7 均线）────────
# 取代 2026-11-06 的「每小时 1h peak×(1-TR%) 重挂止损」：重挂是「撤旧→挂新」非原子
# 操作，线常已被现价击穿 → 挂新被币安以「触发价立即触发」拒绝 → 撤了旧没挂上新，
# 且失败不落库导致下一轮重复撤已撤的单永久卡死（实盘 IDOL #67 裸奔 5.5h 扛 -21%，
# 全库 0 笔重挂落库）。改为：第 2 小时起每轮算 EMA7，现价破线 → 直接市价出场。
# 交易所侧初始止损（EMA20 线 / 15% 风险帽）不再被 trail 撤走，常驻兜底跳空与
# EMA 计算失败（fail-safe：线算不出就不出手，只靠兜底止损）。
EMA_TRAIL_PERIOD = 7
EMA_TRAIL_MIN_BARS = 30    # 已收盘 1h 样本不足 → 本轮跳过（交易所止损兜底）


def ema_init_stop_line(settings, symbol: str, event_bar_ts: str | None) -> float | None:
    """首小时初始止损线（EMA20×(1-2%)），守卫不满足返回 None（调用方回退固定 SL）。

    口径对齐回测 _ema_vs_peak.py ema_init：
      - K 线截至事件 bar（event_bar_ts ≤ open_time，含信号 bar）——与回测
        bars_1h < eo+1h 一致；event_bar_ts 缺失时退化为「所有已收盘 1h」
      - seed = 前 20 根均值，再迭代到末端（120 根窗口 → seed 距事件 100+ 根，
        初值影响 (1-2/21)^100 ≈ 0，EMA 已收敛）
    """
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                if event_bar_ts:
                    cur.execute(
                        "SELECT close_px FROM ("
                        "  SELECT close_px, ROW_NUMBER() OVER (ORDER BY open_time DESC) rn"
                        "    FROM biz.asset_klines"
                        "   WHERE symbol=%s AND interval='1h' AND close_px > 0"
                        "     AND open_time <= %s"
                        ") x WHERE rn <= 120", (symbol, event_bar_ts))
                else:
                    cur.execute(
                        "SELECT close_px FROM ("
                        "  SELECT close_px, ROW_NUMBER() OVER (ORDER BY open_time DESC) rn"
                        "    FROM biz.asset_klines"
                        "   WHERE symbol=%s AND interval='1h' AND close_px > 0"
                        "     AND open_time + interval '1 hour' <= NOW()"
                        ") x WHERE rn <= 120", (symbol,))
                closes = [float(r[0]) for r in cur.fetchall()][::-1]
        if len(closes) < EMA_INIT_MIN_BARS:
            return None
        ema = sum(closes[:EMA_INIT_PERIOD]) / EMA_INIT_PERIOD
        alpha = 2.0 / (EMA_INIT_PERIOD + 1)
        for c in closes[EMA_INIT_PERIOD:]:
            ema = ema + alpha * (c - ema)
        return ema * (1 - EMA_INIT_BUF)
    except Exception as e:  # noqa: BLE001 — EMA 线故障不应阻断下单（回退固定 SL）
        print(f"  [ema-init] {symbol} 计算 EMA 止损线失败(fail-open→固定SL): "
              f"{type(e).__name__}: {e}")
        return None


def ema_trail_line(settings, symbol: str) -> float | None:
    """每轮跟踪出场线：已收盘 1h close 的 EMA7（裸线，无 buffer）。

    与 ema_init_stop_line 的分工：
      - init（EMA20×(1-2%)）：入场那刻写死的首小时初始止损
      - trail（EMA7 裸线）：逐轮跟随，现价破线 → 市价出场（exit_reason='trail'）
    样本不足或查询失败返回 None → 调用方本轮不出手（交易所侧风险帽止损兜底）。
    """
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT close_px FROM ("
                    "  SELECT close_px, ROW_NUMBER() OVER (ORDER BY open_time DESC) rn"
                    "    FROM biz.asset_klines"
                    "   WHERE symbol=%s AND interval='1h' AND close_px > 0"
                    "     AND open_time + interval '1 hour' <= NOW()"
                    ") x WHERE rn <= 60", (symbol,))
                closes = [float(r[0]) for r in cur.fetchall()][::-1]
        if len(closes) < EMA_TRAIL_MIN_BARS:
            return None
        ema = sum(closes[:EMA_TRAIL_PERIOD]) / EMA_TRAIL_PERIOD
        alpha = 2.0 / (EMA_TRAIL_PERIOD + 1)
        for c in closes[EMA_TRAIL_PERIOD:]:
            ema = ema + alpha * (c - ema)
        return ema
    except Exception as e:  # noqa: BLE001 — 线故障不出手，兜底止损仍在交易所
        print(f"  [ema-trail] {symbol} 计算 EMA7 出场线失败(本轮跳过): "
              f"{type(e).__name__}: {e}")
        return None


def _as_float(v) -> float | None:
    """数值化（None / 空串 / 非数值 → None）。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def position_scale(sig: dict) -> float:
    """仓位系数（0.5 / 1.0）：A 档按 chg24 分档，B 档恒半仓，其他信号恒 1.0。

    仅下调名义本金，杠杆不变（A 档恒 3x、B 档恒 1x）；依据见常量区
    A_HALF_CHG24_RANGE / B_POSITION_SCALE 注释。
    chg24 缺失/非数值 → A 档按满仓处理（不因数据缺失意外缩仓）。
    """
    st = sig.get("signal_type")
    if st == "MID_LONG":
        return B_POSITION_SCALE
    if st != "SHORT_LONG":
        return 1.0
    try:
        chg24 = float(sig.get("chg_24h_pct"))
    except (TypeError, ValueError):
        return 1.0
    lo, hi = A_HALF_CHG24_RANGE
    return A_HALF_POSITION_SCALE if lo <= chg24 < hi else 1.0


def _tier3(v: float | None, small: float, large: float) -> str:
    """三档分档（缺失/非正 → 'unknown'）。"""
    if v is None or v <= 0:
        return "unknown"
    if v < small:
        return "small"
    if v < large:
        return "mid"
    return "large"


def shadow_mcap_snapshot(settings, symbol: str, sig_px: float,
                         vol_24h_usd) -> dict:
    """影子市值快照（只读、fail-open）：市值档 / 排名 / 换手率，供事后分层验证。

    同一 ticker 常有多个 cmc_id（假币/同名项目/已退市壳），取「最新市值最大」者：
    实测 WIF 有 3 个候选（1.52 亿 / 118 万 / 4.3 万），按市值排序能稳定命中真币。
    任何异常（DB 抖动 / 映射不上 / 快照缺失）都返回 unknown 结构，不给 place_order 抛错。
    """
    vol = _as_float(vol_24h_usd)
    out = {"vol_tier": _tier3(vol, SHADOW_VOL_SMALL_USD, SHADOW_VOL_LARGE_USD),
           "vol_24h_usd": vol, "mcap_tier": "unknown", "mcap_usd": None,
           "mcap_rank": None, "circ_supply": None, "turnover_pct": None,
           "cmc_id": None, "snap_age_h": None, "stale": None}
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    if not base or sig_px <= 0:
        return out
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT m.cmc_id, m.rank_num, q.quote_time, q.circulating_supply"
                    "  FROM src_cmc.cmc_asset_map m"
                    "  JOIN LATERAL (SELECT quote_time, circulating_supply, market_cap"
                    "                  FROM src_cmc.cmc_asset_quote_snapshot s"
                    "                 WHERE s.cmc_id = m.cmc_id"
                    "                   AND s.quote_time >= NOW() - interval '7 days'"
                    "                 ORDER BY quote_time DESC LIMIT 1) q ON TRUE"
                    " WHERE m.is_active AND upper(m.symbol) = %s"
                    " ORDER BY q.market_cap DESC NULLS LAST LIMIT 1", (base.upper(),))
                row = cur.fetchone()
    except Exception:  # noqa: BLE001 — 影子层故障不得拦截真实下单
        return out
    if not row:
        return out
    cmc_id, rank_num, qtime, circ = row
    out["cmc_id"] = int(cmc_id)
    out["mcap_rank"] = int(rank_num) if rank_num else None
    if qtime is not None:
        age = (datetime.now(timezone.utc) - qtime).total_seconds() / 3600.0
        out["snap_age_h"] = round(age, 1)
        out["stale"] = age > SHADOW_SNAP_MAX_AGE_H
    circ = _as_float(circ)
    if circ and circ > 0:
        mcap = circ * sig_px
        out["circ_supply"] = circ
        out["mcap_usd"] = round(mcap, 2)
        out["mcap_tier"] = _tier3(mcap, SHADOW_MCAP_SMALL_USD, SHADOW_MCAP_LARGE_USD)
        if vol and vol > 0:
            out["turnover_pct"] = round(vol / mcap * 100, 2)
    return out


def cap_notional_by_risk(notional: float, balance: float, sl_pct: float) -> tuple[float, str]:
    """按权益风险预算收缩名义。返回 (有效名义, 跳过原因)；不跳过时原因为空串。"""
    if not balance or balance <= 0:
        return 0.0, f"balance_low {balance}"
    if not sl_pct:
        return 0.0, f"risk_budget_unknown sl={sl_pct}"
    cap = balance * RISK_PER_TRADE_PCT / 100.0 / sl_pct
    cap = int(cap * 10) / 10.0          # 向下取 0.1U，确保不越预算
    if cap >= notional:
        return notional, ""
    if cap < MIN_NOTIONAL_USDT:
        return 0.0, (f"risk_budget_too_small bal={balance:.2f} "
                     f"cap={cap:.2f}<{MIN_NOTIONAL_USDT:.0f} sl={sl_pct:.0%}")
    return cap, ""


def place_order(client, settings, sig: dict, live: bool) -> dict:
    """单信号风控 + 下单。返回决策记录。"""
    p = PARAMS.get(sig["signal_type"])
    if p is None:
        return {"decision": "skipped", "reason": "no_params"}
    # 分层杠杆/名义：按信号类型取配置，未列出的回退 env 兜底值
    scale = position_scale(sig)
    notional = NOTIONAL_BY_SIGNAL.get(sig["signal_type"], settings.signal_max_notional_usdt) * scale
    lev = LEVERAGE_BY_SIGNAL.get(sig["signal_type"], settings.signal_leverage)
    margin = notional / lev
    # X1 条件阶梯止损（2026-11-12）：B 档入场硬止损取 8%（峰值浮盈 ≥2% 后由
    # _hourly_trail_check 放宽到 10%，单向不可逆）；A/C 档维持 PARAMS 的 SL。
    sl_eff = X1_TIGHT_SL if sig["signal_type"] == "MID_LONG" else p.get("SL")
    rec = {
        "signal_id": sig["id"], "symbol": sig["symbol"], "signal_type": sig["signal_type"],
        "direction": sig["direction"], "params": p,
        "notional": notional, "leverage": lev,
        # 仓位系数（0.5/1.0）：实盘归因与对账用，随 params/limit 元数据一并落库
        "position_scale": scale,
    }
    if not live or not settings.v2_trade_enabled:
        rec.update(decision="dry_run",
                   reason="V2_TRADE_ENABLED=0 or dry-run")
        return rec
    # 实盘：余额 / 单笔风险预算 / 同币不叠仓 / 持仓上限校验
    bal = client.get_balance("USDT")
    if bal is None:
        rec.update(decision="skipped", reason="balance_unknown")
        return rec
    capped, why = cap_notional_by_risk(notional, bal, sl_eff or 0.10)
    if why:
        rec.update(decision="skipped", reason=why)
        return rec
    if capped < notional:
        print(f"  [risk] {sig['symbol']} 名义 {notional:.1f}U → {capped:.1f}U"
              f"（权益 {bal:.2f}U × {RISK_PER_TRADE_PCT:.0f}% / SL {(sl_eff or 0.10):.0%}）")
        rec["risk_cap"] = {"bal": round(bal, 2), "sl_pct": round((sl_eff or 0.10) * 100, 1),
                           "base_notional": notional, "cap_notional": capped}
        notional, margin = capped, capped / lev
        rec.update(notional=notional, margin=margin)
    if bal < margin * 1.2:
        rec.update(decision="skipped", reason=f"balance_low {bal}")
        return rec
    held = account_positions(client)
    rec["held"] = held  # 审计快照：当时的实际持仓（skip/ordered 全链路可追溯）
    if held is None:
        # 持仓查询失败 → fail-closed：宁可跳过，也不在状态未知时开新仓
        rec.update(decision="skipped", reason="positions_unknown")
        return rec
    if sig["symbol"] in held:
        # 同币已有未平持仓（含跨类型升级，如 MID_LONG→SHORT_LONG）→ 禁止叠仓
        rec.update(decision="skipped", reason="already_holding")
        return rec
    # 持仓数量无上限（2026-11-03 取消 MAX_POSITIONS：策略信号少，有多少开多少；
    # 余额闸门 bal < margin*1.2 已在上面兜底）。bot_held 仅留作审计快照。
    rec["bot_held"] = bot_open_positions(settings)
    # 5m 动量衰减闸门（2026-11-04）：信号时刻前 30min 已回落且上根无 >2% 冲刺
    # → 期望归零（样本外拦截组 43.3% 胜率、中位 −1.1%），跳过入场。
    mom_ok, mom_info = momentum_gate(settings, sig)
    rec["momentum"] = mom_info  # 审计快照：r30/spke/gate 随 params JSON 落库
    if not mom_ok:
        rec.update(decision="skipped", reason="momentum_decayed")
        print(f"  [gate] {sig['symbol']} 动量衰减拦截: "
              f"r30={mom_info.get('r30')} spke={mom_info.get('spke')}")
        return rec
    # 弱动能档回撤闸门（2026-11-11）：A 档 chg24∈[50%,75%) 且 dd≥5% → 跳过
    # 只作用于弱动能档；chg24 ≥75% 不做任何 dd 过滤（该档 dd≥5% 是右尾来源）。
    if sig.get("signal_type") == "SHORT_LONG":
        dd = _as_float((sig.get("params") or {}).get("dd_24h_pct"))
        chg24 = _as_float(sig.get("chg_24h_pct"))
        if dd is not None:
            rec["dd_24h"] = dd  # 审计快照：随 params JSONB 落库（含放行单，供事后归因）
        lo, hi = A_HALF_CHG24_RANGE
        if dd is not None and chg24 is not None and lo <= chg24 < hi and dd >= DD_SKIP_MIN_PCT:
            rec.update(decision="skipped",
                       reason=f"dd_exceed_low_chg dd24={dd:.2f}% chg24={chg24:.1f}%")
            print(f"  [gate] {sig['symbol']} 弱动能档回撤拦截: "
                  f"dd24={dd:.2f}% chg24={chg24:.1f}%")
            return rec
    # 前置渐进形态闸门（2026-11-12）：A 档且前 24h 内无「chg24∈[15%,30%) + 1h vr≥3
    # + 突破前 4h 高点」→ 跳过（垂直拉升追高：均净 −1.36% / PF 0.77 / 右尾 21.4%；
    # 有前置 +1.30% / PF 1.25 / 右尾 25.2%，OOS 三段全正）。
    if sig.get("signal_type") == "SHORT_LONG":
        pre_ok, pre_info = pre_pool_gate(settings, sig)
        rec["pre_pool"] = pre_info  # 审计快照：hits/last_hit_h 随 params JSON 落库
        if not pre_ok:
            rec.update(decision="skipped", reason="no_pre_pool_progressive")
            print(f"  [gate] {sig['symbol']} 无前置渐进形态拦截: "
                  f"bars={pre_info.get('bars')}")
            return rec
    # A 档追高/低流动性/拥挤闸门（2026-12-19）：chg1h≥30% 或 vol24<1亿 或
    # funding≥0.001 任一命中 → 跳过（三者 OR 合并后 A 档放行 62.6%，两段 OOS 一致改善）。
    if sig.get("signal_type") == "SHORT_LONG":
        ac_ok, ac_info = a_chase_gate(sig)
        rec["a_chase"] = ac_info  # 审计快照：hits/chg1h/vol24/funding 随 params JSONB 落库
        if not ac_ok:
            ac_hits = ",".join(ac_info.get("hits") or [])
            rec.update(decision="skipped", reason=f"a_chase {ac_hits}")
            print(f"  [gate] {sig['symbol']} A 档追高/流动性/拥挤拦截: hits={ac_hits} "
                  f"chg1h={ac_info.get('chg1h_pct')} "
                  f"vol24={ac_info.get('vol_24h_usd')} "
                  f"funding={ac_info.get('funding_rate')}")
            return rec
    # 90d 结构位闸门（2026-11-12）：B 档仅保留「收盘价突破近 90 天最高价」的信号；
    # 未破组（PF 0.79）与上市不足 90 天的新股（PF 0.67）一律停开（fail-closed）。
    if sig.get("signal_type") == "MID_LONG":
        b_ok, b_info = b_struct_gate(settings, sig)
        rec["b_struct"] = b_info  # 审计快照：break_90d/high_90d 随 params JSONB 落库
        if not b_ok:
            rec.update(decision="skipped",
                       reason=b_info.get("reason", "not_break_90d"))
            print(f"  [gate] {sig['symbol']} 90d 结构位拦截: "
                  f"gate={b_info.get('gate')} bars={b_info.get('bars')} "
                  f"d90={b_info.get('d90')}")
            return rec
    # ── 5m 回撤限价入场：挂 信号价×0.995 等回撤（2026-11-11，常量区有回测依据）──
    sig_px = float(sig.get("price_usd") or 0)
    if sig_px <= 0:
        rec.update(decision="skipped", reason="no_signal_price")
        return rec
    # 影子市值分档（2026-11-13）：闸门全部放行之后、下单之前，只算不拦（常量区有口径说明）。
    # B 档（90d 突破放行）是分析主体，A 档同步记录作对照组；写 rec → 随审计 JSONB 落库。
    rec["shadow_mcap"] = shadow_mcap_snapshot(
        settings, sig["symbol"], sig_px, sig.get("vol_24h_usd"))
    limit_px = sig_px * (1 - LIMIT_ENTRY_DISCOUNT_PCT / 100)
    # 现价已跌破 限价×(1−SL)（信号后已崩 ≥15%）：挂单会在止损区附近成交，
    # SL 触发价与成交价无法保持合法间隙（多单挂出即触发）→ 入场条件已失效，放弃。
    try:
        cur_px = client.get_price(sig["symbol"])
    except Exception:  # noqa: BLE001
        cur_px = 0
    if cur_px > 0 and sl_eff and cur_px <= limit_px * (1 - sl_eff):
        rec.update(decision="skipped",
                   reason=f"price_below_sl_zone cur={cur_px:.6g} limit={limit_px:.6g}")
        return rec
    # 下单
    client.set_leverage(sig["symbol"], lev)
    # ⚠️ open_position/place_trailing_stop 的 direction 契约是**小写** long/short；
    #    传大写 "LONG" 会落入其 else 分支 → 实际下 SELL/SHORT，多空完全反向
    #    （2026-10-11 实盘复现：SHORT_LONG 信号开出了 -539.1 的空头持仓）。
    direction = "long" if sig["direction"] == "LONG" else "short"
    # 首小时初始止损线（EMA20）：仅做多 + 带 TR 的 hourly_lag 信号（回测覆盖范围），
    # 空单/TRAP_SHORT 不启用（回测未验证）。None → 固定 SL 照旧。
    init_line = None
    if direction == "long" and p.get("SL") and p.get("TR"):
        evt = (sig.get("params") or {}).get("event_bar_ts")
        line = ema_init_stop_line(settings, sig["symbol"], evt)
        if line is not None:
            try:
                cur_px = client.get_price(sig["symbol"])
            except Exception:  # noqa: BLE001
                cur_px = 0
            if cur_px > 0 and line <= cur_px * (1 - EMA_INIT_MIN_GAP):
                init_line = line
                rec["ema_init"] = {"line": line, "period": EMA_INIT_PERIOD,
                                   "buf": EMA_INIT_BUF, "cur_px": cur_px}
            else:
                print(f"  [ema-init] {sig['symbol']} 线 {line:.6g} 与现价 {cur_px:.6g} "
                      f"间隙不足 {EMA_INIT_MIN_GAP:.0%} → 回退固定 SL")
                rec["ema_init"] = {"line": line, "cur_px": cur_px, "skip": "gap"}
        else:
            rec["ema_init"] = {"skip": "insufficient_bars"}
    try:
        r = client.open_position(
            sig["symbol"], direction, notional,
            # 5m 回撤限价（2026-11-11）：LIMIT 代替 MARKET，保护单在同一调用内随挂单
            # 布防（成交先于 SL 触发，无裸奔窗口）；成交状态由 _process_limit_entries 轮询
            entry_price=limit_px,
            leverage=lev,
            stop_loss_pct=sl_eff * 100 if sl_eff else 0,
            # EMA 初始止损线（None=固定 SL）：open_position 内与 fill×(1-SL) 取更紧者，
            # 15% 风险帽始终生效（防 EMA 落后大阳线时首小时亏损超限）
            stop_price=init_line,
            take_profit_pct=p["TP"] * 100 if p.get("TP") else 0,
            # ⚠️ 不再挂 Binance 原生 TRAILING_STOP_MARKET（2026-11-06 决策）：
            #    act=0 callbackRate=3% 让 3,131 笔 100% 在入场后几分钟内被正常 3% 回踩
            #    甩下车，期望 +0.85% 仅是"每小时滞后止损 + 首小时免疫" +3.18% 的 27%。
            #    改由 _hourly_trail_check 实现：入场首小时只保留硬止损，之后每轮按
            #    「入场后已收盘 1h bar 的 MAX(high) × (1-3%)」重挂 STOP_MARKET，
            #    浮盈 ≥5% 时上移到成本线（entry+0.4%）。
        )
        order_id = r.get("orderId")
        # 全量留痕：开仓单原始响应（剔除内部下划线字段）+ 各保护单原始响应（含 orderId）
        entry_resp = {k: v for k, v in r.items() if not k.startswith("_")}
        protective = {
            "stop_loss": r.get("_stop_loss"),
            "trailing_stop": {"mode": "hourly_lag", "tr_pct": p.get("TR") or 0,
                              # EMA 初始止损线（None=固定 SL）：供出场归因区分
                              # 「首小时 EMA 止损」vs「滞后 trail 线」
                              "init_stop_px": init_line,
                              "note": "原生 TRAILING 已移除，由 _hourly_trail_check 接管"},
            "take_profit": r.get("_take_profit"),
        }
        # X1 条件阶梯止损状态（2026-11-12）：入场硬止损 8%，峰值浮盈 ≥2% 后由
        # _hourly_trail_check 放宽到 10% 并置 armed=True（单向不可逆，随 protective
        # 落库；重启/_ensure_protective 自愈都按此状态决定用 8% 还是 10%）。
        if sig["signal_type"] == "MID_LONG":
            protective["x1"] = {"mode": "cond_sl", "armed": False,
                                "arm_pct": X1_ARM_PCT, "tight_sl": X1_TIGHT_SL,
                                "loose_sl": X1_LOOSE_SL}
        qty = float(r.get("_qty") or 0)
        avg = float(r.get("avgPrice") or 0) or float(r.get("_price") or 0)
        # MARKET 单 POST ACK 的 avgPrice 常为 0 → 回查真实成交均价/量（best-effort，失联不阻断）
        if order_id and float(r.get("avgPrice") or 0) <= 0:
            try:
                o = client.get_order(sig["symbol"], order_id)
                entry_resp["_fetched_order"] = o
                avg = float(o.get("avgPrice") or 0) or avg
                qty = float(o.get("executedQty") or 0) or qty
            except Exception as e:  # noqa: BLE001
                print(f"  [warn] {sig['symbol']} 回查成交失败: {type(e).__name__}: {e}")
        # ⚠️ 开仓后保护单校验（2026-10-12 教训：SUSDT/WUSDT 静默裸奔、DOSUSDT −45%）：
        #   ① 校验硬止损是否**真的挂上了**（响应须含 algoId/clientAlgoId 且无 error）；
        #   ② 没挂上 → 补挂一次；
        #   ③ 补挂仍失败 → 回滚：未成交撤单 / 已成交市价全平 + 邮件告警。
        #      **止损是必选保护**，绝不留下「开仓成功但无止损」的裸奔持仓。
        #   原生 TR / TP 是可选增强：失败仅降级/告警，不阻断（SL 仍在，软件 _trail_check 兜底）。
        # ⚠️ 2026-11-13（-4509 修复）：限价单未成交（_unfilled）时交易所没有持仓，
        #   任何 GTE 条件的保护单都挂不上（-4509）。这不是失败，而是「等待回撤」的
        #   正常状态——止损由 _process_limit_entries 在成交后立即补挂（_ensure_fill_stop），
        #   因此此处跳过校验与回滚，直接落到下面的 limit_pending 分支。
        need_sl = bool(sl_eff) and not r.get("_unfilled")
        if r.get("_unfilled") and not _prot_ok(protective.get("stop_loss")):
            protective["stop_loss"] = None  # 未成交阶段本就不该有止损，别留 error 假象
        if need_sl and not _prot_ok(protective.get("stop_loss")):
            print(f"  [verify] {sig['symbol']} 止损未挂上"
                  f"（{protective.get('stop_loss') or '响应缺失'}）→ 补挂一次")
            try:
                # 补挂与首挂同口径：EMA 线与 fill×(1-SL) 取更紧者（风险帽不变）
                trig = None
                if init_line is not None:
                    trig = max(init_line, avg * (1 - sl_eff))
                sl2 = client.place_sltp(sig["symbol"], direction, avg,
                                        sl_eff * 100, is_stop=True, stop_price=trig)
                protective["stop_loss"] = sl2
                print(f"  [verify] {sig['symbol']} 补挂止损 "
                      f"{'成功 algoId=' + str(sl2.get('algoId')) if _prot_ok(sl2) else f'仍失败: {sl2}'}")
            except Exception as e:  # noqa: BLE001
                print(f"  [verify] {sig['symbol']} 补挂止损异常: {type(e).__name__}: {e}")
                protective["stop_loss"] = {"error": f"retry_failed: {type(e).__name__}: {e}"}
        if need_sl and not _prot_ok(protective.get("stop_loss")):
            p_err = r.get("_protective_error") or "止损两次未挂上"
            rb_ok, rb_msg = _rollback_entry(client, sig["symbol"], order_id)
            rec.update(decision="aborted", order=order_id,
                       reason=f"protective_failed: {p_err} | rollback={rb_msg}",
                       rollback_ok=rb_ok, open_price=avg, open_qty=qty,
                       margin=(notional / lev) if lev else None,
                       entry_resp=entry_resp, protective=protective)
            print(f"  [ROLLBACK] {sig['symbol']} 止损两次未挂上→回滚开仓: {p_err} | {rb_msg}")
            _alert_protective_failed(settings, sig, p_err, rb_msg)
            return rec
        # trailing_stop 不再是原生 Binance 挂单（已改为 hourly_lag 模式标注）；
        # 首次入场只挂硬止损 STOP_MARKET，每小时滞后止损由 _hourly_trail_check 上移触发价
        tp = protective.get("take_profit")
        if isinstance(tp, dict) and "error" in tp:
            print(f"  [verify] {sig['symbol']} TP 挂单失败（SL/TR 仍在，继续）: {tp['error']}")
        # 限价挂单（未立即成交）：exec_state='limit_pending'，由
        # _process_limit_entries 轮询：成交 → 补录 ordered+trade_log；
        # 超时（LIMIT_ENTRY_WAIT_MIN）→ 撤限价单+保护单，标 skipped=limit_unfilled。
        rec.update(decision="limit_pending", order=order_id, order_id=order_id,
                   client_order_id=r.get("clientOrderId"),
                   reason=f"limit_placed px={limit_px:.6g}",
                   open_price=avg, open_qty=qty,
                   margin=(notional / lev) if lev else None,
                   entry_resp=entry_resp, protective=protective,
                   # 成交补录（_complete_limit_fill）所需全量元数据随 params 落库：
                   # 状态机靠它在重启后续跑（open_qty/notional/protective…一个都不能少）
                   limit={"order_id": order_id, "px": limit_px,
                          "placed_at": datetime.now(timezone.utc).isoformat(),
                          "wait_min": LIMIT_ENTRY_WAIT_MIN,
                          "open_qty": qty, "notional": notional, "leverage": lev,
                          "position_scale": scale,
                          "margin": (notional / lev) if lev else None,
                          "client_order_id": r.get("clientOrderId"),
                          "entry_resp": entry_resp, "protective": protective})
        print(f"  [limit-entry] {sig['symbol']} 挂 {limit_px:.6g} ×{qty} 等回撤成交"
              f"（{LIMIT_ENTRY_WAIT_MIN}min 窗口，orderId={order_id}）")
    except Exception as e:  # noqa: BLE001
        rec.update(decision="error", reason=f"{type(e).__name__}: {e}")
    return rec


def _filled_order(client, symbol: str, order_id) -> dict | None:
    """按 orderId 查单，返回 FILLED 的订单（否则 None）。用于判定哪张保护单触发了出场。"""
    if not order_id:
        return None
    try:
        o = client.get_order(symbol, order_id)
        return o if str(o.get("status")) == "FILLED" else None
    except Exception:  # noqa: BLE001
        return None


def _attribution_from_trades(client, t: dict, prot: dict) -> tuple[dict | None, str]:
    """algo 保护单触发归因（2026-10-14 BTWUSDT 复盘补充）：SL/TR/TP 现走 Algo Order
    API，记录里只有 algoId 没有 orderId，_filled_order 恒查不到 → 平仓全部落
    manual_or_unknown、close_price=None。改为取 open_ts 后该 symbol 的**平仓方向**
    成交，补 close_price，并按「成交均价 vs 保护单触发价」启发式判定 exit_reason：
      - 成交价 ≈ SL triggerPrice（±10% 容差，覆盖闪崩滑点）→ sl
      - 成交价 ≈ TP triggerPrice（±2%）→ tp（当前策略无 TP，预留）
      - 成交价 > 入场价×0.97 → trail（TR 激活价=入场价×1.05，峰值≥激活价，
        触发价=峰值×0.97 下界≈入场价×1.0185；激活价错位的存量数据放宽到 0.97）
      - 其余 → manual_or_unknown（保留 close_price，reason 如实标注未知）
    启发式无法区分「手动盈利平仓」与 TR，属推断口径（比全 unknown 有用，且 close_price
    必补）。返回 (出场成交记录 dict | None, exit_reason)。
    """
    try:
        start_ms = int(t["open_ts"].replace(tzinfo=timezone.utc).timestamp() * 1000)
        trades = client.get_user_trades(t["symbol"], start_ms=start_ms)
    except Exception as e:  # noqa: BLE001
        print(f"  [reconcile] {t['symbol']} 归因拉成交失败: {type(e).__name__}: {e}")
        return None, "manual_or_unknown"
    is_long = str(t["direction"]).upper() == "LONG"
    close_side = "SELL" if is_long else "BUY"
    closes = [x for x in trades if str(x.get("side")) == close_side]
    if not closes:
        return None, "manual_or_unknown"
    tot_q = sum(float(x.get("qty") or 0) for x in closes)
    if tot_q <= 0:
        return None, "manual_or_unknown"
    avg = sum(float(x.get("price") or 0) * float(x.get("qty") or 0) for x in closes) / tot_q
    last = max(closes, key=lambda x: float(x.get("time") or 0))
    last["_close_avg_price"] = avg  # 加权均价给 close_price（防拆单）
    entry = float(t["open_price"] or 0)
    sl = prot.get("stop_loss") or {}
    tp = prot.get("take_profit") or {}
    tr = prot.get("trailing_stop") or {}
    reason = "manual_or_unknown"
    sl_trig = float(sl.get("triggerPrice") or sl.get("stopPrice") or 0)
    has_tr = bool(tr and (tr.get("algoId") or tr.get("orderId") or tr.get("callbackRate")))
    tr_mode = tr.get("mode") if isinstance(tr, dict) else None
    # 新逻辑（2026-11-06 起）：hourly_lag 模式下 trail 与 sl 共用一张 STOP_MARKET
    # triggerPrice 即当前止损线，须区分是硬止损兜底还是滞后止损上移
    #
    # 单向判定（2026-11-10）：STOP_MARKET 只在价格向不利方向穿过触发价时成交，因此
    # 成交均价必须落在触发价的不利侧——多单 ≤ 触发价×1.005、空单 ≥ 触发价×0.995
    # （0.5% 容差覆盖 tick/round 精度），深于触发价任意多（闪崩滑点，DOSUSDT -65% 级）
    # 都算。⚠ 旧口径 ±10%/15% **双向**容差会把「触发价盈利侧 6~15% 成交的手动平仓」
    # 误判为 sl（2026-11-10 实锤：#72 EDGEUSDT 手动平在 0.4014，触发价 0.3708，
    # 差 8.25% 落在 ±10% 内 → 被标 'sl'，污染出场统计）。
    hit_sl = False
    if sl_trig > 0 and avg > 0:
        hit_sl = (avg <= sl_trig * 1.005) if is_long else (avg >= sl_trig * 0.995)
    if hit_sl:
        if tr_mode == "hourly_lag":
            # 硬止损兜底 vs 滞后止损上移的区分：
            # sl_pct 落库即小数（0.15 = 15%），触发价与 entry×(1-sl_pct) 接近则是硬止损
            sl_pct = float(t.get("sl_pct") or 0.15)
            if is_long:
                hard_sl = entry * (1 - sl_pct)
            else:
                hard_sl = entry * (1 + sl_pct)
            # 5% 容差防 tick 精度 + round；滞后止损线（peak×0.97）必然 > 硬止损
            if abs(sl_trig - hard_sl) / max(hard_sl, 1e-12) <= 0.05:
                reason = "sl"  # 硬止损兜底打掉（-15% 闪崩）
            else:
                # 首小时 EMA 初始止损线（2026-11-06）：挂在 hard 与 trail 之间，
                # 触发价 ≈ init_stop_px → 归为 sl（保命止损，非止盈出场）
                init_px = float(
                    ((prot.get("trailing_stop") or {}).get("init_stop_px")) or 0)
                if init_px > 0 and abs(sl_trig - init_px) / init_px <= 0.03:
                    reason = "sl"  # 首小时 EMA 线打掉
                else:
                    reason = "trail"  # 每小时滞后止损线打掉（主出场路径）
        else:
            reason = "sl"  # 原生逻辑：硬止损触发
    else:
        if sl_trig > 0 and avg > 0 and abs(avg - sl_trig) / sl_trig <= 0.15:
            # 旧双向容差本会判 sl，但成交价在触发价盈利侧 → 止损不可能被触发过。
            # 打告警日志留痕：大概率是手动平仓或未知路径，人工复核时可检索。
            side_txt = "高于" if is_long else "低于"
            print(f"  [attribution] ⚠ {t['symbol']}#{t['id']} 疑似手动/未知出场: "
                  f"成交均价 {avg:.6g} 在止损触发价 {sl_trig:.6g} 的盈利侧"
                  f"（{side_txt}触发价 {abs(avg - sl_trig) / sl_trig:.1%}），"
                  f"旧口径会误判为 sl → 已按 manual_or_unknown 归因")
        tp_trig = float(tp.get("triggerPrice") or 0) if isinstance(tp, dict) else 0
        if tp_trig > 0 and avg > 0 and abs(avg - tp_trig) / tp_trig <= 0.02:
            reason = "tp"
        elif entry > 0 and (
            (is_long and avg >= entry * 0.97 - entry * 0.02)
            or (not is_long and avg <= entry * 1.03 + entry * 0.02)
        ):
            # 多单：原生 TR callbackRate=3%，理论触发价 ≥ 峰值×0.97 ≥ 入场价×0.97；
            # 空单：对称，触发价 ≤ 谷值×1.03 ≤ 入场价×1.03。
            # 容差 ±2% 覆盖滑点（JCT #47 close 0.007608 vs entry×0.97 0.007613，
            # 差 0.07% 因 tick 精度刚好没命中旧条件 > entry×0.97）。
            reason = "trail"
        elif has_tr and entry > 0 and (
            (is_long and avg > entry * 0.85)
            or (not is_long and avg < entry * 1.15)
        ):
            # 兜底：保护单里明确挂了原生 TR（algoId/callbackRate 存在），
            # 且 close_price 没击穿 SL15% → 必是 TR 触发
            reason = "trail"
    return last, reason


def _trail_check(client, conn) -> int:
    """软件跟踪止盈降级兜底（仅处理 Binance 原生 TR 挂单失败的裸奔仓，--watch 每轮调用）。

    与 Binance 原生 TRAILING_STOP_MARKET 让道：
      Binance 原生 TR（algoId 存在）用 tick 级实时峰值追踪、act=0 入场即激活，比
      软件轮询（5min 间隔 + bar high 累积峰值）**更能锁住利润**。正常有 Binance TR
      保护单的仓位由交易所侧独管，本函数只处理 place_trailing_stop 调用失败、
      protective_orders.trailing_stop.algoId 缺失的裸奔仓（降级 fallback）。

    回测（backtest_trade_params.py）TR 判定：
        ph = 入场后各已收盘 bar 的滚动最高 high（不含入场 bar、不含当前判定 bar）
        触发 = low <= ph × (1-tr)，出场价 = ph×(1-tr)
    实盘对齐：峰值 = biz.asset_klines 中入场后**已收盘** 5m/15m/1h bar（任一可用）
    的 MAX(high_px)（未收盘 bar 不计入，等同回测「1 PRECEDING」语义；空单用
    MIN(low_px)），每轮轮询最新价，触及 峰值×(1-tr)（多单）/ 谷值×(1+tr)（空单）
    → 市价平仓。

    ⚠️ 峰值周期（2026-10-13 DOSUSDT 教训）：原实现只取**已收盘 1h bar** —— 入场后
    第一根符合条件的 1h bar 可能在一小时后才收盘，期间价格暴涨暴跌对 TR 完全盲区
    （DOSUSDT 21:08 入场、21:40 冲到 +102%、21:45 一根 5m 崩 −65%，TR 峰值恒为 0，
    全程无感）。改为 5m/15m/1h **任一已收盘 bar** 取峰：活跃币 5m bar 每 5 分钟收盘，
    入场后 5 分钟即有峰值，盲区从「~1 小时」缩到「~5 分钟」，且仍保持「仅已收盘
    bar、峰值 bar 自身不触发」的回测语义。

    与原生 TRAILING_STOP_MARKET 的关键差异（2026-10-12 对齐原因）：
    原生 TR 从「挂单时最新价（入场价）」激活，入场后回调 ≥3% 立即触发；回测峰值
    从「入场后 bar 的 high」累积（回调 bar 的 high 低于入场价时触发线更低），
    「入场即回调≥3%再突破」的币回测能吃到突破、原生 TR 却在回调中被打掉。
    本函数复刻回测判定，消除该乐观偏差。

    ⚠️ 近似：触发判定用每轮轮询时刻价格（默认 5min），回测用 bar 的 low——
    轮询间隔内的瞬时触达可能漏检（价格快速跌破触发线又拉回）。回调 3% 多为趋势性
    回撤，5min 采样大概率能捕捉；可调小 --interval 提高灵敏度。

    返回本轮平仓笔数。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT t.id, t.symbol, t.direction, t.tr_pct, t.open_ts, t.protective_orders, "
            "       (SELECT COALESCE(MAX(k.high_px), 0) FROM biz.asset_klines k "
            "         WHERE k.symbol = t.symbol AND k.open_time >= t.open_ts "
            "           AND ((k.interval = '5m'  AND k.open_time + interval '5 minutes'  <= NOW())"
            "             OR (k.interval = '15m' AND k.open_time + interval '15 minutes' <= NOW())"
            "             OR (k.interval = '1h'  AND k.open_time + interval '1 hour'     <= NOW()))) "
            "       AS peak, "
            "       (SELECT COALESCE(MIN(k.low_px), 1e18) FROM biz.asset_klines k "
            "         WHERE k.symbol = t.symbol AND k.open_time >= t.open_ts "
            "           AND ((k.interval = '5m'  AND k.open_time + interval '5 minutes'  <= NOW())"
            "             OR (k.interval = '15m' AND k.open_time + interval '15 minutes' <= NOW())"
            "             OR (k.interval = '1h'  AND k.open_time + interval '1 hour'     <= NOW()))) "
            "       AS trough "
            "FROM biz.v2_trade_log t "
            "WHERE t.close_ts IS NULL AND t.exit_order_id IS NULL "
            "  AND t.origin = 'bot' AND COALESCE(t.tr_pct, 0) > 0 "
            "  AND COALESCE(t.protective_orders->'trailing_stop'->>'algoId', 'NULL') = 'NULL' "
            "  AND COALESCE(t.protective_orders->'trailing_stop'->>'mode', '') = 'software' "
            "ORDER BY t.open_ts")
        rows = [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]
    n = 0
    for t in rows:
        try:
            tr = float(t["tr_pct"])  # tr_pct 落库即小数（0.03 = 3%）
            is_long = str(t["direction"]).upper() == "LONG"
            if is_long:
                peak = float(t["peak"] or 0)
                if peak <= 0:
                    continue  # 入场后尚无已收盘 bar，等待
                trigger_px = peak * (1 - tr)
                ref_px = peak
            else:
                trough = float(t["trough"] or 0)
                if trough <= 0 or trough >= 1e17:
                    continue
                trigger_px = trough * (1 + tr)
                ref_px = trough
            cur_px = client.get_price(t["symbol"])
            hit = (cur_px <= trigger_px) if is_long else (cur_px >= trigger_px)
            if not hit:
                continue
            # 触发 → 市价全平（复用 close_expired 流程；exit_reason='trail'）
            amt = client.get_position_amt(t["symbol"])
            if amt == 0:
                continue
            pos_side = "LONG" if amt > 0 else "SHORT"
            close_side = "SELL" if amt > 0 else "BUY"
            # 2026-11-10 修复：quantity 平仓（MARKET+closePosition 被 -4136 拒）；
            # 先平仓成功再撤保护单——失败时保护单保留，下轮重试，杜绝裸奔
            r = client.place_order(symbol=t["symbol"], side=close_side, order_type="MARKET",
                                   quantity=abs(amt), position_side=pos_side)
            _cancel_protective_orders(client, t["symbol"], t.get("protective_orders"))
            oid = r.get("orderId")
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE biz.v2_trade_log SET exit_order_id=%s, exit_reason='trail', "
                    "close_resp=%s::jsonb, updated_at=NOW() WHERE id=%s",
                    (oid, json.dumps(r), t["id"]))
            print(f"  [trail] {t['symbol']} 峰值{ref_px:.6g} 回撤{tr*100:.0f}% 触发，"
                  f"市价平仓 orderId={oid}（触发线={trigger_px:.6g}）")
            n += 1
        except Exception as e:  # noqa: BLE001
            print(f"  [trail] {t['symbol']} 异常: {type(e).__name__}: {e}")
    return n


def _hourly_trail_check(client, conn, settings) -> int:
    """EMA7 线破市价出场 + 浮盈保本止损（主出场逻辑，--watch 每轮调用）。

    出场规则（2026-11-09 用户拍板「线破即市价出场，线用 1h EMA7」）：
      - 入场后首小时**只保留入场时的初始止损**（EMA20 线 / 风险帽 -SL%，免疫回踩甩车）
      - 第 2 小时起每轮算「已收盘 1h close 的 EMA7 裸线」（ema_trail_line），
        现价破线（多 ≤ 线 / 空 ≥ 线）→ 市价全平（quantity）→ 撤保护单 → exit_reason='trail' 落库
      - 浮盈 ≥5% 时止损上移到成本覆盖线（entry ± 0.4%），跳空也不亏；
        **保本上移后**（本轮触发或此前已上移），每小时收盘的 EMA7 线值并入止损
        目标（多单取更高/空单取更低，与保本线取更紧者；2026-11-10 用户拍板）——
        交易所侧触线即出，进程挂了也生效；与上方软件线破出场互为兜底
      - 交易所侧初始止损（EMA20 线 / 15% 风险帽）**不再被 trail 撤走**，常驻兜底；
        fail-safe：EMA 样本不足/查询失败 → 本轮不出手，只靠兜底止损

    弃用「1h peak×(1-TR%) 每小时重挂」的根因（2026-11-08 IDOL #67 事故）：
      重挂是非原子的撤旧→挂新——线常已被现价击穿 → 挂新被币安以「触发价立即触发」
      拒绝（-4021）→ 撤了旧没挂上新且失败不落库 → 下轮重复撤已撤的单（-2011）永久
      卡死、裸奔 5.5h 扛 -21%；_ensure_protective 只看 DB algoId 存在，对「交易所
      已撤」全盲。改为市价出场后不存在「挂新失败」这一环；保本上移与保本后 EMA7
      线止损上移仍需撤旧挂新，已加 -2011/-2013 容忍 + 挂新失败写 error 标记触发
      _ensure_protective 自愈。
      - 仅管 protective_orders.trailing_stop.mode='hourly_lag' 的单；存量 mode='software'
        由 _trail_check 处理，互不干扰

    返回本轮线破出场 + 实际重挂止损的笔数合计。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT t.id, t.symbol, t.direction, t.open_ts, t.open_price, "
            "       t.sl_pct, t.tr_pct, t.protective_orders, t.signal_type, "
            "       (SELECT MAX(k.high_px) FROM biz.asset_klines k "
            "         WHERE k.symbol = t.symbol AND k.interval = '1h' "
            # peak 起点 = 事件收盘时刻（event_bar_ts + 1h），对齐回测 peak_min_t：
            # open_ts 是成交时刻（永远不在整点），若直接 >= open_ts 会把入场后第一根
            # 1h bar（open_time=整点 < open_ts）排除 → trail 晚生效 1h、peak 少一根。
            # 无 event_bar_ts 的存量单退回到 open_ts 向下取整到小时。
            "           AND k.open_time >= COALESCE(t.event_bar_ts + interval '1 hour', "
            "                                       date_trunc('hour', t.open_ts)) "
            "           AND k.open_time + interval '1 hour' <= NOW() "
            "       ) AS peak_1h "
            "FROM biz.v2_trade_log t "
            "WHERE t.close_ts IS NULL AND t.exit_order_id IS NULL "
            "  AND t.origin = 'bot' "
            "  AND COALESCE(t.protective_orders->'trailing_stop'->>'mode', '') = 'hourly_lag' "
            "ORDER BY t.open_ts")
        rows = [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]
    n = 0
    for t in rows:
        try:
            amt = client.get_position_amt(t["symbol"])
            if abs(amt) <= 0:
                continue  # 已平仓，交给 _reconcile_closed 回填

            direction = "long" if str(t["direction"]).upper() == "LONG" else "short"
            entry = float(t["open_price"] or 0)
            if entry <= 0:
                continue
            sl_pct = float(t.get("sl_pct") or 0.15)

            prot = t.get("protective_orders") or {}
            sl = prot.get("stop_loss") or {}
            cur_stop = float(sl.get("triggerPrice") or sl.get("stopPrice") or 0)

            # ── 当前价与持仓时长 ──
            cur_px = client.get_price(t["symbol"])
            elapsed = datetime.now(timezone.utc) - t["open_ts"]
            elapsed_h = elapsed.total_seconds() / 3600.0

            # ── EMA7 线破 → 市价全平（quantity）+ 撤保护单（第 2 小时起，2026-11-09 拍板）──
            # 线每轮只算一次：既做线破判定，也供下方「保本后并入止损」复用
            line = None
            if elapsed_h >= 1.0:
                line = ema_trail_line(settings, t["symbol"])
                if line is not None and line > 0:
                    broken = (cur_px <= line) if direction == "long" else (cur_px >= line)
                    if broken:
                        pos_side = "LONG" if direction == "long" else "SHORT"
                        close_side = "SELL" if direction == "long" else "BUY"
                        # 2026-11-10 修复（EDGEUSDT #72 事故根因）：MARKET 单不支持
                        # closePosition=true，币安拒 -4136 → 线破出场上线以来 0 次成功，
                        # 且旧时序先撤保护单再下必失败单 → 裸奔 5h41m。改为 quantity 平仓
                        # + 先平仓成功再撤保护单（失败时保护单保留，下轮重试）。
                        r = client.place_order(symbol=t["symbol"], side=close_side,
                                               order_type="MARKET", quantity=abs(amt),
                                               position_side=pos_side)
                        _cancel_protective_orders(client, t["symbol"], prot)
                        oid = r.get("orderId")
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE biz.v2_trade_log SET exit_order_id=%s, "
                                "exit_reason='trail', close_resp=%s::jsonb, "
                                "updated_at=NOW() WHERE id=%s",
                                (oid, json.dumps(r), t["id"]))
                        print(f"  [hourly-trail] {t['symbol']} EMA7 线破出场 "
                              f"cur={cur_px:.6g} line={line:.6g} "
                              f"elapsed={elapsed_h:.1f}h orderId={oid}")
                        n += 1
                        continue

            # ── X1 条件阶梯止损（B 档，2026-11-12，常量区有回测依据）──
            # 初始硬止损 8%；峰值浮盈 ≥2% 后放宽到 10%，单向不可逆。
            # 放宽 = 止损**向下移动**，与下方「只上移不回撤」的 ratchet 语义相反，
            # 故必须在此处显式撤旧挂新一次；armed 状态落 protective_orders.x1，
            # 重启/自愈都不回退。挂新失败沿用 error 标记 + _ensure_protective 自愈。
            x1 = prot.get("x1") or {}
            x1_on = (str(t.get("signal_type")) == "MID_LONG"
                     and x1.get("mode") == "cond_sl")
            x1_armed = bool(x1.get("armed"))
            peak_1h = float(t.get("peak_1h") or 0)
            if x1_on and not x1_armed and peak_1h > 0:
                pnl_peak = ((peak_1h / entry - 1) if direction == "long"
                            else (1 - peak_1h / entry))
                if pnl_peak >= X1_ARM_PCT:
                    loose = (entry * (1 - X1_LOOSE_SL) if direction == "long"
                             else entry * (1 + X1_LOOSE_SL))
                    # 现价必须仍在放宽线的盈利侧，否则挂上即触发（-2021 拒单）
                    side_ok = ((cur_px > loose * 1.002) if direction == "long"
                               else (cur_px < loose * 0.998))
                    if not side_ok:
                        print(f"  [x1] {t['symbol']} 峰值浮盈 {pnl_peak:.2%} 已达标，"
                              f"但现价 {cur_px:.6g} 越过放宽线 {loose:.6g} → 本轮不挂"
                              f"（紧止损仍在交易所兜底）")
                    else:
                        try:
                            if sl.get("algoId"):
                                client.cancel_algo_order(algo_id=sl["algoId"])
                            elif sl.get("clientAlgoId"):
                                client.cancel_algo_order(client_algo_id=sl["clientAlgoId"])
                            elif sl.get("orderId"):
                                client.cancel_order(t["symbol"], sl["orderId"])
                        except Exception as e:  # noqa: BLE001
                            msg = f"{type(e).__name__}: {e}"
                            if not any(k in msg for k in ("-2011", "-2013", "Unknown order",
                                                          "does not exist")):
                                print(f"  [x1] 撤旧紧止损失败 {t['symbol']}，跳过本轮: {msg}")
                                continue
                        try:
                            new_sl = client.place_sltp(t["symbol"], direction, entry, 0.0,
                                                       is_stop=True, stop_price=loose)
                        except Exception as e:  # noqa: BLE001
                            print(f"  [x1] 挂宽止损失败 {t['symbol']} id={t['id']}，"
                                  f"写 error 标记待下轮自愈: {type(e).__name__}: {e}")
                            prot["stop_loss"] = {
                                "error": f"x1_place_failed: {type(e).__name__}: {e}",
                                "target_stop": loose}
                            _save_prot(conn, t["id"], prot)
                            continue
                        new_sl["mode"] = "hourly_lag"
                        new_sl["target_stop"] = loose
                        new_sl["elapsed_hours"] = round(elapsed_h, 2)
                        new_sl["peak_1h"] = peak_1h
                        prot["stop_loss"] = new_sl
                        prot["x1"] = {**x1, "armed": True,
                                      "peak_pct": round(pnl_peak, 4),
                                      "armed_at": datetime.now(timezone.utc).isoformat()}
                        _save_prot(conn, t["id"], prot)
                        print(f"  [x1] {t['symbol']} 峰值浮盈 {pnl_peak:.2%} ≥ "
                              f"{X1_ARM_PCT:.0%} → 止损放宽 {X1_TIGHT_SL:.0%}→"
                              f"{X1_LOOSE_SL:.0%}（{cur_stop:.6g}→{loose:.6g}）")
                        n += 1
                        continue
            if x1_on:
                sl_pct = X1_LOOSE_SL if x1_armed else X1_TIGHT_SL

            # ── 目标止损（仅浮盈保本上移；交易所侧初始止损常驻不撤）──
            # 基础：硬止损兜底线
            if direction == "long":
                base_stop = entry * (1 - sl_pct)
            else:
                base_stop = entry * (1 + sl_pct)
            target_stop = base_stop

            # 浮盈保本：峰值浮盈 ≥5% 时止损上移到成本覆盖线（entry ± 0.4%）
            # 峰值口径 = 已收盘 1h peak（SQL 子查询，避免额外查询）；
            # 要求价格已走到 peak_1h 才能触发保本（否则 peak 只是假顶）
            peak_for_be = peak_1h if elapsed_h >= 1.0 else 0
            if direction == "long" and peak_for_be > 0 and cur_px >= peak_for_be * 0.995:
                pnl_pct = peak_for_be / entry - 1
                if pnl_pct >= BREAKEVEN_TRIGGER_PCT / 100:
                    be_stop = entry * (1 + BREAKEVEN_COST_COVER_PCT / 100)
                    if be_stop > target_stop:
                        target_stop = be_stop
            elif direction == "short" and peak_for_be > 0 and cur_px <= peak_for_be * 1.005:
                pnl_pct = 1 - peak_for_be / entry
                if pnl_pct >= BREAKEVEN_TRIGGER_PCT / 100:
                    be_stop = entry * (1 - BREAKEVEN_COST_COVER_PCT / 100)
                    if be_stop < target_stop:
                        target_stop = be_stop

            # ── 保本是否已生效：本轮峰值条件触发，或此前轮次已把止损移到保本线内侧 ──
            if direction == "long":
                be_line = entry * (1 + BREAKEVEN_COST_COVER_PCT / 100)
                be_active = (target_stop >= be_line
                             or (cur_stop > 0 and cur_stop >= be_line * 0.995))
            else:
                be_line = entry * (1 - BREAKEVEN_COST_COVER_PCT / 100)
                be_active = (target_stop <= be_line
                             or (0 < cur_stop <= be_line * 1.005))

            # ── 保本后：每小时收盘 EMA7 线值并入止损，取更紧者（2026-11-10 用户拍板）──
            # 交易所侧触线即出（进程挂了也生效），与上方软件线破出场互为兜底。
            # 线破已在上方出场 → 走到此处必然是「价格在线盈利侧」，触发价方向合法
            #（多单线 < 现价 / 空单线 > 现价），不会 -2021「立即触发」拒单。
            # 线回落时取更紧者 + 幂等检查（下）→ 止损只上移不回撤。
            target_before_line = target_stop
            if be_active and line is not None and line > 0:
                if direction == "long" and line > target_stop:
                    target_stop = line
                elif direction == "short" and line < target_stop:
                    target_stop = line

            # ── 幂等检查 ──
            if cur_stop > 0:
                # 0.5% 容差防 tick 抖动重复撤挂（每次撤挂会消耗 API 额度）
                if direction == "long" and cur_stop >= target_stop * 0.995:
                    continue
                if direction == "short" and cur_stop <= target_stop * 1.005:
                    continue

            # ── 撤旧挂新 ──
            try:
                if sl.get("algoId"):
                    client.cancel_algo_order(algo_id=sl["algoId"])
                elif sl.get("clientAlgoId"):
                    client.cancel_algo_order(client_algo_id=sl["clientAlgoId"])
                elif sl.get("orderId"):
                    client.cancel_order(t["symbol"], sl["orderId"])
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                # 旧单已死（-2011 重复撤 / -2013 不存在 / Unknown order）→ 继续挂新；
                # 其他错误旧单生死未知 → 跳过本轮，防双止损
                if not any(k in msg for k in ("-2011", "-2013", "Unknown order",
                                              "does not exist")):
                    print(f"  [hourly-trail] 撤旧止损失败 {t['symbol']}，跳过本轮: {msg}")
                    continue
                print(f"  [hourly-trail] 旧止损已不存在 {t['symbol']}，继续挂新 "
                      f"({msg[:60]})")

            try:
                new_sl = client.place_sltp(t["symbol"], direction, entry, 0.0,
                                           is_stop=True, stop_price=target_stop)
            except Exception as e:  # noqa: BLE001
                # 挂新失败（旧单已撤）→ 写 error 标记落库：_prot_ok 见 error 键即 False，
                # 下一轮 _ensure_protective 按 sl_pct 兜底补挂（自愈，不再裸奔卡死）
                print(f"  [hourly-trail] 挂新止损失败 {t['symbol']} id={t['id']}，"
                      f"写 error 标记待下轮自愈: {type(e).__name__}: {e}")
                prot["stop_loss"] = {
                    "error": f"hourly_trail_place_failed: {type(e).__name__}: {e}",
                    "target_stop": target_stop,
                }
                _save_prot(conn, t["id"], prot)
                continue

            new_sl["mode"] = "hourly_lag"
            new_sl["target_stop"] = target_stop
            new_sl["elapsed_hours"] = round(elapsed_h, 2)
            new_sl["peak_1h"] = float(t.get("peak_1h") or 0)
            prot["stop_loss"] = new_sl
            _save_prot(conn, t["id"], prot)

            if elapsed_h < 1.0:
                why = "首小时免疫（仅初始止损）"
            elif target_stop != target_before_line:
                why = f"保本后并入 EMA7 线止损（line={line:.6g}）"
            elif (direction == "long" and target_stop > base_stop) or (
                    direction == "short" and target_stop < base_stop):
                why = f"浮盈保本上移（peak={float(t.get('peak_1h') or 0):.6g}）"
            else:
                why = "止损补挂（原单缺失/error 自愈）"
            print(f"  [hourly-trail] {t['symbol']} 止损 {cur_stop:.6g}→{target_stop:.6g} "
                  f"elapsed={elapsed_h:.1f}h {why}")
            n += 1
        except Exception as e:  # noqa: BLE001
            print(f"  [hourly-trail] {t['symbol']} 异常: {type(e).__name__}: {e}")
    return n


def close_expired(client, conn) -> int:
    """到期平仓：持有 ≥ planned_hold_h 且仍持仓的机器人单，市价了结（对齐回测）。

    回测出场规则：持有 N 小时未触发 TRAIL/SL/TP → 按第 N 根收盘平仓（见
    backtest_trade_params.py）。实盘此前只挂 TRAIL3/SL10%，不会到期了结，导致
    未触发保护单的持仓无限期持有 —— 出场分布与回测不一致。本函数补齐该支：
    市价全平（quantity）→ 撤保护单 → 写 exit_order_id/exit_reason='expiry'，盈亏由
    _reconcile_closed 下一轮按该 orderId 精确回填（close_ts 待成交明细齐备后置）。

    仅处理 origin='bot'（手动单不入本表、不受影响）。返回本轮平仓笔数。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, symbol, open_ts, planned_hold_h, protective_orders FROM biz.v2_trade_log "
            "WHERE close_ts IS NULL AND exit_order_id IS NULL AND origin = 'bot' "
            "  AND planned_hold_h IS NOT NULL AND planned_hold_h > 0 "
            "  AND NOW() >= open_ts + (planned_hold_h * INTERVAL '1 hour') "
            "ORDER BY open_ts")
        rows = [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]
    n = 0
    for t in rows:
        try:
            amt = client.get_position_amt(t["symbol"])
            if amt == 0:
                continue  # 已被 TRAIL/SL 平掉，交给 _reconcile_closed 回填
            pos_side = "LONG" if amt > 0 else "SHORT"
            close_side = "SELL" if amt > 0 else "BUY"
            # 2026-11-10 修复：quantity 平仓（MARKET+closePosition 被 -4136 拒，到期平仓
            # 上线以来 0 次成功）；先平仓成功再撤保护单，失败时保护单保留、下轮重试
            r = client.place_order(symbol=t["symbol"], side=close_side, order_type="MARKET",
                                   quantity=abs(amt), position_side=pos_side)
            _cancel_protective_orders(client, t["symbol"], t.get("protective_orders"))
            oid = r.get("orderId")
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE biz.v2_trade_log SET exit_order_id=%s, exit_reason='expiry', "
                    "close_resp=%s::jsonb, updated_at=NOW() WHERE id=%s",
                    (oid, json.dumps(r), t["id"]))
            print(f"  [expiry] {t['symbol']} 持有≥{t['planned_hold_h']}h 市价平仓 orderId={oid}")
            n += 1
        except Exception as e:  # noqa: BLE001
            print(f"  [expiry] {t['symbol']} 平仓失败: {type(e).__name__}: {e}")
    return n


def _reconcile_closed(client, settings, conn) -> int:
    """对账：查 v2_trade_log 中未平仓记录，回填出场明细与盈亏。

    出场判定（全量留痕）：
    - 到期平仓（close_expired 已写入 exit_order_id）：出场单已知，直接用其 orderId 取成交；
    - TRAIL/SL/TP 触发：先按记录里的 orderId 查（普通单路径）；algo 条件单没有
      orderId（只有 algoId），退回 _attribution_from_trades 用平仓成交启发式归因
      （2026-10-14 BTWUSDT 复盘：algo 单触发后原逻辑恒落 manual_or_unknown、
      close_price=None）。
    再按出场单 orderId 拉 userTrades，**把盈亏精确定位到本笔订单**（realizedPnl，
    手续费取负），从而剔除同币手动单对 income 的污染。无保护单成交（运维手动平仓）
    才回退按 symbol 时间窗 income，并标 exit_reason='manual_or_unknown' 以区分口径。
    返回本次回填笔数。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, signal_id, symbol, direction, open_ts, open_price, protective_orders, "
            "       order_id, exit_order_id, exit_reason "
            "FROM biz.v2_trade_log WHERE close_ts IS NULL ORDER BY open_ts")
        rows = [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]
    n = 0
    for t in rows:
        try:
            exit_order_id = t.get("exit_order_id")
            exit_order = None
            if exit_order_id:
                # 到期平仓路径：出场单是本进程下的市价平仓单，orderId 已知，直接用其取成交，
                # 不再重复判定保护单。
                exit_reason = t.get("exit_reason") or "expiry"
                exit_order = _filled_order(client, t["symbol"], exit_order_id)
                if exit_order is None:
                    continue  # 尚未成交，下轮再试
            else:
                if client.get_position_amt(t["symbol"]) != 0:
                    continue  # 仍持仓
                # 平仓后清理遗留的保护单：SL 与 TR 都是 closePosition 单，只会触发其中一个，
                # 另一个在 API 侧不会随持仓归零自动撤销；若不撤，同 symbol 下次开仓会被这张
                # 旧单立即平掉（币安 API 不提供 UI 那种「成交自动撤销同类单」的行为）。
                # 子账户的 Algo 条件单（可能不进 openOrders）按 clientAlgoId 一并撤销。
                prot = t.get("protective_orders") or {}
                _cancel_protective_orders(client, t["symbol"], prot)
                exit_reason = "unknown"
                for key, reason in (("stop_loss", "sl"), ("trailing_stop", "trail"),
                                    ("take_profit", "tp")):
                    filled = _filled_order(client, t["symbol"], (prot.get(key) or {}).get("orderId"))
                    if filled:
                        exit_order, exit_reason = filled, reason
                        break
                if exit_order is None:
                    # algo 保护单（SL/TR/TP）只有 algoId 没有 orderId，_filled_order 查不到
                    # → 用 open_ts 后平仓成交启发式归因（close_price 必补，reason 尽力）
                    exit_order, exit_reason = _attribution_from_trades(client, t, prot)

            close_price = None
            close_resp = None
            income_detail = None
            if exit_order is not None:
                exit_order_id = exit_order.get("orderId") or exit_order_id
                close_resp = exit_order
                close_price = float(exit_order.get("_close_avg_price")
                                    or exit_order.get("avgPrice") or 0) or None
                exit_trades = client.get_user_trades(t["symbol"], order_id=exit_order_id)
                if not exit_trades:
                    continue  # 成交明细尚未就绪，下轮再回填（避免误写 0 盈亏）
                # 🔧 修复：补 entry 侧手续费
                # 之前只查 exit 的 trades → commission_usdt 漏了开仓 MARKET 单的 taker fee
                # 导致 "realized_pnl + commission" 净盈亏比交易所高 ~0.02~0.03U/笔
                all_trades = list(exit_trades)
                entry_oid = t.get("order_id")
                if entry_oid:
                    try:
                        entry_trades = client.get_user_trades(t["symbol"], order_id=entry_oid)
                        all_trades = list(entry_trades) + list(exit_trades)
                    except Exception:  # noqa: BLE001 — entry 单查不到就只算 exit，别阻断
                        pass
                income_detail = all_trades
                # realizedPnl 只取 exit 侧（它已经是从 entry 成本算到 exit 的完整 PnL）
                pnl = sum(float(x.get("realizedPnl", 0)) for x in exit_trades)
                # commission = entry + exit 全部（userTrades.commission 为正数→取负）
                comm = -sum(float(x.get("commission", 0)) for x in all_trades)
            else:
                exit_reason = "manual_or_unknown"
                start_ms = int(t["open_ts"].replace(tzinfo=timezone.utc).timestamp() * 1000)
                incomes = client.get_income(t["symbol"], start_ms=start_ms)
                income_detail = incomes
                pnl = sum(float(i.get("income", 0)) for i in incomes
                          if i.get("incomeType") == "REALIZED_PNL")
                # get_income 的 COMMISSION 已是全部手续费（entry+exit+funding 抵扣）→ 不用补
                comm = sum(float(i.get("income", 0)) for i in incomes
                           if i.get("incomeType") == "COMMISSION")

            net_pnl = pnl + comm
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE biz.v2_trade_log SET close_ts=NOW(), close_price=%s, "
                    "realized_pnl_usdt=%s, commission_usdt=%s, win=%s, exit_reason=%s, "
                    "exit_order_id=%s, close_resp=%s::jsonb, income_detail=%s::jsonb, "
                    "updated_at=NOW() WHERE id=%s",
                    (close_price, pnl, comm, net_pnl > 0, exit_reason, exit_order_id,
                     json.dumps(close_resp) if close_resp else None,
                     json.dumps(income_detail) if income_detail else None, t["id"]),
                )
            print(f"  [reconcile] {t['symbol']} 已平仓 exit={exit_reason} "
                  f"pnl={pnl:+.4f} comm={comm:+.4f} net={net_pnl:+.4f} win={net_pnl>0}")
            # 影子层：出场滑点回填（仅写 params.shadow_mcap，失败不影响对账）
            _shadow_exit_fill(conn, t, close_price, exit_reason)
            n += 1
        except Exception as e:  # noqa: BLE001
            print(f"  [reconcile] {t['symbol']} 对账失败: {type(e).__name__}: {e}")
    return n


def _shadow_exit_fill(conn, t: dict, close_price, exit_reason: str) -> None:
    """影子层：出场滑点回填（只写 params.shadow_mcap，不碰任何交易字段）。

    参考价取「实际触发的那张保护单」的 triggerPrice（sl/trail/tp 都有）：
      - sl   → stop_loss.triggerPrice（含 X1 阶梯/保本上移后的当前值）
      - trail→ trailing_stop.triggerPrice
      - 其它（EMA7 线破市价、人工平仓）没有可复现触发价 → 只记 exit_px，滑点留空
    多单滑点 = 成交/触发 − 1（正数=更差）；空单取反，保证「正数=成本」口径统一。
    """
    sid = t.get("signal_id")
    if not sid or not close_price:
        return
    prot = t.get("protective_orders") or {}
    key = {"sl": "stop_loss", "trail": "trailing_stop",
           "tp": "take_profit"}.get(exit_reason)
    trig = 0.0
    if key:
        po = prot.get(key) or {}
        trig = (_as_float(po.get("triggerPrice"))
                or _as_float(po.get("stopPrice")) or 0.0)
    sign = 1.0 if (t.get("direction") or "LONG") == "LONG" else -1.0
    patch = {"exit_px": close_price, "exit_reason": exit_reason}
    if trig > 0:
        slip = sign * (close_price / trig - 1.0)
        patch.update({"exit_trigger_px": trig,
                      "exit_slippage_pct": round(slip * 100, 4),
                      "exit_slippage_bp": round(slip * 10000, 1)})
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE biz.scan_gainer_signal SET params = "
                "COALESCE(params, '{}'::jsonb) || jsonb_build_object('shadow_mcap', "
                "  COALESCE(params->'shadow_mcap', '{}'::jsonb) || %s::jsonb) "
                "WHERE id=%s", (json.dumps(patch), sid))
    except Exception as e:  # noqa: BLE001 — 影子层写失败不得影响对账
        print(f"  [shadow] {t.get('symbol')} 出场滑点回填失败: "
              f"{type(e).__name__}: {e}")


def _save_prot(conn, tid, prot: dict) -> None:
    """把保护单快照写回 v2_trade_log（唯一落点，避免散落的 UPDATE 写错字段）。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.v2_trade_log SET protective_orders=%s::jsonb, "
            "updated_at=NOW() WHERE id=%s",
            (json.dumps(prot), tid))


def _ensure_protective(client, conn, settings) -> int:
    """保护单自愈补挂缺失硬止损（--watch 每轮调用）。

    职责（2026-11-06 精简：浮盈保本已统一进 _hourly_trail_check）：
      仅处理 **硬止损 STOP_MARKET 缺失或挂单失败** 的裸奔仓（protective_orders 里
      stop_loss 是 error 或缺 algoId/clientAlgoId）→ 按 sl_pct 重新补挂（Close-All）。
      存量「按数量」SL（closePosition=false）一并重挂为 Close-All，一次性收敛。
      trailing_stop.mode 标注尊重原值：新单默认 hourly_lag，存量 software 保持不变。

    为什么浮盈保本挪走：它需要「撤旧→挂新」不是原子操作（同持仓侧只允许一张
    closePosition 单），且挂新失败时需 `_restore_or_alert` 紧急恢复——这条链路
    恰好与「每小时滞后上移」走同一张 STOP_MARKET，合并进 _hourly_trail_check
    后只需一个函数维护触发价，不再需要单独的恢复兜底。

    返回本轮补挂笔数。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, symbol, direction, signal_type, open_ts, open_price, "
            "       sl_pct, tr_pct, protective_orders "
            "FROM biz.v2_trade_log t "
            "WHERE close_ts IS NULL AND origin='bot' "
            "ORDER BY open_ts")
        rows = [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]
    n = 0
    for t in rows:
        try:
            amt = client.get_position_amt(t["symbol"])
            if abs(amt) <= 0:
                continue  # 已平仓（TR/SL/到期），交给 _reconcile_closed 回填
            entry = float(t["open_price"] or 0)
            if entry <= 0:
                continue
            direction = "long" if str(t["direction"]).upper() == "LONG" else "short"
            prot = t.get("protective_orders") or {}
            sl = prot.get("stop_loss") or {}
            trl = prot.get("trailing_stop") or {}
            # 保护单是否有效（模块级 _prot_ok：algo 单只有 algoId/clientAlgoId）
            sl_missing = not _prot_ok(sl)
            # 存量迁移：历史挂的 SL 若是「按数量」条件单（closePosition=false），
            # 币安仓位页不显示止损价（只出现在「当前委托→条件委托」），易被误判为裸奔
            # （WUSDT id=5 实盘复现）→ 重挂为 Close-All，一次性收敛。
            sl_not_close_all = _prot_ok(sl) and sl.get("closePosition") is False

            if not (sl_missing or sl_not_close_all):
                continue  # 止损正常，_hourly_trail_check 管上移

            # 清残留挂单（避免同侧多张 closePosition 单 -4045 冲突）
            _cancel_protective_orders(client, t["symbol"], prot)
            new_prot = prot.copy()
            # trailing_stop.mode 标注：尊重原值（hourly_lag / software）；
            # 完全缺失（历史原生 TR 已移除）时默认 hourly_lag（新逻辑）
            if not isinstance(trl, dict) or not trl.get("mode"):
                new_prot["trailing_stop"] = {"mode": "hourly_lag",
                                             "tr_pct": float(t.get("tr_pct") or 0)}
            if (t.get("sl_pct") or 0) > 0:
                # X1（B 档，2026-11-12）：未 armed 时自愈也按 8% 紧止损补挂，
                # 不能回落到 sl_pct 的 10%——否则一次补挂就把紧止损放宽了（fail-open）
                sl_use = float(t["sl_pct"])
                x1 = prot.get("x1") or {}
                if x1.get("mode") == "cond_sl" and not x1.get("armed"):
                    sl_use = float(x1.get("tight_sl") or sl_use)
                try:
                    r = client.place_sltp(t["symbol"], direction, entry,
                                          sl_use * 100, is_stop=True)
                except Exception as e:  # noqa: BLE001
                    # 补挂失败：写 error 标记（下轮本分支重试），**绝不保留
                    # "看起来有止损"的旧记录**（否则下一轮会被判为有效而永不重挂）。
                    new_prot["stop_loss"] = {
                        "error": f"recover_place_failed: {type(e).__name__}: {e}"}
                    _save_prot(conn, t["id"], new_prot)
                    print(f"  [ensure] 补挂硬止损失败 {t['symbol']} id={t['id']}: "
                          f"{type(e).__name__}: {e}")
                    continue  # 留待下轮重试
                new_prot["stop_loss"] = r
                _save_prot(conn, t["id"], new_prot)
                why = "缺失" if sl_missing else "改 Close-All"
                print(f"  [ensure] 补挂硬止损 {t['symbol']} id={t['id']} 原因={why}")
                n += 1
        except Exception as e:  # noqa: BLE001
            print(f"  [ensure] {t['symbol']} 异常: {type(e).__name__}: {e}")
    return n


def close_symbol(client, symbol: str) -> int:
    """运维：市价平掉某 symbol 的全部持仓。

    2026-11-10 修复：旧实现先撤挂单再下 closePosition 全平单，但 MARKET 单不支持
    closePosition=true（币安拒 -4136）→ 手动全平从上线起就平不掉，且挂单已先被撤掉。
    改为 quantity 平仓（side + positionSide，不传 reduceOnly，hedge 模式禁用）：
    先平仓，成功后再清理残留挂单；平仓失败则保留挂单（保护单不丢）。
    """
    amt = client.get_position_amt(symbol)
    if amt == 0:
        print(f"  {symbol} 无持仓，跳过")
        return 0
    pos_side = "LONG" if amt > 0 else "SHORT"
    close_side = "SELL" if amt > 0 else "BUY"
    try:
        r = client.place_order(symbol=symbol, side=close_side, order_type="MARKET",
                               quantity=abs(amt), position_side=pos_side)
        print(f"  平仓 {symbol} {pos_side} amt={amt} → orderId={r.get('orderId')}")
    except Exception as e:  # noqa: BLE001
        print(f"  平仓失败 {symbol}: {type(e).__name__}: {e}（挂单保留）")
        return 0
    for o in client.get_open_orders(symbol):
        try:
            client.cancel_order(symbol, o["orderId"])
            print(f"  撤残留挂单 {symbol} {o.get('type')} id={o.get('orderId')}")
        except Exception as e:  # noqa: BLE001
            print(f"  撤单失败 id={o.get('orderId')}: {type(e).__name__}: {e}")
    return 1


def _insert_trade_log(conn, sig: dict, rec: dict, settings, live: bool) -> None:
    """开仓（含 aborted 回滚）后写 v2_trade_log：全量留痕，ON CONFLICT 幂等。

    limit_pending 成交后的补录（_complete_limit_fill）与首次市价/限价入场共用本函数。
    """
    sp = sig.get("params") or {}
    eo = sp.get("event_bar_ts")
    eo_dt = None
    if eo:
        try:
            eo_dt = datetime.fromisoformat(eo)
        except (TypeError, ValueError):
            eo_dt = None
    p = rec.get("params") or {}
    aborted = rec.get("decision") == "aborted"
    # aborted（保护单失败已回滚）：不落成交价/量，close_ts=now，
    # exit_reason='aborted_protective' 标记即时了结，留痕可追溯。
    v2_open_price = None if aborted else rec.get("open_price")
    v2_open_qty = None if aborted else rec.get("open_qty")
    v2_close_ts = datetime.now(timezone.utc) if aborted else None
    v2_exit_reason = "aborted_protective" if aborted else None
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO biz.v2_trade_log ("
            " signal_id, symbol, signal_type, direction, open_ts,"
            " open_price, open_qty, notional_usdt, leverage, position_scale, order_id,"
            " origin, signal_window, scan_ts, event_bar_ts, ref_price_usd,"
            " chg_24h_pct, chg1h_pct, vr_1h, funding_rate, vol_24h_usd,"
            " margin_usdt, planned_hold_h, sl_pct, tr_pct, tp_pct,"
            " entry_client_order_id, entry_resp, protective_orders,"
            " close_ts, exit_reason, base_url, dry_run, updated_at"
            ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
            " %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,"
            " %s,%s,%s,%s,NOW()) "
            "ON CONFLICT (signal_id) DO NOTHING",
            (sig["id"], sig["symbol"], sig["signal_type"], sig["direction"],
             datetime.now(timezone.utc), v2_open_price,
             v2_open_qty, rec.get("notional"), rec.get("leverage"),
             rec.get("position_scale"),
             rec.get("order_id"), "bot", sig.get("signal_window"),
             sig.get("scan_ts"), eo_dt, sig.get("price_usd"),
             sig.get("chg_24h_pct"), sp.get("chg1h_pct"), sp.get("vr_1h"),
             sig.get("funding_rate"), sig.get("vol_24h_usd"),
             rec.get("margin"), p.get("N"), p.get("SL"), p.get("TR"),
             p.get("TP"), rec.get("client_order_id"),
             json.dumps(rec.get("entry_resp")) if rec.get("entry_resp") else None,
             json.dumps(rec.get("protective")) if rec.get("protective") else None,
             v2_close_ts, v2_exit_reason,
             settings.binance_fapi_base_url, not live),
        )


def _ensure_fill_stop(client, sig: dict, meta: dict, order: dict) -> tuple[bool, dict]:
    """限价成交后补挂硬止损（2026-11-13 -4509 修复）。

    成因：限价单挂出时尚未成交，交易所没有持仓，GTE 条件的 algo 保护单必被
    -4509 拒绝（"TIF GTE can only be used with open positions"）。因此止损只能在
    **成交之后**挂：本函数由 _process_limit_entries 在 executedQty>0 时调用。

    口径与首挂一致：
      - MID_LONG 走 X1 条件阶梯止损（未 armed → 8% 紧止损，armed → 10%）；
        其余档用 PARAMS.SL；
      - EMA 初始止损线（meta.protective.trailing_stop.init_stop_px）更紧时优先，SL 仍是风险帽；
      - closePosition=true 自动跟随仓位数量，部分成交也安全。
    已有有效止损（_prot_ok）则直接返回，不重复挂。

    返回 (是否可用, 更新后的 protective)；失败时 protective.stop_loss 落 error 标记。
    """
    prot = dict(meta.get("protective") or {})
    if _prot_ok(prot.get("stop_loss")):
        return True, prot
    p = PARAMS.get(sig["signal_type"]) or {}
    x1 = prot.get("x1") or {}
    if sig["signal_type"] == "MID_LONG":
        sl_eff = float(x1.get("loose_sl") if x1.get("armed")
                       else (x1.get("tight_sl") or X1_TIGHT_SL))
    else:
        sl_eff = float(p.get("SL") or 0)
    if sl_eff <= 0:
        return True, prot  # 该档无硬止损要求（当前策略不会出现）
    avg = float(order.get("avgPrice") or 0) or float(meta.get("px") or 0)
    if avg <= 0:
        prot["stop_loss"] = {"error": "post_fill_place_failed: 无成交均价"}
        return False, prot
    direction = "long" if str(sig["direction"]).upper() == "LONG" else "short"
    init_line = _as_float((prot.get("trailing_stop") or {}).get("init_stop_px"))
    err = ""
    for _ in range(2):  # 首挂 + 补挂一次
        try:
            trig = (max(init_line, avg * (1 - sl_eff))
                    if (init_line and direction == "long") else None)
            sl = client.place_sltp(sig["symbol"], direction, avg, sl_eff * 100,
                                   is_stop=True, stop_price=trig)
            if _prot_ok(sl):
                prot["stop_loss"] = sl
                print(f"  [limit-entry] {sig['symbol']} 成交后补挂止损 OK "
                      f"sl={sl_eff:.0%} algoId={sl.get('algoId') or sl.get('clientAlgoId')}")
                return True, prot
            err = str(sl)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        print(f"  [limit-entry] {sig['symbol']} 成交后挂止损失败: {err}")
    prot["stop_loss"] = {"error": f"post_fill_place_failed: {err}"}
    return False, prot


def _abort_limit_fill(client, conn, settings, sig: dict, meta: dict, order: dict,
                      prot: dict, p_err: str) -> None:
    """成交后止损挂不上 → 撤余量 + 市价全平 + 邮件告警 + 落 aborted（绝不裸奔）。"""
    oid = meta.get("order_id")
    # 先撤未成交余量：否则市价平仓后残单继续成交 = 又变成无保护持仓
    if oid and str(order.get("status")) != "FILLED":
        try:
            client.cancel_order(sig["symbol"], oid)
        except Exception as e:  # noqa: BLE001
            print(f"    撤限价残单（容忍）{sig['symbol']}: {type(e).__name__}: {e}")
    rb_ok, rb_msg = _close_all_market(client, sig["symbol"], f"成交后止损挂不上: {p_err}")
    if not rb_ok:
        print(f"  [ROLLBACK] ⚠️ {sig['symbol']} 市价全平失败，请立即人工处理: {rb_msg}")
    _cancel_protective_orders(client, sig["symbol"], prot)
    avg = float(order.get("avgPrice") or 0) or float(meta.get("px") or 0)
    qty = float(order.get("executedQty") or 0) or float(meta.get("open_qty") or 0)
    p = PARAMS.get(sig["signal_type"]) or {}
    entry_resp = dict(meta.get("entry_resp") or {})
    entry_resp["_fetched_order"] = order
    rec = {
        "signal_id": sig["id"], "symbol": sig["symbol"], "signal_type": sig["signal_type"],
        "direction": sig["direction"], "decision": "aborted",
        "reason": f"protective_failed_after_fill: {p_err} | rollback={rb_msg}",
        "params": p, "order_id": oid, "client_order_id": meta.get("client_order_id"),
        "open_price": avg, "open_qty": qty,
        "notional": meta.get("notional"), "leverage": meta.get("leverage"),
        "position_scale": meta.get("position_scale"), "margin": meta.get("margin"),
        "entry_resp": entry_resp, "protective": prot,
    }
    audit = {"exec_reason": rec["reason"],
             "exec_at": datetime.now(timezone.utc).isoformat(),
             "limit_fill": {"avg": avg, "qty": qty, "status": order.get("status")}}
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.scan_gainer_signal SET exec_state='aborted', executed_at=%s, "
            "params = COALESCE(params, '{}'::jsonb) || %s::jsonb WHERE id=%s",
            (datetime.now(timezone.utc), json.dumps(audit), sig["id"]))
    _insert_trade_log(conn, sig, rec, settings, live=True)
    print(f"  [ROLLBACK] {sig['symbol']} 成交后止损挂不上→市价全平: {p_err} | {rb_msg}")
    _alert_protective_failed(settings, sig, p_err, rb_msg)


def _complete_limit_fill(conn, settings, sig: dict, meta: dict, order: dict) -> None:
    """限价入场单成交 → 补录 exec_state='ordered' + v2_trade_log。

    调用前必须先经 _ensure_fill_stop 布防止损（-4509：保护单只能在成交后挂），
    本函数只补数据；meta["protective"] 已含补挂成功的 stop_loss。
    open_ts = 成交确认时刻（到期平仓 N 小时从此起算，对齐真实持仓时长）。
    """
    avg = float(order.get("avgPrice") or 0) or float(meta.get("px") or 0)
    qty = float(order.get("executedQty") or 0) or float(meta.get("open_qty") or 0)
    p = PARAMS.get(sig["signal_type"]) or {}
    entry_resp = dict(meta.get("entry_resp") or {})
    entry_resp["_fetched_order"] = order
    rec = {
        "signal_id": sig["id"], "symbol": sig["symbol"], "signal_type": sig["signal_type"],
        "direction": sig["direction"], "decision": "ordered", "reason": "limit_filled",
        "params": p, "order_id": meta.get("order_id"),
        "client_order_id": meta.get("client_order_id"),
        "open_price": avg, "open_qty": qty,
        "notional": meta.get("notional"), "leverage": meta.get("leverage"),
        "position_scale": meta.get("position_scale"),
        "margin": meta.get("margin"),
        "entry_resp": entry_resp, "protective": meta.get("protective"),
    }
    audit = {"exec_reason": "limit_filled",
             "exec_at": datetime.now(timezone.utc).isoformat(),
             "limit_fill": {"avg": avg, "qty": qty,
                            "status": order.get("status")},
             # 成交后的止损回写进 limit_entry：万一在「挂上 SL」与「写 ordered」之间
             # 重启，重启后读到的 protective 已含有效止损，_ensure_fill_stop 不会重复挂。
             "limit_entry": dict(meta, protective=meta.get("protective"), status="FILLED")}
    # 影子层：入场滑点回填（实盘成交均价 vs 信号价），与信号时刻的市值快照合并落库。
    # 只改 params.shadow_mcap，不动 exec_state 之外任何交易字段；无快照（老信号）则跳过。
    shadow = dict((sig.get("params") or {}).get("shadow_mcap") or {})
    sig_px = _as_float(sig.get("price_usd"))
    if shadow and sig_px and sig_px > 0 and avg > 0:
        slip = avg / sig_px - 1.0
        shadow.update({"entry_px": avg, "sig_px": sig_px,
                       "entry_slippage_pct": round(slip * 100, 4),
                       "entry_slippage_bp": round(slip * 10000, 1)})
        audit["shadow_mcap"] = shadow
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.scan_gainer_signal SET exec_state='ordered', executed_at=%s, "
            "params = COALESCE(params, '{}'::jsonb) || %s::jsonb WHERE id=%s",
            (datetime.now(timezone.utc), json.dumps(audit), sig["id"]),
        )
    _insert_trade_log(conn, sig, rec, settings, live=True)
    print(f"  [limit-entry] {sig['symbol']} 成交补录 avg={avg:.6g} qty={qty}")


def _alert_limit_query_failed(settings, sig: dict, reason: str, fail_n: int,
                              permanent: bool) -> None:
    """限价单查单持续失败 → 熔断告警（人工介入：可能有真实敞口）。"""
    try:
        from crypto_research.clients.notifier import EmailNotifier
        nf = EmailNotifier(settings)
        meta = (sig.get("params") or {}).get("limit_entry") or {}
        tag = "永久性错误（立即熔断）" if permanent else f"连续 {fail_n} 次失败（达上限熔断）"
        if not nf.configured:
            print(f"  [ALERT] SMTP 未配置，无法邮件告警: {sig['symbol']} {reason}")
            return
        subject = (f"🚨 限价单查单失败已熔断 {sig['symbol']} "
                   f"{sig.get('signal_type')}（{tag}）")
        rows = "".join(
            f"<tr><td style='padding:6px;border:1px solid #ddd'>{k}</td>"
            f"<td style='padding:6px;border:1px solid #ddd'>{v}</td></tr>"
            for k, v in [("币种", sig["symbol"]), ("信号类型", sig.get("signal_type")),
                         ("方向", sig.get("direction")), ("order_id", meta.get("order_id")),
                         ("限价价", meta.get("px")), ("名义", meta.get("notional")),
                         ("失败原因", reason), ("失败类型", tag),
                         ("扫描时刻", str(sig.get("scan_ts")))]
        )
        body = (
            "<div style='font-family:sans-serif;font-size:14px;color:#171717'>"
            "<h3 style='margin:0 0 8px'>🚨 限价单查单持续失败，状态机已熔断</h3>"
            "<p>该限价单的状态机已连续查单失败并熔断，<b>系统不再自动重试</b>。"
            "请人工到币安账户核对该订单是否成交、是否仍有持仓或残留挂单："
            "若已成交，数据库缺失了这笔成交与盈亏（对账失真）；"
            "若仍有挂单，请手动撤销。</p>"
            f"<table style='border-collapse:collapse'>{rows}</div>"
        )
        ok, msg = nf.send(subject=subject, body_html=body, from_name="实盘限价单熔断告警",
                          to=settings.admin_email or settings.smtp_to)
        print(f"  [ALERT] 限价单熔断告警邮件 {'OK' if ok else 'FAIL'}: {msg}")
    except Exception as e:  # noqa: BLE001
        print(f"  [ALERT] 告警邮件发送异常: {type(e).__name__}: {e}")


def _bump_limit_query_fail(conn, sig: dict, reason: str, permanent: bool) -> tuple[int, bool]:
    """累加查单失败计数，返回 (累计次数, 是否应熔断)。

    熔断条件：
      - 永久性错误 → 立即熔断
      - 临时性错误 → 连续 LIMIT_QUERY_FAIL_MAX 次
    计数落 params.limit_query_fail（不污染其他字段）。

    ⚠ 计数必须从【DB 当前值】读，不能用 sig["params"] 快照：
      sig 是本轮开始时的行快照，params 不会自动刷新 → 用快照会永远从 0+1，
      临时性错误永远达不到熔断阈值（单元测试已抓到该缺陷）。
    """
    fail_n = 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE((params->>'limit_query_fail')::int, 0) "
                "FROM biz.scan_gainer_signal WHERE id=%s", (sig["id"],))
            row = cur.fetchone()
        if row and row[0] is not None:
            fail_n = int(row[0])
    except Exception as e:  # noqa: BLE001
        print(f"  [limit-entry] 读失败计数异常（按 0 起算）: {type(e).__name__}: {str(e)[:60]}")
        fail_n = 0
    fail_n += 1
    should_break = permanent or fail_n >= LIMIT_QUERY_FAIL_MAX
    audit = {"limit_query_fail": fail_n,
             "limit_query_fail_reason": reason[:200],
             "limit_query_fail_at": datetime.now(timezone.utc).isoformat()}
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.scan_gainer_signal SET "
            "  params = COALESCE(params, '{}'::jsonb) || %s::jsonb WHERE id=%s",
            (json.dumps(audit), sig["id"]))
    return fail_n, should_break


def _abort_limit_query_loop(client, conn, settings, sig: dict, reason: str,
                            permanent: bool) -> None:
    """查单死循环熔断：标 error + 撤残单（尽力）+ 告警。

    不做自动平仓：此时交易所侧是否真有持仓未知（-1022 时查单本身就失败，
    撤单/查仓同样可能失败）→ 交人工判断，避免误平正常仓位。
    """
    fail_n, _ = _bump_limit_query_fail(conn, sig, reason, permanent)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE biz.scan_gainer_signal SET exec_state='error', executed_at=%s, "
            "params = COALESCE(params, '{}'::jsonb) || %s::jsonb WHERE id=%s",
            (datetime.now(timezone.utc),
             json.dumps({"exec_reason": "limit_query_failed_permanent" if permanent
                         else "limit_query_failed_max"}),
             sig["id"]))
    # 尽力撤残单（失败不阻塞：状态机已熔断，不会再重试）
    meta = (sig.get("params") or {}).get("limit_entry") or {}
    oid = meta.get("order_id")
    if oid:
        try:
            client.cancel_order(sig["symbol"], oid)
            print(f"  [limit-entry] {sig['symbol']} 熔断后撤残单成功 order_id={oid}")
        except Exception as e:  # noqa: BLE001
            print(f"  [limit-entry] {sig['symbol']} 熔断后撤残单失败（需人工）: "
                  f"{type(e).__name__}: {str(e)[:80]}")
    print(f"  [limit-entry] {sig['symbol']} 查单失败 {fail_n} 次 → 熔断标 error，"
          f"停止重试（{'永久性' if permanent else '达次数上限'}）: {reason[:80]}")
    _alert_limit_query_failed(settings, sig, reason, fail_n, permanent)


def _process_limit_entries(client, settings, live: bool) -> None:
    """5m 限价挂单状态机（exec_state='limit_pending'）：成交 → 补录；超时 → 撤单放弃。

    - FILLED → 先 _ensure_fill_stop 布防止损（-4509：保护单只能在成交后挂），
      成功后 _complete_limit_fill（写 ordered + trade_log）；止损挂不上 → _abort_limit_fill
      （撤余量 + 市价全平 + 告警 + aborted，绝不裸奔）。
    - PARTIALLY_FILLED 且有成交 → 立即为已成交部分布防，再继续等余量。
    - ≥ LIMIT_ENTRY_WAIT_MIN 分钟未成交 → 撤余量单 + 清保护单（_cancel_protective_orders
      会清掉该 symbol 的全部挂单）→ 标 skipped(limit_unfilled)——回测 V1s 口径：不追。
    - 撤单后复核发现已成交（撤单竞态）→ 同样先布防再补录，绝不丢真实持仓；
      复核查询失败 → 本轮跳过下轮重试（宁可晚补录也不误判）。
    - 仅 live（--apply 且 V2_TRADE_ENABLED=1）执行：本地 dry-run 不碰云端挂单状态。
    """
    if not live:
        return
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, symbol, signal_type, direction, signal_window, scan_ts, "
                "       price_usd, chg_24h_pct, funding_rate, vol_24h_usd, params "
                "FROM biz.scan_gainer_signal WHERE exec_state='limit_pending' ORDER BY id")
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, rr)) for rr in cur.fetchall()]
        for sig in rows:
            meta = (sig.get("params") or {}).get("limit_entry") or {}
            oid = meta.get("order_id")
            try:
                placed_at = datetime.fromisoformat(meta["placed_at"])
                age_min = (datetime.now(timezone.utc) - placed_at).total_seconds() / 60
            except (KeyError, TypeError, ValueError):
                age_min = -1.0
            if not oid or age_min < 0:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE biz.scan_gainer_signal SET exec_state='error', executed_at=%s, "
                        "params = COALESCE(params, '{}'::jsonb) || "
                        "{\"exec_reason\":\"limit_meta_corrupt\"}::jsonb WHERE id=%s",
                        (datetime.now(timezone.utc), sig["id"]))
                print(f"  [limit-entry] {sig['symbol']} limit_entry 元数据缺失/损坏，标 error 待人工")
                continue
            try:
                o = client.get_order(sig["symbol"], oid)
            except Exception as e:  # noqa: BLE001
                # 熔断（2026-11-18）：原本无限重试 → 永久死循环烧 API 配额 + 成交不入库。
                # 永久性错误（如非 ASCII symbol 的 -1022）立即熔断；临时性错误达次数上限才熔断。
                permanent = is_permanent_binance_error(e)
                fail_n, should_break = _bump_limit_query_fail(conn, sig, str(e), permanent)
                if should_break:
                    _abort_limit_query_loop(client, conn, settings, sig, str(e), permanent)
                    continue
                print(f"  [limit-entry] {sig['symbol']} 查单失败({fail_n}/"
                      f"{LIMIT_QUERY_FAIL_MAX})，下轮重试: {type(e).__name__}: {str(e)[:80]}")
                continue
            status = str(o.get("status") or "")
            executed = float(o.get("executedQty") or 0)
            if status == "FILLED":
                ok, prot = _ensure_fill_stop(client, sig, meta, o)
                if not ok:
                    _abort_limit_fill(client, conn, settings, sig, meta, o, prot,
                                      str((prot.get("stop_loss") or {}).get("error")
                                          or "止损未挂上"))
                    continue
                meta["protective"] = prot
                _complete_limit_fill(conn, settings, sig, meta, o)
                continue
            if executed > 0:
                # 部分成交（限价单仍在挂）：先把已成交部分布防，再继续等余量。
                # closePosition=true 的止损自动跟随仓位数量，后续成交无需重挂。
                ok, prot = _ensure_fill_stop(client, sig, meta, o)
                if not ok:
                    _abort_limit_fill(client, conn, settings, sig, meta, o, prot,
                                      str((prot.get("stop_loss") or {}).get("error")
                                          or "止损未挂上"))
                    continue
                meta["protective"] = prot
            expired = age_min >= LIMIT_ENTRY_WAIT_MIN
            dead = status in ("CANCELED", "REJECTED", "EXPIRED")
            if not expired and not dead:
                print(f"  [limit-entry] {sig['symbol']} {status} 等待回撤 "
                      f"{age_min:.0f}/{LIMIT_ENTRY_WAIT_MIN}min")
                continue
            # ── 到期/单已死：撤余量 → 复核真实成交 → 补录或放弃 ──
            # 部分成交也必须撤：残单不清会继续成交，实际仓位超出补录 qty（对账错位）
            if not dead:
                try:
                    client.cancel_order(sig["symbol"], oid)
                except Exception as e:  # noqa: BLE001
                    print(f"    撤限价单（容忍）{sig['symbol']}: {type(e).__name__}: {e}")
            try:
                o2 = client.get_order(sig["symbol"], oid)
            except Exception as e:  # noqa: BLE001
                # 熔断（2026-11-18）：同查单失败——永久性错误立即熔断，
                # 临时性错误连续达上限才熔断，避免无限重试。
                permanent = is_permanent_binance_error(e)
                fail_n, should_break = _bump_limit_query_fail(conn, sig, str(e), permanent)
                if should_break:
                    _abort_limit_query_loop(client, conn, settings, sig, str(e), permanent)
                    continue
                print(f"    撤单后复核失败({fail_n}/{LIMIT_QUERY_FAIL_MAX})，下轮重试 "
                      f"{sig['symbol']}: {type(e).__name__}: {str(e)[:80]}")
                continue
            ex2 = float(o2.get("executedQty") or 0)
            st2 = str(o2.get("status") or "")
            if ex2 > 0 or st2 == "FILLED":
                ok, prot = _ensure_fill_stop(client, sig, meta, o2)
                if not ok:
                    _abort_limit_fill(client, conn, settings, sig, meta, o2, prot,
                                      str((prot.get("stop_loss") or {}).get("error")
                                          or "止损未挂上"))
                    continue
                meta["protective"] = prot
                _complete_limit_fill(conn, settings, sig, meta, o2)
                continue
            if st2 in ("NEW", "PARTIALLY_FILLED", "PENDING_CANCEL"):
                print(f"    撤单未生效（{st2}），下轮再试 {sig['symbol']}")
                continue
            # 确认零成交 → 放弃：清掉限价残单 + 保护单，标 skipped
            _cancel_protective_orders(client, sig["symbol"], meta.get("protective"))
            audit = {"exec_reason": "limit_unfilled",
                     "exec_at": datetime.now(timezone.utc).isoformat()}
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE biz.scan_gainer_signal SET exec_state='skipped', executed_at=%s, "
                    "params = COALESCE(params, '{}'::jsonb) || %s::jsonb WHERE id=%s",
                    (datetime.now(timezone.utc), json.dumps(audit), sig["id"]))
            print(f"  [limit-entry] {sig['symbol']} {age_min:.0f}min 未回撤成交 → 撤单放弃")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真实下单（需 V2_TRADE_ENABLED=1）")
    ap.add_argument("--close-symbol", metavar="SYM",
                    help="运维：市价平掉该 symbol 全部持仓后退出（不下新单）")
    ap.add_argument("--watch", action="store_true", help="常驻：下单 + 到期平仓")
    ap.add_argument("--interval", type=int, default=600)
    ap.add_argument("--max-rows", type=int, default=20)
    args = ap.parse_args()

    settings = get_settings(require_database=True)
    live = args.apply and settings.v2_trade_enabled
    # 单一客户端实例：既服务下单，也服务 --watch 的平仓对账。
    # 必须建在 while 之外——对账与本轮「有无待执行信号」无关，若建在 for 循环内，
    # 无信号轮次（常态）会把 client 漏成未定义 → NameError 崩溃。
    client = BinanceFuturesClient(settings.binance_api_key,
                                  settings.binance_api_secret,
                                  base_url=settings.binance_fapi_base_url)

    # 运维平仓分支：只平指定 symbol 的持仓后退出，不开新单、不进常驻循环。
    if args.close_symbol:
        close_symbol(client, args.close_symbol.upper())
        return 0

    while True:
        try:
            # 5m 限价挂单状态机：先补录成交 / 超时撤单放弃，再处理新信号
            _process_limit_entries(client, settings, live)
            with get_connection(settings.database_url) as conn:
                pending = load_pending(conn, args.max_rows)
            if not pending:
                print(f"[{_fmt(datetime.now(timezone.utc))}] 无待执行信号")
            for sig in pending:
                rec = place_order(client, settings, sig, live)
                print(f"  {sig['symbol']:<12} {sig['signal_type']:<12} {sig['direction']:<6} "
                      f"→ {rec['decision']} {rec.get('reason','')} {rec.get('order','')}")
                if rec["decision"] in ("ordered", "aborted", "skipped", "error",
                                       "limit_pending"):
                    with get_connection(settings.database_url) as conn:
                        with conn.cursor() as cur:
                            # 审计：把决策原因合并进 params JSONB，方便事后追溯 skipped/error
                            # （之前只写 exec_state 不写 reason，事后无法复盘跳过/失败原因）
                            _audit_patch = {"exec_reason": rec.get("reason", ""),
                                            "exec_at": datetime.now(timezone.utc).isoformat()}
                            if rec.get("held") is not None:
                                _audit_patch["held"] = rec["held"]
                            if rec.get("momentum") is not None:
                                # 动量闸门快照（r30/spke/gate）：事后归因「为何拦/为何放」
                                _audit_patch["momentum"] = rec["momentum"]
                            if rec.get("dd_24h") is not None:
                                # 位置特征快照（距 24h 阶段高点回撤 %）：与拦截原因一起留痕
                                _audit_patch["dd_24h"] = rec["dd_24h"]
                            if rec.get("risk_cap") is not None:
                                # 单笔风险预算快照（权益/止损/原名义/收缩后名义）：复盘容量约束
                                _audit_patch["risk_cap"] = rec["risk_cap"]
                            if rec.get("pre_pool") is not None:
                                # 前置渐进形态快照（hits/last_hit_h/gate）：事后归因「为何拦/为何放」
                                _audit_patch["pre_pool"] = rec["pre_pool"]
                            if rec.get("a_chase") is not None:
                                # A 档追高/流动性/拥挤快照（hits/chg1h/vol24/funding）：
                                # 全量留痕，便于复盘拦截与放行的真实表现
                                _audit_patch["a_chase"] = rec["a_chase"]
                            if rec.get("b_struct") is not None:
                                # B 档 90d 结构位快照（break_90d/high_90d/d90/bars）：
                                # 全量留痕，便于复盘与同步监控 120d 口径的实盘表现
                                _audit_patch["b_struct"] = rec["b_struct"]
                            if rec.get("shadow_mcap") is not None:
                                # 影子市值快照（成交额档/市值/排名/换手率）：零干预观测层，
                                # 成交/平仓路径再回填 entry_slippage / exit_slippage
                                _audit_patch["shadow_mcap"] = rec["shadow_mcap"]
                            if rec.get("limit") is not None:
                                # 5m 限价挂单元数据（order_id/挂单价/挂单时刻）：
                                # 成交/超时的状态机（_process_limit_entries）靠它续跑，重启不丢
                                _audit_patch["limit_entry"] = rec["limit"]
                            cur.execute(
                                "UPDATE biz.scan_gainer_signal SET exec_state=%s, executed_at=%s, "
                                "params = COALESCE(params, '{}'::jsonb) || %s::jsonb "
                                "WHERE id=%s",
                                (rec["decision"], datetime.now(timezone.utc),
                                 json.dumps(_audit_patch), sig["id"]),
                            )
                        # 实盘开仓 → 写 v2_trade_log（全量留痕，供追溯复验 + 完善策略）
                        # 只记机器人单（origin='bot'）；手动单不经过本脚本、不入本表。
                        # aborted = 保护单失败已回滚，同样留痕（exit_reason='aborted_protective'）。
                        # limit_pending 不在此写库——挂单阶段还没成交，成交后由
                        # _complete_limit_fill 补录（open_ts=真实成交确认时刻）。
                        if rec["decision"] in ("ordered", "aborted"):
                            _insert_trade_log(conn, sig, rec, settings, live)
            if args.watch:
                # 保护单自愈（补挂缺失/失败硬止损；部署后即给存量裸奔仓补挂）
                with get_connection(settings.database_url) as conn:
                    _ensure_protective(client, conn, settings)
                # 主出场逻辑：1h EMA7 线破市价出场 + 浮盈保本上移（2026-11-09 拍板）
                with get_connection(settings.database_url) as conn:
                    _hourly_trail_check(client, conn, settings)
                # 软件跟踪止盈（仅处理存量 mode='software' 的裸奔仓，已被 hourly_lag 过滤）
                with get_connection(settings.database_url) as conn:
                    _trail_check(client, conn)
                # 到期平仓（对齐回测：持有 N 小时未触发保护单 → 市价了结）
                with get_connection(settings.database_url) as conn:
                    close_expired(client, conn)
                # 对账已平仓持仓（TRAIL/SL/TP/到期 触发后补录盈亏）
                with get_connection(settings.database_url) as conn:
                    _reconcile_closed(client, settings, conn)
            if not args.watch:
                break
        except Exception as e:  # noqa: BLE001
            # 常驻进程：单轮内的 DB 抖动 / 币安 5xx / 网络闪断不得整进程退出，
            # 打印后交给下一轮重试（supervisord 的 autorestart 只兜进程级死亡）。
            print(f"[{_fmt(datetime.now(timezone.utc))}] 本轮异常（跳过，下轮重试）: "
                  f"{type(e).__name__}: {e}")
            if not args.watch:
                break
        time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
