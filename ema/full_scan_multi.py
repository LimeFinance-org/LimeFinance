#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AKEUSDT 多周期参数全扫描
每个周期扫描：超级趋势参数 × TP/SL 参数
"""
import requests
import numpy as np
import pandas as pd
import time
from datetime import datetime, timedelta
from itertools import product
import os

SYMBOL = "AKEUSDT"
DAYS = 7
SAVE_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"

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

# 每个周期独立的扫描范围（根据波动幅度设计）
SCAN_CONFIG = {
    "1m": {
        "st_periods": [7, 10, 14],
        "st_multipliers": [2.0, 2.5, 3.0],
        "tp_options": [0.005, 0.008, 0.01, 0.015, 0.02],   # 0.5%-2%
        "sl_options": [0.003, 0.005, 0.008, 0.01],          # 0.3%-1%
        "max_bars": 30,
    },
    "3m": {
        "st_periods": [7, 10, 14],
        "st_multipliers": [2.0, 2.5, 3.0],
        "tp_options": [0.005, 0.01, 0.015, 0.02, 0.03],    # 0.5%-3%
        "sl_options": [0.003, 0.005, 0.008, 0.015],         # 0.3%-1.5%
        "max_bars": 10,
    },
    "5m": {
        "st_periods": [7, 10, 14],
        "st_multipliers": [2.0, 2.5, 3.0],
        "tp_options": [0.01, 0.02, 0.03, 0.05, 0.08],       # 1%-8%
        "sl_options": [0.005, 0.01, 0.02, 0.03],            # 0.5%-3%
        "max_bars": 6,
    },
}

FORCE_CLOSE_PROFIT = 0.005


def fetch_klines(symbol, interval, days):
    url = "https://fapi.binance.com/fapi/v1/klines"
    end_time = int(time.time() * 1000)
    start_time = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
    all_data = []
    current = start_time
    while current < end_time:
        params = {"symbol": symbol, "interval": interval,
                  "startTime": current, "endTime": end_time, "limit": 1500}
        try:
            resp = requests.get(url, params=params, timeout=15)
            data = resp.json()
            if not data:
                break
            all_data.extend(data)
            current = data[-1][0] + interval_ms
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

    a12 = np.where(ema1 > ema2, 1.0, np.where(ema1 < ema2, -1.0, 0.0))
    a23 = np.where(ema2 > ema3, 1.0, np.where(ema2 < ema3, -1.0, 0.0))
    a34 = np.where(ema3 > ema4, 1.0, np.where(ema3 < ema4, -1.0, 0.0))
    align_raw = pd.Series(a12 + a23 + a34, index=df.index)
    align_score = align_raw / 3.0 * p["align_w"]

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

    d12 = np.where(atr != 0, (ema1 - ema2) / atr, 0)
    d23 = np.where(atr != 0, (ema2 - ema3) / atr, 0)
    d34 = np.where(atr != 0, (ema3 - ema4) / atr, 0)

    ds12 = normalize(np.nan_to_num(d12), p["dist_dz"], p["dist_full"])
    ds23 = normalize(np.nan_to_num(d23), p["dist_dz"], p["dist_full"])
    ds34 = normalize(np.nan_to_num(d34), p["dist_dz"], p["dist_full"])

    dist_weighted = ds12 * 0.40 + ds23 * 0.30 + ds34 * 0.30
    dist_score = dist_weighted * p["dist_w"]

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

    bull_align_now = bull_align.astype(bool)
    bear_align_now = bear_align.astype(bool)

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

    tss_bull = (tss > p["trend_th"]) & (tss.shift(1) <= p["trend_th"]) & bull_recent_cross
    tss_bear = (tss < -p["trend_th"]) & (tss.shift(1) >= -p["trend_th"]) & bear_recent_cross

    return {"tss": tss, "tss_bull": tss_bull, "tss_bear": tss_bear}


def calc_supertrend(df, period, multiplier):
    src = (df["high"] + df["low"]) / 2
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/period, adjust=False).mean()

    up = src - multiplier * atr
    dn = src + multiplier * atr
    up1 = up.shift(1).fillna(up)
    dn1 = dn.shift(1).fillna(dn)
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
        up1.iloc[i] = up_final.iloc[i]
        dn1.iloc[i] = dn_final.iloc[i]

    trend = pd.Series(1, index=df.index)
    for i in range(1, len(df)):
        prev_trend = trend.iloc[i-1]
        if prev_trend == -1 and close.iloc[i] > dn1.iloc[i-1]:
            trend.iloc[i] = 1
        elif prev_trend == 1 and close.iloc[i] < up1.iloc[i-1]:
            trend.iloc[i] = -1
        else:
            trend.iloc[i] = prev_trend

    return {"trend": trend}


def backtest(df, tss_data, st_data, tp_pct, sl_pct, max_bars):
    trades = []
    pos = None
    tss_bull = tss_data["tss_bull"].values
    tss_bear = tss_data["tss_bear"].values
    st_trend = st_data["trend"].values
    close = df["close"].values
    high = df["high"].values
    low = df["low"].values
    dt = df["datetime"].values

    for i in range(len(df)):
        if pos is not None:
            bars_held = i - pos["entry_idx"]
            if pos["side"] == "long":
                if high[i] >= pos["entry"] * (1 + tp_pct):
                    trades.append({"side": "做多", "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                                   "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                                   "exit_price": pos["entry"] * (1 + tp_pct),
                                   "exit_reason": "止盈", "profit_pct": tp_pct * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue
                if low[i] <= pos["entry"] * (1 - sl_pct):
                    trades.append({"side": "做多", "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                                   "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                                   "exit_price": pos["entry"] * (1 - sl_pct),
                                   "exit_reason": "止损", "profit_pct": -sl_pct * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue
            else:
                if low[i] <= pos["entry"] * (1 - tp_pct):
                    trades.append({"side": "做空", "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                                   "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                                   "exit_price": pos["entry"] * (1 - tp_pct),
                                   "exit_reason": "止盈", "profit_pct": tp_pct * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue
                if high[i] >= pos["entry"] * (1 + sl_pct):
                    trades.append({"side": "做空", "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                                   "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                                   "exit_price": pos["entry"] * (1 + sl_pct),
                                   "exit_reason": "止损", "profit_pct": -sl_pct * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue

            if bars_held >= max_bars:
                cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "做多" else (pos["entry"] - close[i]) / pos["entry"]
                if cur_profit < FORCE_CLOSE_PROFIT:
                    trades.append({"side": pos["side"], "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                                   "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                                   "exit_price": close[i], "exit_reason": "30分钟强制平仓",
                                   "profit_pct": cur_profit * 100, "bars_held": bars_held,
                                   "exit_time": dt[i]})
                    pos = None
                    continue

        if pos is None:
            if tss_bull[i] and st_trend[i] == 1:
                pos = {"side": "做多", "entry": close[i], "entry_idx": i}
            elif tss_bear[i] and st_trend[i] == -1:
                pos = {"side": "做空", "entry": close[i], "entry_idx": i}

    if pos is not None:
        i = len(df) - 1
        cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "做多" else (pos["entry"] - close[i]) / pos["entry"]
        trades.append({"side": pos["side"], "entry": pos["entry"], "entry_idx": pos["entry_idx"],
                       "entry_time": dt[pos["entry_idx"]], "exit_idx": i,
                       "exit_price": close[i], "exit_reason": "回测结束未平仓",
                       "profit_pct": cur_profit * 100, "bars_held": i - pos["entry_idx"],
                       "exit_time": dt[i]})
    return trades


def scan_interval(interval, df, tss_data):
    cfg = SCAN_CONFIG[interval]
    print(f"\n[{interval}] 扫描组合数: {len(cfg['st_periods'])*len(cfg['st_multipliers'])*len(cfg['tp_options'])*len(cfg['sl_options'])}")

    # 缓存所有超级趋势
    st_cache = {}
    for p, m in product(cfg["st_periods"], cfg["st_multipliers"]):
        st_cache[(p, m)] = calc_supertrend(df, p, m)

    results = []
    for p, m in product(cfg["st_periods"], cfg["st_multipliers"]):
        st_data = st_cache[(p, m)]
        for tp, sl in product(cfg["tp_options"], cfg["sl_options"]):
            trades = backtest(df, tss_data, st_data, tp, sl, cfg["max_bars"])
            if not trades:
                continue
            tdf = pd.DataFrame(trades)
            total = len(tdf)
            wins = (tdf["profit_pct"] > 0).sum()
            wr = wins / total * 100
            pnl = tdf["profit_pct"].sum()
            avg = tdf["profit_pct"].mean()
            cum = (1 + tdf["profit_pct"] / 100).cumprod()
            dd = ((cum - cum.cummax()) / cum.cummax()).min() * 100
            std = tdf["profit_pct"].std()
            sharpe = avg / std * np.sqrt(total) if std > 0 else 0
            gp = tdf.loc[tdf["profit_pct"] > 0, "profit_pct"].sum()
            gl = -tdf.loc[tdf["profit_pct"] < 0, "profit_pct"].sum()
            pf = gp / gl if gl > 0 else float('inf')

            results.append({
                "周期": interval, "ST周期": p, "ST乘数": m,
                "止盈TP(%)": tp * 100, "止损SL(%)": sl * 100,
                "交易笔数": total, "胜率(%)": wr, "总收益(%)": pnl,
                "平均收益(%)": avg, "最大回撤(%)": dd, "夏普比率": sharpe, "盈亏比": pf,
            })

    return pd.DataFrame(results)


def main():
    print("=" * 70)
    print(f"AKEUSDT 多周期参数全扫描")
    print("=" * 70)
    os.makedirs(SAVE_DIR, exist_ok=True)

    all_results = []
    best_params = {}
    all_trades = {}

    for interval in ["1m", "3m", "5m"]:
        print(f"\n{'='*60}")
        print(f"  {interval} 周期")
        print(f"{'='*60}")

        print(f"[1] 拉取 {interval} 数据...")
        df = fetch_klines(SYMBOL, interval, DAYS)
        print(f"  获取 {len(df)} 根K线")

        print(f"[2] 计算 TSS...")
        tss_data = calc_ema_tss(df, TSS_PARAMS)
        bull_n = tss_data["tss_bull"].sum()
        bear_n = tss_data["tss_bear"].sum()
        print(f"  TSS 信号: 多 {bull_n} 个, 空 {bear_n} 个")

        print(f"[3] 全参数扫描...")
        results_df = scan_interval(interval, df, tss_data)
        results_df = results_df.sort_values("总收益(%)", ascending=False).reset_index(drop=True)
        best = results_df.iloc[0]
        best_params[interval] = best
        print(f"\n  最佳: ST({best['ST周期']},{best['ST乘数']}), TP={best['止盈TP(%)']:.1f}%, SL={best['止损SL(%)']:.1f}%")
        print(f"  交易 {best['交易笔数']:.0f} 笔, 胜率 {best['胜率(%)']:.1f}%, 总收益 {best['总收益(%)']:+.2f}%, 夏普 {best['夏普比率']:.2f}")

        # 打印 Top 5
        print(f"\n  Top 5 参数:")
        for i, row in results_df.head(5).iterrows():
            print(f"    ST({row['ST周期']},{row['ST乘数']}), TP={row['止盈TP(%)']:.1f}%, SL={row['止损SL(%)']:.1f}%: "
                  f"收益 {row['总收益(%)']:+.2f}%, 胜率 {row['胜率(%)']:.1f}%, 夏普 {row['夏普比率']:.2f}")

        # 用最佳参数生成交易记录
        st_data = calc_supertrend(df, int(best["ST周期"]), float(best["ST乘数"]))
        trades = backtest(df, tss_data, st_data,
                         float(best["止盈TP(%)"]) / 100,
                         float(best["止损SL(%)"]) / 100,
                         SCAN_CONFIG[interval]["max_bars"])
        trades_df = pd.DataFrame(trades)
        if not trades_df.empty:
            trades_df["entry_time"] = pd.to_datetime(trades_df["entry_time"])
            trades_df["exit_time"] = pd.to_datetime(trades_df["exit_time"])
            trades_df = trades_df.rename(columns={
                "entry": "入场价", "entry_time": "入场时间",
                "exit_price": "出场价", "exit_time": "出场时间",
                "exit_reason": "出场原因", "profit_pct": "收益率(%)",
                "bars_held": "持仓根数", "side": "方向"
            })
            trades_df = trades_df.drop(columns=["entry_idx", "exit_idx"], errors="ignore")
        all_trades[interval] = trades_df
        all_results.append(results_df)

    # 汇总
    print("\n" + "=" * 70)
    print("三周期最佳参数对比")
    print("=" * 70)
    summary = pd.DataFrame([best_params[i] for i in ["1m", "3m", "5m"]])
    print(summary.to_string(index=False))

    # 写 Excel
    report_path = os.path.join(SAVE_DIR, "full_scan_report.xlsx")
    with pd.ExcelWriter(report_path, engine="openpyxl") as writer:
        summary.to_excel(writer, sheet_name="三周期最佳对比", index=False)
        for interval in ["1m", "3m", "5m"]:
            all_results_dict = {r.iloc[0, 0]: r for r in all_results}
            all_results_dict[interval].to_excel(writer, sheet_name=f"{interval}全扫描", index=False)
            all_trades[interval].to_excel(writer, sheet_name=f"{interval}交易记录", index=False)

    # 格式化
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = load_workbook(report_path)
    for ws in wb.worksheets:
        for col in ws.columns:
            max_len = max(len(str(c.value)) for c in col if c.value is not None)
            ws.column_dimensions[col[0].column_letter].width = max_len + 4
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4472C4")
            cell.alignment = Alignment(horizontal="center")
    wb.save(report_path)

    print(f"\n报告已保存: {report_path}")


if __name__ == "__main__":
    main()
