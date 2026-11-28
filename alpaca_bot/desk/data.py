"""DATA ENGINEER — única tarea: traer precios limpios y marcar cada hueco.

Línea que nunca cruza: no rellena ni inventa precios. Un hueco se marca y la
fecha se descarta en todos los símbolos; si los datos están viejos, se para todo.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from .config import DATA_DIR


@dataclass
class Prices:
    open: pd.DataFrame   # index = fecha (date), columnas = símbolos
    close: pd.DataFrame
    source: str
    issues: list[str] = field(default_factory=list)

    @property
    def dates(self) -> pd.DatetimeIndex:
        return self.close.index

    def slice(self, end=None, start=None) -> "Prices":
        sl = slice(start, end)
        return Prices(self.open.loc[sl], self.close.loc[sl], self.source, list(self.issues))


def clean(open_: pd.DataFrame, close: pd.DataFrame, source: str, max_jump: float = 0.25) -> Prices:
    """Alinea fechas entre símbolos y marca problemas. No rellena nada."""
    issues: list[str] = []
    open_ = open_.sort_index()
    close = close.sort_index()
    symbols = list(close.columns)

    for sym in symbols:
        missing = close[sym].isna() | open_[sym].isna()
        if missing.any():
            issues.append(f"{sym}: {int(missing.sum())} fechas sin dato -> fecha descartada para todos")
        bad = (close[sym] <= 0) | (open_[sym] <= 0)
        if bad.any():
            issues.append(f"{sym}: {int(bad.sum())} precios <= 0 -> descartados")
            close.loc[bad, sym] = np.nan
        rets = close[sym].pct_change().abs()
        jumps = rets[rets > max_jump]
        for d, r in jumps.items():
            issues.append(f"{sym}: salto de {r:.0%} el {pd.Timestamp(d).date()} (¿split sin ajustar?) -> revisar")

    ok = close.notna().all(axis=1) & open_.notna().all(axis=1)
    dropped = int((~ok).sum())
    if dropped:
        issues.append(f"{dropped} fechas descartadas por hueco en algún símbolo")
    return Prices(open_.loc[ok], close.loc[ok], source, issues)


def fetch_alpaca_daily(symbols: list[str], start: str, end: str | None = None, feed: str = "sip",
                       use_cache: bool = True) -> Prices:
    """Barras diarias ajustadas (splits + dividendos) desde Alpaca Market Data."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    end_ts = pd.Timestamp(end) if end else pd.Timestamp.now(tz="UTC").normalize()
    cache = DATA_DIR / f"alpaca_{feed}_{'_'.join(sorted(symbols))}_{start}_{end_ts.date()}.csv"
    if use_cache and cache.exists():
        return _from_long_csv(cache, f"alpaca:{feed} (cache {cache.name})")

    client = StockHistoricalDataClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])
    req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Day,
                           start=pd.Timestamp(start).to_pydatetime(), end=end_ts.to_pydatetime(),
                           adjustment=Adjustment.ALL, feed=DataFeed(feed))
    df = client.get_stock_bars(req).df.reset_index()
    df["date"] = pd.to_datetime(df["timestamp"]).dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    long = df[["date", "symbol", "open", "close"]]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    long.to_csv(cache, index=False)
    return _from_long_csv(cache, f"alpaca:{feed} descargado {pd.Timestamp.now(tz='UTC'):%Y-%m-%d %H:%M} UTC")


def load_csv(path: str | Path) -> Prices:
    """CSV largo con columnas date,symbol,open,close (para datos de otra fuente)."""
    return _from_long_csv(Path(path), f"csv:{Path(path).name}")


def _from_long_csv(path: Path, source: str) -> Prices:
    long = pd.read_csv(path, parse_dates=["date"])
    o = long.pivot_table(index="date", columns="symbol", values="open")
    c = long.pivot_table(index="date", columns="symbol", values="close")
    return clean(o, c, source)


def synthetic_prices(symbols: list[str], n_days: int = 2500, seed: int = 7) -> Prices:
    """DATOS SINTÉTICOS para probar la fontanería. NUNCA son evidencia de edge."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2015-01-02", periods=n_days)
    closes, opens = {}, {}
    for i in range(0, len(symbols), 2):
        a, b = symbols[i], symbols[i + 1]
        lb = np.cumsum(rng.normal(0.0002, 0.012, n_days)) + np.log(50)
        spread = np.zeros(n_days)
        for t in range(1, n_days):  # Ornstein-Uhlenbeck
            spread[t] = spread[t - 1] * 0.95 + rng.normal(0, 0.008)
        la = 1.0 * lb + spread + np.log(1.5)
        for sym, lp in ((a, la), (b, lb)):
            c = np.exp(lp)
            closes[sym] = c
            opens[sym] = c * np.exp(rng.normal(0, 0.004, n_days))
    return clean(pd.DataFrame(opens, index=dates), pd.DataFrame(closes, index=dates), "SINTÉTICO")


def check_freshness(prices: Prices, expected_last_date: pd.Timestamp) -> str | None:
    """Devuelve el problema si la última barra no es la esperada (feed muerto)."""
    last = prices.dates[-1].normalize()
    if last < expected_last_date.normalize():
        return f"FEED VIEJO: última barra {last.date()}, esperada {expected_last_date.date()}"
    return None
