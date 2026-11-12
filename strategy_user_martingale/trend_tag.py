"""给插针成交单标注用户程序的 15m 趋势状态（挂单前最近一根已收盘 15m K 线的 trend，与 Java 计算一致）。
输入：strategy_portfolio/data/ls_dev_fills.parquet（方案 C，多空，dev 206 币 + 原 12 币 2020–24）与 ls/holdout_trades.parquet（83 币，已熔断）。
输出 artifacts/wick_fills_trend.parquet"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import ls_core as L  # noqa: E402
import replica as R  # noqa: E402


def trend_series(df):
    t = df.open_time.to_numpy()
    b = df.set_index(pd.to_datetime(t, unit="ms"))[["open", "high", "low", "close"]].resample("15min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    cur, _ = R.trend_signals(b.close.to_numpy(), b.high.to_numpy(), b.low.to_numpy())
    return b.index.as_unit("ns").asi8 // 1_000_000 + 15 * 60_000, cur      # 收盘时刻（毫秒）、该根趋势


def main():
    dev = pd.read_parquet(L.ROOT / "data" / "ls_dev_fills.parquet")
    dev = dev[dev.variant == "C"].drop(columns=["variant"])
    h5 = pd.read_parquet(L.ROOT / "ls" / "holdout_trades.parquet").assign(universe="holdout5")
    t = pd.concat([dev, h5[dev.columns.intersection(h5.columns)]], ignore_index=True)
    out = []
    for (sym, uni), g in t.groupby(["symbol", "universe"]):
        df, _ = L.load_any(sym, "orig12" if uni == "time2021" else uni) if uni != "time2021" else L.load_any(sym, "time2021")
        ms, tr = trend_series(df)
        e = (g.entry_time.astype("datetime64[ns]").astype("int64") // 10**6).to_numpy()
        k = np.searchsorted(ms, e, side="right") - 1          # 收盘时刻 ≤ 成交分钟开盘（挂单在前一分钟收盘时放出，此时该 15m 已收盘）
        out.append(g.assign(trend=np.where(k >= 0, tr[np.maximum(k, 0)], 0)))
    x = pd.concat(out, ignore_index=True)
    x.to_parquet(ROOT / "artifacts" / "wick_fills_trend.parquet", index=False)
    print(len(x))


if __name__ == "__main__":
    main()
