import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ema2_backtest as B2  # noqa: E402
import ema2_config as C  # noqa: E402
import ema_backtest as B1  # noqa: E402
import ema_config as E  # noqa: E402
import ema_data as D  # noqa: E402

T0 = 1_699_920_000_000


def _m1(rows):
    a = np.array(rows, float); n = len(a)
    return pd.DataFrame({"open_time": T0 + np.arange(n) * E.BAR_MS, "open": a[:, 0], "high": a[:, 1], "low": a[:, 2],
                         "close": a[:, 3], "volume": 1.0, "contig": True})


def _bars(m1, tf):
    b = D.resample(m1, tf); b["atr"] = 1.0; b["valid"] = True
    return b


def _end(m1):
    return str(pd.to_datetime(m1.open_time.iloc[-1], unit="ms"))


def test_v2_market_matches_v1(monkeypatch):
    monkeypatch.setattr(C, "MAX_HOLD_BARS_V2", E.MAX_HOLD_BARS)
    rng = np.random.default_rng(3); n = 6000
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n))); o = np.concatenate([[100], c[:-1]])
    m1 = _m1(list(zip(o, np.maximum(o, c) * 1.001, np.minimum(o, c) * 0.999, c)))
    b = D.indicators(D.resample(m1, 5)); sig = D.signals(b)["R2_pullback"]
    t1 = B1.run("T", m1, b, sig, "atr1.5", str(b.time.iloc[0]), _end(m1), 5)
    nan = np.full(len(b), np.nan)
    t2 = B2.run("T", m1, b, sig, nan, 1.5 * b.atr.to_numpy(), nan, str(b.time.iloc[0]), _end(m1), 5, 0.0)
    assert len(t1) == len(t2) > 10
    np.testing.assert_allclose(t1.R.to_numpy(), t2.R.to_numpy(), rtol=1e-12)
    assert list(t1.reason) == list(t2.reason)


def test_limit_fill_requires_trade_through_and_fill_minute_stop_only():
    # 2 分钟周期；信号在周期 K 线 0；限价 99 在周期 K 线 1（第 2、3 分钟）挂出
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100, 99.0, 99.5), (99.5, 99.6, 98.9, 99.2)] + [(99.2, 103, 99.1, 102.9)] * 2
    m1 = _m1(rows); b = _bars(m1, 2)
    side = np.zeros(len(b), np.int8); side[0] = 1
    lim = np.full(len(b), np.nan); lim[0] = 99.0
    dist = np.full(len(b), np.nan); dist[0] = 1.0
    tr = B2.run("T", m1, b, side, lim, dist, np.full(len(b), np.nan), str(b.time.iloc[0]), _end(m1), 2, 0.0)
    # 第 2 分钟最低 99.0 只是触及，不算成交；第 3 分钟最低 98.9 穿过 → 按 99 成交；止盈 102
    assert len(tr) == 1 and tr.entry_price[0] == 99.0 and tr.entry_time[0] == pd.to_datetime(m1.open_time[3], unit="ms")
    assert tr.reason[0] == "tp" and tr.exit_price[0] == 102.0
    assert abs(tr.cost[0] - 2 * C.MAKER_FEE) < 1e-12
    # 成交分钟同时打到止盈价也不算止盈，但打到止损要止损
    rows = [(100, 100, 100, 100)] * 2 + [(100, 103, 97.9, 99), (99, 99, 99, 99)]
    m1 = _m1(rows); b = _bars(m1, 2)
    tr = B2.run("T", m1, b, side[:len(b)], lim[:len(b)], dist[:len(b)], np.full(len(b), np.nan), str(b.time.iloc[0]), _end(m1), 2, 0.0)
    assert tr.reason[0] == "stop" and tr.exit_price[0] == 98.0


def test_breakeven_and_structural_stop():
    # 市价 100 入场，距离 1 → 1.5R 触发价 101.5；第 3 分钟最高 101.6 → 下一分钟起止损 = 100
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100.5, 99.5, 100.2), (100.2, 101.6, 100.1, 101), (101, 101, 99.9, 100), (100, 100, 100, 100)]
    m1 = _m1(rows); b = _bars(m1, 2)
    side = np.zeros(len(b), np.int8); side[0] = 1; nan = np.full(len(b), np.nan)
    dist = nan.copy(); dist[0] = 1.0
    tr = B2.run("T", m1, b, side, nan, dist, nan, str(b.time.iloc[0]), _end(m1), 2, 1.5)
    assert tr.reason[0] == "breakeven" and tr.exit_price[0] == 100.0
    # 结构止损：绝对位 97，进场 100 → 距离 3，止盈 109
    sa = nan.copy(); sa[0] = 97.0
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100.5, 97.5, 99), (99, 109.5, 98.9, 109)]
    m1 = _m1(rows); b = _bars(m1, 2)
    tr = B2.run("T", m1, b, side[:len(b)], nan[:len(b)], nan[:len(b)], sa[:len(b)], str(b.time.iloc[0]), _end(m1), 2, 0.0)
    assert tr.reason[0] == "tp" and abs(tr.dist[0] - 3.0) < 1e-12 and tr.exit_price[0] == 109.0
