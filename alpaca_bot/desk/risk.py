"""RISK LAYER — script plano, sin IA. Tiene la última palabra sobre cada orden.

La usan IGUAL el backtest y la ejecución real/paper.
Línea que nunca cruza: no se puede saltar; las salidas siempre se permiten salvo
con el feed muerto (ahí no se toca nada y se avisa).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import KILL_SWITCH_FILE, RiskLimits


@dataclass
class BookState:
    equity: float
    last_equity: float                    # equity al cierre anterior
    peak_equity: float
    open_clusters: list[str] = field(default_factory=list)  # un elemento por posición abierta
    gross_exposure: float = 0.0           # $ brutos abiertos
    feed_ok: bool = True
    backtest_max_dd: float | None = None  # peor drawdown del backtest aceptado (positivo)
    kill_switch: bool | None = None       # None -> mira el fichero KILL


@dataclass
class EntryIntent:
    pair_id: str
    cluster: str
    risk_dollars: float
    gross_dollars: float


@dataclass
class Verdict:
    ok: bool
    reasons: list[str]


class RiskGate:
    def __init__(self, limits: RiskLimits):
        self.l = limits

    def halted(self, s: BookState) -> list[str]:
        """Motivos por los que NO se abren posiciones nuevas hoy."""
        r = []
        kill = s.kill_switch if s.kill_switch is not None else KILL_SWITCH_FILE.exists()
        if kill:
            r.append("kill switch activo")
        if not s.feed_ok:
            r.append("feed de datos caído o viejo")
        if s.last_equity > 0 and (s.equity / s.last_equity - 1) <= -self.l.daily_loss_limit:
            r.append(f"pérdida diaria >= {self.l.daily_loss_limit:.1%}")
        if s.backtest_max_dd and s.peak_equity > 0:
            dd = 1 - s.equity / s.peak_equity
            if dd >= self.l.dd_multiplier * s.backtest_max_dd:
                r.append(f"drawdown {dd:.1%} >= {self.l.dd_multiplier}x peor del backtest "
                         f"({s.backtest_max_dd:.1%}): ESTRATEGIA PARADA")
        return r

    def check_entry(self, intent: EntryIntent, s: BookState) -> Verdict:
        r = self.halted(s)
        if len(s.open_clusters) >= self.l.max_open_positions:
            r.append(f"ya hay {len(s.open_clusters)} posiciones (máx {self.l.max_open_positions})")
        if intent.cluster in s.open_clusters:
            r.append(f"cluster '{intent.cluster}' ya abierto: sería la misma apuesta dos veces")
        if intent.risk_dollars > s.equity * self.l.risk_per_trade * 1.0001:
            r.append(f"riesgo {intent.risk_dollars:.0f}$ > {self.l.risk_per_trade:.2%} del equity")
        if intent.gross_dollars > s.equity * self.l.max_gross_per_position * 1.0001:
            r.append("exposición bruta de la posición por encima del límite")
        if s.gross_exposure + intent.gross_dollars > s.equity * self.l.max_gross_total:
            r.append("exposición bruta total por encima del límite")
        if intent.risk_dollars <= 0 or intent.gross_dollars <= 0:
            r.append("tamaño cero (expectativa no positiva o sin datos)")
        return Verdict(not r, r)

    def check_exit(self, s: BookState) -> Verdict:
        if not s.feed_ok:
            return Verdict(False, ["feed caído: no se opera, intervención manual"])
        return Verdict(True, [])


def size_position(equity: float, loss_per_dollar: float, beta: float, limits: RiskLimits,
                  kelly_gross_cap: float | None) -> tuple[float, float, float]:
    """Size = (equity x riesgo%) / |entrada - stop|, con topes. Devuelve (notional_A, riesgo$, bruto$)."""
    if loss_per_dollar <= 0:
        return 0.0, 0.0, 0.0
    notional_a = equity * limits.risk_per_trade / loss_per_dollar
    gross_cap = equity * limits.max_gross_per_position
    if kelly_gross_cap is not None:
        gross_cap = min(gross_cap, equity * max(kelly_gross_cap, 0.0))
    gross = notional_a * (1 + abs(beta))
    if gross > gross_cap:
        notional_a *= gross_cap / gross
        gross = gross_cap
    return notional_a, notional_a * loss_per_dollar, gross
