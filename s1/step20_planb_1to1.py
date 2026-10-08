# -*- coding: utf-8 -*-
"""
step20_planb_1to1.py —— 方案B(close>EMA34 且 taker>0.55, 只做多) 改 1:1 盈亏比
============================================================
在 1:1 对称 SL=TP 各档位下，全币验证 + 训练/测试切分。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest)

MIN_TRADES = 30
PL = [0.01, 0.03, 0.05, 0.10, 0.15]
_cache = {}


def get_df(sym):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["taker_ratio"] = (df["taker_buy_base"] / df["volume"]).fillna(0.5)
        _cache[sym] = df
    return _cache[sym]


def main():
    t0 = time.time()
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    rows = []
    for pl in PL:
        ncoin = prof = 0
        wr, te_wr, full_net, te_net = [], [], [], []
        for sym in all_coins:
            try:
                df = get_df(sym)
                l = ((df["close"] > df["ema34"]) & (df["taker_ratio"] > 0.55)).values
                s = np.zeros(len(df), bool)
                idf = df.index
                cut = idf[int(len(idf) * 0.7)]
                tr, te = idf < cut, idf >= cut
                st = backtest(df, l, s, sl=pl, tp=pl, long_only=True)[1]
                if st["trades"] < MIN_TRADES:
                    continue
                ncoin += 1
                if st["net"] > 0:
                    prof += 1
                st_tr = backtest(df[tr], l[tr], s[tr], sl=pl, tp=pl, long_only=True)[1]
                st_te = backtest(df[te], l[te], s[te], sl=pl, tp=pl, long_only=True)[1]
                wr.append(st_tr["winrate"]); te_wr.append(st_te["winrate"])
                full_net.append(st["net"]); te_net.append(st_te["net"])
            except Exception:
                pass
        rows.append({
            "sl_tp_pct": pl * 100, "n_coins": ncoin,
            "pct_profit_coins": round(prof / max(ncoin, 1) * 100, 1),
            "avg_winrate_full": round(pd.Series(wr).mean(), 1) if wr else 0,
            "train_winrate": round(pd.Series(wr).mean(), 1) if wr else 0,
            "test_winrate": round(pd.Series(te_wr).mean(), 1) if te_wr else 0,
            "wr_diff": round((pd.Series(wr).mean() - pd.Series(te_wr).mean()), 1) if (wr and te_wr) else 0,
            "avg_net_full": round(pd.Series(full_net).mean(), 2) if full_net else 0,
            "test_net": round(pd.Series(te_net).mean(), 2) if te_net else 0,
        })
    v = pd.DataFrame(rows)
    v.to_csv(os.path.join(RESULT_DIR, "planb_1to1.csv"), index=False)
    print("方案B(只做多,taker>0.55) + 1:1 盈亏比，全币验证：")
    print(v.to_string(index=False))
    print(f"\n总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()