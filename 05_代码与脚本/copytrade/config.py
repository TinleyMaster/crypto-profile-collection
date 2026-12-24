"""配置与风控闸门.

所有参数来自环境变量，程序不硬编码任何凭证、不输出密钥。
D1~D3 采用方案推荐倾向：A1主+A2对账 / B2比例 / C3降级杠杆。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """零依赖加载 .env（KEY=VALUE，# 注释），只补空值不覆盖已设环境变量。

    修复原隐藏坑：Config.load() 此前只读 os.environ，从不读 .env 文件——
    用户把凭证写进 .env 也不生效。此处 read 时不输出任何值（凭证安全）。
    """
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:  # 环境已设优先，不覆盖
                os.environ[k] = v
    except OSError:
        pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AccountConfig:
    """单个子账户的凭证与分配资金（凭证只在内存，绝不输出）。"""

    name: str
    api_key: str
    api_secret: str
    allocated_capital: float

    def safe_name(self) -> str:
        """日志/DB 只显示账户名，不显示 key。"""
        return self.name


@dataclass(frozen=True)
class RiskGates:
    """L3 风控闸门阈值（方案第七节）."""

    max_single_notional_ratio: float = 0.10   # 单笔 ≤ 分配资金 10%
    max_total_exposure_ratio: float = 0.60    # 总敞口 ≤ 分配资金 60%
    max_symbol_concentration: float = 0.30    # 单品种 ≤ 30%
    # 杠杆硬上限（2026-12-08 起生效）：DecisionEngine 用它 clamp CT_FOLLOW_LEVERAGE。
    # 部署默认（Config.load → from_env）为用户拍板的 10x；此 dataclass 字段保留 3.0
    # 仅供直接构造的单元测试隔离，不代表线上值——线上一律以 .env / Config.load() 为准。
    # 注意这不是「跟随交易员杠杆」，而是我方名义放大倍数的硬上限：
    # 名义 = 资金 × B2权重 × CT_FOLLOW_LEVERAGE，保证金占用 = 名义 / 杠杆（不变）。
    max_leverage: float = 3.0
    reconcile_tolerance: float = 0.05         # 对账偏差 > 5% 告警+暂停新单
    leader_idle_alert_hours: float = 24.0     # 交易员停摆告警（非故障）
    # MIN_NOTIONAL 保守下限（USDT）：币安 U 本位多数合约为 5 USDT。
    # 决策层拿不到交易所 exchangeInfo（纯决策/可离线），先用保守下限预检；
    # 执行层再用 client 返回的真实 min_notional 终检，两者取大者。
    # ≤0 表示关闭该闸门（不推荐）。
    min_notional_floor: float = 5.0

    @classmethod
    def from_env(cls) -> "RiskGates":
        return cls(
            max_single_notional_ratio=_float("CT_MAX_SINGLE_RATIO", 0.10),
            max_total_exposure_ratio=_float("CT_MAX_TOTAL_RATIO", 0.60),
            max_symbol_concentration=_float("CT_MAX_SYMBOL_RATIO", 0.30),
            max_leverage=_float("CT_MAX_LEVERAGE", 10.0),
            reconcile_tolerance=_float("CT_RECON_TOLERANCE", 0.05),
            leader_idle_alert_hours=_float("CT_LEADER_IDLE_H", 24.0),
            min_notional_floor=_float("CT_MIN_NOTIONAL_FLOOR", 5.0),
        )


@dataclass(frozen=True)
class HealthConfig:
    """数据源与交易员健康判据（修硬伤②：两套独立时钟）."""

    poll_interval_sec: int = 15
    backoff_sec: tuple[int, ...] = (2, 4, 6, 8, 16)
    # 数据源故障判据：连续 N 次 fetch 失败 → 数据源故障告警（与交易员无关）
    source_fail_threshold: int = 3
    # 数据陈旧判据：last_successful_fetch 超过此秒数 → 数据源故障（不管有无成交）
    source_stale_sec: int = 180
    # 交易员静默：仅提示，不视为故障（F13 常态）
    leader_idle_hours: float = 24.0

    @classmethod
    def from_env(cls) -> "HealthConfig":
        raw = _env("CT_BACKOFF_SEC", "2,4,6,8,16")
        try:
            backoff = tuple(int(x.strip()) for x in raw.split(",") if x.strip())
        except ValueError:
            backoff = (2, 4, 6, 8, 16)
        return cls(
            poll_interval_sec=_int("CT_POLL_INTERVAL", 15),
            backoff_sec=backoff or (2, 4, 6, 8, 16),
            source_fail_threshold=_int("CT_SOURCE_FAIL_TH", 3),
            source_stale_sec=_int("CT_SOURCE_STALE_SEC", 180),
            leader_idle_hours=_float("CT_LEADER_IDLE_H", 24.0),
        )


@dataclass(frozen=True)
class Config:
    # 目标交易员
    leader_uid: str = "5075281354358777856"
    # 交易员显示名：仅用于邮件展示（让收件人一眼看出跟的是谁）
    leader_name: str = "熬鹰资本"

    # 数据源（2026-11-26 真实核验修正）
    # 关键：域名必须是 www.binance.com，不是 bapi.binance.com（后者整体 302 到首页）。
    # 参数名必须是 portfolioId，不是 uid；history 接口必须 POST JSON body。
    bapi_base: str = "https://www.binance.com"
    endpoint_order: str = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history"
    endpoint_position: str = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/position-history"
    endpoint_detail: str = "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail"
    proxy: str = ""  # 首选代理；留空走 requests 默认环境
    # 代理候选池：本机出口波动，单代理 502 时按序轮换（实测 7890 会间歇性 502）
    proxy_candidates: str = "http://127.0.0.1:7890"
    # 每轮拉取的最新页条数（热运行；冷启动用全量分页回填）
    page_size: int = 100
    # position 端点专用：该端点无游标（indexValue 恒空），只能靠 pageSize 一次拿全。
    # 实测 100 时 total=109 但只返回 100 条，200 时可拿全 112 条。
    position_page_size: int = 200
    # 冷启动全量回填最大页数（防无限翻页）
    bootstrap_max_pages: int = 20
    # 强制重新全量回填：跳过 bootstrap_done 标志，用于历史缺口修复后补数。
    # 只补历史不下单；补完自动清除该标志（见 daemon 的 mark_bootstrap_done）。
    force_bootstrap: bool = False
    # 启动增量补采（停机漏采修复）：重启后用 indexValue 往历史翻页，直到
    # 「本页最早成交 <= 本地最新成交」即接上基线。无缺口时第一页就停。
    # 只补历史落库 + 整体重建镜像，不生成执行信号、不下单。
    catchup_enabled: bool = True
    catchup_max_pages: int = 20

    # 资金映射（D4 由用户定，默认纸面 1000 USDT）
    allocated_capital: float = 1000.0
    # D5 部署位置由用户定，代码只提供入口

    # 【2026-12-08 用户拍板，同日调整为 10x】杠杆放大跟随倍数：名义 = 资金 × B2权重 × 本倍数。
    # 目的：100U 测试档下小额信号（3~4U）越过 MIN_NOTIONAL(5U) 门槛，避免拒单。
    # 保证金占用 = 名义 / 本倍数 = 未放大的基础映射 → 杠杆本身不放大保证金占用。
    # 但名义放大 = 盈亏绝对额放大，故必须配合 stop_loss_pct 使用。
    # 部署默认（Config.load）为用户拍板的 10x；此 dataclass 字段保留 1.0
    # 仅供直接构造的单元测试隔离。实际生效值被 CT_MAX_LEVERAGE 硬上限 clamp。
    follow_leverage: float = 1.0
    # 【2026-12-08 用户拍板，同日调整为 5%】价格止损：浮亏达此比例自动生成 reduceOnly 平仓信号。
    # 0.0/负数 = 关闭。推翻原 README「不挂止损」设计——用户明确要求。
    # 部署默认（Config.load）为 0.05；此 dataclass 字段保留 0.08 仅供测试隔离。
    # ⚠️ 口径：这是【标的价格变动百分比】，不是保证金亏损百分比。
    #    10x 杠杆下标的反向 5% ≈ 保证金亏损 50%！若要保证金亏 5% 即止损，
    #    应设 CT_STOP_LOSS_PCT=0.005。默认值 0.05 是按用户字面要求设置。
    stop_loss_pct: float = 0.08
    # 【2026-12-24 用户要求】保本损：盈利后把止损抬到成本价上方。
    # breakeven_trigger_pct = 标的价格相对成本的盈利幅度，达到后启用保本损。
    #   口径同 stop_loss_pct（标的价格百分比）：0.025 = 价格涨 2.5%（5x 下约保证金 +12.5%）。
    #   取值依据 ETH 4h ATR(14)≈2.48%、近 30 日均振幅 3.07%，放 1 倍 ATR 外避免噪声打掉。
    # breakeven_buffer_pct = 保本止损挂在「成本 ± 缓冲」而不是恰好成本：
    #   双边 taker 手续费约 0.10% 价格，留 0.2% 避免触发后仍小亏。
    #   0 / 负数 = 关闭保本损（只保留原 -stop_loss_pct 止损）。
    breakeven_trigger_pct: float = 0.0
    breakeven_buffer_pct: float = 0.0
    # 【2026-12-24】按品种波动自适应：触发线 = mult × 该品种 4h ATR%。
    # mult<=0 = 用固定 breakeven_trigger_pct（旧行为）；ATR 取不到也回退固定值。
    # 默认 1.0（≈1 倍 ATR），并夹在 [min,max] 防止极端行情下触发线过近/过远。
    breakeven_atr_mult: float = 0.0
    breakeven_trigger_min: float = 0.01
    breakeven_trigger_max: float = 0.08

    # 模式开关：paper 默认，live 必须显式开启且凭证齐全
    mode: str = "paper"  # paper | live
    api_key: str = ""       # 单账户回退（无 CT_ACCOUNT_N_* 时）
    api_secret: str = ""
    accounts: tuple[AccountConfig, ...] = ()  # 多账户：CT_ACCOUNT_1_* / CT_ACCOUNT_2_* ...

    # DB：仅用于本地/自建库；不连 prod。留空则用 SQLite 本地文件
    database_url: str = ""

    # 开仓新信号邮件通知：默认关闭，避免 paper 回放把邮箱打爆。
    # 复用系统 SMTP_* 环境变量（Settings/EmailNotifier），不另存凭证。
    # 收件人留空则依次回退 ADMIN_EMAIL → SMTP_TO。
    email_notify_open: bool = False
    email_notify_to: str = ""
    # 全动作通知：默认 False 保持旧行为（只 OPEN_ 逐笔即时发）。
    # True 时 OPEN/ADD/REDUCE/CLOSE/HOLD 全部纳入，按品种+5分钟窗口聚合成一封，
    # 避免高频平仓潮（实测 PEPE 225 笔/小时）把邮箱打爆。
    email_notify_all: bool = False
    email_digest_window_sec: int = 300

    # 纸面回放：从 fixtures/*.json 读，不发网络请求
    replay_mode: bool = False
    replay_dir: str = "fixtures"

    risk: RiskGates = field(default_factory=RiskGates.from_env)
    health: HealthConfig = field(default_factory=HealthConfig.from_env)

    @staticmethod
    def _parse_accounts() -> tuple[AccountConfig, ...]:
        """从 CT_ACCOUNT_N_{NAME,API_KEY,API_SECRET,CAPITAL} 解析账户列表。

        N 从 1 连续递增，遇到缺 API_KEY 的序号即停止（容忍空洞前的间隔断点）。
        没有任何账户时返回空 tuple，回退到单账户 api_key/api_secret。
        """
        out: list[AccountConfig] = []
        i = 1
        while True:
            key = _env(f"CT_ACCOUNT_{i}_API_KEY")
            if not key:
                break
            secret = _env(f"CT_ACCOUNT_{i}_API_SECRET")
            name = _env(f"CT_ACCOUNT_{i}_NAME", f"sub{i}") or f"sub{i}"
            cap = _float(f"CT_ACCOUNT_{i}_CAPITAL", 1000.0)
            out.append(AccountConfig(name=name, api_key=key, api_secret=secret,
                                     allocated_capital=cap))
            i += 1
        return tuple(out)

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "Config":
        # 关键：先加载 .env，否则用户填的凭证/账户列表全部读不到
        base = base_dir or Path(__file__).parent
        _load_dotenv(base / ".env")
        cfg = cls(
            leader_uid=_env("CT_LEADER_UID", "5075281354358777856"),
            leader_name=_env("CT_LEADER_NAME", "熬鹰资本"),
            proxy=_env("CT_PROXY", ""),
            proxy_candidates=_env("CT_PROXY_CANDIDATES", "http://127.0.0.1:7890"),
            page_size=_int("CT_PAGE_SIZE", 100),
            position_page_size=_int("CT_POSITION_PAGE_SIZE", 200),
            bootstrap_max_pages=_int("CT_BOOTSTRAP_MAX_PAGES", 20),
            force_bootstrap=_bool("CT_FORCE_BOOTSTRAP", False),
            catchup_enabled=_bool("CT_CATCHUP_ENABLED", True),
            catchup_max_pages=_int("CT_CATCHUP_MAX_PAGES", 20),
            allocated_capital=_float("CT_ALLOCATED_CAPITAL", 1000.0),
            follow_leverage=_float("CT_FOLLOW_LEVERAGE", 10.0),
            stop_loss_pct=_float("CT_STOP_LOSS_PCT", 0.05),
            breakeven_trigger_pct=_float("CT_BREAKEVEN_TRIGGER_PCT", 0.025),
            breakeven_buffer_pct=_float("CT_BREAKEVEN_BUFFER_PCT", 0.002),
            breakeven_atr_mult=_float("CT_BREAKEVEN_ATR_MULT", 1.0),
            breakeven_trigger_min=_float("CT_BREAKEVEN_TRIGGER_MIN", 0.01),
            breakeven_trigger_max=_float("CT_BREAKEVEN_TRIGGER_MAX", 0.08),
            mode=_env("CT_MODE", "paper").lower(),
            api_key=_env("CT_API_KEY", ""),
            api_secret=_env("CT_API_SECRET", ""),
            accounts=cls._parse_accounts(),
            database_url=_env("CT_DATABASE_URL", ""),
            email_notify_open=_bool("CT_EMAIL_NOTIFY_OPEN", False),
            email_notify_to=_env("CT_EMAIL_NOTIFY_TO", ""),
            email_notify_all=_bool("CT_EMAIL_NOTIFY_ALL", False),
            email_digest_window_sec=max(30, _int("CT_EMAIL_DIGEST_WINDOW_SEC", 300)),
            replay_mode=_bool("CT_REPLAY_MODE", False),
            replay_dir=_env("CT_REPLAY_DIR", "fixtures"),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.mode not in {"paper", "live"}:
            raise ValueError(f"CT_MODE 必须是 paper 或 live，收到: {self.mode!r}")
        if self.mode == "live":
            accts = self.active_accounts
            if not accts:
                raise ValueError("live 模式必须提供子账户凭证 CT_ACCOUNT_N_*（或单账户 CT_API_KEY/SECRET）")
            for a in accts:
                if not a.api_key or not a.api_secret:
                    raise ValueError(f"账户 {a.name} 缺少 api_key/secret（用户自填，程序不输出）")
                if a.allocated_capital <= 0:
                    raise ValueError(f"账户 {a.name} allocated_capital 必须 > 0")
        if self.risk.max_leverage <= 0:
            raise ValueError("CT_MAX_LEVERAGE 必须 > 0")
        if self.follow_leverage < 0:
            raise ValueError("CT_FOLLOW_LEVERAGE 不能为负")
        if self.risk.min_notional_floor < 0:
            raise ValueError("CT_MIN_NOTIONAL_FLOOR 不能为负")
        if self.breakeven_trigger_pct < 0:
            raise ValueError("CT_BREAKEVEN_TRIGGER_PCT 不能为负")
        if self.breakeven_buffer_pct < 0:
            raise ValueError("CT_BREAKEVEN_BUFFER_PCT 不能为负")
        if self.breakeven_atr_mult < 0:
            raise ValueError("CT_BREAKEVEN_ATR_MULT 不能为负")
        if self.breakeven_trigger_min < 0 or self.breakeven_trigger_max < 0:
            raise ValueError("CT_BREAKEVEN_TRIGGER_MIN/MAX 不能为负")
        if self.breakeven_trigger_max and self.breakeven_trigger_min > self.breakeven_trigger_max:
            raise ValueError("CT_BREAKEVEN_TRIGGER_MIN 不能大于 MAX")

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def active_accounts(self) -> tuple[AccountConfig, ...]:
        """实际参与跟单的账户：多账户优先，否则回退单账户。"""
        if self.accounts:
            return self.accounts
        if self.api_key and self.api_secret:
            return (AccountConfig(name="default", api_key=self.api_key,
                                  api_secret=self.api_secret,
                                  allocated_capital=self.allocated_capital),)
        return ()
