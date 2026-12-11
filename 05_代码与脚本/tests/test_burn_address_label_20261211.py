"""销毁地址标签误判为 exchange 的回归测试（2026-12-11）。

根因：Etherscan 给交易所销毁地址的 name tag 含交易所名
（LBank: Burn Address），老分类器按关键词命中就归 exchange，
把黑洞地址写进 onchain_exchange_wallet，污染净流入指标。

验证两类不变量：
  1. burn 语境标签 → _classify_label 归 burn 类型、is_exchange=False
  2. 真实交易所金库标签 → 仍归 exchange（零误伤）
"""
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR / "src"))

from crypto_research.clients.explorer_label_fetcher import ExplorerLabelFetcher as F  # noqa: E402


# 销毁地址 / 黑洞地址：必须归 burn
BURN_ADDRESSES = [
    "LBank: Burn Address",
    "Binance: Burn Address",
    "OKX: Burn Address",
    "Huobi: Burn Address",
    "Bybit Burn Address",
    "Coinbase: Burning Address",
    "KuCoin Burned Address",
    "Bitfinex: Burnt Address",
]

# 真实交易所金库 / 普通标签：必须保留为 exchange（零误伤）
REAL_EXCHANGE_WALLETS = [
    "Binance",
    "Binance 5",
    "Binance 48",
    "Binance Cold Wallet (GBrUR)",
    "Binance Dep: 0x168fc4...573CD6",
    "OKX",
    "OKX 1",
    "Coinbase",
    "Coinbase Prime 1",
    "Coinbase Cold Wallet (146yG)",
    "Coinbase: Hot Wallet 1",
    "Coinbase: Deposit Funder 1",
    "Coinbase: AAVE Hot 1",
    "KuCoin",
    "KuCoin: Hot Wallet 1",
    "Bybit",
    "Gate.io Deposit",
    "Bitfinex Hot Wallet (FxteH)",
    "FTX",
    "HTX: Recovery Hot Wallet 1",
]


@pytest.mark.parametrize("label", BURN_ADDRESSES)
def test_burn_address_classified_as_burn(label):
    """销毁地址必须归 burn，且不能是 exchange。"""
    result = F._classify_label(label)
    assert result is not None, f"{label} 不应被丢弃"
    assert result["label_type"] == "burn", f"{label} 应归 burn"
    assert result["is_exchange"] is False, f"{label} 不能标记为交易所"


@pytest.mark.parametrize("label", REAL_EXCHANGE_WALLETS)
def test_real_exchange_wallet_still_exchange(label):
    """真实交易所金库必须仍归 exchange（零误伤）。"""
    result = F._classify_label(label)
    assert result is not None, f"{label} 被误伤"
    assert result["label_type"] == "exchange"
    assert result["is_exchange"] is True


def test_burn_context_detected():
    """burn 语境识别 + 钱包语境一票否决。"""
    assert F._is_burn_address("LBank: Burn Address") is True
    assert F._is_burn_address("Binance: Burning Address") is True
    # 钱包语境一票否决：含 wallet/hot/cold 的标签不判 burn
    assert F._is_burn_address("Binance: Burn Wallet Hot") is False
    assert F._is_burn_address("Coinbase: Cold Burn Address") is False


def test_burn_in_allowed_label_types():
    """burn 必须在白名单内，新抓取的销毁地址才能正常入库。"""
    from crypto_research.clients.label_enricher import ALLOWED_LABEL_TYPES
    assert "burn" in ALLOWED_LABEL_TYPES
