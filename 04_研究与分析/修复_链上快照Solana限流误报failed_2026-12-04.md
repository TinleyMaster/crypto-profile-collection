# 修复：chain_holder_snapshot_solana 上游限流误报 failed

**日期**：2026-12-04　**任务**：`chain_holder_snapshot_solana`（task_id `77499ac9621f`）
**结论先行**：Helius 5 把 key 配额耗尽是**外部依赖事实**，代码造不出数据；真正的 bug 是
「限流被当单币硬故障 → 逐币白烧 429 → 20 次熔断 → 任务 `failed` 误报告警 + 剩余 280 币统计消失」。
本次修的是**失败分类、止损、统计与告警语义**，不触碰配额本身。

---

## 一、根因链条（物证级）

| 层 | 旧行为 | 后果 |
|---|---|---|
| `solana_client.py` | 每币独立子进程 → 每币新建 `SolanaClient` → `_key_cooldown_until` **进程退出即丢**，跨币零共享 | 所谓「10 分钟冷却」形同虚设，每币从 key[0] 起把 5 把全撞一遍 |
| `solana_client.py` | 全 key 冷却时 `_rotate_key()` 仍回退最早到期 key 继续发请求 | 每币 3 次 RPC × 5 次 429 = **15 次无效请求**；20 币 ≈ 300 次 429 白烧，反向加速配额耗尽 |
| `phase_chain_holder_scrape.py` | `rate_limited` 与 `invalid_mint` 同构：一律 `exit=1` | 暂时性外部故障被误标为单币永久失败 |
| `phase_chain_holder_batch.py` | 只认 `exit=1`，`fail++` + `consec_fail++`，20 次熔断 | 全失败 → `status=failed` → `exit 1` → TaskManager 标 failed + 管理员告警（**误报**） |
| `phase_chain_holder_batch.py` | 熔断 `break` 后剩余资产不计任何统计 | JSON `skipped=0`，实际 280 币未处理，监控数据失真 |

**不是 bug 的部分**：`HTTP 429：max usage reached` 是 Helius 免费档额度真实耗尽。
代码侧不能凭空生成持仓数据；该部分只能靠升级套餐 / 增加 key / 降采集量 / 等配额重置解决。

---

## 二、改动清单

| 文件 | 改动 | 效果 |
|---|---|---|
| `scripts/src/crypto_research/clients/solana_client.py` | ① `HELIUS_API_KEY` 逗号列表去重（`dict.fromkeys`）；② `_json_rpc` 开头检测「全 key 冷却」→ 直接快速失败，不再发请求，错误文案标明最早恢复秒数 | 防「同一把 key 伪装成 5 把」；每币 429 请求数 15 → 5 |
| `scripts/bin/phase_chain_holder_scrape.py` | 新增 `EXIT_UPSTREAM_RATE_LIMITED = 75`（sysexits EX_TEMPFAIL）；solana 失败类别记入模块级 `_LAST_SOLANA_FAILURE_KIND`；`main()` 遇 `rate_limited` 返回 75 而非 1 | 子进程向 batch 明确传递「上游限流」语义 |
| `scripts/bin/phase_chain_holder_batch.py` | ① `run_single` 返回三元组带 `kind`；② 顺序/并发两模式识别 75 → **整链短路**，剩余计 `skipped`；③ 新增纯函数 `_decide_status`：全限流且 0 成功 → `status=skipped`、`exit 0`；④ JSON 输出加 `halt_reasons` | 不再白烧 429；不再误报 failed；统计真实 |
| `tests/test_chain_holder_rate_limit_20261204.py` | 新增 19 项离线注入断言（不连 DB、不发网络请求） | 回归防护 |

**告警分层（关键）**：任务状态层不再为上游限流报错；**数据断更由
`check_onchain_snapshot_freshness.py` 按表事实告警**——该脚本 `MONITORED_CHAINS` 明确包含
`solana`，所以「快照真的没进来」仍会被捕获，不会静默。

---

## 三、验收（本地离线三段式）

1. **源码核验**：三处改动逐行对上，`batch` 与 `scrape` 的退出码常量均为 75。
2. **编译**：`python311 -m py_compile` 四文件全通过。
3. **注入测试**：`python311 tests/test_chain_holder_rate_limit_20261204.py` → **19/19 断言通过**：
   - key 去重 `["k1","k1","k2","k1"] → ["k1","k2"]`；
   - 全冷却时 `session.post` 被替换为抛错桩仍不被调用，`last_error.kind=rate_limited`；
   - 顺序模式第 3 币限流即短路：`(success=2, fail=1, skipped=17, halt=rate_limited)`，调用序列 `[1,2,3]`；
   - 并发模式限流后停止提交：`submitted=3/20, skipped=17`；
   - 状态判定 5 例：`(0,20,20,280,['solana']) → skipped`、纯失败 → `failed`、部分成功 → `partial`、全成功/空跑 → `success`。

**未做**：未连 prod DB、未重放 12-04 那次真实任务日志（按审计纪律只读本地代码 + 离线注入）。
部署后需看门狗下一轮输出确认：solana 行仍被监控、任务状态不再 failed。

---

## 四、Scope 边界（本次不动）

- 不改调度参数：`scheduler.py` 的 `--limit 300` / `15:00` cron 原样保留。
- 不改 `phase_chain_holder_scrape.py` 的「Solana 仅走 Helius、不回退 Playwright」策略（09-27 已定调）。
- 不改 Helius key 配置本身，不碰 `.env` / Zeabur 变量。
- 不动其他链（bsc/eth/base/arb）的采集逻辑；它们不会返回 75，行为不变。

---

## 五、待拍板（外部依赖，代码不替你决定）

今日 15:00 那轮已经烧完 20 币即熔断；代码修好后**明天仍会限流**，只是不再误报 failed。
要真正恢复 solana 快照覆盖，四选一或组合：

1. **升级 Helius 套餐 / 增加 key 数量**（最根治，需付费决策）；
2. **下调 `--limit 300`**（改为 100~150，降低单轮配额消耗，长尾跨日轮转覆盖）；
3. **错峰调度**（把 15:00 挪到配额重置后的时段）；
4. **继续等配额重置**，接受当日快照缺口由新鲜度看门狗告警。
