"""主循环：L1 取数 → L2 状态机 → L3 决策 → L4 执行 → L5 健康监控。

用法：
  python daemon.py --once          # 跑一轮（paper 默认）
  python daemon.py --loop          # 常驻轮询（supervisor 用）
  python daemon.py --replay        # 离线回放 fixtures/*.json，不发网络
  python daemon.py --health        # 只输出双时钟健康状态（watchdog 用）

安全：默认 paper；live 需显式 CT_MODE=live + 凭证，且本程序不打印密钥。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import Config  # noqa: E402
from config import _int  # noqa: E402  # 仅用于巡检间隔环境变量
from decision import Decision, DecisionEngine  # noqa: E402
from executor import build_account_executors, build_executor  # noqa: E402
import market_price  # noqa: E402  公开行情取价（paper 持仓浮盈按现价算）
from notifier import AccountOutcome, OpenSignalEvent, OpenSignalNotifier  # noqa: E402
from portfolio import Fill, build_portfolio  # noqa: E402
from source import BinanceCopySource, ReplaySource  # noqa: E402
from state_machine import (  # noqa: E402
    Confidence, FollowSignal, PositionStateMachine, SignalStatus,
)
from stoploss import Position, StopLossGuard  # noqa: E402
import atr  # noqa: E402 按品种 4h ATR 定保本触发线
import breakeven  # noqa: E402 保本损状态（meta 表）
from store import Store  # noqa: E402


def make_logger(quiet: bool = False):
    def log(msg: str) -> None:
        if not quiet:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
    return log


# 资金低于此值时打低资金告警（100U 测试档会命中，1000U 推荐档静默）。
# 依据：274 笔真实回放中，100U 下 115 笔被 MIN_NOTIONAL 拒、53 笔减仓无仓可平；
# 1000U 是满跟随率拐点（见 04_架构与代码方案/分析_熬鹰仓位管理…_2026-12-07.md）。
LOW_CAPITAL_WARN_UNDER = 1000.0


def mirror_status(net_qty: float) -> str:
    """镜像仓位状态：净持仓归零即已平仓。

    旧实现把 status 硬编码为 "open"，导致已平仓的仓位（net_qty=0）
    永远显示为持仓中，账本无法反映真实状态。
    """
    return "open" if abs(float(net_qty)) >= 1e-8 else "closed"


class CopyTradeDaemon:
    def __init__(self, cfg: Config, log=None, base_dir: Path | None = None,
                 notifier: OpenSignalNotifier | None = None):
        self.cfg = cfg
        self.log = log or make_logger()
        # replay 写独立库：离线回放不得污染生产 copytrade.sqlite
        # （replay 只跳过 bootstrap 分支，增量分支照走 insert_raw_order）。
        self.store = Store(dsn=cfg.database_url,
                           base_dir=base_dir or Path(__file__).parent,
                           db_name="replay.sqlite" if cfg.replay_mode else "copytrade.sqlite")
        self.sm = PositionStateMachine(self.log)
        # 邮件通知：默认用真实通知器（开关关闭时是 no-op）；测试可注入 fake
        self.notifier = notifier or OpenSignalNotifier(
            cfg, self.store, self.log, portfolio_provider=self.build_portfolios)
        if cfg.replay_mode:
            self.source: Any = ReplaySource(cfg, self.store, self.log)
        else:
            self.source = BinanceCopySource(cfg, self.store, self.log)
        # 多账户：每个账户独立决策引擎（各自 allocated_capital）+ 独立执行器。
        # 单账户/回放时退化为一个 "default"，旧行为不变。
        accts = cfg.active_accounts
        self.account_names: tuple[str, ...] = (
            tuple(a.safe_name() for a in accts) if accts else ("default",)
        )
        self.account_capital: dict[str, float] = (
            {a.safe_name(): a.allocated_capital for a in accts} if accts
            else {"default": cfg.allocated_capital}
        )
        self.decisions: dict[str, DecisionEngine] = {
            name: DecisionEngine(cfg, leader_aum=None, allocated_capital=cap)
            for name, cap in self.account_capital.items()
        }
        self.executors = build_account_executors(cfg, self.store, self.log)
        # 兼容旧代码/测试对 self.decision / self.executor 的单数引用
        self.decision = self.decisions[self.account_names[0]]
        self.executor = self.executors[self.account_names[0]]
        self.kill_switch = False
        self.last_reconcile_day = ""
        self.round_no = 0
        # 保护单巡检节流：上次运行时间 / 最小间隔（秒）
        self.last_protective_sweep = 0.0
        self.protective_sweep_sec = float(_int("CT_PROTECTIVE_SWEEP_SEC", 60))
        # 冷启动标志：meta 表 bootstrap_done。回放模式是离线验证，跳过回填阶段。
        self.bootstrapped = (cfg.replay_mode or self.store.get_meta("bootstrap_done") == "1") \
            and not cfg.force_bootstrap
        if cfg.force_bootstrap and not cfg.replay_mode:
            self.log("🔄 [force-bootstrap] CT_FORCE_BOOTSTRAP=1：忽略 bootstrap_done，重新全量回填")
        # 进程重启后从 raw_order 全量重建镜像仓位（否则减仓判断全错）
        if self.bootstrapped:
            self._rebuild_state()
        # 启动增量补采只做一次（首轮 run_round 内触发），不因轮询重复翻页
        self._catchup_done = False
        # 全动作通知的汇总缓冲：key=(symbol, 窗口起点Unix秒) → 事件列表。
        # 窗口按 CT_EMAIL_DIGEST_WINDOW_SEC（默认300s）切片；跨轮累积到窗口关闭
        # 或下次轮次发现过期窗口时发出，确保"交易员停手后"残留事件也能落地。
        self._digest_buf: dict[tuple[str, int], list[OpenSignalEvent]] = {}
        # 【2026-12-08 用户拍板】价格止损：每账户独立 guard（幂等按持仓去重）。
        # stop_loss_pct<=0 表示关闭，guard 内部 scan 会直接跳过。
        self.stop_loss_guards: dict[str, StopLossGuard] = {
            name: StopLossGuard(float(getattr(cfg, "stop_loss_pct", 0.0)), self.log)
            for name in self.account_names
        }
        # 低资金告警（2026-12-07）：100U 测试档下大量小额信号被 MIN_NOTIONAL 拒，
        # 减仓信号又因「无持仓可平」被跳过——这是预期行为，不是 bug。
        # 不显式告知，用户会误判「有信号没执行 = 系统坏了」。只在启动时提示一次，
        # 并落 meta 供服务端 SELECT 查证（不因每轮刷屏）。
        self._warn_low_capital()

    def _warn_low_capital(self) -> None:
        """资金 < 推荐档时打一条明确告警 + 落 meta；推荐档及以上静默。"""
        threshold = LOW_CAPITAL_WARN_UNDER
        low = {name: cap for name, cap in self.account_capital.items() if cap < threshold}
        if not low:
            return
        detail = "; ".join(f"{n}={c:.0f}U" for n, c in low.items())
        self.log(f"⚠ [低资金] {detail} < 推荐 {threshold:.0f}U："
                 f"小额信号会被 MIN_NOTIONAL({self.cfg.risk.min_notional_floor:.1f}U) 拒绝、"
                 f"部分减仓因无持仓跳过——这是预期行为，非故障。跑顺后可调高资金。")
        try:
            self.store.set_meta("low_capital_warning", detail)
        except Exception:  # noqa: BLE001 — 告警落库失败绝不阻断启动
            self.log("⚠ [低资金] 告警写入 meta 失败（不影响交易）")

    def _startup_catchup(self) -> None:
        """进程启动后补回停机期间漏采的成交（停机漏采修复，事件驱动非持续）。

        背景：热运行每轮只拉最新 100 条（max_pages=1），停机超过 ~27 分钟
        （PEPE 高峰 225 笔/小时）后重启，最新页接不上停机前的最后成交 → 永久缺口。
        本方法用 indexValue 往历史翻，碰到本地已有时间戳即停。

        安全约束（关键）：补进来的单**只落库 + 整体重建镜像，不生成执行信号、
        不下单**——停机期间的开仓按已过价格补单风险极大；宁可让镜像反映交易员
        当前仓位，也不追单。日志/meta 留痕供运维核对缺口。
        """
        self._catchup_done = True  # 无论成功失败都只尝试一次，避免每轮刷 API
        if not self.cfg.catchup_enabled or self.cfg.replay_mode:
            self.log("[catchup] 关闭或回放模式，跳过启动补采")
            return
        fetch = getattr(self.source, "fetch_catchup", None)
        if fetch is None:
            self.log("[catchup] 数据源无 fetch_catchup（测试桩），跳过")
            return
        try:
            latest = self.store.latest_order_time()
        except AttributeError:
            self.log("[catchup] Store 无 latest_order_time（旧桩），跳过")
            return
        if latest is None:
            self.log("[catchup] 本地无历史成交，跳过（冷启动 bootstrap 负责）")
            return

        try:
            res = fetch(latest)
        except Exception as ex:  # noqa: BLE001
            self.log(f"✗ [catchup] 补采异常 {type(ex).__name__}: {str(ex)[:160]}")
            self.store.set_meta("catchup_error", f"{type(ex).__name__}: {str(ex)[:200]}")
            return
        if not res.ok:
            self.log(f"✗ [catchup] 补采失败: {res.error}（不影响本轮正常增量）")
            self.store.set_meta("catchup_error", res.error[:200])
            return

        from source import _dedup_key
        n = 0
        # 全部落库（幂等）；按 orderTime 排序交给 _rebuild_state 统一处理，
        # 绝不逐条 sm.process —— 到手顺序是"新→旧"，倒序处理会把平仓误判成开仓。
        for r in sorted(res.rows, key=lambda x: x.get("orderTime") or 0):
            if self.store.insert_raw_order(
                _dedup_key(r, "order"), r, r.get("orderTime"), r.get("symbol")
            ):
                n += 1
        if n:
            self._rebuild_state()
        raw = res.raw if isinstance(res.raw, dict) else {}
        hit = bool(raw.get("_catchup_hit_baseline", False))
        diag = {
            "catchup_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "catchup_new_rows": n,
            "catchup_pages": raw.get("_catchup_pages", 0),
            "catchup_unique": raw.get("_catchup_unique", 0),
            "catchup_until": raw.get("_catchup_until", latest),
            "catchup_hit_baseline": hit,
            "catchup_gap_detected": not hit,  # 触及页数上限=没接上基线=可能有缺口
        }
        for k, v in diag.items():
            self.store.set_meta(k, str(v))  # bool → "True"/"False"，与 check_health 读取口径一致
        self.log(f"[catchup] 补采 +{n} 条落库（{diag['catchup_pages']} 页），"
                 f"接上基线={hit}" + ("" if hit else " ⚠ 触及页数上限，缺口可能仍在"))

    def _rebuild_state(self) -> None:
        """从已落库的 raw_order 按 order_time 顺序重建状态机镜像仓位。

        进程重启 / 崩溃恢复后必须调用——PositionStateMachine 是纯内存的，
        不重建则 net_qty=0，后续所有减仓信号会被误判或拒绝。
        """
        # 【2026-12-27 P0】重建前必须清空内存状态：catchup 在启动时 init 已重建过
        # 一次，再次从全量 raw_order 回放会把所有仓位翻倍（实测 1000→2000）。
        self.sm = PositionStateMachine(self.log)
        rows = sorted(
            self.store.iter_new_raw_orders(),
            key=lambda x: (x.get("order_time") or 0,
                           (x.get("payload") or {}).get("orderUpdateTime") or 0,
                           x.get("dedup_key") or ""),
        )
        from source import _normalize_row
        for r in rows:
            self.sm.process(_normalize_row(r["payload"]), r["dedup_key"])
        self.log(f"[rebuild] 从 {len(rows)} 条历史成交重建镜像仓位: {len(self.sm.snapshot())} 个仓位")

    def _check_kill_switch(self) -> bool:
        """文件哨兵：data/KILL_SWITCH 存在即熔断（运维可随时 touch，无需改代码/重启）。"""
        p = self.store.path.parent / "KILL_SWITCH"
        if p.exists():
            if not self.kill_switch:
                self.log(f"🛑 检测到熔断哨兵 {p.name}，拒绝所有新单")
            self.kill_switch = True
        elif self.kill_switch:
            self.log("✅ 熔断哨兵已移除，恢复新单")
            self.kill_switch = False
        return self.kill_switch

    def run_round(self) -> dict[str, Any]:
        self.round_no += 1
        self._check_kill_switch()
        self.log(f"=== 第 {self.round_no} 轮开始（{self.cfg.mode} 模式"
                 + ("，冷启动回填" if not self.bootstrapped else "") + "）===")

        # 启动增量补采（仅首轮、且已过 bootstrap）：补回停机期间漏采的成交。
        # 必须在 fetch_all 之前，这样本轮就能用上补采后的镜像。
        if self.bootstrapped and not self._catchup_done:
            self._startup_catchup()

        # L1：冷启动全量回填；热运行只拉最新页
        results = self.source.fetch_all(bootstrap=not self.bootstrapped)
        for name, r in results.items():
            self.log(f"  源 {name}: {'OK' if r.ok else 'FAIL'} "
                     f"{r.elapsed_ms}ms rows={len(r.rows)} {r.error}")

        # 先存后算（source.py 模块约定）：position 原始 JSON 落 raw_position。
        # 此前 insert_raw_position 定义了却无调用者，raw_position 恒为 0 行，
        # 导致 position 数据只能活在内存里、无法离线重放或事后取证。
        # positionId 是天然主键，重复写入由 insert_raw_position 幂等处理。
        pos_res = results.get("position")
        if pos_res and pos_res.ok and pos_res.rows:
            n_pos = 0
            for r in pos_res.rows:
                pid = str(r.get("positionId") or "").strip()
                if pid and self.store.insert_raw_position(pid, r):
                    n_pos += 1
            if n_pos:
                self.log(f"  raw_position +{n_pos}（累计 {len(pos_res.rows)} 条已见）")

        # 双时钟健康：数据源故障 ≠ 交易员静默
        health = self.source.check_health()
        self.log(f"  健康: source_healthy={health['source_healthy']} "
                 f"({health['source_reason'] or 'ok'}) / "
                 f"leader_idle={health['leader_idle']} ({health['leader_idle_hours']}h)")

        # detail 里提取 AUM（B2 映射需要），并每日对账一次
        detail = results.get("detail")
        if detail and detail.ok and detail.rows:
            aum = _extract_aum(detail.rows[0])
            if aum:
                for eng in self.decisions.values():
                    eng.leader_aum = aum
                self.log(f"  交易员 AUM = {aum:.2f}")

        order = results.get("order")
        # 诊断计数（2026-12-07）：把「为什么不跟」显式暴露，低资金档尤其关键——
        # skipped_micro=被 MIN_NOTIONAL 拒的微单，no_position=无持仓可平的减仓，
        # 二者都是预期行为，不是 bug。用户可在 --once 输出里直接看到。
        stats = {"fetched": 0, "signal": 0, "ready": 0, "approved": 0, "executed": 0,
                 "hold": 0, "skipped_micro": 0, "no_position": 0}

        # 冷启动：只把全量历史成交落库建立基线（不生成执行信号、不下单），
        # 然后从落库数据重建镜像仓位，标记 bootstrap_done。下一轮起才进入正常增量。
        if not self.bootstrapped:
            from source import _dedup_key
            # 底线：order 源是跟单的命门，冷启动失败绝不标记完成——
            # 否则下一轮按「已初始化」走增量，历史基线永久缺失，系统形同空跑。
            if not (order and order.ok and order.rows):
                self.log("✗ [bootstrap] order 源失败，本轮不标记完成，下轮重试（绝不带着空基线启动跟单）")
                return {"round": self.round_no, "health": health,
                        "stats": {"bootstrap_rows": 0}, "phase": "bootstrap_failed"}
            n = 0
            for r in order.rows:
                if self.store.insert_raw_order(
                    _dedup_key(r, "order"), r, r.get("orderTime"), r.get("symbol")
                ):
                    n += 1
            self._rebuild_state()
            self.store.mark_bootstrap_done(n)
            # 分页诊断落 meta：服务端可直接 SELECT key,value FROM meta
            # 判断回填是否完整（pages/total_seen/reached_cap），不用翻日志。
            raw_diag = order.raw if isinstance(order.raw, dict) else {}
            for dk, mk in (("_bootstrap_pages", "bootstrap_pages"),
                           ("_bootstrap_total_seen", "bootstrap_total_seen"),
                           ("_bootstrap_unique", "bootstrap_unique"),
                           ("_bootstrap_reached_cap", "bootstrap_reached_cap"),
                           ("_bootstrap_page_log", "bootstrap_page_log")):
                if dk in raw_diag:
                    import json as _json
                    self.store.set_meta(mk, _json.dumps(raw_diag[dk], ensure_ascii=False)
                                        if isinstance(raw_diag[dk], (list, dict))
                                        else str(raw_diag[dk]))
            self.bootstrapped = True
            self.log(f"[bootstrap] 回填 {n} 条历史成交，建立基线；本轮不下单，下轮起增量跟单")
            if raw_diag.get("_bootstrap_reached_cap"):
                self.log("⚠ [bootstrap] 触及页数上限，历史可能不全——"
                         "调大 CT_BOOTSTRAP_MAX_PAGES + CT_FORCE_BOOTSTRAP=1 重跑")
            return {"round": self.round_no, "health": health,
                    "stats": {"bootstrap_rows": n}, "phase": "bootstrap"}

        # 通知事件：dedup_key → 事件（一条信号 + 各账户结果）。
        # 旧模式只收 OPEN_；全动作模式（email_notify_all）收 OPEN/ADD/REDUCE/CLOSE/HOLD。
        # 本轮结束按模式分流：逐笔 send() 或 按品种+窗口汇总 send_digest()。
        open_events: dict[str, OpenSignalEvent] = {}
        notify_all = self.cfg.email_notify_all

        if order and order.ok and order.rows:
            from source import _dedup_key
            # L2：只处理本轮新落库的成交（幂等）
            # 【2026-12-03 P0】bapi 到手顺序是【新→旧】，与 catchup / _rebuild_state
            # 两处已做的升序处理不一致。热运行若倒序处理同一轮的「先平后开」，
            # 平仓会被误判 REDUCE、开仓误判 ADD（ANTUSDT 实测 3000 开空+2000 平空
            # 倒序→ REDUCE_SHORT/ADD_SHORT，邮件和信号全跟着错）。
            # 这里统一按 (orderTime, dedup_key) 升序，顺序与全量重建完全一致。
            ordered_rows = sorted(
                order.rows,
                key=lambda r: (int(r.get("orderTime") or 0),
                               int(r.get("orderUpdateTime") or 0),
                               _dedup_key(r, "order")),
            )
            for r in ordered_rows:
                key = _dedup_key(r, "order")
                # 检查是否已处理过（raw_order 新增才处理）
                is_new = self.store.insert_raw_order(
                    key, r, r.get("orderTime"), r.get("symbol")
                )
                if not is_new:
                    continue
                stats["fetched"] += 1
                sig = self.sm.process(r, key)
                stats["signal"] += 1
                if sig.status is SignalStatus.HOLD:
                    stats["hold"] += 1
                    self.log(f"  ⚠ HOLD {sig.symbol} {sig.rule}: {sig.reason}")
                    self.store.insert_signal({
                        "dedup_key": "hold_" + key, "order_time": sig.order_time,
                        "symbol": sig.symbol, "action": sig.action,
                        "target_notional": 0, "confidence": sig.confidence.value,
                        "status": "hold", "reason": sig.reason,
                    })
                    # 旧模式：开仓即使 HOLD 也提醒（说明原因）；全动作模式：HOLD 一并纳入
                    if notify_all or sig.action.startswith("OPEN_"):
                        open_events[key] = OpenSignalEvent(signal=sig)
                    continue
                stats["ready"] += 1
                # 收集通知事件：后续各账户结果回填到同一事件，一轮结束发信
                if notify_all or sig.action.startswith("OPEN_"):
                    open_events[key] = OpenSignalEvent(signal=sig)
                # L3+L4：每个账户独立决策与执行（各自资金/敞口/持仓/幂等键）
                for acct in self.account_names:
                    acct_key = f"{acct}:{key}"
                    exposure, sym_exposure = self._exposure(sig.symbol, acct)
                    dec = self.decisions[acct].decide(
                        sig, exposure, sym_exposure,
                        kill_switch=self.kill_switch,
                        reconciliation_bad=(not health["source_healthy"]),
                    )
                    outcome = AccountOutcome(
                        account=acct, approved=dec.approved, reason=dec.reason,
                        qty=dec.qty, notional=dec.notional,
                    )
                    if key in open_events:
                        open_events[key].outcomes.append(outcome)
                    self.store.insert_signal({
                        "dedup_key": acct_key, "account": acct,
                        "order_time": sig.order_time,
                        "symbol": sig.symbol, "action": sig.action,
                        "target_notional": dec.notional, "confidence": sig.confidence.value,
                        # 微单结构性不可跟（MIN_NOTIONAL）单独记 skipped_micro，
                        # 与真拒单（熔断/敞口/集中度/无持仓）分开，避免 268 条噪音
                        # 掩盖真正的风控拒绝。口径：approved / rejected / skipped_micro / hold。
                        "status": ("approved" if dec.approved else
                                   ("skipped_micro" if dec.reject_code == "MIN_NOTIONAL"
                                    else "rejected")),
                        "reason": dec.reason,
                    })
                    # 关联 signal_id 供 _my_position 反查方向（按账户 key 精确取）
                    with self.store._db() as c:
                        sid = c.execute(
                            "SELECT id FROM follow_signal WHERE dedup_key=?", (acct_key,)
                        ).fetchone()
                    dec.signal_id = int(sid["id"]) if sid else None
                    if not dec.approved:
                        if dec.reject_code == "MIN_NOTIONAL":
                            stats["skipped_micro"] += 1
                        self.log(f"  ✗ 拒单 [{acct}] {sig.symbol} {sig.action}: {dec.reason}")
                        continue

                    # 安全补丁：减仓数量 clamp 到该账户**实际持仓**（从 exec_order 累计）。
                    # 各账户持仓独立，绝不混用；不 clamp 会下超量平仓单（实盘反向开仓）。
                    if sig.action.startswith(("CLOSE", "REDUCE")):
                        # 用 action 后缀的方向（被平仓位方向），不是成交方向（SELL=空）
                        pos_direction = 1 if sig.action.endswith("LONG") else -1
                        available = self._my_position(sig.symbol, sig.position_side,
                                                      pos_direction, acct)
                        if available <= 1e-9:
                            stats["no_position"] += 1
                            self.log(f"  ✗ 拒单 [{acct}] {sig.symbol} {sig.action}: 该账户无持仓，跳过减仓")
                            # ⚠ 邮件口径修正：此前 outcome 已按 approved=True 入队，
                            # 这里 continue 后没人回填，邮件就显示「✓ 已批准 · 1.1151 张」，
                            # 而实际一张都没减（2026-12-08 实拍：第二笔 CLOSE_SHORT 即如此）。
                            # 必须改成未跟随 + 数量归零，否则收件人以为仓位已平。
                            if key in open_events:
                                last = open_events[key].outcomes[-1]
                                last.approved = False
                                last.qty = 0.0
                                last.notional = 0.0
                                last.reason = "该账户无持仓，跳过减仓（未执行任何操作）"
                            continue
                        if dec.qty > available + 1e-9:
                            self.log(f"  ⚠ 减仓 clamp [{acct}] {sig.symbol}: "
                                     f"{dec.qty:.6f} → {available:.6f}（该账户持仓上限）")
                            dec.qty = available
                            dec.notional = available * sig.price

                    # ⚠ 邮件口径修正（2026-12-08）：outcome 是在 clamp **之前**用
                    # dec.qty 建的，而减仓 clamp 会把 1.115147 压到 0.079454（持仓上限）。
                    # 不同步的话邮件仍报 clamp 前的量 —— 实测虚报 14 倍。
                    # 这里统一以最终 dec 为准，确保邮件显示的就是真正下单的量和名义。
                    if key in open_events:
                        last = open_events[key].outcomes[-1]
                        last.qty = dec.qty
                        last.notional = dec.notional

                    stats["approved"] += 1
                    # L4：该账户自己的执行器（含自己凭证/幂等键）
                    res = self.executors[acct].execute(dec)
                    if key in open_events:
                        last = open_events[key].outcomes[-1]
                        last.executed = res.ok
                        last.exec_status = res.status
                        last.exec_reason = res.reason or ""
                    if res.ok:
                        stats["executed"] += 1
                        self.log(f"  ✓ 执行 [{acct}] {sig.symbol} {sig.action} "
                                 f"qty={dec.qty:.6f} ({res.status})")
                    else:
                        self.log(f"  ✗ 执行失败 [{acct}] {sig.symbol}: {res.reason}")

        # 【2026-12-08】价格止损：成交处理完后扫描各账户持仓。
        # 放在对账/镜像落库之前，让本轮止损平仓直接进入镜像快照。
        # 异常隔离：止损模块出任何错都不能打断跟单主循环。
        try:
            n_sl = self._check_stop_loss(results)
            stats["stop_loss"] = n_sl
            if n_sl:
                self.log(f"🛑 本轮触发 {n_sl} 笔价格止损平仓")
        except Exception as ex:  # noqa: BLE001
            stats["stop_loss"] = 0
            self.log(f"✗ [止损] 扫描异常（不影响跟单）: {type(ex).__name__}: {str(ex)[:160]}")

        # 【2026-12-08】保护单巡检：保证 live 下每个真实仓位都有交易所侧止损。
        # 处理「挂单当时失败」「停机期间已存在仓位」「手工开仓」三类漏挂。
        # 节流在函数内部（默认 60 秒一次），异常一律不影响主循环。
        try:
            n_sweep = self._sweep_protective_stops()
            if n_sweep:
                stats["protective_sweep"] = n_sweep
        except Exception as ex:  # noqa: BLE001
            self.log(f"✗ [保护单巡检] 异常（不影响跟单）: {type(ex).__name__}: {str(ex)[:160]}")

        # 每日 A2 对账（position-history 校准镜像）
        today = time.strftime("%Y-%m-%d", time.gmtime())
        pos = results.get("position")
        if pos and pos.ok and pos.rows and today != self.last_reconcile_day:
            diffs = self.sm.reconcile_from_position(pos.rows)
            self.last_reconcile_day = today
            self.log(f"  对账: {'一致' if not diffs else '; '.join(diffs)}")

        # 镜像仓位落库：每轮同步，而不是只在每日对账时写一次。
        # 旧实现有两个缺陷：① 每轮新成交后 mirror_position 仍是昨天的快照；
        # ② status 硬编码 "open"，已平仓位（net_qty=0）永远显示为持仓中。
        # 这里按净持仓真实判定状态，已平仓位落 'closed'。
        # （2026-12-03 与服务端 acc55fb 撞车：此处采纳服务端 mirror_status 实现，
        #   本地提交只保留独有的「热运行成交升序」修复。）
        for sym, m in self.sm.snapshot().items():
            s, side = sym.split("|")
            self.store.upsert_mirror(s, side, m["net_qty"], m["avg_price"],
                                     m["realized_pnl"], mirror_status(m["net_qty"]))

        # L6：操作邮件通知（交易全部完成后；通知器内部已隔离异常，
        # 这里再兜一层，确保任何意外都不会让"通知失败"打断跟单主循环）
        if notify_all:
            self._buffer_digest(open_events)
        else:
            for ev in open_events.values():
                try:
                    self.notifier.send(ev)
                except Exception as ex:  # noqa: BLE001
                    self.log(f"✗ [邮件通知] 外层异常 {type(ex).__name__}: {str(ex)[:160]}")
        # 每轮都扫一次过期窗口：窗口已关闭但后续无新成交时，不能让邮件烂在缓冲里。
        self._flush_stale_digests()

        return {"round": self.round_no, "health": health, "stats": stats}

    def _buffer_digest(self, events: dict[str, OpenSignalEvent]) -> None:
        """把本轮事件按 (品种, 窗口起点) 归入缓冲；窗口关闭即发一封汇总。"""
        if not events:
            return
        win = self.cfg.email_digest_window_sec
        now = time.time()
        for ev in events.values():
            sym = str(getattr(ev.signal, "symbol", "?") or "?")
            bucket = int(now // win)
            self._digest_buf.setdefault((sym, bucket), []).append(ev)
        # 本次落桶后，立刻发出所有「已关闭窗口」（bucket 严格小于当前）
        self._flush_stale_digests(now)

    def _flush_stale_digests(self, now: float | None = None) -> None:
        """发出所有窗口已关闭的汇总；按 (品种, 起点) 排序保证邮件顺序稳定。"""
        if not self._digest_buf:
            return
        now = time.time() if now is None else now
        win = self.cfg.email_digest_window_sec
        current = int(now // win)
        digest_fn = getattr(self.notifier, "send_digest", None)
        for (sym, bucket) in sorted(list(self._digest_buf), key=lambda k: (k[1], k[0])):
            if bucket >= current:
                continue  # 窗口未关，继续攒
            evs = self._digest_buf.pop((sym, bucket))
            try:
                if digest_fn is None:
                    # 桩/旧通知器无汇总能力：降级逐笔发，绝不静默丢通知
                    for ev in evs:
                        self.notifier.send(ev)
                else:
                    digest_fn(sym, evs, bucket * win, win)
            except Exception as ex:  # noqa: BLE001
                self.log(f"✗ [操作汇总] 外层异常 {type(ex).__name__}: {str(ex)[:160]}")

    def flush_all_digests(self) -> None:
        """进程退出/测试收口：强制发出所有未关闭窗口（避免最后几笔烂在内存）。"""
        win = self.cfg.email_digest_window_sec
        digest_fn = getattr(self.notifier, "send_digest", None)
        for (sym, bucket), evs in sorted(list(self._digest_buf.items()),
                                         key=lambda kv: (kv[0][1], kv[0][0])):
            try:
                if digest_fn is None:
                    for ev in evs:
                        self.notifier.send(ev)
                else:
                    digest_fn(sym, evs, bucket * win, win)
            except Exception as ex:  # noqa: BLE001
                self.log(f"✗ [操作汇总] 收口异常 {type(ex).__name__}: {str(ex)[:160]}")
        self._digest_buf.clear()

    def _my_position(self, symbol: str, side: str, direction: int,
                     account: str | None = None) -> float:
        """该账户在该品种/方向的净持仓，从 exec_order + follow_signal 累计。

        exec_order 不带方向字段，关联 follow_signal 拿 action 判方向。
        account 隔离：双账户各自持仓独立，None 时兼容旧调用（查全部）。
        """
        with self.store._db() as c:
            if account is None:
                rows = c.execute(
                    "SELECT e.filled_qty, f.action, f.symbol "
                    "FROM exec_order e LEFT JOIN follow_signal f ON e.signal_id=f.id "
                    "WHERE e.status IN ('paper_filled','live_submitted')"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT e.filled_qty, f.action, f.symbol "
                    "FROM exec_order e LEFT JOIN follow_signal f ON e.signal_id=f.id "
                    "WHERE e.status IN ('paper_filled','live_submitted') AND e.account=?",
                    (account,),
                ).fetchall()
        target_direction = "LONG" if direction > 0 else "SHORT"
        net = 0.0
        for r in rows:
            if r["symbol"] != symbol:
                continue
            act = (r["action"] or "")
            # action 后缀带方向（OPEN_LONG/CLOSE_SHORT 等）
            if not act.endswith("_" + target_direction):
                continue
            qty = float(r["filled_qty"] or 0)
            if act.startswith(("CLOSE", "REDUCE")):
                qty = -qty
            net += qty
        return max(0.0, net)

    def _positions_with_cost(self, account: str) -> list[Position]:
        """查该账户当前持仓及加权成本（供价格止损用）。

        与 _my_position 同源（exec_order + follow_signal），但额外取 avg_price
        做数量加权平均。只返回净持仓 >0 的方向，已平仓的不参与止损判断。
        """
        with self.store._db() as c:
            rows = c.execute(
                "SELECT e.filled_qty, e.avg_price, f.action, f.symbol "
                "FROM exec_order e LEFT JOIN follow_signal f ON e.signal_id=f.id "
                "WHERE e.status IN ('paper_filled','live_submitted') AND e.account=?",
                (account,),
            ).fetchall()
        buckets: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for r in rows:
            act = (r["action"] or "")
            sym = r["symbol"]
            qty = float(r["filled_qty"] or 0)
            if qty <= 0 or not sym:
                continue
            if act.endswith("_LONG"):
                side = "LONG"
            elif act.endswith("_SHORT"):
                side = "SHORT"
            else:
                continue
            signed = -qty if act.startswith(("CLOSE", "REDUCE")) else qty
            buckets.setdefault((sym, side), []).append((signed, float(r["avg_price"] or 0)))

        out: list[Position] = []
        for (sym, side), lots in buckets.items():
            net = sum(q for q, _ in lots)
            if net <= 1e-9:
                continue
            # 成本按开仓量加权；平仓单（负量）不参与均价，保留原开仓成本口径
            opens = [(q, p) for q, p in lots if q > 0 and p > 0]
            entry = (sum(q * p for q, p in opens) / sum(q for q, _ in opens)) if opens else 0.0
            # 【2026-12-24】保本损已 armed 时，进程内止损也按保本价判定——
            # 否则交易所保护单挂不上去（现价已越过保本价）时，仓位会一路回落
            # 到 -stop_loss_pct 才平，保本形同虚设。
            stop_override = None
            if atr.effective_trigger_pct(sym, self.cfg) > 0 and breakeven.is_armed(
                    self.store, account, sym, side, entry):
                stop_override = breakeven.effective_stop(
                    entry, side, float(getattr(self.cfg, "stop_loss_pct", 0) or 0),
                    True, float(getattr(self.cfg, "breakeven_buffer_pct", 0) or 0))
            out.append(Position(sym, side, net, entry, stop_override))
        return out

    def build_portfolios(self) -> list[Any]:
        """各账户当前持仓与盈亏（邮件展示用，按我方成交口径 FIFO 重建）。

        只读：不动任何交易状态。任何单个账户失败都不能影响其他账户与发信，
        因此逐账户 try/except，坏一个就跳过那一个。
        取价走 _stop_loss_price：live 用交易所公开行情，paper 用最新成交价近似；
        取不到就是 None → 邮件显示「取价失败」而不是 0。
        """
        out: list[Any] = []
        # 缓存两种形态：实时价 float / 近似价 (price, ts_ms)
        cached_prices: dict[str, Any] = {}

        def price_of(account: str, symbol: str):
            """同品种本轮只查一次（持仓表会反复问同一个 symbol）。

            live：返回实时价（float）；paper：返回 (最新成交价, 该成交时间戳)。
            后者供邮件标「近似价 · 截至 X」，不让人把旧成交价当当前价。
            """
            if symbol not in cached_prices:
                try:
                    rows = self.store.iter_symbol_orders(symbol)
                except Exception as ex:  # noqa: BLE001
                    self.log(f"⚠ [持仓] 取价失败 {symbol}: {type(ex).__name__}")
                    rows = []
                client = getattr(self.executors.get(account), "client", None)
                if callable(getattr(client, "get_price", None)):
                    cached_prices[symbol] = self._stop_loss_price(account, symbol, rows)
                else:
                    # paper：先取公开行情实时价（2026-12-09 接入）。
                    # 之前只用最近一笔成交价，NVDA 用 132.938 算出 +4.25 浮盈，
                    # 而当时真实价 130.02、实为浮亏 61.7 —— 方向都是反的。
                    # 实时价拿不到才回退「最新成交价 + 时间戳」，邮件会标近似价。
                    live = market_price.get_live_price(symbol)
                    if live is not None:
                        cached_prices[symbol] = live
                        return cached_prices[symbol]
                    # 回退：取该品种最新一笔成交（order_time 最大）及时间
                    best_px, best_ts = None, None
                    for r in rows:
                        ts = int(r.get("orderTime") or r.get("order_time") or 0)
                        px = float(r.get("price") or 0)
                        if px > 0 and (best_ts is None or ts >= best_ts):
                            best_px, best_ts = px, ts
                    cached_prices[symbol] = ((best_px, best_ts)
                                              if best_px is not None else None)
            return cached_prices[symbol]

        for acct in self.account_names:
            try:
                rows = self.store.iter_account_fills(acct)
                # 只保留有交易员真实成交背书的记录。2026-12-08 实测：测试/脚本
                # 往生产库灌了 6 条伪造成交，邮件因此多出一个不存在的 ETH 空仓。
                # 这里静默丢弃会让问题隐身，所以丢弃时明确告警。
                orphans = [r for r in rows if not r.get("backed")]
                if orphans:
                    self.log(
                        f"⚠ [持仓] {acct} 排除 {len(orphans)} 条无交易员成交背书的孤儿成交："
                        + ", ".join(sorted({"%s/%s" % (r.get("symbol"), r.get("action"))
                                             for r in orphans}))
                    )
                rows = [r for r in rows if r.get("backed")]
                fills = [
                    Fill(symbol=str(r.get("symbol") or ""),
                         action=str(r.get("action") or ""),
                         qty=float(r.get("filled_qty") or 0),
                         price=float(r.get("avg_price") or 0),
                         created_at=str(r.get("created_at") or ""),
                         # 老成交（leverage 列为 NULL）发生在杠杆功能上线前，按 1x 处理，
                         # 绝不能拿当前配置的 10x 倒推，否则历史保证金被低估。
                         leverage=float(r.get("leverage") or 1.0))
                    for r in rows
                ]
                pf = build_portfolio(
                    account=acct, fills=fills,
                    price_lookup=lambda sym, _a=acct: price_of(_a, sym),
                    allocated_capital=float(self.account_capital.get(acct, 0) or 0),
                    leverage=float(getattr(self.cfg, "follow_leverage", 1.0) or 1.0),
                    # 止损价随持仓一起展示：只看浮亏百分比看不出「跌到哪儿会被平仓」
                    stop_loss_pct=float(getattr(self.cfg, "stop_loss_pct", 0.0) or 0.0),
                )
                # 【2026-12-24】保本损已 arm 的持仓，展示的止损价同步为保本价
                be_buf = float(getattr(self.cfg, "breakeven_buffer_pct", 0) or 0)
                for pv in getattr(pf, "positions", []):
                    if atr.effective_trigger_pct(pv.symbol, self.cfg) > 0 and breakeven.is_armed(
                            self.store, acct, pv.symbol, pv.side, pv.avg_entry):
                        pv.stop_price = breakeven.effective_stop(
                            pv.avg_entry, pv.side,
                            float(getattr(self.cfg, "stop_loss_pct", 0) or 0),
                            True, be_buf)
                        pv.stop_is_breakeven = True
                out.append(pf)
            except Exception as ex:  # noqa: BLE001 单账户失败不影响其他账户
                self.log(f"⚠ [持仓] {acct} 重建失败: {type(ex).__name__}: {str(ex)[:120]}")
        return out

    def _stop_loss_price(self, account: str, symbol: str,
                         order_rows: list[dict[str, Any]] | None = None) -> float | None:
        """当前价：live 用交易所私有接口，paper 用公开行情实时价。

        live 取价失败不 fallback 到陈旧成交价——那会用旧价做止损判断，
        可能错过真实亏损；返回 None 让 guard 跳过，下轮再试。
        paper 只有公开行情拿不到时才回退「本轮最新成交价」。
        """
        ex = self.executors.get(account)
        client = getattr(ex, "client", None)
        getter = getattr(client, "get_price", None)
        if callable(getter):
            try:
                p = float(getter(symbol))
                return p if p > 0 else None
            except Exception as ex_err:  # noqa: BLE001
                self.log(f"[止损] live 取价失败 {symbol}: {type(ex_err).__name__}，本轮跳过")
                return None
        # paper：先取公开行情实时价（2026-12-09 接入）。
        # 这里必须和展示层用同一个价源，否则止损会拿陈旧成交价做判断：
        # 实测 NVDA 交易员 11h 未交易，旧成交价一直冻在 132.938（+0.14%），
        # 而真实价 129.96（-2.10%）—— 若交易员不再交易，价格跌到哪儿止损都不会触发。
        # 这是安全漏洞，不是显示问题。
        live = market_price.get_live_price(symbol)
        if live is not None:
            return live
        # 实时价拿不到才回退：取本轮成交行里该品种最新价（按 orderTime 最大）
        best: float | None = None
        best_ts = -1
        for r in (order_rows or []):
            if r.get("symbol") != symbol:
                continue
            ts = int(r.get("orderTime") or 0)
            p = float(r.get("price") or 0)
            if p > 0 and ts >= best_ts:
                best, best_ts = p, ts
        return best

    def _sweep_protective_stops(self) -> int:
        """定期校验各账户真实持仓的交易所侧保护单，缺失则补挂。真自愈。

        为什么必须有这一轮：executor 只在本程序自己下单成功后才挂保护单。
        以下情况都会漏挂，且不会自己好：
          - 挂单当时网络/接口报错（代码里重试一次仍失败）
          - 程序停机期间仓位已在交易所存在（重启后没人给他挂）
          - 手工在交易所开了仓
        所以对账要用**交易所真实持仓**，而不是我们自己的 exec_order。

        限频：至少间隔 protective_sweep_sec 秒跑一次（默认 60）。
        每账户每品种每方向一个 API 调用，间隔太短会打爆权重。
        返回本轮新挂/刷新的保护单数量。
        """
        if not self.cfg.is_live:
            return 0  # paper 无真实仓位，不炒作
        now = time.time()
        if now - self.last_protective_sweep < self.protective_sweep_sec:
            return 0
        self.last_protective_sweep = now

        fixed = 0
        for acct in self.account_names:
            ex = self.executors.get(acct)
            syncer = getattr(ex, "_sync_protective_stop", None)
            client = getattr(ex, "client", None)
            if not callable(syncer) or client is None:
                continue
            try:
                risk = client.get_position_risk()  # 不带 symbol = 全部持仓
            except Exception as e:  # noqa: BLE001 查不到就下轮再试
                self.log(f"⚠ [保护单巡检] {acct} 查持仓失败: {type(e).__name__}")
                continue
            seen: set[str] = set()
            for p in risk or []:
                sym = str(p.get("symbol") or "")
                if not sym or sym in seen:
                    continue
                amt = abs(float(p.get("positionAmt") or 0))
                if amt <= 1e-12:
                    continue
                ps = str(p.get("positionSide") or "").upper()
                # 单向模式返回 BOTH，需用 positionAmt 符号判方向
                if ps in ("LONG", "SHORT"):
                    side = ps
                else:
                    side = "LONG" if float(p.get("positionAmt") or 0) > 0 else "SHORT"
                seen.add(sym)
                try:
                    if syncer(sym, side):
                        fixed += 1
                except Exception as e:  # noqa: BLE001 单个品种失败不影响其他
                    self.log(f"⚠ [保护单巡检] {acct} {sym} {side} 失败: "
                             f"{type(e).__name__}: {str(e)[:100]}")
        if fixed:
            self.log(f"🛡 [保护单巡检] 本轮新增/刷新 {fixed} 张交易所侧止损")
        return fixed

    def _check_stop_loss(self, results: dict[str, Any]) -> int:
        """每轮扫描各账户持仓，触发的止损自动 reduceOnly 平仓。返回平仓笔数。"""
        order_rows = []
        order_res = results.get("order")
        if order_res and getattr(order_res, "rows", None):
            order_rows = order_res.rows
        fired = 0
        for acct in self.account_names:
            guard = self.stop_loss_guards.get(acct)
            if guard is None or guard.threshold_pct <= 0:
                continue
            positions = self._positions_with_cost(acct)
            if not positions:
                continue

            def price_getter(sym: str, _a: str = acct) -> float | None:
                return self._stop_loss_price(_a, sym, order_rows)

            # 【2026-12-24】保本损：每轮（15s）更新 arm 状态后把止损价改为保本价。
            # 比只靠保护单巡检（60s）更及时，价格尖峰不依赖交易所下单节奏。
            be_buf = float(getattr(self.cfg, "breakeven_buffer_pct", 0) or 0)
            sl_pct = float(getattr(self.cfg, "stop_loss_pct", 0) or 0)
            for p in positions:
                be_trig = atr.effective_trigger_pct(p.symbol, self.cfg)
                if be_trig <= 0:
                    continue
                try:
                    pr = price_getter(p.symbol)
                except Exception:  # noqa: BLE001 取价失败按未触发处理
                    pr = None
                armed = breakeven.update(
                    self.store, acct, p.symbol, p.side,
                    p.entry_price, pr, be_trig)
                # 只有已 arm 才接管止损价；未 arm 走原 -threshold_pct 判定，
                # 避免原因文案把普通止损写成「保本止损」。
                p.stop_price = (breakeven.effective_stop(
                    p.entry_price, p.side, sl_pct, True, be_buf)
                    if armed else None)

            events = guard.scan(positions, price_getter)
            for ev in events:
                # 用实际持仓量直接构造平仓决策，不再走 B2 映射（否则数量被缩小平不掉）
                action = f"CLOSE_{ev.side}"
                close_sig = FollowSignal(
                    symbol=ev.symbol, position_side=ev.side, action=action,
                    qty=ev.qty,
                    # 成交方向：平多=SELL(-1)、平空=BUY(+1)。此前写成同向，
                    # live 止损会 BUY LONG 反而加仓（2026-12-27 修复）。
                    direction=(-1 if ev.side == "LONG" else 1),
                    price=ev.current_price, order_time=int(time.time() * 1000),
                    confidence=Confidence.HIGH, status=SignalStatus.READY,
                    reason=ev.reason, rule="stop_loss",
                    dedup_key=f"stoploss:{acct}:{ev.symbol}:{ev.side}:{int(time.time())}",
                )
                self.store.insert_signal({
                    "dedup_key": close_sig.dedup_key, "account": acct,
                    "order_time": close_sig.order_time, "symbol": ev.symbol,
                    "action": action, "target_notional": ev.qty * ev.current_price,
                    "confidence": "high", "status": "approved", "reason": ev.reason,
                })
                with self.store._db() as c:
                    sid = c.execute("SELECT id FROM follow_signal WHERE dedup_key=?",
                                    (close_sig.dedup_key,)).fetchone()
                dec = Decision(True, close_sig, qty=ev.qty, leverage=1.0,
                               notional=ev.qty * ev.current_price, reason=ev.reason,
                               signal_id=int(sid["id"]) if sid else None)
                res = self.executors[acct].execute(dec)
                if res.ok:
                    fired += 1
                    self.log(f"🛑 [止损执行] [{acct}] {ev.symbol} {ev.side} "
                             f"qty={ev.qty:.6f} @ {ev.current_price:.8g} 已发平仓单")
                    # 进程内止损已把仓平掉，交易所侧那张保护单必须跟着撤，
                    # 否则残留一张 closePosition 单会在下次开仓时立刻误触发。
                    canceller = getattr(self.executors[acct], "cancel_protective", None)
                    if callable(canceller):
                        try:
                            canceller(ev.symbol, ev.side)
                        except Exception as ce:  # noqa: BLE001 撤单失败不影响主流程
                            self.log(f"⚠ [止损] 撤保护单失败 [{acct}] {ev.symbol}: "
                                     f"{type(ce).__name__}")
                else:
                    self.log(f"✗ [止损执行失败] [{acct}] {ev.symbol} {ev.side}: {res.reason}")
        if fired:
            self.store.set_meta("last_stop_loss_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return fired

    def _exposure(self, symbol: str, account: str | None = None) -> tuple[float, float]:
        """从该账户「真实成交」统计当前敞口（双账户隔离）。

        为什么不用 follow_signal.target_notional：那是闸门截尾后的**意图**金额，
        被拒单、MIN_NOTIONAL 取整归零、以及后续平仓都不会扣回，累计会虚高。
        2026-12-27 实测 sub1/sub2 的 BTC 意图累计 250/250 把集中度闸门锁死，
        而交易所实际只有 0.004 BTC（约 196 USDT）—— 越跟越满，新单全拒。

        口径：只统计 status IN ('paper_filled','live_submitted') 且 filled_qty>0 的
        成交，名义 = filled_qty × avg_price（无 avg_price 用 0 跳过），
        减仓/平仓按同一名义扣减。与 _my_position 同源（exec_order + follow_signal）。
        """
        with self.store._db() as c:
            if account is None:
                rows = c.execute(
                    "SELECT e.filled_qty, e.avg_price, f.symbol, f.action "
                    "FROM exec_order e LEFT JOIN follow_signal f ON e.signal_id=f.id "
                    "WHERE e.status IN ('paper_filled','live_submitted')"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT e.filled_qty, e.avg_price, f.symbol, f.action "
                    "FROM exec_order e LEFT JOIN follow_signal f ON e.signal_id=f.id "
                    "WHERE e.status IN ('paper_filled','live_submitted') AND e.account=?",
                    (account,),
                ).fetchall()
        total = 0.0
        sym_total = 0.0
        for r in rows:
            qty = float(r["filled_qty"] or 0)
            price = float(r["avg_price"] or 0)
            sym = r["symbol"]
            if qty <= 0 or price <= 0 or not sym:
                continue
            n = qty * price
            act = (r["action"] or "")
            if act.startswith(("CLOSE", "REDUCE")):
                total = max(0.0, total - n)
                if sym == symbol:
                    sym_total = max(0.0, sym_total - n)
            else:
                total += n
                if sym == symbol:
                    sym_total += n
        return total, sym_total

    def run_once(self):
        out = self.run_round()
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))

    def run_loop(self):
        while True:
            try:
                self.run_round()
            except KeyboardInterrupt:
                self.log("收到中断，退出")
                break
            except Exception as e:  # noqa: BLE001
                self.log(f"✗ 轮次异常 {type(e).__name__}: {str(e)[:200]}")
                # 【2026-12-08 修复】旧实现这里直接调 store.mark_fetch_fail，
                # 一旦 DB 本身出问题（磁盘满/文件被删/权限），第二次异常会从 except
                # 里抛出 → run_loop 退出 → 进程死。2026-12-01 的 err log 就是这条：
                # "sqlite3.OperationalError: unable to open database file"。
                # 告警写入是尽力而为，失败也绝不能中断常驻循环。
                try:
                    self.store.mark_fetch_fail("daemon", f"{type(e).__name__}: {str(e)[:200]}")
                except Exception as db_err:  # noqa: BLE001
                    self.log(f"✗ [兜底] 记录轮次异常失败（忽略，继续常驻）: "
                             f"{type(db_err).__name__}: {str(db_err)[:160]}")
            time.sleep(self.cfg.health.poll_interval_sec)
        # 退出前把未关闭窗口的汇总发出，避免最后几笔通知丢失
        self.flush_all_digests()

    def run_replay(self):
        """离线回放全部 fixtures，逐条验证状态机，不执行真实下单。"""
        assert isinstance(self.source, ReplaySource), "replay 需要 CT_REPLAY_MODE=true"
        self.log("=== 离线回放模式（paper，无网络）===")
        while not self.source.exhausted:
            self.run_round()
        print("\n=== 回放结束：镜像仓位快照 ===")
        print(json.dumps(self.sm.snapshot(), ensure_ascii=False, indent=2))
        print("\n=== DB 统计 ===")
        print(json.dumps(self.store.stats(), ensure_ascii=False, indent=2))

    def run_health(self):
        h = self.source.check_health()
        print(json.dumps(h, ensure_ascii=False, indent=2, default=str))
        # 退出码三态（独立 cron/health program 消费，不接项目 scheduler——
        # scheduler 把非 0 判"任务失败"会误报管理员邮件，见 AGENTS.md deaf31f）：
        #   0 = 健康或交易员静默（常态，不告警）
        #   1 = 数据源故障（连续失败 / 成功时钟陈旧，需立即处理）
        #   2 = 数据缺口（catchup 触及页数上限未接上基线，择机人工补采）
        # gap 用独立码 2 而非 1：两者处置优先级不同，告警文案应可区分。
        if not h["source_healthy"]:
            return 1
        if h.get("gap_detected"):
            return 2
        return 0


def _extract_aum(detail: dict[str, Any]) -> float | None:
    # 真实接口（2026-11-26 核验）给的是 aumAmount / marginBalance；
    # copyAum 是跟单者资金、不是交易员自有 AUM，故不取值。
    for k in ("aumAmount", "totalEquity", "aum", "totalAsset", "accountBalance",
              "totalBalance", "equity", "marginBalance"):
        v = detail.get(k)
        if v is not None:
            try:
                f = float(v)
                if f > 0:
                    return f
            except (ValueError, TypeError):
                pass
    # 嵌套 data
    for v in detail.values():
        if isinstance(v, dict):
            return _extract_aum(v)
    return None


def main():
    ap = argparse.ArgumentParser(description="自动跟单程序 COPYTRADE-AUTO-001")
    ap.add_argument("--once", action="store_true", help="跑一轮")
    ap.add_argument("--loop", action="store_true", help="常驻轮询")
    ap.add_argument("--replay", action="store_true", help="离线回放 fixtures")
    ap.add_argument("--health", action="store_true", help="输出双时钟健康状态")
    ap.add_argument("--kill", action="store_true", help="开启熔断哨兵（拒新单，不需重启）")
    ap.add_argument("--unkill", action="store_true", help="移除熔断哨兵（恢复新单）")
    args = ap.parse_args()

    kill_path = Path(__file__).parent / "data" / "KILL_SWITCH"
    # 若显式指定了数据库目录（测试/多实例），哨兵跟随该目录
    db_env = Config.load().database_url
    if db_env:
        kill_path = Path(db_env).expanduser().resolve().parent / "KILL_SWITCH"
    if args.kill or args.unkill:
        kill_path.parent.mkdir(parents=True, exist_ok=True)
        if args.kill:
            kill_path.write_text(f"killed at {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
            print(f"🛑 熔断已开启：{kill_path}（下一轮生效）")
        else:
            kill_path.unlink(missing_ok=True)
            print(f"✅ 熔断已解除：{kill_path}（下一轮生效）")
        return

    cfg = Config.load()
    if args.replay:
        from dataclasses import replace
        cfg = replace(cfg, replay_mode=True)
    daemon = CopyTradeDaemon(cfg)
    if args.health:
        sys.exit(daemon.run_health())
    if args.replay:
        daemon.run_replay()
    elif args.loop:
        daemon.run_loop()
    else:
        daemon.run_once()


if __name__ == "__main__":
    main()
