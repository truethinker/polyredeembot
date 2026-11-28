"""Línea de comandos del desk.

  python -m desk research            # descarga datos de Alpaca, ajusta 70 %, prueba 30 %, verifica
  python -m desk research --csv f    # igual, con un CSV propio (date,symbol,open,close)
  python -m desk demo                # todo el pipeline con datos SINTÉTICOS (solo fontanería)
  python -m desk run [--dry-run]     # ciclo diario antes de la apertura (paper por defecto)
  python -m desk weekly              # informe de los domingos: real vs backtest
  python -m desk crypto-research     # funding carry en Kraken (datos públicos, sin claves)
"""
from __future__ import annotations

import argparse
import json
import sys

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_a, **_k):
        return False


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    from .config import PAIRS, RuntimeConfig
    from .data import fetch_alpaca_daily, load_csv, synthetic_prices
    from .reports import morning_message, research_report, save_and_notify, weekly_report

    ap = argparse.ArgumentParser(prog="desk")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("research")
    r.add_argument("--csv")
    sub.add_parser("demo")
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("weekly")
    sub.add_parser("trend-research")
    cr = sub.add_parser("crypto-research")
    cr.add_argument("--limit", type=int, default=0, help="solo los N primeros perpetuos (pruebas)")
    args = ap.parse_args(argv)
    cfg = RuntimeConfig()
    symbols = sorted({s for p in PAIRS for s in (p.a, p.b)})

    if args.cmd in ("research", "demo"):
        from .research import run_research

        if args.cmd == "demo":
            prices = synthetic_prices([s for p in PAIRS for s in (p.a, p.b)])
            out = run_research(prices, PAIRS, save=False)
            text = "> DATOS SINTÉTICOS: esto solo prueba que el código funciona. NO es evidencia de nada.\n\n" \
                   + research_report(out)
            save_and_notify(text, "demo")
            return 0
        prices = load_csv(args.csv) if args.csv else fetch_alpaca_daily(symbols, cfg.history_start, feed=cfg.data_feed)
        out = run_research(prices, PAIRS)
        save_and_notify(research_report(out), "research")
        return 0 if out.status == "ACCEPTED" else 2

    if args.cmd == "run":
        from .broker import AlpacaBroker
        from .live import run_once

        broker = AlpacaBroker(paper=cfg.paper)
        rep = run_once(broker, lambda syms, start: fetch_alpaca_daily(syms, start, feed=cfg.data_feed, use_cache=False),
                       PAIRS, dry_run=args.dry_run, cfg=cfg)
        save_and_notify(morning_message(rep), "morning")
        return 1 if rep["alerts"] and rep.get("decision_needed") else 0

    if args.cmd == "trend-research":
        from .trend import CASH, UNIVERSE, run_trend_research

        prices = fetch_alpaca_daily(UNIVERSE + [CASH], cfg.history_start, feed=cfg.data_feed)
        out = run_trend_research(prices)
        print(json.dumps(out, indent=2, default=str))
        return 0 if out["status"] == "ACCEPTED" else 2

    if args.cmd == "crypto-research":
        from .crypto.carry import run_carry_research
        from .crypto.kraken_data import build_panel, crypto_perps_with_spot
        from .reports import crypto_report

        uni = crypto_perps_with_spot()
        if args.limit:
            uni = uni[:args.limit]
        panel = build_panel(uni)
        out = run_carry_research(panel, save=not args.limit)
        save_and_notify(crypto_report(out), "crypto_research")
        return 0 if out["status"] == "ACCEPTED" else 2

    if args.cmd == "weekly":
        from .live import load_state

        save_and_notify(weekly_report(load_state()), "weekly")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
