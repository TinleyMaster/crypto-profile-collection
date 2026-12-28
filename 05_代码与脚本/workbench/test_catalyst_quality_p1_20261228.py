"""刀 C 注入测试：催化剂方向/去重/关联代币/过期与价格闸门（2026-12-28）。"""
from __future__ import annotations

import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.platform == "win32" and "fcntl" not in sys.modules:
    _m = types.ModuleType("fcntl")
    _m.flock = lambda *a, **k: None
    _m.LOCK_EX, _m.LOCK_UN, _m.LOCK_NB = 2, 8, 4
    sys.modules["fcntl"] = _m

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts" / "src"))

from catalyst.direction_guard import (  # noqa: E402
    dedup_events, event_cluster_key, guard_event_direction, guard_signal,
    is_meaningful_event_title,
)
from catalyst.linker import map_pairs_to_asset_ids  # noqa: E402

PASS = 0
FAIL = 0


def check(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


print("=== 1. 方向守卫（Lido / ARB 实物标题） ===")
lido = guard_event_direction(
    "PANews 12月25日消息，Lido发文表示，在调查发现基础设施遭到入侵后，节点运营商Launchnodes已采取预防措施",
    rule_event_type="security", ai_event_type="listing", ai_sentiment="bullish", direction="bullish",
)
check(lido == ("bearish", "rule_event_type=security 优先于 AI 判定"), "Lido 安全事件 security 优先纠偏", str(lido))

arb = guard_event_direction(
    "PANews 12月24日消息，一位在 2024 年获得 2.13 亿枚 ARB 分配的 Arbitrum 投资人，在4小时前将6061万枚ARB转入交易所",
    rule_event_type="funding", ai_event_type="funding", ai_sentiment="bullish", direction="bullish",
)
check(arb[0] == "bearish" and arb[1], "ARB 转入交易所纠偏为 bearish", str(arb))

neutral = guard_event_direction("某项目完成升级", rule_event_type="tech_upgrade", ai_sentiment="neutral")
check(neutral == ("neutral", None), "正常中性事件不误伤", str(neutral))

print("=== 2. 事件流跨媒体去重键 ===")
tezos_a = "PANews 12月27日消息，据Cointelegraph报道，Tezos希望量子保护功能在2月底前上线，目前已有两项升级提案进入投票。"
tezos_b = "火星财经消息，据 Cointelegraph 报道，Tezos 希望量子保护功能在 2 月底前上线，目前已有两项升级提案进入投票。"
tezos_c = "ChainCatcher 消息，据 The Fintech Times 报道，Tezos 计划于 2027 年初分阶段推出后量子主网升级。"
check(event_cluster_key(tezos_a) == event_cluster_key(tezos_b), "Tezos 同新闻跨媒体聚为同簇",
      f"{event_cluster_key(tezos_a)} vs {event_cluster_key(tezos_b)}")
check(event_cluster_key(tezos_a) != event_cluster_key(tezos_c), "Tezos 不同事件不误合并")

_injected = [
    {"catalyst_id": 1, "title": tezos_a, "related_assets": [{"asset_id": 1, "symbol": "XTZ"}]},
    {"catalyst_id": 2, "title": tezos_b, "related_assets": [{"asset_id": 1, "symbol": "XTZ"},
                                                            {"asset_id": 2, "symbol": "BTC"}]},
    {"catalyst_id": 3, "title": tezos_c, "related_assets": [{"asset_id": 1, "symbol": "XTZ"}]},
]
_dedup, _removed = dedup_events(_injected)
check(_removed == 1 and len(_dedup) == 2, "注入 3 条 Tezos 转载 → 收敛为 2 条、移除 1 条", str(_removed))
check(len(_dedup[0]["related_assets"]) == 2 and _dedup[0]["cluster_size"] == 2,
      "同簇关联标的合并补齐（XTZ+BTC）", str(_dedup[0]["related_assets"]))

print("=== 3. 非代币缩写拦截（BRCA / DEX） ===")
class _StubConn:
    def execute(self, *a, **k):
        raise AssertionError("BRCA/DEX 必须硬拦，不得查库")

check(map_pairs_to_asset_ids(["BRCAUSDT", "DEXUSDT"], _StubConn()) == [],
      "BRCA/DEX 硬拦且未查库")

print("=== 4. 信号守卫（过期 / 稳定币价格） ===")
past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
sig = {
    "catalyst_title": "USDC 大额入场", "ai_sentiment": "bullish",
    "entry_price": 0.9998, "rr_ratio": 3.2, "expires_at": past,
}
guard_signal(sig)
check(sig["ai_sentiment"] == "bearish" or sig.get("direction_overridden") is True or sig.get("expired_guard") is True,
      "信号守卫执行（方向/过期/价格）", str(sig))
check(sig["entry_price"] is None and sig["rr_ratio"] is None and sig.get("price_guard_reason"),
      "稳定币锚定价被剔除且不输出盈亏比", str(sig))
check(sig.get("expired_guard") is True and sig.get("actionable") is False,
      "过期信号标记不可动作", str(sig))

print("=== 5. 真实 DB 接口实测 ===")
env_path = HERE.parent / "scripts" / ".env"
s = env_path.read_text(encoding="utf-8")
m = re.search(r"^DATABASE_URL=(.*)$", s, re.M)
if not m:
    raise RuntimeError("缺少 DATABASE_URL")
os.environ["DATABASE_URL"] = m.group(1).strip().strip('"').strip("'")
from flask import Flask  # noqa: E402
import app as APP  # noqa: E402
import catalyst.routes as CR  # noqa: E402

flask_app = Flask(__name__)
flask_app.register_blueprint(CR.catalyst_bp)
c = flask_app.test_client()
c_app = APP.app.test_client()

r = c_app.get("/api/catalysts?limit=50&window_days=14")
check(r.status_code == 200, "/api/catalysts 200", str(r.status_code))
d = (r.get_json() or {}).get("data") or {}
evs = d.get("events") or []
check(all(str(e.get("title") or "").strip().lower() != "null" for e in evs), "事件流无 'null' 标题")
check(isinstance(d.get("dedup_removed"), int), "事件流返回去重计数 dedup_removed",
      f"dedup_removed={d.get('dedup_removed')}")
bad_dir = [e for e in evs if (e.get("direction") == "bullish"
           and ((e.get("rule_event_type") or "").lower() in ("security", "delisting")
                or "转入交易所" in (e.get("title") or "")))]
check(len(bad_dir) == 0, "事件流无 security/转交易所误标 bullish", str([(x["catalyst_id"], x["title"][:40]) for x in bad_dir][:5]))

r2 = c.get("/api/catalyst/signals?limit=50&status=open")
check(r2.status_code == 200, "/api/catalyst/signals 200", str(r2.status_code))
sigs = (r2.get_json() or {}).get("data") or []
expired = [x for x in sigs if x.get("expired_guard")]
check(len(expired) == 0, "默认 open 信号无过期残留", str([(x.get("signal_id"), x.get("expires_at")) for x in expired][:5]))
bad_price = [x for x in sigs if x.get("entry_price") is not None and 0.9 <= float(x["entry_price"]) <= 1.1]
check(len(bad_price) == 0, "默认 open 信号无稳定币锚定交易参数", str([(x.get("signal_id"), x.get("entry_price")) for x in bad_price][:5]))

print("=== 6. 线上实测新缺陷回归（刀 E：2026-12-28 部署后） ===")
fsec = [
    "火星财经消息，12 月 28 日，韩国金融安全院（FSEC）28 日宣布进行组织调整，扩大网络安全应急体系，将网络安全事件调查团队由 1 个增至 2 个，并新设...",
    "PANews 12月28日消息，韩国金融安全院（FSEC）28日宣布进行组织调整，扩大网络安全应急体系，将网络安全事件调查团队由1个增至2个，并新设威胁主动应对...",
    "BlockBeats 消息，12 月 28 日，韩国金融安全院（FSEC）28 日宣布进行组织调整，扩大网络安全应急体系，将网络安全事件调查团队由 1 个增至 ...",
]
check(len({event_cluster_key(t) for t in fsec}) == 1,
      "FSEC 三家媒体不同截断标题聚为同簇")
_fsec_dedup, _fsec_removed = dedup_events([{"catalyst_id": i + 1, "title": t} for i, t in enumerate(fsec)])
check(_fsec_removed == 2 and len(_fsec_dedup) == 1, "FSEC 3 条转载收敛为 1 条", str(_fsec_removed))

guard_cases = [
    ("FSEC 扩大网络安全应急体系", fsec[0], "security", None),
    ("Kai 重开未受影响金库提款(EN)",
     "Kai Finance has reopened withdrawals from vaults not affected by the attack. Acc...", "security", None),
    ("Kai 重开未受影响金库提款(CN)",
     "Foresight News 消息，Sui 上杠杆收益协议 Kai Finance 发推表示，其已重新开放未受攻击影响的 Kai 金库提款，其中包括 WAL、L...", "security", None),
    ("微软 AI 攻击研究报告(CN)",
     "PANews 12月28日消息，微软安全博客近日发布报告称，研究人员发现数百台配置不当并暴露在公网的智能体攻击框架（AOF）服务器...", "security", None),
    ("微软 AI 攻击研究报告(EN)",
     "Microsoft reported that hackers used AI agents to attack 25 financial targets in...", "security", None),
]
for name, title, rule, ai in guard_cases:
    g = guard_event_direction(title, rule_event_type=rule, ai_sentiment=ai)
    check(g[0] != "bearish", f"{name} 不误标 bearish", str(g))

deb = guard_event_direction(
    "DeBank 在 X 平台发文确认，其付费消息功能此前出现一处软件漏洞，导致部分账户自动发送消息并扣款",
    rule_event_type="security", ai_sentiment="bullish",
)
check(deb[0] == "bearish", "真实漏洞事件仍纠偏 bearish", str(deb))
lido_hard = guard_event_direction(
    "Lido 在调查发现基础设施遭到入侵后，节点运营商已采取预防措施",
    rule_event_type="security", ai_sentiment="bullish",
)
check(lido_hard[0] == "bearish", "真实入侵事件仍纠偏 bearish", str(lido_hard))

for t in ("null", "TL;DR", "作者：律动", "快讯", "ab"):
    check(not is_meaningful_event_title(t), f"占位标题被过滤: {t}")
check(is_meaningful_event_title(fsec[0]), "正常新闻标题保留")
check(all(str(e.get("title") or "").strip().lower() not in ("tl;dr", "作者：律动")
          for e in evs), "真实事件流无占位标题残留")

print(f"\n结果: {PASS} passed / {FAIL} failed")
sys.exit(1 if FAIL else 0)
