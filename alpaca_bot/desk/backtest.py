"""BACKTESTER — única tarea: probar una regla con todos los costes.

Decide con el cierre de la barra N, ejecuta en la apertura de N+1.
Neto = bruto - comisiones/spread/slippage (bps por lado y pata) - préstamo de cortos.
Línea que nunca cruza: no elige parámetros (eso es research.py) y no ve el 30 % de test
hasta que research.py lo llama una sola vez.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .config import CostModel, Pair, RiskLimits, StrategyParams
from .data import Prices
from .risk import BookState, EntryIntent, RiskGate, size_position
from .strategy import ENTER_LONG, ENTER_SHORT, EXIT, decide, loss_per_dollar_at_stop, spread_stats


TRADE_COLUMNS = ["pair", "side", "entry_date", "exit_date", "days", "z_entry", "beta", "gross", "gross_pnl",
                 "costs", "borrow", "pnl", "ret_equity", "ret_gross", "risk_dollars", "exit_reason"]


@dataclass
class _Pos:
    pair: Pair
    side: int
    beta: float
    sh_a: float
    sh_b: float
    px_a: float
    px_b: float
    entry_i: int
    entry_date: pd.Timestamp
    entry_cost: float
    equity_at_entry: float
    gross: float
    risk_dollars: float
    z_entry: float
    borrow: float = 0.0


@dataclass
class BacktestResult:
    trades: pd.DataFrame
    equity: pd.Series
    params: StrategyParams
    rejected_entries: int = 0
    notes: list[str] = field(default_factory=list)


def run_backtest(prices: Prices, pairs: tuple[Pair, ...], params: StrategyParams, costs: CostModel,
                 limits: RiskLimits, trade_start: pd.Timestamp | None = None,
                 start_equity: float = 100_000.0, kelly_gross_cap: float | None = None) -> BacktestResult:
    gate = RiskGate(limits)
    bps = costs.bps_per_side / 1e4
    stats = {p.id: spread_stats(prices.close[p.a], prices.close[p.b], params.lookback) for p in pairs}
    dates = prices.dates
    O, C = prices.open.to_numpy(), prices.close.to_numpy()
    col = {s: k for k, s in enumerate(prices.close.columns)}

    cash, peak, prev_eq = start_equity, start_equity, start_equity
    positions: dict[str, _Pos] = {}
    pending: list[tuple[str, Pair, dict]] = []
    trades, curve = [], []
    rejected = 0

    def close_pos(pos: _Pos, pa: float, pb: float, i: int, why: str):
        nonlocal cash
        cost = bps * (abs(pos.sh_a * pa) + abs(pos.sh_b * pb))
        cash += pos.sh_a * pa + pos.sh_b * pb - cost
        gross_pnl = pos.sh_a * (pa - pos.px_a) + pos.sh_b * (pb - pos.px_b)
        pnl = gross_pnl - pos.entry_cost - cost - pos.borrow
        trades.append({
            "pair": pos.pair.id, "side": pos.side, "entry_date": pos.entry_date, "exit_date": dates[i],
            "days": i - pos.entry_i, "z_entry": pos.z_entry, "beta": pos.beta, "gross": pos.gross,
            "gross_pnl": gross_pnl, "costs": pos.entry_cost + cost, "borrow": pos.borrow, "pnl": pnl,
            "ret_equity": pnl / pos.equity_at_entry, "ret_gross": pnl / pos.gross,
            "risk_dollars": pos.risk_dollars, "exit_reason": why,
        })

    for i, d in enumerate(dates):
        o, c = O[i], C[i]
        # 1) ejecutar en la apertura de N+1 lo decidido al cierre de N
        for kind, pair, info in pending:
            pa, pb = o[col[pair.a]], o[col[pair.b]]
            if kind == EXIT:
                close_pos(positions.pop(pair.id), pa, pb, i, info["why"])
            else:
                side, beta, na = info["side"], info["beta"], info["notional_a"]
                sh_a, sh_b = side * na / pa, -side * beta * na / pb
                cost = bps * (abs(sh_a * pa) + abs(sh_b * pb))
                cash -= sh_a * pa + sh_b * pb + cost
                positions[pair.id] = _Pos(pair, side, beta, sh_a, sh_b, pa, pb, i, d, cost, info["equity"],
                                          abs(sh_a * pa) + abs(sh_b * pb), info["risk"], info["z"])
        pending = []

        # 2) préstamo de cortos y valoración al cierre
        for pos in positions.values():
            short_val = sum(abs(sh * c[col[s]]) for sh, s in ((pos.sh_a, pos.pair.a), (pos.sh_b, pos.pair.b)) if sh < 0)
            fee = short_val * costs.borrow_bps_annual / 1e4 / 252
            cash -= fee
            pos.borrow += fee
        equity = cash + sum(p.sh_a * c[col[p.pair.a]] + p.sh_b * c[col[p.pair.b]] for p in positions.values())
        curve.append(equity)
        peak = max(peak, equity)
        if i == len(dates) - 1:
            break

        # 3) decidir al cierre de N
        book = BookState(equity=equity, last_equity=prev_eq, peak_equity=peak,
                         open_clusters=[p.pair.cluster for p in positions.values()],
                         gross_exposure=sum(abs(p.sh_a * c[col[p.pair.a]]) + abs(p.sh_b * c[col[p.pair.b]])
                                            for p in positions.values()),
                         kill_switch=False)
        for pair in pairs:
            st = stats[pair.id].iloc[i]
            z, beta, sigma = float(st.z), float(st.beta), float(st.sigma)
            if pair.id in positions:
                pos = positions[pair.id]
                dec = decide(pos.side, z, beta, i - pos.entry_i, params)
                if dec.action == EXIT and gate.check_exit(book).ok:
                    pending.append((EXIT, pair, {"why": dec.reason}))
                continue
            dec = decide(0, z, beta, 0, params)
            if dec.action not in (ENTER_LONG, ENTER_SHORT) or (trade_start is not None and d < trade_start):
                continue
            side = 1 if dec.action == ENTER_LONG else -1
            lpd = loss_per_dollar_at_stop(z, sigma, beta, params, costs.bps_per_side)
            na, risk, gross = size_position(equity, lpd, beta, limits, kelly_gross_cap)
            v = gate.check_entry(EntryIntent(pair.id, pair.cluster, risk, gross), book)
            if not v.ok:
                rejected += 1
                continue
            book.open_clusters.append(pair.cluster)
            book.gross_exposure += gross
            pending.append(("entry", pair, {"side": side, "beta": beta, "notional_a": na, "risk": risk,
                                            "equity": equity, "z": z}))
        prev_eq = equity

    last = len(dates) - 1
    for pos in list(positions.values()):  # cerrar al final, con costes, marcado
        close_pos(pos, C[last][col[pos.pair.a]], C[last][col[pos.pair.b]], last, "abierta al final (marcada)")
    eq = pd.Series(curve, index=dates, name="equity")
    if positions:
        eq.iloc[-1] = cash
    return BacktestResult(pd.DataFrame(trades, columns=TRADE_COLUMNS), eq, params, rejected)


def trade_stats(trades: pd.DataFrame) -> dict:
    n = len(trades)
    if n < 2:
        return {"trades": n, "mean": float("nan"), "std": float("nan"), "tstat": float("nan"), "win_rate": float("nan")}
    r = trades["ret_equity"]
    std = r.std(ddof=1)
    return {"trades": n, "mean": float(r.mean()), "std": float(std),
            "tstat": float(r.mean() / (std / np.sqrt(n))) if std > 0 else float("nan"),
            "win_rate": float((r > 0).mean()),
            "avg_days": float(trades["days"].mean()),
            "costs_share_of_gross_pnl": float(trades["costs"].sum() / max(trades["gross_pnl"].abs().sum(), 1e-9))}


def equity_stats(eq: pd.Series) -> dict:
    if len(eq) < 2:
        return {}
    rets = eq.pct_change().dropna()
    years = max(len(eq) / 252, 1e-9)
    dd = 1 - eq / eq.cummax()
    return {"total_return": float(eq.iloc[-1] / eq.iloc[0] - 1),
            "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1),
            "max_drawdown": float(dd.max()),
            "sharpe_daily_annualized": float(rets.mean() / rets.std() * np.sqrt(252)) if rets.std() > 0 else float("nan")}


def quarter_kelly_gross_cap(trades: pd.DataFrame, fraction: float = 0.25) -> float:
    """f* = media / varianza del retorno por $ bruto. Si la expectativa <= 0, tamaño cero."""
    if len(trades) < 2:
        return 0.0
    r = trades["ret_gross"]
    if r.mean() <= 0 or r.var() <= 0:
        return 0.0
    return float(fraction * r.mean() / r.var())
