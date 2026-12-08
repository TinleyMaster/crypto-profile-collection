# COPYTRADE-AUTO-001 自动跟单程序（实现版）

> 工单来源：`C:/Users/SuperTing/Downloads/自动跟单程序设计方案.md`
> 状态：**代码已实现 + 离线回放通过；实盘未启用（paper 默认）**
> 铁律：默认 paper；live 需显式 `CT_MODE=live` + 自填凭证；程序不输出密钥、不连 prod DB。

---

## 一、三个硬伤的修复（相对原方案）

| # | 原方案缺陷 | 本实现如何修 |
|---|---|---|
| ① | 数据源单点（bapi 私有接口可变、15s 轮询易被 ban） | 三源互备（order/position/detail）封装在 `source.py` 单一替换点；退避 2/4/6/8/16s；识别 302→首页 / 202 / 418 边缘风控；`allow_redirects=False` 不盲跟 |
| ② | watchdog「18h 无新单」判据失效（他本来就 20h 不交易） | **双时钟**：数据源健康看 `last_success_fetch_at`（成功取到响应即刷新，与有无新单无关）；交易员活跃看 `last_trade_at`（仅提示，不判故障）。`--health` 退出码只在数据源故障时非 0 |
| ③ | H2 用 `totalPnl==0` 猜开平（部分平仓误判） | **三级判据**：P1 `reduceOnly/closePosition` 显式字段 → P2 双向 `positionSide` 标准语义 → P3 单向净持仓方向推断；`totalPnl` 仅作旁证、冲突降级；翻转挂起 HOLD 不执行 |

额外修复（回放中暴露）：
- 减仓必须按 B2 同比例映射，不能照搬交易员原始 qty（否则巨量平仓单）
- 减仓 clamp 到**我方实际持仓**（从 exec_order 累计），不是交易员镜像仓位
- 我方持仓方向从 `action` 后缀取，不是成交方向（SELL≠做空）

---

## 二、目录结构

```
copytrade/
├── config.py           配置 + 风控闸门（D1=A1主+A2对账 / D2=B2 / D3=C3）
├── source.py           L1 数据源（BinanceCopySource + ReplaySource）
├── state_machine.py    L2 三级判据状态机（纯函数可单测）
├── decision.py         L3 资金映射 + 闸门
├── executor.py         L4 paper/live 执行器（live 预留不启用）
├── store.py            本地 SQLite（先存后算可重放）
├── daemon.py           主循环（--once/--loop/--replay/--health）
├── sql/schema.sql      Postgres 版 schema（自建库才用，绝不连 prod）
├── fixtures/           离线样本（本地浏览器抓包后放这里验证 H1/H2）
├── tests/              23 个单测
└── .env.example        全占位符配置模板
```

---

## 三、运行

```bash
cd 05_代码与脚本/copytrade

# 0. 安装依赖（paper 模式只需 requests；pytest 仅测试用）
python -m pip install requests pytest

# 1. 离线回放（无需网络，验证状态机全流程）
python daemon.py --replay

# 2. 单测（70 项，含双账户隔离 + MIN_NOTIONAL + 邮件通知 + L2→L6 链路）
python -m pytest tests/ -q

# 3. 健康状态（独立 cron/health program 消费；退出码三态）
python daemon.py --health
#    退出码：0=健康或交易员静默 / 1=数据源故障 / 2=数据缺口(catchup 未接上基线)
#    ⚠ 必须独立 cron + 独立告警路由，不要接项目 scheduler——
#       scheduler 会把非 0 判"任务失败"误报管理员邮件（AGENTS.md deaf31f）。
#    copytrade_health 是 autostart=false 的独立 program，需自行注册 cron 才会执行。

# 4. 跑一轮真实取数（仍 paper，不下单）
#    首次运行自动进入【冷启动】：全量回填历史成交建立基线，本轮不下单；
#    之后每轮只拉最新一页 + dedup 增量跟单。
python daemon.py --once

# 5. 常驻（supervisor 配置见 deploy/）
python daemon.py --loop

# 6. 运行时熔断（无需重启，下一轮生效）
python daemon.py --kill       # 拒绝所有新单
python daemon.py --unkill     # 解除
```

配置：复制 `.env.example` 为 `.env`，按注释填。**默认全空即可安全跑 paper + replay。**
代理提示：程序已禁用环境代理继承（死代理会致 502）；`CT_PROXY_CANDIDATES` 可配多个候选自动轮换。

### 操作邮件通知（默认关闭）

两种模式：

| 模式 | 配置 | 触发 | 频次 |
|---|---|---|---|
| 旧模式（默认） | `CT_EMAIL_NOTIFY_ALL=false` | 只 OPEN_ 新信号 | 逐笔即时，一封/笔 |
| **全动作模式（推荐）** | `CT_EMAIL_NOTIFY_ALL=true` | OPEN/ADD/REDUCE/CLOSE/HOLD 全部 | **同品种 + 5 分钟窗口聚合成一封**，逐笔列明细 |

全动作模式解决「交易员加仓/平仓也想知道，但逐笔发会刷屏」的矛盾：
实测 PEPE 平仓潮 225 笔/小时，逐笔发 = 每 16 秒一封，会打爆邮箱并触发 QQ SMTP 限流。
汇总后同一品种 5 分钟内无论几笔都只有一封；不同品种各发一封。进程退出前强制 flush
未关闭窗口，避免最后几笔通知丢失。

```ini
CT_EMAIL_NOTIFY_OPEN=true           # 总开关，默认 false；先开它
CT_EMAIL_NOTIFY_ALL=true            # 全动作汇总，推荐
CT_EMAIL_DIGEST_WINDOW_SEC=300      # 窗口秒数，最小 30
CT_EMAIL_NOTIFY_TO=you@example.com  # 可选；留空回退 ADMIN_EMAIL → SMTP_TO
```

SMTP 凭证复用系统环境变量（`SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` /
`SMTP_TO` / `ADMIN_EMAIL`），与解锁提醒/运维告警同一通道，本目录不另存凭证。
幂等：旧模式 `open:<dedup_key>`；全动作模式 `digest:<symbol>:<窗口起点Unix秒>`，
均写 `notify_log` 唯一键，进程重启/重复轮次不重发。
失败隔离：邮件异常只记日志，**绝不打断下单主链**；通知发生在交易全部完成之后。

### 多账户跟单（CT_ACCOUNT_N_*）

在 `.env` 里按序号填子账户，序号从 1 连续递增（遇空 key 停止）：

```ini
CT_ACCOUNT_1_NAME=sub1
CT_ACCOUNT_1_API_KEY=...
CT_ACCOUNT_1_API_SECRET=...
CT_ACCOUNT_1_CAPITAL=1000
CT_ACCOUNT_2_NAME=sub2
CT_ACCOUNT_2_API_KEY=...
CT_ACCOUNT_2_API_SECRET=...
CT_ACCOUNT_2_CAPITAL=1000
```

- **完全隔离**：每账户独立资金映射（B2 用各自 `CAPITAL`）、独立敞口/持仓、独立 `client_order_id`（含账户名）、独立 `follow_signal`（dedup_key 带账户前缀）。A 账户的仓位绝不会被 B 账户占用。
- **复用系统开仓客户端**：live 模式用 `scripts/src/crypto_research/clients/binance_futures.py::BinanceFuturesClient`（HMAC 签名+时间校准+LOT_SIZE 精度+双开检测），不另造轮子。
- **【2026-12-08 用户拍板，推翻原「不挂止损」设计】杠杆放大 + 价格止损**：
  - `CT_FOLLOW_LEVERAGE=10`（默认值，用户同日从 1/3 调整到 10）：名义 = 资金 × B2权重 × 倍数，保证金占用不变、但名义/盈亏放大 10 倍。实测 100U 档 1x 拒单113/可执行159，3x 拒单62/可执行210；10x 进一步降拒单。上限受 `CT_MAX_LEVERAGE=10` 硬约束（**两个必须一起调**，只调跟随杠杆会被 clamp 回旧上限）。
  - `CT_STOP_LOSS_PCT=0.05`（默认值，用户同日从 0.08 调整到 5%，0=关闭）：每轮扫我方持仓，浮亏达阈值自动生成 `CLOSE_*` reduceOnly 平仓单（不再等交易员平仓）。幂等按持仓去重，加仓后可重新触发。
  - 🔴 **止损口径警告**：`CT_STOP_LOSS_PCT` 是**标的价格变动百分比**，不是保证金亏损百分比。10x 下标的反向 5% ≈ 保证金亏 50%。若目标是「保证金亏 5% 就止损」，应设 `CT_STOP_LOSS_PCT=0.005`。当前 0.05 按用户字面要求设置，实盘前请确认口径。
  - **安全联动**：放大名义后若 `set_leverage` 失败会 fail-closed 拒单（防止 1x 保证金下 10x 名义爆仓）；币安 -4028「已是该杠杆」视为成功。
  - 代价：止损平仓后我方已空仓，交易员随后再减仓会被「无持仓可平」跳过——属预期，非故障。
- **凭证安全**：`.env` 已被根 `.gitignore` 覆盖，绝不入库、程序不输出密钥；日志/DB 只显示账户名。
- **启用实盘**：先 paper 验证无误后，把 `CT_MODE=paper` 改为 `CT_MODE=live`。启用前须自行确认 ①凭证权限（只开合约、不开提现）②策略期望收益 ③资金规模。AI 不代开实盘、不测连接。

---

## 四、真实协议与 H1/H2 闭环（2026-11-26 纠错）

> ⚠️ 11-25 版本曾误判「bapi 整体 302、抓不到样本」——域名用错了。已纠正，详见
> `04_架构与代码方案/纠错_自动跟单程序_bapi协议与真实数据复验_2026-11-26.md`。

**正确协议**：域名 `www.binance.com`，参数 `portfolioId`（不是 uid）：

| 接口 | 方法 | 参数 |
|---|---|---|
| detail | GET | `?portfolioId=5075281354358777856` |
| order-history | POST JSON | `{"portfolioId":"...","pageSize":100[,"indexValue":<游标>]}` |
| position-history | POST JSON | 同上 |

真实样本已存档 `fixtures/real_20261126.json`（274 成交 / 100 仓位 / detail）。回放：
```bash
mkdir -p /tmp/ct_real && cp fixtures/real_20261126.json /tmp/ct_real/
CT_REPLAY_MODE=true CT_REPLAY_DIR=/tmp/ct_real python daemon.py --replay
```

- **H1 已闭环**：真实 position 100 条全 `All Closed`，**不含未平仓** → A2 只能做历史复盘，不能实时对账。
- **H2 已闭环（侧证）**：position 按 `(symbol,side)` 净方向与 274 条 order 回放镜像对比，**30/30 = 100% 同向**。严格逐 positionId 配对列为观察项。
- **真实字段坑**：价格是 `avgPrice`（不是 price）、AUM 是 `aumAmount`、`reduceOnly/closePosition` 真实数据里 0 条 → P2 双向判据是主力。

---

## 五、上线部署清单（2026-12-01，代码已到盘但服务未接）

决策方案见 `04_架构与代码方案/方案_跟单上线决策_COPYTRADE-DEPLOY-001_2026-12-01.md`。
三前提缺一不可（串联，任一断开则开仓邮件不发）：

1. **代码进容器**：`docker-compose.yml` 的 app 服务 `volumes` 加 `./05_代码与脚本/copytrade:/app/copytrade`（rw）。
   Dockerfile 不 COPY copytrade，只能靠挂载；`.env` 随挂载进容器但已被 `.gitignore` 忽略，不入仓。
2. **注册 supervisor**：主 `supervisord.conf` 末尾加 `[include] files=/app/copytrade/deploy/supervisor_copytrade.conf`。
   模板已填实路径（`/app/copytrade`），日志落 `/app/logs/copytrade*.log`（目录挂载，避开单文件轮转卡死）。
3. **服务器凭证**：手工把 `.env` 搬到 `/opt/crypto-research/05_代码与脚本/copytrade/.env`（含明文 key，不走 git）；
   默认 `CT_MODE=paper` + `CT_EMAIL_NOTIFY_OPEN=false`，需显式打开才会下单/发信；
   全动作汇总另需 `CT_EMAIL_NOTIFY_ALL=true`（`.env.example` 已给推荐值）。

**不需要建表**：本地 SQLite 启动即自动建 8 表（含 `notify_log`）；`sql/schema.sql` 是 Postgres 模板、绝不连 prod。
**重叠提醒**：目标交易员即"熬鹰资本"，`kol_entry_watch.py`（手工版开仓提醒）与本系统功能重叠，长期不该并存。

### 历史缺口修复（2026-12-01）

线上曾出现「API 报 696 条、本地只回填 264/582」的缺口。旧分页逻辑把 `total` 当硬终止、
`indexValue` 单次不推进就 break；已改为**连续 2 页停滞才停**，`total` 降级为参考量，
并把分页诊断落 `meta` 表。修复流程：

1. 服务端先把 `CT_BOOTSTRAP_MAX_PAGES` 调大（如 60），设 `CT_FORCE_BOOTSTRAP=1`，重启进程；
2. 观察日志 `[bootstrap] 回填 N 条`，并查诊断：
   `SELECT key,value FROM meta WHERE key LIKE 'bootstrap%'；`
   `bootstrap_reached_cap=true` 说明仍触及页数上限，需继续调大；
3. 确认 `bootstrap_unique` 接近 API `total` 后，把 `CT_FORCE_BOOTSTRAP` 改回 `0` 并重启。

### 停机漏采修复：启动增量 catchup（2026-12-02）

热运行每轮只拉最新 100 条（`max_pages=1`），**停机超过 ~27 分钟**（PEPE 高峰 225 笔/小时）
后重启，最新页接不上停机前最后成交 → 永久缺口。进程启动后首轮自动执行一次 catchup：

- 用 `indexValue` 往历史翻，碰到本页最早成交 `<=` 本地 `MAX(order_time)` 即停（无缺口时第一页就停）；
- **只补历史落库 + 整体重建镜像，绝不补单**——停机期间的开仓按已过价格补单风险极大；
- 补进来的单按 `orderTime` 升序落库、走 `_rebuild_state()` 统一重建，绝不逐条 `sm.process`
  （到手顺序新→旧，倒序会把平仓误判成开仓）；
- 只跑一次，不因轮询重复翻页；`CT_CATCHUP_ENABLED=0` 可关闭，`CT_CATCHUP_MAX_PAGES` 控上限。

验收查诊断：`SELECT key,value FROM meta WHERE key LIKE 'catchup%';`
`catchup_gap_detected=True` 表示触及页数上限仍未接上基线 → 缺口可能仍在，需人工介入
（`--health` 的 `gap_detected` 字段同值，**不影响** `source_healthy`；退出码=2，
需 cron 调 `--health` 并**独立告警路由**——不要接项目 scheduler，方式见本节开头）。
⚠️ `autostart=false` 的 `copytrade_health` 若未注册 cron，`--health` 从不执行，
gap 只会在 meta/日志留痕、不会主动通知任何人（2026-12-02 部署后实测确认）。
注意：catchup 修的是"停机期间订单流缺口"，不提供实时净持仓（position-history 全是 All Closed，
该限制仍在）。

### 拒单口径拆分

`follow_signal.status` 现为四值：`approved` / `rejected`（真风控拒单）/ `skipped_micro`
（MIN_NOTIONAL 结构性微单，任何现实资金都救不了）/ `hold`。
查询：`SELECT status, COUNT(*) FROM follow_signal GROUP BY status；`
或代码里 `store.signal_status_counts()`。

## 六、仍未做（Scope 边界）

- ❌ 未接 live 实盘（`LiveExecutor` 预留，需你显式授权 + 自填凭证 + testnet 验证）
- ❌ 未做 Flask 状态面板（原方案 L5 的 UI 部分，当前用 `--health` JSON + DB 查询替代）
- ❌ 未接 Postgres（`schema.sql` 已备，但默认 SQLite，不连 prod）
- ❌ 未解决官方席位满员（外部不可控）
- ❌ **未验证跟单策略期望收益**（这是投资判断，不是工程问题；方案里也缺收益率/夏普/回撤数据）

---

## 七、验收快照

- `python -m pytest tests/ -q` → **83 passed**（含分页完整性 5 项、拒单分类 3 项）
- `python -m compileall` → exit 0
- 模拟样本回放 → 4 成交 → 4 信号 → 3 执行（1 拒单），镜像净持仓归零、已实现盈亏 250 USDT
- **真实样本回放（274 条）** → 261 approved / 8 rejected（风控闸门）/ 5 HOLD（翻转保护）→ 232 笔执行；AUM 8,083,290.86；H1/H2 闭环见第四节
