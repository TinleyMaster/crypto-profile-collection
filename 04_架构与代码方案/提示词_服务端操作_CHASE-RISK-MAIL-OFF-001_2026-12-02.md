# 服务端操作提示词 CHASE-RISK-MAIL-OFF-001（2026-12-02）

> 目的：取消「🚨 追涨风险告警」这类邮件的推送，**保留扫描与入库**。
> 做法：调度参数加 `--dry-run-email`（脚本现成开关，落库照常、只在发信前 return）。
> 业务文件：`workbench/scheduler.py` 一行 + 新增一个守卫测试。**不碰 `scan_chase_risk.py` 本身**。

---

## 结论先行

| 项 | 调整前 | 调整后 |
|---|---|---|
| 每 30 分钟扫描 | ✅ | ✅ 不变 |
| 命中写 `biz.scan_chase_risk` | ✅ | ✅ 不变 |
| 同合约 6h 冷却 | ✅ | ✅ 不变（基于 `alert_ts`，与 `emailed_at` 无关） |
| 发告警邮件 | ✅ | ❌ **关闭** |
| 日志打印命中 + HTML | ✅ | ✅ 不变（便于排障） |

恢复邮件：把调度参数里的 `"--dry-run-email"` 删掉即可，无需改脚本、无 DB 迁移。

---

## A. 拉取与源码核验（只读）

```bash
cd /opt/crypto-research
git pull --ff-only origin main

# 核验调度项：必须同时有 --apply 和 --dry-run-email
grep -n '"chase_risk"' 05_代码与脚本/workbench/scheduler.py

# 容器内核验（防「拉了仓库没进容器」）
docker exec <容器名> sh -c 'grep -n "chase_risk" /app/scheduler.py'
```

**预期**：看到 `["--apply", "--dry-run-email"]`。若远端又有新提交导致 pull 失败，**停下来把提交信息贴回来，不要强推**。

---

## B. 跑守卫测试（容器内，只读）

```bash
docker exec <容器名> sh -c 'cd /app && python -m pytest workbench/test_chase_risk_email_off_20261202.py -q'
```

**预期**：`4 passed`。锁死四条：仍落库、已关发信、落库→跳过发信顺序正确、冷却不依赖 emailed_at。

若容器无 pytest，用源码守卫替代：
```bash
docker exec <容器名> sh -c 'grep -c "dry-run-email" /app/scheduler.py'   # 应 ≥1
```

---

## C. 重启 scheduler（唯一需要动的进程）

```bash
# ⚠️ 避开整点/半点前后 2 分钟：MemoryJobStore 不落盘，重启不补跑，
#    在那附近重启会漏掉当次 chase_risk 扫描（其他任务同理）。
date -u

docker exec <容器名> supervisorctl status scheduler
docker exec <容器名> supervisorctl restart scheduler
docker exec <容器名> supervisorctl status scheduler
```

**预期**：`RUNNING`，pid 变化。

**不要重启** copytrade / kol_daemon / scheduler_watchdog / vii_executor 等其他进程——本次只改了 scheduler 的任务参数表。

---

## D. 验收（三通道）

| 通道 | 检查 | 通过标准 |
|---|---|---|
| 源码 | A 步骤 grep | `["--apply", "--dry-run-email"]` 命中 |
| 测试 | B 步骤 pytest | `4 passed` |
| 运行 | C 步骤 supervisor + 下一轮 | `scheduler RUNNING`；日志有 `[chase-risk] 命中 …` 但无 `发送结果` 行 |

```bash
# 下一个半点后检查日志：应只有命中表格，没有发信结果
docker exec <容器名> sh -c 'grep "chase-risk" /dev/stdout 2>/dev/null' | tail -20

# 确认数据仍在落库（停邮件不停数据）
docker exec <容器名> sh -c 'psql "$DATABASE_URL" -c \
  "SELECT count(*), max(alert_ts) FROM biz.scan_chase_risk;"'
```

**最终用户侧确认**：下一个 04:00 / 半点后不再收到「🚨 追涨风险告警」邮件。

---

## E. 回滚（恢复邮件）

```bash
cd /opt/crypto-research
git revert <本次 commit hash>
docker exec <容器名> supervisorctl restart scheduler
```

或直接把调度参数改回 `["--apply"]`。无数据回补需求——期间命中都已正常落库。

---

## scope 边界

- ✅ 只改调度器任务参数（一行）+ 新增守卫测试
- ❌ 没改 `scan_chase_risk.py` 的判定逻辑、阈值、冷却窗口
- ❌ 没删 `biz.scan_chase_risk` 表或历史数据（无破坏性 DB 操作）
- ❌ 没碰其他告警类型（高亮信号、KOL 实时信号、copytrade 通知、健康告警都照常）
- ❌ 没连 prod DB、没下真单、没碰凭证
