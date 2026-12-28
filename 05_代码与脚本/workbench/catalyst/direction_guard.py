"""催化剂方向守卫（CCKLINE-P1-20261228 刀 C）。

根因（只读实测 2026-12-28）：
- Lido 基础设施入侵（cid 125882/125841/126485）：规则层 `rule_event_type='security'`
  但 AI 层写成 `ai_event_type='listing'`、`ai_sentiment='bullish'` → 利空被渲染成利好。
- ARB 投资人转币到交易所（cid 123838/123797/123822/123800）：标题写明转入交易所，
  `ai_sentiment='bullish'` / `impact_direction='bullish'` → 抛压被判利好。
- 事件流 `/api/catalysts` 同一新闻 3~4 家媒体改写标题重复（Tezos / Umbra），
  且不同转载情绪冲突（bullish vs neutral）。

设计原则：**规则层优先于 AI 情绪**，且展示/查询层统一走本模块，避免与入库层漂移。
只做「明显反向」的纠偏（security/转交易所 → bearish），不臆造新方向。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .models import _normalize_text

# 同一新闻跨媒体转载聚类键：剥离媒体前缀/日期/标点后取核心句前 44 字
# （DB 标题常被截断到 ~90 字符并带 '...'，各家媒体截断位置不同，64 字过长会导致同源聚不上）
_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_CLUSTER_KEY_LEN = 44


def event_cluster_key(title: str | None) -> str:
    """事件流去重键：归一化标题后去掉标点空白，取核心句签名。"""
    norm = _normalize_text(title or "")
    clean = _PUNCT_RE.sub("", norm).lower()
    return clean[:_CLUSTER_KEY_LEN]


# 占位/无实质内容标题（DB 存量形态：'null' / 'TL;DR' / '作者：律动' 等）
_PLACEHOLDER_TITLE_RE = re.compile(
    r"^(?:tl;?dr|作者[:：]?\S{0,12}|编译[:：]?\S{0,12}|快讯|资讯|转载|来源[:：]?\S{0,12})$",
    re.IGNORECASE,
)


def is_meaningful_event_title(title: str | None) -> bool:
    """标题是否具备实质事件信息，过滤 DB 中的占位/纯署名脏行。"""
    raw = (title or "").strip()
    if not raw or raw.lower() == "null":
        return False
    clean = _PUNCT_RE.sub("", _normalize_text(raw)).lower()
    if len(clean) < 8:
        return False
    return not _PLACEHOLDER_TITLE_RE.match(clean)

BEARISH_EVENT_TYPES = frozenset({"security", "delisting", "hack", "exploit", "attack"})

# 明确利空语义（用于覆盖 AI 的 bullish 误判）
_BEARISH_TITLE_RE = re.compile(
    r"(?:"
    r"被盗|黑客|漏洞|遭攻击|受到攻击|攻击事件|入侵|被黑|钓鱼|跑路|暂停|下线|关闭|清退|"
    r"转入(?:交易所|币安|okx|bybit|coinbase)|转(?:入|至)(?:币安|交易所)|"
    r"转入(?:cex|热钱包)|投资者?转|大额转(?:入|至)(?:交易所|币安)|"
    r"hacked|exploit(?:ed)?|stolen|breach|rug\s*pull|delist(?:ed|ing)?|"
    r"transfer(?:red)?\s+(?:to|into)\s+(?:binance|exchange)"
    r")",
    re.IGNORECASE,
)

# security 类别中的「非利空」语义：机构能力建设/恢复重开/安全研究报告。
# 线上实测（2026-12-28）：rule_event_type=security 一刀切 bearish 会把
# 韩国 FSEC 扩大应急体系、Kai Finance 重开未受影响金库提款、微软 AI 攻击研究报告误标利空。
_SAFE_SECURITY_RE = re.compile(
    r"(?:"
    r"组织调整|扩大网络安全|应急体系|应急响应|加强(?:网络)?安全|完善.{0,6}安全|"
    r"重新开放|重开|恢复(?:提款|开放|服务|运营)|解除|修复|"
    r"报告称|发布报告|研究报告|白皮书|安全提醒|防范|防护|"
    r"reopen(?:ed|ing)?|resum(?:ed|ing)|restor(?:ed|ing)|recover(?:ed|ing)|"
    r"report(?:ed|s)?\s+that|research\s+report|security\s+report"
    r")",
    re.IGNORECASE,
)

# 强损失语义：即便标题含恢复/报告措辞，出现真实入侵/被盗仍按利空
_HARD_LOSS_RE = re.compile(
    r"被盗|资金损失|损失\s*\d|遭(?:到)?(?:入侵|攻击)|"
    r"hacked|exploited|stolen|drained",
    re.IGNORECASE,
)

# 稳定币/锚定价区间：用 $0.9998 这类价格给交易参数无意义
_STABLE_PRICE_LO, _STABLE_PRICE_HI = 0.90, 1.10

# 与传统上市公司同名的「代币化股票 / 股票主题 meme / 衍生品」代理资产。
# 线上实测（2026-12-28）：SpaceX 星舰试飞 → SPACEX4200($0.00004) A 级；
# Strategy 买 BTC → MSTR2100($0.013) A 级；Meta 与 LG 合作芯片 → Metadium($0.0058) A 级。
# 这类公司新闻无法为同名链上代理资产提供有效交易参数。
_EQUITY_PROXY_NAME_RE = re.compile(
    r"(?:"
    r"tokenized\s+stock|tokenized\s+security|\(derivatives\)|"
    r"backpack\s+securities|robinhood\s+token|securitize|dinari|"
    r"spac[e]?x\s*4200|mstr\s*2100|metadium"
    r")",
    re.IGNORECASE,
)

# 只有当标题确实描述该代币自身链上/发行事件时，才保留代理资产交易参数
_ONCHAIN_SELF_EVENT_RE = re.compile(
    r"(?:"
    r"代币|链上|合约|钱包|空投|解锁|上线(?:交易所|合约|主网)|发行|增发|销毁|"
    r"token|mint|airdrop|unlock|listing|on-?chain|smart\s+contract|"
    r"burn|tokenomics"
    r")",
    re.IGNORECASE,
)


def is_equity_news_proxy_asset(asset_name: str | None, title: str | None) -> bool:
    """是否属于「传统公司新闻误连同名代币化/主题代理资产」。"""
    name = asset_name or ""
    if not _EQUITY_PROXY_NAME_RE.search(name):
        return False
    text = title or ""
    return not bool(_ONCHAIN_SELF_EVENT_RE.search(text))


def guard_event_direction(
    title: str | None,
    rule_event_type: str | None = None,
    ai_event_type: str | None = None,
    ai_sentiment: str | None = None,
    direction: str | None = None,
) -> tuple[str | None, str | None]:
    """返回 (校正后方向, 校正原因)；无需纠偏时原因返回 None。

    方向口径：bullish / bearish / neutral。
    """
    cur = (direction or ai_sentiment or "").strip().lower()
    rule = (rule_event_type or "").strip().lower()
    ai_ev = (ai_event_type or "").strip().lower()
    text = title or ""

    # ① 规则层 security/delisting 优先：但 security 中「机构建设/恢复重开/安全研究报告」
    #    属非利空语义，仅当无强损失词时才豁免一刀切
    if rule in BEARISH_EVENT_TYPES and cur != "bearish":
        security_exempt = (
            rule == "security"
            and _SAFE_SECURITY_RE.search(text)
            and not _HARD_LOSS_RE.search(text)
        )
        if not security_exempt:
            return "bearish", f"rule_event_type={rule} 优先于 AI 判定"

    # ② 标题明确利空语义（安全事件 / 转入交易所）覆盖 bullish
    if cur == "bullish" and _BEARISH_TITLE_RE.search(text):
        return "bearish", "标题含利空语义（安全事件/转入交易所）覆盖 bullish"

    # ③ AI 事件类型本身是 security 但情绪写成 bullish
    if ai_ev in BEARISH_EVENT_TYPES and cur == "bullish":
        return "bearish", f"ai_event_type={ai_ev} 与 bullish 互斥"

    return (cur or None), None


def dedup_events(events: list[dict]) -> tuple[list[dict], int]:
    """事件流跨媒体去重：按归一化标题聚类，合并关联标的，保留最新一条为主卡。

    返回 (去重后事件列表, 被合并掉的转载条数)。
    """
    grouped: dict[str, dict] = {}
    for e in events:
        key = event_cluster_key(e.get("title_cn") or e.get("title"))
        if not key:
            continue
        if key not in grouped:
            e["cluster_size"] = 1
            e["variant_titles"] = []
            grouped[key] = e
        else:
            lead = grouped[key]
            lead["cluster_size"] += 1
            if len(lead["variant_titles"]) < 4 and e.get("title") != lead.get("title"):
                lead["variant_titles"].append(e.get("title"))
            seen_ids = {a.get("asset_id") for a in (lead.get("related_assets") or [])}
            for a in (e.get("related_assets") or []):
                if a.get("asset_id") not in seen_ids:
                    lead.setdefault("related_assets", []).append(a)
                    seen_ids.add(a.get("asset_id"))
            lead["n_assets"] = len(lead.get("related_assets") or [])
    return list(grouped.values()), len(events) - len(grouped)


def is_tradable_price(price: float | None) -> bool:
    """价格能否作为可动作交易参数（排除稳定币锚定价、NaN/非正数）。"""
    if price is None:
        return True  # 无价格不是价格错误
    try:
        v = float(price)
    except (TypeError, ValueError):
        return False
    if v != v or v <= 0:  # NaN / 非正
        return False
    return not (_STABLE_PRICE_LO <= v <= _STABLE_PRICE_HI)


def is_expired(expires_at, now: datetime | None = None) -> bool:
    """信号是否已过有效期（字符串或 datetime 均可）。"""
    if expires_at is None:
        return False
    if isinstance(expires_at, str):
        s = expires_at.replace("Z", "+00:00")
        try:
            expires_at = datetime.fromisoformat(s)
        except ValueError:
            return False
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return expires_at < now


def guard_signal(sig: dict) -> dict:
    """在返回层对单条催化剂信号应用方向 + 价格 + 过期守卫（原地修改并返回）。"""
    guard = guard_event_direction(
        title=sig.get("catalyst_title") or sig.get("catalyst_title_cn") or sig.get("title"),
        rule_event_type=sig.get("rule_event_type"),
        ai_event_type=sig.get("event_type") or sig.get("ai_event_type"),
        ai_sentiment=sig.get("ai_sentiment"),
        direction=sig.get("ai_sentiment"),
    )
    if guard[1]:
        sig["ai_sentiment_raw"] = sig.get("ai_sentiment")
        sig["ai_sentiment"] = guard[0]
        sig["direction_guard_reason"] = guard[1]
        sig["direction_overridden"] = True

    ep = sig.get("entry_price")
    if ep is not None and not is_tradable_price(ep):
        sig["entry_price_raw"] = ep
        sig["entry_price"] = None
        sig["rr_ratio"] = None
        sig["price_guard_reason"] = "稳定币/非法锚定价不作为交易参数"

    # 传统公司新闻误连同名代币化股票/股票主题代理资产：不得作为 A/B 可动作交易参数
    title = sig.get("catalyst_title") or sig.get("catalyst_title_cn") or sig.get("title")
    if is_equity_news_proxy_asset(sig.get("asset_name"), title):
        sig["tier_raw"] = sig.get("tier")
        if sig.get("tier") in ("A", "B"):
            sig["tier"] = "C"
        sig["proxy_stock_guard"] = True
        sig["tier_guard_reason"] = "公司新闻与同名代币化/主题代理资产不匹配，交易参数不可用"
        for k in ("entry_price", "stop_loss", "take_profit", "rr_ratio"):
            if sig.get(k) is not None:
                sig[k + "_raw"] = sig[k]
                sig[k] = None
        sig["price_guard_reason"] = sig.get("price_guard_reason") or "同名代理资产不作为交易参数"

    if is_expired(sig.get("expires_at")):
        sig["expired_guard"] = True
        sig["actionable"] = False
    return sig
