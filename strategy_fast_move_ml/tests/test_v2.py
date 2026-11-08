import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from meta import aligned, triple_barrier  # noqa: E402


def test_triple_barrier_basic_and_conservative():
    # σ=1%，tp=2σ，sl=1σ。入场为第 1 根开盘 100
    o = np.array([100, 100, 101, 101, 101.0]); h = np.array([100, 101, 102.5, 101, 101.0])
    l = np.array([100, 99.5, 100.5, 101, 101.0]); sig = np.full(5, 0.01); c = np.ones(5, bool)
    tl, ts = triple_barrier(o, h, l, sig, c, 2.0, 1.0, 3)
    assert tl[0] == 1        # 第 2 根最高 102.5 ≥ 102，且之前未触及 99
    assert ts[0] == 0        # 空单：第 1 根最高 101 ≥ 101（止损）
    # 同一根同时触及 → 亏损
    h2 = np.array([100, 103, 100, 100, 100.0]); l2 = np.array([100, 98, 100, 100, 100.0])
    tl2, _ = triple_barrier(o, h2, l2, sig, c, 2.0, 1.0, 3)
    assert tl2[0] == 0


def test_triple_barrier_gap_unusable():
    o = np.full(6, 100.0); h = o.copy(); l = o.copy(); sig = np.full(6, 0.01)
    c = np.array([True, True, True, False, True, True])
    tl, _ = triple_barrier(o, h, l, sig, c, 2.0, 1.0, 5)
    assert tl[0] == -1       # 未到期就遇到缺口
    assert tl[2] == -1       # 下一根就是缺口


def test_alignment_short_mirrors_long():
    X = pd.DataFrame({"ret_5": [1.0], "brk_hi_60": [0.5], "brk_lo_60": [3.0], "rng_pos_60": [0.9],
                      "upper_wick": [0.1], "lower_wick": [0.4], "vol_surge_5": [1.2]})
    A = aligned(X, -1, [0.2], [0.1])
    assert A.ret_5[0] == -1.0 and A.brk_hi_60[0] == -3.0 and A.brk_lo_60[0] == -0.5
    assert abs(A.rng_pos_60[0] - 0.1) < 1e-12 and A.upper_wick[0] == 0.4 and A.vol_surge_5[0] == 1.2
    assert A.side[0] == -1 and A.p_side[0] == np.float32(0.2)
