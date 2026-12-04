"""
chain_holder_snapshot_solana 上游限流短路回归测试（2026-12-04）。

背景：Helius 5 把 key 配额耗尽时，旧逻辑把 rate_limited 当普通单币失败，
逐币重试 20 次 → 熔断 → 任务 failed 误报，且剩余 280 币统计消失。
本测试全部离线（不连 DB、不发网络请求），覆盖三层修复：

  A. solana_client  key 去重 / 全 key 冷却时不发请求
  B. scrape         rate_limited 传特殊退出码 75
  C. batch          run_single 识别 75 / 顺序与并发短路 / skipped 统计 / 状态判定

运行：python test_chain_holder_rate_limit_20261204.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "scripts" / "bin"
SRC = ROOT / "scripts" / "src"
for p in (str(SRC), str(BIN)):
    if p not in sys.path:
        sys.path.insert(0, p)

import phase_chain_holder_batch as batch  # noqa: E402
import phase_chain_holder_scrape as scrape  # noqa: E402
from crypto_research.clients.solana_client import SolanaClient  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"  OK  {label}")


# ── A. solana_client ────────────────────────────────────────
print("[A] solana_client key 去重 + 全冷却短路")
c = SolanaClient(api_key="k1,k1,k2,k1")
check(c.api_keys == ["k1", "k2"], f"重复 key 去重 -> {c.api_keys}")

c = SolanaClient(api_key="k1,k2")
c._key_cooldown_until = {k: time.monotonic() + 600.0 for k in c.api_keys}

def _boom(*args, **kwargs):  # noqa: ARG001
    raise AssertionError("全 key 冷却时不应再发 HTTP 请求")

c.session.post = _boom
res = c._json_rpc("getTokenSupply", ["mint"])
check(res is None, "全冷却时 RPC 返回 None")
check((c.last_error or {}).get("kind") == "rate_limited",
      f"last_error.kind=rate_limited -> {c.last_error}")
check("冷却" in (c.last_error or {}).get("detail", ""),
      "错误文案标明冷却与恢复时间")

# ── B. scrape ───────────────────────────────────────────────
print("[B] scrape 特殊退出码")
check(scrape.EXIT_UPSTREAM_RATE_LIMITED == 75,
      "EXIT_UPSTREAM_RATE_LIMITED == 75 (EX_TEMPFAIL)")
check(batch.EXIT_UPSTREAM_RATE_LIMITED == scrape.EXIT_UPSTREAM_RATE_LIMITED,
      "batch 与 scrape 的退出码常量一致")

_orig_helius = scrape._scrape_holders_helius
scrape._scrape_holders_helius = lambda *a, **kw: (None, "rate_limited")
try:
    out = scrape.scrape_holders("https://solscan.io", "AbCdEf123456789", chain="solana")
    check(out is None, "rate_limited 时 scrape_holders 返回 None")
    check(scrape._LAST_SOLANA_FAILURE_KIND == "rate_limited",
          "失败类别记录为 rate_limited（供 main 选退出码）")
finally:
    scrape._scrape_holders_helius = _orig_helius

# ── C1. batch.run_single ───────────────────────────────────
print("[C1] run_single 识别子进程退出码 75")

class _FakeProc:
    returncode = 75

    def wait(self, timeout=None):  # noqa: ARG002
        return 75

_orig_popen = batch.subprocess.Popen
batch.subprocess.Popen = lambda *a, **kw: _FakeProc()
try:
    ok, reason, kind = batch.run_single(999, "solana", timeout=1)
finally:
    batch.subprocess.Popen = _orig_popen
check((ok, kind) == (False, "rate_limited"), f"75 -> rate_limited (got {ok}, {kind})")
check("exit=75" in reason, f"失败原因保留退出码: {reason[:40]}")

# ── C2. 顺序模式短路 ────────────────────────────────────────
print("[C2] 顺序模式：第 3 币限流即短路")

class _SeqArgs:
    max_consec_fail = 20
    delay = 0

assets = [{"asset_id": i, "symbol": f"S{i}"} for i in range(1, 21)]
calls: list[int] = []

def _fake_seq(asset_id, chain, timeout):  # noqa: ARG001
    calls.append(asset_id)
    if asset_id == 3:
        return False, "exit=75 upstream", "rate_limited"
    return True, "", ""

_orig_run_single = batch.run_single
batch.run_single = _fake_seq
try:
    succ, fail, skipped, halt = batch._run_chain_sequential(
        "solana", assets, _SeqArgs(), 60)
finally:
    batch.run_single = _orig_run_single
check((succ, fail, skipped, halt) == (2, 1, 17, "rate_limited"),
      f"统计 2 成功 / 1 限流 / 17 skipped: {(succ, fail, skipped, halt)}")
check(calls == [1, 2, 3], f"第 3 币后不再提交: {calls}")

# ── C3. 并发模式短路 ────────────────────────────────────────
print("[C3] 并发模式：限流后停止提交新币")

class _ParArgs(_SeqArgs):
    workers = 3

p_calls: list[int] = []

def _fake_par(asset_id, chain, timeout):  # noqa: ARG001
    p_calls.append(asset_id)
    if asset_id == 2:
        return False, "exit=75 upstream", "rate_limited"
    return True, "", ""

batch.run_single = _fake_par
try:
    succ, fail, skipped, halt = batch._run_chain_parallel(
        "solana", assets, _ParArgs(), 60)
finally:
    batch.run_single = _orig_run_single
check(halt == "rate_limited", f"halt_kind=rate_limited (got {halt})")
check(skipped > 0 and len(p_calls) < len(assets),
      f"剩余未提交计 skipped: submitted={len(p_calls)}, skipped={skipped}")

# ── C4. 状态判定 ────────────────────────────────────────────
print("[C4] 状态判定：上游限流不再误报 failed")
cases = [
    ((0, 20, 20, 280, ["solana"]), "skipped"),
    ((0, 20, 20, 0, []), "failed"),
    ((5, 15, 20, 0, ["solana"]), "partial"),
    ((20, 0, 20, 0, []), "success"),
    ((0, 0, 0, 0, []), "success"),
]
for stats, expected in cases:
    got = batch._decide_status(*stats)[0]
    check(got == expected, f"{stats[:4]} halt={stats[4]} -> {expected} (got {got})")

print(f"\n全部通过：{PASS} 项断言")
