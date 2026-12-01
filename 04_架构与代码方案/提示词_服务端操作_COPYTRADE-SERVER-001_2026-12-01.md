# 服务端操作提示词 COPYTRADE-SERVER-001（2026-12-01）

来源：本地 commit `ed01691`（`0c4d365..ed01691`），已推 main。
定位：本地能改的代码已改完推送；以下四项必须在服务器执行，我不连 prod。

---

## 提示词 A — 拉取 + 提交工作区三处配置（先做，零风险）

```
服务器当前工作区有 4 处未提交改动（三处 copytrade 上线配置 + 1 处 postgres 端口收窄），
HEAD 里全无。请按以下顺序操作，不要 stash、不要 checkout：

1. 先只 git pull（fast-forward 到本地 0c4d365..ed01691），确认无冲突。
   若 pull 因工作区脏被拒，先确认这 4 处改动仍在，再决定 stash→pull→pop，
   pop 后逐项核对 4 处是否完整恢复。

2. 提交这 4 处（只 add 这 4 个文件，不要 -A）：
   - docker-compose.yml                    （copytrade 挂载 + postgres 127.0.0.1 收窄）
   - 05_代码与脚本/workbench/supervisord.conf（末尾 [include]）
   - 05_代码与脚本/copytrade/deploy/supervisor_copytrade.conf（NOTIFY_OPEN 已移出）
   - 05_代码与脚本/copytrade/.env            （确认未被 git 跟踪；如被跟踪，先 git rm --cached）

   提交前逐项打印 diff，特别确认 postgres 端口是 127.0.0.1:32405:5432（收窄），
   不是 32405:5432（对外全开）。commit 用 fix: 前缀。

3. push origin main。推完核对 origin/main...HEAD = 0 0。

4. 不要改 CT_MODE（保持 supervisor 里的 paper 安全闸），不要开 live。
```

**为什么**：推工作区才保住端口收窄；推 HEAD 会把端口回退成对外全开。三处配置只影响 paper/shadow 链路，不会自动切 live。

---

## 提示词 B — 重新全量回填（修复 696→582 缺口，P0）

```
背景：线上 bootstrap 只回填 264~582 条，API 报 696，缺 114 条。
根因：旧分页逻辑把 data.total 当硬终止条件，indexValue 单次不推进也 break。
本地已修复并推到 ed01691（连续 2 页停滞才停、total 降级为参考、诊断落 meta）。

请执行：

1. git pull 到 ed01691（含本次修复），确认 copytrade 目录内是新代码。

2. 改 05_代码与脚本/copytrade/.env 两处（这是服务器侧文件，不入库）：
   CT_BOOTSTRAP_MAX_PAGES=60      （原 20，给足 696+ 的余量）
   CT_FORCE_BOOTSTRAP=1           （忽略 bootstrap_done，强制重跑）

   注意：supervisor 的 environment= 若也定义了这两项，会压制 .env ——
   检查 supervisord.conf 的 [program:copytrade] environment 行，
   如有 CT_BOOTSTRAP_MAX_PAGES/CT_FORCE_BOOTSTRAP，一并改或删掉该键。

3. 只重启 copytrade 一个进程（不要 force-recreate 整个 app —— 那会重建全部挂载，
   且你已知 /app/logs 会周期性丢失）：
   supervisorctl -c /app/workbench/supervisord.conf restart copytrade

4. 观察日志 /app/logs/copytrade*.log，确认出现：
   [force-bootstrap] CT_FORCE_BOOTSTRAP=1：忽略 bootstrap_done，重新全量回填
   [bootstrap] 回填 N 条历史成交
   [order] pageK +M 唯一累计=... (本页total=..., 峰值total=696)
   若出现「⚠ 回填触及页数上限」→ 把 CT_BOOTSTRAP_MAX_PAGES 再调大重跑。

5. 查诊断（SQLite 在挂载目录内，别连 prod Postgres）：
   sqlite3 /opt/crypto-research/05_代码与脚本/copytrade/data/copytrade.sqlite \
     "SELECT key,value FROM meta WHERE key LIKE 'bootstrap%';"
   重点看：bootstrap_unique（应接近 696）、bootstrap_reached_cap（必须 false）、
   bootstrap_pages、bootstrap_total_seen。

6. 确认 unique 接近 696 后，把 CT_FORCE_BOOTSTRAP 改回 0，再 restart copytrade。
   这一步不能漏 —— 否则每次重启都会全量回填。

7. 回填完成后重新查镜像与 HOLD：
   sqlite3 ... "SELECT status,COUNT(*) FROM follow_signal GROUP BY status;"
   预期：新增的 PEPE 平多若镜像已建仓，应从 hold 转为正常 REDUCE/CLOSE；
   若仍 HOLD，说明这些建仓单根本不在 API 返回的 696 条内（回填窗口外），
   此时需要另查数据源时间范围，不要改状态机保护逻辑。
```

**验收标准**：`bootstrap_unique ≥ 690` 且 `bootstrap_reached_cap=false`，且无新增 `p2_missing_mirror_reduce` HOLD。

---

## 提示词 C — 挂载丢失取证（18:15 装，事件后自拆）

```
目标：抓 18:26 前后（如周期成立）到底是谁 umount 了 /app 下的 bind mount。
已知盲区：ubuntu 在 docker 组（988(docker)），跑 docker 命令不写 auth.log，
所以此前用「auth.log 干净」排除嫌疑的推理无效。

约束（严格遵守，你上轮自己踩过坑）：
- 不要 pkill -f / pgrep -f —— 模式会匹配到你自己的命令行，误杀取证进程。
  用 PID 文件 + kill $(cat pidfile)。
- 不要改全局 tracing_on=1 长期挂着 —— 会以拖慢现有 8 个 tcs 探针。只在取证窗口内开，
  事件后（或 18:40 无事件）立刻恢复为 0。
- 用独立 tracefs 实例目录，别污染系统实例；事件后删实例目录。
- 内核过滤器语法若在本实例不生效，改用户态过滤：抓全量后按 /app 路径过滤落盘，
  但要把 systemd 的 /run/credentials/* 高频 umount 排除，避免 buffer 淹没。

必须同时抓两个事件（只抓 umount 会白抓 —— force-recreate 自身也会 umount）：
  1. sys_umount：拿 comm + pid + path，过滤 /app 或 crypto-research 路径
  2. execve：拿完整命令行，过滤 docker / compose / update.sh / restart
     这样能区分「真有外部 umount」还是「有人跑了 force-recreate 触发的预期卸载」

时间窗：18:15 装好并自检 → 18:20~18:35 保持 → 18:40 无论有无事件都拆除并给结果。
若无事件，同样有价值：证伪「3 小时周期」假设。

取证后必须核验并报告：
- 全局 tracing_on 恢复为 0
- 原有 tcs 探针 8 条完好
- m 组临时探针 0 条、实例目录已删
- 服务 9 RUNNING / 挂载 6/6 / healthz 200
```

---

## 提示词 D — 拒单统计口径切换（低优先，B 完成后做）

```
本地 ed01691 已把 MIN_NOTIONAL 微单从 rejected 拆到 skipped_micro。

服务器 pull 到 ed01691 并重启 copytrade 后，按新口径统计：
  sqlite3 ... "SELECT status,COUNT(*) FROM follow_signal GROUP BY status;"

四值含义：
- approved        真批准
- rejected        真风控拒单（熔断/敞口/集中度/无持仓）—— 这个才需要关注
- skipped_micro   结构性微单（PEPE $30 级），任何现实资金都过不了 5 USDT
- hold            状态机挂起（p2_missing_mirror_reduce 等）

历史 268 条 rejected 不会自动迁移。要看当前真实拒单，只统计最近一轮之后的，
或按 reason 含 MIN_NOTIONAL 的跳过。不要手动 UPDATE 历史行 —— 保留审计轨迹。
```

---

## 我这边没做的事（边界）

- 未连 prod、未部署、未下真单、未碰服务器 `.env` 明文凭证。
- 未改 `docker-compose.yml` / 主 `supervisord.conf`（那两处在服务器工作区，我本地仓库没有）。
- 未开 live、未关 `kol_entry_watch.py`（已由服务端停止）。
- 未碰因子表 207 行未来日期。
