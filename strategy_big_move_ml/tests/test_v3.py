"""v3 入场过滤测试"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backtest as v1  # noqa: E402
import backtest_v3 as v3  # noqa: E402
from regime import _seg  # noqa: E402
from test_causality import _synthetic  # noqa: E402
from test_v2 import _random_case  # noqa: E402


def test_v3_without_filter_reproduces_v1():
    for seed in range(5):
        g, pl, ps, xl, xs = _random_case(seed)
        a, b = str(g.time.iloc[0]), str(g.time.iloc[-1])
        t1 = v1.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b)
        t3 = v3.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b)
        assert [(t.side, t.entry_time, t.exit_time, t.reason, t.net) for t in t1] == \
               [(t.side, t.entry_time, t.exit_time, t.reason, t.net) for t in t3]


def test_blocked_bars_never_open():
    g, pl, ps, xl, xs = _random_case(3)
    a, b = str(g.time.iloc[0]), str(g.time.iloc[-1])
    allow = np.random.default_rng(0).random(len(g)) > 0.5
    tr = v3.run_symbol(g, pl, ps, xl, xs, 0.3, 0.9, a, b, allow=allow)
    idx = {t: i for i, t in enumerate(g.time)}
    assert tr and all(allow[idx[t.signal_time]] for t in tr)


def test_streak_pause():
    g, pl, ps, xl, xs = _random_case(4, n=1500)
    a, b = str(g.time.iloc[0]), str(g.time.iloc[-1])
    tr = v3.run_symbol(g, pl, ps, xl, xs, 0.25, 0.99, a, b, streak_k=2, streak_pause=50)
    idx = {t: i for i, t in enumerate(g.time)}
    run = 0
    for prev, nxt in zip(tr, tr[1:]):
        run = run + 1 if prev.reason.startswith("stop") else 0
        if run >= 2:
            assert idx[nxt.signal_time] >= prev.i_exit + 50
            run = 0


def test_regime_indicators_causal():
    df = _synthetic(900)
    full = _seg(df)
    part = _seg(df.iloc[:700].copy())
    pd.testing.assert_series_equal(full.iloc[699], part.iloc[-1], check_names=False)
