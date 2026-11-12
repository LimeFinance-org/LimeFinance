import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import replica as R  # noqa: E402


def test_add_then_tp_and_stop():
    # 多头信号开 50 USDT @100；随后空头信号开空；价格回落到 99 → 空单盈利 1% ≥ 0.2%，
    # 多头信号：平空 + 多单补 2 倍（数量 1.5，均价约 99.33）；随后涨 0.2% 以上 → 补仓后止盈
    n = 12
    o = np.full(n, 100.0); h = o.copy(); l = o.copy(); c = o.copy()
    o[4:] = 99.0; h[4:] = 99.0; l[4:] = 99.0; c[4:] = 99.0
    h[8] = 99.6
    sig_at = np.zeros(n, np.int8); sig_dir = np.zeros(n, np.int8)
    sig_at[1] = 1; sig_dir[1] = 1
    sig_at[2] = 1; sig_dir[2] = -1
    sig_at[5] = 1; sig_dir[5] = 1
    R.SLIP = 0.0
    r = R.simulate.py_func(o, h, l, c, sig_at, sig_dir, n - 1) if hasattr(R.simulate, "py_func") else R.simulate(o, h, l, c, sig_at, sig_dir, n - 1)
    side, t0, t1, avg, notional, adds, px, reason, pnl, fee = r
    assert list(reason[:2]) == [2, 1]                      # 先信号平空，再补仓后止盈
    assert side[1] == 1 and adds[1] == 1 and notional[1] > 100
    assert abs(px[1] - avg[1] * 1.002 * (1 - R.SLIP)) < 1e-9


def test_trend_signals_window_only():
    rng = np.random.default_rng(0); c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 400)))
    h = c * 1.003; l = c * 0.997
    cur, prev = R.trend_signals(c, h, l)
    cur2, prev2 = R.trend_signals(c[:300], h[:300], l[:300])
    assert (cur[:300] == cur2).all() and (prev[:300] == prev2).all()   # 只用窗口内已收盘数据


def test_run_symbol_maps_signals_to_bar_close():
    import pandas as pd
    rng = np.random.default_rng(1); n = 15 * 400
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, n))); o = np.concatenate([[100], c[:-1]])
    t = 1_699_920_000_000 + np.arange(n) * 60_000
    df = pd.DataFrame({"open_time": t, "open": o, "high": np.maximum(o, c) * 1.001, "low": np.minimum(o, c) * 0.999, "close": c})
    tr = R.run_symbol(df, str(pd.to_datetime(t[0], unit="ms")), str(pd.to_datetime(t[-1], unit="ms")))
    assert len(tr) > 5
    opened = tr.open_time.astype("datetime64[ns]").astype("int64") // 10**6
    assert ((opened - t[0]) % (15 * 60_000) == 0).all()          # 开仓都在 15m K 线收盘后第一分钟
