# 方案：跟单系统上线决策与开仓邮件通知落地（COPYTRADE-DEPLOY-001）

日期：2026-12-01 · 对应代码：`3715d55`（开仓新信号邮件通知）· 部署现状：代码到盘、服务未接

---

## 一、结论（先撂）

1. **部署方那条"没建 copytrade schema / notify_log 表，启用会立刻失败"是误判**——copytrade 用本地 SQLite，进程启动即 `CREATE TABLE IF NOT EXISTS` 自动建全部 8 张表（含 `notify_log`），实测通过。`sql/schema.sql` 是 Postgres 模板、文件头明确"绝不连 prod"，**不需要在 prod 建任何表**。
2. **`kol_entry_watch.py` 与 copytrade 是同一条链路**——目标交易员就是"熬鹰资本"（detail 实测 `nickname 熬鹰资本 / aumAmount 8,083,290 / sharpRatio 2.68`）。功能重叠成立，二者不该长期并存。
3. **代码已 ready，但默认 paper + 邮件通知默认关闭**，所以即便接进容器也不会下单、不会发信——这是有意的双保险，不是缺陷。
4. **上线属于"新建服务 + 自动下单链路"，我不自行开**。下面给 A/B/C 三方案，**推荐 B**（先 paper 接上验证通知，观察后再决定 live）。真正切 live 和关 `kol_entry_watch.py` 需要你一句话。

---

## 二、独立核验（不照单全收）

| 部署方断言 | 我的核验 | 判定 |
|---|---|---|
| 代码已拉到 `3715d55`，0/0 同步 | 本地 `git log` + `status -sb` 一致 | ✅ 成立 |
| 容器内 `/app/copytrade` 不存在 | Dockerfile 只 `COPY` workbench/scripts/kol/catalyst/templates，无 copytrade；compose 无对应挂载 | ✅ 成立 |
| 主 supervisord 未注册 copytrade | `grep [program:]` 只有 8 项（gunicorn/scheduler/kol_daemon/chain_transfer_monitor/scheduler_watchdog/scan_daemon/catalyst_fast_daemon/v2_executor），无 `[include]` | ✅ 成立 |
| `supervisor_copytrade.conf` 路径占位 | 原为 `/path/to/copytrade` | ✅ 成立（本次已填实） |
| **schema/notify_log 表不存在，启用即失败** | 全新空目录起 `Store()`，`sqlite_master` 自动出现 8 表含 `notify_log`；`CT_DATABASE_URL` 非空反而 `NotImplementedError` | ❌ **误判** |
| `kol_entry_watch.py` 与 copytrade 可能重叠 | 记忆 `2026-11-26` 记 detail nickname=熬鹰资本；copytrade `leader_uid` 即该交易员 | ✅ 重叠成立 |
| `/app/logs` 挂载曾丢失 | 部署方实测 mountinfo 4/5 + 写探针失败，重建后 5/5 | ✅ 成立；与本工单无因果关系，但决定了**日志路径必须落 /app/logs** |
| copytrade `.env` 明文凭证会进仓库 | `git check-ignore -v` → 根 `.gitignore:17 .env` 命中；`git ls-files` 为空 | ✅ 未入库，安全 |

**额外发现（部署方未提）**：`notifier.py` 在容器内解析依赖路径为 `/app/scripts/src`，Dockerfile 已 `COPY scripts/src` + `pip install -e /app/scripts`，所以 `import crypto_research` 不会失败——这是之前担心的隐藏坑，已排除。

---

## 三、根因：为什么"部署完成"但通知没生效

三层开关全部处于关闭态，缺一不可：

```
代码入容器       ❌ compose 无 copytrade 挂载、Dockerfile 不 COPY
进程常驻         ❌ 主 supervisord 无 [include]，copytrade 不在 8 个 program 里
通知触发         ❌ CT_EMAIL_NOTIFY_OPEN 默认 false（且 SMTP_* 取决于容器环境）
```

这三个是**串联**关系，任一断开则邮件不发。部署方只验证了"服务健康"（8/8 RUNNING），与 copytrade 无关——这个判断是对的。

---

## 四、方案 A/B/C

| | 方案 A：暂不上线 | 方案 B：paper 接上验证（**推荐**） | 方案 C：直接 live 全量上线 |
|---|---|---|---|
| 动作 | 保持现状，`kol_entry_watch.py` 继续做开仓提醒 | compose 挂载 + supervisor 注册 + paper 模式跑，开邮件通知 | B + 填凭证 + `CT_MODE=live` + 双账户真实下单 |
| 真实下单 | ❌ | ❌（paper 只记单） | ✅ |
| 验证通知链路 | ❌（我的代码没跑） | ✅（1~3 天观察邮件质量） | ✅ |
| 与 kol_entry_watch 重叠 | 继续重叠（手工版 vs 规范版并存，浪费） | 仍重叠，但可并行对比后择一 | 必须关掉 `kol_entry_watch.py` |
| 风险 | 低（但功能永远停在"代码 ready"） | 低（无下单、有熔断哨兵、可 --kill） | 高（128 USDT × 2，单笔窗口 12.8 U，已有 MIN_NOTIONAL 保护） |
| 回滚 | 无需 | 注释 [include] + reread，秒级 | 同左 + KILL_SWITCH |

**推荐 B**：先用 1~3 天验证"开仓新信号邮件"的时效、内容、去重是否符合预期（`notify_log` 表可直接查发了几次），确认无误后再拍 live。这样把"通知功能交付"和"自动下单授权"解耦——前者低风险可先验收，后者需要你独立拍板。

---

## 五、方案 B 的三处改动（PR 级 diff，我未执行）

**① `docker-compose.yml`** — app 服务 `volumes:` 段增一行：

```yaml
      - ./05_代码与脚本/copytrade:/app/copytrade
```

⚠️ 这是 bind-mount，`.env`（含明文凭证）会随之进入容器，但 `.env` 已被 `.gitignore` 忽略，不入仓。

**② `05_代码与脚本/workbench/supervisord.conf`** — 文件末尾增：

```ini
[include]
files=/app/copytrade/deploy/supervisor_copytrade.conf
```

`supervisor_copytrade.conf` 本次已填实路径（`/app/copytrade`），日志落 `/app/logs/copytrade*.log`，默认 `CT_MODE=paper` + `CT_EMAIL_NOTIFY_OPEN=false`。

**③ 服务器 `copytrade/.env`** — 填 `CT_ACCOUNT_1/2_*`（本地已有，需手工搬上服务器，不走 git）+ 按需开 `CT_EMAIL_NOTIFY_OPEN=true`。

**不涉及**：不建表（SQLite 自动）、不改 Dockerfile（挂载优先）、不动 prod DB、不动 `kol_entry_watch.py`。

---

## 六、三通道验收（方案 B 执行后）

1. **源码**：`git show 3715d55 --stat` 8 文件；`git diff docker-compose.yml` 1 行挂载；`supervisord.conf` 末尾 `[include]`。
2. **线上 runtime**：`supervisorctl status copytrade` = RUNNING；`ls /app/copytrade` 有 `daemon.py`；`tail /app/logs/copytrade.log` 见轮回日志；`/healthz` 仍 200、8/8 原进程不受影响；`docker exec ... python daemon.py --health` 退出码 0。
3. **注入/数据**：`sqlite3 /app/copytrade/data/copytrade.sqlite '.tables'` 见 `notify_log`；手工 `python daemon.py --once` 后 `SELECT * FROM notify_log` 有 `open:<dedup_key>` 行；邮件收件箱实际收到（需 `CT_EMAIL_NOTIFY_OPEN=true` + SMTP 配置）；`--kill` 后新单被拒、`--unkill` 恢复。

---

## 七、Scope 边界（先不管）

- 本次已改：`supervisor_copytrade.conf`（填实路径）、`README.md`（上线清单）、本方案 MD。
- 本次**未改**：`docker-compose.yml`、主 `supervisord.conf`（因涉及新建服务，**等你拍板**）。
- 未连 prod、未下任何真单、未开启邮件通知开关、未碰 `kol_entry_watch.py`、未清因子表 207 行未来日期。

---

## 八、待你拍板

1. **走哪条路**：A 维持现状 / **B paper 接上验证（推荐）** / C 直接 live。
2. **若选 B**：是否同时开 `CT_EMAIL_NOTIFY_OPEN=true`（否则 paper 跑着但没邮件，等于没验证通知）。
3. **`kol_entry_watch.py`**：是否与 copytrade 并行观察一段时间做 A/B 对比，还是立即停用其一？（两者都盯熬鹰开仓，长期并存会产生重复提醒。）
4. **凭证上服务器**：本地 `.env` 需你手工搬到 `/opt/crypto-research/05_代码与脚本/copytrade/.env`（含明文 key，我不经手、不入 git）。
