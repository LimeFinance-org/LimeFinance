"""因果性与成交逻辑测试：python -m pytest tests -q"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config as C  # noqa: E402
from backtest import run_symbol  # noqa: E402
from features import _segment_features  # noqa: E402


def _synthetic(n=1200, seed=0):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * (1 + rng.uniform(0, 0.005, n))
    l = np.minimum(o, c) * (1 - rng.uniform(0, 0.005, n))
    v = rng.uniform(100, 200, n)
    t0 = 1_600_000_000_000
    return pd.DataFrame({
        "open_time": t0 + np.arange(n) * C.BAR_MS, "open": o, "high": h, "low": l, "close": c,
        "volume": v, "taker_buy_volume": v * rng.uniform(0.3, 0.7, n),
        "count": rng.integers(100, 200, n),
    })


def test_features_do_not_use_future_bars():
    df = _synthetic()
    full = _segment_features(df)
    for k in (800, 950, 1100):
        part = _segment_features(df.iloc[:k].copy())
        a, b = full.iloc[k - 1], part.iloc[-1]
        num = [c for c in full.columns if c != "valid_feat"]
        np.testing.assert_allclose(a[num].astype(float), b[num].astype(float), rtol=1e-9, equal_nan=True)


def test_real_data_causality_if_available():
    from features import load_klines
    p = C.DATA_DIR / f"BTCUSDT_{C.INTERVAL}.csv"
    if not p.exists():
        pytest.skip("no data")
    df = load_klines("BTCUSDT").iloc[:5000]
    full = _segment_features(df)
    part = _segment_features(df.iloc[:3000].copy())
    num = [c for c in full.columns if c != "valid_feat"]
    np.testing.assert_allclose(full.iloc[2999][num].astype(float), part.iloc[-1][num].astype(float),
                               rtol=1e-9, equal_nan=True)


def _bars(prices):
    """prices: list of (open, high, low, close)"""
    n = len(prices)
    a = np.array(prices, dtype=float)
    return pd.DataFrame({
        "symbol": "TEST", "open": a[:, 0], "high": a[:, 1], "low": a[:, 2], "close": a[:, 3],
        "atr24": 0.01, "open_time": 1_600_000_000_000 + np.arange(n) * C.BAR_MS,
        "time": pd.to_datetime(1_600_000_000_000 + np.arange(n) * C.BAR_MS, unit="ms"),
        "segment": 0, "valid_feat": True,
    })


def test_entry_next_open_and_gap_stop():
    # 信号在第 1 根收盘 → 第 2 根开盘 101 入场；止损 = 101 - 3*1%*100 = 98
    # 第 3 根开盘 95 跳空越过止损 → 按 95 成交
    g = _bars([(100, 100, 100, 100), (100, 100, 100, 100), (101, 102, 100, 101),
               (95, 96, 94, 95), (95, 95, 95, 95)])
    n = len(g)
    pl = np.array([0, 0.9, 0, 0, 0.0]); z = np.zeros(n)
    tr = run_symbol(g, pl, z, z, z, 0.5, 0.99, str(g.time.iloc[0]), str(g.time.iloc[-1]))
    assert len(tr) == 1
    t = tr[0]
    assert t.side == 1 and t.entry_price == 101 and t.entry_time == g.time.iloc[2]
    assert t.reason == "stop_gap" and t.exit_price == 95


def test_short_model_exit_and_reverse():
    g = _bars([(100, 100, 100, 100)] * 2 + [(100, 100.5, 99.5, 99)] * 4)
    n = len(g)
    ps = np.array([0, 0.9, 0, 0, 0, 0.0])
    pl = np.array([0, 0, 0, 0.9, 0, 0.0])
    z = np.zeros(n)
    tr = run_symbol(g, pl, ps, z, z, 0.5, 0.99, str(g.time.iloc[0]), str(g.time.iloc[-1]))
    assert [t.side for t in tr] == [-1, 1]
    assert tr[0].reason == "reverse" and tr[0].exit_time == g.time.iloc[4]
    assert tr[1].entry_time == g.time.iloc[4] and tr[1].reason == "forced_end"
