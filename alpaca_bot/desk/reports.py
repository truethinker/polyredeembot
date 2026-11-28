"""Informes: el mensaje de cada mañana, el informe de investigación y el de los domingos."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import numpy as np

from .config import REPORTS_DIR
from .research import LEDGER, ResearchOutcome, load_verdict


def ideas_tried_total() -> int:
    if not LEDGER.exists():
        return 0
    return sum(json.loads(line)["ideas_tried"] for line in LEDGER.read_text().splitlines() if line.strip())


def _pct(x) -> str:
    return "n/d" if x is None or (isinstance(x, float) and not np.isfinite(x)) else f"{x:.2%}"


def research_report(o: ResearchOutcome) -> str:
    t, s = o.train_stats, o.test_stats
    lines = [
        f"# Informe de investigación — [{o.status}]",
        f"**Ideas probadas en total (ledger): {o.ideas_tried_total}** (esta ejecución: {o.ideas_tried_this_run}). "
        "Con 100 pruebas, unas 5 'funcionan' por pura suerte.",
        "",
        f"- Datos: {o.data_source}, {o.data_range}. Train hasta {o.split_date} (70 %), test después (30 %).",
        f"- Parámetros elegidos en train: lookback={o.params.lookback}, entry_z={o.params.entry_z}, "
        f"exit_z={o.params.exit_z}, stop_z={o.params.stop_z}, max_hold={o.params.max_hold_days}d",
        "",
        "| | Train (ajuste) | Test (una vez) |", "|---|---|---|",
        f"| Operaciones | {t['trades']} | {s['trades']} |",
        f"| Media por operación (s/ equity) | {_pct(t['mean'])} | {_pct(s['mean'])} |",
        f"| t-stat | {t['tstat']:.2f} | {s['tstat']:.2f} |",
        f"| % ganadoras | {_pct(t.get('win_rate'))} | {_pct(s.get('win_rate'))} |",
        "",
        f"- Test: retorno total {_pct(o.test_equity_stats.get('total_return'))}, "
        f"CAGR {_pct(o.test_equity_stats.get('cagr'))}, máx. drawdown {_pct(o.test_equity_stats.get('max_drawdown'))}",
        f"- 1/4 Kelly (exposición bruta máx. por posición): {_pct(o.kelly_gross_cap)} del equity",
        "",
        "## Verificador",
    ]
    lines += ["[ACCEPTED] Todas las comprobaciones pasan."] if not o.reasons else \
        ["[REJECTED]"] + [f"- {r}" for r in o.reasons]
    if o.data_issues:
        lines += ["", "## Problemas de datos marcados"] + [f"- {i}" for i in o.data_issues[:30]]
    return "\n".join(lines)


def morning_message(rep: dict) -> str:
    v = load_verdict()
    eq, le = rep.get("equity"), rep.get("last_equity")
    lines = [
        f"DESK [{rep['mode']}{' / DRY-RUN' if rep['dry_run'] else ''}] — sesión {rep.get('session') or 'n/d'}",
        f"Ideas probadas (total): {ideas_tried_total()} · estrategia: {v['status'] if v else 'ninguna'}",
    ]
    if eq is not None:
        lines.append(f"Equity {eq:,.2f}$ (ayer {_pct(eq / le - 1) if le else 'n/d'})")
    if rep.get("open_positions"):
        lines.append("Posiciones abiertas:")
        for pid, p in rep["open_positions"].items():
            pl = sum(rep.get("unrealized", {}).get(s, 0.0) for s in p["shares"])
            lines.append(f"  - {pid} {'largo' if p['side'] > 0 else 'corto'} spread desde {p['entry_date']}: {pl:+,.2f}$")
    for k, title in (("exits", "Salidas"), ("orders", "Órdenes enviadas (apertura)"),
                     ("rejections", "Rechazadas por riesgo"), ("alerts", "ALERTAS")):
        if rep.get(k):
            lines.append(f"{title}:")
            lines += [f"  - {x}" for x in rep[k]]
    lines.append(f"Decisión que necesito de ti: {rep.get('decision_needed') or 'ninguna'}")
    return "\n".join(lines)


def weekly_report(state: dict) -> str:
    v = load_verdict()
    h = [t for t in state.get("history", []) if t.get("equity_at_entry")]
    if not v or not h:
        return "Informe semanal: aún no hay operaciones cerradas que comparar con el backtest."
    live = np.array([t["pnl_before_fees"] / t["equity_at_entry"] for t in h])
    bt_mean, bt_std = v["test_stats"]["mean"], v["test_stats"]["std"]
    half = 2 * bt_std / np.sqrt(len(live))
    inside = bt_mean - half <= live.mean() <= bt_mean + half
    fills = state.get("fills", [])
    slip = np.mean([f["slippage_bps"] for f in fills]) if fills else float("nan")
    return "\n".join([
        "# Informe semanal: real vs backtest",
        f"- Operaciones cerradas: {len(live)}; media real {live.mean():.3%} vs backtest {bt_mean:.3%} "
        f"(rango esperado ±{half:.3%})",
        f"- ¿Dentro del rango del backtest?: {'SÍ' if inside else 'NO -> no escalar, revisar'}",
        f"- Slippage medio vs precio de apertura que quería la señal: {slip:.1f} bps ({len(fills)} fills); "
        f"el backtest supone {os.environ.get('COST_BPS_PER_SIDE', '10')} bps por lado",
    ])


def save_and_notify(text: str, name: str) -> str:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORTS_DIR / f"{datetime.now(timezone.utc):%Y-%m-%d_%H%M}_{name}.md"
    path.write_text(text)
    print(text)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15)
        except Exception as e:  # noqa: BLE001
            print(f"[aviso] Telegram falló: {type(e).__name__}")
    return str(path)


def crypto_report(o: dict) -> str:
    t, s = o["train_stats"], o["test_stats"]
    p = o["params"]
    fx = o.get("train_funding_vs_costs") or {}
    lines = [
        f"# Funding carry en Kraken — [{o['status']}]",
        f"**Ideas probadas en total (ledger): {o['ideas_tried_total']}** (esta ejecución: {o['ideas_tried_this_run']}).",
        "",
        f"- Datos: {o['data_source']}; {o['symbols']} perpetuos con par spot; {o['data_range']}; test desde {o['split']}.",
        f"- Coste ida y vuelta estimado: {o['round_trip_cost']:.2%} del nocional (spot + perp, entrada + salida)",
        f"- Parámetros elegidos en train: media de {p['lookback_h']} h, entrar si > {p['entry_ann']:.0%} anual, "
        f"salir si < {p['exit_ann']:.0%}, stop {p['stop_pct']:.0%}, máx. {p['max_hold_days']} días",
        "",
        "| | Train (ajuste) | Test (una vez) |", "|---|---|---|",
        f"| Operaciones | {t['trades']} | {s['trades']} |",
        f"| Media por operación (s/ equity) | {_pct(t['mean'])} | {_pct(s['mean'])} |",
        f"| t-stat | {t['tstat']:.2f} | {s['tstat']:.2f} |",
        f"| % ganadoras | {_pct(t.get('win_rate'))} | {_pct(s.get('win_rate'))} |",
        "",
        f"- Train: funding cobrado {fx.get('funding', 0):,.0f}$, costes {fx.get('costs', 0):,.0f}$, "
        f"patas de precio {fx.get('price_legs', 0):+,.0f}$ (sobre 100.000$ iniciales)",
        f"- Test: retorno {_pct(o['test_equity_stats'].get('total_return'))}, "
        f"máx. drawdown {_pct(o['test_equity_stats'].get('max_drawdown'))}",
        "", "## Verificador",
    ]
    lines += ["[ACCEPTED] Todas las comprobaciones pasan."] if not o["reasons"] else ["[REJECTED]"] + [f"- {r}" for r in o["reasons"]]
    if o.get("data_issues"):
        lines += ["", f"## Problemas de datos marcados ({len(o['data_issues'])})"] + [f"- {i}" for i in o["data_issues"][:15]]
    return "\n".join(lines)
