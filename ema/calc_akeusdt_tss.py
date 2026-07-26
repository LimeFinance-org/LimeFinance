#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计算 AKEUSDT 当前 EMA TSS 分数
完全按照 ema tss.txt 代码逻辑实现
"""

import requests
import numpy as np
import pandas as pd
from datetime import datetime

SYMBOL = "AKEUSDT"
INTERVAL = "1m"  # 1分钟K线
LIMIT = 500      # 取500根，够算EMA200和持续性

def fetch_klines(symbol, interval, limit):
    """从币安获取K线"""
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
    high = df["high"]
    low = df["low"]
    close = df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(span=length, adjust=False).mean()

def normalize_score(value, deadzone, full_value):
    """标准化到 -1 ~ +1"""
    abs_val = abs(value)
    if abs_val <= deadzone:
        return 0.0
    elif abs_val >= full_value:
        return 1.0 if value > 0 else -1.0
    else:
        magnitude = (abs_val - deadzone) / (full_value - deadzone)
        return magnitude if value > 0 else -magnitude

def calc_tss(df, params):
    """计算 TSS 分数 - 完全按照 ema tss.txt 逻辑"""
    close = df["close"]

    # EMA
    ema1 = ema(close, params["ema1"])  # 34
    ema2 = ema(close, params["ema2"])  # 60
    ema3 = ema(close, params["ema3"])  # 80
    ema4 = ema(close, params["ema4"])  # 200
    atr_val = atr(df, params["atr_len"])  # 14

    # ========== 1. 排列分 ==========
    a12 = np.where(ema1 > ema2, 1.0, np.where(ema1 < ema2, -1.0, 0.0))
    a23 = np.where(ema2 > ema3, 1.0, np.where(ema2 < ema3, -1.0, 0.0))
    a34 = np.where(ema3 > ema4, 1.0, np.where(ema3 < ema4, -1.0, 0.0))
    alignment_raw = pd.Series(a12 + a23 + a34, index=df.index)
    alignment_score = alignment_raw / 3.0 * params["alignment_w"]  # ±30

    # ========== 2. 斜率分 ==========
    # (ema - ema[lookback]) / atr
    slope1 = np.where(atr_val != 0,
                      (ema1 - ema1.shift(params["slope_lb1"])) / atr_val, 0)
    slope2 = np.where(atr_val != 0,
                      (ema2 - ema2.shift(params["slope_lb2"])) / atr_val, 0)
    slope3 = np.where(atr_val != 0,
                      (ema3 - ema3.shift(params["slope_lb3"])) / atr_val, 0)
    slope4 = np.where(atr_val != 0,
                      (ema4 - ema4.shift(params["slope_lb4"])) / atr_val, 0)

    ss1 = pd.Series(slope1).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss2 = pd.Series(slope2).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss3 = pd.Series(slope3).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))
    ss4 = pd.Series(slope4).apply(lambda x: normalize_score(x, params["slope_dz"], params["slope_full"]))

    slope_weighted = ss1 * 0.35 + ss2 * 0.25 + ss3 * 0.20 + ss4 * 0.20
    slope_score = slope_weighted * params["slope_w"]  # ±25

    # ========== 3. 距离分 ==========
    d12 = np.where(atr_val != 0, (ema1 - ema2) / atr_val, 0)
    d23 = np.where(atr_val != 0, (ema2 - ema3) / atr_val, 0)
    d34 = np.where(atr_val != 0, (ema3 - ema4) / atr_val, 0)

    ds12 = pd.Series(d12).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))
    ds23 = pd.Series(d23).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))
    ds34 = pd.Series(d34).apply(lambda x: normalize_score(x, params["dist_dz"], params["dist_full"]))

    dist_weighted = ds12 * 0.40 + ds23 * 0.30 + ds34 * 0.30
    distance_score = dist_weighted * params["distance_w"]  # ±25

    # ========== 4. 持续性分 ==========
    bull_align = (ema1 > ema2) & (ema2 > ema3) & (ema3 > ema4)
    bear_align = (ema1 < ema2) & (ema2 < ema3) & (ema3 < ema4)

    persist_len = params["persist_len"]
    bull_count = pd.Series(0, index=df.index)
    bear_count = pd.Series(0, index=df.index)

    for i in range(persist_len):
        bull_count += bull_align.shift(i).fillna(False).astype(int)
        bear_count += bear_align.shift(i).fillna(False).astype(int)

    persistence_raw = (bull_count - bear_count) / persist_len
    persistence_score = persistence_raw * params["persist_w"]  # ±20

    # ========== 总分 ==========
    tss = alignment_score + slope_score + distance_score + persistence_score
    tss = tss.clip(-100, 100)

    return {
        "tss": tss,
        "alignment": alignment_score,
        "slope": slope_score,
        "distance": distance_score,
        "persistence": persistence_score,
        "ema1": ema1, "ema2": ema2, "ema3": ema3, "ema4": ema4,
        "atr": atr_val,
    }

def trend_status(score, strong=80, trend=65, weak=40):
    """返回趋势状态文字"""
    if score >= strong:
        return "STRONG BULL 强多"
    elif score >= trend:
        return "BULL TREND 多头趋势"
    elif score >= weak:
        return "WEAK BULL 弱多"
    elif score > -weak and score < weak:
        return "NEUTRAL / RANGE 震荡"
    elif score <= -strong:
        return "STRONG BEAR 强空"
    elif score <= -trend:
        return "BEAR TREND 空头趋势"
    elif score <= -weak:
        return "WEAK BEAR 弱空"
    return "NEUTRAL"

def main():
    print("=" * 60)
    print(f"  AKEUSDT EMA TSS 实时分数计算")
    print(f"  时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    # 默认参数（代码默认值）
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

    print(f"\n[1] 获取 {SYMBOL} {INTERVAL} K线数据...")
    df = fetch_klines(SYMBOL, INTERVAL, LIMIT)
    print(f"    获取 {len(df)} 根K线")
    print(f"    最新价格: {df['close'].iloc[-1]:.6f}")
    print(f"    最新时间: {datetime.fromtimestamp(df['close_time'].iloc[-1]/1000).strftime('%H:%M:%S')}")

    print(f"\n[2] 计算 TSS 分数（默认参数）...")
    result = calc_tss(df, params)

    # 最新一根的分数
    last_idx = len(df) - 1
    tss_val = result["tss"].iloc[-1]
    align_val = result["alignment"].iloc[-1]
    slope_val = result["slope"].iloc[-1]
    dist_val = result["distance"].iloc[-1]
    persist_val = result["persistence"].iloc[-1]

    status = trend_status(tss_val)

    print(f"\n" + "=" * 60)
    print(f"  当前 TSS 分数: {tss_val:+.1f}")
    print(f"  趋势状态: {status}")
    print(f"=" * 60)
    print(f"\n  分项分数:")
    print(f"    Alignment  排列分:  {align_val:+.1f} / ±30")
    print(f"    Slope      斜率分:  {slope_val:+.1f} / ±25")
    print(f"    Distance   距离分:  {dist_val:+.1f} / ±25")
    print(f"    Persistence持续分:  {persist_val:+.1f} / ±20")
    print(f"\n  EMA 值:")
    print(f"    EMA34:  {result['ema1'].iloc[-1]:.6f}")
    print(f"    EMA60:  {result['ema2'].iloc[-1]:.6f}")
    print(f"    EMA80:  {result['ema3'].iloc[-1]:.6f}")
    print(f"    EMA200: {result['ema4'].iloc[-1]:.6f}")
    print(f"    ATR14:  {result['atr'].iloc[-1]:.6f}")

    # 排列状态
    e1, e2, e3, e4 = (result["ema1"].iloc[-1], result["ema2"].iloc[-1],
                       result["ema3"].iloc[-1], result["ema4"].iloc[-1])
    if e1 > e2 > e3 > e4:
        print(f"\n  排列: 多头排列 (34>60>80>200) ✓")
    elif e1 < e2 < e3 < e4:
        print(f"\n  排列: 空头排列 (34<60<80<200) ✓")
    else:
        print(f"\n  排列: 交叉/震荡")

    # 最近10根分数变化
    print(f"\n  最近 10 根 K 线 TSS 变化:")
    for i in range(-10, 0):
        v = result["tss"].iloc[i]
        t = datetime.fromtimestamp(df["close_time"].iloc[i]/1000).strftime("%H:%M")
        bar = "█" * int(abs(v) / 5)
        sign = "+" if v >= 0 else "-"
        print(f"    {t}  {v:+6.1f}  {sign}{bar}")

    # 信号检测
    print(f"\n  信号检测:")
    if len(result["tss"]) >= 2:
        prev = result["tss"].iloc[-2]
        curr = result["tss"].iloc[-1]
        if prev < 65 <= curr:
            print(f"    ✦ T+ 信号触发! (上穿 65)")
        elif prev < -65 >= curr and prev > -65:
            print(f"    ✦ T- 信号触发! (下穿 -65)")
        elif prev < 80 <= curr:
            print(f"    ✦ 强多信号触发! (上穿 80)")
        elif prev > -80 >= curr and prev < -80:
            print(f"    ✦ 强空信号触发! (下穿 -80)")
        else:
            print(f"    无新信号 (前一根: {prev:+.1f} → 当前: {curr:+.1f})")

if __name__ == "__main__":
    main()
