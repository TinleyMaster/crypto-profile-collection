"""资产类别单一真相（CCKLINE-P1R-B4）。

根因（只读实测 2026-12-28）：
- `core.asset.asset_type` 不可直接信：代币化股票被打成 `token`/`coin`
  （SPCX 10509=SPACEX4200(meme)、META 10991=Meta Platforms Tokenized Stock(Robinhood)），
  反之 USDC 30362「Fat Cat Bat Rat Wif Hat」却标 `stablecoin`。
- 旧守卫靠点名名单（`spac?x4200|mstr2100|metadium`），换一批代币化股票即漏入。

设计原则：**结构化类别全排，不做符号名单**。
`tokenized.py` 的 ASSET_RULES / TOKENIZED_ASSET_NAME_SQL 是代币化/TradFi 识别的唯一来源，
本模块在其上派生 `asset_class`，Python 判定与 SQL 表达式同源导出，避免入列闸门、
列表 SQL、返回守卫三处各自漂移。
"""
from __future__ import annotations

import re

from . import tokenized

CRYPTO_NATIVE = "crypto_native"
STABLECOIN = "stablecoin"
TOKENIZED_EQUITY = "tokenized_equity"
TRADFI_DERIVATIVE = "tradfi_derivative"
NON_CRYPTO = "non_crypto"

# 只有 crypto_native 可进 A/B 可动作池并生成交易参数
ACTIONABLE_CLASSES = frozenset({CRYPTO_NATIVE})

# 板块/标签中的结构化非加密特征（core.asset.categories 为 text[]）
_NON_CRYPTO_CATEGORY_RX = re.compile(
    r"tokenized stock|tokenized assets|stock market-themed|"
    r"robinhood chain stocks|backpack securities",
    re.IGNORECASE,
)
_NON_CRYPTO_CATEGORY_SQL = (
    r"tokenized stock|tokenized assets|stock market-themed|"
    r"robinhood chain stocks|backpack securities"
)

# 股票主题代理资产（公司新闻误连同名 meme/代理）：
# 按「股票代码 + 4200/2100 后缀」结构化模式全排，而非点名 SPACEX4200/MSTR2100
_EQUITY_PROXY_NAME_RE = re.compile(
    r"\b[A-Z0-9]{2,6}\s*(?:4200|2100)\b|metadium",
    re.IGNORECASE,
)
_EQUITY_PROXY_NAME_SQL = r"\m[A-Z0-9]{2,6}[[:space:]]*(4200|2100)\M|metadium"

# 与 tokenized.TOKENIZED_ASSET_NAME_SQL 拼接的完整非加密资产名正则（PG ARE）
NON_CRYPTO_ASSET_NAME_SQL = (
    tokenized.TOKENIZED_ASSET_NAME_SQL + "|" + _EQUITY_PROXY_NAME_SQL
)

# 供 routes.py / db_stats.py 共用的 SQL 类别表达式（alias 固定为 a = core.asset）
ASSET_CLASS_SQL = f"""
CASE
    WHEN lower(COALESCE(a.asset_type, '')) = 'stablecoin' THEN 'stablecoin'
    WHEN a.canonical_name ~* '({NON_CRYPTO_ASSET_NAME_SQL})'
      OR array_to_string(COALESCE(a.categories, ARRAY[]::text[]), ',') ~* '({_NON_CRYPTO_CATEGORY_SQL})'
      THEN CASE
          WHEN a.canonical_name ~* '[(（](futures?|derivatives?)[)）]' THEN 'tradfi_derivative'
          ELSE 'tokenized_equity'
      END
    ELSE 'crypto_native'
END
"""

# 与 ASSET_CLASS_SQL 配套的 WHERE 闸门（默认只允许原生加密标的）
CRYPTO_NATIVE_FILTER_SQL = f"({ASSET_CLASS_SQL}) = '{CRYPTO_NATIVE}'"


def classify_asset(
    asset_type: str | None,
    canonical_name: str | None,
    canonical_symbol: str | None = None,
    categories: list[str] | str | None = None,
) -> str:
    """按结构化类别判定资产归属，返回 asset_class。

    顺序：稳定币 → 代币化股票/TradFi 衍生 → 原生加密。
    `canonical_symbol` 仅保留参数供调用方展示，不参与点名判定。
    """
    if (asset_type or "").strip().lower() == STABLECOIN:
        return STABLECOIN

    name = canonical_name or ""
    cats = categories or []
    if isinstance(cats, str):
        cat_text = cats
    else:
        cat_text = ",".join(str(c) for c in cats)

    hit = tokenized.classify_asset_name(name) is not None
    hit = hit or bool(_EQUITY_PROXY_NAME_RE.search(name))
    hit = hit or bool(_NON_CRYPTO_CATEGORY_RX.search(cat_text))
    if hit:
        if re.search(r"\((?:futures?|derivatives?)\)", name, re.IGNORECASE):
            return TRADFI_DERIVATIVE
        return TOKENIZED_EQUITY

    return CRYPTO_NATIVE


def is_actionable_asset(asset_class: str | None) -> bool:
    """该类别是否允许进入 A/B 可动作池并生成交易参数。"""
    return (asset_class or CRYPTO_NATIVE) in ACTIONABLE_CLASSES
