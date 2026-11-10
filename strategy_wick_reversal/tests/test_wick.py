import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wick_config as W  # noqa: E402
import wick_data as D  # noqa: E402
from wick_backtest import run_limit, run_signal  # noqa: E402


def _bars(rows, sigma=0.001):
    a = np.array(rows, float); n = len(a)
    t = 1_700_000_000_000 + np.arange(n) * W.BAR_MS
    return pd.DataFrame({"symbol": "T", "open": a[:, 0], "high": a[:, 1], "low": a[:, 2], "close": a[:, 3],
                         "sigma_pct": sigma, "open_time": t, "time": pd.to_datetime(t, unit="ms"),
                         "contig": True, "valid_feat": True})


def _rng(g):
    return str(g.time.iloc[0]), str(g.time.iloc[-1])


def test_signal_next_open_tp_and_cost():
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 100.5, 99.5, 100.2), (100.2, 101.5, 100.1, 101.2), (101, 101, 101, 101)])
    sl_ = np.array([0, .9, 0, 0, 0.]); z = np.zeros(5)
    tr = run_signal(g, sl_, z, 0.5, 0.01, 0.02, 100, *_rng(g))
    assert len(tr) == 1 and tr.entry_price[0] == 100 and tr.entry_time[0] == g.time[2]
    assert tr.reason[0] == "tp" and tr.exit_price[0] == 101.0
    assert abs(tr.cost[0] - (W.TAKER_FEE + W.MKT_SLIPPAGE + W.MAKER_FEE)) < 1e-12


def test_signal_same_bar_stop_wins_and_touch_is_not_fill():
    # 同一根同时触及止盈止损 → 止损
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 101.5, 97.9, 100), (100, 100, 100, 100)])
    tr = run_signal(g, np.array([0, .9, 0, 0.]), np.zeros(4), 0.5, 0.01, 0.02, 100, *_rng(g))
    assert tr.reason[0] == "stop" and abs(tr.exit_price[0] - 98) < 1e-9
    # 刚好触及止盈价（未穿过 TRADE_THROUGH）不算成交 → 最后强平
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 101.0, 99.5, 100.5), (100.5, 100.6, 100.4, 100.5)])
    tr = run_signal(g, np.array([0, .9, 0, 0.]), np.zeros(4), 0.5, 0.01, 0.02, 100, *_rng(g))
    assert tr.reason[0] == "forced_end"


def test_short_gap_stop_and_timeout():
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 100.2, 99.8, 100), (103, 103, 102.5, 102.8), (102.8, 102.8, 102.8, 102.8)])
    tr = run_signal(g, np.zeros(5), np.array([0, .9, 0, 0, 0.]), 0.5, 0.01, 0.02, 100, *_rng(g))
    assert tr.side[0] == -1 and tr.reason[0] == "stop_gap" and tr.exit_price[0] == 103
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 100.2, 99.8, 100)] * 3 + [(100.3, 100.3, 100.3, 100.3)] * 2)
    tr = run_signal(g, np.array([0, .9, 0, 0, 0, 0, 0.]), np.zeros(7), 0.5, 0.01, 0.02, 3, *_rng(g))
    assert tr.reason[0] == "timeout" and tr.exit_price[0] == 100.3 and tr.exit_time[0] == g.time[5]


def test_limit_catches_wick_but_not_touch():
    # σ=0.1%，k=10 → 买价 99；最低 98.9 穿过 → 99 成交；针深 1；r=0.5 → 止盈 99.5；s=1 → 止损 98
    g = _bars([(100, 100, 100, 100), (100, 100.05, 98.9, 99.2), (99.2, 99.7, 99.1, 99.6), (99.6, 99.6, 99.6, 99.6)])
    tr = run_limit(g, 10, 0.5, 1.0, 100, *_rng(g))
    assert len(tr) == 1 and tr.side[0] == 1 and tr.entry_price[0] == 99 and tr.reason[0] == "tp" and tr.exit_price[0] == 99.5
    assert abs(tr.cost[0] - 2 * W.MAKER_FEE) < 1e-12
    g2 = _bars([(100, 100, 100, 100), (100, 100.05, 99.0, 99.2), (99.2, 99.7, 99.1, 99.6), (99.6, 99.6, 99.6, 99.6)])
    assert len(run_limit(g2, 10, 0.5, 1.0, 100, *_rng(g2))) == 0          # 刚好触及不算成交
    g3 = _bars([(100, 100, 100, 100), (100, 100.05, 97.9, 99.4), (99.4, 99.9, 99.3, 99.8)])
    tr3 = run_limit(g3, 10, 0.5, 1.0, 100, *_rng(g3))
    assert tr3.reason[0] == "stop_fillbar" and tr3.net[0] < 0                # 成交当根击穿止损按亏损


def test_label_matches_backtest_and_features_causal():
    rng = np.random.default_rng(0); n = 3000
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, n))); o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * (1 + rng.uniform(0, .001, n)); l = np.minimum(o, c) * (1 - rng.uniform(0, .001, n))
    g = _bars(list(zip(o, h, l, c)))
    for side in (1, -1):
        for i in (10, 500, 1200):
            ret, kind = D.tb_pct(o, h, l, np.ones(n, bool), np.array([i]), side, 0.01, 0.02, 300, W.TRADE_THROUGH)
            s = np.zeros(n); s[i] = 1.0
            tr = run_signal(g, s if side == 1 else np.zeros(n), s if side == -1 else np.zeros(n), 0.5, 0.01, 0.02, 300, *_rng(g))
            assert abs(tr.gross[0] - ret[0]) < 1e-9 and abs(tr.net[0] - D.net_label(ret, kind)[0]) < 1e-9
    v = rng.uniform(10, 20, n)
    df = g.assign(volume=v, taker_buy_volume=v * .5, count=50)
    full = D._mtf(df); part = D._mtf(df.iloc[:2500].copy())
    np.testing.assert_allclose(full.iloc[2499].astype(float), part.iloc[-1].astype(float), rtol=2e-4, atol=1e-5, equal_nan=True)
