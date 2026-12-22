# -*- coding: utf-8 -*-
"""Catalyst Pre2 每日监控邮件守卫测试（纯函数，无需 DB / SMTP）。"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
MAIL_SCRIPT = CODE_ROOT / "scripts" / "bin" / "catalyst_pre2_daily_mail.py"


def _load():
    spec = importlib.util.spec_from_file_location("catalyst_pre2_daily_mail", MAIL_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load()


def _layers(oos_base=7.7, d30_base=12.4, oos_hi=75.3, d30_hi=73.7, n=500):
    def mk(period, pre2, big13):
        return {"period": period, "pre2": pre2, "n": n, "big13": big13,
                "big19": round(big13 * 0.5, 1), "hit72": 0.52, "abs72": 10.0,
                "sparse_warning": None}
    return {
        ("IS", 0): mk("IS", 0, 6.7),
        ("IS", 1): mk("IS", 1, 19.0),
        ("IS", 2): mk("IS", 2, 50.3),
        ("OOS", 0): mk("OOS", 0, oos_base),
        ("OOS", 1): mk("OOS", 1, 33.1),
        ("OOS", 2): mk("OOS", 2, oos_hi),
        ("30D", 0): mk("30D", 0, d30_base),
        ("30D", 1): mk("30D", 1, 37.2),
        ("30D", 2): mk("30D", 2, d30_hi),
    }


def _snap(hits=0, leak_alerts=0, rows=None):
    return {"hits": hits, "open_total": 2603, "leak_alerts": leak_alerts,
            "no_market_daily": 0, "rows": rows or []}


def _base7(hits=0):
    return {"values": [0] * 7, "avg7": 0.0, "delta": float(hits),
            "ratio": None, "estimated_days": 0}


def test_subject_and_fixed_disclaimer():
    assert M.SUBJECT == "【Catalyst Pre2 事前波动前兆 | 每日监控报告】"
    assert M.FIXED_DISCLAIMER == "pre2 仅识别波动前兆，无法预判涨跌"
    assert "resonance" not in M.EXANTE_JOIN_SQL.lower()
    assert "market_date < s.created_at::date" in M.EXANTE_JOIN_SQL


def test_zero_hits_still_renders_mail():
    snap = _snap(hits=0)
    assess = M._assess(_layers(), snap)
    html = M.render_html(date(2026, 12, 22), snap, _base7(0), _layers(), assess)
    assert "当日命中 0" in html
    assert M.FIXED_DISCLAIMER in html
    assert "不提供交易建议" in html
    assert "【⚠️ 风险预警】" in html  # lift 下滑触发，规则 2


def test_leak_alert_shows_blocked_fields():
    snap = _snap(hits=1, leak_alerts=2, rows=[{
        "symbol": "AAA", "name": "AAA", "prelaunch_ret_24h": 1.0,
        "exante_mcap": 1e8, "vol20": 12.0, "vratio": 4.0,
        "feature_date": "2026-12-22", "created_at": "2026-12-22T00:00:00+00:00",
        "exante_leak_alert": True,
    }])
    layers = _layers(oos_base=8.0, d30_base=8.0, oos_hi=75.0, d30_hi=73.0)
    assess = M._assess(layers, snap)
    html = M.render_html(date(2026, 12, 22), snap, _base7(1), layers, assess)
    assert assess["is_risk_alert"] is True
    assert "【⚠️ 风险预警】" in html
    assert "exante_leak_alert 泄露告警" in html
    for f in M.BLOCKED_FIELDS:
        assert f in html
    assert "vol20" in html and "vratio" in html and "事前市值" in html


def test_lift_drop_due_to_baseline_vs_factor_decay():
    # 基线抬升驱动：pre2=2 绝对水平稳定 → 归因 baseline，不算因子衰减
    snap = _snap()
    a1 = M._assess(_layers(oos_base=7.7, d30_base=12.4, oos_hi=75.3, d30_hi=73.7), snap)
    assert a1["driver"] == "baseline"
    assert "因子本身效果未见衰减" in a1["notes"][0]
    assert a1["is_risk_alert"] is True  # lift 下滑仍按规则预警
    assert "属市场基线变化而非因子绝对效果衰减" in a1["risk_flags"][0]

    # 因子本身衰减：pre2=2 绝对水平显著下滑，基线未同步抬升
    a2 = M._assess(_layers(oos_base=8.0, d30_base=8.5, oos_hi=75.0, d30_hi=35.0), snap)
    assert a2["driver"] == "factor_decay"
    assert "因子本身效果出现衰减" in a2["notes"][0]


def test_sparse_warning():
    layers = _layers(n=50)  # 低于 EXANTE_SPARSE_WARN_N=100
    assess = M._assess(layers, _snap())
    assert assess["sparse"] is True
    assert "统计不稳定，不可交易" in assess["notes"][0]
    html = M.render_html(date(2026, 12, 22), _snap(), _base7(), layers, assess)
    assert "统计不稳定，不可交易" in html
