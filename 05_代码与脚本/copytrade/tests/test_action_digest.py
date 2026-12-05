"""全动作汇总邮件单测：全动作纳入 / 5分钟窗口聚合 / 跨窗拆分 / HOLD / 去重。

工单背景：用户要求「所有操作都发邮件提醒」，但 PEPE 高峰实测 225 笔/小时，
逐笔发会打爆邮箱。方案：同品种 + N 分钟窗口聚合成一封，逐笔列明细。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from notifier import (  # noqa: E402
    AccountOutcome,
    OpenSignalEvent,
    build_action_digest_html,
)
from state_machine import Confidence, FollowSignal, SignalStatus  # noqa: E402
from store import Store  # noqa: E402


def _sig(action="OPEN_SHORT", symbol="ANTUSDT", dedup="k1", direction=-1) -> FollowSignal:
    return FollowSignal(
        symbol=symbol, position_side="SHORT" if direction < 0 else "LONG",
        action=action, qty=0.13, direction=direction, price=109.0,
        order_time=1730000000000, confidence=Confidence.HIGH,
        status=SignalStatus.READY, reason="双向持仓 SHORT+SELL", rule="p2_short_sell",
        dedup_key=dedup,
    )


class _DigestRecorder:
    """记录 send_digest 调用；也保留 send 供降级路径断言。"""

    def __init__(self):
        self.digests = []   # (symbol, events, window_start, window_sec)
        self.singles = []

    def send_digest(self, symbol, events, window_start, window_sec):
        self.digests.append((symbol, events, window_start, window_sec))
        return True

    def send(self, event, note=""):
        self.singles.append(event)
        return True


def _daemon(tmp_path, cfg=None, notifier=None) -> CopyTradeDaemon:
    return CopyTradeDaemon(cfg or Config(), log=lambda m: None,
                           base_dir=tmp_path, notifier=notifier)


# ---------- 配置 ----------

def test_notify_all_flag_defaults_off(monkeypatch):
    """默认保持旧行为：只 OPEN_ 逐笔发，不因新功能改变既有部署。"""
    import os
    for k in ("CT_EMAIL_NOTIFY_ALL", "CT_EMAIL_DIGEST_WINDOW_SEC"):
        monkeypatch.delenv(k, raising=False)
    cfg = Config()
    assert cfg.email_notify_all is False
    assert cfg.email_digest_window_sec == 300


def test_digest_window_env_override(monkeypatch):
    monkeypatch.setenv("CT_EMAIL_NOTIFY_ALL", "true")
    monkeypatch.setenv("CT_EMAIL_DIGEST_WINDOW_SEC", "60")
    cfg = Config.load()
    assert cfg.email_notify_all is True
    assert cfg.email_digest_window_sec == 60


def test_digest_window_floor(monkeypatch):
    """窗口下限 30s，防止误配 0 导致除零 / 每笔一封。"""
    monkeypatch.setenv("CT_EMAIL_DIGEST_WINDOW_SEC", "0")
    assert Config.load().email_digest_window_sec == 30


# ---------- 缓冲与窗口 ----------

def test_all_actions_buffered_into_one_window(tmp_path):
    """同品种多笔归入同一窗口桶，窗口关闭后只发一封、含全部笔数。"""
    cfg = replace(Config(), email_notify_open=True, email_notify_all=True,
                  email_digest_window_sec=300)
    rec = _DigestRecorder()
    d = _daemon(tmp_path, cfg, rec)
    evs = {
        f"k{i}": OpenSignalEvent(signal=_sig(action=a, dedup=f"k{i}"))
        for i, a in enumerate(["OPEN_SHORT", "ADD_SHORT", "REDUCE_SHORT", "CLOSE_SHORT"])
    }
    d._buffer_digest(evs)
    # 窗口未关：缓冲里攒着，还没发
    assert rec.digests == []
    assert sum(len(v) for v in d._digest_buf.values()) == 4
    # 推进到下一窗口
    now = __import__("time").time() + 400
    d._flush_stale_digests(now)
    assert len(rec.digests) == 1
    sym, batch, start, win = rec.digests[0]
    assert sym == "ANTUSDT" and win == 300
    assert {e.signal.action for e in batch} == {
        "OPEN_SHORT", "ADD_SHORT", "REDUCE_SHORT", "CLOSE_SHORT"}


def test_cross_symbol_split_into_separate_emails(tmp_path):
    """不同品种即使同窗口也各发一封，不混在一起。"""
    cfg = replace(Config(), email_notify_open=True, email_notify_all=True)
    rec = _DigestRecorder()
    d = _daemon(tmp_path, cfg, rec)
    d._buffer_digest({
        "a": OpenSignalEvent(signal=_sig(symbol="ANTUSDT")),
        "b": OpenSignalEvent(signal=_sig(symbol="BTCUSDT", direction=1)),
    })
    d._flush_stale_digests(__import__("time").time() + 400)
    assert {x[0] for x in rec.digests} == {"ANTUSDT", "BTCUSDT"}
    assert len(rec.digests) == 2


def test_hold_event_buffered_with_no_outcomes(tmp_path):
    """HOLD 也纳入汇总；其 outcomes 为空，HTML 走「挂起」兜底不报错。"""
    cfg = replace(Config(), email_notify_open=True, email_notify_all=True)
    rec = _DigestRecorder()
    d = _daemon(tmp_path, cfg, rec)
    hold = _sig(action="HOLD")
    hold.status = SignalStatus.HOLD
    d._buffer_digest({"h": OpenSignalEvent(signal=hold)})
    d._flush_stale_digests(__import__("time").time() + 400)
    assert rec.digests[0][1][0].outcomes == []
    html = build_action_digest_html("ANTUSDT", rec.digests[0][1], "paper",
                                    rec.digests[0][2], 300)
    assert "挂起" in html
    assert "HOLD" not in html   # 内部代号不外露


def test_flush_all_digests_forces_unclosed_window(tmp_path):
    """进程退出收口：未关闭窗口强制发出，最后几笔不丢。"""
    cfg = replace(Config(), email_notify_open=True, email_notify_all=True)
    rec = _DigestRecorder()
    d = _daemon(tmp_path, cfg, rec)
    d._buffer_digest({"k": OpenSignalEvent(signal=_sig())})
    assert rec.digests == []
    d.flush_all_digests()
    assert len(rec.digests) == 1 and d._digest_buf == {}


def test_legacy_mode_unchanged(tmp_path):
    """email_notify_all=False 时仍走逐笔 send()，不建汇总缓冲。"""
    cfg = replace(Config(), email_notify_open=True, email_notify_all=False)
    rec = _DigestRecorder()
    d = _daemon(tmp_path, cfg, rec)
    assert d.cfg.email_notify_all is False
    assert d._digest_buf == {}
    # 旧路径直接 send，不经 digest
    d.notifier.send(OpenSignalEvent(signal=_sig()))
    assert len(rec.singles) == 1 and rec.digests == []


# ---------- 去重与 HTML ----------

def test_digest_notify_log_dedup(tmp_path, monkeypatch):
    """同一 (品种, 窗口起点) 只发一封，重启/重复轮次不重发。"""
    import dataclasses
    import notifier as nt_mod

    cfg = dataclasses.replace(Config(), email_notify_open=True, email_notify_all=True)
    store = Store(base_dir=tmp_path)
    rec = _DigestRecorder()

    class FakeEmail:
        configured = True
        def __init__(self, settings): pass
        def send(self, subject, body_html, from_name="", to=None):
            return True, "ok"

    monkeypatch.setattr(nt_mod, "_smtp_settings", lambda: type("S", (), {
        "admin_email": None, "smtp_to": "a@b.com"})())
    monkeypatch.setattr(nt_mod, "EmailNotifier", lambda s: FakeEmail(s))

    n = nt_mod.OpenSignalNotifier(cfg, store, lambda m: None)
    evs = [OpenSignalEvent(signal=_sig())]
    assert n.send_digest("ANTUSDT", evs, 1000.0, 300) is True
    assert n.send_digest("ANTUSDT", evs, 1000.0, 300) is False  # 去重
    assert n.send_digest("ANTUSDT", evs, 1300.0, 300) is True   # 下一窗口放行


def test_digest_html_lists_all_detail(tmp_path):
    """HTML 含笔数、时间窗、每笔动作/判据/账户结果；外部字段转义。"""
    evs = [
        OpenSignalEvent(signal=_sig(action="OPEN_SHORT"),
                        outcomes=[AccountOutcome("sub1", approved=True, executed=True,
                                                 qty=0.13, notional=14.21)]),
        OpenSignalEvent(signal=_sig(action="CLOSE_SHORT", dedup="k2"),
                        outcomes=[AccountOutcome("sub2", approved=False,
                                                 reason="无持仓")]),
    ]
    html = build_action_digest_html("ANTUSDT", evs, "paper", 1730000000.0, 300,
                                    leader_name="熬鹰资本")
    assert "2 笔操作" in html
    assert "开仓做空" in html and "平仓做空" in html
    assert "OPEN_SHORT" not in html and "CLOSE_SHORT" not in html
    assert "熬鹰资本" in html
    assert "账户1" in html and "账户2" in html
    assert "多头持仓上买入" not in html  # 本例是空头判据
    assert "空头持仓上卖出" in html      # p2_short_sell 已汉化
    assert "模拟盘" in html and "paper" not in html
    assert "<script" not in html.lower()


# ---------- 可读性改造（2026-12-03，用户反馈「完全看不懂」） ----------

def test_digest_html_human_readable_with_units_and_lag():
    """ANTUSDT 真实邮件复刻：人话/单位/金额/成交时间 vs 发信窗口/13h 补录提示。"""
    window_start = 1_796_280_000.0
    window_sec = 300
    order_time_ms = int((window_start + window_sec - 13 * 3600) * 1000)
    sig = _sig(action="ADD_SHORT", symbol="ANTUSDT", direction=-1, dedup="ant1")
    sig.qty, sig.price, sig.order_time = 870.32, 114.9, order_time_ms
    sig.rule = "p2_short_sell"
    sig.reason = "双向持仓 SHORT+SELL"
    evs = [OpenSignalEvent(
        signal=sig,
        outcomes=[AccountOutcome("sub1", approved=True, executed=True,
                                 qty=0.131122, notional=15.07)],
    )]
    body = build_action_digest_html("ANTUSDT", evs, "paper", window_start, window_sec)

    # 人话动作与判据（用户第一眼能看懂）
    assert "加仓做空" in body and "空头持仓上卖出 = 加仓做空" in body
    # 用户要求：邮件不用英文——内部代号一律不展示
    assert "ADD_SHORT" not in body and "p2_short_sell" not in body and "ant1" not in body
    # 数量单位与金额对照：交易员 870.32 张 vs 我方 0.131122 张（小数不被四舍五入成 0）
    assert "870.32 张" in body and "0.131122 张" in body and "USDT/张" in body
    assert f"{870.32 * 114.9:,.2f} USDT" in body and "15.07 USDT" in body
    # paper 必须最显眼
    assert "没有下真实单" in body
    # 13 小时差必须解释，且区分成交时间与发信窗口
    assert "历史成交补录" in body and "不是成交时间" in body


def test_digest_html_no_lag_hint_for_fresh_signal():
    """实时信号（几秒前成交）不能误报补录。"""
    import time as _t
    now = _t.time()
    sig = _sig(dedup="fresh")
    sig.order_time = int(now * 1000)
    body = build_action_digest_html("ANTUSDT", [OpenSignalEvent(signal=sig)],
                                    "paper", now - 30, 60)
    assert "历史成交补录" not in body
