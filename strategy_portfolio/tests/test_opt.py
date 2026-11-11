import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import opt_dev as O  # noqa: E402
from wick_backtest import run_limit  # noqa: E402


def _bars(n=6000, seed=0):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.0008, n)))
    o = np.concatenate([[100], c[:-1]])
    h = np.maximum(o, c) * 1.0002                       # 几乎没有上影线 → 卖单永远不会成交
    l = np.minimum(o, c) * (1 - rng.exponential(0.0004, n))
    l[rng.random(n) < 0.01] *= 0.97                     # 偶发下插针
    t = 1_699_920_000_000 + np.arange(n) * 60_000
    return pd.DataFrame({"symbol": "T", "open": o, "high": h, "low": l, "close": c, "open_time": t, "time": pd.to_datetime(t, unit="ms"),
                         "contig": True, "valid_feat": np.arange(n) >= 100, "sigma_pct": 0.001, "qv60": 1e6, "bear4h": False})


def test_long_only_kernel_matches_old_when_no_short_fills():
    b = _bars()
    a, z = str(b.time.iloc[0]), str(b.time.iloc[-1])
    old = run_limit(b, 24.0, 0.8, 1.0, 120, a, z, None)
    assert (old.side == 1).all() and len(old) > 5
    new = O.run_cfg(b, None, 24.0, 0.8, 1.0, 120, "none", a, z)
    assert len(new) == len(old)
    np.testing.assert_allclose(new.net.to_numpy(), old.net.to_numpy(), rtol=1e-12)


def test_trend_filter_blocks_only_flagged_decisions():
    b = _bars(); b["bear4h"] = True
    a, z = str(b.time.iloc[0]), str(b.time.iloc[-1])
    assert len(O.run_cfg(b, None, 24.0, 0.8, 1.0, 120, "not_bear4h", a, z)) == 0
    assert len(O.run_cfg(b, None, 24.0, 0.8, 1.0, 120, "none", a, z)) > 0


def test_bear4h_uses_only_closed_4h_bars():
    df, _ = O.load("BTCUSDT", "orig12")
    sub = df.iloc[:400_000].copy()
    # 用截断后的数据重算，标记必须与全量一致（不使用未来 4h K 线）
    m1 = sub[["open_time", "open", "high", "low", "close", "volume"]].copy(); m1["contig"] = sub.contig
    b = O.ED.indicators(O.ED.resample(m1, 240))
    bear = ((b.e34 < b.e60) & (b.e60 < b.e80) & (b.e80 < b.e200) & b.valid).to_numpy()
    q = pd.merge_asof(pd.DataFrame({"t": sub.open_time + 60_000}),
                      pd.DataFrame({"t": b.open_time + 240 * 60_000, "bear": bear}).sort_values("t"), on="t", direction="backward")
    np.testing.assert_array_equal(q["bear"].fillna(False).astype(bool).to_numpy()[:-240], df.bear4h.to_numpy()[:len(sub) - 240])


def test_market_features_use_prior_minute_only():
    import mk_data as M
    panel = pd.DataFrame({"open_time": [1_700_000_000_000 + i * 60_000 for i in range(5)], "btc_z5": [0.0, 1.0, 2.0, 3.0, 4.0]})
    tr = pd.DataFrame({"entry_time": pd.to_datetime([1_700_000_000_000 + 3 * 60_000], unit="ms")})
    for unit in ("datetime64[ms]", "datetime64[ns]"):
        out = M.attach(tr.astype({"entry_time": unit}).copy(), panel)
        assert out.btc_z5.iloc[0] == 2.0        # 成交在第 3 分钟 → 用第 2 分钟（前一分钟）收盘时的值


def test_depth_floor_makes_tp_at_least_floor_times_r():
    import tp3_dev as T
    b = _bars(seed=2)
    b.loc[b.index % 500 == 250, "low"] *= 0.93          # 加几根更深的针，保证有成交
    a, z = str(b.time.iloc[0]), str(b.time.iloc[-1])
    tr = T.run_variant(b, None, (0.05, 0.8, 1.0, 120), a, z)
    assert len(tr) > 0 and (tr.tp_pct >= 0.05 * 0.8 - 1e-9).all()
    tp = tr[tr.reason == "tp"]
    assert len(tp) == 0 or (tp.net > 0.03).all()         # 止盈成交的单净收益 > 3%
    assert (b.sigma_pct == 0.001).all()                 # 调用后原始 σ 不被改动
