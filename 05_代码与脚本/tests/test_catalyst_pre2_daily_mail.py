# -*- coding: utf-8 -*-
"""Catalyst Pre2 每日监控邮件守卫测试（纯函数，无需 DB / SMTP）。"""
from __future__ import annotations

import html as _html
import importlib.util
import json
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
                "sparse_warning": "统计不稳定，不可交易（样本不足 100）" if n < 100 else None}
    return {
        ("IS", 0): mk("IS", 0, 6.7),
        ("IS", 1): mk("IS", 1, 19.0),
        ("IS", 2): mk("IS", 2, 50.3),
        ("IS", M.ALL_KEY): mk("IS", M.ALL_KEY, 18.0),
        ("OOS", 0): mk("OOS", 0, oos_base),
        ("OOS", 1): mk("OOS", 1, 33.1),
        ("OOS", 2): mk("OOS", 2, oos_hi),
        ("OOS", M.ALL_KEY): mk("OOS", M.ALL_KEY, 20.0),
        ("30D", 0): mk("30D", 0, d30_base),
        ("30D", 1): mk("30D", 1, 37.2),
        ("30D", 2): mk("30D", 2, d30_hi),
        ("30D", M.ALL_KEY): mk("30D", M.ALL_KEY, 26.0),
    }


def _snap(hits=0, leak_alerts=0, rows=None):
    return {"hits": hits, "open_total": 2603, "leak_alerts": leak_alerts,
            "no_market_daily": 0, "rows": rows or []}


def _base7(hits=0):
    return {"values": [0] * 7,
            "pairs": [{"date": "2026-12-%02d" % d, "hits": 0} for d in range(16, 23)],
            "avg7": 0.0, "delta": float(hits),
            "ratio": None, "estimated_days": 0}


def _row(i, leak=False):
    return {
        "symbol": "TK%d" % i, "name": "Token%d" % i,
        "catalyst_title": "事件标题 %d" % i,
        "prelaunch_ret_24h": 1.0, "exante_mcap": 1e8,
        "vol20": 12.0, "vratio": 4.0,
        "feature_date": "2026-12-21", "created_at": "2026-12-22T00:00:00+00:00",
        "exante_leak_alert": leak,
    }


def test_subject_disclaimer_and_date_timezone():
    assert M.SUBJECT == "【Catalyst Pre2 事前波动前兆 | 每日监控报告】"
    assert M.FIXED_DISCLAIMER == "pre2 仅识别波动前兆，无法预判涨跌"
    assert "不升级 A/B 可动作池" in M.FULL_DISCLAIMER
    assert "不构成投资建议" in M.FULL_DISCLAIMER
    assert "尾部样本存在稀疏风险" in M.FULL_DISCLAIMER
    assert "resonance" not in M.EXANTE_JOIN_SQL.lower()
    assert "market_date < s.created_at::date" in M.EXANTE_JOIN_SQL
    html = M.render_html(date(2026, 12, 22), _snap(), _base7(), _layers(), M._assess(_layers(), _snap()))
    assert "2026-12-22 (UTC)" in html
    assert "2026-12-23 (北京时间 UTC+8)" in html
    assert "特征严格早于信号生成时间" in html
    assert "不混入事后特征" in html
    assert "<strong>不预测涨跌方向</strong>" in html
    assert _html.escape(M.RISK_RULES_NOTE) in html


def test_zero_hits_still_renders_mail():
    snap = _snap(hits=0)
    layers = _layers()
    assess = M._assess(layers, snap)
    html = M.render_html(date(2026, 12, 22), snap, _base7(0), layers, assess)
    assert "当日命中 0" in html
    assert "今日 pre2 命中总条数：0 条" in html
    assert M.FIXED_DISCLAIMER in html
    assert "不提供交易建议" in html
    assert "【⚠️ 风险预警】" in html  # lift 下滑触发规则 ③


def test_risk_alert_only_on_three_rules():
    # 无泄露、pre2=2 绝对 big13 无下跌、lift 无下滑 → 不展示预警
    layers = _layers(oos_base=7.7, d30_base=7.7, oos_hi=75.3, d30_hi=75.3)
    snap = _snap()
    assess = M._assess(layers, snap)
    assert assess["is_risk_alert"] is False
    html = M.render_html(date(2026, 12, 22), snap, _base7(), layers, assess)
    assert "【⚠️ 风险预警】" not in html
    assert "blocked_fields：" not in html  # 无泄露不列 blocked_fields

    # 规则 ②：pre2=2 绝对 big13 环比下跌 > 15%，lift 不变
    layers2 = _layers(oos_base=7.7, d30_base=7.7, oos_hi=75.3, d30_hi=60.0)
    a2 = M._assess(layers2, snap)
    assert a2["is_risk_alert"] is True
    assert len(a2["risk_flags"]) == 1 and a2["risk_flags"][0].startswith("②")


def test_leak_alert_shows_blocked_fields():
    snap = _snap(hits=1, leak_alerts=2, rows=[{
        "symbol": "AAA", "name": "AAA", "catalyst_title": "升级事件",
        "prelaunch_ret_24h": 1.0, "exante_mcap": 1e8, "vol20": 12.0, "vratio": 4.0,
        "feature_date": "2026-12-22", "created_at": "2026-12-22T00:00:00+00:00",
        "exante_leak_alert": True,
    }])
    layers = _layers(oos_base=8.0, d30_base=8.0, oos_hi=75.0, d30_hi=73.0)
    assess = M._assess(layers, snap)
    html = M.render_html(date(2026, 12, 22), snap, _base7(1), layers, assess)
    assert assess["is_risk_alert"] is True
    assert "【⚠️ 风险预警】" in html
    assert "exante_leak_alert&gt;0" in html
    assert "blocked_fields：" in html
    for f in M.BLOCKED_FIELDS:
        assert f in html
    assert "时序防泄漏告警条数：2 条" in html
    assert "vol20" in html and "vratio" in html and "事前市值 USD" in html
    assert "催化剂事件标题" in html and "升级事件" in html


def test_lift_drop_due_to_baseline_vs_factor_decay():
    snap = _snap()
    a1 = M._assess(_layers(oos_base=7.7, d30_base=12.4, oos_hi=75.3, d30_hi=73.7), snap)
    assert a1["driver"] == "baseline"
    assert "市场基线变化" in a1["notes"][0]
    assert "因子绝对效果变化" in a1["notes"][1]
    assert "市场基线变化而非因子绝对效果衰减" in a1["risk_flags"][0]
    assert "lift 下降归因" in a1["notes"][2]

    a2 = M._assess(_layers(oos_base=8.0, d30_base=8.5, oos_hi=75.0, d30_hi=35.0), snap)
    assert a2["driver"] == "factor_decay"
    assert "因子本身绝对概率衰减" in " ".join(a2["risk_flags"])
    assert "因子绝对效果变化" in a2["notes"][1]


def test_sparse_warning():
    layers = _layers(n=50)  # 低于 EXANTE_SPARSE_WARN_N=100
    assess = M._assess(layers, _snap())
    assert assess["sparse"] is True
    assert "统计不稳定，不可交易" in assess["notes"][0]
    html = M.render_html(date(2026, 12, 22), _snap(), _base7(), layers, assess)
    assert "【⚠️统计不稳定，不可交易】" in html


def test_overview_pairs_and_simple_text_layout():
    base7 = {"values": [1, 2, 3, 4, 5, 6, 20],
             "pairs": [{"date": "2026-12-%02d" % d, "hits": v}
                       for d, v in zip(range(16, 23), [1, 2, 3, 4, 5, 6, 20])],
             "avg7": round(sum([1, 2, 3, 4, 5, 6, 20]) / 7, 2),
             "delta": 0.0, "ratio": 1.0, "estimated_days": 0}
    layers = _layers()
    html = M.render_html(date(2026, 12, 22), _snap(hits=20), base7, layers,
                         M._assess(layers, _snap(hits=20)))
    assert "<table" not in html and "<tr" not in html  # 禁止嵌套表格
    assert "今日 pre2 命中总条数：20 条" in html
    assert "近 7 天【日期-命中数量】成对序列" in html
    assert "2026-12-16 - 1 条" in html and "2026-12-22 - 20 条" in html
    assert "方向命中率仅做随机性对照，不代表预测能力" in html
    assert "全池基线 | big13=" in html
    assert "pre2=0 |" in html and "pre2=1 |" in html and "pre2=2 |" in html


def test_daily_fact_table_row_builder():
    ddl = CODE_ROOT / "scripts" / "sql" / "biz" / "catalyst_pre2_daily.sql"
    assert ddl.exists()
    assert "CREATE TABLE IF NOT EXISTS biz.catalyst_pre2_daily" in ddl.read_text(encoding="utf-8")
    assert "ON CONFLICT (report_date)" in M._UPSERT_SQL
    assert "SNAPSHOT_FILE" not in dir(M)

    snap = _snap(hits=20, rows=[_row(1)])
    layers = _layers()
    base7 = _base7(20)
    assess = M._assess(layers, snap)
    row = M._build_metric_row(date(2026, 12, 22), snap, base7, layers, assess)
    assert set(row) == set(M._UPSERT_COLS)
    assert row["report_date"] == "2026-12-22"
    assert row["hit_source"] == "live"
    assert row["pre2_hits"] == 20
    assert row["leak_alerts"] == 0
    assert row["risk_alert"] is True
    assert row["oos_lift"] == M._lift(layers, "OOS")
    parsed_layers = json.loads(row["layers"])
    assert parsed_layers["OOS"]["2"]["big13"] == 75.3
    assert parsed_layers["OOS"]["0"]["lift"] == 1.0
    assert parsed_layers["OOS"]["ALL"]["big13"] == 20.0
    assert json.loads(row["pool_baselines"])["30D"]["big13"] == 26.0
    assert json.loads(row["hits_snapshot"])[0]["catalyst_title"] == "事件标题 1"


def test_hit_list_truncated_to_ten():
    rows = [_row(i) for i in range(1, 16)]
    snap = _snap(hits=15, rows=rows)
    layers = _layers()
    html = M.render_html(date(2026, 12, 22), snap, _base7(15), layers, M._assess(layers, snap))
    assert "15. 标的名称" not in html
    assert "1. 标的名称：TK1" in html
    assert "10. 标的名称：TK10" in html
    assert "剩余 5 条，请至决策台页面查看完整列表" in html
    assert "事件标题 10" in html
