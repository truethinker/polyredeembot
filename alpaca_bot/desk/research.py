"""Investigación: ajustar en el 70 % inicial, probar UNA vez en el 30 % final y verificar.

Incluye al VERIFIER: re-ejecuta, busca miradas al futuro, comprueba costes, que el
test no se usó para elegir, y la barra de t-stat. Solo escribe [ACCEPTED] si todo pasa.
Línea que nunca cruza: el verificador no modifica código ni parámetros; solo dictamina.
"""
from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from .backtest import BacktestResult, equity_stats, quarter_kelly_gross_cap, run_backtest, trade_stats
from .config import RESEARCH_DIR, CostModel, Pair, ResearchBar, RiskLimits, StrategyParams
from .data import Prices
from .strategy import spread_stats

GRID = {"lookback": [20, 40, 60, 90], "entry_z": [1.5, 2.0, 2.5], "exit_z": [0.0, 0.5]}
LEDGER = RESEARCH_DIR / "ledger.jsonl"
VERDICT = RESEARCH_DIR / "verdict.json"


@dataclass
class ResearchOutcome:
    status: str
    reasons: list[str]
    params: StrategyParams
    train_stats: dict
    test_stats: dict
    test_equity_stats: dict
    kelly_gross_cap: float
    backtest_max_dd: float
    ideas_tried_this_run: int
    ideas_tried_total: int
    data_source: str
    data_range: str
    data_issues: list[str]
    split_date: str
    test_trades: pd.DataFrame


def _hash_trades(df: pd.DataFrame) -> str:
    if not len(df):
        return "empty"
    num = df.select_dtypes("number").columns
    df = df.assign(**{c: df[c].round(10) for c in num})
    return hashlib.sha256(pd.util.hash_pandas_object(df, index=False).values.tobytes()).hexdigest()[:16]


def tune(train: Prices, pairs, costs, limits, bar: ResearchBar) -> tuple[StrategyParams, BacktestResult, int, pd.Timestamp]:
    best, best_res, best_score = None, None, -np.inf
    combos = list(itertools.product(*GRID.values()))
    for lb, ez, xz in combos:
        p = replace(StrategyParams(), lookback=lb, entry_z=ez, exit_z=xz)
        res = run_backtest(train, pairs, p, costs, limits)
        s = trade_stats(res.trades)
        score = s["tstat"] if s["trades"] >= bar.min_train_trades and np.isfinite(s["tstat"]) else -np.inf
        if score > best_score:
            best, best_res, best_score = p, res, score
    if best is None:
        best = StrategyParams()
        best_res = run_backtest(train, pairs, best, costs, limits)
    return best, best_res, len(combos), train.dates[-1]


def verify(prices: Prices, pairs, params, costs, limits, split: pd.Timestamp, last_train_date_seen: pd.Timestamp,
           test_res: BacktestResult, kelly_cap: float, bar: ResearchBar) -> list[str]:
    """Devuelve la lista de fallos. Vacía = todo se cumple."""
    fails = []
    # 1) re-ejecutar exactamente el mismo test
    rerun = run_backtest(prices, pairs, params, costs, limits, trade_start=split, kelly_gross_cap=kelly_cap)
    if _hash_trades(rerun.trades) != _hash_trades(test_res.trades):
        fails.append("re-ejecución no reproduce las mismas operaciones (desk/backtest.py:run_backtest)")
    # 2a) ninguna señal mira al futuro: z en N calculado con datos hasta N == z con todos los datos
    rng = np.random.default_rng(0)
    for pair in pairs:
        full = spread_stats(prices.close[pair.a], prices.close[pair.b], params.lookback)
        for k in rng.integers(params.lookback + 5, len(prices.dates) - 1, size=10):
            trunc = spread_stats(prices.close[pair.a].iloc[:k + 1], prices.close[pair.b].iloc[:k + 1], params.lookback)
            if not np.allclose(full.iloc[k].to_numpy(), trunc.iloc[-1].to_numpy(), equal_nan=True):
                fails.append(f"{pair.id}: la señal en la barra {k} cambia con datos futuros (desk/strategy.py:spread_stats)")
                break
    # 2b) el motor no usa el futuro: cortar los datos no cambia operaciones ya cerradas
    k = int(len(prices.dates) * 0.85)
    cut = run_backtest(prices.slice(end=prices.dates[k]), pairs, params, costs, limits, trade_start=split,
                       kelly_gross_cap=kelly_cap)
    a = test_res.trades[test_res.trades.exit_date < prices.dates[k - 1]].reset_index(drop=True)
    b = cut.trades[cut.trades.exit_date < prices.dates[k - 1]].reset_index(drop=True)
    if _hash_trades(a) != _hash_trades(b):
        fails.append("las operaciones pasadas cambian al añadir datos futuros (desk/backtest.py:run_backtest)")
    # 3) costes en cada entrada y salida
    if costs.bps_per_side <= 0:
        fails.append("coste por lado = 0 (desk/config.py:CostModel)")
    elif len(test_res.trades) and (test_res.trades["costs"] <= 0).any():
        fails.append("hay operaciones sin costes (desk/backtest.py:close_pos)")
    # 4) el 30 % final nunca se usó para elegir parámetros
    if last_train_date_seen >= split:
        fails.append(f"el ajuste vio datos hasta {last_train_date_seen.date()} >= inicio de test {split.date()} "
                     "(desk/research.py:tune)")
    # 5) barra estadística (sobre el test, fuera de muestra)
    s = trade_stats(test_res.trades)
    if s["trades"] < bar.min_trades:
        fails.append(f"solo {s['trades']} operaciones fuera de muestra (< {bar.min_trades})")
    if not (np.isfinite(s["tstat"]) and s["tstat"] > bar.min_tstat):
        fails.append(f"t-stat fuera de muestra {s['tstat']:.2f} (<= {bar.min_tstat})")
    if kelly_cap <= 0:
        fails.append("expectativa en train <= 0 tras costes: tamaño cero")
    return fails


def run_research(prices: Prices, pairs: tuple[Pair, ...], costs: CostModel | None = None,
                 limits: RiskLimits | None = None, bar: ResearchBar | None = None,
                 save: bool = True) -> ResearchOutcome:
    costs, limits, bar = costs or CostModel(), limits or RiskLimits(), bar or ResearchBar()
    split_i = int(len(prices.dates) * bar.train_frac)
    split = prices.dates[split_i]
    train = prices.slice(end=prices.dates[split_i - 1])

    params, train_res, n_combos, last_seen = tune(train, pairs, costs, limits, bar)
    kelly = quarter_kelly_gross_cap(train_res.trades, limits.kelly_fraction)
    # ÚNICO uso del test: histórico previo solo como calentamiento de la ventana móvil
    test_res = run_backtest(prices, pairs, params, costs, limits, trade_start=split, kelly_gross_cap=kelly)
    test_eq = test_res.equity.loc[split:]
    fails = verify(prices, pairs, params, costs, limits, split, last_seen, test_res, kelly, bar)

    total = n_combos
    if save:
        RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
        if LEDGER.exists():
            total += sum(json.loads(line)["ideas_tried"] for line in LEDGER.read_text().splitlines() if line.strip())
    max_dd = max(equity_stats(train_res.equity).get("max_drawdown", 0), equity_stats(test_eq).get("max_drawdown", 0))

    out = ResearchOutcome(
        status="ACCEPTED" if not fails else "REJECTED", reasons=fails, params=params,
        train_stats=trade_stats(train_res.trades), test_stats=trade_stats(test_res.trades),
        test_equity_stats=equity_stats(test_eq), kelly_gross_cap=kelly, backtest_max_dd=max_dd,
        ideas_tried_this_run=n_combos, ideas_tried_total=total, data_source=prices.source,
        data_range=f"{prices.dates[0].date()} -> {prices.dates[-1].date()}", data_issues=prices.issues,
        split_date=str(split.date()), test_trades=test_res.trades)

    if save:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with LEDGER.open("a") as f:
            f.write(json.dumps({"at": now, "ideas_tried": n_combos, "pairs": [p.id for p in pairs],
                                "status": out.status, "source": prices.source}) + "\n")
        VERDICT.write_text(json.dumps({
            "at": now, "status": out.status, "reasons": fails, "params": asdict(params),
            "pairs": [p.id for p in pairs], "kelly_gross_cap": kelly, "backtest_max_dd": max_dd,
            "train_stats": out.train_stats, "test_stats": out.test_stats,
            "test_equity_stats": out.test_equity_stats, "data_source": prices.source,
            "data_range": out.data_range, "split_date": out.split_date,
            "ideas_tried_total": total}, indent=2, default=str))
    return out


def load_verdict() -> dict | None:
    return json.loads(VERDICT.read_text()) if VERDICT.exists() else None
