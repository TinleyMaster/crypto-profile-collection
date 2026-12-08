# 提示词｜服务端操作 COPYTRADE-SERVER-008（2026-12-08）

> 可直接转发给服务端执行人。**保持 paper 模式、100U 测试档，不切 live、不填凭证。**
> 代码 commit：以推送后主线 HEAD 为准（二狗推送后回填，或 `git log -1 --oneline` 自取）。

## 背景

用户拍板两件事：① 杠杆放大跟随（解决 100U 档 MIN_NOTIONAL 拒单）；② 价格止损自动平仓（程序/方向出问题时自动止损）。
本地已实现 + 21 条回归测试 + 全量 168 passed，现需部署到服务端 paper 验证。

## 一、拉取与重启

```bash
cd /app  # 或 copytrade 实际部署目录
git fetch origin main
git reset --hard origin/main     # 确认无本地未提交改动后再执行
git log -1 --oneline             # 记录 commit hash 回报

# 确认改动已进容器（bind mount 场景可省；镜像场景需 rebuild）
grep -n "follow_leverage\|stop_loss_pct" 05_代码与脚本/copytrade/config.py

# 重启 copytrade（按实际 supervisor 配置）
supervisorctl reread && supervisorctl update
supervisorctl restart copytrade
supervisorctl status copytrade    # 应为 RUNNING
```

## 二、配置（仍 paper / 100U）

在 `.env` 中确认/新增：

```ini
CT_MODE=paper                 # ⚠ 必须保持 paper，本轮不切 live
CT_ALLOCATED_CAPITAL=100      # 用户指定的测试档
CT_FOLLOW_LEVERAGE=3          # 杠杆放大 3x（本次新功能）
CT_STOP_LOSS_PCT=0.08         # 浮亏 8% 自动止损（本次新功能）
```

改完 `.env` 需**重启进程**才生效（配置在启动时读取）。

## 三、四通道验收（逐项回报，缺一不可）

### 通道 1：源码核验
```bash
cd 05_代码与脚本/copytrade
grep -n "follow_leverage" config.py decision.py
grep -n "stop_loss_pct\|STOP_LOSS" config.py daemon.py
grep -n "fail-closed\|rejected_leverage_setup_failed" executor.py
```
期望：`config.py` 有 env 解析；`decision.py` 用 `eff_capital` 做 B2 映射；`daemon.py` 每轮调 `_check_stop_loss`；`executor.py` 有杠杆设置失败拒单分支。

### 通道 2：启动日志
```bash
supervisorctl tail -200 copytrade
```
期望看到：
- 启动不再有旧的「杠杆固定1x，CT_MAX_LEVERAGE 暂不生效」字样（除非 FOLLOW_LEVERAGE=1）
- 有低资金告警「100U < 推荐 1000U，小额信号会被拒」（预期，非故障）
- 无新增 traceback / ERROR

### 通道 3：DB 验收（SQLite 文件或 PG，按实际）
```bash
cd 05_代码与脚本/copytrade
python -c "
import sqlite3
c=sqlite3.connect('data/copytrade.sqlite'); c.row_factory=sqlite3.Row
print('近期信号口径:',[dict(r) for r in c.execute(\"SELECT status,count(*) n FROM follow_signal WHERE created_at>datetime('now','-1 day') GROUP BY status\")])
print('止损meta:',[dict(r) for r in c.execute(\"SELECT key,value FROM meta WHERE key LIKE '%stop%'\")])
"
```
期望：`skipped_micro` 数量较部署前下降（3x 放大后拒单减少）；若尚未触发止损，`meta` 无 `last_stop_loss_at` 属正常。

### 通道 4：注入测试（验证止损真能触发，不靠等真实亏损）
```bash
cd 05_代码与脚本/copytrade
python -c "
import sys,tempfile
from pathlib import Path
sys.path.insert(0,'.')
from config import Config
from daemon import CopyTradeDaemon
td=Path(tempfile.mkdtemp())
d=CopyTradeDaemon(Config(mode='paper',replay_mode=True,replay_dir='fixtures',stop_loss_pct=0.08),base_dir=td)
with d.store._db() as c:
    c.execute(\"INSERT INTO follow_signal(id,dedup_key,symbol,action,status,created_at) VALUES(1,'k','BTCUSDT','OPEN_LONG','approved',datetime('now'))\")
    c.execute(\"INSERT INTO exec_order(client_order_id,account,signal_id,status,filled_qty,avg_price,created_at) VALUES('c1','default',1,'paper_filled',1.0,100.0,datetime('now'))\")
class R: ok=True; rows=[{'symbol':'BTCUSDT','price':90.0,'orderTime':1}]
print('止损触发笔数:',d._check_stop_loss({'order':R()}),'(期望=1)')
with d.store._db() as c:
    print('平仓信号:',[dict(r) for r in c.execute(\"SELECT action,reason FROM follow_signal WHERE action='CLOSE_LONG'\")])
"
```
期望：触发笔数 = 1；平仓信号 reason 含「价格止损」。

## 四、红线

- ⚠️ 本轮**不切 live**，`CT_MODE` 必须保持 `paper`
- ⚠️ 不填/不改任何 API key、secret
- ⚠️ 若验收任一项不符，停止并回报，不要继续往下走
- paper 模式下止损平仓只写 DB，不下真实单——这是预期
