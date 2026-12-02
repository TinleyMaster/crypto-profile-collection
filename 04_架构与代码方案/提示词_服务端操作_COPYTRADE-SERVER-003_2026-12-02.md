# 服务端操作提示词 COPYTRADE-SERVER-003（2026-12-02）

> 配套 `COPYTRADE-REVIEW-004`。本提示词对应提交：见本地 push 后的新 commit hash（下文记 `<NEW_COMMIT>`）。
> 本版只做一件事：**部署停机漏采 catchup + dedup 来源分支**，不碰 live、不下真单、不删历史数据。

---

## 提示词 A — 拉取与部署（只读核验 → 拉 → 重启 → 验）

```
任务：部署 copytrade 停机漏采修复（<NEW_COMMIT>）。严格按顺序，每步把原始输出贴回。
铁律：先核验再重启；不改任何 .env 凭证；不动 live 模式；不删任何 DB 行。

【第 0 步：部署前基线，只读】
cd /opt/crypto-research
git rev-parse HEAD                       # 预期 0dbbf2a
git status --short                       # 记录脏文件，确认与 ./05_代码与脚本/copytrade 无重叠
docker exec <容器名> sh -c 'ps aux | grep copytrade | grep -v grep'   # 记录当前 pid
docker exec <容器名> sh -c 'grep -c "def fetch_catchup" /app/copytrade/source.py'   # 预期 0（旧码）
sqlite3 <copytrade.sqlite路径> 'SELECT count(*) FROM raw_order;'      # 记录基线行数
sqlite3 <copytrade.sqlite路径> "SELECT key,value FROM meta WHERE key LIKE 'catchup%';"  # 预期空
# ⚠️ 注意 git 操作前后的挂载检查：mount | grep /app/copytrade，必须 6/6 与 pid 不变。
#    历史 :26 挂载丢失是事件驱动，git 只是暴露不是根因；但操作仍要核对，丢了先报不要强推。

【第 1 步：拉取】
git pull --ff-only origin main
git rev-parse HEAD                       # 预期 <NEW_COMMIT>
git diff --stat 0dbbf2a..HEAD            # 预期 7 文件（6 改 + 1 新测试）
git diff --name-only 0dbbf2a..HEAD       # 逐项核对：config.py / daemon.py / source.py / store.py /
                                         # .env.example / README.md / tests/test_catchup_and_dedup_source.py
# 若出现以上 7 个之外的文件 → 停，报我，不要继续。

【第 2 步：容器内确认新码已挂载（防"拉了仓库没进容器"重演）】
docker exec <容器名> sh -c 'grep -c "def fetch_catchup" /app/copytrade/source.py'          # 预期 ≥1
docker exec <容器名> sh -c 'grep -c "catchup_enabled" /app/copytrade/config.py'            # 预期 ≥1
docker exec <容器名> sh -c 'grep -c "latest_order_time" /app/copytrade/store.py'           # 预期 ≥1
# 三项任一为 0 → 停：说明 bind mount 没生效或拉错目录，报我。

【第 3 步：重启 copytrade（触发一次性 catchup）】
docker exec <容器名> supervisorctl restart copytrade
# 新 pid 应与第 0 步不同；记录新 pid。

【第 4 步：观察首轮 catchup 日志（关键）】
sleep 20
docker exec <容器名> sh -c 'tail -80 /app/logs/copytrade*.log | grep -E "catchup|第 1 轮|回填|健康"'
# 预期看到一行：[catchup] 补采 +N 条落库（M 页），接上基线=True
# 三种结果分别处理：
#  (a) 接上基线=True  → 正常。N 可能=0（停机短、无缺口），也是正确。
#  (b) ⚠ 触及页数上限 → 缺口可能仍在，记下 catchup_gap_detected=True，报我评估是否调 MAX_PAGES。
#  (c) ✗ 补采失败/异常 → 报原文；不影响本轮正常增量，但缺口未补，需人工判断。
# 严禁因为看到 HOLD 多就去改 P2 保护逻辑——P2 是对的，问题在数据缺口。

【第 5 步：三段式验收】
# ① runtime meta：
sqlite3 <copytrade.sqlite路径> "SELECT key,value FROM meta WHERE key LIKE 'catchup%' ORDER BY key;"
#    预期 8 行：catchup_at / catchup_new_rows / catchup_pages / catchup_unique /
#               catchup_until / catchup_hit_baseline / catchup_gap_detected / catchup_error(可选)
# ② health JSON：
docker exec <容器名> sh -c 'cd /app/copytrade && python daemon.py --health'
#    预期含 "gap_detected": false；source_healthy 应为 true（缺口不影响数据源健康判定）。
# ③ 注入/不产生信号：确认 catchup 没有生成 follow_signal 行——
sqlite3 <copytrade.sqlite路径> "SELECT count(*) FROM follow_signal WHERE order_time < <catchup_until值>;"
#    对照第 0 步基线：catchup 只落 raw_order，不应新增成交信号。
#    follow_signal 若因正常轮询本轮产生新行属正常，需按 dedup_key 区分。

【第 6 步：稳定性】
sleep 60
docker exec <容器名> sh -c 'ps aux | grep copytrade | grep -v grep'   # 60s 内无重启=稳
docker exec <容器名> sh -c 'tail -30 /app/logs/copytrade*.log'
mount | grep /app/copytrade                                           # 挂载仍在
```

---

## 提示词 B — 若服务端要求"接着修无实时净持仓"

```
暂不执行，先取证。当前 position-history 全 All Closed、detail 无持仓字段，
没有任何可信实时净持仓源。下一步要改协议层（找带游标的持仓接口 / FAPI 持仓快照 /
或接受无实时仓位靠订单流推断），方向未定，等女王拍板。本轮部署不含此项。
```

---

## 交接口径（给服务端的话）

1. 这批改动**只补历史订单流缺口**，不提供实时净持仓；不要因为部署了就宣布"可以转 live"。
2. catchup **默认开启**（`CT_CATCHUP_ENABLED=1`），无需改 `.env`；要关才设 0。
3. 若 `catchup_gap_detected=True`，说明 20 页还没接上基线，不是脚本失败——报我评估，
   不要直接调大 MAX_PAGES 反复刷 API（私有接口会触发 11012005 限流）。
4. 生产库 4 条 2023 fixture 假数据**未删**，删除需单独授权 + 先 `.backup`。
5. 本地已跑 92 passed + py_compile；服务端仍需按上面 A 的 ①源码 ②runtime ③注入
   三段式自查，**不要采信我的自报**。
