# 提示词：服务端操作 COPYTRADE-SERVER-007（2026-12-07）

> 直接转发给部署方执行。**本次不改 live 开关、不改资金、不填凭证**——仍是 paper 模式、100U 测试档。
> 背景：用户先用 100U 跑通验证，确认无 bug 再决定是否调 1000U / 切 live。

---

## 一、本次改了什么（3 个文件）

| 文件 | 改动 | 性质 |
|---|---|---|
| `05_代码与脚本/copytrade/decision.py` | 杠杆从误导性的 `float(sig.direction and 1 or 1)`（恒 1 却写"降级至 1x"）改为显式 `lev = 1.0` + reason 写明"杠杆固定1x（交易员杠杆未接入，CT_MAX_LEVERAGE 暂不生效）" | 消除配置误导，**行为不变（仍 1x）** |
| `05_代码与脚本/copytrade/config.py` | `max_leverage` 注释标注"当前不生效，调它不改变下单行为" | 文档，无行为变化 |
| `05_代码与脚本/copytrade/daemon.py` | ① 资金 <1000U 时启动时打一条低资金告警并写 `meta.low_capital_warning`；② `run_round` 的 stats 新增 `skipped_micro` / `no_position` 计数 | 可观测性增强，**不改交易逻辑** |
| `05_代码与脚本/copytrade/tests/test_capital_and_leverage_guard.py` | 新增 6 条回归测试 | 测试 |

**为什么改**：100U 测试档下，274 笔真实回放实测 115 笔被 MIN_NOTIONAL 拒、53 笔减仓因"无持仓可平"跳过——这些都是**预期行为**，但系统此前沉默，容易被误判成"又有 bug"。本次让它在 `--once` 输出和 meta 表里显式可见。

---

## 二、执行步骤

### 1. 拉取最新代码
```bash
cd /opt/crypto-research
git fetch origin main
git pull --ff-only origin main
git log -1 --oneline    # 确认 HEAD 已到本次提交（见文末 commit hash）
```

⚠️ 若 `git pull` 报本地有未提交改动：**先 `git status` 看清楚，不要 `git checkout .` 或 `reset --hard` 覆盖别人的工作**。

### 2. 核验代码确实进了容器
bind mount 模式下代码在宿主机即生效，但**必须重启进程**才加载：

```bash
# 确认文件在容器内可见
docker exec <container> ls /app/copytrade/daemon.py

# 确认改动已落到磁盘（grep 关键标记）
grep -n "杠杆固定1x" /opt/crypto-research/05_代码与脚本/copytrade/decision.py
grep -n "LOW_CAPITAL_WARN_UNDER" /opt/crypto-research/05_代码与脚本/copytrade/daemon.py
```

### 3. 重启 copytrade（仅此一个进程）
```bash
docker exec <container> supervisorctl reread
docker exec <container> supervisorctl update
docker exec <container> supervisorctl restart copytrade
docker exec <container> supervisorctl status copytrade    # 期望 RUNNING
```

⚠️ **不要重启整个容器**——会影响其它 8 个生产进程（gunicorn/scheduler/kol_daemon 等）。

### 4. 确认配置没被误改
```bash
docker exec <container> grep -i "CT_MODE" /app/copytrade/deploy/supervisor_copytrade.conf
# 必须是 CT_MODE="paper"，若显示 live 立即停止并回报
docker exec <container> sh -c 'grep "^CT_ALLOCATED_CAPITAL\|^CT_MAX_LEVERAGE" /app/copytrade/.env'
# CT_ALLOCATED_CAPITAL 应为 100（测试档）；CT_MAX_LEVERAGE 保留默认 3.0 但当前不生效
```

---

## 三、三段式验收

### 通道 1：源码
- `git log -1 --oneline` = 本次 commit hash
- `grep "杠杆固定1x" decision.py` 命中
- `grep "LOW_CAPITAL_WARN_UNDER" daemon.py` 命中
- `git status` 无意外改动

### 通道 2：线上 runtime
- `supervisorctl status copytrade` = RUNNING
- `tail -50 /app/logs/copytrade.log` 见启动日志含 **"⚠ [低资金]"** 字样（100U 档必然出现；若资金已是 1000U 则不应出现）
- `docker exec <container> python /app/copytrade/daemon.py --health` 退出码 0 或 2（1 = 数据源故障）

### 通道 3：数据/DB（SQLite 本地库）
```bash
docker exec <container> python - <<'PY'
import sqlite3
c = sqlite3.connect('/app/copytrade/data/copytrade.sqlite')
print('低资金告警标记:', c.execute("SELECT value FROM meta WHERE key='low_capital_warning'").fetchone())
print('近轮拒单分布:', c.execute("SELECT status,count(*) FROM follow_signal GROUP BY status").fetchall())
PY
```
- `low_capital_warning` 应有值（100U 档），如 `default=100U`
- `follow_signal.status` 中 `skipped_micro` 应远大于 0（100U 下的预期现象）
- **不应**出现 `exec_order.status = 'failed'` 大量堆积

### 通道 4：手工跑一轮看新诊断字段
```bash
docker exec <container> python /app/copytrade/daemon.py --once 2>&1 | tail -30
```
JSON 输出的 `stats` 应含 `skipped_micro` 和 `no_position` 两个新字段。

---

## 四、Scope 边界（本次不做）

- ❌ 不切 live（`CT_MODE` 保持 paper）
- ❌ 不改资金（`CT_ALLOCATED_CAPITAL` 保持 100U）
- ❌ 不放宽风控闸门（单笔 10% / 集中度 30% / MIN_NOTIONAL 5U 全部不动）
- ❌ 不接交易员杠杆字段（那是独立工单，需上游数据支持）
- ❌ 不动 prod DB、不碰凭证、不重启其它进程
- ❌ 不改 `kol_entry_watch.py`

---

## 五、验收后请回报

1. `git log -1 --oneline` 输出
2. `supervisorctl status copytrade` 输出
3. 启动日志里"低资金"告警那一行（原文）
4. `--once` 输出的 `stats` 段（含新字段）
5. 是否有任何 ERROR / 异常

---

**commit hash**：`见推送后主线 HEAD`（本次为纯代码修复，push 后由二狗回填此处）。
