"""QUANT — única tarea: convertir una idea en UNA regla.

Idea: par roto. Spread = log(A) - beta*log(B), beta por OLS en ventana móvil.
Regla: entrar cuando |z| >= entry_z, salir cuando |z| <= exit_z, stop en |z| >= stop_z
o al pasar max_hold_days.

Línea que nunca cruza: en la barra N solo usa datos <= N (lo comprueba el verificador).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .config import StrategyParams


def spread_stats(close_a: pd.Series, close_b: pd.Series, lookback: int) -> pd.DataFrame:
    """Beta, sigma y z-score del spread usando SOLO la ventana que termina en cada fecha."""
    a, b = np.log(close_a), np.log(close_b)
    r = lambda s: s.rolling(lookback, min_periods=lookback)  # noqa: E731
    ma, mb, va, vb = r(a).mean(), r(b).mean(), r(a).var(), r(b).var()
    cov = r(a).cov(b)
    beta = cov / vb
    var_s = (va + beta ** 2 * vb - 2 * beta * cov).clip(lower=0)
    sigma = np.sqrt(var_s)
    z = ((a - ma) - beta * (b - mb)) / sigma.replace(0, np.nan)
    return pd.DataFrame({"beta": beta, "sigma": sigma, "z": z})


ENTER_LONG = "enter_long"    # largo spread: compra A, vende beta*B (z muy negativo)
ENTER_SHORT = "enter_short"  # corto spread: vende A, compra beta*B (z muy positivo)
EXIT = "exit"
HOLD = "hold"
NONE = "none"


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""


def decide(side: int, z: float, beta: float, held_days: int, p: StrategyParams) -> Decision:
    """Regla única y determinista. side: +1 largo spread, -1 corto, 0 plano."""
    if side != 0:
        if not np.isfinite(z):
            return Decision(EXIT, "z no calculable (datos)")
        if held_days >= p.max_hold_days:
            return Decision(EXIT, f"stop temporal {held_days}d")
        if side * z <= -p.stop_z:
            return Decision(EXIT, f"stop z={z:.2f}")
        if side * z >= -p.exit_z:
            return Decision(EXIT, f"reversión z={z:.2f}")
        return Decision(HOLD)

    if not (np.isfinite(z) and np.isfinite(beta)) or not (p.min_beta <= beta <= p.max_beta):
        return Decision(NONE)
    if p.entry_z <= z < p.stop_z:
        return Decision(ENTER_SHORT, f"z={z:.2f}")
    if -p.stop_z < z <= -p.entry_z:
        return Decision(ENTER_LONG, f"z={z:.2f}")
    return Decision(NONE)


def loss_per_dollar_at_stop(z: float, sigma: float, beta: float, p: StrategyParams, bps_per_side: float) -> float:
    """Pérdida estimada por cada $ de la pata A si salta el stop, costes incluidos."""
    move = max(p.stop_z - abs(z), 0.25) * sigma
    costs = 2 * bps_per_side / 1e4 * (1 + abs(beta))
    return move + costs
