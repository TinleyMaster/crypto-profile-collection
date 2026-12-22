"""催化剂管道逐步追溯（trace）——每一步筛选留痕，便于定位问题与调参。

OPT-CATALYST-ALERT-001 衍生需求（2026-09-15）：
    每个 catalyst/asset 在每一阶段（L1 分类 → G1 分级 → G2 共振 → G6 信号
    → 慢通道 二阶/G3-G5/G7）是「通过」还是「被拦」，都要落痕，含阈值与原因，
    便于定位"哪一步出了问题"、据此调参。

输出两路（任何异常都不影响主流程）：
    1) JSONL 文件  workbench/output/catalyst_trace/YYYY-MM-DD.jsonl（完整审计，可 grep）
    2) stdout：被拦行始终打印；通过行仅在 verbose 时打印（避免全量刷屏）

用法（管道内，模块级即可，无需传参）：
    from catalyst.catalyst_trace import trace_step, reset, summary, set_verbose
    set_verbose(args.verbose)          # 管道入口
    reset()                             # 每轮运行开始前清零统计
    trace_step("G6_signal", catalyst_id=..., asset_id=...,
               passed=False, reason="composite=35 < C阈值40",
               metrics={"composite": 35, "tier": None})
    summary()                           # 结束时打印每步 通过/被拦 统计
"""
from __future__ import annotations

import json
import fcntl
import gzip
import os
import shutil
import threading
from datetime import datetime

_lock = threading.Lock()

# 默认 trace 目录：workbench/output/catalyst_trace/（与 ai_trace 同级）
_TRACE_BASE = os.environ.get(
    "CATALYST_TRACE_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "output", "catalyst_trace"),
)

# 保留策略（2026-12-05 磁盘写满事故）。
# G6 通过行每天 ~130 万条 / ~440MB，单日文件 ~530MB，不清理会无限增长
# （实测 48 天 = 18GB，把 79G 根分区吃到 100%，Postgres 建临时文件
# 直接 DiskFull，连带 long_tail_screen_daily 等任务全部失败）。
# 分两档：最近 N 天保持明文（追溯页要逐行读），更早的压缩为 .jsonl.gz，
# 压缩比实测 15.5%（530MB → 82MB），再早的整份删除。
TRACE_KEEP_DAYS = int(os.environ.get("CATALYST_TRACE_KEEP_DAYS", "7"))
TRACE_ARCHIVE_DAYS = int(os.environ.get("CATALYST_TRACE_ARCHIVE_DAYS", "60"))

# 增量落盘（2026-12-05）：G6 每轮重算都会把同一 (catalyst, asset) 的决策
# 再写一遍，实测单日 120 万行里 97.6% 是 G6，平均每催化剂写 120 次、
# 真正不同的状态只有 9~11 个 —— 97% 的行在说「和上一轮一模一样」。
# 改为：同一状态签名只写第一次，签名变了才再写一条。
# 实测 12-04：541.8MB → 16.1MB（保留 14,797 行，砍掉 98.9%），
# 且每个催化剂仍留 1.3 行，首次决策一个不少。
# 只对 G6 生效：L1/G1/G2 每日量级仅千行，且本来就是「发生了才写」，
# 无条件去重会让上游阶段丢掉重复出现的证据。
TRACE_CHANGE_ONLY = os.environ.get("CATALYST_TRACE_CHANGE_ONLY", "1") != "0"
TRACE_CHANGE_ONLY_STAGES = {
    s.strip() for s in os.environ.get(
        "CATALYST_TRACE_CHANGE_ONLY_STAGES", "G6_signal"
    ).split(",") if s.strip()
}

# 去重状态：(stage, catalyst_id, asset_id) -> (day, 状态签名)。
# 跨轮存活 —— 守护进程常驻，pipeline 只 import 一次，所以模块级字典够用；
# reset() 故意不清它（reset 只清当轮统计）。
_LAST_SIG: dict = {}
_SIG_DAY: str | None = None
_SIG_MAX = 200000  # 防失控：异常输入下宁可清零重记，也不无限涨


def _state_signature(rec: dict) -> tuple:
    """决定「是否需要再写一条」的状态指纹。

    含 reason（阈值数字变了要留痕）；**不含 title** —— 标题占 G6 体积 27%，
    而读取层 trace_enrich_from_db 本来就会按 catalyst_id 回填，重复写纯浪费。
    """
    m = rec.get("metrics") or {}
    return (
        rec.get("passed"), rec.get("reason"),
        tuple((k, m.get(k)) for k in sorted(m)),
    )


def _should_write(rec: dict) -> bool:
    """增量模式：同一 key 签名没变就不写盘。非增量阶段恒返回 True。"""
    global _SIG_DAY
    if not TRACE_CHANGE_ONLY or rec.get("stage") not in TRACE_CHANGE_ONLY_STAGES:
        return True
    day = (rec.get("ts") or "")[:10]
    if day != _SIG_DAY:
        # 跨天清零：否则字典会无限增长，且新一天的首条必须落盘
        _LAST_SIG.clear()
        _SIG_DAY = day
    key = (rec.get("stage"), rec.get("catalyst_id"), rec.get("asset_id"))
    sig = _state_signature(rec)
    if _LAST_SIG.get(key) == sig:
        return False
    if len(_LAST_SIG) >= _SIG_MAX:
        _LAST_SIG.clear()
    _LAST_SIG[key] = sig
    return True

# 每步「通过/被拦」计数（跨 run_* 函数汇总，main() 里 reset / summary）
_STATS: dict[str, dict] = {}
_VERBOSE = False


def set_verbose(v: bool) -> None:
    """控制 stdout：True 时通过行也打印（默认只打印被拦行）。"""
    global _VERBOSE
    _VERBOSE = bool(v)


def reset() -> None:
    """清零分步统计（每轮管道运行开始时调用）。"""
    _STATS.clear()


def _trace_path() -> str:
    day = datetime.now().strftime("%Y-%m-%d")
    try:
        os.makedirs(_TRACE_BASE, exist_ok=True)
    except Exception:
        pass
    return os.path.join(_TRACE_BASE, f"{day}.jsonl")


def _parse_day(name: str):
    """从 2026-12-04.jsonl / .jsonl.gz 取日期；不认识的文件返回 None。"""
    base = name
    if base.endswith(".jsonl.gz"):
        base = base[: -len(".jsonl.gz")]
    elif base.endswith(".jsonl"):
        base = base[: -len(".jsonl")]
    else:
        return None
    try:
        return datetime.strptime(base, "%Y-%m-%d").date()
    except ValueError:
        return None


def prune_trace_files(keep_days: int | None = None,
                      archive_days: int | None = None,
                      today=None) -> dict:
    """按保留策略压缩/删除历史 trace 文件。幂等，可重复调用。

    keep_days    以内：保持明文 .jsonl（追溯页直接读）
    keep~archive 之间：压缩为 .jsonl.gz 后删原文件
    archive_days 以外：整份删除

    返回统计 dict，任何单个文件失败都不影响其余文件与主流程。

    并发：用 .prune.lock 排他锁。守护进程每轮清理与手工跑清理撞在一起时，
    两边会抢同一批文件（一边删完，另一边 FileNotFoundError），
    2026-12-05 首次补跑就是这么产生 8 个错误的。抢不到锁直接返回空统计。
    """
    keep = TRACE_KEEP_DAYS if keep_days is None else int(keep_days)
    archive = TRACE_ARCHIVE_DAYS if archive_days is None else int(archive_days)
    today = today or datetime.now().date()

    stats = {"compressed": 0, "deleted": 0, "freed_bytes": 0, "errors": 0,
             "error_detail": [], "skipped_locked": False}

    lock_fp = None
    try:
        lock_fp = open(os.path.join(_TRACE_BASE, ".prune.lock"), "w")
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        stats["skipped_locked"] = True
        if lock_fp is not None:
            lock_fp.close()
        return stats
    except Exception as ex:  # noqa: BLE001 — 目录不可写时不阻断主流程
        stats["error_detail"].append({"file": _TRACE_BASE,
                                      "error": f"{type(ex).__name__}: {ex}"})
        return stats

    try:
        try:
            names = os.listdir(_TRACE_BASE)
        except Exception as ex:  # noqa: BLE001
            stats["errors"] = 1
            stats["error_detail"].append({"file": _TRACE_BASE,
                                          "error": f"{type(ex).__name__}: {ex}"})
            return stats

        for name in names:
            if name == ".prune.lock":
                continue
            day = _parse_day(name)
            if day is None:
                continue
            path = os.path.join(_TRACE_BASE, name)
            age = (today - day).days
            try:
                if age > archive:
                    size = os.path.getsize(path)
                    os.remove(path)
                    stats["deleted"] += 1
                    stats["freed_bytes"] += size
                elif age > keep and name.endswith(".jsonl"):
                    # 先写 .gz 再删原文件，避免中途失败丢数据。
                    # 同名 .gz 已存在说明上一次跑到一半被打断：可能是半截文件，
                    # 必须重压覆盖，不能因已存在就跳过（跳过=保住半截、丢掉明文）。
                    gz_path = path + ".gz"
                    partial = os.path.exists(gz_path)
                    with open(path, "rb") as src, gzip.open(gz_path, "wb", compresslevel=6) as dst:
                        shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
                    # 压完必须能完整解压才允许删明文，否则宁可留下明文。
                    with gzip.open(gz_path, "rb") as chk:
                        while chk.read(4 * 1024 * 1024):
                            pass
                    size = os.path.getsize(path)
                    os.remove(path)
                    stats["compressed"] += 1
                    stats["freed_bytes"] += max(0, size - os.path.getsize(gz_path))
                    if partial:
                        stats["recompressed"] = stats.get("recompressed", 0) + 1
            except Exception as ex:  # noqa: BLE001 — 单个文件失败不影响其余
                # 2026-12-05：原来只 stats["errors"] += 1，错误原因全丢，事故复盘时
                # 只看到「8 个错误」却查不出是哪几个文件、为什么失败。必须留痕。
                stats["errors"] += 1
                stats["error_detail"].append({"file": name,
                                              "error": f"{type(ex).__name__}: {ex}"})
        return stats
    finally:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        lock_fp.close()


def _safe_json(v):
    """非基础类型统一转 str，保证 json.dumps 不炸。"""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


def trace_step(stage: str, catalyst_id=None, asset_id=None, title=None,
               symbol=None, passed: bool = True, reason: str | None = None,
               metrics: dict | None = None) -> None:
    """写一条逐步追溯记录。

    Args:
        stage:      步骤标识（L1_classify / G1_grade / G2_resonance / G6_signal
                    / SO_second_order / G3G5_recalc）
        catalyst_id: 催化剂 ID
        asset_id:    资产 ID（G2/G6 等资产级步骤）
        title:       催化剂标题（前 80 字展示用；写入时尽量回填，否则追溯页
                     读取时会再按 catalyst_id 从库补全）
        symbol:      资产符号（如 ARB / BTC；资产级步骤写入时回填）
        passed:      True=通过进入下一步；False=在本步被拦下
        reason:      被拦原因（含阈值），如 "composite=35 < C阈值40"
        metrics:     该步关键数值 dict（便于调参），如 {"kind":"noise","base_strength":20}
    """
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "stage": stage,
        "catalyst_id": catalyst_id,
        "asset_id": asset_id,
        "title": (title or "")[:80],
        "symbol": (str(symbol) if symbol is not None else "")[:20],
        "passed": bool(passed),
        "reason": reason,
        "metrics": {k: _safe_json(v) for k, v in (metrics or {}).items()},
    }
    line = json.dumps(rec, ensure_ascii=False)

    # 1) 文件：增量模式下去重（G6 同一状态只写一次），其余阶段照旧全写
    try:
        if _should_write(rec):
            with _lock:
                with open(_trace_path(), "a", encoding="utf-8") as f:
                    f.write(line + "\n")
    except Exception:
        pass

    # 2) 分步计数
    try:
        s = _STATS.setdefault(stage, {"passed": 0, "dropped": 0})
        if rec["passed"]:
            s["passed"] += 1
        else:
            s["dropped"] += 1
    except Exception:
        pass

    # 3) stdout：被拦行始终打印；通过行仅 verbose
    try:
        flag = "✓" if rec["passed"] else "✗"
        head = f"[trace:{stage}] {flag} cat={catalyst_id}"
        if asset_id is not None:
            head += f" asset={asset_id}"
        if rec["symbol"]:
            head += f" [{rec['symbol']}]"
        if rec["title"]:
            head += f" {rec['title']}"
        tail = f" | {reason}" if reason else ""
        m = " ".join(f"{k}={v}" for k, v in rec["metrics"].items())
        if m:
            tail += f" | {m}"
        if not rec["passed"]:
            print(f"  {head}{tail}")
        elif _VERBOSE:
            print(f"  {head}{tail}")
    except Exception:
        pass


def summary() -> None:
    """打印本进程内累计的每步 通过/被拦 统计。"""
    if not _STATS:
        return
    try:
        print("\n── 催化剂逐步追溯统计（trace summary）──")
        print(f"  {'步骤':<20} {'通过':>6} {'被拦':>6}")
        for stage, s in sorted(_STATS.items()):
            print(f"  {stage:<20} {s['passed']:>6} {s['dropped']:>6}")
        print(f"  完整明细见 {_TRACE_BASE}")
    except Exception:
        pass


# =====================================================================
# 追溯页读取/展示辅助（供 workbench/app.py 的 /api/catalyst/trace 使用）
# 纯逻辑集中在此，app.py 只负责 HTTP 层；便于离线单测。
# （审计_催化剂追溯页_可读性_2026-09-29 P0/P1）
# =====================================================================

# 管道阶段顺序（统计卡排序 + 视图分层；与 phase_catalyst_pipeline 写入阶段一致）
TRACE_STAGE_ORDER = [
    "L1_classify", "G1_grade", "G2_resonance", "G6_signal",
    "SO_second_order", "SO_resonance_refresh", "G3G5_recalc",
]

# 字段释义（P1-2）：让非研发读者也能读懂每行指标。前端按 key 渲染 tooltip / 图例，
# 是唯一事实源（勿在模板里另抄一份）。
TRACE_METRIC_LEGEND = {
    "kind": {"label": "事件性质", "desc": "structural=结构性 / event=一次性事件 / noise=噪声（无关联资产或弱信号）"},
    "base_strength": {"label": "基础强度", "desc": "事件本身的强度分（0-100），尚未含共振/基本面加成"},
    "authority": {"label": "信源权威度", "desc": "信源权重分（0-100）"},
    "event_weight": {"label": "事件类型权重", "desc": "按事件类型给定的可交易性权重（0-100）"},
    "scope": {"label": "影响范围", "desc": "影响范围分（0-100）"},
    "tradable": {"label": "可交易", "desc": "是否关联到可交易标的（是/否）"},
    "event_type": {"label": "规则事件类型", "desc": "L1 规则分类得到的事件类型"},
    "resonance_score": {"label": "共振分", "desc": "价格是否已同向反应（0-100，越高越已定价）"},
    "resonance_state": {"label": "共振状态", "desc": "confirmed=价格已定价 / weak=弱反应 / pending=未反应（不进 G6）"},
    "res_state": {"label": "共振状态", "desc": "同 resonance_state（缩写）"},
    "excess_24h": {"label": "24h超额", "desc": "相对 BTC 的 24h 超额涨幅（%）"},
    "vol_z": {"label": "量能Z", "desc": "成交量 z-score，越大越异常放量"},
    "direction": {"label": "方向匹配", "desc": "价格方向与事件方向是否一致"},
    "tier": {"label": "信号档位", "desc": "A/B=可推送 / C=观察 / null=被拦"},
    "composite": {"label": "综合分", "desc": "共振+基本面+技术等加权总分（0-100）"},
    "rr": {"label": "盈亏比", "desc": "（目标-入场）/（入场-止损），低于阈值被拦"},
    "status": {"label": "信号状态", "desc": "open=可动作 / watch=观察 / invalid=无效"},
    "prev_status": {"label": "原状态", "desc": "本轮变化前的信号状态"},
    "mappings": {"label": "二阶映射数", "desc": "展开出的二阶受益资产数量"},
    "persistence": {"label": "持续性", "desc": "structural=持续 / one_off=一次性 / decaying=衰减"},
    "fundamental": {"label": "基本面", "desc": "G4 基本面是否通过"},
    "technical": {"label": "技术面", "desc": "G5 技术面状态：up/range/down"},
}

# 面向用户的术语人话词典（决策台唯一事实源，经 /api/catalyst/overview 下发前端）。
# 与 TRACE_METRIC_LEGEND 分工：前者供审计页研发读字段，后者供决策台翻译枚举值。
USER_DICT_CN = {
    "tier": {"A": "重点关注", "B": "可跟踪", "C": "仅观察"},
    "status": {
        "open": "可动作", "watch": "观察池", "invalid": "已失效",
        "expired": "已过期", "done": "已结束",
    },
    "resonance_state": {
        "confirmed": "价格已充分反应（别追高）",
        "weak": "价格弱反应（可继续跟踪）",
        "pending": "价格尚未反应（未进信号池）",
        "divergent": "价格与事件方向背离（别接飞刀）",
    },
    "technical_state": {"up": "上行", "range": "震荡", "down": "下行"},
    "kind": {
        "structural": "结构性", "event": "一次性事件",
        "sentiment": "情绪面", "noise": "噪声",
    },
    "persistence": {
        "structural": "持续", "one_off": "一次性", "decaying": "衰减",
    },
    "ai_sentiment": {
        "bullish": "利好", "positive": "利好",
        "bearish": "利空", "negative": "利空",
        "neutral": "中性",
    },
}


def trace_stage_rank(stage) -> int:
    """阶段在管道中的序号；未知阶段排最后。"""
    try:
        return TRACE_STAGE_ORDER.index(stage)
    except ValueError:
        return len(TRACE_STAGE_ORDER)


def trace_stage_sort_key(item) -> int:
    """统计卡按管道顺序排序（L1→G1→G2→G6…）。

    修正此前按字母序导致 G1→G2→G6→L1 与副标题管道顺序不一致的观感
    （审计 2026-09-29 P1-1）。
    """
    return trace_stage_rank(item.get("stage"))


def trace_is_key_row(rec) -> bool:
    """「关键决策」行 = 非 G6 通过行。

    G6 每日通过量级数千（默认 ts 倒序会 100% 淹没列表），上游决策阶段
    （L1/G1/G2）与被拦行才是审计要看的精华；故默认视图折叠 G6 通过行
    （审计 2026-09-29 P0-2）。G6 被拦行仍保留（含被拦原因）。
    """
    return not (rec.get("stage") == "G6_signal" and rec.get("passed"))


def trace_derive_pass_reason(rec):
    """给「通过」行生成一句人话原因（审计 2026-09-29 P1-3）。

    通过行原先 reason 恒为空，审计页最需要的「为什么通过」完全缺失。
    已有 reason 或被拦行原样返回；无 metrics 可依据时退化为「通过」。
    """
    if not rec.get("passed") or rec.get("reason"):
        return rec.get("reason")
    stage = rec.get("stage")
    m = rec.get("metrics") or {}
    if stage == "G6_signal":
        parts = []
        if m.get("tier"):
            parts.append(f"档位 {m['tier']}")
        if m.get("composite") is not None:
            parts.append(f"综合分 {m['composite']}")
        if m.get("rr") is not None:
            parts.append(f"盈亏比 {m['rr']}")
        return ("通过进入信号池：" + "，".join(parts)) if parts else "通过"
    if stage == "G2_resonance":
        return f"通过：共振分 {m.get('resonance_score')}（{m.get('resonance_state')}），进入 G6"
    if stage == "G1_grade":
        return f"通过：{m.get('kind') or ''}（基础强度 {m.get('base_strength')}）"
    if stage == "SO_second_order":
        return f"通过：展开 {m.get('mappings')} 个二阶受益资产"
    if stage == "G3G5_recalc":
        return f"通过：tier={m.get('tier')}，综合分 {m.get('composite')}"
    if stage == "SO_resonance_refresh":
        return "通过：状态迁移已回写"
    if stage == "L1_classify":
        return f"通过：规则分类为 {m.get('event_type')}"
    return "通过"


def trace_enrich_from_db(entries, conn) -> list:
    """读取层回填 title / symbol（审计 2026-09-29 P0-1）。

    历史 trace 行（尤其 G6/G2/G3G5 等资产级阶段）写入时未带 catalyst 标题与
    资产符号，页面只能显示裸 ID。这里按 catalyst_id / asset_id 批量从库补全，
    同时让 `q` 标题搜索对历史行也生效（P2-1）。无 DB / 查询失败时保持原样。
    """
    cat_ids = sorted({r.get("catalyst_id") for r in entries
                      if r.get("catalyst_id") is not None})
    asset_ids = sorted({r.get("asset_id") for r in entries
                        if r.get("asset_id") is not None})
    titles = {}
    symbols = {}
    if cat_ids:
        rows = conn.execute(
            "SELECT catalyst_id, COALESCE(NULLIF(title, ''), title_cn, '') AS t "
            "FROM biz.asset_catalyst WHERE catalyst_id = ANY(%s)",
            (list(cat_ids),),
        ).fetchall()
        for cid, t in rows:
            if t:
                titles[cid] = t
    if asset_ids:
        rows = conn.execute(
            "SELECT asset_id, canonical_symbol FROM core.asset WHERE asset_id = ANY(%s)",
            (list(asset_ids),),
        ).fetchall()
        for aid, sym in rows:
            if sym:
                symbols[aid] = sym
    for r in entries:
        if not r.get("title") and titles.get(r.get("catalyst_id")):
            r["title"] = str(titles[r["catalyst_id"]])[:80]
        if not r.get("symbol") and symbols.get(r.get("asset_id")):
            r["symbol"] = str(symbols[r["asset_id"]])
    return entries

