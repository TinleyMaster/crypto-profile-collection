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

import difflib
import re
import unicodedata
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


_TRADE_PARAM_KEYS = (
    "entry_price", "stop_loss", "take_profit", "entry_trigger",
    "entry_trigger_price", "rr_ratio",
)

# 展示层 / API 层共同拦截的占位标题（含字面 "null"）
_JUNK_TITLE_RE = re.compile(
    r"^(?:null|none|undefined|n/?a|tl;?dr|\[object object\]|"
    r"作者[:：]?\S{0,12}|编译[:：]?\S{0,12}|快讯|资讯|转载|来源[:：]?\S{0,12})$",
    re.IGNORECASE,
)


def is_displayable_title(title: str | None) -> bool:
    """标题是否可在 API / 展示层外泄（字面 null、占位、纯署名一律拦截）。"""
    raw = (title or "").strip()
    if not raw:
        return False
    return not _JUNK_TITLE_RE.match(raw)


def _as_float(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f or f <= 0 else f


def _clear_trade_params(sig: dict, reason: str) -> None:
    """清空全部交易参数并保留 *_raw 供审计追溯。"""
    for k in _TRADE_PARAM_KEYS:
        if sig.get(k) is not None:
            sig[k + "_raw"] = sig[k]
            sig[k] = None
    sig["price_guard_reason"] = sig.get("price_guard_reason") or reason


def _downgrade_tier(sig: dict, reason: str) -> None:
    if sig.get("tier") in ("A", "B"):
        sig["tier_raw"] = sig.get("tier")
        sig["tier"] = "C"
    sig["actionable"] = False
    sig["tier_guard_reason"] = sig.get("tier_guard_reason") or reason


def has_direction_price_conflict(direction: str | None, entry, stop, take_profit) -> bool:
    """方向 ↔ 入场/止损/目标一致性校验。

    bullish: stop < entry < take_profit；bearish: take_profit < entry < stop。
    仅比较实际存在的参数（缺参不算矛盾），任一既有参数违反方向即判冲突。
    """
    d = (direction or "").strip().lower()
    e = _as_float(entry)
    if d not in ("bullish", "bearish") or e is None:
        return False
    sl = _as_float(stop)
    tp = _as_float(take_profit)
    if d == "bullish":
        return (sl is not None and sl >= e) or (tp is not None and tp <= e)
    return (tp is not None and tp >= e) or (sl is not None and sl <= e)


def guard_signal(sig: dict) -> dict:
    """返回层统一守卫：类别闸门 + 方向校正 + 价格一致性 + 稳定币参数 + 标题清洗（原地修改）。"""
    from .asset_class import CRYPTO_NATIVE, classify_asset, is_actionable_asset

    # 0) 标题字面 "null" / 占位不得外泄
    for k in ("catalyst_title", "catalyst_title_cn", "title"):
        if k in sig and sig[k] is not None and not is_displayable_title(str(sig[k])):
            sig[k + "_raw"] = sig[k]
            sig[k] = None
            sig["title_guard_reason"] = "占位/字面 null 标题已拦截"

    title = sig.get("catalyst_title") or sig.get("catalyst_title_cn") or sig.get("title")
    guard = guard_event_direction(
        title=title,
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

    # 1) 资产类别闸门（结构化类别全排，非 crypto_native 一律降级并清空交易参数）
    asset_class = sig.get("asset_class") or classify_asset(
        sig.get("asset_type"), sig.get("asset_name"), sig.get("symbol"), sig.get("categories")
    )
    # asset_type 硬标记为 stablecoin 时以库表为准，避免上游 asset_class 漂移
    if (sig.get("asset_type") or "").strip().lower() == "stablecoin":
        asset_class = "stablecoin"
    sig["asset_class"] = asset_class
    if not is_actionable_asset(asset_class):
        _downgrade_tier(sig, f"资产类别={asset_class}，非原生加密标的不得进可动作池")
        _clear_trade_params(sig, f"资产类别={asset_class}，不生成交易参数")
        sig["asset_class_guard"] = True
        if asset_class == "stablecoin":
            sig["stablecoin_guard"] = True
        if is_equity_news_proxy_asset(sig.get("asset_name"), title):
            sig["proxy_stock_guard"] = True
            sig["tier_guard_reason"] = (
                (sig.get("tier_guard_reason") or "") + "；同名代理资产与公司新闻不匹配"
            ).strip("；")

    # 2) 稳定币/锚定价区间：任意交易参数落入锚定价范围即清空全部 5 项
    params = [_as_float(sig.get(k)) for k in _TRADE_PARAM_KEYS]
    if asset_class == CRYPTO_NATIVE and any(
        v is not None and _STABLE_PRICE_LO <= v <= _STABLE_PRICE_HI for v in params
    ):
        _clear_trade_params(sig, "稳定币/非法锚定价不作为交易参数")
        sig["stablecoin_guard"] = True

    # 3) 方向 ↔ 入场/止损/目标一致性：矛盾即降级 C 并标注原因
    if has_direction_price_conflict(
        sig.get("ai_sentiment"),
        sig.get("entry_price"),
        sig.get("stop_loss"),
        sig.get("take_profit"),
    ):
        _downgrade_tier(sig, "方向与入场/止损/目标价矛盾，降级待人工复核")
        _clear_trade_params(sig, "方向与交易参数矛盾，参数不可用")
        sig["direction_price_conflict"] = True
        sig["direction_price_conflict_reason"] = (
            f"{sig.get('ai_sentiment')} 方向下 stop/take_profit 与 entry_price 不满足一致性"
        )

    if is_expired(sig.get("expires_at")):
        sig["expired_guard"] = True
        sig["actionable"] = False
    return sig


# 同一事件跨媒体/跨标题的方向冲突收敛：共享 ≥2 个长度 ≥4 的稀有专名（如 Launchnodes + Lido）
_ENTITY_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{3,}")
_GENERIC_ENTITY_WORDS = frozenset({
    "according", "reported", "reports", "report", "news", "market", "crypto",
    "bitcoin", "ethereum", "platform", "protocol", "network", "security",
    "incident", "validator", "validators", "withdraw", "withdrawal", "prevent",
    "measures", "expected", "following", "during", "through", "against",
    "because", "while", "where", "which", "would", "could", "should",
    "other", "these", "those", "some", "than", "then", "them", "that",
    "this", "from", "with", "have", "been", "were", "will", "after",
    "their", "about", "more", "most", "into", "over", "says", "said",
    "panews", "blockbeats", "cointelegraph", "the", "and", "for", "not",
    "being", "withdrawn", "taken", "made", "have", "has", "also", "only",
})


def _event_signature(title: str | None) -> str:
    return event_cluster_key(title)


def _shared_entities(t1: str | None, t2: str | None) -> set[str]:
    a = {w.lower() for w in _ENTITY_TOKEN_RE.findall(t1 or "") if w.lower() not in _GENERIC_ENTITY_WORDS}
    b = {w.lower() for w in _ENTITY_TOKEN_RE.findall(t2 or "") if w.lower() not in _GENERIC_ENTITY_WORDS}
    return a & b


# P2 刀 2 / B1 + P2R-R6：catalyst_id 之外的同事件收敛指纹（通用结构化规则，不做符号名单）
# 1) 协议/治理提案编号：IIP-729 / EIP-1559 / BIP-340 / HIP-xxx ...
#    P2R-R6：排除 ERC-20 / TRC-20 / BEP-20 等通用代币标准号与年份，防止误当提案号过度合并
_PROPOSAL_CODE_RE = re.compile(r"\b([A-Z]{2,6})[- ](\d{2,6})\b")
_TOKEN_STANDARD_PREFIXES = frozenset({"ERC", "TRC", "BEP", "NEP", "SPL", "SRC"})
_MEDIA_ATTRIB_RE = re.compile(
    r"^(?:据.{0,26}?(?:消息|报道|称|表示|披露)"
    r"|[A-Za-z0-9 .&_\-]{1,30}?(?:消息|报道|称|表示|said|reports|reported)"
    r"|according to [^,，:：]{1,45})[，,：:\s]+",
    re.IGNORECASE,
)
_TITLE_NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")
_TITLE_FIELDS = ("catalyst_title", "catalyst_title_cn", "title", "title_cn")
_SAME_EVENT_STEM_RATIO = 0.72
_EVENT_PARAM_KEYS = ("entry_price", "stop_loss", "take_profit")
_SAME_EVENT_WINDOW_HOURS = 72


def _event_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in (
        "catalyst_title", "catalyst_title_cn", "title", "title_cn", "ai_summary",
    ))


def _proposal_codes(c: dict) -> set[str]:
    out = set()
    for m in _PROPOSAL_CODE_RE.finditer(_event_text(c)):
        prefix, num = m.group(1).upper(), m.group(2)
        if prefix in _TOKEN_STANDARD_PREFIXES or num.startswith("20") and len(num) == 4:
            continue  # ERC-20 等代币标准 / 年份不是治理提案号
        out.add(f"{prefix}-{num}")
    return out


def _title_stems(c: dict) -> list[str]:
    """P2R-R6：标题归一化指纹（NFKC + 大小写/标点/媒体署名归一），覆盖中英与大小写变体。"""
    out = []
    for k in _TITLE_FIELDS:
        v = c.get(k)
        if not v or not isinstance(v, str):
            continue
        s = unicodedata.normalize("NFKC", _normalize_text(v)).lower()
        s = _MEDIA_ATTRIB_RE.sub("", s)
        stem = _PUNCT_RE.sub("", s)
        if len(stem) >= 10:
            out.append(stem)
    return out


def _title_numbers(c: dict) -> set[str]:
    return set(_TITLE_NUM_RE.findall(_event_text(c)))


def _asset_key(c: dict) -> str:
    syms = c.get("symbols")
    if isinstance(syms, list) and syms:
        return "syms:" + "|".join(sorted(str(s).upper() for s in syms))
    if c.get("asset_id") is not None:
        return f"aid:{c['asset_id']}"
    if c.get("symbol"):
        return "sym:" + str(c["symbol"]).upper()
    return ""


def _event_dt(c: dict):
    for k in ("published_at", "created_at", "signal_time"):
        v = c.get(k)
        if v is None or v == "":
            continue
        try:
            if isinstance(v, datetime):
                return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
            s = str(v).replace("Z", "+00:00")
            return datetime.fromisoformat(s)
        except ValueError:
            continue
    return None


def _param_triple(c: dict) -> tuple[float, float, float] | None:
    vals = []
    for k in _EVENT_PARAM_KEYS:
        v = c.get(k)
        if v is None or v == "":
            return None
        try:
            vals.append(float(v))
        except (TypeError, ValueError):
            return None
    return tuple(vals)


def _params_equal(a, b) -> bool:
    return all(abs(x - y) <= max(1e-6, abs(x) * 1e-4) for x, y in zip(a, b))


_NO_ASSET_BUCKET = "__no_asset__"


def _asset_tokens(c: dict) -> set[str]:
    """卡片资产标识集合：多资产事件卡取 symbols 全集，单信号卡取 symbol / asset_id。"""
    syms = c.get("symbols")
    if isinstance(syms, list) and syms:
        return {"sym:" + str(s).strip().upper() for s in syms if str(s).strip()}
    out: set[str] = set()
    if c.get("symbol"):
        out.add("sym:" + str(c["symbol"]).strip().upper())
    if c.get("asset_id") is not None:
        out.add(f"aid:{c['asset_id']}")
    return out


def _asset_subset_compatible(a: dict, b: dict) -> bool:
    """P2R2-R6：同事件不同来源漏连主资产/少连关联标的时，允许资产键严格子集关系。

    结构判据（不做符号名单）：一方资产 token 集合非空且严格包含另一方。
    注意只用于跨桶候选筛选；是否真正收敛仍须强指纹（提案号 / 一致交易参数 /
    归一化标题签名）确认，避免不同事件因共享泛资产而误合。
    """
    ta, tb = _asset_tokens(a), _asset_tokens(b)
    return bool(ta and tb and (ta < tb or tb < ta))


_STRONG_MATCH_KINDS = frozenset({
    "proposal_id", "identical_trade_params", "title_signature", "title_normalized",
})


def _match_kind(i: int, j: int, cards: list[dict]) -> str | None:
    """返回同事件收敛键类型；None 表示不同事件。"""
    a, b = cards[i], cards[j]
    ka, kb = _asset_key(a) or _NO_ASSET_BUCKET, _asset_key(b) or _NO_ASSET_BUCKET
    exact_bucket = ka == kb
    # P2R2-R6：资产键不等时，仅当一方严格子集于另一方才进入指纹比对
    if not exact_bucket and not _asset_subset_compatible(a, b):
        return None
    ta, tb = _event_dt(a), _event_dt(b)
    if ta and tb and abs((ta - tb).total_seconds()) > _SAME_EVENT_WINDOW_HOURS * 3600:
        return None

    if _proposal_codes(a) & _proposal_codes(b):
        return "proposal_id"
    # 无资产标识时，不允许仅凭交易参数相同聚类（证据不足，避免误合）
    if ka != _NO_ASSET_BUCKET:
        pa, pb = _param_triple(a), _param_triple(b)
        if pa and pb and _params_equal(pa, pb):
            return "identical_trade_params"
    # P2R-R6：归一化标题指纹（中英/大小写/标点/媒体署名变体）
    st1, st2 = _title_stems(a), _title_stems(b)
    for x in st1:
        for y in st2:
            if x == y or (len(x) >= 16 and len(y) >= 16 and (x.startswith(y) or y.startswith(x))):
                return "title_signature"
            if min(len(x), len(y)) >= 14 and difflib.SequenceMatcher(None, x, y).ratio() >= _SAME_EVENT_STEM_RATIO:
                return "title_normalized"

    # 资产键子集兼容（跨来源漏连主资产）时，弱指纹不足以判定同事件，防止误合
    if not exact_bucket:
        return None

    t1 = " ".join(str(a.get(k) or "") for k in _TITLE_FIELDS)
    t2 = " ".join(str(b.get(k) or "") for k in _TITLE_FIELDS)
    shared_ent = _shared_entities(t1, t2)
    if len(shared_ent) >= 2:
        return "shared_entities"
    # 跨语言改写：≥1 稀有专名 + ≥2 共有数字（金额/日期/编号）且 72h 同资产
    if len(shared_ent) >= 1 and len(_title_numbers(a) & _title_numbers(b)) >= 2:
        return "shared_entity_and_numbers"
    return None


def converge_direction_conflicts(cards: list[dict]) -> tuple[list[dict], int]:
    """同事件收敛单卡（含方向分歧披露），返回 (收敛后卡片, 合并掉张数)。

    P2 刀 2 / B1 升级：
    - 旧版仅当「方向冲突」时收敛，且靠 catalyst_id 分组；IIP-729 / XTZ Vienna 等
      同资产、同提案、交易参数完全一致的多 catalyst_id 卡片仍并存。
    - 现收敛键为 `(asset_key, event_fingerprint, 72h_window)`，catalyst_id 之外
      依次用：提案编号（IIP-729 类通用正则）→ 完全一致的交易参数三元组 →
      归一化标题签名 → ≥2 个稀有专名实体。所有规则结构化、不点名符号。
    - 同事件无论方向是否一致均收敛为单卡；方向分歧在卡内披露。
    """
    if len(cards) <= 1:
        return cards, 0

    def _dir(c):
        return (c.get("ai_sentiment") or c.get("direction") or "unknown").strip().lower()

    parent = list(range(len(cards)))
    reasons: dict[int, str] = {}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j, why):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri
            reasons[ri] = why

    # 按 asset_key 分桶后桶内比对 + P2R2-R6 资产严格子集跨桶候选，避免全量 O(n²) 正则开销
    buckets: dict[str, list[int]] = {}
    for i, c in enumerate(cards):
        buckets.setdefault(_asset_key(c) or _NO_ASSET_BUCKET, []).append(i)
    bucket_keys = sorted(buckets)
    bucket_tokens: dict[str, set[str]] = {}
    token_index: dict[str, set[str]] = {}
    for bk in bucket_keys:
        toks: set[str] = set()
        for i in buckets[bk]:
            toks.update(_asset_tokens(cards[i]))
        bucket_tokens[bk] = toks
        for t in toks:
            token_index.setdefault(t, set()).add(bk)

    def _candidate_pairs():
        for bk in bucket_keys:
            idxs = buckets[bk]
            for pos, i in enumerate(idxs):
                for j in idxs[pos + 1:]:
                    yield i, j
            ta = bucket_tokens[bk]
            if not ta or bk == _NO_ASSET_BUCKET:
                continue
            cands: set[str] = set()
            for t in ta:
                cands.update(token_index.get(t, ()))
            for ck in cands:
                if ck <= bk or ck == _NO_ASSET_BUCKET:
                    continue  # 每对跨桶组合只按字典序较小侧产出一次
                tb = bucket_tokens[ck]
                if tb and (ta < tb or tb < ta):
                    for i in idxs:
                        for j in buckets[ck]:
                            yield i, j

    for i, j in _candidate_pairs():
        if find(i) == find(j):
            continue
        why = _match_kind(i, j, cards)
        if why:
            union(i, j, why)

    groups: dict[int, list[dict]] = {}
    for i, c in enumerate(cards):
        groups.setdefault(find(i), []).append(c)

    out: list[dict] = []
    merged = 0
    for root, members in groups.items():
        if len(members) == 1:
            out.append(members[0])
            continue
        lead = dict(max(
            members,
            key=lambda c: (c.get("composite_score") or 0, c.get("signal_count") or 1),
        ))
        dirs = {_dir(c) for c in members}
        # P2R2-R6：成员可能是「已合并组」（带 merged_sources / merged_card_count），
        # 与同文第四源再次收敛时必须累积既有元数据，不得只统计当前卡片导致来源数倒退
        prior_cids = {
            x for c in members for x in (c.get("merged_catalyst_ids") or [])
            if x is not None
        }
        prior_sources = {
            str(x) for c in members for x in (c.get("merged_sources") or []) if x
        }
        card_count = sum(int(c.get("merged_card_count") or 1) for c in members)
        cid_set = prior_cids | {
            c.get("catalyst_id") for c in members if c.get("catalyst_id") is not None
        }
        # P2R 小项：signal 返回层字段名为 `source`，事件层为 `source_code`；两者都要取，避免「来源 0 个」误报
        src_set = prior_sources | {
            str(c.get("source_code") or c.get("source") or "")
            for c in members if (c.get("source_code") or c.get("source"))
        }
        lead["merged_card_count"] = card_count
        lead["merged_catalyst_ids"] = sorted(cid_set, key=lambda x: (x is None, x))
        lead["merged_sources"] = sorted(src_set)
        lead["convergence_key_kind"] = reasons.get(root, "same_event")
        lead["convergence_note"] = (
            f"同事件收敛为单卡：合并 {card_count} 张卡"
            f"（收敛键：{lead['convergence_key_kind']}，来源 {len(lead['merged_sources'])} 个）"
        )
        if len(dirs) > 1:
            lead["direction_conflict_disclosed"] = True
            lead["direction_variants"] = {
                d: sum(1 for c in members if _dir(c) == d) for d in sorted(dirs)
            }
            lead["direction_conflict_note"] = (
                "同一事件存在方向分歧（" + " / ".join(f"{d}×{lead['direction_variants'][d]}" for d in sorted(dirs))
                + "），已收敛为单卡，方向以校正后主卡为准"
            )
        syms = set(lead.get("symbols") or ([lead["symbol"]] if lead.get("symbol") else []))
        assets_by_key: dict = {}
        for c in members:
            if c.get("symbol"):
                syms.add(c["symbol"])
            for s in (c.get("symbols") or []):
                syms.add(s)
            for a_obj in (c.get("related_assets") or []):
                if isinstance(a_obj, dict):
                    ak = a_obj.get("asset_id") or str(a_obj.get("symbol") or "").upper()
                    if ak:
                        assets_by_key.setdefault(ak, a_obj)
        if len(syms) > 1:
            lead["symbols"] = sorted(syms)
        if assets_by_key:
            lead["related_assets"] = sorted(
                assets_by_key.values(), key=lambda x: str(x.get("symbol") or "")
            )
        lead["signal_count"] = sum(int(c.get("signal_count") or 1) for c in members)
        out.append(lead)
        merged += card_count - 1
    return out, merged


converge_same_event = converge_direction_conflicts
