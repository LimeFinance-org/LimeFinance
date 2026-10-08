# -*- coding: utf-8 -*-
"""
step24_cross_vs_state.py —— 交叉版 vs 状态版 全币对比（含训练/测试）
============================================================
都基于 15m + 波动率过滤(振幅>0.6%) + SL=TP=10%。
状态版(现状): close>ema34 做多 / close<ema34 做空
交叉版:     ema34 上穿做多 / 下穿做空（仅交叉那一根进）
"""
import os, time
import numpy as np
import pandas as pd
from common import DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest

_cfg = {}


def get_df(sym):
    if sym not in _cfg:
        df = add_emas(load_kline(sym, "15m"))
        df["hh_range"] = (df["high"] - df["low"]) / df["close"]
        _cfg[sym] = df
    return _cfg[sym]


def cross_flags(arr):
    """交叉触发：此根为True且上一根为False。用numpy避免pandas shift的object转型bug。"""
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
    else:  # cross: 仅在穿越那一根
        cu = cross_flags(above.values)
        cd = cross_flags(below.values)
        l = (cu & vol.values).astype(bool)
        s = (cd & vol.values).astype(bool)
    return l, s


def run(mode):
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    ncoin = prof = total = 0
    wr, te_wr, net, te_net = [], [], [], []
    for sym in all_coins:
        try:
            df = get_df(sym)
            l, s = signals(df, mode)
            idf = df.index
            cut = idf[int(len(idf) * 0.7)]
            tr, te = idf < cut, idf >= cut
            st = backtest(df, l, s, sl=0.10, tp=0.10)[1]
            if st["trades"] < 30:
                continue
            ncoin += 1; total += st["trades"]
            if st["net"] > 0:
                prof += 1
            st_tr = backtest(df[tr], l[tr], s[tr], sl=0.10, tp=0.10)[1]
            st_te = backtest(df[te], l[te], s[te], sl=0.10, tp=0.10)[1]
            wr.append(st_tr["winrate"]); te_wr.append(st_te["winrate"])
            net.append(st["net"]); te_net.append(st_te["net"])
        except Exception:
            pass
    return {"mode": mode, "n_coins": ncoin, "total_trades": total,
            "pct_profit": round(prof / max(ncoin, 1) * 100, 1),
            "train_wr": round(pd.Series(wr).mean(), 1) if wr else 0,
            "test_wr": round(pd.Series(te_wr).mean(), 1) if te_wr else 0,
            "wr_diff": round((pd.Series(wr).mean() - pd.Series(te_wr).mean()), 1) if (wr and te_wr) else 0,
            "net_full": round(pd.Series(net).mean(), 1) if net else 0,
            "test_net": round(pd.Series(te_net).mean(), 1) if te_net else 0}


def main():
    t0 = time.time()
    rows = [run("state"), run("cross")]
    v = pd.DataFrame(rows)
    v.to_csv(os.path.join(RESULT_DIR, "cross_vs_state.csv"), index=False)
    print("交叉版 vs 状态版（全币 + 训练/测试）：")
    print(v.to_string(index=False))
    print(f"\n总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()