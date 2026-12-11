"""交易所发行代币标签误判为 exchange 的回归测试（2026-12-11 P1）。

根因：Etherscan 给交易所自家 token / wrapped 资产的 name tag 含交易所名，
老分类器按关键词命中就归 exchange，把代币合约地址写进 onchain_exchange_wallet。

验证两类不变量：
  1. 代币/包装资产标签 → _classify_label 归 token 类型、is_exchange=False
  2. 真实交易所金库标签 → 仍归 exchange（零误伤）
"""
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR / "src"))

from crypto_research.clients.explorer_label_fetcher import ExplorerLabelFetcher as F  # noqa: E402


# 交易所发行的代币 / 包装资产：必须排除
EXCHANGE_ISSUED_TOKENS = [
    "BMAX (Bitrue...)",
    "Bitrue Coin (BTR)",
    "Coinbase Wra...(cbBTC)",
    "Coinbase Wra...(cbETH)",
    "Coinbase (On...(COINon)",
    "Coinbase xSt...(COINx)",
    "BitgetToken (BGB)",
    "BitMartToken (BMC)",
    "HuobiToken (HT)",
    "KuCoin Token (KCS)",
    "KuCoin: KCS Token",
    "OKX: OKB Token",
    "Binance: BNB Token",
    "Binance Wrap...(BBTC)",
    "FTX: FTT Token",
    "FTT (FTX To...)",
    "Gemini: GUSD Token",
    "Gemini dolla...(GUSD)",
    "Bitfinex: LEO Token",
    "Kraken Wrapp...(kBTC)",
    "AscendEX tok...(ASD)",
    "HTX Token",
    "Crypto.com: MCO Token",
    "Old Hotbit Token",
]

# 真实交易所金库 / 普通标签：必须保留为 exchange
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
    "Coinbase: GRT Hot 1",
    "Coinbase: Circle Deposit 1",
    "KuCoin",
    "KuCoin: Hot Wallet 1",
    "Bybit",
    "Gate.io Deposit",
    "Bitfinex Hot Wallet (FxteH)",
    "FTX",
    "HTX: Recovery Hot Wallet 1",
]


@pytest.mark.parametrize("label", EXCHANGE_ISSUED_TOKENS)
def test_exchange_issued_token_classified_as_token(label):
    """交易所自发行代币必须归 token，且不能是 exchange。"""
    result = F._classify_label(label)
    assert result is not None, f"{label} 不应被丢弃"
    assert result["label_type"] == "token", f"{label} 应归 token"
    assert result["is_exchange"] is False, f"{label} 不能标记为交易所"


@pytest.mark.parametrize("label", REAL_EXCHANGE_WALLETS)
def test_real_exchange_wallet_still_exchange(label):
    """真实交易所金库必须仍归 exchange（零误伤）。"""
    result = F._classify_label(label)
    assert result is not None, f"{label} 被误伤"
    assert result["label_type"] == "exchange"
    assert result["is_exchange"] is True


def test_wallet_context_veto():
    """钱包语境词一票否决：即便括号里有 ticker 也保留。"""
    assert F._is_exchange_issued_asset("Binance Cold Wallet (GBrUR)") is False
    assert F._is_exchange_issued_asset("Coinbase: Hot Wallet 1") is False


def test_token_context_detected():
    """代币语境识别。"""
    assert F._is_exchange_issued_asset("BMAX (Bitrue...)") is True
    assert F._is_exchange_issued_asset("OKX: OKB Token") is True


def test_token_in_allowed_label_types():
    """token 必须在白名单内，新抓取的代币才能正常入库。"""
    from crypto_research.clients.label_enricher import ALLOWED_LABEL_TYPES
    assert "token" in ALLOWED_LABEL_TYPES
