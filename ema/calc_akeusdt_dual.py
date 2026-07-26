#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计算 AKEUSDT 1m 和 5m 双周期 EMA TSS 分数"""

import requests
import numpy as np
import pandas as pd
from datetime import datetime

SYMBOL = "AKEUSDT"
INTERVALS = ["1m", "5m"]
LIMIT = 500

def fetch_klines(symbol, interval, limit):
    url = "https://fapi.binance.com/fapi/v1/klines"
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    resp = requests.get(url, params=params, timeout=15)
    data = resp.json()
    df = pd.DataFrame(data, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "qav", "trades", "tbb", "tbq", "ignore"
    ])
    df["open"] = df["open"].astype(float)
    df["high"] = df["high"].astype(float)
    df["low"] = df["low"].astype(float)
    df["close"] = df["close"].astype(float)
    return df

def ema(series, length):
    return series.ewm(span=length, adjust=False).mean()

def atr(df, length):
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(span=length, adjust=False).mean()

def normalize_score(value, deadzone, full_value):
    abs_val = abs(value)
    if abs_val <= deadzone:
        return 0.0
    elif abs_val >= full_value:
        return 1.0 if value > 0 else -1.0
    else:
        magnitude = (abs_val - deadzone) / (full_value - deadzone)
        return magnitude if value > 0 else -magnitude

def calc_tss(df, params):
    close = df["close"]
    ema1 = ema(close, params["ema1"])
    ema2 = ema(close, params["ema2"])
    ema3 = ema(close, params["ema3"])
    ema4 = ema(close, params["ema4"])
    atr_val = atr(df, params["atr_len"])

    # 排列分
    a12 = np.where(ema1 > ema2, 1.0, np.where(ema1 < ema2, -1.0, 0.0))
    a23 = np.where(ema2 > ema3, 1.0, np.where(ema2 < ema3, -1.0, 0.0))
    a34 = np.where(ema3 > ema4, 1.0, np.where(ema3 < ema4, -1.0, 0.0))
    alignment_raw = pd.Series(a12 + a23 + a34, index=df.index)
    alignment_score = alignment_raw / 3.0 * params["alignment_w"]

    # 斜率分
    slope1 = np.where(atr_val != 0, (ema1 - ema1.shift(params["slope_lb1"])) / atr_val, 0)
    slope2 = np.where(atr_val != 0, (ema2 - ema2.shift(params["slope_lb2"])) / atr_val, 0)
    slope3 = np.where(atr_val != 0, (ema3 - ema3.shift(params["slope_lb3"])) / atr_val, 0)
    slope4 = np.where(atr_val != 0, (ema4 - ema4.shift(params["slope_lb4"])) / atr_val, 0)

    ss1 = pd.Series(slope1).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss2 = pd.Series(slope2).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss3 = pd.Series(slope3).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss4 = pd.Series(slope4).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))

    slope_weighted = ss1 * 0.35 + ss2 * 0.25 + ss3 * 0.20 + ss4 * 0.20
    slope_score = slope_weighted * params["slope_w"]

    # 距离分
    d12 = np.where(atr_val != 0, (ema1 - ema2) / atr_val, 0)
    d23 = np.where(atr_val != 0, (ema2 - ema3) / atr_val, 0)
    d34 = np.where(atr_val != 0, (ema3 - ema4) / atr_val, 0)

    ds12 = pd.Series(d12).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))
    ds23 = pd.Series(d23).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))
    ds34 = pd.Series(d34).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))

    dist_weighted = ds12 * 0.40 + ds23 * 0.30 + ds34 * 0.30
    distance_score = dist_weighted * params["distance_w"]

    # 持续性分
    bull_align = (ema1 > ema2) & (ema2 > ema3) & (ema3 > ema4)
    bear_align = (ema1 < ema2) & (ema2 < ema3) & (ema3 < ema4)
    persist_len = params["persist_len"]
    bull_count = pd.Series(0, index=df.index, dtype=float)
    bear_count = pd.Series(0, index=df.index, dtype=float)
    for i in range(persist_len):
        bull_count += bull_align.shift(i).fillna(False).astype(float)
        bear_count += bear_align.shift(i).fillna(False).astype(float)
    persistence_raw = (bull_count - bear_count) / persist_len
    persistence_score = persistence_raw * params["persist_w"]

    tss = (alignment_score + slope_score + distance_score + persistence_score).clip(-100, 100)

    return {
        "tss": tss, "alignment": alignment_score, "slope": slope_score,
        "distance": distance_score, "persistence": persistence_score,
        "ema1": ema1, "ema2": ema2, "ema3": ema3, "ema4": ema4, "atr": atr_val,
    }

def trend_status(score, strong=80, trend=65, weak=40):
    if score >= strong: return "STRONG BULL 强多"
    elif score >= trend: return "BULL TREND 多头趋势"
    elif score >= weak: return "WEAK BULL 弱多"
    elif score > -weak and score < weak: return "NEUTRAL / RANGE 震荡"
    elif score <= -strong: return "STRONG BEAR 强空"
    elif score <= -trend: return "BEAR TREND 空头趋势"
    elif score <= -weak: return "WEAK BEAR 弱空"
    return "NEUTRAL"

def print_result(interval, df, result):
    last = len(df) - 1
    tss_val = result["tss"].iloc[-1]
    status = trend_status(tss_val)
    close_time = datetime.fromtimestamp(df["close_time"].iloc[-1]/1000).strftime("%H:%M:%S")

    print(f"\n{'='*60}")
    print(f"  【{SYMBOL} {interval}】")
    print(f"  最新K线收盘时间: {close_time}  价格: {df['close'].iloc[-1]:.6f}")
    print(f"{'='*60}")
    print(f"\n  ★ TSS 总分: {tss_val:+.1f}  →  {status}\n")
    print(f"  分项分数:")
    print(f"    Alignment  排列分:  {result['alignment'].iloc[-1]:+.1f} / ±30")
    print(f"    Slope      斜率分:  {result['slope'].iloc[-1]:+.1f} / ±25")
    print(f"    Distance   距离分:  {result['distance'].iloc[-1]:+.1f} / ±25")
    print(f"    Persistence持续分:  {result['persistence'].iloc[-1]:+.1f} / ±20")

    e1, e2, e3, e4 = (result["ema1"].iloc[-1], result["ema2"].iloc[-1],
                       result["ema3"].iloc[-1], result["ema4"].iloc[-1])
    print(f"\n  EMA 值:")
    print(f"    EMA34:  {e1:.6f}")
    print(f"    EMA60:  {e2:.6f}")
    print(f"    EMA80:  {e3:.6f}")
    print(f"    EMA200: {e4:.6f}")
    print(f"    ATR14:  {result['atr'].iloc[-1]:.6f}")

    if e1 > e2 > e3 > e4:
        print(f"    排列: 多头排列 (34>60>80>200) ✓")
    elif e1 < e2 < e3 < e4:
        print(f"    排列: 空头排列 (34<60<80<200) ✓")
    else:
        print(f"    排列: 交叉/震荡")

    # 信号检测
    if len(result["tss"]) >= 2:
        prev = result["tss"].iloc[-2]
        curr = result["tss"].iloc[-1]
        signals = []
        if prev < 65 <= curr: signals.append("T+ 多头信号 (上穿65)")
        if prev > -65 >= curr and prev > -65: signals.append("T- 空头信号 (下穿-65)")
        if prev < 80 <= curr: signals.append("强多信号 (上穿80)")
        if prev > -80 >= curr and prev > -80: signals.append("强空信号 (下穿-80)")
        print(f"\n  信号: {'、'.join(signals) if signals else '无新信号'}")
        print(f"  前一根: {prev:+.1f} → 当前: {curr:+.1f}  变化: {curr-prev:+.1f}")

    # 最近8根变化
    print(f"\n  最近 8 根 K 线 TSS 变化:")
    for i in range(-8, 0):
        v = result["tss"].iloc[i]
        t = datetime.fromtimestamp(df["close_time"].iloc[i]/1000).strftime("%H:%M")
        bar = "█" * int(abs(v) / 5)
        print(f"    {t}  {v:+6.1f}  {'+' if v>=0 else '-'}{bar}")

def main():
    print("=" * 60)
    print(f"  AKEUSDT 双周期 EMA TSS 实时分数")
    print(f"  时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    params = {
        "ema1": 34, "ema2": 60, "ema3": 80, "ema4": 200,
        "atr_len": 14,
        "slope_lb1": 3, "slope_lb2": 5, "slope_lb3": 5, "slope_lb4": 10,
        "slope_dz": 0.05, "slope_full": 0.50,
        "dist_dz": 0.05, "dist_full": 0.30,
        "persist_len": 10,
        "alignment_w": 30.0, "slope_w": 25.0,
        "distance_w": 25.0, "persist_w": 20.0,
    }

    for interval in INTERVALS:
        print(f"\n[获取] {SYMBOL} {interval} K线...")
        try:
            df = fetch_klines(SYMBOL, interval, LIMIT)
            print(f"  获取 {len(df)} 根K线")
            result = calc_tss(df, params)
            print_result(interval, df, result)
        except Exception as e:
            print(f"  错误: {e}")

    # 双周期共振分析
    print(f"\n{'='*60}")
    print(f"  双周期共振分析")
    print(f"{'='*60}")
    try:
        df1m = fetch_klines(SYMBOL, "1m", LIMIT)
        df5m = fetch_klines(SYMBOL, "5m", LIMIT)
        r1 = calc_tss(df1m, params)
        r5 = calc_tss(df5m, params)
        s1 = r1["tss"].iloc[-1]
        s5 = r5["tss"].iloc[-1]

        print(f"\n  1m 分数: {s1:+.1f}  ({trend_status(s1)})")
        print(f"  5m 分数: {s5:+.1f}  ({trend_status(s5)})")

        if s1 > 65 and s5 > 65:
            print(f"\n  ✦✦ 双周期多头共振 - 强做多信号")
        elif s1 < -65 and s5 < -65:
            print(f"\n  ✦✦ 双周期空头共振 - 强做空信号")
        elif s1 > 40 and s5 > 40:
            print(f"\n  ✦ 双周期偏多 - 可轻仓做多")
        elif s1 < -40 and s5 < -40:
            print(f"\n  ✦ 双周期偏空 - 可轻仓做空")
        elif (s1 > 0) != (s5 > 0):
            print(f"\n  ⚠ 周期背离 - 1m和5m方向不一致，谨慎")
        else:
            print(f"\n  ○ 无共振 - 震荡市，建议观望")
    except Exception as e:
        print(f"  共振分析错误: {e}")

if __name__ == "__main__":
    main()
