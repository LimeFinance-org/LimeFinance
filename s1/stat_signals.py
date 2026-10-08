# -*- coding: utf-8 -*-
"""统计方案A+ 原始信号 vs 实际可执行开仓。"""
import os
from common import DATA_RAW, load_kline, add_emas, backtest

raw = 0
exe = 0
files = [f for f in os.listdir(os.path.join(DATA_RAW, "15m")) if f.endswith("_15m.csv")]
for f in sorted(files):
    sym = f.split("_15m.csv")[0]
    df = add_emas(load_kline(sym, "15m"))
    df["hh_range"] = (df["high"] - df["low"]) / df["close"]
    l = ((df["close"] > df["ema34"]) & (df["hh_range"] > 0.006)).values
    s = ((df["close"] < df["ema34"]) & (df["hh_range"] > 0.006)).values
    raw += int(l.sum() + s.sum())
    tr, st = backtest(df, l, s, sl=0.10, tp=0.10)
    exe += st["trades"]

print(f"覆盖币数: {len(files)}")
print(f"原始信号触发(30天累计): {raw}")
print(f"实际可执行开仓(30天累计): {exe}")
print(f"原始信号日均: {raw/30:.0f}")
print(f"实际可执行日均: {exe/30:.0f}")
print(f"原始->可执行转化率: {exe/raw*100:.1f}%")