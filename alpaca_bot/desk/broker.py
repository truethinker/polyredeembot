"""Conexión con el broker. Única tarea: enviar y consultar órdenes.

Línea que nunca cruza: con ALPACA_PAPER=false se niega a arrancar si GO_LIVE no vale
exactamente "go live". Las claves solo se leen del entorno y nunca se registran en logs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from typing import Protocol

import pandas as pd

ET = "America/New_York"


class LiveTradingLocked(RuntimeError):
    pass


@dataclass
class Clock:
    now: pd.Timestamp       # hora de Nueva York
    is_open: bool
    next_open: pd.Timestamp


class Broker(Protocol):
    paper: bool

    def account(self) -> dict: ...
    def clock(self) -> Clock: ...
    def previous_session(self, before: date) -> date: ...
    def positions(self) -> dict[str, float]: ...
    def unrealized(self) -> dict[str, float]: ...
    def is_shortable(self, symbol: str) -> bool: ...
    def submit_opg(self, symbol: str, qty: int, side: str, client_order_id: str) -> dict: ...
    def order_by_client_id(self, client_order_id: str) -> dict | None: ...


def assert_live_allowed(paper: bool) -> None:
    if not paper and os.environ.get("GO_LIVE", "") != "go live":
        raise LiveTradingLocked("Dinero real bloqueado: falta GO_LIVE='go live' (lo decides tú, nadie más).")


class AlpacaBroker:
    def __init__(self, paper: bool = True):
        from alpaca.trading.client import TradingClient

        assert_live_allowed(paper)
        self.paper = paper
        from .config import alpaca_auth_kwargs

        self._c = TradingClient(**alpaca_auth_kwargs(), paper=paper)

    def account(self) -> dict:
        a = self._c.get_account()
        if a.trading_blocked or a.account_blocked:
            raise RuntimeError("Cuenta bloqueada por Alpaca")
        return {"equity": float(a.equity), "last_equity": float(a.last_equity), "cash": float(a.cash),
                "shorting_enabled": bool(a.shorting_enabled)}

    def clock(self) -> Clock:
        k = self._c.get_clock()
        return Clock(pd.Timestamp(k.timestamp).tz_convert(ET), bool(k.is_open), pd.Timestamp(k.next_open).tz_convert(ET))

    def previous_session(self, before: date) -> date:
        from alpaca.trading.requests import GetCalendarRequest

        cal = self._c.get_calendar(GetCalendarRequest(start=before - pd.Timedelta(days=10), end=before))
        days = [d.date for d in cal if d.date < before]
        return max(days)

    def positions(self) -> dict[str, float]:
        return {p.symbol: float(p.qty) for p in self._c.get_all_positions()}

    def unrealized(self) -> dict[str, float]:
        return {p.symbol: float(p.unrealized_pl) for p in self._c.get_all_positions()}

    def is_shortable(self, symbol: str) -> bool:
        a = self._c.get_asset(symbol)
        return bool(a.tradable and a.shortable and a.easy_to_borrow)

    def submit_opg(self, symbol: str, qty: int, side: str, client_order_id: str) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        o = self._c.submit_order(MarketOrderRequest(
            symbol=symbol, qty=qty, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.OPG, client_order_id=client_order_id))
        return {"id": str(o.id), "status": str(o.status.value if hasattr(o.status, "value") else o.status)}

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        try:
            o = self._c.get_order_by_client_id(client_order_id)
        except Exception:
            return None
        status = o.status.value if hasattr(o.status, "value") else str(o.status)
        filled_at = pd.Timestamp(o.filled_at).tz_convert(ET).date() if o.filled_at else None
        return {"status": status, "filled_qty": float(o.filled_qty or 0),
                "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None,
                "filled_date": filled_at}


def now_et() -> pd.Timestamp:
    return pd.Timestamp.now(tz=ET)
