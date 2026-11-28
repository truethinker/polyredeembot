"""Configuración del desk. Todo lo que el usuario puede cambiar vive aquí.

Los valores por defecto salen del prompt del desk (riesgo 0,5 %, 3 posiciones,
2 % de pérdida diaria, 1,5x el peor drawdown del backtest, 10 bps por lado).
Se pueden sobreescribir con variables de entorno (ver .env.example).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
STATE_DIR = ROOT / "state"
RESEARCH_DIR = ROOT / "research"
REPORTS_DIR = ROOT / "reports"
KILL_SWITCH_FILE = ROOT / "KILL"  # si existe este fichero: cero entradas nuevas


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Pair:
    a: str
    b: str
    cluster: str  # dos posiciones del mismo cluster cuentan como UNA apuesta
    why: str      # quién paga al otro lado / qué haría desaparecer el edge

    @property
    def id(self) -> str:
        return f"{self.a}-{self.b}"


# Universo v1: pares de ETFs con vínculo económico (no por minería de datos).
# Cada par es una "idea" y cuenta en el ledger de ideas probadas.
PAIRS: tuple[Pair, ...] = (
    Pair("EWA", "EWC", "commodity_fx",
         "Australia y Canadá: economías exportadoras de materias primas. Paga el flujo "
         "de fondos país; desaparece si divergen estructuralmente (p.ej. China vs EE. UU.)."),
    Pair("GLD", "GDX", "gold",
         "Mineras vs oro: paga el flujo minorista que persigue a las mineras; desaparece "
         "con cambios de costes de extracción o apalancamiento operativo."),
    Pair("XLE", "XOP", "energy",
         "Energía integrada vs exploración: paga el rebalanceo sectorial; desaparece si "
         "cambia la composición de los índices."),
    Pair("QQQ", "XLK", "us_tech",
         "Nasdaq-100 vs tecnología S&P: solapamiento alto; paga la reponderación por "
         "límites de concentración; desaparece si cambian las reglas de capping."),
)


@dataclass(frozen=True)
class StrategyParams:
    lookback: int = 60        # días para beta, media y desviación del spread
    entry_z: float = 2.0      # entrar cuando |z| >= 2 (prompt: z-score past ±2)
    exit_z: float = 0.5       # salir cuando el spread vuelve a |z| <= 0.5
    stop_z: float = 4.0       # stop cuando |z| >= 4
    max_hold_days: int = 20   # stop temporal
    min_beta: float = 0.2     # hedge ratio fuera de rango = par roto, no operar
    max_beta: float = 5.0


@dataclass(frozen=True)
class CostModel:
    bps_per_side: float = field(default_factory=lambda: _f("COST_BPS_PER_SIDE", 10.0))
    # ESTIMACIÓN: préstamo de ETFs líquidos "easy to borrow" ~0,25-1 % anual.
    borrow_bps_annual: float = field(default_factory=lambda: _f("BORROW_BPS_ANNUAL", 50.0))


@dataclass(frozen=True)
class RiskLimits:
    risk_per_trade: float = field(default_factory=lambda: _f("RISK_PER_TRADE", 0.005))
    max_open_positions: int = field(default_factory=lambda: _i("MAX_OPEN_POSITIONS", 3))
    daily_loss_limit: float = field(default_factory=lambda: _f("DAILY_LOSS_LIMIT", 0.02))
    dd_multiplier: float = field(default_factory=lambda: _f("DD_MULTIPLIER", 1.5))
    max_gross_per_position: float = field(default_factory=lambda: _f("MAX_GROSS_PER_POSITION", 0.5))
    max_gross_total: float = field(default_factory=lambda: _f("MAX_GROSS_TOTAL", 1.5))
    kelly_fraction: float = 0.25  # nunca más de 1/4 de Kelly


@dataclass(frozen=True)
class ResearchBar:
    train_frac: float = 0.70
    min_tstat: float = 3.0
    min_trades: int = 100
    min_train_trades: int = 30  # combos con menos operaciones en train no se eligen


@dataclass(frozen=True)
class RuntimeConfig:
    paper: bool = field(default_factory=lambda: os.environ.get("ALPACA_PAPER", "true").lower() != "false")
    data_feed: str = field(default_factory=lambda: os.environ.get("ALPACA_DATA_FEED", "sip"))
    history_start: str = field(default_factory=lambda: os.environ.get("HISTORY_START", "2016-01-01"))
    allow_unverified_paper: bool = field(
        default_factory=lambda: os.environ.get("ALLOW_UNVERIFIED_PAPER", "false").lower() == "true")


def alpaca_auth_kwargs() -> dict:
    """Credenciales para alpaca-py.

    - Normal (tu VPS/ordenador): ALPACA_API_KEY y ALPACA_SECRET_KEY en .env.
    - ALPACA_AUTH_VIA_PROXY=true: un proxy inyecta las credenciales en cada petición
      (entorno cloud de Claude); aquí se pasa un token ficticio que el proxy sustituye.
    """
    if os.environ.get("ALPACA_API_KEY") and os.environ.get("ALPACA_SECRET_KEY"):
        return {"api_key": os.environ["ALPACA_API_KEY"], "secret_key": os.environ["ALPACA_SECRET_KEY"]}
    if os.environ.get("ALPACA_AUTH_VIA_PROXY", "").lower() == "true":
        return {"oauth_token": "injected-by-proxy"}
    raise RuntimeError("Faltan ALPACA_API_KEY / ALPACA_SECRET_KEY en .env")
