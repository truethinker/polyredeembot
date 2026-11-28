"""DATA ENGINEER (cripto) — datos públicos de Kraken: funding real, precio del perpetuo y del índice spot.

Línea que nunca cruza: no inventa ni reconstruye funding. La reconstrucción a partir de la
prima mark/spot se probó (nov-2026) y estimaba la mitad del nivel real -> descartada.
Kraken solo publica ~1 año de funding por perpetuo: ese es todo el histórico real disponible.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import pandas as pd
import requests

from ..config import DATA_DIR

FUT = "https://futures.kraken.com"
SPOT = "https://api.kraken.com"
CACHE = DATA_DIR / "kraken"
NON_CRYPTO = {"Equities", "xStocks", "Indices", "Commodities", "Forex", "FX", "Tradfi"}


@dataclass
class Panel:
    frames: dict[str, pd.DataFrame]  # símbolo -> horario: fund, perp_open, perp_close, perp_vol, spot_open, spot_close
    source: str
    issues: list[str] = field(default_factory=list)


def _get(url: str, params: dict | None = None, tries: int = 4) -> dict:
    for k in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30)
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if k == tries - 1:
                raise
            time.sleep(2 ** k)
    raise RuntimeError("unreachable")


def crypto_perps_with_spot() -> list[dict]:
    """Perpetuos lineales de cripto que tienen par spot XXXUSD en Kraken (para la pata de cobertura)."""
    ins = _get(f"{FUT}/derivatives/api/v3/instruments")["instruments"]
    pairs = _get(f"{SPOT}/0/public/AssetPairs")["result"]
    spot_alt = {v["altname"] for v in pairs.values() if v.get("status", "online") == "online"}
    out = []
    for i in ins:
        if not (i["symbol"].startswith("PF_") and i.get("tradeable")) or i.get("category") in NON_CRYPTO:
            continue
        base = i.get("base") or i["symbol"][3:-3]
        if f"{base}USD" in spot_alt:
            out.append({"symbol": i["symbol"], "base": base, "spot_pair": f"{base}USD",
                        "category": i.get("category"), "opening": i.get("openingDate")})
    return out


def fetch_funding(symbol: str) -> pd.Series:
    rates = _get(f"{FUT}/derivatives/api/v4/historicalfundingrates", {"symbol": symbol})["rates"]
    if not rates:
        return pd.Series(dtype=float)
    s = pd.Series({pd.Timestamp(r["timestamp"]): float(r["relativeFundingRate"]) for r in rates})
    return s.sort_index().rename("fund")


def fetch_chart(tick: str, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    out, t, step = [], int(start.timestamp()), 3600 * 2000
    end_s = int(end.timestamp())
    while t < end_s:
        out += _get(f"{FUT}/api/charts/v1/{tick}/{symbol}/1h", {"from": t, "to": min(t + step, end_s)}).get("candles", [])
        t += step
    if not out:
        return pd.DataFrame(columns=["open", "close", "volume"])
    df = pd.DataFrame(out)
    df["time"] = pd.to_datetime(df["time"], unit="ms", utc=True)
    return df.drop_duplicates("time").set_index("time")[["open", "close", "volume"]].astype(float).sort_index()


def build_panel(universe: list[dict], use_cache: bool = True) -> Panel:
    CACHE.mkdir(parents=True, exist_ok=True)
    frames, issues = {}, []
    stamp = pd.Timestamp.now(tz="UTC")
    for u in universe:
        sym = u["symbol"]
        path = CACHE / f"{sym}_{stamp.date()}.csv"
        if use_cache and path.exists():
            frames[sym] = pd.read_csv(path, index_col=0, parse_dates=True)
            continue
        f = fetch_funding(sym)
        if len(f) < 24 * 30:
            issues.append(f"{sym}: solo {len(f)} horas de funding -> excluido")
            continue
        start, end = f.index[0], f.index[-1] + pd.Timedelta(hours=1)
        perp = fetch_chart("trade", sym, start, end)
        spot = fetch_chart("spot", sym, start, end)
        df = pd.DataFrame({"fund": f,
                           "perp_open": perp["open"], "perp_close": perp["close"], "perp_vol": perp["volume"],
                           "spot_open": spot["open"], "spot_close": spot["close"]})
        df = df.asfreq("1h")
        gaps = int(df[["perp_open", "spot_open", "fund"]].isna().any(axis=1).sum())
        if gaps:
            issues.append(f"{sym}: {gaps} horas con hueco (no se rellenan; no se opera en ellas)")
        jumps = (df["spot_close"] / df["perp_close"] - 1).abs()
        if (jumps > 0.05).any():
            issues.append(f"{sym}: {int((jumps > 0.05).sum())} horas con perp/spot separados >5 % -> revisar")
        df.to_csv(path)
        frames[sym] = df
        time.sleep(0.2)
    return Panel(frames, f"kraken público (funding real + charts trade/spot), descargado {stamp:%Y-%m-%d %H:%M} UTC", issues)
