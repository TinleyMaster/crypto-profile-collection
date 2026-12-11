"""
后台任务管理器：用线程池跑各种采集脚本，Web 端只管发指令和查状态。

任务状态和日志持久化到数据库（sys.task / sys.task_log），
支持跨服务共享状态（调度器和 Flask 主应用即使在不同容器也能看到同一批任务）。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psycopg
import psycopg.rows
import psycopg_pool

# Docker 或本地环境判断脚本路径
if os.path.exists("/app/scripts/bin"):
    WORKER_SCRIPTS_DIR = Path("/app/scripts/bin")
else:
    WORKER_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts" / "bin"

MAX_LOG_LINES = 1000
MAX_RUNTIME_HOURS = 12  # 超过此时长的 running 任务视为僵尸，自动标记 failed

# 2026-12-11：TaskManager 启动时清扫「上一进程遗留的 running」。
# 任务子进程以 start_new_session=True 启动，能活过宿主进程重启并被 reparent 到 pid 1；
# 但读 stdout 的线程随旧进程一起消失 ⇒ 日志从此停更，任务行永久停在 running。
# 结果：同名任务被 submit 侧的「已有任务在执行」跳过，直到 90/240min 才被 stuck 收割。
# 实况：contract_addr_hygiene 11:20 提交、12:33 取走、12:37 gunicorn 重启（部署新代码），
# 子进程没来得及起就随 worker 一起消失，14:03 报「stuck: 90分钟无新日志」。
# 沿用 nostart: 前缀（看护已知该前缀=基础设施侧死亡，不据任务侧根因排查）。
ORPHAN_ON_RESTART_ERROR = (
    "nostart: 进程重启中断（读日志线程已消失），启动时清理以解除同名阻塞"
)
# b2_ai_noise_clean_by_asset_auto 等按资产循环的长任务，单轮之间可能数十分钟无日志，
# 但仍正常推进。放宽到 90 分钟，避免误杀大循环任务。
LOG_STUCK_MINUTES = 90  # running 任务超过该时长无新日志，视为卡死，提前收割

# 链上批量快照/回填等长任务单轮可达数小时（ETH 全量实测约 4h），且日志间隙可能
# 远超 90min；统一用 90min 会每轮误杀，形成「永远跑不完」的活锁（2026-09-18 审计）。
# 按任务名/命令匹配长任务，放宽到 240min；12h 硬超时兜底不变。
LONG_TASK_STUCK_MINUTES = 240
LONG_TASK_PATTERNS = (
    "chain_holder", "phase_chain_holder", "backfill", "tokenomics",
    "spa_browser", "b2_ai_noise", "catalyst", "long_tail",
)
_LONG_TASK_REGEX = "(" + "|".join(LONG_TASK_PATTERNS) + ")"

# 收割条件2 的两种错误标签（2026-09-26）：按「取走后有无运行期日志」区分 ——
# `nostart:` 取走后从未真正启动（线程/加载失败，多因 DB 写不可达等基础设施侧原因）；
# `stuck:` 真卡死（有运行期日志但停更）。看护据前缀区分文案，避免把基础设施侧死亡
# 误报成「任务自身跑不完」而指引去排查 LLM 欠费/上游限频。
NOSTART_ERROR = "nostart: 任务被取走后从未真正启动（线程/加载失败或 DB 不可达），已回收"


def _adapt_cmd(cmd: list[str]) -> list[str]:
    """跨环境命令适配（本地/容器共享 sys.task 队列时必需）。

    任务 cmd 由提交方（scheduler / Flask）在本进程环境构造并固化到共享 DB：
    cmd[0]=提交方 sys.executable、脚本=提交方 WORKER_SCRIPTS_DIR 下的绝对路径。
    任何环境的 runner 都可能取走执行（容器 scheduler 提交 → 本地 runner 消费，
    或反向），直接跑另一环境的绝对路径会 FileNotFoundError（实况：容器提交的
    `/usr/local/bin/python -u /app/scripts/bin/xxx.py` 被本地 runner 取走后
    [Errno 2] 失败）。执行前把「当前环境不存在」的解释器换成 sys.executable、
    把绝对路径 .py 脚本映射到本环境 WORKER_SCRIPTS_DIR 同名脚本（存在才替换），
    使任务在两个环境都能被正确消费。
    """
    if not cmd:
        return cmd
    out = list(cmd)
    if os.path.basename(out[0]).startswith("python") and not os.path.exists(out[0]):
        out[0] = sys.executable
    for i, tok in enumerate(out):
        if tok.endswith(".py") and os.path.isabs(tok) and not os.path.exists(tok):
            local = WORKER_SCRIPTS_DIR / Path(tok).name
            if local.exists():
                out[i] = str(local)
    return out


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    """杀掉任务进程及其整个进程组（采集脚本会派生 Playwright 等后代进程）。

    只 kill 直接子进程会留下占用 DB 连接/外部 API 的后代，导致下一轮继续拥塞。
    """
    try:
        if os.name == "posix":
            pgid = os.getpgid(proc.pid)
            # 仅当子进程自成一个进程组时才 killpg，绝不误杀本进程（调度器）所在进程组
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ── 数据库连接池 ────────────────────────────────────────────

_pool: psycopg_pool.ConnectionPool | None = None
_web_pool: psycopg_pool.ConnectionPool | None = None

# 两池共用底层参数（2026-12-11）：容量 / checkout 超时按用途分离。
# lock_timeout=30s：sys.task / task_log 写入被锁时快速失败，
# 避免任务状态/日志写入无限阻塞（2026-09-15 P0 看护误杀同源）
# 2026-09-29 加固：补 statement_timeout / idle_in_transaction / TCP keepalives。
# 根因：catalyst_run_all 日志量大，_run_task 逐行 `_append_log` 同步写库；
# 若某条写入因**远端连接半开**（网络抖动）在协议层挂死，connect_timeout
# 与 lock_timeout 都覆盖不到 ⇒ 该任务的**日志读取线程**永久卡住 ⇒ 子进程
# stdout 管道（64KB）填满 ⇒ 子进程一起冻住，且 90min 阶段超时的
# 「<<< 超时」也写不进去 ⇒ 240min 后被收割为 `stuck: 240分钟无新日志`，
# 12h cron 的 18h 看护阈值随即告警（catalyst_run_all 反复报警的来源）。
# keepalives 让半开连接 ~60s 内报错；statement_timeout 兜底慢语句。
_POOL_KWARGS = {
    "connect_timeout": 30,
    "options": "-c lock_timeout=30000 -c statement_timeout=300000 "
               "-c idle_in_transaction_session_timeout=60000",
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}


def _make_pool(*, max_size: int, timeout: int) -> psycopg_pool.ConnectionPool:
    """按用途创建连接池：底层参数一致，容量与 checkout 超时分离。"""
    from crypto_research.config import get_settings

    settings = get_settings(require_database=True)
    return psycopg_pool.ConnectionPool(
        settings.database_url,
        min_size=0,
        max_size=max_size,
        open=True,
        timeout=timeout,
        kwargs=_POOL_KWARGS,
    )


def _get_pool() -> psycopg_pool.ConnectionPool:
    """后台任务连接池：保守容量，不抢占 DB 配额（沿用原 2 / 30s）。"""
    global _pool
    if _pool is None:
        _pool = _make_pool(max_size=2, timeout=30)
        # 确保 sys  schema 和核心表存在（幂等）
        _ensure_schema_and_tables()
    return _pool


def _get_web_pool() -> psycopg_pool.ConnectionPool:
    """Web 查询专用池（2026-12-11）。

    长窗榜单/图表单次要扫 37~136 万行、占连接数秒；原与后台任务共用 max_size=2
    池时，前端 45s 自动刷 + 手动切换 + 其他页面并发会 checkout 排队超 30s →
    `couldn't get a connection after 30000.00 msec`，失败的是整个榜单接口。
    隔离后 Web 池容量 8 / 超时 60s，后台任务池保持 2 / 30s 不受影响。
    """
    global _web_pool
    if _web_pool is None:
        _web_pool = _make_pool(max_size=8, timeout=60)
    return _web_pool


def _ensure_schema_and_tables() -> None:
    """启动时确保 sys schema 及相关表存在，避免部署遗漏导致 ImportError/运行时崩溃。"""
    try:
        with _pool.connection() as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS sys")
            # async_task_state 表（轻量异步任务状态）
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sys.async_task_state (
                    task_type       VARCHAR(50) NOT NULL,
                    entity_key      VARCHAR(200) NOT NULL,
                    status          VARCHAR(20) NOT NULL DEFAULT 'idle',
                    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
                    started_at      TIMESTAMPTZ,
                    finished_at     TIMESTAMPTZ,
                    error           TEXT,
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (task_type, entity_key)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_async_task_state_status "
                "ON sys.async_task_state(status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_async_task_state_task_type "
                "ON sys.async_task_state(task_type)"
            )
            conn.commit()
    except Exception:
        # 建表失败不致命（可能是权限问题或已存在），运行时再报错
        pass


@contextmanager
def _get_db():
    """后台任务取连接，自动 commit/rollback。"""
    with _get_pool().connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


@contextmanager
def _get_web_db():
    """Web API 取连接（独立池，自动 commit/rollback）。"""
    with _get_web_pool().connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# ── 时间戳转换 ──────────────────────────────────────────────

def _to_ts(val) -> Optional[datetime]:
    """把 epoch 秒转成 datetime，None 透传。"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(val, tz=timezone.utc)
    return val


def _from_ts(val) -> Optional[float]:
    """把 datetime 转成 epoch 秒，None 透传。"""
    if val is None:
        return None
    return val.timestamp()


def _json_default(obj):
    """json.dumps 的兜底编码器：把 psycopg 返回的 Decimal / 时间类型转成 JSON 原生值。

    背景（2026-12-11）：submit_func_task 的返回值原样塞进 task["stats"]["result"]，
    而研究结论等结果里带 Numeric 列读出的 Decimal。旧代码 `json.dumps(stats)`
    在 line 343 抛 `TypeError: Object of type Decimal is not JSON serializable`，
    而此时任务已打印「执行完成」→ 状态更新失败、永远停在 running。
    实测 asset 1434 的「生成研究结论」卡 10 分钟即此因。
    """
    from decimal import Decimal as _Decimal
    if isinstance(obj, _Decimal):
        return float(obj)
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    return str(obj)


# ── 状态读写（数据库版）────────────────────────────────────

def _row_to_task(row: dict) -> dict:
    """把数据库行转成原 task dict 格式（时间戳转 epoch 秒）。"""
    return {
        "task_id": row["task_id"],
        "name": row["name"],
        "status": row["status"],
        "cmd": list(row["cmd"]) if row["cmd"] else [],
        "started_at": _from_ts(row["started_at"]),
        "ended_at": _from_ts(row["ended_at"]),
        "stats": dict(row["stats"]) if row["stats"] else {},
        "error": row["error"],
    }


def _load_task(task_id: str) -> Optional[dict]:
    """读取单个任务，返回 dict（字段名与原 JSON 结构一致）。"""
    with _get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT task_id, name, status, cmd, started_at, ended_at, stats, error "
                "FROM sys.task WHERE task_id = %s",
                (task_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return _row_to_task(dict(row))


def _load_all_tasks() -> dict:
    """读取所有任务，返回 {tasks: {...}, pending: [...]} 结构（兼容旧接口）。"""
    with _get_db() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(
                "SELECT task_id, name, status, cmd, started_at, ended_at, stats, error "
                "FROM sys.task ORDER BY started_at DESC"
            )
            rows = cur.fetchall()

    tasks = {}
    pending = []
    for row in rows:
        t = _row_to_task(dict(row))
        tasks[t["task_id"]] = t
        if t["status"] == "pending":
            pending.append(t["task_id"])
    # pending 队列按提交时间正序（FIFO）
    pending.sort(key=lambda tid: tasks[tid].get("started_at") or 0)
    return {"tasks": tasks, "pending": pending}


def _insert_task(task: dict) -> None:
    """插入一条新任务。"""
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sys.task (task_id, name, status, cmd, started_at, ended_at, stats, error, category)
                VALUES (%s, %s, %s, %s::text[], %s, %s, %s::jsonb, %s, %s)
                """,
                (
                    task["task_id"],
                    task["name"],
                    task["status"],
                    task.get("cmd") or [],
                    _to_ts(task.get("started_at")),
                    _to_ts(task.get("ended_at")),
                    json.dumps(task.get("stats") or {}, default=_json_default),
                    task.get("error"),
                    task.get("category", "core"),
                ),
            )


def _update_task(task_id: str, **fields) -> None:
    """更新任务字段。只传需要更新的字段。"""
    if not fields:
        return
    sets = []
    params = []
    for key, val in fields.items():
        if key == "stats":
            sets.append("stats = %s::jsonb")
            params.append(json.dumps(val or {}, default=_json_default))
        elif key == "cmd":
            sets.append("cmd = %s::text[]")
            params.append(val or [])
        elif key in ("started_at", "ended_at"):
            sets.append(f"{key} = %s")
            params.append(_to_ts(val))
        else:
            sets.append(f"{key} = %s")
            params.append(val)
    sets.append("updated_at = NOW()")
    params.append(task_id)
    sql = f"UPDATE sys.task SET {', '.join(sets)} WHERE task_id = %s"
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)


def _append_log(task_id: str, line: str) -> None:
    """追加一行日志到数据库。"""
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sys.task_log (task_id, line_no, content)
                VALUES (
                    %s,
                    COALESCE((SELECT MAX(line_no) FROM sys.task_log WHERE task_id = %s), 0) + 1,
                    %s
                )
                """,
                (task_id, task_id, line),
            )


# 日志写库硬超时（2026-10-03）：防「写挂死 → 读取线程卡 → stdout 管道满 → 批量冻住」。
# 5335bfc 只兜住了「写失败（抛错）」，但 pool checkout/连接半开**挂死**时 _append_log
# 会无限阻塞——读取线程照样卡死，子进程 stdout 管道（64KB）填满后批量冻在 print 上，
# 表现就是 chain_holder_snapshot 反复「中途 240min 无日志」（10-03 bsc 在 [993/1200] 冻结）。
_log_inflight: dict[str, bool] = {}
_log_inflight_lock = threading.Lock()
LOG_WRITE_TIMEOUT_SEC = float(os.getenv("LOG_WRITE_TIMEOUT_SEC", "10") or 10)


def _safe_append_log(task_id: str, line: str, state: dict | None = None) -> bool:
    """写一行日志但**绝不抛出**且**绝不阻塞读取线程**（2026-09-29 + 2026-10-03 加固）。

    读取线程与子进程 stdout 是「生产者-消费者」：读取线程一旦因单行写失败/挂死而停，
    子进程写 stdout 的管道（64KB）会被填满，进而**冻结子进程本身**。
    这里把每次写库放进独立线程 + `join(LOG_WRITE_TIMEOUT_SEC)` 硬超时：正常时快速返回；
    挂死时放弃本轮（线程后台自愈），并把该 task 标记为「写进行中」，后续行直接跳过
    直到超时线程结束——保证读取线程每行最多等 10s，管道永不填满。
    返回是否写入成功；`state` 传入时累计 `log_failures` / `log_skips`。
    """
    with _log_inflight_lock:
        if _log_inflight.get(task_id):
            # 上一个写还没结束（挂死中）：跳过本行，读取线程立即继续
            if state is not None:
                state["log_skips"] = state.get("log_skips", 0) + 1
            return False
        _log_inflight[task_id] = True

    result: dict = {}

    def _do_write() -> None:
        try:
            _append_log(task_id, line)
            result["ok"] = True
        except Exception as e:  # noqa: BLE001
            result["err"] = e
        finally:
            with _log_inflight_lock:
                _log_inflight[task_id] = False

    t = threading.Thread(target=_do_write, name=f"logw-{task_id}", daemon=True)
    t.start()
    t.join(timeout=LOG_WRITE_TIMEOUT_SEC)

    if t.is_alive():
        # 写库挂死（超时）：放弃本轮，写线程后台自愈（池内 statement_timeout 兜底）。
        if state is not None:
            state["log_failures"] = state.get("log_failures", 0) + 1
            if state["log_failures"] <= 3:
                print(f"[TaskManager] {task_id} 日志写库挂起超时 "
                      f"(#{state['log_failures']})，跳过该行以保读取线程不死",
                      file=sys.stderr)
        return False
    if result.get("err"):
        e = result["err"]
        if state is not None:
            state["log_failures"] = state.get("log_failures", 0) + 1
            if state["log_failures"] <= 3:
                print(f"[TaskManager] {task_id} 日志写入失败 "
                      f"(#{state['log_failures']}): {type(e).__name__}: {e}",
                      file=sys.stderr)
        return False
    return True


def _read_log(task_id: str, limit: int = 200) -> list[str]:
    """读日志最后 N 行（正序返回）。"""
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT content FROM (
                    SELECT content, line_no FROM sys.task_log
                    WHERE task_id = %s
                    ORDER BY line_no DESC
                    LIMIT %s
                ) sub
                ORDER BY line_no ASC
                """,
                (task_id, limit),
            )
            return [row[0] for row in cur.fetchall()]


def _task_exists(task_id: str) -> bool:
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM sys.task WHERE task_id = %s", (task_id,))
            return cur.fetchone() is not None


# ── 兼容旧接口的占位（scheduler.py 可能 import 这些）──────
# 保留 STATE_FILE / LOG_DIR / _lock / _load_state / _save_state
# 但内部改为数据库实现，scheduler.py 无需改动即可工作

STATE_FILE = "sys.task (database)"
LOG_DIR = "sys.task_log (database)"


class _NoopLock:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass


def _lock():
    """数据库版不再需要文件锁（行级锁由 DB 处理），返回空锁兼容旧调用。"""
    return _NoopLock()


def _load_state() -> dict:
    """兼容旧接口：返回 {tasks, pending} 结构。"""
    return _load_all_tasks()


def _save_state(state: dict) -> None:
    """兼容旧接口：把整个 state 写回数据库（增量 upsert）。

    注意：旧代码通过 _load_state → 修改 dict → _save_state 的模式工作，
    这里做全量比对，只 upsert 有变化的任务。删除操作不处理（任务只追加不删除）。
    """
    for task_id, task in state["tasks"].items():
        existing = _load_task(task_id)
        if existing is None:
            _insert_task(task)
        else:
            # 比较关键字段，有变化才更新
            changed = {}
            for key in ("name", "status", "cmd", "started_at", "ended_at", "stats", "error"):
                if task.get(key) != existing.get(key):
                    changed[key] = task.get(key)
            if changed:
                _update_task(task_id, **changed)


# ── 类别并发配置 ──────────────────────────────────────────────
# chain: 链上重任务（易卡死/耗时数小时），限1槽防垄断
# core:  核心业务（催化剂/早报/采集），保底可用
# monitor: 监控类（低优先级，仅空闲时跑）
# 2026-09-15: core 从 2 → 4（配合全局 max_concurrent=4），让采集类任务可真正并行
CATEGORY_MAX = {"chain": 1, "core": 4, "monitor": 1}


# ── TaskManager ─────────────────────────────────────────────

class TaskManager:
    def __init__(self, max_concurrent: int = 2):
        self._max_concurrent = max_concurrent
        self._local_procs: dict[str, subprocess.Popen] = {}
        self._stop_flag = False
        self._sweep_orphaned_running()
        self._thread = threading.Thread(target=self._runner_loop, daemon=True)
        self._thread.start()

    def _sweep_orphaned_running(self) -> None:
        """启动即收掉上一进程遗留的 running 行（2026-12-11）。

        安全性前提：gunicorn 以 --workers 1 运行，TaskManager 仅在 app.py 模块级
        实例化一次；runner 循环也是本进程内的线程。故**此刻表内所有 running 行
        必然属于已退出的旧进程**，不存在「另一个活着的 runner 正在跑它」的情况。

        只清扫、不补跑：下一轮 cron 会自然重试；看护看到 nostart: 前缀也不会
        误导排障方向。
        """
        try:
            with _get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE sys.task
                        SET status = 'failed', ended_at = NOW(), updated_at = NOW(),
                            error = %s
                        WHERE status = 'running'
                        RETURNING task_id, name
                        """,
                        (ORPHAN_ON_RESTART_ERROR,),
                    )
                    rows = cur.fetchall()
            for tid, nm in rows:
                print(f"[TaskManager] 启动清扫遗留 running: {tid} {nm[:40]}",
                      file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            # 清扫失败不能阻止服务启动：任务侧只是晚一点被 stuck 收割
            print(f"[TaskManager] 启动清扫失败（不阻断启动）: {e}", file=sys.stderr)

    # ── 公共 API ──

    def submit_task(self, name: str, cmd: list[str], category: str = "core") -> str:
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "task_id": task_id,
            "name": name,
            "status": "pending",
            "cmd": cmd,
            "started_at": now,
            "ended_at": None,
            "stats": {},
            "error": None,
            "category": category,
        }
        _insert_task(task)
        # 提交后立刻写一条启动日志，确认任务注册成功
        _append_log(task_id, f"[TASK] 任务已提交: {name}")
        _append_log(task_id, f"[TASK] CMD: {' '.join(cmd)}")
        return task_id

    def submit_func_task(self, name: str, func, category: str = "core") -> str:
        """提交一个 Python 可调用任务（后台线程执行 + 实时日志流），返回 task_id。

        func 签名为 func(log) -> dict：
          - log(line): 写一行日志到该任务的日志；
          - 返回的 dict 作为最终结果存入 task["stats"]["result"]。
        """
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "task_id": task_id,
            "name": name,
            "status": "pending",
            "cmd": [],
            "started_at": now,
            "ended_at": None,
            "stats": {},
            "error": None,
            "category": category,
        }
        _insert_task(task)
        _append_log(task_id, f"[TASK] 任务已提交: {name}")
        threading.Thread(
            target=self._run_func_task, args=(task_id, func), daemon=True
        ).start()
        return task_id

    def get_task_result(self, task_id: str):
        """读取函数式任务（submit_func_task）的最终结果，无结果返回 None。"""
        task = _load_task(task_id)
        if not task:
            return None
        stats = task.get("stats") or {}
        return stats.get("result")

    def _run_func_task(self, task_id: str, func) -> None:
        _update_task(task_id, status="running", started_at=time.time())

        def log(line: str) -> None:
            _append_log(task_id, str(line))

        name = getattr(func, "__name__", "任务")
        _append_log(task_id, f"[TASK] 开始执行: {name}")
        try:
            result = func(log)
        except Exception as e:
            _append_log(task_id, f"[ERROR] {str(e)[:200]}")
            _update_task(
                task_id,
                ended_at=time.time(),
                status="failed",
                error=str(e)[:200],
            )
            return

        _append_log(task_id, "[TASK] 执行完成")
        task = _load_task(task_id)
        if task:
            stats = task.get("stats") or {}
            if isinstance(result, dict):
                stats["result"] = result
            _update_task(
                task_id,
                ended_at=time.time(),
                status="done",
                stats=stats,
            )

    def stop_task(self, task_id: str) -> bool:
        task = _load_task(task_id)
        if not task:
            return False
        if task["status"] in ("done", "failed", "stopped"):
            return False
        _update_task(task_id, status="stopped", ended_at=time.time())

        # 如果是本进程启动的，杀掉进程
        proc = self._local_procs.get(task_id)
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        return True

    def list_tasks(self, limit: int = 20) -> list[dict]:
        state = _load_all_tasks()
        items = list(state["tasks"].values())
        # 排序：running > pending > done/failed/stopped，同状态按时间倒序
        status_order = {"running": 0, "pending": 1, "done": 2, "failed": 3, "stopped": 4}
        items.sort(key=lambda t: (
            status_order.get(t.get("status"), 9),
            -(t.get("started_at") or 0)
        ))
        return [self._serialize(t) for t in items[:limit]]

    def get_task(self, task_id: str) -> Optional[dict]:
        task = _load_task(task_id)
        if not task:
            return None
        return self._serialize(task)

    def get_task_log(self, task_id: str, limit: int = 200) -> Optional[list[str]]:
        if not _task_exists(task_id):
            return None
        return _read_log(task_id, limit)

    def running_count(self) -> int:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM sys.task WHERE status = 'running'")
                row = cur.fetchone()
                return row[0] if row else 0

    # ── 内部 ──

    def _serialize(self, task: dict) -> dict:
        started = task.get("started_at")
        ended = task.get("ended_at")
        return {
            "task_id": task["task_id"],
            "name": task["name"],
            "status": task["status"],
            "started_at": started,
            "ended_at": ended,
            "elapsed_sec": (
                round((ended or time.time()) - started, 1)
                if started else None
            ),
            "last_log": "",
            "stats": task.get("stats", {}),
            "error": task.get("error"),
        }

    def _runner_loop(self):
        last_reap = 0.0
        while not self._stop_flag:
            task_id = None
            # 原子地取一个 pending 任务：用 SELECT ... FOR UPDATE SKIP LOCKED
            try:
                # 每 60 秒收割一次僵尸任务（超过 MAX_RUNTIME_HOURS 的 running 任务）
                now = time.time()
                if now - last_reap > 60:
                    last_reap = now
                    self._reap_zombie_tasks()

                with _get_db() as conn:
                    with conn.cursor() as cur:
                        # 按类别统计 running 数
                        cur.execute(
                            """
                            SELECT category, COUNT(*) FROM sys.task
                            WHERE status = 'running' GROUP BY category
                            """
                        )
                        running_by_cat = {row[0]: row[1] for row in cur.fetchall()}
                        total_running = sum(running_by_cat.values())

                        if total_running < self._max_concurrent:
                            # 候选必须限定在「有空闲槽位的 category」内（2026-09-26 修复）：
                            # 原查询先按 (monitor 最后, started_at) 取 LIMIT 5，再在 Python 侧
                            # 按 CATEGORY_MAX 逐个筛。当**非 monitor 的 pending ≥5 且其 category
                            # 已满**时，候选窗口被同类任务占满 ⇒ monitor 任务根本不进入候选，
                            # 即使它的槽位空闲也被**永久饿死**（实况：scan_freshness_watchdog
                            # 09-24 core 满 4/4 期间干等 73min、09-26 干等 323min）。
                            # 未知/NULL category 仍按默认上限 2 放行，与下方 Python 侧
                            # CATEGORY_MAX.get(cat, 2) 语义保持一致（该判断继续作为安全网）。
                            known_cats = list(CATEGORY_MAX)
                            free_cats = [
                                c for c in known_cats
                                if running_by_cat.get(c, 0) < CATEGORY_MAX[c]
                            ]
                            # 优先取非 monitor 任务（与旧行为兼容）
                            cur.execute(
                                """
                                SELECT task_id, category FROM sys.task
                                WHERE status = 'pending'
                                  AND (category = ANY(%s) OR category IS NULL
                                       OR category <> ALL(%s))
                                ORDER BY
                                    (CASE WHEN name ILIKE '%%monitor%%' THEN 1 ELSE 0 END),
                                    started_at ASC
                                LIMIT 5
                                FOR UPDATE SKIP LOCKED
                                """,
                                (free_cats, known_cats),
                            )
                            candidates = cur.fetchall()
                            # 从候选中选一个 category 未满的
                            for row in candidates:
                                cid, cat = row[0], row[1]
                                cat_max = CATEGORY_MAX.get(cat, 2)
                                if running_by_cat.get(cat, 0) < cat_max:
                                    task_id = cid
                                    cur.execute(
                                        "UPDATE sys.task SET status = 'running', started_at = NOW(), updated_at = NOW() WHERE task_id = %s",
                                        (cid,),
                                    )
                                    break
            except Exception as e:
                print(f"[TaskManager] runner_loop error: {e}", file=sys.stderr)
                time.sleep(5)
                continue

            if task_id:
                threading.Thread(target=self._run_task, args=(task_id,), daemon=True).start()
                continue

            time.sleep(1)

    def _reap_zombie_tasks(self) -> None:
        """收割僵尸任务，两个条件满足其一即触发：
        1. 运行时长超过 MAX_RUNTIME_HOURS（硬超时）
        2. 自任务**真正开始运行**（started_at，即 runner 取走时刻）起，最近
           LOG_STUCK_MINUTES 分钟无新日志（卡死检测，需已运行至少 10 分钟；
           零日志任务同样计入，视为「无新日志」）
        条件2 按「取走后有无运行期日志」分两种错误标签：无 ⇒ `nostart:`（从未
        真正启动）；有 ⇒ `stuck:`（真卡死）。看护据前缀区分文案（2026-09-26）。
        """
        reaped: list[str] = []
        try:
            with _get_db() as conn:
                with conn.cursor() as cur:
                    # 条件1：超 12h 硬超时
                    cur.execute(
                        """
                        UPDATE sys.task
                        SET status = 'failed',
                            ended_at = NOW(),
                            error = %s,
                            updated_at = NOW()
                        WHERE status = 'running'
                          AND started_at < NOW() - (%s || ' hours')::interval
                        RETURNING task_id
                        """,
                        (f"timeout: 运行超过 {MAX_RUNTIME_HOURS}h 自动终止",
                         str(MAX_RUNTIME_HOURS)),
                    )
                    count_timeout = cur.rowcount
                    reaped.extend(row[0] for row in cur.fetchall())

                    # 条件2：自 started_at 起无新日志超过阈值（长任务 240min / 普通 90min）
                    # 且已运行至少 10min（卡死）
                    # ① COALESCE 兜底（2026-09-26）：零日志任务的 MAX(created_at) 为 NULL，
                    #    原式 NULL < interval 恒为 NULL ⇒ 永不成立，零日志僵尸只能干等 12h
                    #    硬超时（实况：3 个 0 日志 running 任务把同名整点任务的提交堵死）。
                    #    补成 epoch 后，零日志任务在「已运行满 10min」时即被收割。
                    # ② `l.created_at >= t.started_at`（2026-09-26 补修）：submit_scheduled_task
                    #    会在**提交时**先写 2 条日志（[TASK] 调度触发 / [TASK] CMD），而 runner
                    #    取走任务时会把 started_at 覆盖为取走时刻。若不与 started_at 对齐，
                    #    就会拿「提交时日志」的年龄去度量「运行期是否卡死」，语义错位：
                    #    任务排队很久后刚被取走，判据即因陈旧的提交时日志成立（申报的
                    #    cmc_quote_snapshot 即排队 260min 后被取走，2 条日志停在 16:16）。
                    #    对齐后只统计运行期日志：有 post-start 日志者的真卡死照常命中；
                    #    无 post-start 日志者（线程静默死亡，如 _load_task 抛错）由
                    #    COALESCE 兜底立即命中 —— 二者语义清晰（近 3 天 9 例属后者）。
                    # ③ 错误标签分流（2026-09-26）：命中者再按「取走后有无运行期日志」
                    #    分 `nostart:` / `stuck:`，供看护出准确文案（原先一律写 stuck:，
                    #    使基础设施侧静默死亡被当成「任务自身跑不完」）。
                    cur.execute(
                        """
                        UPDATE sys.task t
                        SET status = 'failed',
                            ended_at = NOW(),
                            error = CASE
                                        WHEN NOT EXISTS (
                                            SELECT 1 FROM sys.task_log l
                                            WHERE l.task_id = t.task_id
                                              AND l.created_at >= t.started_at
                                        )
                                        THEN %s
                                        ELSE 'stuck: ' || (CASE WHEN t.name ~* %s OR t.cmd::text ~* %s
                                                                THEN %s ELSE %s END)
                                             || '分钟无新日志，疑似卡死'
                                    END,
                            updated_at = NOW()
                        WHERE t.status = 'running'
                          AND t.started_at < NOW() - '10 minutes'::interval
                          AND COALESCE(
                                  (SELECT MAX(l.created_at)
                                   FROM sys.task_log l
                                   WHERE l.task_id = t.task_id
                                     AND l.created_at >= t.started_at),
                                  'epoch'::timestamptz
                              ) < NOW() - (
                              CASE WHEN t.name ~* %s OR t.cmd::text ~* %s
                                   THEN %s ELSE %s END || ' minutes'
                          )::interval
                        RETURNING t.task_id, t.error LIKE 'nostart:%%'
                        """,
                        (NOSTART_ERROR,
                         _LONG_TASK_REGEX, _LONG_TASK_REGEX,
                         str(LONG_TASK_STUCK_MINUTES), str(LOG_STUCK_MINUTES),
                         _LONG_TASK_REGEX, _LONG_TASK_REGEX,
                         str(LONG_TASK_STUCK_MINUTES), str(LOG_STUCK_MINUTES)),
                    )
                    count_stuck = cur.rowcount
                    stuck_rows = cur.fetchall()
                    reaped.extend(row[0] for row in stuck_rows)
                    count_nostart = sum(1 for row in stuck_rows if row[1])

                    total = count_timeout + count_stuck
                    if total > 0:
                        print(f"[TaskManager] 收割 {total} 个僵尸任务 "
                              f"(超时={count_timeout}, "
                              f"卡死={count_stuck - count_nostart}, "
                              f"未启动={count_nostart})",
                              file=sys.stderr)
        except Exception as e:
            print(f"[TaskManager] reap_zombie error: {e}", file=sys.stderr)
            return

        # 收割后必须真正杀掉底层进程：否则僵尸子进程继续运行，
        # 会一直占用 DB 连接、持续打外部 API（此前只改了 DB 状态没杀进程）
        for tid in reaped:
            proc = self._local_procs.get(tid)
            if proc:
                try:
                    _kill_proc_tree(proc)
                except Exception:
                    pass

    def _run_task(self, task_id: str):
        env = {
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        }

        try:
            # 任务加载与命令解析必须在 try 内（2026-09-26）：原先置于 try 之外，
            # DB 瞬时不可达时 _load_task 抛错 ⇒ daemon 线程静默死亡，任务停留
            # running 且只剩提交时那 2 条日志（无「[TASK] 开始执行」行），直到被
            # 收割器判为 stuck:（近 3 天 9 例，含 cmc_quote_snapshot；并因看护
            # blocked_by 命中该 stuck: 而拒绝补跑，导致 31.6h 停滞）。放进 try 后
            # 失败会被记日志并立即置 failed，错误串不以 stuck:/timeout: 开头，
            # 看护不再误拦补跑。
            task = _load_task(task_id)
            if not task:
                return
            cmd = list(task["cmd"])
            adapted = _adapt_cmd(cmd)
            if adapted != cmd:
                _safe_append_log(
                    task_id,
                    f"[TASK] 跨环境路径适配: {' '.join(adapted)}",
                    {"log_failures": 0},
                )
                cmd = adapted

            _append_log(task_id, f"[TASK] 开始执行，cwd={WORKER_SCRIPTS_DIR.parent}")
            proc = subprocess.Popen(
                cmd,
                cwd=str(WORKER_SCRIPTS_DIR.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                env=env,
                bufsize=0,
                # 独立进程组：收割僵尸任务时可连同后代进程一起 killpg，避免残留
                **(dict(start_new_session=True) if os.name == "posix" else {}),
            )
            self._local_procs[task_id] = proc

            assert proc.stdout
            log_state = {"log_failures": 0}
            for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                # 逐行兜底：写库失败不中断读取（否则管道填满会冻住子进程，
                # 见 _safe_append_log 注释；2026-09-29 修 catalyst 周期性 stuck）
                _safe_append_log(task_id, line, log_state)
                try:
                    self._try_parse_stats(task_id, line)
                except Exception as e:  # noqa: BLE001
                    print(f"[TaskManager] {task_id} stats 解析失败: {e}", file=sys.stderr)

            proc.wait()
            returncode = proc.returncode
            self._local_procs.pop(task_id, None)
            if log_state["log_failures"]:
                _safe_append_log(
                    task_id,
                    f"[WARN] 运行期有 {log_state['log_failures']} 行日志写入失败（DB 抖动），"
                    f"日志可能不完整")

            # 重新读取确认状态（可能被 stop 收割器改过）
            task = _load_task(task_id)
            if not task:
                return
            # 已被收割（超时/卡死）或手动停止的任务不再覆盖状态与错误信息，
            # 否则会把 "stuck: 90分钟无新日志" 覆盖成 "exit code -9"
            if task["status"] in ("stopped", "failed", "done"):
                return
            _update_task(
                task_id,
                ended_at=time.time(),
                status="done" if returncode == 0 else "failed",
                error=None if returncode == 0 else f"exit code {returncode}",
            )

        except Exception as e:
            self._local_procs.pop(task_id, None)
            # 上报本身也必须兜底：若 DB 仍不可达，_append_log/_update_task 会再次
            # 抛错，线程照样静默死亡、任务停留 running（回到旧 bug）。至少落 stderr。
            try:
                _append_log(task_id, f"[ERROR] {str(e)[:200]}")
                _update_task(
                    task_id,
                    ended_at=time.time(),
                    status="failed",
                    error=str(e)[:200],
                )
            except Exception as e2:
                print(f"[TaskManager] _run_task 失败上报失败 {task_id}: {e} / {e2}",
                      file=sys.stderr)

    def _try_parse_stats(self, task_id: str, line: str):
        stripped = line.strip()
        stats = {}

        # JSON 行
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                data = json.loads(stripped)
                if isinstance(data, dict):
                    stats = data
            except Exception:
                pass

        # 进度行
        if not stats and stripped.startswith("[") and "]" in stripped:
            try:
                parts = stripped.split("|")
                left = parts[0]
                pct = ""
                for token in left.split():
                    if "%" in token:
                        cleaned = token.replace("%", "").replace("[", "").replace("]", "")
                        if cleaned.isdigit():
                            pct = token
                            break
                if pct:
                    stats["progress_pct"] = pct
                for token in left.split():
                    if token.startswith("OK:"):
                        stats["ok"] = token.split(":")[1]
                    elif token.startswith("FAIL:"):
                        stats["fail"] = token.split(":")[1]
                    elif token.startswith("+") and "docs" in token:
                        stats["discovered"] = token.split("+")[1].split()[0]
            except Exception:
                pass

        if stats:
            task = _load_task(task_id)
            if task:
                cur_stats = task.get("stats") or {}
                cur_stats.update(stats)
                _update_task(task_id, stats=cur_stats)


# ═══════════════════════════════════════════════════════════
#  AsyncTaskState：轻量级异步任务状态持久化
#  基于 sys.async_task_state 表，替代原 task_state/*.json 方案
# ═══════════════════════════════════════════════════════════

class AsyncTaskState:
    """按 (task_type, entity_key) 唯一标识的异步任务状态管理器。

    特性：
    - 原子 try_start（行级锁 + INSERT ON CONFLICT），幂等去重
    - payload 为 JSONB，存任意结果/进度数据
    - 状态：idle / running / done / failed
    """

    def __init__(self, task_type: str, entity_key: str):
        self.task_type = task_type
        self.entity_key = str(entity_key)

    # ── 读写 ────────────────────────────────────────────────

    def get(self) -> dict:
        """读取当前状态行，不存在则返回默认 idle。"""
        with _get_db() as conn:
            row = conn.execute(
                "SELECT status, payload, started_at, finished_at, error "
                "FROM sys.async_task_state "
                "WHERE task_type = %s AND entity_key = %s",
                (self.task_type, self.entity_key),
            ).fetchone()
        if row is None:
            return {"status": "idle", "payload": {}, "started_at": None,
                    "finished_at": None, "error": None}
        return {
            "status": row["status"],
            "payload": row["payload"] if row["payload"] is not None else {},
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error": row["error"],
        }

    def try_start(self, payload: dict | None = None) -> bool:
        """原子尝试启动任务。

        - idle 或不存在 → 设为 running，返回 True
        - 已 running → 返回 False（避免重复启动）
        - done/failed → 也允许重新启动（覆盖历史结果）
        """
        payload = payload or {}
        with _get_db() as conn:
            # 用 INSERT ... ON CONFLICT 保证原子性
            result = conn.execute(
                """
                INSERT INTO sys.async_task_state (task_type, entity_key, status, payload, started_at)
                VALUES (%s, %s, 'running', %s::jsonb, NOW())
                ON CONFLICT (task_type, entity_key) DO UPDATE
                  SET status = 'running',
                      payload = EXCLUDED.payload,
                      started_at = NOW(),
                      finished_at = NULL,
                      error = NULL,
                      updated_at = NOW()
                  WHERE sys.async_task_state.status NOT IN ('running')
                RETURNING status
                """,
                (self.task_type, self.entity_key, json.dumps(payload)),
            ).fetchone()
        # 如果返回了行，说明成功置为 running；否则已经是 running
        return result is not None

    def set_done(self, payload: dict | None = None) -> None:
        """标记任务完成。"""
        payload = payload or {}
        with _get_db() as conn:
            conn.execute(
                """
                UPDATE sys.async_task_state
                SET status = 'done',
                    payload = %s::jsonb,
                    finished_at = NOW(),
                    updated_at = NOW()
                WHERE task_type = %s AND entity_key = %s
                """,
                (json.dumps(payload), self.task_type, self.entity_key),
            )

    def set_failed(self, error: str, payload: dict | None = None) -> None:
        """标记任务失败。"""
        payload = payload or {}
        with _get_db() as conn:
            conn.execute(
                """
                UPDATE sys.async_task_state
                SET status = 'failed',
                    payload = %s::jsonb,
                    error = %s,
                    finished_at = NOW(),
                    updated_at = NOW()
                WHERE task_type = %s AND entity_key = %s
                """,
                (json.dumps(payload), error, self.task_type, self.entity_key),
            )

    def update_payload(self, **fields) -> None:
        """增量更新 payload 字段（仅 running 状态下有效）。"""
        with _get_db() as conn:
            conn.execute(
                """
                UPDATE sys.async_task_state
                SET payload = payload || %s::jsonb,
                    updated_at = NOW()
                WHERE task_type = %s AND entity_key = %s
                """,
                (json.dumps(fields), self.task_type, self.entity_key),
            )
