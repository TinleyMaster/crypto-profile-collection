# 服务端操作提示词 COPYTRADE-SERVER-006（2026-12-03）

> 目的：**只部署三个已推修复 + 新 P0 白名单，保持 paper**，为后续 live 决策做准备。
> ⚠️ **本提示词不切 live、不填凭证、不碰 `supervisor_copytrade.conf` 的 `CT_MODE`。**
> 基线：远端 main `c736df3`（邮件可读性）→ 本次待推 `EXEC-SYMBOL-GATE`（symbol 资质闸）。
> 三段修复累计：`deb71d8`（成交乱序+镜像）→ `8315fd1`（停净流告警）→ `c736df3`（邮件）→ 本次（资质闸）。

---

## 一句话

**服务端只需 4 步：pull → 核代码进容器 → 重启 copytrade → 三段式验收。** 仍然 paper，不产生真单。

---

## A. 拉取与基线核验（零风险）

```bash
cd /opt/crypto-research
git fetch origin main
git pull --ff-only origin main

git rev-parse HEAD                          # 期望 = 本次新 commit（我方推完告知 hash）
git status --short | head -20               # 确认你本地脏文件未被覆盖
```

**容器内验证**（防「拉了仓库没进容器」——历史坑：`:26` 挂载丢失）：

```bash
docker exec crypto-app sh -c '
  grep -l "verify_symbol_listed" /app/copytrade/executor.py &&
  grep -l "ordered_rows" /app/copytrade/daemon.py &&
  grep -l "没有下真实单" /app/copytrade/notifier.py &&
  ls /app/copytrade/tests/test_symbol_whitelist.py
'
```

期望：三处 grep 各命中一行 + 测试文件存在。**任一缺失 → 挂载未生效**，先查 bind mount，不要往下做。

---

## B. 确认 CT_MODE 仍是 paper（关键安全闸）

```bash
docker exec crypto-app sh -c 'grep "^environment=" /app/copytrade/deploy/supervisor_copytrade.conf'
# 期望：environment=CT_MODE="paper",CT_POLL_INTERVAL="15"
```

⚠️ **本提示词绝不要求改成 live**。`CT_MODE` 写在 supervisor conf 的 `environment=` 里（刻意的安全闸，改 `.env` 无效）。切 live 需用户另行明确授权 + 单独提示词。

---

## C. 重启 copytrade + 三段式验收

```bash
docker exec crypto-app supervisorctl -c /app/supervisord.conf restart copytrade
docker exec crypto-app supervisorctl -c /app/supervisord.conf status copytrade
# 期望 RUNNING 且 pid 变了
```

### 验收 1：进程与日志

```bash
docker exec crypto-app tail -50 /app/logs/copytrade.log
```
期望：新轮次正常开始，无 `✗ [操作汇总] 外层异常` / `✗ [邮件通知]` / 资质闸异常刷屏。

### 验收 2：新邮件样式生效（runtime）

等交易员下一笔操作，收件箱应见新格式：
- 标题 `[跟单][模拟盘] ...`（不再是 `[跟单] 操作汇总 ...（paper）`）
- 正文顶部蓝色横幅「🔵 模拟盘（paper）：以下均为模拟记录，没有下真实单」
- 动作是人话（`加仓做空`），带 `USDT/张` 单位，原始 `ADD_SHORT` 沉到小字
- 若有历史成交补录，黄条提示「滞后约 N 小时」

不想等交易员，可注入测试邮件（**会发一封真邮件 + 留 notify_log 去重行**）：

```bash
docker exec crypto-app sh -c 'cd /app/copytrade && python -c "
from config import Config; from store import Store
from notifier import OpenSignalNotifier, OpenSignalEvent, build_action_digest_html
from state_machine import FollowSignal, Confidence, SignalStatus
c=Config.load(); s=Store()
sig=FollowSignal(symbol=\"ANTUSDT\",position_side=\"SHORT\",action=\"ADD_SHORT\",qty=870.32,direction=-1,price=114.9,order_time=1730000000000,confidence=Confidence.HIGH,status=SignalStatus.READY,reason=\"\",rule=\"p2_short_sell\",dedup_key=\"smoke1\")
n=OpenSignalNotifier(c,s,print)
print(n.send_digest(\"ANTUSDT\",[OpenSignalEvent(signal=sig)],1730000000,300))
"'
```
期望返回 `True`，邮箱收到新版格式。

### 验收 3：全量测试（注入，不动真单）

```bash
docker exec crypto-app sh -c 'cd /app/copytrade && for f in tests/test_*.py; do
  python -m pytest "$f" -q 2>&1 | tail -1
done'
```
期望：14 个测试文件全绿，合计 **129 passed**，其中 `test_symbol_whitelist.py` 9 passed。

---

## D. 本批修复的验收要点

| 修复 | 验收方式 |
|---|---|
| `deb71d8` 成交乱序 | 同轮「先平后开」按 orderTime 升序，日志/邮件动作应为 `CLOSE`/`OPEN` 而非 `REDUCE`/`ADD` |
| `deb71d8` 镜像状态 | `SELECT symbol,status,net_qty FROM mirror_position` 已平仓（net_qty=0）应为 `closed`（服务端口径） |
| `c736df3` 邮件可读性 | 见验收 2 |
| 本次 symbol 资质闸 | paper 不触发（PaperExecutor 不走闸）；live 才生效——本批只验证测试通过，**不实测拒单** |

---

## E. Scope 边界（本次不做）

- ❌ 不改 `CT_MODE`（仍 paper）
- ❌ 不填 / 不改任何凭证
- ❌ 不重启其它 7 个 supervisor 进程
- ❌ 不连 prod DB、不做破坏性数据操作
- ❌ 不关 `kol_entry_watch.py`
- ✅ 只做：pull + 核验 + 重启 copytrade + 三段式验收

---

## F. 下一步（paper 观察后续）

1. 观察 1~3 天：邮件动作是否还出现误判的 `ADD`（应只剩真实加仓）、镜像状态是否跟随更新。
2. 用 `tools_paper_pnl.py` 跑一次我方 paper 盈亏，确认可信。
3. 以上都通过，用户明确拍板后，另出 live 提示词（含两账户资金规模、资质闸生效确认、KILL_SWITCH 演练）。
