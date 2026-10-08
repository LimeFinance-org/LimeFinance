# -*- coding: utf-8 -*-
"""
step25_export_trades.py —— 全币导出 交叉版/状态版 详细交易记录 CSV
============================================================
基于 15m + 波动率过滤(振幅>0.6%) + SL=TP=10%。
每笔记录: symbol, mode, side, 入场时间, 出场时间, 入场价, 出场价, 滑点%, 手续费%, 净收益%
持仓按 bar 为准, 每币同一时间只持一个仓位。
"""
import os, time
import numpy as np
import pandas as pd
from common import DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest

SLIP = 0.001
FEE  = 0.001


def get_df(sym, _cache={}):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["hh_range"] = (df["high"] - df["low"]) / df["close"]
        _cache[sym] = df
    return _cache[sym]


def cross_flags(arr):
    a = np.asarray(arr, dtype=bool)
    prev = np.concatenate([[False], a[:-1]])
    return a & ~prev


def signals(df, mode):
    vol = df["hh_range"] > 0.006
    above = df["close"] > df["ema34"]
    below = df["close"] < df["ema34"]
    if mode == "state":
        l = (above & vol).values
        s = (below & vol).values
    else:  # cross
        cu = cross_flags(above.values)
        cd = cross_flags(below.values)
        l = (cu & vol.values).astype(bool)
        s = (cd & vol.values).astype(bool)
    return l, s


def run(mode):
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    rows = []
    for sym in all_coins:
        try:
            df = get_df(sym)
            l, s = signals(df, mode)
            trades, st = backtest(df, l, s, sl=0.10, tp=0.10)
            if st["trades"] < 30:
                continue
            idx = df.index
            for t in trades:
                rows.append({
                    "symbol": sym,
                    "mode": mode,
                    "side": t["side"],
                    "entry_time": idx[t["ei"]].strftime("%Y-%m-%d %H:%M"),
                    "exit_time": idx[t["xi"]].strftime("%Y-%m-%d %H:%M"),
                    "entry_price": round(t["entry"], 6),
                    "exit_price": round(t["exit"], 6),
                    "slip_pct": round(t["slip"] * 100, 3),
                    "fee_pct": round(t["fee"] * 100, 3),
                    "ret_pct": round(t["ret"] * 100, 3),
                    "ret_pt": round((t["exit"] - t["entry"]) * (1 if t["side"] == "L" else -1), 6),
                })
        except Exception:
            continue
    out = pd.DataFrame(rows)
    return out


def main():
    t0 = time.time()
    for mode in ["state", "cross"]:
        out = run(mode)
        path = os.path.join(RESULT_DIR, f"trades_{mode}.csv")
        out.to_csv(path, index=False)
        print(f"[{mode}] 币数={out['symbol'].nunique()} 笔数={len(out)} "
              f"文件={path}")
    print(f"总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()