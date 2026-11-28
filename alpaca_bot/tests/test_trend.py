"""Tendencia: sin miradas al futuro y costes aplicados (datos SINTÉTICOS)."""
import numpy as np
import pandas as pd

from desk.data import clean
from desk.trend import CASH, UNIVERSE, TrendParams, run_trend, target_weights


def _prices(n=900, seed=0):
    rng = np.random.default_rng(seed)
    d = pd.bdate_range("2018-01-01", periods=n)
    syms = UNIVERSE + [CASH]
    c = pd.DataFrame({s: 50 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n))) for s in syms}, index=d)
    c[CASH] = 50.0  # liquidez plana: así todo el P&L viene de las operaciones
    o = c * 1.001
    o[CASH] = 50.0
    return clean(o, c, "SINTÉTICO")


def test_weights_only_use_past():
    p = _prices()
    tp = TrendParams(lookback_m=6)
    for k in (300, 600):
        assert target_weights(p.close, k, tp, UNIVERSE) == target_weights(p.close.iloc[: k + 1], k, tp, UNIVERSE)


def test_past_curve_unchanged_by_future_and_costs_hurt():
    p = _prices()
    tp = TrendParams(lookback_m=6)
    full = run_trend(p, tp, 10)
    cut = run_trend(p, tp, 10, end=p.dates[700])
    assert np.allclose(full.equity.iloc[:701], cut.equity)
    assert run_trend(p, tp, 0).equity.iloc[-1] > full.equity.iloc[-1]
    assert abs(full.equity.iloc[-1] - 100_000 - full.trades.pnl.sum()) / 100_000 < 0.02
