# 复核报告 COPYTRADE-REVIEW-004（2026-12-02）

> 基线：`0dbbf2a`（本地已 fast-forward 对齐，origin/main 同为 0dbbf2a，left-right=0 0）
> 性质：**本地改码 + 全量测试**，未连 prod、未部署、未下真单、未碰明文凭证。
> 触发：女王「token 已解决，剩下的按你判断处理」→ 按 REVIEW-003 建议执行 A+C + P2。

## 一、结论先行

| 项 | 状态 | 说明 |
|---|---|---|
| P1 停机漏采 A+C | ✅ 已落码 | 启动一次性 catchup + health gap 告警兜底 |
| P2 `_dedup_key` 显式来源分支 | ✅ 已落码 | order 行即使带 positionId 也不撞 `pos:` 键 |
| 全量测试 | ✅ **92 passed**（基线 83） | 新增 9 条回归，覆盖 catchup 三场景 + dedup 三分支 |
| py_compile | ✅ 8 文件全过 | config/source/store/daemon/decision/executor/notifier/state_machine |
| 本地 HEAD | ⚠️ 待提交推送 | 改码 6 文件 + 新增测试 1 文件，提交后需服务端 pull |

**定级纠偏沿用 REVIEW-003**：停机漏采是「中高、事件驱动、不恶化」，不是 P0 救火；
但它是当前唯一能靠纯代码闭环的缺口，故本刀处理。剩两项（无实时净持仓源、`:26` 挂载
触发源）**不在本刀 scope**——前者要改协议层取证，后者线索已断且已不恶化。

## 二、改动逐项（6 改 + 1 新）

| 文件 | 改动 | 防回归要点 |
|---|---|---|
| `config.py` | +`catchup_enabled`(默认 True)、`catchup_max_pages`(默认 20) | 默认开，不改现有部署行为 |
| `source.py` | `_fetch_with_retry` 加 `catchup_until`；新增 `fetch_catchup()`；`_dedup_key` 加 `source` 参数；`check_health` 暴露 `gap_detected` | **不改 `fetch_all` 签名**（测试桩遍地）；order 键格式**零改动** |
| `store.py` | +`latest_order_time()` 取 `MAX(order_time)` | 只读查询，不动 schema |
| `daemon.py` | +`_startup_catchup()`，首轮 `run_round` 触发一次 | 补采只落库+重建，不生成信号不下单 |
| `.env.example` | 补两个开关 + 诊断字段说明 | — |
| `README.md` | 补「停机漏采修复」章节 | — |
| `tests/test_catchup_and_dedup_source.py` | 新增 9 测试 | — |

## 三、A：catchup 机制与三个坑

**终止判据**：`本页最早 orderTime <= 本地 MAX(order_time)` → 接上基线即停。
- 无缺口：第一页就停（多花 1 个 API call，可接受）；
- 有缺口：往历史翻到停机前最后成交，最多 `CT_CATCHUP_MAX_PAGES=20` 页；
- 只跑一次（`_catchup_done` 标志），不因 15s 轮询反复翻页刷 API。

**坑 1（倒序误判）**：补进来的单时间戳更早，到手顺序是「新→旧」。若逐条 `sm.process`
会把平仓当开仓。实现改为**全部落库后按 `orderTime` 排序 → `_rebuild_state()` 整体重建**，
补采路径完全不产生 `follow_signal`（测试 `test_daemon_catchup_persists_rows_and_meta_without_signal`
锁死 signal 表为空）。

**坑 2（补单风险）**：停机期间的开仓按已过价格补单风险极大。策略是**只让镜像反映交易员
当前仓位，不追单**——之后交易员平这个仓时，我方无持仓会自然拒单，不会乱开反向仓。
这是刻意的安全取舍，非遗漏。

**坑 3（缺口兜底）**：若翻满 20 页仍未接上基线，`catchup_hit_baseline=False` →
meta `catchup_gap_detected=True` → `--health` 的 `gap_detected=True`。watchdog 可据此
提示人工介入，但**不影响 `source_healthy`**（缺口 ≠ 数据源故障，沿用双时钟分离原则）。
⚠️ 实现中发现并修正一处大小写 bug：daemon 原用 `json.dumps` 存小写 `true`，而 health
读大写 `True` 永远匹配不上 → 统一为 `str(bool)` 存 `True`/`False`。

## 四、P2：`_dedup_key` 来源分支

- `source="order"`：格式 `orderTime|symbol|side|positionSide|executedQty`，**与历史库
  1013 条完全一致，不加前缀**（加前缀会导致全库重复入库）。
- `source="position"`：`pos:{positionId}`；缺 id 时用 `pos!:` + 业务字段兜底，
  绝不退化成 order 空键再次塌缩。
- 单参调用（测试桩）：保留旧鸭子判断，兼容不破。
- 三个生产调用点（`source.py` 分页循环、`daemon.py` bootstrap/增量）全部改为显式传来源。

## 五、验收清单（三段式）

| 通道 | 项 | 状态 |
|---|---|---|
| 源码 | 6 改 + 1 新文件 diff 逐行核对 | ✅ 本地完成 |
| 测试 | 92 passed / py_compile 8 文件 | ✅ 本地完成 |
| 注入 | catchup 桩：接上即停 1 页 / 翻 3 页 / 触上限置 gap / 只跑一次 / 不产生 signal；dedup 桩：order 带 pid 不撞键 / 键格式不变 / position 兜底 | ✅ 本地完成 |
| 线上 runtime | 服务端 pull → 重启 → 查 meta + health | ❌ **待服务端执行**（见 SERVER-003 提示词） |

## 六、边界与未解决

- ❌ 未连 prod、未部署、未下真单、未碰凭证；线上 `catchup_meta` 需服务端自查。
- ❌ 无实时净持仓源：position-history 全 `All Closed`，detail 无持仓字段——仍卡 live，需协议层另找数据源。
- ❌ `:26` 挂载丢失触发源：18:26 未复现，3h 周期非稳定节拍，已不恶化，建议不追。
- ❌ 生产库 4 条 2023  fixture 假数据：破坏性删除需女王单独授权（删前 `.backup`），本刀未动。
- ⚠️ 本刀代码**提交推送后**仍需服务端 `git pull` + `supervisorctl restart copytrade` 才生效；
  push ≠ deploy，两端独立验证。
