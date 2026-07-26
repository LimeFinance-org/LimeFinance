#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AKEUSDT 1分钟K线 EMA TSS + 超级趋势 叠加策略回测
- EMA TSS 参数固定（与 TradingView 指标一致）
- 超级趋势参数扫描找最佳组合
- 入场：TSS 信号 + 超级趋势同向
- 出场：TP/SL + 30分钟强制平仓
"""

import requests
import numpy as np
import pandas as pd
import time
from datetime import datetime, timedelta
from itertools import product
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils.dataframe import dataframe_to_rows
import os

# ============================================================
# 配置
# ============================================================
SYMBOL = "AKEUSDT"
INTERVAL = "1m"
DAYS = 7
SAVE_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"

# EMA TSS 固定参数（与 TradingView 一致）
TSS_PARAMS = {
    "ema1": 34, "ema2": 60, "ema3": 80, "ema4": 200,
    "atr_len": 14,
    "slope_lb1": 3, "slope_lb2": 5, "slope_lb3": 5, "slope_lb4": 10,
    "slope_dz": 0.05, "slope_full": 0.50,
    "dist_dz": 0.05, "dist_full": 0.30,
    "persist_len": 10,
    "align_w": 30.0, "slope_w": 25.0,
    "dist_w": 25.0, "persist_w": 20.0,
    "strong_th": 80, "trend_th": 65, "weak_th": 40,
}

# 超级趋势参数扫描范围
ST_PERIODS = [7, 10, 14, 20]
ST_MULTIPLIERS = [2.0, 2.5, 3.0, 3.5]

# 出场参数扫描（短线更适合小TP）
TP_OPTIONS = [0.005, 0.008, 0.01, 0.015, 0.02]   # 0.5% / 0.8% / 1% / 1.5% / 2%
SL_OPTIONS = [0.003, 0.005, 0.008]                # 0.3% / 0.5% / 0.8%
MAX_HOLD_BARS = 30  # 30 分钟
FORCE_CLOSE_PROFIT = 0.005  # 30 分钟内利润 < 0.5% 时强制平仓


# ============================================================
# 拉取 K 线
# ============================================================
def fetch_klines(symbol, interval, days):
    url = "https://fapi.binance.com/fapi/v1/klines"
    end_time = int(time.time() * 1000)
    start_time = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
    all_data = []
    current = start_time
    while current < end_time:
        params = {
            "symbol": symbol, "interval": interval,
            "startTime": current, "endTime": end_time, "limit": 1500
        }
        try:
            resp = requests.get(url, params=params, timeout=15)
            data = resp.json()
            if not data:
                break
            all_data.extend(data)
            current = data[-1][0] + 60000
            time.sleep(0.2)
            if len(data) < 1500:
                break
        except Exception as e:
            print(f"  错误: {e}, 重试...")
            time.sleep(2)
    df = pd.DataFrame(all_data, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "qav", "trades", "tbb", "tbq", "ignore"
    ])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    df["datetime"] = pd.to_datetime(df["open_time"], unit="ms")
    df = df.drop_duplicates(subset=["open_time"]).reset_index(drop=True)
    return df


# ============================================================
# EMA TSS 计算
# ============================================================
def calc_ema_tss(df, p):
    close = df["close"]
    ema1 = close.ewm(span=p["ema1"], adjust=False).mean()
    ema2 = close.ewm(span=p["ema2"], adjust=False).mean()
    ema3 = close.ewm(span=p["ema3"], adjust=False).mean()
    ema4 = close.ewm(span=p["ema4"], adjust=False).mean()

    high, low = df["high"], df["low"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    atr = tr.ewm(span=p["atr_len"], adjust=False).mean()

    # 排列分
    a12 = np.where(ema1 > ema2, 1.0, np.where(ema1 < ema2, -1.0, 0.0))
    a23 = np.where(ema2 > ema3, 1.0, np.where(ema2 < ema3, -1.0, 0.0))
    a34 = np.where(ema3 > ema4, 1.0, np.where(ema3 < ema4, -1.0, 0.0))
    align_raw = pd.Series(a12 + a23 + a34, index=df.index)
    align_score = align_raw / 3.0 * p["align_w"]

    # 斜率分
    def normalize(v, dz, full):
        av = np.abs(v)
        r = np.zeros_like(v)
        mask_low = av <= dz
        mask_high = av >= full
        mask_mid = ~mask_low & ~mask_high
        r[mask_low] = 0.0
        r[mask_high] = np.where(v[mask_high] > 0, 1.0, -1.0)
        mag = (av[mask_mid] - dz) / (full - dz)
        r[mask_mid] = np.where(v[mask_mid] > 0, mag, -mag)
        return r

    s1 = np.where(atr != 0, (ema1 - ema1.shift(p["slope_lb1"])) / atr, 0)
    s2 = np.where(atr != 0, (ema2 - ema2.shift(p["slope_lb2"])) / atr, 0)
    s3 = np.where(atr != 0, (ema3 - ema3.shift(p["slope_lb3"])) / atr, 0)
    s4 = np.where(atr != 0, (ema4 - ema4.shift(p["slope_lb4"])) / atr, 0)

    ss1 = normalize(np.nan_to_num(s1), p["slope_dz"], p["slope_full"])
    ss2 = normalize(np.nan_to_num(s2), p["slope_dz"], p["slope_full"])
    ss3 = normalize(np.nan_to_num(s3), p["slope_dz"], p["slope_full"])
    ss4 = normalize(np.nan_to_num(s4), p["slope_dz"], p["slope_full"])

    slope_weighted = ss1 * 0.35 + ss2 * 0.25 + ss3 * 0.20 + ss4 * 0.20
    slope_score = slope_weighted * p["slope_w"]

    # 距离分
    d12 = np.where(atr != 0, (ema1 - ema2) / atr, 0)
    d23 = np.where(atr != 0, (ema2 - ema3) / atr, 0)
    d34 = np.where(atr != 0, (ema3 - ema4) / atr, 0)

    ds12 = normalize(np.nan_to_num(d12), p["dist_dz"], p["dist_full"])
    ds23 = normalize(np.nan_to_num(d23), p["dist_dz"], p["dist_full"])
    ds34 = normalize(np.nan_to_num(d34), p["dist_dz"], p["dist_full"])

    dist_weighted = ds12 * 0.40 + ds23 * 0.30 + ds34 * 0.30
    dist_score = dist_weighted * p["dist_w"]

    # 持续性分
    bull_align = (ema1 > ema2) & (ema2 > ema3) & (ema3 > ema4)
    bear_align = (ema1 < ema2) & (ema2 < ema3) & (ema3 < ema4)
    pl = p["persist_len"]
    bull_count = pd.Series(0, index=df.index, dtype=float)
    bear_count = pd.Series(0, index=df.index, dtype=float)
    for i in range(pl):
        bull_count += bull_align.shift(i).fillna(False).astype(float)
        bear_count += bear_align.shift(i).fillna(False).astype(float)
    persist_raw = (bull_count - bear_count) / pl
    persist_score = persist_raw * p["persist_w"]

    tss = (align_score + slope_score + dist_score + persist_score).clip(-100, 100)

    # 信号
    bull_align_now = bull_align.astype(bool)
    bear_align_now = bear_align.astype(bool)

    # barssince(not bull_align_now) - 计算最近一次非多头距今多少根
    def bars_since_not(condition):
        result = np.full(len(df), np.nan)
        last_not = -1
        for i in range(len(df)):
            if not condition.iloc[i]:
                last_not = i
            if last_not >= 0:
                result[i] = i - last_not
        return pd.Series(result, index=df.index)

    last_not_bull = bars_since_not(bull_align_now)
    last_not_bear = bars_since_not(bear_align_now)

    bull_recent_cross = bull_align_now & last_not_bull.notna() & (last_not_bull <= 9)
    bear_recent_cross = bear_align_now & last_not_bear.notna() & (last_not_bear <= 9)

    # TSS 信号：分数上穿 +65 + 最近10根内有非多头
    tss_bull = (tss > p["trend_th"]) & (tss.shift(1) <= p["trend_th"]) & bull_recent_cross
    tss_bear = (tss < -p["trend_th"]) & (tss.shift(1) >= -p["trend_th"]) & bear_recent_cross

    return {
        "tss": tss, "tss_bull": tss_bull, "tss_bear": tss_bear,
        "bull_align": bull_align_now, "bear_align": bear_align_now,
    }


# ============================================================
# 超级趋势计算
# ============================================================
def calc_supertrend(df, period, multiplier, src_type="hl2"):
    if src_type == "hl2":
        src = (df["high"] + df["low"]) / 2
    elif src_type == "close":
        src = df["close"]
    elif src_type == "hlc3":
        src = (df["high"] + df["low"] + df["close"]) / 3
    else:
        src = (df["high"] + df["low"]) / 2

    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/period, adjust=False).mean()  # ta.atr = RMA = ewm(alpha=1/period)

    up = src - multiplier * atr
    dn = src + multiplier * atr

    up1 = up.shift(1).fillna(up)
    dn1 = dn.shift(1).fillna(dn)

    # Pine: up := close[1] > up1 ? max(up, up1) : up
    up_final = up.copy()
    dn_final = dn.copy()

    for i in range(1, len(df)):
        prev_close = close.iloc[i-1]
        if prev_close > up1.iloc[i]:
            up_final.iloc[i] = max(up.iloc[i], up1.iloc[i])
        else:
            up_final.iloc[i] = up.iloc[i]
        if prev_close < dn1.iloc[i]:
            dn_final.iloc[i] = min(dn.iloc[i], dn1.iloc[i])
        else:
            dn_final.iloc[i] = dn.iloc[i]
        up1.iloc[i] = up_final.iloc[i]  # for next iter
        dn1.iloc[i] = dn_final.iloc[i]

    # trend
    trend = pd.Series(1, index=df.index)
    for i in range(1, len(df)):
        prev_trend = trend.iloc[i-1]
        if prev_trend == -1 and close.iloc[i] > dn1.iloc[i-1]:
            trend.iloc[i] = 1
        elif prev_trend == 1 and close.iloc[i] < up1.iloc[i-1]:
            trend.iloc[i] = -1
        else:
            trend.iloc[i] = prev_trend

    # 翻转信号
    st_bull = (trend == 1) & (trend.shift(1) == -1)
    st_bear = (trend == -1) & (trend.shift(1) == 1)

    return {"trend": trend, "st_bull": st_bull, "st_bear": st_bear}


# ============================================================
# 回测单次
# ============================================================
def backtest(df, tss_data, st_data, tp_pct, sl_pct, max_bars):
    trades = []
    pos = None  # {"side": "long"/"short", "entry": price, "entry_idx": i}

    tss_bull = tss_data["tss_bull"].values
    tss_bear = tss_data["tss_bear"].values
    st_trend = st_data["trend"].values
    close = df["close"].values
    high = df["high"].values
    low = df["low"].values
    dt = df["datetime"].values

    for i in range(len(df)):
        # 先检查现有仓位
        if pos is not None:
            bars_held = i - pos["entry_idx"]
            profit = (high[i] - pos["entry"]) / pos["entry"] if pos["side"] == "long" else (pos["entry"] - low[i]) / pos["entry"]

            # TP
            if pos["side"] == "long" and high[i] >= pos["entry"] * (1 + tp_pct):
                trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 + tp_pct),
                               "exit_reason": "TP", "profit_pct": tp_pct * 100, "bars_held": bars_held,
                               "exit_time": dt[i]})
                pos = None
                continue
            if pos["side"] == "short" and low[i] <= pos["entry"] * (1 - tp_pct):
                trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 - tp_pct),
                               "exit_reason": "TP", "profit_pct": tp_pct * 100, "bars_held": bars_held,
                               "exit_time": dt[i]})
                pos = None
                continue

            # SL
            if pos["side"] == "long" and low[i] <= pos["entry"] * (1 - sl_pct):
                trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 - sl_pct),
                               "exit_reason": "SL", "profit_pct": -sl_pct * 100, "bars_held": bars_held,
                               "exit_time": dt[i]})
                pos = None
                continue
            if pos["side"] == "short" and high[i] >= pos["entry"] * (1 + sl_pct):
                trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 + sl_pct),
                               "exit_reason": "SL", "profit_pct": -sl_pct * 100, "bars_held": bars_held,
                               "exit_time": dt[i]})
                pos = None
                continue

            # 30 分钟强制平仓
            if bars_held >= max_bars:
                cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "long" else (pos["entry"] - close[i]) / pos["entry"]
                if cur_profit < FORCE_CLOSE_PROFIT:
                    trades.append({**pos, "exit_idx": i, "exit_price": close[i],
                                   "exit_reason": "30min_force", "profit_pct": cur_profit * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue

        # 入场信号
        if pos is None:
            # TSS 多头 + 超级趋势多头
            if tss_bull[i] and st_trend[i] == 1:
                pos = {"side": "long", "entry": close[i], "entry_idx": i, "entry_time": dt[i]}
            # TSS 空头 + 超级趋势空头
            elif tss_bear[i] and st_trend[i] == -1:
                pos = {"side": "short", "entry": close[i], "entry_idx": i, "entry_time": dt[i]}

    # 平掉未平仓
    if pos is not None:
        i = len(df) - 1
        cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "long" else (pos["entry"] - close[i]) / pos["entry"]
        trades.append({**pos, "exit_idx": i, "exit_price": close[i],
                       "exit_reason": "end", "profit_pct": cur_profit * 100,
                       "bars_held": i - pos["entry_idx"], "exit_time": dt[i]})

    return trades


# ============================================================
# 主程序
# ============================================================
def main():
    print("=" * 60)
    print("AKEUSDT 1m EMA TSS + 超级趋势 叠加策略回测")
    print("=" * 60)

    os.makedirs(SAVE_DIR, exist_ok=True)

    # 1. 拉取数据
    print(f"\n[1] 拉取 {SYMBOL} {INTERVAL} 最近 {DAYS} 天数据...")
    df = fetch_klines(SYMBOL, INTERVAL, DAYS)
    print(f"  获取 {len(df)} 根K线 ({df['datetime'].iloc[0]} → {df['datetime'].iloc[-1]})")

    # 2. 计算 TSS
    print(f"\n[2] 计算 EMA TSS 分数...")
    tss_data = calc_ema_tss(df, TSS_PARAMS)
    tss_bull_count = tss_data["tss_bull"].sum()
    tss_bear_count = tss_data["tss_bear"].sum()
    print(f"  TSS 多头信号: {tss_bull_count} 个, 空头信号: {tss_bear_count} 个")

    # 3. 参数扫描（超级趋势 + TP/SL）
    print(f"\n[3] 全参数扫描...")
    print(f"  ST 周期: {ST_PERIODS}, ST 乘数: {ST_MULTIPLIERS}")
    print(f"  TP: {[f'{x*100}%' for x in TP_OPTIONS]}")
    print(f"  SL: {[f'{x*100}%' for x in SL_OPTIONS]}")

    results = []
    total_combos = len(ST_PERIODS) * len(ST_MULTIPLIERS) * len(TP_OPTIONS) * len(SL_OPTIONS)
    done = 0
    for period, mult in product(ST_PERIODS, ST_MULTIPLIERS):
        st_data = calc_supertrend(df, period, mult, "hl2")
        for tp_pct, sl_pct in product(TP_OPTIONS, SL_OPTIONS):
            done += 1
            trades = backtest(df, tss_data, st_data, tp_pct, sl_pct, MAX_HOLD_BARS)

            if not trades:
                results.append({
                    "st_period": period, "st_multiplier": mult,
                    "tp_pct": tp_pct * 100, "sl_pct": sl_pct * 100,
                    "trades": 0, "win_rate": 0, "total_pnl": 0,
                    "avg_profit": 0, "max_drawdown": 0, "sharpe": 0,
                    "profit_factor": 0,
                })
                continue

            trades_df = pd.DataFrame(trades)
            wins = (trades_df["profit_pct"] > 0).sum()
            total = len(trades_df)
            win_rate = wins / total * 100
            total_pnl = trades_df["profit_pct"].sum()
            avg_profit = trades_df["profit_pct"].mean()

            # 累计净值与最大回撤
            cum = (1 + trades_df["profit_pct"] / 100).cumprod()
            peak = cum.cummax()
            dd = (cum - peak) / peak
            max_dd = dd.min() * 100

            # 夏普
            if trades_df["profit_pct"].std() > 0:
                sharpe = trades_df["profit_pct"].mean() / trades_df["profit_pct"].std() * np.sqrt(total)
            else:
                sharpe = 0

            # 盈亏比
            gross_profit = trades_df.loc[trades_df["profit_pct"] > 0, "profit_pct"].sum()
            gross_loss = -trades_df.loc[trades_df["profit_pct"] < 0, "profit_pct"].sum()
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else float('inf')

            results.append({
                "st_period": period, "st_multiplier": mult,
                "tp_pct": tp_pct * 100, "sl_pct": sl_pct * 100,
                "trades": total, "win_rate": win_rate,
                "total_pnl": total_pnl, "avg_profit": avg_profit,
                "max_drawdown": max_dd, "sharpe": sharpe,
                "profit_factor": profit_factor,
            })

        print(f"  [{done}/{total_combos}] ST({period},{mult:.1f}) 完成")

    # 4. 找最佳参数（按总收益排序）
    results_df = pd.DataFrame(results)
    results_df = results_df.sort_values("total_pnl", ascending=False).reset_index(drop=True)
    best = results_df.iloc[0]
    print(f"\n[4] 最佳参数:")
    print(f"  ST 周期={best['st_period']}, 乘数={best['st_multiplier']}")
    print(f"  TP={best['tp_pct']:.1f}%, SL={best['sl_pct']:.1f}%")
    print(f"  交易 {best['trades']:.0f} 笔, 胜率 {best['win_rate']:.1f}%, 总收益 {best['total_pnl']:+.2f}%")

    # 5. 用最佳参数跑详细回测
    print(f"\n[5] 用最佳参数生成详细交易记录...")
    st_data = calc_supertrend(df, int(best["st_period"]), float(best["st_multiplier"]), "hl2")
    trades = backtest(df, tss_data, st_data,
                      float(best["tp_pct"]) / 100,
                      float(best["sl_pct"]) / 100, MAX_HOLD_BARS)
    trades_df = pd.DataFrame(trades)

    if not trades_df.empty:
        trades_df["entry_time"] = pd.to_datetime(trades_df["entry_time"])
        trades_df["exit_time"] = pd.to_datetime(trades_df["exit_time"])
        trades_df["entry_price"] = trades_df["entry"].astype(float)
        trades_df = trades_df.drop(columns=["entry", "entry_idx", "exit_idx"])

    # 6. 写入 Excel 报告
    print(f"\n[6] 生成 Excel 报告...")
    report_path = os.path.join(SAVE_DIR, "supertrend_filter_report.xlsx")

    # 列名中文化映射
    results_rename = {
        "st_period": "超级趋势ATR周期",
        "st_multiplier": "超级趋势乘数",
        "tp_pct": "止盈TP(%)",
        "sl_pct": "止损SL(%)",
        "trades": "交易笔数",
        "win_rate": "胜率(%)",
        "total_pnl": "总收益(%)",
        "avg_profit": "平均收益(%)",
        "max_drawdown": "最大回撤(%)",
        "sharpe": "夏普比率",
        "profit_factor": "盈亏比",
    }
    results_df_cn = results_df.rename(columns=results_rename)

    best_df_cn = pd.DataFrame([best]).rename(columns=results_rename)

    # 交易记录列名中文化
    trades_rename = {
        "side": "方向",
        "entry": "入场价",
        "entry_time": "入场时间",
        "entry_price": "入场价",
        "exit_price": "出场价",
        "exit_time": "出场时间",
        "exit_reason": "出场原因",
        "profit_pct": "收益率(%)",
        "bars_held": "持仓分钟",
    }
    exit_reason_map = {
        "TP": "止盈",
        "SL": "止损",
        "30min_force": "30分钟强制平仓",
        "end": "回测结束未平仓",
    }
    side_map = {"long": "做多", "short": "做空"}

    if not trades_df.empty:
        trades_df_cn = trades_df.rename(columns=trades_rename)
        trades_df_cn["方向"] = trades_df_cn["方向"].map(side_map)
        trades_df_cn["出场原因"] = trades_df_cn["出场原因"].map(exit_reason_map)
        # 列顺序调整
        cols_order = ["方向", "入场时间", "出场时间", "入场价", "出场价",
                      "收益率(%)", "持仓分钟", "出场原因"]
        trades_df_cn = trades_df_cn[[c for c in cols_order if c in trades_df_cn.columns]]

    with pd.ExcelWriter(report_path, engine="openpyxl") as writer:
        # 参数扫描结果
        results_df_cn.to_excel(writer, sheet_name="参数扫描", index=False)

        # 最佳参数
        best_df_cn.to_excel(writer, sheet_name="最佳参数", index=False)

        # 交易记录
        if not trades_df.empty:
            trades_df_cn.to_excel(writer, sheet_name="交易记录", index=False)

            # 退出原因统计
            exit_reasons = trades_df_cn["出场原因"].value_counts().reset_index()
            exit_reasons.columns = ["出场原因", "次数"]
            exit_reasons.to_excel(writer, sheet_name="出场原因统计", index=False)

            # 多空统计
            side_stats = trades_df_cn.groupby("方向").agg(
                交易数=("收益率(%)", "count"),
                胜率_百分比=("收益率(%)", lambda x: (x > 0).sum() / len(x) * 100),
                总收益_百分比=("收益率(%)", "sum"),
                平均收益_百分比=("收益率(%)", "mean"),
            ).reset_index()
            side_stats.to_excel(writer, sheet_name="多空统计", index=False)

            # 按出场原因统计收益
            reason_stats = trades_df_cn.groupby("出场原因").agg(
                次数=("收益率(%)", "count"),
                胜率_百分比=("收益率(%)", lambda x: (x > 0).sum() / len(x) * 100),
                总收益_百分比=("收益率(%)", "sum"),
                平均收益_百分比=("收益率(%)", "mean"),
            ).reset_index()
            reason_stats.to_excel(writer, sheet_name="出场原因分析", index=False)
        else:
            pd.DataFrame({"提示": ["无交易记录"]}).to_excel(writer, sheet_name="交易记录", index=False)

    # 调整列宽
    from openpyxl import load_workbook
    wb = load_workbook(report_path)
    for ws in wb.worksheets:
        for col in ws.columns:
            max_len = max(len(str(c.value)) for c in col if c.value is not None)
            ws.column_dimensions[col[0].column_letter].width = max_len + 4

    # 加标题格式
    for ws in wb.worksheets:
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4472C4")
            cell.alignment = Alignment(horizontal="center")
    wb.save(report_path)

    print(f"\n  报告已保存: {report_path}")

    # 汇总
    print("\n" + "=" * 60)
    print("回测汇总")
    print("=" * 60)
    print(f"回测周期: {df['datetime'].iloc[0]} → {df['datetime'].iloc[-1]}")
    print(f"K线数量: {len(df)}")
    print(f"TSS 信号: 多头 {tss_bull_count} 个, 空头 {tss_bear_count} 个")
    print(f"\n最佳超级趋势参数:")
    print(f"  ATR 周期: {best['st_period']}")
    print(f"  ATR 乘数: {best['st_multiplier']}")
    print(f"  TP: {best['tp_pct']:.1f}%")
    print(f"  SL: {best['sl_pct']:.1f}%")
    print(f"\n最佳结果:")
    print(f"  交易笔数: {best['trades']:.0f}")
    print(f"  胜率:     {best['win_rate']:.1f}%")
    print(f"  总收益:   {best['total_pnl']:+.2f}%")
    print(f"  平均收益: {best['avg_profit']:+.2f}%")
    print(f"  最大回撤: {best['max_drawdown']:.2f}%")
    print(f"  夏普比率: {best['sharpe']:.2f}")
    print(f"  盈亏比:   {best['profit_factor']:.2f}")
    print(f"\n报告: {report_path}")


if __name__ == "__main__":
    main()
