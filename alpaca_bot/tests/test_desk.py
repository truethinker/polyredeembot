"""Tests: sin miradas al futuro, costes, risk gate, bloqueo de dinero real y ciclo diario."""
from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from desk import live, research
from desk.backtest import run_backtest
from desk.broker import Clock, LiveTradingLocked, assert_live_allowed
from desk.config import CostModel, Pair, RiskLimits, RuntimeConfig, StrategyParams
from desk.data import check_freshness, clean, synthetic_prices
from desk.risk import BookState, EntryIntent, RiskGate, size_position
from desk.strategy import ENTER_LONG, ENTER_SHORT, EXIT, NONE, decide, spread_stats

PAIRS = (Pair("AAA", "BBB", "c1", "test"), Pair("CCC", "DDD", "c2", "test"))


@pytest.fixture
def prices():
    return synthetic_prices(["AAA", "BBB", "CCC", "DDD"], n_days=900)


def test_signal_never_uses_future(prices):
    full = spread_stats(prices.close["AAA"], prices.close["BBB"], 40)
    for k in (60, 300, 700):
        trunc = spread_stats(prices.close["AAA"].iloc[:k + 1], prices.close["BBB"].iloc[:k + 1], 40)
        assert np.allclose(full.iloc[k], trunc.iloc[-1], equal_nan=True)


def test_engine_past_trades_do_not_change_with_more_data(prices):
    p, c, l = StrategyParams(lookback=40), CostModel(10, 50), RiskLimits()
    full = run_backtest(prices, PAIRS, p, c, l).trades
    cut_date = prices.dates[600]
    cut = run_backtest(prices.slice(end=cut_date), PAIRS, p, c, l).trades
    a = full[full.exit_date < prices.dates[599]].reset_index(drop=True)
    b = cut[cut.exit_date < prices.dates[599]].reset_index(drop=True)
    pd.testing.assert_frame_equal(a, b)
    assert len(a) > 5


def test_trades_execute_next_bar_and_pay_costs(prices):
    res = run_backtest(prices, PAIRS, StrategyParams(lookback=40), CostModel(10, 50), RiskLimits())
    t = res.trades
    assert (t.costs > 0).all()
    assert (t.exit_date > t.entry_date).all()
    free = run_backtest(prices, PAIRS, StrategyParams(lookback=40), CostModel(0, 0), RiskLimits()).trades
    assert free.pnl.sum() > t.pnl.sum()


def test_decide_rules():
    p = StrategyParams()
    assert decide(0, 2.1, 1.0, 0, p).action == ENTER_SHORT
    assert decide(0, -2.1, 1.0, 0, p).action == ENTER_LONG
    assert decide(0, 4.5, 1.0, 0, p).action == NONE          # demasiado roto
    assert decide(0, 2.1, 9.0, 0, p).action == NONE          # beta fuera de rango
    assert decide(1, -0.3, 1.0, 3, p).action == EXIT         # revirtió
    assert decide(1, -4.2, 1.0, 3, p).action == EXIT         # stop
    assert decide(-1, 3.0, 1.0, 20, p).action == EXIT        # stop temporal
    assert decide(-1, 3.0, 1.0, 5, p).action == "hold"


def _book(**kw):
    base = dict(equity=10_000, last_equity=10_000, peak_equity=10_000, kill_switch=False)
    base.update(kw)
    return BookState(**base)


def test_risk_gate_limits():
    g = RiskGate(RiskLimits())
    ok = EntryIntent("X", "c1", 50, 2_000)
    assert g.check_entry(ok, _book()).ok
    assert not g.check_entry(EntryIntent("X", "c1", 51, 2_000), _book()).ok                      # > 0,5 %
    assert not g.check_entry(ok, _book(open_clusters=["a", "b", "c"])).ok                        # 3 posiciones
    assert not g.check_entry(ok, _book(open_clusters=["c1"])).ok                                 # misma apuesta
    assert not g.check_entry(ok, _book(equity=9_790, last_equity=10_000)).ok                     # -2,1 % hoy
    assert not g.check_entry(ok, _book(equity=8_400, peak_equity=10_000, backtest_max_dd=0.10)).ok  # dd 16 % > 15 %
    assert not g.check_entry(ok, _book(kill_switch=True)).ok
    assert not g.check_entry(ok, _book(feed_ok=False)).ok
    assert not g.check_exit(_book(feed_ok=False)).ok


def test_sizing_and_kelly_zero():
    na, risk, gross = size_position(10_000, 0.05, 1.0, RiskLimits(), None)
    assert risk == pytest.approx(50)
    assert size_position(10_000, 0.05, 1.0, RiskLimits(), 0.0)[2] == 0  # expectativa <= 0 -> tamaño 0


def test_live_money_locked(monkeypatch):
    monkeypatch.delenv("GO_LIVE", raising=False)
    assert_live_allowed(True)
    with pytest.raises(LiveTradingLocked):
        assert_live_allowed(False)
    monkeypatch.setenv("GO_LIVE", "yes")
    with pytest.raises(LiveTradingLocked):
        assert_live_allowed(False)
    monkeypatch.setenv("GO_LIVE", "go live")
    assert_live_allowed(False)


def test_gaps_are_flagged_not_filled():
    d = pd.bdate_range("2024-01-01", periods=5)
    o = pd.DataFrame({"A": [1, 1, np.nan, 1, 1.0], "B": [2.0] * 5}, index=d)
    p = clean(o.copy(), o.copy(), "t")
    assert len(p.dates) == 4 and any("descartad" in i for i in p.issues)
    assert check_freshness(p, d[-1] + pd.Timedelta(days=1)) is not None


class FakeBroker:
    paper = True

    def __init__(self, positions=None):
        self.submitted, self._pos = [], positions or {}
        self.now = pd.Timestamp("2024-06-04 08:45", tz="America/New_York")

    def account(self):
        return {"equity": 10_000.0, "last_equity": 10_000.0, "cash": 10_000.0, "shorting_enabled": True}

    def clock(self):
        return Clock(self.now, False, pd.Timestamp("2024-06-04 09:30", tz="America/New_York"))

    def previous_session(self, before):
        return pd.Timestamp("2024-06-03").date()

    def positions(self):
        return dict(self._pos)

    def unrealized(self):
        return {}

    def is_shortable(self, s):
        return True

    def submit_opg(self, symbol, qty, side, cid):
        self.submitted.append((symbol, qty, side, cid))
        return {"id": "x", "status": "accepted"}

    def order_by_client_id(self, cid):
        return None


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(research, "VERDICT", tmp_path / "verdict.json")
    monkeypatch.setattr(research, "LEDGER", tmp_path / "ledger.jsonl")
    return tmp_path


def _live_prices():
    p = synthetic_prices(["AAA", "BBB", "CCC", "DDD"], n_days=400)
    shift = pd.Timestamp("2024-06-03") - p.dates[-1]
    p.open.index = p.open.index + shift
    p.close.index = p.close.index + shift
    return p


def test_live_refuses_without_accepted_strategy(isolated):
    b = FakeBroker()
    rep = live.run_once(b, lambda s, st: _live_prices(), PAIRS, cfg=replace(RuntimeConfig(), allow_unverified_paper=False))
    assert not b.submitted and rep["decision_needed"]


def test_live_stops_when_feed_is_stale(isolated):
    b = FakeBroker()
    stale = synthetic_prices(["AAA", "BBB", "CCC", "DDD"], n_days=400)  # termina en 2016
    rep = live.run_once(b, lambda s, st: stale, PAIRS, cfg=replace(RuntimeConfig(), allow_unverified_paper=True))
    assert not b.submitted and any("FEED VIEJO" in a for a in rep["alerts"])


def test_live_stops_on_position_mismatch(isolated):
    b = FakeBroker(positions={"AAA": 10})
    rep = live.run_once(b, lambda s, st: _live_prices(), PAIRS, cfg=replace(RuntimeConfig(), allow_unverified_paper=True))
    assert not b.submitted and any("Descuadre" in a for a in rep["alerts"])


def test_live_orders_pass_risk_gate(isolated):
    research.VERDICT.write_text(json.dumps({
        "status": "ACCEPTED", "pairs": [p.id for p in PAIRS], "params": {"lookback": 40, "entry_z": 0.5},
        "kelly_gross_cap": 0.5, "backtest_max_dd": 0.05, "test_stats": {}}))
    b = FakeBroker()
    rep = live.run_once(b, lambda s, st: _live_prices(), PAIRS, cfg=RuntimeConfig())
    assert not [a for a in rep["alerts"] if "FEED" in a or "Descuadre" in a]
    clusters = {cid.split("-")[4] for *_, cid in b.submitted}
    assert len(clusters) <= RiskLimits().max_open_positions
    for sym, qty, side, cid in b.submitted:
        assert qty >= 1 and cid.startswith("desk-2024-06-04-")


def test_next_day_reconciles_fills(isolated):
    research.VERDICT.write_text(json.dumps({
        "status": "ACCEPTED", "pairs": [p.id for p in PAIRS], "params": {"lookback": 40, "entry_z": 0.5},
        "kelly_gross_cap": 0.5, "backtest_max_dd": 0.05, "test_stats": {}}))
    day1 = FakeBroker()
    live.run_once(day1, lambda s, st: _live_prices(), PAIRS, cfg=RuntimeConfig())
    assert day1.submitted
    fills = {cid: (sym, qty, side) for sym, qty, side, cid in day1.submitted}

    class Day2(FakeBroker):
        def order_by_client_id(self, cid):
            sym, qty, side = fills[cid]
            return {"status": "filled", "filled_qty": float(qty), "filled_avg_price": 50.0,
                    "filled_date": pd.Timestamp("2024-06-03").date()}

    held = {sym: (qty if side == "buy" else -qty) for sym, qty, side in fills.values()}
    rep = live.run_once(Day2(positions=held), lambda s, st: _live_prices(), PAIRS, cfg=RuntimeConfig())
    assert not any("Descuadre" in a for a in rep["alerts"])
    assert set(rep["open_positions"]) == {p.id for p in PAIRS if p.a in held}
    assert json.loads(live.STATE_FILE.read_text())["fills"]
