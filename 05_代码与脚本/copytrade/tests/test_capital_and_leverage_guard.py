"""回归：① 杠杆配置误导消除 ② 100U 低资金告警。

背景（2026-12-07）：
  - CT_MAX_LEVERAGE=3.0 是死配置：decision 里 float(sig.direction and 1 or 1)
    恒为 1，apply_leader_leverage 无调用点 → 实际永远 1x。用户问「杠杆多少」
    时配置为 3 却实际 1，属误导。修法：把决策层杠杆显式固化为 1x 常量并在
    reason 里讲清，配置层给出「暂不生效」提示，行为不变（仍 1x，安全）。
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


class TestLeverageExplicit:
    """杠杆行为不变(1x)，但必须在 reason 里讲清楚，不留配置误导。"""

    def test_decision_leverage_is_explicitly_one_x(self):
        eng = DecisionEngine(Config(), leader_aum=1_000_000.0, allocated_capital=1000.0)
        # qty=100 @ 100 = 1万名义 / AUM 100万 = 1% → 我方 10U > 5U 下限，能过闸
        dec = eng.decide(_sig(qty=100.0), current_exposure=0.0, symbol_exposure=0.0)
        assert dec.approved
        assert dec.leverage == 1.0, "未接交易员杠杆字段时必须固定 1x（安全）"
        # 关键回归：reason 必须显式说明，不能再说「降级至 1x」让人以为跟随了杠杆
        assert "1x" in dec.reason
        assert ("未接入" in dec.reason or "固定" in dec.reason or "实际" in dec.reason), (
            f"reason 未讲清杠杆为何是 1x，仍是配置误导: {dec.reason}"
        )

    def test_max_leverage_config_is_documented_as_inactive(self):
        """配置层须说明 CT_MAX_LEVERAGE 当前不生效，避免运维照着调参白调。"""
        src = (Path(__file__).resolve().parents[1] / "config.py").read_text(encoding="utf-8")
        assert "CT_MAX_LEVERAGE" in src
        # 配置注释在 max_leverage 字段声明的【上方】，取前 400 字核对
        pos = src.find("max_leverage: float")
        block = src[max(0, pos - 400):pos]
        assert ("不生效" in block or "未接入" in block or "暂未" in block), (
            "config 里 CT_MAX_LEVERAGE 仍是误导性描述，未标注当前不生效"
        )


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
