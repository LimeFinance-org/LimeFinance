"""v2 执行层测试：python -m pytest tests -q"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backtest as v1  # noqa: E402
import backtest_v2 as v2  # noqa: E402
import config_v2 as C  # noqa: E402
from test_causality import _bars  # noqa: E402


def _random_case(seed, n=600):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * (1 + rng.uniform(0, 0.006, n)); l = np.minimum(o, c) * (1 - rng.uniform(0, 0.006, n))
    g = _bars(list(zip(o, h, l, c)))
    pl, ps = rng.uniform(0, 0.4, n), rng.uniform(0, 0.4, n)
    xl, xs = rng.uniform(0, 1, n), rng.uniform(0, 1, n)
    return g, pl, ps, xl, xs


def test_v2_fixed_no_trail_reproduces_v1():
    for seed in range(5):
        g, pl, ps, xl, xs = _random_case(seed)
        a, b = str(g.time.iloc[0]), str(g.time.iloc[-1])
        t1 = v1.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b)
        t2 = v2.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b, trail=None, sizing="fixed", n_sym=4)
        assert len(t1) == len(t2) > 5
        for x, y in zip(t1, t2):
            assert (x.side, x.entry_time, x.exit_time, x.reason) == (y.side, y.entry_time, y.exit_time, y.reason)
            assert abs(x.net - y.net) < 1e-12 and y.weight == 0.25


def test_trailing_stop_applies_from_next_bar():
    # 入场 100（ATR 1%×100=1），act=2、trail=2：第 3 根最高 104 → 收盘后止损升到 102，第 4 根跌破 → 按 102 成交
    g = _bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 104, 99.5, 103.5),
               (103, 103.2, 101, 101.5), (101, 101, 101, 101)])
    n = len(g); pl = np.array([0, 0.9, 0, 0, 0.0]); z = np.zeros(n)
    tr = v2.run_symbol(g, pl, z, z, z, 0.5, 0.99, str(g.time.iloc[0]), str(g.time.iloc[-1]),
                       trail=2.0, act=2.0, sizing="risk")
    assert len(tr) == 1 and tr[0].reason == "trail" and tr[0].exit_price == 102
    # 风险定额：止损距离 3% → 名义 = 0.75%/3% = 0.25
    assert abs(tr[0].weight - C.RISK_PER_TRADE / 0.03) < 1e-12


def test_trailing_not_same_bar():
    # 同一根 K 线先创新高再回落，不应在该根内按移动止损成交
    g = _bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 105, 98, 99), (99, 99, 99, 99)])
    n = len(g); pl = np.array([0, 0.9, 0, 0.0]); z = np.zeros(n)
    tr = v2.run_symbol(g, pl, z, z, z, 0.5, 0.99, str(g.time.iloc[0]), str(g.time.iloc[-1]),
                       trail=2.0, act=2.0)
    assert tr[0].reason == "trail_gap" and tr[0].exit_price == 99  # 下一根开盘 99 已低于新止损 103


def test_risk_capped_never_exceeds_fixed():
    g, pl, ps, xl, xs = _random_case(7)
    a, b = str(g.time.iloc[0]), str(g.time.iloc[-1])
    for t in v2.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b, sizing="risk_capped", n_sym=4):
        assert t.weight <= 0.25 + 1e-12
