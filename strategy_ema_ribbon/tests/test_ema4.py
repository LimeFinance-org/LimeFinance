import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ema4_backtest as B  # noqa: E402

T0 = 1_699_920_000_000


def _P(rows, e34=None, e60=None):
    a = np.array(rows, float); n = len(a)
    return {"o": a[:, 0], "h": a[:, 1], "l": a[:, 2], "c": a[:, 3], "contig": np.ones(n, bool), "t": T0 + np.arange(n) * 60_000,
            "e34": np.zeros(n) if e34 is None else np.array(e34, float), "e60": np.zeros(n) if e60 is None else np.array(e60, float)}


def _k(P, mode, d=1.0, side=1):
    return B.kernel.py_func(P["o"], P["h"], P["l"], P["c"], P["contig"], P["e34"], P["e60"], np.array([1]), np.array([side]),
                            np.array([d]), B.EXITS.index(mode), 100, len(P["o"]) - 1, 3.0, 0.0002)


def test_flip_exits_next_open_and_stop_first():
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100.5, 99.5, 100.2), (100.2, 100.4, 99.8, 100.1), (99.9, 100, 99.5, 99.7), (99.7, 99.8, 99.6, 99.7)]
    e34 = [0, 0, 2, 2, 1, 1]; e60 = [0, 0, 1, 1, 2, 2]             # 第 4 分钟收盘 EMA34 下穿 EMA60 → 第 5 分钟开盘平
    oe, ox, epx, xpx, rs = _k(_P(rows, e34, e60), "flip1m")
    assert oe[0] == 1 and ox[0] == 5 and xpx[0] == 99.7 and B.REASONS[rs[0]] == "exit_1m"
    rows2 = [(100, 100, 100, 100)] * 2 + [(100, 100, 98.9, 99), (99, 99, 99, 99)]
    oe, ox, epx, xpx, rs = _k(_P(rows2), "flip1m")
    assert B.REASONS[rs[0]] == "stop" and xpx[0] == 99.0


def test_trail_needs_1R_then_close_below_ema34_and_tp3R():
    rows = [(100, 100, 100, 100)] * 2 + [(100, 100.5, 99.9, 100.4), (100.4, 101.2, 100.3, 101), (101, 101, 100.2, 100.3), (100.3, 100.3, 100.3, 100.3)]
    e34 = [100.0] * 2 + [100.6, 100.6, 100.5, 100.5]                # 第 2 分钟收盘低于 EMA34 但尚未达到 1R → 不平
    oe, ox, epx, xpx, rs = _k(_P(rows, e34, [0] * 6), "trail1m")
    assert ox[0] == 5 and B.REASONS[rs[0]] == "exit_1m"
    rows3 = [(100, 100, 100, 100)] * 2 + [(100, 103.1, 99.9, 103), (103, 103, 103, 103)]
    oe, ox, epx, xpx, rs = _k(_P(rows3), "tp3R")
    assert B.REASONS[rs[0]] == "tp" and xpx[0] == 103.0
