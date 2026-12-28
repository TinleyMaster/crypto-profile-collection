"""回归：杠杆放大跟随 + 价格止损（2026-12-08）。

先写测试复红，再修到绿。覆盖：
  A 杠杆放大：名义放大、保证金不变、闸门按放大后资金、减仓同比例、失败 fail-closed
  B 价格止损：多/空触发、未达阈值不触发、无价跳过、幂等、reduceOnly、paper/live
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config, RiskGates  # noqa: E402
from decision import Decision, DecisionEngine  # noqa: E402
from state_machine import (  # noqa: E402
    FollowSignal, Confidence, SignalStatus,
)
from executor import (  # noqa: E402
    LiveExecutor, PaperExecutor, build_order_params,
)
from stoploss import (  # noqa: E402
    Position, StopLossGuard, pnl_pct,
)


# ───────────────────────── A 杠杆放大跟随 ─────────────────────────

def _sig(action="OPEN_LONG", side="LONG", direction=1, qty=100.0, price=100.0):
    return FollowSignal(
        symbol="BTCUSDT", position_side=side, action=action,
        qty=qty, direction=direction, price=price, order_time=0,
        confidence=Confidence.HIGH, status=SignalStatus.READY,
        reason="test", rule="test", dedup_key="k1",
    )


def _eng(capital=100.0, leverage=3.0, **kw):
    kw.setdefault("min_notional_floor", 0.0)
    cfg = Config(mode="paper", risk=RiskGates(max_leverage=3.0, **kw))
    return DecisionEngine(cfg, leader_aum=1_000_000.0,
                          allocated_capital=capital, follow_leverage=leverage)


class TestLeverageAmplify:
    def test_nominal_amplified_and_margin_unchanged(self):
        """100U×3x：名义从 3U→9U（越门槛），保证金占用仍 3U。"""
        eng = _eng(capital=100.0, leverage=3.0)
        # 交易员 qty=100 price=100 → notional=10000 → weight=1% → 基础映射 1U
        dec = eng.decide(_sig(), 0.0, 0.0)
        assert dec.approved
        # 名义 = 100U × 1% × 3 = 3U
        assert abs(dec.notional - 3.0) < 1e-9, dec.notional
        # qty = 3U / 100 = 0.03 张
        assert abs(dec.qty - 0.03) < 1e-9, dec.qty
        # 实际杠杆 = 3x 传给执行层
        assert dec.leverage == 3.0, dec.leverage
        # 保证金占用 = 名义 / 杠杆 = 1U（= 未放大的基础映射）
        assert abs(dec.notional / dec.leverage - 1.0) < 1e-9

    def test_min_notional_crossed_by_amplify(self):
        """核心：基础映射 3U 被 5U 门槛拒，放大 3x 后 9U 通过。"""
        # qty=300 @price=100 = 3万名义 / AUM 100万 = 3% → 100U×3%=3U（基础）
        sig = _sig(qty=300.0)
        eng_low = _eng(capital=100.0, leverage=1.0, min_notional_floor=5.0)
        dec_low = eng_low.decide(sig, 0.0, 0.0)
        assert not dec_low.approved and dec_low.reject_code == "MIN_NOTIONAL"

        eng_high = _eng(capital=100.0, leverage=3.0, min_notional_floor=5.0)
        dec_high = eng_high.decide(sig, 0.0, 0.0)
        assert dec_high.approved, dec_high.reason
        assert dec_high.notional == pytest.approx(9.0)

    def test_gates_use_amplified_capital(self):
        """闸门基数随杠杆放大：单笔上限 100×3×10%=30U，不被截尾。"""
        eng = _eng(capital=100.0, leverage=3.0,
                   max_single_notional_ratio=0.10)
        dec = eng.decide(_sig(qty=10000.0), 0.0, 0.0)  # 基础映射 100U
        assert dec.approved
        assert dec.notional == pytest.approx(30.0), dec.notional  # 截尾到 30U

    def test_reduce_uses_same_amplify(self):
        """减仓必须同比例放大，否则平不掉放大后的仓位。"""
        eng = _eng(capital=100.0, leverage=3.0)
        dec = eng.decide(_sig(action="REDUCE_LONG"), 0.0, 0.0)
        assert dec.approved
        assert dec.qty == pytest.approx(0.03), dec.qty

    def test_leverage_clamped_by_max(self):
        """放大倍数不得超过交易所安全上限。"""
        eng = _eng(capital=100.0, leverage=99.0)
        assert eng.follow_leverage == 3.0

    def test_default_config_is_10x_and_5pct(self, monkeypatch, tmp_path):
        """用户 2026-12-08 拍板：部署默认 10x 杠杆 + 5% 价格止损，三者必须自洽。"""
        for k in ("CT_FOLLOW_LEVERAGE", "CT_STOP_LOSS_PCT", "CT_MAX_LEVERAGE"):
            monkeypatch.delenv(k, raising=False)
        cfg = Config.load(base_dir=tmp_path)
        assert cfg.follow_leverage == 10.0
        assert cfg.stop_loss_pct == 0.05
        assert cfg.risk.max_leverage == 10.0  # 否则 10x 会被 clamp 回 3
        eng = DecisionEngine(cfg, leader_aum=1_000_000.0, allocated_capital=100.0)
        assert eng.follow_leverage == 10.0
        dec = eng.decide(_sig(), 0.0, 0.0)
        assert dec.leverage == 10.0
        # qty=100@100=1万/100万=1% → 100U×1%×10 = 10U 名义
        assert dec.notional == pytest.approx(10.0)

    def test_load_defaults_from_empty_env(self, monkeypatch, tmp_path):
        """服务端实际路径 Config.load() 从空环境读到的默认值须为 10x/5%/上限10。"""
        for k in ("CT_FOLLOW_LEVERAGE", "CT_STOP_LOSS_PCT", "CT_MAX_LEVERAGE"):
            monkeypatch.delenv(k, raising=False)
        cfg = Config.load(base_dir=tmp_path)  # tmp_path 下无 .env，纯默认值
        assert cfg.follow_leverage == 10.0
        assert cfg.stop_loss_pct == 0.05
        assert cfg.risk.max_leverage == 10.0

    def test_explicit_env_overrides_defaults(self, monkeypatch, tmp_path):
        """显式环境变量仍优先，用户可随时改回保守参数。"""
        monkeypatch.setenv("CT_FOLLOW_LEVERAGE", "2")
        monkeypatch.setenv("CT_STOP_LOSS_PCT", "0.01")
        monkeypatch.setenv("CT_MAX_LEVERAGE", "5")
        cfg = Config.load(base_dir=tmp_path)
        assert cfg.follow_leverage == 2.0
        assert cfg.stop_loss_pct == 0.01
        assert cfg.risk.max_leverage == 5.0

    def test_live_set_leverage_failure_is_fail_closed(self):
        """放大名义但杠杆没设上 = 保证金变 3 倍 → 必须拒单，不能盲下。"""
        class FakeStore:
            def insert_exec_order(self, *args, **kw):
                pass

        class FakeClient:
            def __init__(self):
                self.calls = []
            def set_leverage(self, symbol, lev):
                self.calls.append((symbol, lev))
                raise RuntimeError("set_leverage network down")
            def get_exchange_info(self, symbol):
                return {"step_size": 0.01, "min_notional": 1.0}
            def place_order(self, **kw):
                raise AssertionError("杠杆设置失败后绝不能下单")
            def get_position_mode(self):
                return "dual"

        cfg = Config(mode="live", api_key="k", api_secret="s",
                     risk=RiskGates(min_notional_floor=1.0))
        fake = FakeClient()
        ex = LiveExecutor(cfg, FakeStore(), lambda m: None, client=fake)
        dec = Decision(True, _sig(), qty=3.0, leverage=3.0, notional=300.0)
        res = ex.execute(dec)
        assert not res.ok
        assert res.status == "rejected_leverage_setup_failed", res.status
        assert fake.calls == [("BTCUSDT", 3)]

    def test_set_leverage_no_need_to_change_is_success(self):
        """币安 -4028「已是该杠杆」当成功，不能每次都拒。"""
        class FakeClient:
            def set_leverage(self, symbol, lev):
                raise RuntimeError("-4028 No need to change leverage")
        cfg = Config(mode="live", api_key="k", api_secret="s")
        ex = LiveExecutor(cfg, object(), lambda m: None, client=FakeClient())
        assert ex._set_leverage("BTCUSDT", 3) is True

    def test_build_order_params_reduc_only(self):
        dec = Decision(True, _sig(action="CLOSE_LONG"), qty=1.0)
        p = build_order_params(dec, "cid")
        assert p["positionSide"] == "LONG"
        assert "reduceOnly" not in p, "双向持仓平仓不传 reduceOnly（币安 -1106）"


# ───────────────────────── B 价格止损 ─────────────────────────

class TestStopLoss:
    def test_pnl_pct_long_and_short(self):
        assert pnl_pct(100, 92, "LONG") == pytest.approx(-0.08)
        assert pnl_pct(100, 108, "SHORT") == pytest.approx(-0.08)
        assert pnl_pct(100, 108, "LONG") == pytest.approx(0.08)

    def test_long_loss_triggers(self):
        g = StopLossGuard(0.08)
        pos = [Position("BTCUSDT", "LONG", 1.0, 100.0)]
        evs = g.scan(pos, lambda s: 91.0)
        assert len(evs) == 1
        assert evs[0].side == "LONG" and evs[0].loss_pct <= -0.08
        assert evs[0].qty == 1.0

    def test_short_loss_triggers(self):
        g = StopLossGuard(0.08)
        pos = [Position("ETHUSDT", "SHORT", 2.0, 100.0)]
        evs = g.scan(pos, lambda s: 109.0)
        assert len(evs) == 1 and evs[0].side == "SHORT"

    def test_not_reached_no_trigger(self):
        g = StopLossGuard(0.08)
        evs = g.scan([Position("BTCUSDT", "LONG", 1.0, 100.0)],
                     lambda s: 93.0)
        assert evs == []

    def test_price_unavailable_is_skipped(self):
        """拿不到价格跳过，绝不误触发平仓。"""
        g = StopLossGuard(0.08)
        evs = g.scan([Position("BTCUSDT", "LONG", 1.0, 100.0)],
                     lambda s: None)
        assert evs == []

    def test_zero_entry_is_skipped(self):
        g = StopLossGuard(0.08)
        evs = g.scan([Position("BTCUSDT", "LONG", 1.0, 0.0)],
                     lambda s: 50.0)
        assert evs == []

    def test_idempotent_same_position_not_fired_twice(self):
        """同一持仓止损只触发一次，防重复平仓。"""
        g = StopLossGuard(0.08)
        pos = [Position("BTCUSDT", "LONG", 1.0, 100.0)]
        first = g.scan(pos, lambda s: 90.0)
        second = g.scan(pos, lambda s: 89.0)
        assert len(first) == 1
        assert second == [], "同一持仓不得重复触发止损"

    def test_multiple_positions_independent(self):
        g = StopLossGuard(0.08)
        pos = [
            Position("BTCUSDT", "LONG", 1.0, 100.0),
            Position("ETHUSDT", "SHORT", 2.0, 100.0),
        ]
        evs = g.scan(pos, lambda s: 90.0 if s.startswith("BTC") else 109.0)
        assert len(evs) == 2


# ───────────────────────── C daemon 集成 ─────────────────────────

class TestDaemonStopLossIntegration:
    def _daemon(self, stop_pct=0.08):
        import tempfile
        from daemon import CopyTradeDaemon
        td = Path(tempfile.mkdtemp())
        cfg = Config(mode="paper", replay_mode=True, replay_dir="fixtures",
                     stop_loss_pct=stop_pct)
        return CopyTradeDaemon(cfg, base_dir=td)

    def _seed_position(self, d, symbol="BTCUSDT", side="LONG", qty=1.0, price=100.0):
        with d.store._db() as c:
            c.execute(
                "INSERT INTO follow_signal(id,dedup_key,symbol,action,status,created_at) "
                "VALUES(1,?,?,'OPEN_' || ?,'approved',datetime('now'))",
                (f"k_{symbol}_{side}", symbol, side),
            )
            c.execute(
                "INSERT INTO exec_order(client_order_id,account,signal_id,status,filled_qty,avg_price,created_at) "
                "VALUES(?,'default',1,'paper_filled',?,?,datetime('now'))",
                (f"c_{symbol}_{side}", qty, price),
            )

    def test_positions_with_cost_reads_avg_price(self):
        d = self._daemon()
        self._seed_position(d, qty=2.0, price=100.0)
        pos = d._positions_with_cost("default")
        assert len(pos) == 1
        assert pos[0].symbol == "BTCUSDT" and pos[0].side == "LONG"
        assert pos[0].qty == 2.0 and pos[0].entry_price == 100.0

    def test_stop_loss_fires_and_places_reduce_only(self):
        """浮亏达阈值 → 自动发平仓单（paper_filled），落库可查。"""
        d = self._daemon(stop_pct=0.08)
        self._seed_position(d, qty=1.0, price=100.0)

        class FakeResult:
            ok = True
            rows = [{"symbol": "BTCUSDT", "price": 90.0, "orderTime": 1}]

        n = d._check_stop_loss({"order": FakeResult()})
        assert n == 1, "应触发 1 笔止损平仓"
        # 止损信号 action=CLOSE_LONG，走 reduceOnly
        with d.store._db() as c:
            close = c.execute(
                "SELECT action, reason FROM follow_signal WHERE action='CLOSE_LONG'"
            ).fetchall()
        assert close and "止损" in close[0]["reason"]

    def test_stop_loss_idempotent_across_rounds(self):
        """同一持仓两轮只平一次。"""
        d = self._daemon(stop_pct=0.08)
        self._seed_position(d, qty=1.0, price=100.0)

        class FakeResult:
            ok = True
            rows = [{"symbol": "BTCUSDT", "price": 90.0, "orderTime": 1}]

        first = d._check_stop_loss({"order": FakeResult()})
        second = d._check_stop_loss({"order": FakeResult()})
        assert first == 1 and second == 0

    def test_stop_loss_disabled_when_zero(self):
        d = self._daemon(stop_pct=0.0)
        self._seed_position(d, qty=1.0, price=100.0)
        assert d._check_stop_loss({}) == 0
