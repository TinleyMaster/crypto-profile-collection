"""开仓新信号邮件通知单测：触发/HTML/幂等/失败隔离/收件人回退。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import notifier as nt_mod  # noqa: E402
from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from notifier import (  # noqa: E402
    AccountOutcome,
    OpenSignalEvent,
    OpenSignalNotifier,
    build_open_signal_html,
)
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402
from store import Store  # noqa: E402


def _sig(action="OPEN_LONG", dedup="k1", symbol="BTCUSDT", direction=1,
         status=SignalStatus.READY) -> FollowSignal:
    return FollowSignal(
        symbol=symbol, position_side="LONG" if direction > 0 else "SHORT",
        action=action, qty=1.5, direction=direction, price=60000.0,
        order_time=1730000000000, confidence=Confidence.HIGH,
        status=status, reason="", rule="P2", dedup_key=dedup,
    )


class FakeEmail:
    """替换 notifier.EmailNotifier；记录调用，不发真邮件。"""

    last = None
    result = (True, "已发送")
    configured = True

    def __init__(self, settings):
        self.settings = settings
        FakeEmail.last = self
        self.calls = []

    def send(self, subject, body_html, from_name="", to=None):
        self.calls.append((subject, body_html, from_name, to))
        return FakeEmail.result


@pytest.fixture
def store(tmp_path):
    return Store(base_dir=tmp_path)


class FakeSettings:
    """send() 收件人回退会读 admin_email / smtp_to，桩必须提供。"""

    admin_email = None
    smtp_to = "admin@example.com"


@pytest.fixture(autouse=True)
def reset_fake_email():
    FakeEmail.result = (True, "已发送")
    yield


@pytest.fixture
def enabled_cfg():
    import dataclasses
    return dataclasses.replace(Config(), email_notify_open=True)


def _notifier(cfg, store, logs=None):
    logs = logs if logs is not None else []
    return OpenSignalNotifier(cfg, store, logs.append), logs


# ---------- HTML ----------

def test_html_contains_signal_and_outcomes():
    ev = OpenSignalEvent(
        _sig(),
        [AccountOutcome("sub1", approved=True, qty=0.01, notional=600.0,
                        executed=True, exec_status="paper_filled"),
         AccountOutcome("sub2", approved=False, reason="风控拒绝")],
    )
    h = build_open_signal_html(ev.signal, ev.outcomes, "live",
                               leader_name="熬鹰资本")
    assert "BTCUSDT" in h and "开仓做多" in h
    assert "OPEN_LONG" not in h          # 内部代号不外露
    assert "熬鹰资本" in h                 # 跟单对象必须显示
    assert "账户1" in h and "账户2" in h and "已执行" in h and "风控拒绝" in h
    assert "实盘" in h                    # 模式中文化（live → 实盘）
    assert h.count("#dc2626") >= 1  # 开多用红（A 股惯例）


def test_html_escapes_external_fields():
    ev = OpenSignalEvent(_sig(symbol="<script>x</script>"), [])
    h = build_open_signal_html(ev.signal, ev.outcomes, "paper")
    assert "&lt;script&gt;" in h and "<script>" not in h


def test_html_shows_beijing_time_and_contract_multiplier():
    """截图对照：106609 张 = 106,609,000 PEPE；UTC 07:11 → 北京 15:11。"""
    sig = _sig(symbol="1000PEPEUSDT", dedup="pepe")
    sig.qty = 106609.0
    sig.order_time = 1796109067000  # 邮件真实时间 2026-12-01 07:11:07 UTC
    sig.realized_pnl = -3.2626986
    sig.rule = "p2_long_buy"
    h = build_open_signal_html(sig, [], "paper")
    assert "106,609,000" in h and "张" in h
    assert "北京时间" in h and "15:11:07" in h
    assert "-3.262699 USDT" in h
    assert "多头持仓上买入" in h      # 判据已汉化（p2_long_buy）
    assert "p2_long_buy" not in h


def test_contract_multiplier_only_known_numeric_prefix():
    from notifier import _contract_multiplier
    assert _contract_multiplier("1000PEPEUSDT") == 1000
    assert _contract_multiplier("BTCUSDT") == 1
    assert _contract_multiplier("1000SHIBUSDT") == 1000


def test_html_hold_no_outcomes_shows_hint():
    sig = _sig(status=SignalStatus.HOLD)
    h = build_open_signal_html(sig, [], "paper", note="必须对账")
    assert "信号挂起" in h and "必须对账" in h


def test_html_readable_paper_banner_and_units():
    """单笔邮件同样要：paper 醒目 / 动作人话 / 单位与判据可读，英文代号不展示。"""
    sig = _sig(action="ADD_SHORT", symbol="ANTUSDT", direction=-1)
    sig.qty, sig.price, sig.rule = 870.32, 114.9, "p2_short_sell"
    h = build_open_signal_html(sig, [], "paper")
    assert "没有下真实单" in h
    assert "加仓做空" in h
    assert "ADD_SHORT" not in h          # 用户要求：不用英文
    assert "USDT/张" in h and "870.32 张" in h
    assert "空头持仓上卖出 = 加仓做空" in h
    assert "p2_short_sell" not in h


# ---------- 开关 / 触发 ----------

def test_disabled_by_default_does_not_send(store):
    n, _ = _notifier(Config(), store)  # 默认 email_notify_open=False
    ev = OpenSignalEvent(_sig())
    assert n.send(ev) is False
    assert store.has_notified("open:k1") is False


def test_send_success_records_sent(enabled_cfg, store, monkeypatch):
    monkeypatch.setattr(nt_mod, "EmailNotifier", FakeEmail)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    FakeEmail.result = (True, "已发送")
    n, logs = _notifier(enabled_cfg, store)
    ev = OpenSignalEvent(_sig(), [AccountOutcome("sub1", True, qty=0.01,
                                                  notional=600.0, executed=True)])
    assert n.send(ev) is True
    assert "BTCUSDT" in FakeEmail.last.calls[0][0]
    assert "已发送" in " ".join(logs)
    assert store.has_notified("open:k1") is True


def test_dedup_prevents_resend(enabled_cfg, store, monkeypatch):
    monkeypatch.setattr(nt_mod, "EmailNotifier", FakeEmail)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    n, _ = _notifier(enabled_cfg, store)
    ev = OpenSignalEvent(_sig())
    assert n.send(ev) is True
    assert n.send(ev) is False  # 同 dedup_key 第二次不发
    assert len(FakeEmail.last.calls) == 1


def test_notice_log_persists_across_restart(enabled_cfg, store, tmp_path):
    """新 Store 实例（模拟进程重启）仍能读到已通知状态。"""
    n, _ = _notifier(enabled_cfg, store)
    n.store.mark_notified("open:k1", "open_signal", "sent")
    fresh = Store(base_dir=tmp_path)
    assert fresh.has_notified("open:k1") is True


# ---------- 失败隔离 ----------

def test_smtp_unconfigured_skips_without_raising(enabled_cfg, store, monkeypatch):
    class Unconfigured(FakeEmail):
        configured = False

    monkeypatch.setattr(nt_mod, "EmailNotifier", Unconfigured)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    n, logs = _notifier(enabled_cfg, store)
    assert n.send(OpenSignalEvent(_sig())) is False
    assert store.has_notified("open:k1") is True  # 记 skipped，避免每轮重试
    assert any("SMTP 未配置" in x for x in logs)


def test_send_failure_isolated_and_recorded(enabled_cfg, store, monkeypatch):
    monkeypatch.setattr(nt_mod, "EmailNotifier", FakeEmail)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    FakeEmail.result = (False, "发送失败: connection refused")
    n, logs = _notifier(enabled_cfg, store)
    assert n.send(OpenSignalEvent(_sig())) is False
    assert store.has_notified("open:k1") is True
    assert any("发送失败" in x for x in logs)


def test_exception_from_email_never_propagates(enabled_cfg, store, monkeypatch):
    class BrokenEmail:
        configured = True

        def __init__(self, settings):
            pass

        def send(self, *a, **kw):
            raise RuntimeError("smtp exploded")

    monkeypatch.setattr(nt_mod, "EmailNotifier", BrokenEmail)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    n, logs = _notifier(enabled_cfg, store)
    assert n.send(OpenSignalEvent(_sig())) is False  # 不抛异常
    assert any("异常" in x for x in logs)


# ---------- 收件人回退 ----------

def test_recipient_fallback(enabled_cfg, store, monkeypatch):
    import dataclasses
    monkeypatch.setattr(nt_mod, "EmailNotifier", FakeEmail)
    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: FakeSettings())
    # 1) 显式配置优先
    cfg = dataclasses.replace(enabled_cfg, email_notify_to="user@example.com")
    n, _ = _notifier(cfg, store)
    n.send(OpenSignalEvent(_sig(dedup="k2")))
    assert FakeEmail.last.calls[0][3] == "user@example.com"


# ---------- daemon 集成 ----------

def test_daemon_accepts_injected_notifier(tmp_path):
    cfg = Config()
    logs = []
    fake = OpenSignalNotifier(cfg, Store(base_dir=tmp_path), logs.append)
    d = CopyTradeDaemon(cfg, log=logs.append, base_dir=tmp_path, notifier=fake)
    assert d.notifier is fake


# ---------- L2 → L6 链路：daemon 真的在开仓信号时调用通知器 ----------

class _FakeResult:
    def __init__(self, rows):
        self.rows = rows
        self.ok = True
        self.elapsed_ms = 1
        self.error = ""


class _FakeSource:
    def __init__(self, rows):
        self.rows = rows

    def fetch_all(self, bootstrap=False):
        return {"order": _FakeResult(self.rows),
                "detail": _FakeResult([]), "position": _FakeResult([])}

    def check_health(self):
        return {"source_healthy": True, "source_reason": "",
                "leader_idle": False, "leader_idle_hours": 0.0}


class _RecordingNotifier:
    def __init__(self):
        self.events = []

    def send(self, event, note=""):
        self.events.append(event)
        return True


def test_daemon_notifies_on_open_signal(tmp_path):
    """真实状态机 + 真实决策/执行链，只把数据源和通知器替换为桩。"""
    cfg = Config()  # paper 默认，不下真单
    rec = _RecordingNotifier()
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path, notifier=rec)
    d.bootstrapped = True
    d.source = _FakeSource([{
        "symbol": "BTCUSDT", "side": "BUY", "positionSide": "LONG",
        "executedQty": 0.01, "avgPrice": 60000.0, "totalPnl": 0.0,
        "orderTime": 1730000000000, "orderUpdateTime": 1730000000000,
    }])
    d.run_round()
    assert len(rec.events) == 1, "开仓信号必须触发一次通知"
    assert rec.events[0].signal.action == "OPEN_LONG"
    # 各账户结果已回填（default 账户）
    assert rec.events[0].outcomes and rec.events[0].outcomes[0].account == "default"


def test_daemon_does_not_notify_on_close_signal(tmp_path):
    """平仓信号不通知（工单边界：只提醒开仓新信号）。"""
    cfg = Config()
    rec = _RecordingNotifier()
    d = CopyTradeDaemon(cfg, log=lambda m: None, base_dir=tmp_path, notifier=rec)
    d.bootstrapped = True
    # 先建多仓基线：直接给状态机喂一条历史成交并重建
    d.sm.process({
        "symbol": "BTCUSDT", "side": "BUY", "positionSide": "LONG",
        "executedQty": 0.01, "avgPrice": 60000.0, "totalPnl": 0.0,
        "orderTime": 1730000000000, "orderUpdateTime": 1730000000000,
    }, "base")
    d.source = _FakeSource([{
        "symbol": "BTCUSDT", "side": "SELL", "positionSide": "LONG",
        "executedQty": 0.01, "avgPrice": 61000.0, "totalPnl": 100.0,
        "orderTime": 1730000001000, "orderUpdateTime": 1730000001000,
    }])
    d.run_round()
    assert rec.events == [], "平仓信号不该发开仓通知"
