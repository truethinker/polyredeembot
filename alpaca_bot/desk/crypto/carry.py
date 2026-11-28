"""Funding carry en Kraken: largo spot + corto perpetuo, mismo nocional (neutral a precio).

QUANT — la regla: cada 8 h, si la media del funding de las últimas `lookback_h` horas,
anualizada (por hora x 24 x 365), supera `entry_ann`, entrar; salir si baja de `exit_ann`,
si la operación pierde `stop_pct` del nocional o a los `max_hold_days`.
Quién paga: los largos apalancados del perpetuo pagan por su apalancamiento.
Qué lo mataría: que se acabe la demanda de apalancamiento (funding <= 0), un despegue
perp/spot, o un fallo del exchange (riesgo de contraparte: ambas patas en Kraken).

BACKTESTER — decide con datos hasta la barra N, ejecuta a la apertura de N+1, cobra funding
solo de horas estrictamente posteriores a la entrada y anteriores a la salida (conservador).
"""
from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from ..backtest import equity_stats, quarter_kelly_gross_cap, trade_stats
from ..config import RESEARCH_DIR, ResearchBar, RiskLimits
from ..risk import BookState, EntryIntent, RiskGate, size_position
from .kraken_data import Panel

LEDGER = RESEARCH_DIR / "ledger.jsonl"
VERDICT = RESEARCH_DIR / "crypto_verdict.json"
COLUMNS = ["symbol", "entry_time", "exit_time", "days", "notional", "gross_pnl", "funding", "costs", "pnl",
           "ret_equity", "ret_gross", "gross", "exit_reason"]


@dataclass(frozen=True)
class CarryParams:
    lookback_h: int = 72
    entry_ann: float = 0.20
    exit_ann: float = 0.05
    stop_pct: float = 0.03
    max_hold_days: int = 30
    min_daily_usd_vol: float = 2_000_000  # liquidez mínima del perpetuo (proxy; spot no tiene histórico)
    decide_every_h: int = 8


@dataclass(frozen=True)
class CarryCosts:
    # ESTIMACIÓN (tabla minorista base de Kraken; verificar en tu cuenta): taker spot 0,40 %, perp 0,05 %
    spot_fee: float = 0.0040
    perp_fee: float = 0.0005
    slippage: float = 0.0005  # por pata y lado

    @property
    def round_trip(self) -> float:
        return 2 * (self.spot_fee + self.perp_fee + 2 * self.slippage)


GRID = {"lookback_h": [24, 72, 168], "entry_ann": [0.10, 0.20, 0.40], "exit_ann": [0.0, 0.05]}


def signals(df: pd.DataFrame, p: CarryParams) -> pd.DataFrame:
    """Solo datos <= t: funding medio anualizado y volumen diario en $ de los 7 días previos."""
    ann = df["fund"].rolling(p.lookback_h, min_periods=p.lookback_h).mean() * 24 * 365
    usd_vol = (df["perp_vol"] * df["perp_close"]).rolling(168, min_periods=120).sum() / 7
    return pd.DataFrame({"ann": ann, "usd_vol": usd_vol})


@dataclass
class _Pos:
    sym: str
    qs: float
    qp: float
    es: float
    ep: float
    entry_i: int
    entry_t: pd.Timestamp
    notional: float
    equity_at_entry: float
    costs: float
    funding: float = 0.0


@dataclass
class CarryResult:
    trades: pd.DataFrame
    equity: pd.Series
    rejected: int = 0


def run_carry(panel: Panel, p: CarryParams, c: CarryCosts, limits: RiskLimits, trade_start=None, end=None,
              start_equity: float = 100_000.0, kelly_gross_cap: float | None = None) -> CarryResult:
    gate = RiskGate(limits)
    syms = sorted(panel.frames)
    idx = sorted(set().union(*[panel.frames[s].index for s in syms]))
    idx = pd.DatetimeIndex(idx)
    if end is not None:
        idx = idx[idx <= end]
    F = {s: panel.frames[s].reindex(idx) for s in syms}
    S = {s: signals(F[s], p) for s in syms}
    arr = {s: {k: F[s][k].to_numpy() for k in ("fund", "perp_open", "perp_close", "spot_open", "spot_close")}
           for s in syms}
    sig = {s: (S[s]["ann"].to_numpy(), S[s]["usd_vol"].to_numpy()) for s in syms}

    realized, pos, pending, trades, curve = 0.0, {}, [], [], []
    day_start_eq, peak, rejected = start_equity, start_equity, 0
    slip = c.slippage

    def unreal(q: _Pos, i: int) -> float:
        a = arr[q.sym]
        sc, pc = a["spot_close"][i], a["perp_close"][i]
        if np.isnan(sc) or np.isnan(pc):
            return np.nan
        return q.qs * (sc - q.es) + q.qp * (q.ep - pc) + q.funding - q.costs

    last_val: dict[str, float] = {}
    for i, t in enumerate(idx):
        # 1) ejecutar a la apertura de N+1
        still = []
        for kind, s, info in pending:
            a = arr[s]
            so, po = a["spot_open"][i], a["perp_open"][i]
            if np.isnan(so) or np.isnan(po):
                still.append((kind, s, info))  # hueco: se reintenta en la siguiente barra con datos
                continue
            if kind == "exit":
                q = pos.pop(s)
                xs, xp = so * (1 - slip), po * (1 + slip)
                cost = q.qs * xs * c.spot_fee + q.qp * xp * c.perp_fee
                gross = q.qs * (xs - q.es) + q.qp * (q.ep - xp)
                total_cost = q.costs + cost
                pnl = gross + q.funding - total_cost
                realized += pnl
                trades.append({"symbol": s, "entry_time": q.entry_t, "exit_time": t,
                               "days": (i - q.entry_i) / 24, "notional": q.notional, "gross_pnl": gross,
                               "funding": q.funding, "costs": total_cost, "pnl": pnl,
                               "ret_equity": pnl / q.equity_at_entry, "ret_gross": pnl / (2 * q.notional),
                               "gross": 2 * q.notional, "exit_reason": info["why"]})
            else:
                n = info["notional"]
                es, ep = so * (1 + slip), po * (1 - slip)
                qs, qp = n / es, n / ep
                cost = n * c.spot_fee + n * c.perp_fee
                pos[s] = _Pos(s, qs, qp, es, ep, i, t, n, info["equity"], cost)
        pending = still

        # 2) funding de horas posteriores a la entrada (el corto cobra si es positivo)
        for q in pos.values():
            a = arr[q.sym]
            if i > q.entry_i and not np.isnan(a["fund"][i]) and not np.isnan(a["perp_open"][i]):
                q.funding += q.qp * a["perp_open"][i] * a["fund"][i]

        # 3) valoración al cierre (si falta un precio, se usa la última valoración conocida)
        for s, q in pos.items():
            u = unreal(q, i)
            if not np.isnan(u):
                last_val[s] = u
        equity = start_equity + realized + sum(last_val.get(s, 0.0) for s in pos)
        curve.append(equity)
        peak = max(peak, equity)
        if t.hour == 0:
            day_start_eq = equity
        if i == len(idx) - 1:
            break

        # 4) decidir con datos hasta N
        pend_syms = {s for _, s, _ in pending}
        for s, q in pos.items():
            if s in pend_syms:
                continue
            ann = sig[s][0][i]
            u = last_val.get(s, 0.0)
            why = None
            if u <= -p.stop_pct * q.notional:
                why = "stop"
            elif (i - q.entry_i) >= p.max_hold_days * 24:
                why = "stop temporal"
            elif t.hour % p.decide_every_h == 0 and (np.isnan(ann) or ann < p.exit_ann):
                why = "funding bajo"
            if why:
                pending.append(("exit", s, {"why": why}))
        if t.hour % p.decide_every_h != 0 or (trade_start is not None and t < trade_start):
            continue
        book = BookState(equity=equity, last_equity=day_start_eq, peak_equity=peak,
                         open_clusters=[f"carry:{s}" for s in pos] + [f"carry:{s}" for k, s, _ in pending if k != "exit"],
                         gross_exposure=sum(2 * q.notional for q in pos.values()), kill_switch=False)
        cands = []
        for s in syms:
            if s in pos or s in pend_syms:
                continue
            ann, vol = sig[s][0][i], sig[s][1][i]
            if np.isfinite(ann) and ann >= p.entry_ann and np.isfinite(vol) and vol >= p.min_daily_usd_vol:
                cands.append((ann, s))
        for ann, s in sorted(cands, reverse=True):  # primero el funding más alto
            lpd = p.stop_pct + c.round_trip / 2
            n, risk, _ = size_position(equity, lpd, 1.0, limits, kelly_gross_cap)  # beta=1 -> bruto = 2n
            v = gate.check_entry(EntryIntent(s, f"carry:{s}", risk, 2 * n), book)
            if not v.ok:
                rejected += 1
                continue
            book.open_clusters.append(f"carry:{s}")
            book.gross_exposure += 2 * n
            pending.append(("entry", s, {"notional": n, "equity": equity}))

    last = len(idx) - 1
    for s, q in list(pos.items()):  # cerrar al final, marcado y con costes
        a = arr[s]
        sc = a["spot_close"][last] if not np.isnan(a["spot_close"][last]) else q.es
        pc = a["perp_close"][last] if not np.isnan(a["perp_close"][last]) else q.ep
        cost = q.qs * sc * c.spot_fee + q.qp * pc * c.perp_fee
        gross = q.qs * (sc - q.es) + q.qp * (q.ep - pc)
        pnl = gross + q.funding - q.costs - cost
        trades.append({"symbol": s, "entry_time": q.entry_t, "exit_time": idx[last], "days": (last - q.entry_i) / 24,
                       "notional": q.notional, "gross_pnl": gross, "funding": q.funding, "costs": q.costs + cost,
                       "pnl": pnl, "ret_equity": pnl / q.equity_at_entry, "ret_gross": pnl / (2 * q.notional),
                       "gross": 2 * q.notional, "exit_reason": "abierta al final (marcada)"})
    eq = pd.Series(curve, index=idx[:len(curve)], name="equity")
    return CarryResult(pd.DataFrame(trades, columns=COLUMNS), eq, rejected)


def _hash(df: pd.DataFrame) -> str:
    if not len(df):
        return "empty"
    num = df.select_dtypes("number").columns
    df = df.assign(**{k: df[k].round(8) for k in num})
    return hashlib.sha256(pd.util.hash_pandas_object(df, index=False).values.tobytes()).hexdigest()[:16]


def verify(panel, p, c, limits, split, last_seen, test, kelly, bar: ResearchBar) -> list[str]:
    fails = []
    rerun = run_carry(panel, p, c, limits, trade_start=split, kelly_gross_cap=kelly)
    if _hash(rerun.trades) != _hash(test.trades):
        fails.append("la re-ejecución no reproduce las operaciones (desk/crypto/carry.py:run_carry)")
    rng = np.random.default_rng(0)
    for s in list(panel.frames)[:10]:
        df = panel.frames[s]
        full = signals(df, p)
        for k in rng.integers(200, len(df) - 1, size=5):
            tr = signals(df.iloc[:k + 1], p).iloc[-1]
            if not np.allclose(full.iloc[k].to_numpy(), tr.to_numpy(), equal_nan=True):
                fails.append(f"{s}: la señal en la hora {k} cambia con datos futuros (desk/crypto/carry.py:signals)")
                break
    idx = test.equity.index
    cut_t = idx[int(len(idx) * 0.85)]
    cut = run_carry(panel, p, c, limits, trade_start=split, end=cut_t, kelly_gross_cap=kelly)
    lim = cut_t - pd.Timedelta(hours=2)
    a = test.trades[test.trades.exit_time < lim].reset_index(drop=True)
    b = cut.trades[cut.trades.exit_time < lim].reset_index(drop=True)
    if _hash(a) != _hash(b):
        fails.append("las operaciones pasadas cambian al añadir datos futuros (desk/crypto/carry.py:run_carry)")
    if len(test.trades) and (test.trades["costs"] <= 0).any():
        fails.append("hay operaciones sin costes (desk/crypto/carry.py:run_carry)")
    if last_seen >= split:
        fails.append("el ajuste vio datos del periodo de test (desk/crypto/carry.py:tune)")
    s = trade_stats(test.trades)
    if s["trades"] < bar.min_trades:
        fails.append(f"solo {s['trades']} operaciones fuera de muestra (< {bar.min_trades})")
    if not (np.isfinite(s["tstat"]) and s["tstat"] > bar.min_tstat):
        fails.append(f"t-stat fuera de muestra {s['tstat']:.2f} (<= {bar.min_tstat})")
    if kelly <= 0:
        fails.append("expectativa en train <= 0 tras costes: tamaño cero")
    return fails


def run_carry_research(panel: Panel, costs: CarryCosts | None = None, limits: RiskLimits | None = None,
                       bar: ResearchBar | None = None, save: bool = True) -> dict:
    c, limits, bar = costs or CarryCosts(), limits or RiskLimits(), bar or ResearchBar()
    idx = pd.DatetimeIndex(sorted(set().union(*[f.index for f in panel.frames.values()])))
    split = idx[int(len(idx) * bar.train_frac)]
    train_end = split - pd.Timedelta(hours=1)

    best, best_res, best_score = None, None, -np.inf
    combos = list(itertools.product(*GRID.values()))
    for lb, en, ex in combos:
        p = replace(CarryParams(), lookback_h=lb, entry_ann=en, exit_ann=ex)
        r = run_carry(panel, p, c, limits, end=train_end)
        st = trade_stats(r.trades)
        score = st["tstat"] if st["trades"] >= bar.min_train_trades and np.isfinite(st["tstat"]) else -np.inf
        if score > best_score:
            best, best_res, best_score = p, r, score
    if best is None:
        best = CarryParams()
        best_res = run_carry(panel, best, c, limits, end=train_end)
    last_seen = best_res.equity.index[-1]
    kelly = quarter_kelly_gross_cap(best_res.trades, limits.kelly_fraction)
    test = run_carry(panel, best, c, limits, trade_start=split, kelly_gross_cap=kelly)
    fails = verify(panel, best, c, limits, split, last_seen, test, kelly, bar)

    total = len(combos)
    if save and LEDGER.exists():
        total += sum(json.loads(x)["ideas_tried"] for x in LEDGER.read_text().splitlines() if x.strip())
    test_eq = test.equity.loc[split:]
    out = {
        "status": "ACCEPTED" if not fails else "REJECTED", "reasons": fails, "params": asdict(best),
        "costs": asdict(c), "round_trip_cost": c.round_trip, "kelly_gross_cap": kelly,
        "train_stats": trade_stats(best_res.trades), "test_stats": trade_stats(test.trades),
        "train_equity_stats": equity_stats(best_res.equity), "test_equity_stats": equity_stats(test_eq),
        "backtest_max_dd": max(equity_stats(best_res.equity).get("max_drawdown", 0),
                               equity_stats(test_eq).get("max_drawdown", 0)),
        "ideas_tried_this_run": len(combos), "ideas_tried_total": total, "symbols": len(panel.frames),
        "data_source": panel.source, "data_range": f"{idx[0]} -> {idx[-1]}", "split": str(split),
        "data_issues": panel.issues,
        "train_by_symbol": best_res.trades.groupby("symbol")["pnl"].agg(["count", "sum"]).sort_values("sum").round(2)
        .to_dict("index") if len(best_res.trades) else {},
        "train_funding_vs_costs": {"funding": float(best_res.trades["funding"].sum()),
                                   "costs": float(best_res.trades["costs"].sum()),
                                   "price_legs": float(best_res.trades["gross_pnl"].sum())} if len(best_res.trades) else {},
    }
    if save:
        RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with LEDGER.open("a") as f:
            f.write(json.dumps({"at": now, "ideas_tried": len(combos), "pairs": ["crypto_funding_carry"],
                                "status": out["status"], "source": panel.source}) + "\n")
        VERDICT.write_text(json.dumps({"at": now, **out}, indent=2, default=str))
    return out
