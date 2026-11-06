import numpy as np
import pytest

from perp.data.exchange_rules import SymbolRules, Tier
from perp.sim.account import Account
from perp.sim.engine import Bars, Engine, Order, SlippageModel

T0 = 1_700_000_000_000
NOSLIP = SlippageModel(base_bps=0, impact_k=0, stop_extra_bps=0)


def make_bars(o, h, l, c, funding=None, sym="AAAUSDT"):
    a = lambda x: np.array(x, dtype=float).reshape(-1, 1)
    n = len(o)
    return Bars(times=np.arange(n) * 60_000 + T0, symbols=[sym], open=a(o), high=a(h), low=a(l), close=a(c),
                quote_volume=a([1e9] * n), mark_high=a(h), mark_low=a(l), mark_close=a(c), funding=funding or {})


def account():
    r = SymbolRules("AAAUSDT", 0.01, 0.001, 0.001, 0.001, 1e9, 5.0, 0.0125, 0.05, 0,
                    (Tier(0, 1e6, 0.01, 0, 50),))
    return Account(rules={"AAAUSDT": r}, wallet=1000.0)


class Script:
    """Emits pre-scripted orders at given bar indices and records what it saw."""
    def __init__(self, plan):
        self.plan = plan
        self.seen = []

    def on_bar_close(self, i, bars, ctx):
        self.seen.append((i, float(bars.close[i, 0]), round(ctx.equity, 9)))
        return list(self.plan.get(i, []))


def test_fill_at_next_open_not_decision_bar():
    bars = make_bars([100, 105, 106], [101, 106, 107], [99, 104, 105], [100, 105, 106])
    s = Script({0: [Order("AAAUSDT", 1.0, "entry")]})
    e = Engine(account(), s, NOSLIP)
    e.run(bars)
    f = e.acct.fills[0]
    assert f.time == T0 + 60_000 and f.price == 105.0


def test_stop_gap_fills_at_open_and_stop_beats_tp():
    # entry at 100 (bar1 open); bar2 gaps down to 90 through stop 95
    bars = make_bars([100, 100, 90], [100, 101, 91], [100, 99, 89], [100, 100, 90])
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e", stop=95.0)]}), NOSLIP)
    e.run(bars)
    assert e.trades[0]["exit_reason"] == "stop" and e.trades[0]["exit"] == 90.0

    bars = make_bars([100, 100, 100], [100, 101, 111], [100, 99, 94], [100, 100, 100])
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e", stop=95.0, take_profit=110.0)]}), NOSLIP)
    e.run(bars)
    assert e.trades[0]["exit_reason"] == "stop" and e.trades[0]["exit"] == 95.0


def test_take_profit_needs_trade_through():
    bars = make_bars([100, 100, 100, 100], [100, 101, 110, 110.02], [100, 99, 99, 99], [100, 100, 100, 100])
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e", take_profit=110.0)]}), NOSLIP)
    e.run(bars)
    assert len(e.trades) == 1 and e.trades[0]["close_time"] == T0 + 3 * 60_000


def test_time_stop():
    bars = make_bars([100] * 6, [100] * 6, [100] * 6, [100] * 6)
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e", max_hold_min=2)]}), NOSLIP)
    e.run(bars)
    assert e.trades[0]["exit_reason"] == "time_stop" and e.trades[0]["close_time"] == T0 + 2 * 60_000   # bars 1 and 2


def test_funding_settles_for_held_position():
    fund = {T0 + 2 * 60_000: {"AAAUSDT": 0.001}}
    bars = make_bars([100] * 4, [100] * 4, [100] * 4, [100] * 4, funding=fund)
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e")]}), NOSLIP)
    e.run(bars)
    assert e.acct.funding_paid == pytest.approx(0.1)


def test_rejects_above_total_notional_cap():
    bars = make_bars([100] * 3, [100] * 3, [100] * 3, [100] * 3)
    e = Engine(account(), Script({0: [Order("AAAUSDT", 250.0, "e")]}), NOSLIP)   # 25,000 > 20,000
    e.run(bars)
    assert not e.acct.fills and e.rejections["total_notional_cap"] == 1


def test_half_compounding_withdraws_half_profit_daily_even_with_open_positions():
    day = 1_699_920_000_000                       # 2023-11-14 00:00 UTC
    n = 4
    a = lambda x: np.array(x, dtype=float).reshape(-1, 1)
    px = [100, 100, 110, 110]
    bars = Bars(np.arange(n) * 60_000 + day - n * 60_000, ["AAAUSDT"], a(px), a(px), a(px), a(px), a([1e9] * n),
                a(px), a(px), a(px), {})
    # buy 20, sell 10 at 110 (realize +100 on half), keep 10 open; last bar closes at 00:00 UTC
    s = Script({0: [Order("AAAUSDT", 20.0, "e")], 1: [Order("AAAUSDT", -10.0, "x", reduce_only=True)]})
    e = Engine(account(), s, NOSLIP, compounding="half")
    e.run(bars)
    assert e.acct.positions                                     # still holding
    net = 100.0 - 100 * 20 * 0.0005 - 110 * 10 * 0.0005
    assert e.acct.withdrawn == pytest.approx(net / 2)


def test_strategy_never_sees_future():
    rng = np.random.default_rng(1)
    c = 100 + np.cumsum(rng.normal(0, 0.3, 300))
    base = make_bars(c, c + 0.2, c - 0.2, c)
    poisoned = make_bars(c, c + 0.2, c - 0.2, c)
    cut = 200
    for arr in (poisoned.open, poisoned.high, poisoned.low, poisoned.close, poisoned.mark_close,
                poisoned.mark_high, poisoned.mark_low):
        arr[cut:] = arr[cut:] * 3 + 7

    class Momentum:
        def __init__(self):
            self.log = []

        def on_bar_close(self, i, bars, ctx):
            x = bars.close[: i + 1, 0]          # strategies may only slice up to i
            sig = 0 if i < 10 else np.sign(x[-1] - x[-10])
            self.log.append((i, sig, round(ctx.equity, 6)))
            pos = ctx.account.positions.get("AAAUSDT")
            q = pos.qty if pos else 0.0
            target = sig * 1.0
            return [Order("AAAUSDT", target - q, "rebalance")] if target != q else []

    a, b = Momentum(), Momentum()
    Engine(account(), a, NOSLIP).run(base)
    Engine(account(), b, NOSLIP).run(poisoned)
    assert a.log[:cut] == b.log[:cut]


def test_entry_filled_at_funding_bar_does_not_pay():
    fund = {T0 + 60_000: {"AAAUSDT": 0.001}}
    bars = make_bars([100] * 4, [100] * 4, [100] * 4, [100] * 4, funding=fund)
    e = Engine(account(), Script({0: [Order("AAAUSDT", 1.0, "e")]}), NOSLIP)
    e.run(bars)
    assert e.acct.funding_paid == 0.0
