# -*- coding: utf-8 -*-
"""
step23_mtf.py —— 方案A+ 结合小周期确认的 MTF 测试
============================================================
架构：15m 定方向(close vs ema34) + 波动率过滤(振幅>0.6%)，
      再用小周期(5m/3m/1m)在 15m 收盘时刻确认同向趋势才进场。
全币 + 训练/测试切分，对比 15m 单周期基线。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest)

MIN_TRADES = 30
_cache15 = {}
_cache_low = {}


def load15(sym):
    if sym not in _cache15:
        df = load_kline(sym, "15m")
        df = df.copy()
        df["close_time"] = df.index.astype("int64") // 10 ** 6 + 15 * 60000
        df = add_emas(df)
        df["hh_range"] = (df["high"] - df["low"]) / df["close"]
        _cache15[sym] = df
    return _cache15[sym]


def load_low(sym, tf):
    key = (sym, tf)
    if key not in _cache_low:
        df = load_kline(sym, tf)
        df = df.copy()
        df = add_emas(df)
        df["ts_ms"] = df.index.astype("int64") // 10 ** 6
        _cache_low[key] = df
    return _cache_low[key]


def low_confirm(hi, lo, lo_col):
    """对每个15m bar，取收盘时小周期最新 bar 的方向。返回 bool Series。"""
    hi = hi.sort_values("close_time")
    merged = pd.merge_asof(
        hi[["close_time"]], lo[[lo_col, "ts_ms"]],
        left_on="close_time", right_on="ts_ms",
        direction="backward")
    return merged[lo_col].fillna(False).values


def run(name, low_tf=None, sl=0.10, tp=0.10):
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    ncoin = prof = 0
    wr, te_wr, full_net, te_net = [], [], [], []
    for sym in all_coins:
        try:
            df = load15(sym)
            base_l = (df["close"] > df["ema34"]) & (df["hh_range"] > 0.006)
            base_s = (df["close"] < df["ema34"]) & (df["hh_range"] > 0.006)
            if low_tf:
                lo = load_low(sym, low_tf)
                # 小周期方向：close > 自身ema34
                lo["dir"] = lo["close"] > lo["ema34"]
                cf = low_confirm(df, lo, "dir")
                lo_dir = pd.Series(cf, index=df.index)
                l = (base_l & lo_dir).values
                s = (base_s & ~lo_dir).values
            else:
                l, s = base_l.values, base_s.values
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
        run("基线 15m单周期(A+)", None),
        run("MTF: 15m方向 + 5m确认", "5m"),
        run("MTF: 15m方向 + 3m确认", "3m"),
        run("MTF: 15m方向 + 1m确认", "1m"),
    ]
    v = pd.DataFrame(rows)
    v.to_csv(os.path.join(RESULT_DIR, "planA_mtf_validation.csv"), index=False)
    print("方案A+ 小周期确认 MTF 验证（全币 + 训练/测试）：")
    print(v.to_string(index=False))
    print(f"\n总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()