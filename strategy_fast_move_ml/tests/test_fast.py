"""因果性与成交逻辑测试：python -m pytest tests -q"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config as C  # noqa: E402
from backtest import run_symbol  # noqa: E402
from features import _seg  # noqa: E402


def _synthetic(n=12000, seed=0):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * (1 + rng.uniform(0, 0.0005, n)); l = np.minimum(o, c) * (1 - rng.uniform(0, 0.0005, n))
    v = rng.uniform(10, 20, n)
    t = 1_700_000_000_000 + np.arange(n) * C.BAR_MS
    return pd.DataFrame({"open_time": t, "open": o, "high": h, "low": l, "close": c, "volume": v,
                         "taker_buy_volume": v * rng.uniform(.3, .7, n), "count": rng.integers(50, 90, n),
                         "time": pd.to_datetime(t, unit="ms")})


def test_features_causal():
    df = _synthetic()
    full = _seg(df)
    for k in (10500, 11800):
        part = _seg(df.iloc[:k].copy())
        cols = [c for c in full.columns if c != "valid_feat"]
        np.testing.assert_allclose(full.iloc[k - 1][cols].astype(float), part.iloc[-1][cols].astype(float),
                                   rtol=2e-4, atol=1e-6, equal_nan=True)


def _bars(rows):
    a = np.array(rows, float); n = len(a)
    t = 1_700_000_000_000 + np.arange(n) * C.BAR_MS
    return pd.DataFrame({"symbol": "T", "open": a[:, 0], "high": a[:, 1], "low": a[:, 2], "close": a[:, 3],
                         "sigma": 0.001, "open_time": t, "time": pd.to_datetime(t, unit="ms"),
                         "contig": True, "valid_feat": True})


def _probs(pl, ps=None, xl=None, xs=None):
    n = len(pl); z = np.zeros(n)
    return pd.DataFrame({"p_long": pl, "p_short": z if ps is None else ps,
                         "p_exit_long": z if xl is None else xl, "p_exit_short": z if xs is None else xs})


def test_next_open_entry_and_gap_stop():
    # 信号在第 1 根 → 第 2 根开盘 101 入场；止损 = 101 - 10×0.1%×100 = 100；第 3 根开盘 99 跳空 → 按 99
    g = _bars([(100, 100, 100, 100), (100, 100, 100, 100), (101, 101.5, 100.5, 101), (99, 99, 98, 98.5), (98, 98, 98, 98)])
    tr = run_symbol(g, _probs(np.array([0, .9, 0, 0, 0])), .5, .99, 10, str(g.time[0]), str(g.time.iloc[-1]), None)
    assert len(tr) == 1 and tr.entry_price[0] == 101 and tr.entry_time[0] == g.time[2]
    assert tr.reason[0] == "stop_gap" and tr.exit_price[0] == 99


def test_force_close_before_gap_and_reverse():
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 100.05, 99.95, 100)] * 6)
    g.loc[6, "contig"] = False                     # 第 5 根与第 6 根之间有缺口
    pl = np.array([0, 0, 0, .9, 0, 0, 0, 0.]); ps = np.array([0, .9, 0, 0, 0, 0, 0, 0.])
    tr = run_symbol(g, _probs(pl, ps), .5, .99, 50, str(g.time[0]), str(g.time.iloc[-1]), None)
    assert list(tr.side) == [-1, 1]
    assert tr.reason[0] == "reverse" and tr.exit_time[0] == g.time[4]
    assert tr.reason[1] == "forced_end" and tr.i_exit[1] == 5
