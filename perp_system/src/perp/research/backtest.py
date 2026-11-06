"""Portfolio backtest of walk-forward model predictions on the minute engine.

All symbols share one cross-margin account and one timeline (PLAN.md 6A). Each
minute the strategy only sees predictions whose decision time equals that
bar's close; it ranks them and opens what the risk rules and the exchange
rules allow. Months are run back to back with the account carried over.

    python -m perp.research.backtest 2025-01 2025-12 --thr 0.002 --risk 0.005
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import numpy as np
import polars as pl

from perp import config
from perp.data.exchange_rules import load_rules
from perp.data.loader import load_minutes
from perp.research.evaluate import choose
from perp.research.labels import HOLD, SL_K, TP_M
from perp.research.model import POLICIES, PRED_DIR, _shift, _ym
from perp.sim.account import Account
from perp.sim.engine import Bars, Context, Engine, Order

MIN_MS = 60_000


@dataclass
class Params:
    thr: float = 0.002               # minimum predicted net return to trade
    risk: float = 0.005              # equity fraction lost if the stop is hit
    max_positions: int = 8
    max_symbol_notional: float = 5_000.0
    margin_ratio_open_cutoff: float = 0.18
    dd_half: float = 0.08            # drawdown ladder (PLAN 5.6)
    dd_quarter: float = 0.12
    dd_stop: float = 0.15
    compounding: str = "full"


class ModelStrategy:
    def __init__(self, preds: pl.DataFrame, rules, p: Params):
        self.p = p
        self.rules = rules
        self.by_time: dict[int, list[dict]] = {}
        for r in preds.filter(pl.col("pred") > p.thr).sort("pred", descending=True).iter_rows(named=True):
            self.by_time.setdefault(r["time"], []).append(r)

    def on_bar_close(self, i: int, bars: Bars, ctx: Context) -> list[Order]:
        cands = self.by_time.get(int(bars.times[i]) + MIN_MS)
        if not cands:
            return []
        p = self.p
        dd = ctx.drawdown
        if dd >= p.dd_stop:
            return []
        scale = 0.25 if dd >= p.dd_quarter else 0.5 if dd >= p.dd_half else 1.0
        acct = ctx.account
        if acct.positions and acct.margin_ratio(ctx.marks) >= p.margin_ratio_open_cutoff:
            return []
        open_now = len(acct.positions)
        out = []
        equity_for_risk = acct.margin_balance(ctx.marks)       # money in the futures account
        for c in cands:
            if open_now + len(out) >= p.max_positions:
                break
            s = c["symbol"]
            if s in acct.positions or any(o.symbol == s for o in out) or s not in self.rules:
                continue
            j = bars.symbols.index(s)
            px = bars.close[i, j]
            if not np.isfinite(px):
                continue
            a, b, q = POLICIES[c["pol"]]
            stop_dist = SL_K[a] * c["atr_60"]
            notional = min(equity_for_risk * p.risk * scale / (stop_dist / px), p.max_symbol_notional)
            step = self.rules[s].step_size
            qty = math.floor(notional / px / step) * step
            if qty <= 0:
                continue
            out.append(Order(s, c["side"] * qty, f"model_e{c['etype']}_p{c['pol']}", stop_dist=stop_dist,
                             tp_dist=TP_M[b] * stop_dist, max_hold_min=int(HOLD[q])))
        return out


def run(first: str, last: str, p: Params, verbose: bool = True) -> dict:
    rules = load_rules()
    universe = pl.read_parquet(config.DATA_DIR / "universe.parquet")
    acct = Account(rules=rules, wallet=config.INITIAL_EQUITY)
    engine: Engine | None = None
    y, m = _ym(first)
    y2, m2 = _ym(last)
    while (y, m) <= (y2, m2):
        f = PRED_DIR / f"{y:04d}-{m:02d}.parquet"
        preds = choose(pl.read_parquet(f))
        start = int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ny, nm = _shift(y, m, 1)
        end = min(int(datetime(ny, nm, 1, tzinfo=timezone.utc).timestamp() * 1000), config.SEALED_FROM_MS)
        syms = set(universe.filter((pl.col("day_ms") >= start) & (pl.col("day_ms") < end))["symbol"].to_list())
        syms |= set(acct.positions)
        bars = load_minutes(sorted(syms), start, end)
        strat = ModelStrategy(preds, rules, p)
        if engine is None:
            engine = Engine(acct, strat, compounding=p.compounding)
        else:
            engine.strategy = strat
        engine.run(bars)
        if verbose:
            e = engine.curve[-1]
            print(f"{y:04d}-{m:02d} equity={e.equity:,.2f} trades={len(engine.trades)} "
                  f"liquidated={acct.liquidated}", flush=True)
        if acct.liquidated:
            break
        y, m = ny, nm
    return summarize(engine, p)


def summarize(engine: Engine, p: Params) -> dict:
    eq = np.array([e.equity for e in engine.curve])
    peak = np.maximum.accumulate(eq)
    dd = 1 - eq / peak
    tr = pl.DataFrame(engine.trades) if engine.trades else pl.DataFrame()
    eq0 = config.INITIAL_EQUITY
    out = {"params": asdict(p), "final_equity": round(float(eq[-1]), 2), "return_%": round((eq[-1] / eq0 - 1) * 100, 2),
           "max_drawdown_%": round(float(dd.max()) * 100, 2), "trades": len(engine.trades),
           "liquidated": engine.acct.liquidated, "fees": round(engine.acct.fees_paid, 2),
           "funding": round(engine.acct.funding_paid, 2), "withdrawn": round(engine.acct.withdrawn, 2),
           "rejections": engine.rejections}
    if len(tr):
        net = tr["net"].to_numpy()
        out.update({"win_%": round(float((net > 0).mean() * 100), 1),
                    "profit_factor": round(float(net[net > 0].sum() / max(-net[net < 0].sum(), 1e-9)), 3),
                    "worst_trade": round(float(net.min()), 2), "best_trade": round(float(net.max()), 2),
                    "median_hold_min": float(((tr["close_time"] - tr["open_time"]) / MIN_MS).median()),
                    "exit_reasons": dict(tr.group_by("exit_reason").len().iter_rows())})
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("first")
    ap.add_argument("last")
    for k, v in asdict(Params()).items():
        ap.add_argument(f"--{k.replace('_', '-')}", type=type(v), default=v)
    a = ap.parse_args()
    params = Params(**{k: getattr(a, k) for k in asdict(Params())})
    print(json.dumps(run(a.first, a.last, params), indent=1))
