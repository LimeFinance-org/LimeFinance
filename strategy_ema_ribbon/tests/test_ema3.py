import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ema3_walkforward as W  # noqa: E402


def test_blocks_contiguous_and_windows_strictly_before_decision():
    bl = W.block_ranges()
    assert bl[0][0] == "2020-07-01" and bl[-1][1] == "2026-10-31 23:59"
    for (a, z), (a2, _) in zip(bl, bl[1:]):
        assert pd.Timestamp(z) + pd.Timedelta(minutes=1) == pd.Timestamp(a2)
    for a, _ in bl[2:]:
        for months in (12, 24, None):
            st = W.window_blocks(bl, a, months)
            ends = dict(bl)
            assert st and all(pd.Timestamp(ends[s]) < pd.Timestamp(a) for s in st)
            if months:
                assert all(pd.Timestamp(s) >= pd.Timestamp(a) - pd.DateOffset(months=months) for s in st)
    assert W.window_blocks(bl, "2021-07-01", 12) == ["2020-07-01", "2021-01-01"]
