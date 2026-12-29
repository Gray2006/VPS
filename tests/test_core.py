# -*- coding: utf-8 -*-
"""离线测试：不联网、不需要密钥、不写用户目录。

    pytest -q
"""
from __future__ import annotations

import math
import os
import random
import sys
import tempfile
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))

# 必须在 import quantlab 之前 —— config.py 在模块加载时就定数据目录
os.environ.setdefault("GRAY_HOME", tempfile.mkdtemp(prefix="quant_test_"))

from quantlab.crypto import metrics  # noqa: E402
from quantlab.crypto.sim import CryptoSim  # noqa: E402
from quantlab.crypto.strategy import (  # noqa: E402
    CryptoStrategy,
    atr_pct,
    factor_values,
)


# ---------------------------------------------------------------- 工具
def make_bars(n: int = 200, drift: float = 0.0, vol: float = 0.01,
              seed: int = 42, start: float = 100.0) -> list[dict]:
    rng = random.Random(seed)
    px = start
    out = []
    for i in range(n):
        px *= math.exp(drift + rng.gauss(0.0, vol))
        px = max(px, 1.0)
        out.append({"t": 1_700_000_000_000 + i * 3_600_000,
                    "o": px, "h": px * 1.005, "l": px * 0.995,
                    "c": px, "v": 1_000_000.0})
    return out


# ---------------------------------------------------------------- ATR
class TestATR:
    def test_positive_on_volatile_series(self):
        bars = make_bars(100, vol=0.02)
        assert atr_pct(bars) > 0

    def test_lower_vol_gives_lower_atr(self):
        calm = atr_pct(make_bars(100, vol=0.002, seed=1))
        wild = atr_pct(make_bars(100, vol=0.05, seed=1))
        assert calm < wild

    def test_short_series_returns_zero(self):
        assert atr_pct(make_bars(5)) == 0.0


# ---------------------------------------------------------------- 因子
class TestFactors:
    def test_returns_expected_keys(self):
        fv = factor_values(make_bars(120))
        assert fv
        for k in ("mom20", "mom60", "rev5"):
            assert k in fv

    def test_deterministic(self):
        a = factor_values(make_bars(120, seed=7))
        b = factor_values(make_bars(120, seed=7))
        assert a == b

    def test_too_short_returns_empty(self):
        assert factor_values(make_bars(3)) == {}


# ---------------------------------------------------------------- 策略
class TestStrategy:
    def test_analyze_sorts_by_score(self):
        strat = CryptoStrategy(threshold=0.15)
        bars = {"A": make_bars(150, drift=0.002, seed=1),
                "B": make_bars(150, drift=-0.002, seed=2),
                "C": make_bars(150, drift=0.0, seed=3)}
        out = strat.analyze(bars)
        assert len(out) == 3
        scores = [s["score"] for s in out]
        assert scores == sorted(scores, reverse=True)

    def test_score_within_range(self):
        strat = CryptoStrategy()
        out = strat.analyze({"A": make_bars(150, seed=1),
                             "B": make_bars(150, drift=-0.002, seed=2)})
        for s in out:
            assert -1.0 <= s["score"] <= 1.0
            assert s["strength"] == pytest.approx(abs(s["score"]), abs=1e-6)

    def test_verdict_thresholds(self):
        strat = CryptoStrategy(threshold=0.15)
        assert strat.verdict(0.5) == "偏多"
        assert strat.verdict(-0.5) == "偏空"
        assert strat.verdict(0.0) in ("中性",)

    def test_empty_input(self):
        assert CryptoStrategy().analyze({}) == []


# ---------------------------------------------------------------- 撮合
@pytest.fixture()
def sim():
    d = tempfile.mkdtemp(prefix="sim_")
    os.environ["GRAY_HOME"] = d
    s = CryptoSim(account="t_" + Path(d).name, initial_cash=10_000.0,
                  fee_rate=0.001, slippage_bps=0.0, leverage=1.0)
    s.set_mark({"BTC": 100.0})
    return s


class TestSim:
    def test_buy_reduces_equity_by_fee(self, sim):
        before = sim.equity()
        sim.place_order("BTC", "buy", 10.0, price=100.0, otype="market")
        after = sim.equity()
        # 名义 1000，费率 0.1% → 手续费约 1.0
        assert before - after == pytest.approx(1.0, abs=0.05)

    def test_price_drop_loses_equity(self, sim):
        sim.place_order("BTC", "buy", 10.0, price=100.0, otype="market")
        eq0 = sim.equity()
        sim.set_mark({"BTC": 90.0})          # 跌 10%，持仓 10 单位 → 亏 100
        assert sim.equity() - eq0 == pytest.approx(-100.0, abs=1.0)

    def test_price_rise_gains_equity(self, sim):
        sim.place_order("BTC", "buy", 10.0, price=100.0, otype="market")
        eq0 = sim.equity()
        sim.set_mark({"BTC": 110.0})
        assert sim.equity() - eq0 == pytest.approx(100.0, abs=1.0)

    def test_zero_qty_rejected(self, sim):
        r = sim.place_order("BTC", "buy", 0.0, price=100.0, otype="market")
        assert r.get("status") == "rejected"

    def test_positions_reflect_holdings(self, sim):
        sim.place_order("BTC", "buy", 5.0, price=100.0, otype="market")
        pos = sim.positions()
        assert len(pos) == 1
        assert pos[0]["symbol"] == "BTC"
        assert pos[0]["qty"] == pytest.approx(5.0, abs=1e-9)

    def test_leverage_uses_less_margin(self):
        d = tempfile.mkdtemp(prefix="lev_")
        os.environ["GRAY_HOME"] = d
        plain = CryptoSim(account="p_" + Path(d).name, initial_cash=10_000.0,
                          leverage=1.0, slippage_bps=0.0)
        lev = CryptoSim(account="l_" + Path(d).name, initial_cash=10_000.0,
                        leverage=5.0, slippage_bps=0.0)
        plain.set_mark({"BTC": 100.0})
        lev.set_mark({"BTC": 100.0})
        plain.place_order("BTC", "buy", 10.0, price=100.0, otype="market")
        lev.place_order("BTC", "buy", 10.0, price=100.0, otype="market")
        # 5x 只占 1/5 保证金 → 剩余现金更多
        assert lev.cash > plain.cash


# ---------------------------------------------------------------- 指标
class TestMetrics:
    def test_max_drawdown_on_monotonic_decline(self):
        eq = [{"ts": 1700000000 + i * 86400, "equity": 1000.0 - i * 50}
              for i in range(5)]
        dd = metrics.max_drawdown(eq)
        assert dd["max_dd"] < 0

    def test_flat_curve_has_no_drawdown(self):
        eq = [{"ts": 1700000000 + i * 86400, "equity": 1000.0}
              for i in range(5)]
        assert metrics.max_drawdown(eq)["max_dd"] == pytest.approx(0.0, abs=1e-9)

    def test_summarize_total_return(self):
        eq = [{"ts": 1700000000 + i * 86400, "equity": 1000.0 + i * 10}
              for i in range(6)]
        s = metrics.summarize(eq)
        assert s["n_days"] == 6
        assert s["total_return"] == pytest.approx(0.05, abs=1e-9)

    def test_summarize_empty(self):
        assert metrics.summarize([])["n_days"] == 0

    def test_fmt_summary_does_not_raise(self):
        eq = [{"ts": 1700000000 + i * 86400, "equity": 1000.0 + i * 5}
              for i in range(4)]
        assert isinstance(metrics.fmt_summary(metrics.summarize(eq)), str)


# ---------------------------------------------------------------- 关键回归
class TestEquityCurveRegression:
    """回归：成交快照用 time.time()，回放用行情时间，两条轴混在一张表会算错收益。

    见 docs/pitfalls.md「权益曲线：两条时间轴不能混在一张表里」。
    """

    def test_mixed_timestamps_break_daily_returns(self):
        import time as _t

        # 行情时间在 2023，成交快照在「现在」
        historical = [{"ts": 1_700_000_000 + i * 86400, "equity": 1000.0 - i * 20}
                      for i in range(5)]
        now_ts = _t.time()
        polluted = historical + [{"ts": now_ts, "equity": 2000.0}]

        clean_ret = metrics.summarize(historical)["total_return"]
        dirty_ret = metrics.summarize(polluted)["total_return"]

        # 干净曲线是下跌；混入「现在」的高点后收益符号会翻
        assert clean_ret < 0
        assert dirty_ret > 0, "这个回归用例失效了 —— 污染样本没有再造成误判"

    def test_add_equity_buckets_by_ten_minutes(self):
        d = tempfile.mkdtemp(prefix="bkt_")
        os.environ["GRAY_HOME"] = d
        s = CryptoSim(account="b_" + Path(d).name, initial_cash=1000.0)
        base = 1_700_000_000.0
        # 同一 10 分钟桶内写 3 次 → 只留 1 行
        for k in range(3):
            s.st.add_equity(s.account, base + k * 60, 1000.0 + k, 1000.0)
        assert len(s.st.equity_curve(s.account)) == 1
        # 跨桶写入 → 新增
        for k in range(3):
            s.st.add_equity(s.account, base + k * 3600, 1000.0 + k, 1000.0)
        assert len(s.st.equity_curve(s.account)) == 3
