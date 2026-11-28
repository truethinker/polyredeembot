"""Tests del funding carry con datos SINTÉTICOS (solo comprueban la mecánica)."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd

from desk.config import RiskLimits
from desk.crypto.carry import CarryCosts, CarryParams, run_carry, signals
from desk.crypto.kraken_data import Panel


def _frame(fund: float, n: int = 24 * 40, drift: float = 0.0, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    px = 100 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))
    return pd.DataFrame({"fund": fund, "perp_open": px, "perp_close": px, "perp_vol": 1e6,
                         "spot_open": px, "spot_close": px}, index=idx)


FREE = CarryCosts(spot_fee=0.0, perp_fee=0.0, slippage=0.0)
P = replace(CarryParams(), lookback_h=24, entry_ann=0.10, exit_ann=0.0, max_hold_days=10, min_daily_usd_vol=0)


def test_signal_uses_only_past():
    df = _frame(0.0)
    df["fund"] = np.random.default_rng(3).normal(1e-5, 1e-5, len(df))
    full = signals(df, P)
    for k in (100, 400, 800):
        assert np.allclose(full.iloc[k], signals(df.iloc[:k + 1], P).iloc[-1], equal_nan=True)


def test_short_perp_collects_positive_funding_and_is_price_neutral():
    hourly = 0.30 / (24 * 365)  # 30 % anual
    df = _frame(hourly, drift=0.002)
    res = run_carry(Panel({"PF_X": df}, "SINTÉTICO"), P, FREE, RiskLimits())
    t = res.trades
    assert len(t) >= 1
    assert (t.funding > 0).all()
    # el precio sube mucho, pero el P&L de precio es solo la diferencia perp/spot, que aquí es 0
    assert np.allclose(t.gross_pnl, 0, atol=1e-6)
    for _, r in t.iterrows():
        qty = r.notional / df.loc[r.entry_time, "perp_open"]
        inside = df.loc[(df.index > r.entry_time) & (df.index < r.exit_time)]  # solo horas dentro
        if r.exit_reason.startswith("abierta"):
            inside = df.loc[df.index > r.entry_time]
        assert np.isclose(r.funding, (qty * inside.perp_open * inside.fund).sum(), rtol=1e-9)


def test_negative_funding_never_enters():
    res = run_carry(Panel({"PF_X": _frame(-0.20 / 8760)}, "SINTÉTICO"), P, FREE, RiskLimits())
    assert res.trades.empty


def test_costs_are_charged():
    hourly = 0.30 / (24 * 365)
    panel = Panel({"PF_X": _frame(hourly)}, "SINTÉTICO")
    free = run_carry(panel, P, FREE, RiskLimits()).trades
    paid = run_carry(panel, P, CarryCosts(), RiskLimits()).trades
    assert (paid.costs > 0).all() and paid.pnl.sum() < free.pnl.sum()


def test_max_positions_respected():
    hourly = 0.50 / 8760
    panel = Panel({f"PF_{k}": _frame(hourly, seed=k) for k in range(6)}, "SINTÉTICO")
    res = run_carry(panel, P, FREE, RiskLimits())
    t = res.trades
    times = pd.date_range(t.entry_time.min(), t.exit_time.max(), freq="1h")
    open_counts = [((t.entry_time <= x) & (t.exit_time > x)).sum() for x in times]
    assert max(open_counts) <= RiskLimits().max_open_positions
