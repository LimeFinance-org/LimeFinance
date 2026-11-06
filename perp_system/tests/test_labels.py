"""The label kernel must reproduce the engine trade-for-trade (no slippage case)."""
import numpy as np
import pytest

from perp.data.exchange_rules import SymbolRules, Tier
from perp.research.labels import make_labels
from perp.sim.account import Account
from perp.sim.engine import Bars, Engine, Order, SlippageModel

T0 = 1_700_000_000_000
NOSLIP = SlippageModel(base_bps=0, impact_k=0, stop_extra_bps=0)
TICK = 0.01


def path(n, seed):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    o = np.r_[100, c[:-1]] * np.exp(rng.normal(0, 0.0015, n))       # gaps between bars
    h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, 0.001, n)))
    l = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, 0.001, n)))
    return o, h, l, c


def engine_trade(o, h, l, c, i, d, dist, tp_m, hold):
    a = lambda x: x.reshape(-1, 1)
    n = len(o)
    bars = Bars(np.arange(n) * 60_000 + T0, ["AAAUSDT"], a(o), a(h), a(l), a(c), a(np.full(n, 1e12)),
                a(h), a(l), a(c), {})
    r = SymbolRules("AAAUSDT", TICK, 1e-6, 1e-6, 1e-6, 1e12, 5.0, 0.0125, 0.05, 0, (Tier(0, 1e9, 0.001, 0, 125),))

    class One:
        def on_bar_close(self, k, bars, ctx):
            if k == i:
                return [Order("AAAUSDT", d * 1.0, "e", stop_dist=dist, tp_dist=tp_m * dist, max_hold_min=hold)]
            return []
    e = Engine(Account({"AAAUSDT": r}, 1e9), One(), NOSLIP)
    e.run(bars)
    tr = e.trades[0]
    entry_notional = o[i + 1]
    return (tr["net"]) / entry_notional, tr["exit_reason"]


@pytest.mark.parametrize("seed", range(6))
def test_kernel_matches_engine(seed):
    o, h, l, c = path(400, seed)
    rng = np.random.default_rng(100 + seed)
    idx = rng.integers(5, 100, 12)
    side = rng.choice([-1, 1], 12)
    atr = np.full(12, 0.08)
    z = np.zeros(12)
    sl_k = np.array([2.0, 5.0, 15.0]); tp_m = np.array([0.5, 1.5, 3.0]); hold = np.array([3, 30, 120])
    ret, code = make_labels(o, h, l, c, idx, side, atr, TICK, z, z, z, sl_k, tp_m, hold)
    names = {0: "time_stop", 1: "stop", 2: "take_profit"}
    for n in range(12):
        for a in range(3):
            for b in range(3):
                for q in range(3):
                    r_eng, why = engine_trade(o, h, l, c, int(idx[n]), int(side[n]), sl_k[a] * atr[n], tp_m[b], int(hold[q]))
                    assert names[int(code[n, a, b, q])] == why, (n, a, b, q)
                    assert ret[n, a, b, q] == pytest.approx(r_eng, abs=1e-12), (n, a, b, q)
