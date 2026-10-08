# -*- coding: utf-8 -*-
"""
step22_opt_planA.py —— 方案A优化验证：波动率过滤 + 距EMA200距离过滤
============================================================
在方案A(close>EMA34, 双向, SL=TP=10%)基础上，叠加两类过滤，
全币 + 训练/测试切分 验证是否稳健(非过拟合)。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest)

MIN_TRADES = 30
_cache = {}


def get_df(sym):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["taker_ratio"] = (df["taker_buy_base"] / df["volume"]).fillna(0.5)
        df["hh_range"] = (df["high"] - df["low"]) / df["close"]
        df["dist200"] = (df["close"] / df["ema200"] - 1).abs()
        _cache[sym] = df
    return _cache[sym]


def run_all(name, vol_floor, dist_floor, sl=0.10, tp=0.10):
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    ncoin = prof = 0
    wr, te_wr, full_net, te_net = [], [], [], []
    for sym in all_coins:
        try:
            df = get_df(sym)
            base_l = df["close"] > df["ema34"]
            base_s = df["close"] < df["ema34"]
            vf = df["hh_range"] > vol_floor
            dfilter = df["dist200"] > dist_floor
            l = (base_l & vf & dfilter).values
            s = (base_s & vf & dfilter).values
            idf = df.index
            cut = idf[int(len(idf) * 0.7)]
            tr, te = idf < cut, idf >= cut
            st = backtest(df, l, s, sl=sl, tp=tp)[1]
            if st["trades"] < MIN_TRADES:
                continue
            ncoin += 1
            if st["net"] > 0:
                prof += 1
            st_tr = backtest(df[tr], l[tr], s[tr], sl=sl, tp=tp)[1]
            st_te = backtest(df[te], l[te], s[te], sl=sl, tp=tp)[1]
            wr.append(st_tr["winrate"]); te_wr.append(st_te["winrate"])
            full_net.append(st["net"]); te_net.append(st_te["net"])
        except Exception:
            pass
    return {
        "name": name, "n_coins": ncoin,
        "pct_profit": round(prof / max(ncoin, 1) * 100, 1),
        "train_wr": round(pd.Series(wr).mean(), 1) if wr else 0,
        "test_wr": round(pd.Series(te_wr).mean(), 1) if te_wr else 0,
        "wr_diff": round((pd.Series(wr).mean() - pd.Series(te_wr).mean()), 1) if (wr and te_wr) else 0,
        "net_full": round(pd.Series(full_net).mean(), 1) if full_net else 0,
        "test_net": round(pd.Series(te_net).mean(), 1) if te_net else 0,
    }


def main():
    t0 = time.time()
    rows = [
        run_all("基线 方案A (无过滤)", 0.0, 0.0),
        run_all("+ 波动率>0.006", 0.006, 0.0),
        run_all("+ 波动率>0.008", 0.008, 0.0),
        run_all("+ 距EMA200>2%", 0.0, 0.02),
        run_all("+ 波动率>0.006 & 距EMA200>2%", 0.006, 0.02),
        run_all("+ 波动率>0.008 & 距EMA200>2%", 0.008, 0.02),
    ]
    v = pd.DataFrame(rows)
    v.to_csv(os.path.join(RESULT_DIR, "planA_opt_validation.csv"), index=False)
    print("方案A 优化验证（全币 + 训练/测试切分）：")
    print(v.to_string(index=False))
    print("\n判定标准：test_wr 高 且 wr_diff 小(训练≈测试) 且 net_full>0 → 稳健有效")
    print(f"总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()