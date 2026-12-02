#!/usr/bin/env python3
"""KOL 实时信号邮件 · 原文全文展示回归护栏（kol/notifier.py）。

运行：pytest workbench/test_kol_notifier_full_text.py -q
      python -m pytest workbench/test_kol_notifier_full_text.py -q

覆盖：
  F1 超长原文（>300字）完整保留，末尾无省略号
  F2 标题改为「原文全文」，不再出现「原文摘要」
  F3 HTML 特殊字符转义，原文含 <script> 不破坏邮件结构
  F4 content_text 为 None / 空串不报错
  F5 换行与长串布局样式保留（pre-wrap + break-word）
  F6 短文本正常展示，无多余转义
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from kol.notifier import build_signal_alert_html  # noqa: E402


def _signal(**kw):
    base = {
        "direction": "long",
        "symbol": "BTC",
        "post_type": "analysis",
        "confidence": 0.8,
        "profile_nickname": "LovePeaceForever",
        "platform_code": "binance_square",
        "posted_at": "2026-12-02T05:28:15+00:00",
        "post_url": "https://example.com/post/1",
        "content_text": "短原文",
    }
    base.update(kw)
    return base


def _html(signal):
    return build_signal_alert_html(signal, {})


def test_f1_long_text_not_truncated():
    """超过 300 字的原文必须完整出现在 HTML 里，末尾不追加 ...。"""
    tail = "【这是第400个字之后的关键结论：交易上维持了当前判断】"
    long_text = ("灰度GBTC和ETHE将于12月2日上市。" * 30) + tail
    assert len(long_text) > 300
    out = _html(_signal(content_text=long_text))
    assert tail in out, "原文尾部 300 字之后的结论丢失"
    assert "..." not in out, "不应再有截断省略号"
    assert long_text in out, "原文未完整保留"


def test_f2_title_is_full_text():
    out = _html(_signal(content_text="测试原文"))
    assert "原文全文" in out
    assert "原文摘要" not in out


def test_f3_html_special_chars_escaped():
    raw = "做多 BTC <script>alert(1)</script> & 止损 100000"
    out = _html(_signal(content_text=raw))
    assert "<script>alert(1)</script>" not in out, "原文脚本标签未转义，会破坏邮件结构"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out
    assert "&amp; 止损" in out


def test_f4_none_and_empty_content():
    for val in (None, ""):
        out = _html(_signal(content_text=val))
        assert "原文全文" in out
        assert "None" not in out.split("原文全文")[1].split("</div>")[0]


def test_f5_preserve_wrap_styles():
    out = _html(_signal(content_text="第一行\n第二行\n第三段"))
    assert "white-space:pre-wrap" in out
    assert "word-break:break-word" in out
    assert "第一行\n第二行\n第三段" in out, "换行符应原样保留给 pre-wrap 渲染"


def test_f6_short_text_clean():
    out = _html(_signal(content_text="做多BTC，目标10万"))
    assert "做多BTC，目标10万" in out
    assert "&amp;" not in out
