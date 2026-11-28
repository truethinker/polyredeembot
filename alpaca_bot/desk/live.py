"""Ejecución diaria (paper o real). Pensado para correr una vez antes de la apertura de NY.

Orden del día: comprobar estrategia verificada -> reloj -> datos frescos -> conciliar
órdenes y posiciones -> decidir con el cierre de ayer -> risk gate -> órdenes OPG
(se ejecutan en la subasta de apertura = barra N+1, igual que en el backtest) -> informe.
Cualquier cosa rara = no se opera y se avisa.
"""
from __future__ import annotations

import json
import math
from typing import Callable

import pandas as pd

from .broker import Broker
from .config import STATE_DIR, CostModel, Pair, PAIRS, RiskLimits, RuntimeConfig, StrategyParams
from .data import Prices, check_freshness
from .research import load_verdict
from .risk import BookState, EntryIntent, RiskGate, size_position
from .strategy import ENTER_LONG, ENTER_SHORT, EXIT, decide, loss_per_dollar_at_stop, spread_stats

STATE_FILE = STATE_DIR / "desk_state.json"
FINAL = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"positions": {}, "pending": [], "peak_equity": None, "history": [], "fills": []}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


def _reconcile(state: dict, broker: Broker, prices: Prices | None, rep: dict) -> bool:
    """Aplica los fills de ayer al estado y compara con el broker. False = no operar hoy."""
    ok = True
    by_intent: dict[str, list[dict]] = {}
    for leg in state["pending"]:
        info = broker.order_by_client_id(leg["client_order_id"]) or {"status": "missing"}
        leg.update(info)
        by_intent.setdefault(leg["intent"], []).append(leg)
        if info["status"] not in FINAL:
            rep["alerts"].append(f"Orden {leg['client_order_id']} en estado '{info['status']}'")
            ok = False
        if info.get("filled_avg_price") and prices is not None and info.get("filled_date") is not None:
            d = pd.Timestamp(info["filled_date"])
            if d in prices.open.index:
                want = float(prices.open.loc[d, leg["symbol"]])
                slip = (info["filled_avg_price"] / want - 1) * 1e4 * (1 if leg["side"] == "buy" else -1)
                state["fills"].append({"date": str(d.date()), "symbol": leg["symbol"], "side": leg["side"],
                                       "fill": info["filled_avg_price"], "open": want, "slippage_bps": round(slip, 2)})

    for intent, legs in by_intent.items():
        kind, pair_id = legs[0]["kind"], legs[0]["pair"]
        full = all(l.get("status") == "filled" and abs(l.get("filled_qty", 0) - l["qty"]) < 1e-9 for l in legs)
        if not full:
            if any(l.get("filled_qty", 0) > 0 for l in legs):
                rep["alerts"].append(f"{pair_id}: {kind} ejecutado a medias (pata coja). Revisión manual.")
                ok = False
            else:
                rep["alerts"].append(f"{pair_id}: {kind} no se ejecutó ({[l.get('status') for l in legs]}).")
            continue
        signed = {l["symbol"]: l["filled_qty"] * (1 if l["side"] == "buy" else -1) for l in legs}
        px = {l["symbol"]: l["filled_avg_price"] for l in legs}
        if kind == "entry":
            meta = legs[0]["meta"]
            state["positions"][pair_id] = {**meta, "shares": signed, "entry_px": px,
                                           "entry_date": str(legs[0]["filled_date"])}
        else:
            pos = state["positions"].pop(pair_id, None)
            if pos:
                pnl = sum(pos["shares"][s] * (px[s] - pos["entry_px"][s]) for s in pos["shares"])
                gross = sum(abs(pos["shares"][s] * pos["entry_px"][s]) for s in pos["shares"])
                state["history"].append({"pair": pair_id, "side": pos["side"], "entry_date": pos["entry_date"],
                                         "exit_date": str(legs[0]["filled_date"]), "pnl_before_fees": pnl,
                                         "ret_gross": pnl / gross if gross else 0.0,
                                         "equity_at_entry": pos.get("equity_at_entry")})
    state["pending"] = []

    expected: dict[str, float] = {}
    for pos in state["positions"].values():
        for s, q in pos["shares"].items():
            expected[s] = expected.get(s, 0) + q
    actual = broker.positions()
    for s in set(expected) | set(actual):
        if abs(expected.get(s, 0) - actual.get(s, 0)) > 1e-6:
            rep["alerts"].append(f"Descuadre en {s}: el desk espera {expected.get(s, 0)}, broker tiene {actual.get(s, 0)}")
            ok = False
    return ok


def run_once(broker: Broker, fetch_prices: Callable[[list[str], str], Prices], pairs: tuple[Pair, ...] = PAIRS,
             dry_run: bool = False, cfg: RuntimeConfig | None = None, limits: RiskLimits | None = None,
             costs: CostModel | None = None) -> dict:
    cfg, limits, costs = cfg or RuntimeConfig(), limits or RiskLimits(), costs or CostModel()
    gate = RiskGate(limits)
    rep = {"mode": "PAPER" if broker.paper else "REAL", "dry_run": dry_run, "orders": [], "rejections": [],
           "exits": [], "alerts": [], "decision_needed": None, "data_issues": [], "session": None}

    verdict = load_verdict()
    accepted = bool(verdict and verdict["status"] == "ACCEPTED" and set(verdict["pairs"]) == {p.id for p in pairs})
    if not accepted:
        if not (broker.paper and cfg.allow_unverified_paper):
            rep["alerts"].append("No hay estrategia [ACCEPTED] para este universo: el desk no abre posiciones.")
            rep["decision_needed"] = "Ninguna estrategia ha pasado el verificador. ¿Probamos otra idea?"
            return rep
        rep["alerts"].append("PRUEBA DE FONTANERÍA: estrategia NO verificada, solo paper. No es evidencia de nada.")
    params = StrategyParams(**verdict["params"]) if verdict else StrategyParams()
    kelly = verdict["kelly_gross_cap"] if accepted else None
    bt_dd = verdict["backtest_max_dd"] if accepted else None

    clock = broker.clock()
    if clock.is_open:
        rep["alerts"].append("Mercado abierto: la ventana de órdenes de apertura ya pasó. Hoy no se opera.")
        return rep
    mins = (clock.next_open - clock.now).total_seconds() / 60
    if not (3 <= mins <= 14 * 60):
        rep["alerts"].append(f"Fuera de ventana OPG ({mins:.0f} min para la apertura). Hoy no se opera.")
        return rep
    session = clock.next_open.date()
    rep["session"] = str(session)
    expected_last = pd.Timestamp(broker.previous_session(session))

    symbols = sorted({s for p in pairs for s in (p.a, p.b)})
    start = (expected_last - pd.Timedelta(days=int(params.lookback * 2 + 40))).date().isoformat()
    prices, feed_ok = None, True
    try:
        prices = fetch_prices(symbols, start)
        rep["data_issues"] = prices.issues
        stale = check_freshness(prices, expected_last)
        if stale:
            rep["alerts"].append(stale)
            feed_ok = False
    except Exception as e:  # noqa: BLE001
        rep["alerts"].append(f"FEED CAÍDO: {type(e).__name__}: {e}")
        feed_ok = False

    state = load_state()
    books_ok = _reconcile(state, broker, prices, rep)
    acct = broker.account()
    state["peak_equity"] = max(state.get("peak_equity") or acct["equity"], acct["equity"])
    rep["equity"], rep["last_equity"] = acct["equity"], acct["last_equity"]
    rep["open_positions"] = dict(state["positions"])
    rep["unrealized"] = broker.unrealized()

    if not feed_ok or not books_ok:
        rep["decision_needed"] = "Algo no cuadra (ver alertas). El desk no ha operado hoy hasta que lo revises."
        if not dry_run:
            save_state(state)
        return rep

    last_close = prices.close.iloc[-1]
    book = BookState(equity=acct["equity"], last_equity=acct["last_equity"], peak_equity=state["peak_equity"],
                     open_clusters=[p["cluster"] for p in state["positions"].values()],
                     gross_exposure=sum(abs(q) * last_close[s] for p in state["positions"].values()
                                        for s, q in p["shares"].items()),
                     feed_ok=True, backtest_max_dd=bt_dd)
    halted = gate.halted(book)
    if halted:
        rep["alerts"] += [f"Sin entradas nuevas: {h}" for h in halted]
        if any("ESTRATEGIA PARADA" in h for h in halted):
            rep["decision_needed"] = "La estrategia ha superado 1,5x su peor drawdown del backtest. ¿La apagamos?"

    new_pending: list[dict] = []
    idx = prices.dates
    for pair in pairs:
        st = spread_stats(prices.close[pair.a], prices.close[pair.b], params.lookback).iloc[-1]
        z, beta, sigma = float(st.z), float(st.beta), float(st.sigma)
        pa, pb = float(last_close[pair.a]), float(last_close[pair.b])
        pos = state["positions"].get(pair.id)
        if pos:
            held = int((idx > pd.Timestamp(pos["entry_date"])).sum())
            dec = decide(pos["side"], z, beta, held, params)
            if dec.action == EXIT:
                legs = [(s, -q) for s, q in pos["shares"].items() if q]
                rep["exits"].append(f"{pair.id}: {dec.reason}")
                new_pending += _legs("exit", pair, session, legs, {})
            continue
        dec = decide(0, z, beta, 0, params)
        if dec.action not in (ENTER_LONG, ENTER_SHORT):
            continue
        side = 1 if dec.action == ENTER_LONG else -1
        lpd = loss_per_dollar_at_stop(z, sigma, beta, params, costs.bps_per_side)
        na, _, _ = size_position(acct["equity"], lpd, beta, limits, kelly)
        qa, qb = math.floor(na / pa), math.floor(abs(beta) * na / pb)
        if qa < 1 or qb < 1:
            rep["rejections"].append(f"{pair.id} {dec.reason}: tamaño < 1 acción por pata")
            continue
        risk = lpd * qa * pa
        gross = qa * pa + qb * pb
        short_sym = pair.a if side < 0 else pair.b
        if not broker.is_shortable(short_sym):
            rep["rejections"].append(f"{pair.id}: {short_sym} no es easy-to-borrow")
            continue
        v = gate.check_entry(EntryIntent(pair.id, pair.cluster, risk, gross), book)
        if not v.ok:
            rep["rejections"].append(f"{pair.id} {dec.reason}: " + "; ".join(v.reasons))
            continue
        book.open_clusters.append(pair.cluster)
        book.gross_exposure += gross
        legs = [(pair.a, side * qa), (pair.b, -side * qb)]
        meta = {"side": side, "beta": beta, "cluster": pair.cluster, "z_entry": z, "sigma": sigma,
                "risk_dollars": risk, "equity_at_entry": acct["equity"]}
        new_pending += _legs("entry", pair, session, legs, meta)

    for leg in new_pending:
        rep["orders"].append(f"{leg['side'].upper()} {leg['qty']} {leg['symbol']} (OPG) [{leg['kind']} {leg['pair']}]")
        if dry_run:
            continue
        try:
            leg["broker"] = broker.submit_opg(leg["symbol"], leg["qty"], leg["side"], leg["client_order_id"])
        except Exception as e:  # noqa: BLE001
            rep["alerts"].append(f"Orden rechazada {leg['client_order_id']}: {e}")
    if not dry_run:
        state["pending"] = new_pending
        save_state(state)
    return rep


def _legs(kind: str, pair: Pair, session, legs: list[tuple[str, float]], meta: dict) -> list[dict]:
    intent = f"desk-{session}-{pair.id}-{kind}"
    return [{"intent": intent, "kind": kind, "pair": pair.id, "symbol": s, "qty": int(abs(q)),
             "side": "buy" if q > 0 else "sell", "client_order_id": f"{intent}-{s}", "meta": meta}
            for s, q in legs]
