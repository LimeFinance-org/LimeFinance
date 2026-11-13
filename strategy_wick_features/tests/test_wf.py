import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wf_data as W  # noqa: E402


def test_add_and_exit_next_math():
    # 构造：前 10100 分钟平稳 100（σ 很小 → 深度由 5% 下限决定，挂单 95）；第 n0 分钟扎到 94.9 成交 95，收盘 96；
    # 下一分钟开盘 96，之后涨到 99（止盈 95 + 0.8×5 = 99）
    n0 = 10200; n = n0 + 10
    o = np.full(n, 100.0); h = o * 1.0001; l = o * 0.9999; c = o.copy()
    o[n0], h[n0], l[n0], c[n0] = 100, 100, 94.9, 96
    o[n0 + 1:], h[n0 + 1:], l[n0 + 1:], c[n0 + 1:] = 96, 96.5, 95.8, 96.2
    h[n0 + 3] = 99.1
    t = 1_699_920_000_000 + np.arange(n) * 60_000
    df = pd.DataFrame({"open_time": t, "open": o, "high": h, "low": l, "close": c, "quote_volume": 1e5})
    df["time"] = pd.to_datetime(t, unit="ms"); df["symbol"] = "T"; df["contig"] = True
    df["sigma_pct"] = 0.0005; df["valid_feat"] = np.arange(n) >= 10080; df["qv60"] = 1e5
    tr = W.fills(df, None, str(df.time.iloc[10150]), str(df.time.iloc[-1]))
    assert len(tr) == 1 and tr.entry_price.iloc[0] == 95.0 and tr.reason.iloc[0] == "tp"
    sp = 5 / 95
    assert abs(tr.stop_pct.iloc[0] - sp) < 1e-12
    assert abs(tr.close_loc.iloc[0] - (96 - 94.9) / (100 - 94.9)) < 1e-12
    net_next = 96 / 95 - 1 - W.WC.MAKER_FEE - W.ENTRY_MKT
    assert abs(tr.R_exit_next.iloc[0] - net_next / sp) < 1e-9
    net_add = 99 / 96 - 1 - W.ENTRY_MKT - W.WC.MAKER_FEE                    # 止盈出场为 maker
    assert abs(tr.R_add.iloc[0] - net_add * (96 / 95) / sp) < 1e-9
