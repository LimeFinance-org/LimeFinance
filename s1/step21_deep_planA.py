# -*- coding: utf-8 -*-
"""
step21_deep_planA.py —— 方案A(close>EMA34 双向, SL=TP=10%) 深度归因
============================================================
分段分析：方向 / 出场原因 / 进场regime(相对EMA200) / 持仓时长 /
         taker买卖比 / 波动率，定位亏损来源与盈利驱动。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas, backtest)

_cache = {}


def get_df(sym):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["taker_ratio"] = (df["taker_buy_base"] / df["volume"]).fillna(0.5)
        df["hh_range"] = (df["high"] - df["low"]) / df["close"]  # 每根振幅
        _cache[sym] = df
    return _cache[sym]


def enrich(trades, df, sl, tp):
    rows = []
    for t in trades:
        e = df.iloc[t["ei"]]; x = df.iloc[t["xi"]]
        if t["side"] == "L":
            if x["low"] <= t["entry"] * (1 - sl):
                reason = "SL"
            elif x["high"] >= t["entry"] * (1 + tp):
                reason = "TP"
            else:
                reason = "FLIP"
        else:
            if x["high"] >= t["entry"] * (1 + sl):
                reason = "SL"
            elif x["low"] <= t["entry"] * (1 - tp):
                reason = "TP"
            else:
                reason = "FLIP"
        rows.append({
            "ret": t["ret"], "side": t["side"], "bars": t["bars"], "reason": reason,
            "regime": "bull" if e["close"] > e["ema200"] else "bear",
            "taker": e["taker_ratio"], "vol": e["hh_range"],
            "dist_ema200": (e["close"] / e["ema200"] - 1) * 100,
        })
    return rows


def seg(df2, label):
    n = len(df2)
    if n == 0:
        return
    wr = (df2["ret"] > 0).mean() * 100
    net = df2["ret"].sum() * 100
    avg = df2["ret"].mean() * 100
    print(f"  {label:<46} n={n:<6} 胜率={wr:5.1f}%  净利={net:+8.1f}%  单笔={avg:+.3f}%")


def main():
    t0 = time.time()
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    all_rows = []
    sl = tp = 0.10
    print(f"方案A 全币深度归因（{len(all_coins)}币, SL=TP=10%）\n")
    print("=" * 78)
    for sym in all_coins:
        try:
            df = get_df(sym)
            l = (df["close"] > df["ema34"]).values
            s = (df["close"] < df["ema34"]).values
            trades, _ = backtest(df, l, s, sl=sl, tp=tp)
            all_rows += enrich(trades, df, sl, tp)
        except Exception:
            pass
    T = pd.DataFrame(all_rows)
    T.to_csv(os.path.join(RESULT_DIR, "planA_trades_deep.csv"), index=False)
    print(f"总交易 {len(T)} 笔\n")
    seg(T, "【全部】")
    print("-" * 78)
    print("\n① 按方向：")
    seg(T[T.side == "L"], "多 LONG")
    seg(T[T.side == "S"], "空 SHORT")
    print("\n② 按出场原因：")
    for r in ["TP", "SL", "FLIP"]:
        seg(T[T.reason == r], f"出场原因={r}")
    print("\n③ 按进场regime（close vs EMA200）：")
    seg(T[T.regime == "bull"], "顺多头 regime 进场")
    seg(T[T.regime == "bear"], "顺空头 regime 进场")
    print("\n④ 按方向×regime：")
    for sd in ["L", "S"]:
        for rg in ["bull", "bear"]:
            seg(T[(T.side == sd) & (T.regime == rg)], f"{'多' if sd=='L' else '空'} × {'多头' if rg=='bull' else '空头'}regime")
    print("\n⑤ 按持仓时长bars：")
    for lo, hi in [(0, 5), (5, 15), (15, 40), (40, 100), (100, 10 ** 9)]:
        seg(T[(T.bars >= lo) & (T.bars < hi)], f"持仓 {lo}-{hi} 根")
    print("\n⑥ 按进场taker买卖比：")
    for lo, hi in [(0, .45), (.45, .50), (.50, .55), (.55, 1.0)]:
        seg(T[(T.taker >= lo) & (T.taker < hi)], f"taker {lo}-{hi}")
    print("\n⑦ 按单根振幅vol(波动率, 跨币按分位)：")
    q = T["vol"].quantile([0.33, 0.66])
    lo1, hi1 = q.iloc[0], q.iloc[1]
    seg(T[T.vol <= lo1], f"低波动 ≤{lo1:.4f}")
    seg(T[(T.vol > lo1) & (T.vol <= hi1)], f"中波动 {lo1:.4f}-{hi1:.4f}")
    seg(T[T.vol > hi1], f"高波动 >{hi1:.4f}")
    print("\n⑧ 按距EMA200距离(趋势强度)：")
    for lo, hi in [(-10, -2), (-2, 0), (0, 2), (2, 10)]:
        seg(T[(T.dist_ema200 >= lo) & (T.dist_ema200 < hi)], f"距EMA200 {lo:+.0f}%~{hi:+.0f}%")
    print("\n" + "=" * 78)
    print(f"耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()