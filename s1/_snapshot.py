# -*- coding: utf-8 -*-
"""打印 TUTUSDT 最近 15m 与 5m 的 EMA 快照，用于构造开平仓示例。"""
import sys
sys.path.insert(0, ".")
from common import load_kline, add_emas

h = add_emas(load_kline("TUTUSDT", "15m"))
l = add_emas(load_kline("TUTUSDT", "5m"))

def show(df, n, name):
    print("=== " + name + " (最新" + str(n) + "根) ===")
    d = df.tail(n)
    for t, r in d.iterrows():
        regime = "LONG" if r["close"] > r["ema200"] else "SHORT"
        # 5m 用 EMA34 上行作择时（ema34 相对前验证）
        print("%s close=%.6f e34=%.6f e60=%.6f e80=%.6f e200=%.6f regime=%s" % (
            t.strftime("%m-%d %H:%M"), r["close"], r["ema34"], r["ema60"],
            r["ema80"], r["ema200"], regime))

show(h, 6, "15m HTF")
print()
show(l, 10, "5m LTF")