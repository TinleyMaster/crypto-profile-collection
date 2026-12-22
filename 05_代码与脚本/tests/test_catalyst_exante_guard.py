"""事前异动前兆通道（pre2）时序与口径守卫测试（纯静态，不依赖 DB）。

守护上线前检查清单：
  - resonance_score 等事后字段绝不参与事前筛选
  - 所有日线特征严格早于 catalyst_signal.created_at
  - 导出 CSV 带齐 vol20 / vratio / prelaunch_ret_24h / mcap / exante_vol_signal
  - 页面固定文案完整、不误导为可预测涨跌、不设为默认排序
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

try:
    import fcntl  # noqa: F401
except ImportError:  # Windows 本地开发桩；Linux 容器使用真实 fcntl
    _fcntl = types.ModuleType("fcntl")
    _fcntl.LOCK_EX = 2
    _fcntl.LOCK_UN = 8
    _fcntl.LOCK_NB = 4
    _fcntl.flock = lambda *a, **k: None
    sys.modules["fcntl"] = _fcntl

ROOT = Path(__file__).resolve().parent.parent / "workbench"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalyst import routes  # noqa: E402


def test_exante_join_excludes_resonance():
    blob = (routes.EXANTE_JOIN_SQL + " exante_vol20 >= 8 AND exante_vratio >= 3").lower()
    assert "resonance" not in blob
    assert "catalyst_resonance" not in blob


def test_exante_join_strictly_before_signal_created_at():
    sql = routes.EXANTE_JOIN_SQL
    assert "md.market_date < s.created_at::date" in sql
    assert "LIMIT 20" in sql
    assert "anchor.market_date" in sql


def test_build_signal_query_pre2_filter():
    spec = routes._build_signal_query({"pre2": "1", "tier": "A,B"})
    assert spec["pre2_only"] is True
    assert "exante_vol20 >= %s" in spec["where_sql"]
    assert "exante_vratio >= %s" in spec["where_sql"]
    assert routes.EXANTE_VOL20_MIN in spec["params"]
    assert routes.EXANTE_VRATIO_MIN in spec["params"]
    # 原有筛选照常生效，不破坏 G1/G2 链路
    assert "s.tier IN (%s,%s)" in spec["where_sql"]
    plain = routes._build_signal_query({})
    assert plain["pre2_only"] is False
    assert "exante_vol20 >= %s" not in plain["where_sql"]


def test_csv_export_columns():
    csv_fn = getattr(routes, "_signals_to_csv")
    src = __import__("inspect").getsource(csv_fn)
    for col in ("事前20日波动率vol20", "事前量比vratio", "发布前24h涨跌%",
                "事前市值USD", "事前异动前兆exante_vol_signal"):
        assert col in src


def test_template_copy_and_default_off():
    html = (ROOT / "templates" / "catalyst.html").read_text(encoding="utf-8")
    assert 'id="f-pre2"' in html
    assert 'onchange="onPre2Change()"' in html
    assert "仅识别事前高波动前兆，不预测涨跌方向" in html
    assert "独立于 G1/G2 事件评分；当前命中" in html
    # pre2 复选框默认不勾选（不设为默认排序/默认视图）
    assert 'id="f-pre2" onchange' in html and 'id="f-pre2" checked' not in html
    assert "loadExanteMonitor" in html
    assert "/api/catalyst/exante/monitor" in html
