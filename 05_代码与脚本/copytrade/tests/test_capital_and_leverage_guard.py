"""回归：① 杠杆配置误导消除 ② 100U 低资金告警。

背景（2026-12-07，2026-12-08 修订）：
  - 原 CT_MAX_LEVERAGE=3.0 曾是死配置（决策恒 1x），当时特意加「不生效」注释防误导。
  - 2026-12-08 已实现杠杆放大跟随：DecisionEngine 用 CT_MAX_LEVERAGE clamp
    CT_FOLLOW_LEVERAGE，两值均由用户拍板为 10x。旧「不生效」注释必须同步撤销，
    否则运维照着旧注释判断「调它没用」，反向误导。
  - 用户先用 100U 测试。实测 100U 下 115 笔被 MIN_NOTIONAL 拒（skipped_micro），
    152 个 approved 中 53 个因「无持仓可平」跳过——若系统沉默，用户会误以为
    「有信号没执行=又出 bug」。修法：daemon 在低资金时打一条明确告警，并把
    跳过/微单计数写进 run_round 返回值，让 paper 用户看得懂。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config, RiskGates  # noqa: E402
from daemon import CopyTradeDaemon  # noqa: E402
from decision import DecisionEngine  # noqa: E402
from state_machine import (  # noqa: E402
    Confidence, FollowSignal, SignalStatus,
)


def _sig(qty: float = 10.0, price: float = 100.0) -> FollowSignal:
    return FollowSignal(
        symbol="BTCUSDT", position_side="LONG", action="OPEN_LONG", qty=qty,
        direction=1, price=price, order_time=0, confidence=Confidence.HIGH,
        status=SignalStatus.READY, reason="test", rule="test", dedup_key="k1",
    )


class TestLeverageDefaults:
    """默认 10x 必须真实生效，且 reason 里显式带倍数，不留配置误导。"""

    def test_decision_leverage_is_explicitly_ten_x(self, monkeypatch, tmp_path):
        for k in ("CT_FOLLOW_LEVERAGE", "CT_STOP_LOSS_PCT", "CT_MAX_LEVERAGE"):
            monkeypatch.delenv(k, raising=False)
        cfg = Config.load(base_dir=tmp_path)  # 部署路径：默认 10x
        eng = DecisionEngine(cfg, leader_aum=1_000_000.0, allocated_capital=1000.0)
        # qty=100 @ 100 = 1万名义 / AUM 100万 = 1% → 基础映射 10U，10x → 名义 100U
        dec = eng.decide(_sig(qty=100.0), current_exposure=0.0, symbol_exposure=0.0)
        assert dec.approved
        assert dec.leverage == 10.0, "用户拍板 10x，默认配置必须真实生效"
        assert abs(dec.notional - 100.0) < 1e-9, dec.notional
        assert "10.0x" in dec.reason, f"reason 未显式说明杠杆倍数: {dec.reason}"

    def test_max_leverage_config_is_documented_as_active_cap(self):
        """配置层须说明 CT_MAX_LEVERAGE 现为硬上限且默认 10，撤销旧「不生效」注释。"""
        src = (Path(__file__).resolve().parents[1] / "config.py").read_text(encoding="utf-8")
        assert "CT_MAX_LEVERAGE" in src
        # 配置注释在 max_leverage 字段声明的【上方】，取前 400 字核对
        pos = src.find("max_leverage: float")
        block = src[max(0, pos - 400):pos]
        assert ("硬上限" in block or "clamp" in block), (
            "config 里 CT_MAX_LEVERAGE 未说明其为杠杆硬上限"
        )
        assert not ("不生效" in block or "未接入" in block or "暂未" in block), (
            "config 里仍留旧「不生效」注释，会误导运维认为调参无效"
        )
        assert 'CT_MAX_LEVERAGE", 10.0' in src, "部署默认杠杆上限未调整为 10"
        assert 'CT_FOLLOW_LEVERAGE", 10.0' in src, "部署默认跟随杠杆未调整为 10"
        assert 'CT_STOP_LOSS_PCT", 0.05' in src, "部署默认止损未调整为 5%"


class TestLowCapitalWarning:
    """100U 测试档必须把「微单被拒/无仓可平」显式暴露，别让用户误判为 bug。"""

    def _daemon(self, capital: float, logs: list[str]):
        base = Path(tempfile.mkdtemp())
        cfg = Config(mode="paper", replay_mode=False, allocated_capital=capital)
        return CopyTradeDaemon(cfg, log=logs.append, base_dir=base)

    def test_low_capital_emits_warning(self):
        logs: list[str] = []
        self._daemon(100.0, logs)
        joined = " ".join(logs)
        assert "100" in joined or "低资金" in joined or "资金偏小" in joined, (
            f"100U 未触发低资金告警: {joined}"
        )

    def test_recommended_capital_no_warning(self):
        logs: list[str] = []
        self._daemon(1000.0, logs)
        joined = " ".join(logs)
        assert "低资金" not in joined and "资金偏小" not in joined, (
            f"1000U(推荐档)不应触发低资金告警: {joined}"
        )

    def test_low_capital_warning_is_persisted_to_meta(self):
        logs: list[str] = []
        d = self._daemon(100.0, logs)
        flag = d.store.get_meta("low_capital_warning")
        assert flag is not None and flag != "", "低资金告警未落 meta，服务端查不到"

    def test_run_round_has_skip_diagnostic_schema(self):
        """run_round 返回值须带 skipped_micro/no_position 计数，供 paper 用户自查。"""
        src = (Path(__file__).resolve().parents[1] / "daemon.py").read_text(encoding="utf-8")
        assert "skipped_micro" in src and "no_position" in src, (
            "run_round 未暴露跳过/微单诊断计数"
        )
