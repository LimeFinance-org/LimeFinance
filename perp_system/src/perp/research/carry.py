"""Funding-carry portfolio (research iteration 5) on the minute engine.

Signal (daily, causal): mean funding over the last L days, ranked across the
point-in-time universe. Long the lowest `frac`, short the highest `frac`,
inverse-volatility weights, 0.5 gross per side. Capital is split into `every`
tranches; tranche k rebalances on days where (day_index + k) % every == 0, so
the book is the average of all phases (no lucky rebalance day).

Execution: target weights decided from data up to day d's close are traded at
the first minute of day d+1 (engine fills at next open). Funding, fees,
slippage, cross margin and the 20,000 USDT cap come from the engine.

    python -m perp.research.carry 2024-01 2025-12 --gross 1.5
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

import numpy as np
import polars as pl

from perp import config
from perp.data.exchange_rules import load_rules
from perp.data.loader import load_minutes
from perp.research.backtest import summarize
from perp.research.daily_study import funding_panel
from perp.research.model import _shift, _ym
from perp.research.xs_daily import lagdiff, roll_mean
from perp.sim.account import Account
from perp.sim.engine import Bars, Context, Engine, Order, SlippageModel
from perp.universe import load_daily

MIN_MS = 60_000
DAY_MS = 86_400_000


@dataclass
class CarryParams:
    lookback: int = 14
    frac: float = 0.3
    every: int = 7
    inv_vol: bool = True
    gross: float = 1.0             # total notional / equity
    rebalance_band: float = 0.2    # skip trades smaller than this fraction of the target
    compounding: str = "full"
    end_day: str = "2025-12-31"    # last decision day available to the signal
    slip_mult: float = 1.0         # stress test: multiply every slippage component
    record_every: int = 1          # equity/drawdown sampled every N minutes


def target_weights(p: CarryParams):
    """Weights decided at the close of each day (rows = days), data <= that day only."""
    d = load_daily().with_columns(day=pl.from_epoch("day_ms", "ms").dt.date())
    d = d.filter(pl.col("day") <= pl.lit(p.end_day).str.to_date())
    u = pl.read_parquet(config.DATA_DIR / "universe.parquet").select("symbol", "day", pl.lit(True).alias("m"))
    close = d.pivot(on="symbol", index="day", values="close").sort("day")
    days = close["day"].to_list()
    syms = [c for c in close.columns if c != "day"]
    C = close.select(syms).to_numpy().astype(float)
    upiv = pl.DataFrame({"day": days}).join(u.pivot(on="symbol", index="day", values="m"), on="day", how="left")
    mem = np.column_stack([upiv[s].fill_null(False).to_numpy() if s in upiv.columns else np.zeros(len(days), bool)
                           for s in syms]).astype(bool)
    # symbols whose official leverage brackets do not allow 20x are not tradable under the rules
    rules = load_rules()
    lev_ok = np.array([s in rules and rules[s].tiers[0].max_leverage >= config.LEVERAGE for s in syms])
    mem &= lev_ok[None, :]
    F = funding_panel(close["day"], syms)
    vol = np.sqrt(roll_mean(lagdiff(np.log(C), 1) ** 2, 20))
    sig = roll_mean(F, p.lookback)
    D, S = C.shape
    tranches = np.zeros((p.every, S))
    W = np.zeros((D, S))
    for di in range(D):
        # the universe row for day di applies to decisions during day di; the decision
        # at di's close is executed on di+1, so use di+1 membership when known
        m_next = mem[di + 1] if di + 1 < D else mem[di]
        for k in range(p.every):
            if (di + k) % p.every:
                continue
            ok = m_next & np.isfinite(sig[di]) & np.isfinite(vol[di]) & (vol[di] > 0) & np.isfinite(C[di])
            n = ok.sum()
            tranches[k] = 0.0
            if n < 20:
                continue
            kk = max(1, int(n * p.frac))
            idx = np.flatnonzero(ok)
            o = idx[np.argsort(sig[di, idx])]
            lo, hi = o[:kk], o[-kk:]
            wl = 1 / vol[di, lo] if p.inv_vol else np.ones(kk)
            ws = 1 / vol[di, hi] if p.inv_vol else np.ones(kk)
            tranches[k, lo] = 0.5 * wl / wl.sum()
            tranches[k, hi] = -0.5 * ws / ws.sum()
        # drop symbols that leave the universe immediately
        W[di] = tranches.mean(0) * m_next
    return days, syms, W


class CarryStrategy:
    def __init__(self, days, syms, W, rules, p: CarryParams):
        self.p = p
        self.rules = rules
        self.syms = syms
        self.W = W
        # decision of day d is executed in the first minute of day d+1:
        # the engine calls on_bar_close for the 23:59 bar of day d, orders fill at 00:00 of d+1
        self.row_by_close = {int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000) + DAY_MS: i
                             for i, d in enumerate(days)}

    def on_bar_close(self, i: int, bars: Bars, ctx: Context) -> list[Order]:
        close_ms = int(bars.times[i]) + MIN_MS
        row = self.row_by_close.get(close_ms)
        if row is None:
            return []
        acct = ctx.account
        equity = acct.margin_balance(ctx.marks)
        w = self.W[row]
        targets = {self.syms[j]: w[j] for j in np.flatnonzero(w)}
        orders = []
        for s in set(targets) | set(acct.positions):
            if s not in self.rules or s not in bars.symbols:
                continue
            j = bars.symbols.index(s)
            px = bars.close[i, j]
            if not np.isfinite(px):
                continue
            tgt_qty = targets.get(s, 0.0) * self.p.gross * equity / px
            cur = acct.positions[s].qty if s in acct.positions else 0.0
            delta = tgt_qty - cur
            if tgt_qty != 0 and abs(delta) < self.p.rebalance_band * abs(tgt_qty):
                continue
            step = self.rules[s].step_size
            q = math.copysign(math.floor(abs(delta) / step) * step, delta)
            if q == 0:
                continue
            reduce = cur != 0 and (cur > 0) != (q > 0) and abs(q) <= abs(cur)
            orders.append(Order(s, q, "carry_rebalance", reduce_only=reduce))
        # reductions first so freed margin is available for new positions
        orders.sort(key=lambda o: not o.reduce_only)
        return orders


def run(first: str, last: str, p: CarryParams, verbose=True, start_ms: int = 0) -> dict:
    rules = load_rules()
    days, syms, W = target_weights(p)
    universe = pl.read_parquet(config.DATA_DIR / "universe.parquet")
    acct = Account(rules=rules, wallet=config.INITIAL_EQUITY)
    strat = CarryStrategy(days, syms, W, rules, p)
    base = SlippageModel()
    slip = SlippageModel(base.base_bps * p.slip_mult, base.impact_k * p.slip_mult, base.stop_extra_bps * p.slip_mult)
    engine = Engine(acct, strat, slippage=slip, compounding=p.compounding, record_every=p.record_every)
    y, m = _ym(first)
    y2, m2 = _ym(last)
    monthly = []
    while (y, m) <= (y2, m2):
        start = max(int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000), start_ms)
        ny, nm = _shift(y, m, 1)
        import os
        unlocked = os.environ.get(config.HOLDOUT_UNLOCK_ENV) == "1"
        limit = config._ms(config.HOLDOUT_END) + DAY_MS if unlocked else config.SEALED_FROM_MS
        end = min(int(datetime(ny, nm, 1, tzinfo=timezone.utc).timestamp() * 1000), limit)
        if start >= end:
            y, m = ny, nm
            continue
        held = set(syms[j] for j in np.flatnonzero(np.abs(W[[i for i, d in enumerate(days)
                                                              if start - DAY_MS <= datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000 < end]]).sum(0)))
        syms_m = sorted((held | set(acct.positions)) & set(rules))
        bars = load_minutes(syms_m, start, end)
        engine.run(bars)
        e = engine.curve[-1]
        monthly.append((f"{y:04d}-{m:02d}", round(e.equity, 2)))
        if verbose:
            print(f"{y:04d}-{m:02d} equity={e.equity:,.2f} notional={e.notional:,.0f} positions={len(acct.positions)} "
                  f"fees={acct.fees_paid:,.2f} funding_paid={acct.funding_paid:,.2f} rej={engine.rejections}", flush=True)
        if acct.liquidated:
            break
        y, m = ny, nm
    out = summarize(engine, p)
    out["monthly_equity"] = monthly
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("first")
    ap.add_argument("last")
    for k, v in asdict(CarryParams()).items():
        ap.add_argument(f"--{k.replace('_', '-')}", type=(lambda x: x.lower() == "true") if isinstance(v, bool) else type(v), default=v)
    a = ap.parse_args()
    params = CarryParams(**{k: getattr(a, k) for k in asdict(CarryParams())})
    res = run(a.first, a.last, params)
    res.pop("monthly_equity")
    print(json.dumps(res, indent=1, default=str))
