import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import combo as K  # noqa: E402


def _run(rows, v):
    a = np.array(rows, float); n = len(a)
    dep = np.full(n, 0.05); ok = np.ones(n, bool); nxt = np.ones(n, bool)
    return K.kernel.py_func(a[:, 0], a[:, 1], a[:, 2], a[:, 3], dep, ok, nxt, *v, 120, 0)


def test_partial_R_uses_initial_stop():
    # 收盘 100，深度 5 → L1 95；成交后涨到 97.5（0.5×深度）平一半，止损移到 95；随后回落到 95 → 剩余保本
    rows = [(100, 100, 100, 100), (100, 100, 94.9, 95.5), (95.5, 97.6, 95.4, 97), (97, 97, 94.9, 95), (95, 95, 95, 95)]
    t0, t1, ad, R, net = _run(rows, (0, 0, 0.5, 0.5, 1.2, 0.8, 1.0))
    worst = 5 + K.MAKER * 95 + K.TAKER * 90
    assert len(R) == 1 and 0 < R[0] < 0.3 and abs(R[0] * worst - net[0] * 95) < 1e-9


def test_ladder_add_fills_and_shared_tp():
    # L1 95，L2 = 100 − 1.5×5 = 92.5，止损 = 100 − 2×5 = 90，止盈 95 + 4 = 99
    rows = [(100, 100, 100, 100), (100, 100, 94.9, 95), (95, 95, 92.4, 93), (93, 99.1, 93, 99), (99, 99, 99, 99)]
    t0, t1, ad, R, net = _run(rows, (1.5, 2, 0, 0, 0, 0.8, 1.0))
    assert ad[0] == 1 and R[0] > 1


def test_wick_martingale_cap_stops_at_450():
    import nostop as N
    # 收盘 100，深度 5%：开 50 USDT @95，之后每跌一个深度补 2 倍。名义按“数量 × 均价”（同 Java），
    # 补仓价更低，成本依次约 50 → 145 → 414；上限 300 → 只补 2 次
    p = [100.0, 95.0, 90.0, 85.0, 80.0, 75.0, 70.0]
    o = np.array(p); h = o.copy(); l = o * 0.999; c = o.copy()
    n = len(o); dep = np.full(n, 0.05); ok = np.zeros(n, bool); ok[0] = True; nxt = np.ones(n, bool)
    day = np.zeros(n, np.int64)
    r = N.sim_wick_martingale.py_func(o, h, l, c, dep, ok, nxt, 1, n - 1, day, 1, 0, np.ones(n, bool), np.ones(n, bool), 300.0)
    assert r[6][0] == 2
