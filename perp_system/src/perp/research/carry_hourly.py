"""Research iteration 8: hourly funding carry on the minute engine.

Target weights (perp.research.hourly_xs, causal): rank by 14-day mean funding
among the 150 most liquid symbols that are in that day's universe; long the
lowest 20%, short the highest 20%, inverse 24h-vol weights, average of the last
`hold` hourly portfolios. At every hour close the strategy moves positions
toward target, but only when the gap is >= max(min_trade, band x |target|),
so a small account does not spray sub-minimum orders.

    python -m perp.research.carry_hourly 2024-01 2025-12 --gross 2.0
"""
from __future__ import annotations

import argparse
import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import numpy as np
import polars as pl

from perp import config
from perp.data.exchange_rules import load_rules
from perp.data.loader import load_minutes
from perp.research import hourly_xs as hx
from perp.research import metrics_study as ms
from perp.research.backtest import summarize
from perp.research.model import _shift, _ym
from perp.sim.account import Account
from perp.sim.engine import Bars, Context, Engine, Order, SlippageModel

MIN_MS = 60_000
H_MS = 3_600_000
DAY_MS = 86_400_000


@dataclass
class HCParams:
    gross: float = 1.0
    frac: float = 0.2
    hold: int = 24
    band: float = 0.25
    min_trade: float = 6.0
    compounding: str = "full"
    slip_mult: float = 1.0
    record_every: int = 5


def target_table(first_day: str, last_day: str, p: HCParams) -> pl.DataFrame:
    ms.DEV_FIRST, ms.DEV_LAST = first_day, last_day
    syms = [s.strip() for s in (config.DATA_DIR / "metrics_symbols.txt").read_text().split()]
    rules = load_rules()
    syms = [s for s in syms if s in rules and rules[s].tiers[0].max_leverage >= config.LEVERAGE]
    df = ms.panel(syms).with_columns(fwd_1=pl.lit(0.0))
    df = df.with_columns(vol_24=pl.col("ret_1").rolling_std(24).over("symbol"))
    hours, syms, M = hx.matrices(df, ["ret_24", "vol_24"])
    F = hx.funding_hourly(hours, syms)
    cs = np.cumsum(F, 0)
    w = 24 * 14
    f14 = np.full_like(F, np.nan)
    f14[w:] = (cs[w:] - cs[:-w]) / 14
    score = -hx.xrank(np.where(np.isfinite(M["ret_24"]), f14, np.nan))
    T, S = score.shape
    inst = np.zeros((T, S))
    vol = M["vol_24"]
    for t in range(T):
        ok = np.isfinite(score[t]) & np.isfinite(vol[t]) & (vol[t] > 0)
        n = ok.sum()
        if n < 20:
            continue
        k = max(1, int(n * p.frac))
        idx = np.flatnonzero(ok)
        o = idx[np.argsort(score[t, idx])]
        lo, hi = o[:k], o[-k:]
        inst[t, hi] = 0.5 * (1 / vol[t, hi]) / (1 / vol[t, hi]).sum()
        inst[t, lo] = -0.5 * (1 / vol[t, lo]) / (1 / vol[t, lo]).sum()
    c = np.cumsum(inst, 0)
    W = c.copy()
    W[p.hold:] -= c[:-p.hold]
    W /= p.hold
    rows = [(int(hours[t]), syms[j], float(W[t, j])) for t in range(T) for j in np.flatnonzero(W[t])]
    return pl.DataFrame(rows, schema=["hour", "symbol", "w"], orient="row")


class HourlyCarry:
    def __init__(self, table: pl.DataFrame, rules, p: HCParams):
        self.p = p
        self.rules = rules
        self.by_close: dict[int, dict[str, float]] = {}
        for h, s, w in table.iter_rows():
            # weights for hour h use data up to the close of hour h -> act at h + 1h
            self.by_close.setdefault(h + H_MS, {})[s] = w

    def on_bar_close(self, i: int, bars: Bars, ctx: Context) -> list[Order]:
        tgt = self.by_close.get(int(bars.times[i]) + MIN_MS)
        if tgt is None:
            return []
        acct = ctx.account
        equity = acct.margin_balance(ctx.marks)
        out = []
        for s in set(tgt) | set(acct.positions):
            if s not in bars.symbols or s not in self.rules:
                continue
            j = bars.symbols.index(s)
            px = bars.close[i, j]
            if not np.isfinite(px):
                continue
            target_n = tgt.get(s, 0.0) * self.p.gross * equity
            cur_n = acct.positions[s].qty * px if s in acct.positions else 0.0
            gap = target_n - cur_n
            if target_n == 0 and cur_n != 0:
                pass                                   # always close names that left the book
            elif abs(gap) < max(self.p.min_trade, self.p.band * abs(target_n)):
                continue
            step = self.rules[s].step_size
            q = math.copysign(math.floor(abs(gap) / px / step) * step, gap)
            if q == 0:
                continue
            reduce = cur_n != 0 and (cur_n > 0) != (q > 0) and abs(q * px) <= abs(cur_n) + 1e-9
            out.append(Order(s, q, "hourly_carry", reduce_only=reduce))
        out.sort(key=lambda o: not o.reduce_only)
        return out


def run(first: str, last: str, p: HCParams, verbose=True) -> dict:
    rules = load_rules()
    y, m = _ym(first)
    y2, m2 = _ym(last)
    py, pm = _shift(y, m, -1)
    ly, lm = _shift(y2, m2, 1)
    table = target_table(f"{py:04d}-{pm:02d}-01", f"{ly:04d}-{lm:02d}-01", p)
    acct = Account(rules=rules, wallet=config.INITIAL_EQUITY)
    base = SlippageModel()
    slip = SlippageModel(base.base_bps * p.slip_mult, base.impact_k * p.slip_mult, base.stop_extra_bps * p.slip_mult)
    engine = Engine(acct, HourlyCarry(table, rules, p), slippage=slip, compounding=p.compounding,
                    record_every=p.record_every)
    unlocked = os.environ.get(config.HOLDOUT_UNLOCK_ENV) == "1"
    limit = config._ms(config.HOLDOUT_END) + DAY_MS if unlocked else config.SEALED_FROM_MS
    monthly = []
    while (y, m) <= (y2, m2):
        start = int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ny, nm = _shift(y, m, 1)
        end = min(int(datetime(ny, nm, 1, tzinfo=timezone.utc).timestamp() * 1000), limit)
        if start >= end:
            break
        syms = set(table.filter((pl.col("hour") >= start - H_MS) & (pl.col("hour") < end))["symbol"].to_list())
        syms = sorted((syms | set(acct.positions)) & set(rules))
        engine.run(load_minutes(syms, start, end))
        e = engine.curve[-1]
        monthly.append((f"{y:04d}-{m:02d}", round(e.equity, 2)))
        if verbose:
            print(f"{y:04d}-{m:02d} equity={e.equity:,.2f} notional={e.notional:,.0f} pos={len(acct.positions)} "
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
    for k, v in asdict(HCParams()).items():
        ap.add_argument(f"--{k.replace('_', '-')}", type=type(v), default=v)
    a = ap.parse_args()
    res = run(a.first, a.last, HCParams(**{k: getattr(a, k) for k in asdict(HCParams())}))
    res.pop("monthly_equity")
    print(json.dumps(res, indent=1, default=str))
