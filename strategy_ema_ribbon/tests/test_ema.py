import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ema_config as E  # noqa: E402
import ema_data as D  # noqa: E402
from ema_backtest import run  # noqa: E402


def _m1(rows):
    a = np.array(rows, float); n = len(a)
    return pd.DataFrame({"open_time": 1_699_920_000_000 + np.arange(n) * E.BAR_MS, "open": a[:, 0], "high": a[:, 1],
                         "low": a[:, 2], "close": a[:, 3], "volume": 1.0, "contig": True})


def _bars_from(m1, tf):
    b = D.resample(m1, tf)
    b["atr"] = 1.0; b["swing_lo"] = b["low"]; b["swing_hi"] = b["high"]; b["valid"] = True
    return b


def test_entry_next_bar_open_and_tp_on_1m():
    # 2 分钟周期：信号在第 0 根周期 K 线 → 第 1 根周期 K 线开盘（第 2 分钟开盘 100）进场；ATR=1，atr1.5 → 止损 98.5，止盈 104.5
    rows = [(100, 100, 100, 100)] * 2 + [(100, 101, 99.5, 101), (101, 103, 100.5, 102.8), (102.8, 104.7, 102, 104), (104, 104, 104, 104)]
    m1 = _m1(rows); b = _bars_from(m1, 2)
    sig = np.zeros(len(b), np.int8); sig[0] = 1
    tr = run("T", m1, b, sig, "atr1.5", str(b.time.iloc[0]), str(pd.to_datetime(m1.open_time.iloc[-1], unit="ms")), 2)
    assert len(tr) == 1 and tr.entry_price[0] == 100 and tr.entry_time[0] == pd.to_datetime(m1.open_time[2], unit="ms")
    assert tr.reason[0] == "tp" and tr.exit_price[0] == 104.5
    assert abs(tr.R[0] - (4.5 / 100 - tr.cost[0]) / 0.015) < 1e-9


def test_same_minute_stop_first_and_short_gap_stop():
    rows = [(100, 100, 100, 100)] * 2 + [(100, 105, 98, 100), (100, 100, 100, 100)]
    m1 = _m1(rows); b = _bars_from(m1, 2)
    sig = np.zeros(len(b), np.int8); sig[0] = 1
    tr = run("T", m1, b, sig, "atr1.5", str(b.time.iloc[0]), str(pd.to_datetime(m1.open_time.iloc[-1], unit="ms")), 2)
    assert tr.reason[0] == "stop" and tr.exit_price[0] == 98.5
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100.2, 99.8, 100), (103, 103, 102, 102.5)]
    m1 = _m1(rows); b = _bars_from(m1, 2)
    sig = np.zeros(len(b), np.int8); sig[0] = -1
    tr = run("T", m1, b, sig, "atr1.5", str(b.time.iloc[0]), str(pd.to_datetime(m1.open_time.iloc[-1], unit="ms")), 2)
    assert tr.side[0] == -1 and tr.reason[0] == "stop_gap" and tr.exit_price[0] == 103


def test_one_position_and_signals_causal():
    rng = np.random.default_rng(1); n = 4000
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n))); o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * 1.001; l = np.minimum(o, c) * 0.999
    m1 = _m1(list(zip(o, h, l, c)))
    b = D.indicators(D.resample(m1, 5))
    s_full = D.signals(b); s_part = D.signals(D.indicators(D.resample(m1.iloc[:3000].copy(), 5)))
    for k in s_full:
        np.testing.assert_array_equal(s_full[k][:len(s_part[k]) - 1], s_part[k][:-1])
    sig = s_full["R2_pullback"]
    tr = run("T", m1, b, sig, "atr1.5", str(b.time.iloc[0]), str(pd.to_datetime(m1.open_time.iloc[-1], unit="ms")), 5)
    tr = tr.sort_values("entry_time")
    assert (tr.entry_time.values[1:] >= tr.exit_time.values[:-1]).all()
