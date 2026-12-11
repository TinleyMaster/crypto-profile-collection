"""区块浏览器地址标签抓取器。

从各链区块浏览器的地址详情页 HTML 中提取 name tag / 标签文本，
作为 onchain_address_label 的补充数据源。

支持的链：eth, bsc, arbitrum, base, polygon
（optimism / avalanche 有 Cloudflare / Routescan 形态差异，暂不支持）

用法：
    fetcher = ExplorerLabelFetcher(chain="eth", proxy="http://127.0.0.1:7890")
    label = fetcher.fetch("0x...")
    # label = {"label_text": "Binance 5", "label_type": "exchange", "display_name": "Binance"}

批量：
    results = fetcher.fetch_batch(["0x...", "0x..."])
"""
from __future__ import annotations

import re
import time
from typing import Any

try:
    import requests
except ImportError:
    requests = None  # noqa

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # noqa


# 链 → explorer 主机
EXPLORER_HOSTS: dict[str, str] = {
    "eth": "https://etherscan.io",
    "ethereum": "https://etherscan.io",
    "bsc": "https://bscscan.com",
    "bnb": "https://bscscan.com",
    "arbitrum": "https://arbiscan.io",
    "arb": "https://arbiscan.io",
    "base": "https://basescan.org",
    "polygon": "https://polygonscan.com",
    "matic": "https://polygonscan.com",
    # "optimism": "https://optimistic.etherscan.io",  # Cloudflare 拦截
    # "avalanche": "https://snowtrace.io",           # Routescan 形态不同
}

# 交易所名归一化（与 collect_exchange_wallets.py 保持同步）
EXCHANGE_NAME_MAP = {
    "binance": "Binance", "binance us": "Binance US", "binanceus": "Binance US",
    "coinbase": "Coinbase", "coinbase prime": "Coinbase Prime",
    "okx": "OKX", "okex": "OKX", "kraken": "Kraken", "bybit": "Bybit",
    "kucoin": "KuCoin",
    "gate.io": "Gate.io", "gateio": "Gate.io",
    # "gate" 单独太容易误匹配（如 Gateway），只在明确是交易所标签时才命中
    # 下面在 _classify_label 里做特殊处理
    "huobi": "Huobi", "htx": "HTX", "bitfinex": "Bitfinex", "bitget": "Bitget",
    "mexc": "MEXC", "crypto.com": "Crypto.com", "cryptocom": "Crypto.com",
    "upbit": "Upbit", "bithumb": "Bithumb", "gemini": "Gemini", "bitstamp": "Bitstamp",
    "poloniex": "Poloniex", "deribit": "Deribit", "bitmart": "BitMart", "lbank": "LBank",
    "xt.com": "XT.COM", "xtcom": "XT.COM", "bittrex": "Bittrex", "bitmex": "BitMEX",
    "korbit": "Korbit", "coinone": "Coinone", "ftx": "FTX", "hotbit": "Hotbit",
    # 2026-09-30 P0-B：漏网交易所。抽查历史 no_label 实测 "GMO Coin 3" 被漏
    # （日本交易所，老词表没有），一并补齐其他二线所。
    "gmo coin": "GMO Coin", "bitflyer": "bitFlyer", "coincheck": "Coincheck",
    "bitbank": "Bitbank", "bitvavo": "Bitvavo", "wazirx": "WazirX",
    "phemex": "Phemex", "bitrue": "Bitrue", "ascendex": "AscendEX",
    "hashkey": "HashKey", "bitso": "Bitso", "bitpanda": "Bitpanda",
    "cex.io": "CEX.IO", "bingx": "BingX", "coinw": "CoinW",
    "digifinex": "DigiFinex",
}

# 做市商 / 自营交易公司关键词 → market_maker
# 2026-09-30 P0-A：Etherscan 给做市商的名字标签就是公司名（如 "Wintermute"），
# 不含 "market maker" 字样，老逻辑全部漏掉并误记 no_label。
# 注意：短关键词（gsr/dwf/b2c2/qcp）必须按词边界匹配，否则 "dogsrock" 这类
# 字符串会误命中 "gsr" —— 见 _classify_label 里的 _kw_match。
MARKET_MAKER_MAP = {
    "wintermute": "Wintermute",
    "jump trading": "Jump Trading", "jump crypto": "Jump Crypto",
    "gsr": "GSR", "cumberland": "Cumberland", "flowdesk": "Flowdesk",
    "b2c2": "B2C2", "dwf": "DWF Labs", "amber": "Amber Group",
    "kronos": "Kronos Research", "sigil": "Sigil Fund",
    "galaxy digital": "Galaxy Digital", "keyrock": "Keyrock",
    "portofino": "Portofino Technologies", "susanoo": "Susanoo",
    "efficient frontier": "Efficient Frontier", "folkwang": "Folkwang",
    "selini": "Selini Capital", "auros": "Auros",
    "qcp": "QCP Capital", "alameda": "Alameda Research",
}

# 单独处理的交易所关键词（需要额外条件避免误匹配）
EXCHANGE_SPECIAL = [
    # "gate" 只有在 "deposit" / "withdraw" / "wallet" / "fund" 等上下文时才算交易所
    ("gate", "Gate.io", ["dep", "deposit", "withdraw", "wallet", "fund", "cold", "hot", "fee", "address"]),
]

# ── 交易所发行代币 / 包装资产排除（2026-12-11 P1）────────────────────
# Etherscan 给交易所自家 token / wrapped 资产也打含交易所名的 name tag：
#   "BMAX (Bitrue...)" / "Coinbase Wra...(cbBTC)" / "BitgetToken (BGB)" /
#   "OKX: OKB Token" / "Bitrue Coin (BTR)"
# 老逻辑只按交易所名关键词命中就归 exchange，把这些**代币合约地址**写进
# onchain_exchange_wallet，污染「交易所净流入/流出」链上指标。
#
# 判据（顺序）：
#   1. 钱包语境词一票否决 —— 真实金库标签几乎都带 wallet/hot/cold/dep 等词，
#      命中即保留 exchange，避免误伤 Binance Cold Wallet 等真实地址。
#   2. 代币语义词 / ticker 括号 / ticker 前缀截断 → 判为交易所自发行资产，
#      归 token 类型（is_exchange=False），不写老表。
#   3. burn 语境（销毁地址）→ 归 burn 类型（is_exchange=False），不写老表。
#      2026-12-11：LBank: Burn Address 被归 exchange 污染净流入指标。
# 注意：代币/burn 判断只在「已命中交易所名关键词」之后调用，对非交易所标签零影响。

_WALLET_CONTEXT_RE = re.compile(
    r"\b(?:wallet|walet|hot|cold|dep(?:osit)?|funder|fees?|commerce|"
    r"migration|custody|vault|recovery|deployer|old address|miscellaneous|"
    r"withdraw|blacklister|transfer)\b|dep\s*:|0x[0-9a-f]{2,}\.\.\.",
    re.I,
)

_TOKEN_CONTEXT_RE = re.compile(
    r"\b(?:tokens?|wrapped|staked|ecosystem|reward)\b|"
    r"\b(?:tok|eco|xst|wra[a-z]*)\.\.\.",
    re.I,
)

# burn 语境（销毁地址/黑洞地址）：LBank: Burn Address / Binance: Burn Address …
# burn 地址是代币销毁用的黑洞地址，不是交易所金库，不能进 exchange 集合。
# 用 \bburn\b 词边界匹配，避免误伤含 burn 子串的普通词（如 burnish）。
_BURN_CONTEXT_RE = re.compile(r"\bburn(?:ing|ed|t)?\b", re.I)

# 括号里是纯字母 ticker：BGB / BTR / cbBTC / kBTC / COINon / ASD …
_PAREN_TICKER_RE = re.compile(r"\(([A-Za-z]{2,8})\)$")

# 以 ticker 开头 + 括号里带省略号（Etherscan 截断的长代币名）：
# "BMAX (Bitrue...)" / "FTT (FTX To...)"
_TICKER_PREFIX_TRUNC_RE = re.compile(r"^[A-Z]{2,8}\s+\([^)]*\.\.\.\)")

# 非交易所标签关键词 → 标签类型映射
# 只保留高价值标签：exchange / smart_money / whale / mev_bot / market_maker / dex
# （smart_money 靠行为推断，HTML 爬取不到）
NON_EXCHANGE_LABEL_TYPES: list[tuple[str, str]] = [
    # mev_bot
    ("mev", "mev_bot"),
    ("bot", "mev_bot"),
    # market_maker
    ("market maker", "market_maker"),
    # dex
    ("liquidity pool", "dex"),
    ("lp ", "dex"),
    ("dex", "dex"),
    ("uniswap", "dex"),
    ("sushiswap", "dex"),
    ("pancakeswap", "dex"),
    # whale
    ("whale", "whale"),
]

RE_EVM_ADDR = re.compile(r"^0x[a-fA-F0-9]{40}$")
RE_TRUNC_ADDR = re.compile(r"^0x[0-9a-fA-F]{2,}\.\.\.[0-9a-fA-F]{2,}$")
DEFAULT_TIMEOUT = 30
DEFAULT_DELAY = 2.0  # 每次请求间隔秒数（礼貌限速）


class ExplorerLabelFetcher:
    """从区块浏览器地址详情页提取 name tag。

    设计原则：
    - 失败不抛出，返回 None（不阻塞主流程）
    - 内置限速（delay 秒/请求）
    - 支持代理
    """

    def __init__(self, chain: str, proxy: str | None = None,
                 delay: float = DEFAULT_DELAY, timeout: int = DEFAULT_TIMEOUT,
                 use_playwright_fallback: bool = True):
        if requests is None:
            raise ImportError("需要 requests：pip install requests")
        if BeautifulSoup is None:
            raise ImportError("需要 beautifulsoup4：pip install beautifulsoup4")

        self.chain = chain.strip().lower()
        self.host = EXPLORER_HOSTS.get(self.chain)
        if not self.host:
            raise ValueError(f"不支持的链 {self.chain}（可用: {', '.join(EXPLORER_HOSTS)}）")

        self.proxy = proxy
        self.delay = delay
        self.timeout = timeout
        self.use_playwright_fallback = use_playwright_fallback
        self._last_request_at = 0.0

        # 会话复用
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml",
        })
        if proxy:
            self._session.proxies = {"http": proxy, "https": proxy}

        # Playwright 懒加载（遇到 403 时才启动）
        self._pw = None          # sync_playwright 实例
        self._pw_browser = None  # Browser 实例
        self._pw_context = None  # BrowserContext 实例
        self._pw_available = None  # None=未检测, True=可用, False=不可用

    # ── 公共 API ────────────────────────────────────────────

    def fetch(self, address: str) -> dict[str, Any] | None:
        """抓取单个地址的标签。

        返回:
            {
                "label_text": "Binance 5",     # 原始标签文本
                "label_type": "exchange",       # 分类后的标签类型
                "display_name": "Binance",      # 归一化展示名
                "is_exchange": True,
            }
            无标签/失败返回 None
        """
        if not RE_EVM_ADDR.match(address or ""):
            return None

        html = self._fetch_page(address)
        if not html:
            return None

        label_text = self._extract_name_tag(html)
        if not label_text:
            return None

        return self._classify_label(label_text)

    def fetch_batch(self, addresses: list[str]) -> dict[str, dict[str, Any]]:
        """批量抓取，返回 {address: label_info}，跳过无标签/失败的。"""
        results: dict[str, dict[str, Any]] = {}
        for addr in addresses:
            info = self.fetch(addr)
            if info:
                results[addr.lower()] = info
        return results

    def fetch_batch_with_stats(
        self, addresses: list[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
        """批量抓取，返回 (results, stats)。

        stats 包含:
          - ok: 成功查到标签的数量
          - no_label: 页面正常但无标签
          - unclassified: 页面有标签但不在关键词表（原始标签见 attempt.raw_tag）
          - http_403: 被反爬拦截
          - http_429: 被限流
          - http_other: 其他 HTTP 错误
          - network_error: 网络/超时错误
          - total: 总处理数
        """
        results: dict[str, dict[str, Any]] = {}
        stats = {
            "ok": 0, "no_label": 0, "unclassified": 0,
            "http_403": 0, "http_429": 0, "http_other": 0,
            "network_error": 0, "total": len(addresses),
        }
        for addr in addresses:
            info, status, _raw_tag = self.fetch_with_status(addr)
            if info:
                results[addr.lower()] = info
                stats["ok"] += 1
            elif status in stats:
                stats[status] += 1
            else:
                stats["no_label"] += 1
        return results, stats

    def fetch_with_status(
        self, address: str
    ) -> tuple[dict[str, Any] | None, str, str | None]:
        """带状态码的抓取，返回 (label_info, status, raw_tag)。

        status: 'ok', 'no_label', 'unclassified', 'http_403', 'http_429',
                'http_other', 'network_error', 'invalid_address'
        raw_tag: 页面提取到的原始标签文本（ok / unclassified 时有值）。
                 unclassified = 页面有标签但不在关键词表 —— 与 no_label（真无
                 标签）语义不同：老逻辑把两者混记 no_label 永久跳过，实测把
                 GMO Coin 等漏网交易所和项目方标签全埋了（2026-09-30 P1）。
        """
        if not RE_EVM_ADDR.match(address or ""):
            return None, "invalid_address", None

        html, status = self._fetch_page_with_status(address)
        if not html:
            return None, status, None

        label_text = self._extract_name_tag(html)
        if not label_text:
            return None, "no_label", None

        info = self._classify_label(label_text)
        if not info:
            return None, "unclassified", label_text

        return info, "ok", label_text

    # ── 内部：HTTP ──────────────────────────────────────────

    def _rate_limit(self) -> None:
        """简单限速：确保两次请求间隔 >= delay 秒。"""
        elapsed = time.time() - self._last_request_at
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last_request_at = time.time()

    def _fetch_page(self, address: str) -> str | None:
        """拉取地址详情页 HTML。失败返回 None（向后兼容接口）。"""
        html, _ = self._fetch_page_with_status(address)
        return html

    def _fetch_page_with_status(self, address: str) -> tuple[str | None, str]:
        """拉取地址详情页 HTML，返回 (html, status)。

        优先走 requests；遇到 403/Cloudflare 时，若启用了 fallback，
        自动切换到 Playwright 无头浏览器重试。

        status: 'ok', 'http_403', 'http_429', 'http_other', 'network_error'
        """
        self._rate_limit()
        url = f"{self.host}/address/{address}"
        try:
            resp = self._session.get(url, timeout=self.timeout, allow_redirects=True)
            if resp.status_code == 403:
                return self._try_playwright_fallback(url, "http_403")
            if resp.status_code == 429:
                return self._try_playwright_fallback(url, "http_429")
            if resp.status_code >= 400:
                return self._try_playwright_fallback(url, "http_other")
            # 如果页面包含 Cloudflare 挑战，也视为 403 类拦截
            if 'Just a moment...' in resp.text and 'Cloudflare' in resp.text:
                return self._try_playwright_fallback(url, "http_403")
            return resp.text, "ok"
        except Exception:
            return self._try_playwright_fallback(url, "network_error")

    def _try_playwright_fallback(
        self, url: str, original_status: str
    ) -> tuple[str | None, str]:
        """尝试用 Playwright 绕过 Cloudflare。失败返回原始状态。"""
        if not self.use_playwright_fallback:
            return None, original_status
        if self._pw_available is False:
            # 已知 Playwright 不可用，直接跳过
            return None, original_status

        html = self._fetch_page_playwright(url)
        if html:
            return html, "ok"
        # Playwright 也失败了，标记为不可用避免后续反复尝试
        return None, original_status

    def _ensure_playwright(self) -> bool:
        """确保 Playwright 浏览器已启动。成功返回 True。"""
        if self._pw_browser is not None:
            return True
        if self._pw_available is False:
            return False

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._pw_available = False
            return False

        try:
            self._pw = sync_playwright().start()
            launch_args = [
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                "--window-size=1280,800",
            ]
            # 先试 headless="new"（新版 Playwright 支持，指纹更接近真实浏览器）
            # 失败则回退到 headless=True（老版本兼容）
            browser = None
            for headless_val in ("new", True):
                try:
                    launch_kwargs: dict[str, Any] = {
                        "headless": headless_val,
                        "args": launch_args,
                    }
                    if self.proxy:
                        launch_kwargs["proxy"] = {"server": self.proxy}
                    browser = self._pw.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    # 老版本 Playwright 不支持 headless="new"，回退
                    continue
            if browser is None:
                # 两次都失败，抛异常走外层 except
                raise RuntimeError("Playwright chromium launch failed (both headless modes)")
            self._pw_browser = browser
            self._pw_context = self._pw_browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                timezone_id="America/New_York",
                extra_http_headers={
                    "Accept-Language": "en-US,en;q=0.9",
                    "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
                    "Sec-Ch-Ua-Mobile": "?0",
                    "Sec-Ch-Ua-Platform": '"Windows"',
                },
            )
            # 注入反检测脚本，覆盖 navigator.webdriver 等指纹
            self._pw_context.add_init_script("""
                // 覆盖 navigator.webdriver
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                // 覆盖 navigator.plugins 和 mimeTypes（无头模式下为空）
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5],
                });
                Object.defineProperty(navigator, 'mimeTypes', {
                    get: () => [1, 2, 3, 4, 5],
                });
                // 覆盖 chrome 对象
                window.chrome = { runtime: {} };
                // 覆盖 permissions
                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications'
                        ? Promise.resolve({ state: Notification.permission })
                        : originalQuery(parameters)
                );
            """)
            self._pw_available = True
            return True
        except Exception:
            self._pw_available = False
            self._cleanup_playwright()
            return False

    def _fetch_page_playwright(self, url: str) -> str | None:
        """用 Playwright 抓取页面 HTML。失败返回 None。"""
        if not self._ensure_playwright():
            return None

        try:
            page = self._pw_context.new_page()
            try:
                # 先到页面，等 domcontentloaded
                page.goto(url, timeout=self.timeout * 1000,
                          wait_until="domcontentloaded")

                # 等待 Cloudflare 挑战通过（最多等 30 秒）
                # 关键：用 && 而不是 ||，确保两个特征都消失才算通过
                cloudflare_passed = False
                try:
                    page.wait_for_function(
                        """() => {
                            const txt = document.body ? document.body.innerText : '';
                            return !txt.includes('Just a moment...') && 
                                   !txt.includes('Please wait');
                        }""",
                        timeout=30000,
                    )
                    cloudflare_passed = True
                except Exception:
                    # 超时可能是因为页面本身就不是 Cloudflare 挑战页
                    # 检查一下当前页面是不是真的被拦截了
                    try:
                        body_text = page.evaluate("document.body.innerText") or ""
                        if "Just a moment" in body_text or "Please wait" in body_text:
                            # 确实还在 Cloudflare 页，放弃
                            return None
                        cloudflare_passed = True
                    except Exception:
                        pass

                if not cloudflare_passed:
                    return None

                # 等网络空闲，确保 AJAX 内容加载完
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    # 网络可能一直不 idle，不阻塞
                    pass

                # 等 name tag 相关元素出现（最多 8 秒）
                # etherscan 系站点的 name tag 通常在这些选择器中
                tag_selectors = [
                    "span.hash-tag.text-truncate",
                    ".hash-tag",
                    "#nameTag",
                    "[data-original-title]",
                    "a[href*='/accounts/label/']",
                ]
                try:
                    page.wait_for_selector(
                        ", ".join(tag_selectors),
                        timeout=8000,
                    )
                except Exception:
                    # 没有也正常（地址可能确实没标签），继续往下走
                    pass

                # 再多等 1 秒，确保动态内容渲染完
                time.sleep(1)

                return page.content()
            finally:
                page.close()
        except Exception:
            return None

    def _cleanup_playwright(self) -> None:
        """关闭 Playwright 资源。"""
        if self._pw_context:
            try:
                self._pw_context.close()
            except Exception:
                pass
            self._pw_context = None
        if self._pw_browser:
            try:
                self._pw_browser.close()
            except Exception:
                pass
            self._pw_browser = None
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def close(self) -> None:
        """释放所有资源（requests session + Playwright）。"""
        try:
            self._session.close()
        except Exception:
            pass
        self._cleanup_playwright()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ── 内部：HTML 解析 ─────────────────────────────────────

    def _extract_name_tag(self, html: str) -> str | None:
        """从地址详情页提取 name tag 文本。

        Etherscan 系列浏览器的地址详情页，name tag 通常在：
        - <span class="hash-tag text-truncate"> 内的文本
        - 元素的 data-original-title / title / data-bs-title 属性
        - 或者 #ContentPlaceHolder1_divSummary 附近的标签
        - 老版本在 .address-tag / #nameTag 等位置

        策略：找所有可能含标签的元素，选第一个"看起来像标签"的文本。
        """
        soup = BeautifulSoup(html, "html.parser")

        # 候选选择器（按优先级）
        selectors = [
            "span.hash-tag.text-truncate",
            ".hash-tag",
            "#nameTag",
            ".address-tag",
            "a[href*='/accounts/label/']",  # 标签页链接
            "div[data-title='Name Tag']",
        ]

        # 可能包含标签文本的属性
        label_attrs = [
            "data-original-title",
            "data-bs-title",
            "title",
            "data-label",
        ]

        for sel in selectors:
            el = soup.select_one(sel)
            if not el:
                continue

            # 1. 先看元素文本
            text = el.get_text(strip=True)
            if self._looks_like_label(text):
                return text

            # 2. 再看属性（tooltip 风格）
            for attr in label_attrs:
                attr_val = el.get(attr, "").strip()
                if self._looks_like_label(attr_val):
                    return attr_val

        # 兜底：找页面上标题附近带 "Name Tag" 的行
        for th in soup.find_all("th"):
            if "name tag" in th.get_text(strip=True).lower():
                td = th.find_next_sibling("td")
                if td:
                    text = td.get_text(strip=True)
                    if self._looks_like_label(text):
                        return text
                    # 也检查 td 里元素的属性
                    for child in td.find_all(True):
                        for attr in label_attrs:
                            attr_val = child.get(attr, "").strip()
                            if self._looks_like_label(attr_val):
                                return attr_val

        # 最后兜底：找所有带 hash-tag 类的元素，检查所有可能的文本和属性
        for el in soup.select(".hash-tag"):
            # 检查子元素的文本和属性
            for child in el.find_all(True):
                text = child.get_text(strip=True)
                if self._looks_like_label(text):
                    return text
                for attr in label_attrs:
                    attr_val = child.get(attr, "").strip()
                    if self._looks_like_label(attr_val):
                        return attr_val

        return None

    def _looks_like_label(self, text: str) -> bool:
        """判断文本是否像 name tag（而不是地址本身）。"""
        if not text:
            return False
        if len(text) > 100:
            return False
        text = text.strip()
        # 完整地址 → 不是标签
        if RE_EVM_ADDR.match(text):
            return False
        # 截断地址 → 不是标签
        if RE_TRUNC_ADDR.match(text):
            return False
        # 太短 → 不是标签
        if len(text) < 3:
            return False
        return True

    # ── 内部：标签分类 ──────────────────────────────────────

    @staticmethod
    def _kw_match(kw: str, low: str) -> bool:
        """关键词匹配：短词（<=4 字符）按词边界匹配防子串误伤。

        例：'gsr' 不应命中 'dogsrock'；'b2c2'/'dwf'/'qcp' 同理。
        长词用普通子串匹配（够具体，误伤概率可忽略）。
        """
        if len(kw) <= 4:
            return re.search(r"\b" + re.escape(kw) + r"\b", low) is not None
        return kw in low

    @staticmethod
    def _token_label(label_text: str) -> dict[str, Any]:
        """交易所自发行代币/包装资产的标签结果：归 token 类型，非交易所。

        is_exchange=False 保证 LabelEnricher 不会把它写进老表
        onchain_exchange_wallet（2026-12-11 P1）。
        """
        return {
            "label_text": label_text,
            "label_type": "token",
            "display_name": label_text,   # 保留页面原始完整标签
            "normalized_name": None,      # 代币无交易所归一化名
            "is_exchange": False,
        }

    @staticmethod
    def _burn_label(label_text: str) -> dict[str, Any]:
        """销毁地址（黑洞地址）标签结果：归 burn 类型，非交易所。

        2026-12-11：LBank: Burn Address 被归 exchange 并写进老表，
        污染净流入指标。burn 地址不进交易所集合。
        """
        return {
            "label_text": label_text,
            "label_type": "burn",
            "display_name": label_text,
            "normalized_name": None,
            "is_exchange": False,
        }

    @staticmethod
    def _is_burn_address(label_text: str) -> bool:
        """判断含交易所名的标签是否其实是销毁地址（黑洞地址）。

        仅在已命中交易所名关键词后调用。burn 语境词是强语义信号，
        真金库标签（wallet/hot/cold/dep）几乎不含 burn，靠钱包语境
        一票否决兜底，避免极端情况误伤。
        """
        if _WALLET_CONTEXT_RE.search(label_text):
            return False
        return _BURN_CONTEXT_RE.search(label_text) is not None

    @staticmethod
    def _is_exchange_issued_asset(label_text: str) -> bool:
        """判断含交易所名的标签是否其实是「交易所发行的代币/包装资产」。

        仅当已命中交易所名关键词后才调用，用于把代币合约地址挡在
        exchange 分类之外（2026-12-11 P1，BMAX/Bitrue 误判）。

        钱包语境一票否决：真实交易所金库标签带 wallet/hot/cold/dep 等词，
        即便括号里有短码也不能排除，否则会误伤 Binance Cold Wallet。
        """
        if _WALLET_CONTEXT_RE.search(label_text):
            return False
        if _TOKEN_CONTEXT_RE.search(label_text):
            return True
        if _PAREN_TICKER_RE.search(label_text):
            return True
        if _TICKER_PREFIX_TRUNC_RE.match(label_text):
            return True
        return False

    @staticmethod
    def _classify_label(label_text: str) -> dict[str, Any] | None:
        """将原始标签文本分类为 label_type + display_name。

        策略：
        1. 先匹配交易所关键词 → exchange（但排除交易所发行的代币合约）
        2. 再做市商/自营交易公司关键词 → market_maker
        3. 再匹配非交易所高价值关键词 → 对应类型
        4. 都不匹配 → 返回 None（调用方记 unclassified 并保留原文）
        """
        low = label_text.lower().strip()

        # 1. 交易所匹配（精确关键词优先，长词优先）
        for kw, normalized in sorted(EXCHANGE_NAME_MAP.items(), key=lambda x: -len(x[0])):
            if kw in low:
                # 2026-12-11 P1：销毁地址（LBank: Burn Address）→ burn 类型，
                # 不是金库，不进 exchange 集合、不写老表。
                if ExplorerLabelFetcher._is_burn_address(label_text):
                    return ExplorerLabelFetcher._burn_label(label_text)
                # 2026-12-11 P1：交易所自发行代币（BMAX (Bitrue...) /
                # Coinbase Wra...(cbBTC) / BitgetToken (BGB) / OKX: OKB Token）
                # 含交易所名但不是金库 → 归 token 类型，不进 exchange 集合。
                if ExplorerLabelFetcher._is_exchange_issued_asset(label_text):
                    return ExplorerLabelFetcher._token_label(label_text)
                return {
                    "label_text": label_text,
                    "label_type": "exchange",
                    "display_name": label_text,   # 保留页面原始完整标签
                    "normalized_name": normalized,
                    "is_exchange": True,
                }

        # 1b. 易误匹配关键词（需要上下文佐证）
        for kw, normalized, context_words in EXCHANGE_SPECIAL:
            if kw in low:
                # 检查是否有上下文词支持
                has_context = any(cw in low for cw in context_words)
                if has_context:
                    if ExplorerLabelFetcher._is_burn_address(label_text):
                        return ExplorerLabelFetcher._burn_label(label_text)
                    if ExplorerLabelFetcher._is_exchange_issued_asset(label_text):
                        return ExplorerLabelFetcher._token_label(label_text)
                    return {
                        "label_text": label_text,
                        "label_type": "exchange",
                        "display_name": label_text,
                        "normalized_name": normalized,
                        "is_exchange": True,
                    }

        # 1c. 做市商 / 自营交易公司（2026-09-30 P0-A）
        for kw, normalized in sorted(MARKET_MAKER_MAP.items(), key=lambda x: -len(x[0])):
            if ExplorerLabelFetcher._kw_match(kw, low):
                return {
                    "label_text": label_text,
                    "label_type": "market_maker",
                    "display_name": label_text,
                    "normalized_name": normalized,
                    "is_exchange": False,
                }

        # 2. 非交易所高价值标签匹配
        for kw, label_type in NON_EXCHANGE_LABEL_TYPES:
            if kw in low:
                return {
                    "label_text": label_text,
                    "label_type": label_type,
                    "display_name": label_text,
                    "is_exchange": False,
                }

        # 3. 兜底：不存（由调用方记 unclassified + 保留原始标签文本）
        return None
