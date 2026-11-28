"""Seguimiento de tendencia multi-activo con ETFs, ajuste mensual (Alpaca, sin comisión).

QUANT — la regla: el último día de cada mes, cada ETF tiene una "plaza" con peso inverso a su
volatilidad de 60 días. Si su tendencia es positiva (retorno de `lookback_m` meses por encima del
de la liquidez, o precio sobre su media de `lookback_m` meses), la plaza se invierte en ese ETF;
si no, en liquidez (BIL). Se ejecuta a la apertura del día siguiente.
Quién paga: inversores que reaccionan tarde a la información y flujos forzados en las caídas
(evidencia publicada: Moskowitz-Ooi-Pedersen 2012, Hurst-Ooi-Pedersen 2017, Faber 2007).
Qué lo mataría: mercados laterales con giros bruscos (whipsaw); por eso su virtud habitual
es recortar caídas grandes, no batir siempre a comprar y mantener.
"""
from __future__ import annotations

import itertools
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from .backtest import equity_stats, trade_stats
from .config import RESEARCH_DIR, ResearchBar
from .data import Prices

UNIVERSE = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"]
CASH = "BIL"
LEDGER = RESEARCH_DIR / "ledger.jsonl"
VERDICT = RESEARCH_DIR / "trend_verdict.json"
GRID = {"lookback_m": [6, 9, 12], "rule": ["mom", "sma"]}
COLUMNS = ["symbol", "entry_date", "exit_date", "days", "gross_pnl", "costs", "pnl", "ret_equity", "ret_gross",
           "exit_reason"]


@dataclass(frozen=True)
class TrendParams:
    lookback_m: int = 12
    rule: str = "mom"
    vol_days: int = 60
    max_weight: float = 0.25   # ningún ETF más del 25 % de la cartera


def month_ends(dates: pd.DatetimeIndex) -> list[int]:
    m = dates.to_period("M")
    return [i for i in range(len(dates) - 1) if m[i] != m[i + 1]]


def target_weights(close: pd.DataFrame, i: int, p: TrendParams, assets: list[str]) -> dict[str, float]:
    """Pesos objetivo con datos hasta la fila i incluida."""
    n = 21 * p.lookback_m
    if i < max(n, p.vol_days):
        return {CASH: 1.0}
    hist = close.iloc[: i + 1]
    rets = hist[assets].pct_change().iloc[-p.vol_days:]
    inv = 1 / rets.std().replace(0, np.nan)
    slots = (inv / inv.sum()).clip(upper=p.max_weight)
    slots = slots / slots.sum()
    cash_ret = hist[CASH].iloc[-1] / hist[CASH].iloc[-1 - n] - 1
    w = {CASH: 0.0}
    for a in assets:
        if p.rule == "mom":
            up = hist[a].iloc[-1] / hist[a].iloc[-1 - n] - 1 > cash_ret
        else:
            up = hist[a].iloc[-1] > hist[a].iloc[-n:].mean()
        if up and np.isfinite(slots[a]):
            w[a] = float(slots[a])
        else:
            w[CASH] += float(slots[a]) if np.isfinite(slots[a]) else 0.0
    return w


@dataclass
class TrendResult:
    trades: pd.DataFrame
    equity: pd.Series
    turnover: float


def run_trend(prices: Prices, p: TrendParams, bps_per_side: float = 10.0, trade_start=None, end=None,
              start_equity: float = 100_000.0) -> TrendResult:
    close, opn = prices.close, prices.open
    if end is not None:
        close, opn = close.loc[:end], opn.loc[:end]
    assets = [a for a in UNIVERSE if a in close.columns]
    syms = assets + [CASH]
    dates = close.index
    rebal = set(month_ends(dates))
    cash, sh = start_equity, {s: 0.0 for s in syms}
    spell: dict[str, dict] = {}
    trades, curve, traded = [], [], 0.0
    pending = None
    prev_close = None
    bps = bps_per_side / 1e4

    for i, d in enumerate(dates):
        o, c = opn.iloc[i], close.iloc[i]
        if prev_close is not None:  # hueco noche: con las acciones de ayer
            for s in spell:
                spell[s]["pnl"] += sh[s] * (o[s] - prev_close[s])
        if pending is not None:
            eq_open = cash + sum(sh[s] * o[s] for s in syms)
            for s in syms:  # vender primero, luego comprar
                tgt = pending.get(s, 0.0) * eq_open / o[s]
                delta = tgt - sh[s]
                if delta < 0:
                    cost = abs(delta) * o[s] * bps
                    cash += -delta * o[s] - cost
                    traded += abs(delta) * o[s]
                    if s in spell:
                        spell[s]["costs"] += cost
                    sh[s] = tgt
            for s in syms:
                tgt = pending.get(s, 0.0) * eq_open / o[s]
                delta = tgt - sh[s]
                if delta > 0:
                    cost = delta * o[s] * bps
                    cash -= delta * o[s] + cost
                    traded += delta * o[s]
                    if s != CASH and s not in spell:
                        spell[s] = {"entry_date": d, "entry_i": i, "pnl": 0.0, "costs": 0.0, "equity": eq_open,
                                    "gross": 0.0}
                    if s in spell:
                        spell[s]["costs"] += cost
                        spell[s]["gross"] = max(spell[s]["gross"], tgt * o[s])
                    sh[s] = tgt
            for s in list(spell):  # cerrar plazas que han pasado a liquidez
                if sh[s] <= 1e-12:
                    sp = spell.pop(s)
                    pnl = sp["pnl"] - sp["costs"]
                    trades.append({"symbol": s, "entry_date": sp["entry_date"], "exit_date": d,
                                   "days": i - sp["entry_i"], "gross_pnl": sp["pnl"], "costs": sp["costs"],
                                   "pnl": pnl, "ret_equity": pnl / sp["equity"],
                                   "ret_gross": pnl / max(sp["gross"], 1e-9), "exit_reason": "tendencia negativa"})
            pending = None
        for s in spell:  # sesión: con las acciones tras el rebalanceo
            spell[s]["pnl"] += sh[s] * (c[s] - o[s])
        equity = cash + sum(sh[s] * c[s] for s in syms)
        curve.append(equity)
        prev_close = c
        if i in rebal and (trade_start is None or d >= trade_start):
            pending = target_weights(close, i, p, assets)
    last = len(dates) - 1
    for s, sp in spell.items():
        pnl = sp["pnl"] - sp["costs"] - sh[s] * close.iloc[last][s] * bps
        trades.append({"symbol": s, "entry_date": sp["entry_date"], "exit_date": dates[last],
                       "days": last - sp["entry_i"], "gross_pnl": sp["pnl"], "costs": sp["costs"], "pnl": pnl,
                       "ret_equity": pnl / sp["equity"], "ret_gross": pnl / max(sp["gross"], 1e-9),
                       "exit_reason": "abierta al final (marcada)"})
    eq = pd.Series(curve, index=dates, name="equity")
    years = max(len(dates) / 252, 1e-9)
    return TrendResult(pd.DataFrame(trades, columns=COLUMNS), eq, traded / start_equity / years)


def benchmark(prices: Prices, start, end=None) -> dict:
    """Comprar y mantener: SPY solo, y 60/40 SPY/IEF rebalanceado mensualmente (sin costes)."""
    c = prices.close.loc[start:end]
    spy = c["SPY"] / c["SPY"].iloc[0]
    r = c[["SPY", "IEF"]].pct_change().fillna(0)
    w = pd.Series({"SPY": 0.6, "IEF": 0.4})
    sixty = (1 + (r * w).sum(axis=1)).cumprod()
    return {"SPY": equity_stats(spy * 100_000), "60/40": equity_stats(sixty * 100_000)}


def run_trend_research(prices: Prices, bar: ResearchBar | None = None, bps: float = 10.0, save: bool = True) -> dict:
    bar = bar or ResearchBar()
    dates = prices.dates
    split = dates[int(len(dates) * bar.train_frac)]
    train_end = dates[int(len(dates) * bar.train_frac) - 1]
    best, best_res, best_score = None, None, -np.inf
    combos = list(itertools.product(*GRID.values()))
    for lb, rule in combos:
        p = replace(TrendParams(), lookback_m=lb, rule=rule)
        r = run_trend(prices, p, bps, end=train_end)
        s = equity_stats(r.equity.iloc[21 * 12:])  # tras el calentamiento
        score = s.get("sharpe_daily_annualized", -np.inf)
        if np.isfinite(score) and score > best_score:
            best, best_res, best_score = p, r, score
    test = run_trend(prices, best, bps)  # una sola vez; el histórico previo solo calienta las señales
    test_eq = test.equity.loc[split:]
    test_trades = test.trades[test.trades.entry_date >= split]
    fails = []
    # verificador: re-ejecución, sin mirar al futuro, costes, split, barra
    if not test.equity.equals(run_trend(prices, best, bps).equity):
        fails.append("la re-ejecución no reproduce la curva (desk/trend.py:run_trend)")
    k = int(len(dates) * 0.85)
    cut = run_trend(prices, best, bps, end=dates[k])
    if not np.allclose(cut.equity.to_numpy(), test.equity.iloc[: k + 1].to_numpy()):
        fails.append("la curva pasada cambia al añadir datos futuros (desk/trend.py)")
    if bps <= 0:
        fails.append("costes = 0")
    if best_res.equity.index[-1] >= split:
        fails.append("el ajuste vio datos del test")
    s = trade_stats(test_trades)
    if s["trades"] < bar.min_trades:
        fails.append(f"solo {s['trades']} operaciones fuera de muestra (< {bar.min_trades})")
    if not (np.isfinite(s["tstat"]) and s["tstat"] > bar.min_tstat):
        fails.append(f"t-stat fuera de muestra {s['tstat']:.2f} (<= {bar.min_tstat})")
    total = len(combos)
    if save and LEDGER.exists():
        total += sum(json.loads(x)["ideas_tried"] for x in LEDGER.read_text().splitlines() if x.strip())
    out = {"status": "ACCEPTED" if not fails else "REJECTED", "reasons": fails, "params": asdict(best),
           "ideas_tried_this_run": len(combos), "ideas_tried_total": total, "split": str(split.date()),
           "data_source": prices.source, "data_range": f"{dates[0].date()} -> {dates[-1].date()}",
           "train_equity": equity_stats(best_res.equity.iloc[21 * 12:]), "test_equity": equity_stats(test_eq),
           "test_trades": s, "turnover_per_year": test.turnover,
           "bench_train": benchmark(prices, dates[21 * 12], train_end), "bench_test": benchmark(prices, split),
           "data_issues": prices.issues}
    if save:
        RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with LEDGER.open("a") as f:
            f.write(json.dumps({"at": now, "ideas_tried": len(combos), "pairs": ["etf_trend"],
                                "status": out["status"], "source": prices.source}) + "\n")
        VERDICT.write_text(json.dumps({"at": now, **out}, indent=2, default=str))
    return out
