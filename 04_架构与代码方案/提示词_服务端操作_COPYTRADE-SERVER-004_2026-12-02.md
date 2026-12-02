# 服务端操作提示词 COPYTRADE-SERVER-004（2026-12-02）

> 配套：本地已修 `run_health` 退出码三态 + 文档措辞，提交 hash 见推送后（下称 `<NEW_COMMIT>`）。
> 本版只做一件事：**把 gap 兜底链路的告警出口接通**。不动 live、不下真单、不删历史数据。

---

## 先说清楚：为什么不能直接照 003 的"两行改动"

服务端 12-02 报告建议「gap 时 run_health 返回 1 + 配 cron」。我采纳方向，但**改了退出码取值**：

| 码 | 语义 | 处置优先级 |
|---|---|---|
| 0 | 健康 / 交易员静默 | 不告警 |
| 1 | 数据源故障（连续失败 / 成功时钟陈旧） | **立即**处理 |
| 2 | 数据缺口（catchup 触 20 页上限未接上基线） | 择机人工补采 |

gap 用 **2 而非 1**：两者处置优先级不同，告警文案要能区分。本地已改 `run_health()`，
测试锁死三态（98 passed）。

**⚠️ 最大的坑（必须遵守，否则引入新 bug）**：
`copytrade_health` 的退出码只能由**独立 cron + 独立告警路由**消费，**绝不能接进项目
scheduler / task_manager**。原因见 `check_scan_freshness.py:23-25` 与 AGENTS.md `deaf31f`：
scheduler 把非 0 一律判「任务失败」并发管理员失败邮件——那样每次缺口都会误报任务失败。
本机的看门狗都因此退出码恒 0；copytrade_health 是 `autostart=false` 的独立 program，
不属于那套调度，所以返回非 0 才是自洽的。

---

## 提示词 A — 拉取与部署

```
任务：部署 --health 退出码三态修复（<NEW_COMMIT>）。严格按顺序，每步贴原始输出。
铁律：不改任何 .env 凭证；不动 live；不删 DB 行；不接项目 scheduler。

【第 0 步：部署前基线，只读】
cd /opt/crypto-research
git rev-parse HEAD                    # 预期 6860fc6
git status --short                    # 记录脏文件，确认与入站路径交集为 0
mount | grep /app/copytrade           # 记录挂载基线
ps aux | grep copytrade | grep -v grep  # 记录 pid

【第 1 步：拉取】
git pull --ff-only origin main
git rev-parse HEAD                    # 预期 <NEW_COMMIT>
git diff --stat 6860fc6..HEAD         # 预期：daemon.py + 3 处文档 + 1 新测试
git diff --name-only 6860fc6..HEAD    # 逐项核对，出现预期外文件→停，报我

【第 2 步：容器内确认新码已挂载】
docker exec <容器名> sh -c 'grep -n "return 2" /app/copytrade/daemon.py'   # 预期命中 gap 分支
docker exec <容器名> sh -c 'grep -n "退出码三态" /app/copytrade/daemon.py'  # 预期命中注释
# 任一为 0 → 停：bind mount 没生效或拉错目录。

【第 3 步：验证退出码三态（不用重启 copytrade——daemon.py 是 --health 独立进程读新码）】
docker exec <容器名> sh -c 'cd /app/copytrade && python daemon.py --health >/dev/null 2>&1; echo "health_rc=$?"'
# 当前无缺口、数据源健康 → 预期 health_rc=0
# 手工注入验证 2（只读，不改生产数据）：临时设 meta 后跑，跑完恢复：
docker exec <容器名> sh -c 'sqlite3 <db> "INSERT OR REPLACE INTO meta(key,value,updated_at) VALUES(\"catchup_gap_detected\",\"True\",datetime(\"now\"));"; cd /app/copytrade && python daemon.py --health >/dev/null 2>&1; echo "injected_rc=$?"; sqlite3 <db> "DELETE FROM meta WHERE key=\"catchup_gap_detected\";"'
# 预期 injected_rc=2。⚠️ 跑完务必确认 DELETE 执行、meta 恢复原值。
# 若原库本来就有 catchup_gap_detected 行 → 先 SELECT 存原值，验完 UPDATE 回去，别直接 DELETE。

【第 4 步：注册独立 cron（本次核心）】
# 在**宿主机** crontab（不在容器——容器重建会丢 cron 配置，与挂载丢失同理）：
crontab -e
# 追加（每 30 分钟一次）。先确认宿主机有发信通道（mail 命令 或 项目 Python 发信脚本），
# 二选一，把 <容器名>/$ADMIN_EMAIL 填实：

# 通道 A：mailutils（command -v mail 有输出时用）
*/30 * * * * /usr/bin/docker exec <容器名> sh -c 'cd /app/copytrade && python daemon.py --health' >/tmp/copytrade_health.out 2>&1; rc=$?; if [ "$rc" -eq 1 ] || [ "$rc" -eq 2 ]; then cat /tmp/copytrade_health.out | /usr/bin/mail -s "[copytrade] 退出码=$rc（1=数据源故障 2=数据缺口）" "$ADMIN_EMAIL"; fi

# 通道 B：容器内已有发信脚本（无 mailutils 时用，与解锁提醒同 SMTP 通道）
*/30 * * * * /usr/bin/docker exec <容器名> sh -c 'cd /app/copytrade && python daemon.py --health' >/tmp/copytrade_health.out 2>&1; rc=$?; if [ "$rc" -eq 1 ] || [ "$rc" -eq 2 ]; then /usr/bin/docker exec <容器名> sh -c 'python /app/scripts/bin/xxx_send_alert.py --rc '"$rc"''; fi
# ↑ 通道 B 的脚本路径请服务端按实际发信脚本名填；没有就走通道 A，别硬编。

# ⚠️ 去重（防止缺口持续期间每 30 分钟一封轰炸）：
#    建议发信前查 sqlite notify_log 或写一个 marker 文件，6h 内同 rc 只发一次，
#    恢复(rc=0)时清 marker。参照 check_scan_freshness.py 的 6h 静默期做法。
# ⚠️ 绝不要把这个 cron 的输出接到项目 scheduler/task_manager（见上文坑）。

【第 5 步：验收】
crontab -l | grep copytrade            # cron 条目在
sleep 35 或手动触发一次 cron 命令      # 确认收到告警测试邮件（用注入 rc=2 触发）
docker exec <容器名> sh -c 'cd /app/copytrade && python daemon.py --health; echo rc=$?'
# 恢复后 rc=0，meta 里 catchup_gap_detected 已删/恢复原值
mount | grep /app/copytrade            # 挂载 6/6
ps aux | grep copytrade | grep -v grep  # copytrade 主进程 pid 未变（--health 是独立短进程）
```

---

## 提示词 B — 若服务端问"要不要接项目 scheduler"

```
不要。copytrade_health 退出码非 0 与项目其他看门狗（退出码恒 0、用邮件+DB 表达异常）
是两套契约。把 rc=1/2 接进 scheduler/task_manager 会被判"任务失败"误报管理员失败邮件
（AGENTS.md deaf31f 那次踩过）。保持独立 cron + 独立告警路由。
```

---

## 交接口径

1. 本地改动：`daemon.py` 退出码三态 + README/.env.example/supervisor conf 措辞 + 6 条新测试
   （92→98 passed）。未连 prod、未部署、未下真单。
2. 服务端必做：① pull + 容器内 grep 验证；② 注入验证 rc=2；③ **注册独立 cron + 告警去重**。
   只做 ①② 不做 ③，gap 仍只在 meta/日志留痕——等于这次修复还是只落一半。
3. 告警文案按码分流：1=「数据源故障，立即处理」；2=「历史缺口，择机补采」。
4. `CT_MODE=paper` 写死在 supervisor conf（安全闸），改 .env 无效——切 live 必须改该文件 + 明确授权。
5. 运维备忘：不要对 `/app` 做递归 `grep -rl`（logs/docs_storage 会拖住命令），先看
   `/app/supervisord.conf` 的 `[include]` 指向哪里，再精准查。
