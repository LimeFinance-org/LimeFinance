#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AKEUSDT 多周期回测（3m / 5m）
使用 1m K 线找到的最佳参数：
  - 超级趋势 ATR 周期=7, 乘数=2.0
  - TP=0.5%, SL=0.3%
  - 最大持仓 30 分钟（按 K 线根数自适应：3m=10根, 5m=6根）
"""

import requests
import numpy as np
import pandas as pd
import time
from datetime import datetime, timedelta
import os

# ============================================================
# 配置
# ============================================================
SYMBOL = "AKEUSDT"
DAYS = 7
SAVE_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"

# 1m 找到的最佳参数
BEST_ST_PERIOD = 7
BEST_ST_MULTIPLIER = 2.0
BEST_TP = 0.05   # 5%
BEST_SL = 0.03   # 3%
FORCE_CLOSE_PROFIT = 0.005  # 30 分钟内利润 < 0.5% 时强制平仓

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


# ============================================================
# 拉取 K 线
# ============================================================
def fetch_klines(symbol, interval, days):
    url = "https://fapi.binance.com/fapi/v1/klines"
    end_time = int(time.time() * 1000)
    start_time = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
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
    else:
        src = df["close"]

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


# ============================================================
# 回测
# ============================================================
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
                    trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 + tp_pct),
                                   "exit_reason": "TP", "profit_pct": tp_pct * 100, "bars_held": bars_held,
                                   "exit_time": dt[i]})
                    pos = None
                    continue
                if low[i] <= pos["entry"] * (1 - sl_pct):
                    trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 - sl_pct),
                                   "exit_reason": "SL", "profit_pct": -sl_pct * 100, "bars_held": bars_held,
                                   "exit_time": dt[i]})
                    pos = None
                    continue
            else:  # short
                if low[i] <= pos["entry"] * (1 - tp_pct):
                    trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 - tp_pct),
                                   "exit_reason": "TP", "profit_pct": tp_pct * 100, "bars_held": bars_held,
                                   "exit_time": dt[i]})
                    pos = None
                    continue
                if high[i] >= pos["entry"] * (1 + sl_pct):
                    trades.append({**pos, "exit_idx": i, "exit_price": pos["entry"] * (1 + sl_pct),
                                   "exit_reason": "SL", "profit_pct": -sl_pct * 100, "bars_held": bars_held,
                                   "exit_time": dt[i]})
                    pos = None
                    continue

            if bars_held >= max_bars:
                cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "long" else (pos["entry"] - close[i]) / pos["entry"]
                if cur_profit < FORCE_CLOSE_PROFIT:
                    trades.append({**pos, "exit_idx": i, "exit_price": close[i],
                                   "exit_reason": "30min_force", "profit_pct": cur_profit * 100,
                                   "bars_held": bars_held, "exit_time": dt[i]})
                    pos = None
                    continue

        if pos is None:
            if tss_bull[i] and st_trend[i] == 1:
                pos = {"side": "long", "entry": close[i], "entry_idx": i, "entry_time": dt[i]}
            elif tss_bear[i] and st_trend[i] == -1:
                pos = {"side": "short", "entry": close[i], "entry_idx": i, "entry_time": dt[i]}

    if pos is not None:
        i = len(df) - 1
        cur_profit = (close[i] - pos["entry"]) / pos["entry"] if pos["side"] == "long" else (pos["entry"] - close[i]) / pos["entry"]
        trades.append({**pos, "exit_idx": i, "exit_price": close[i],
                       "exit_reason": "end", "profit_pct": cur_profit * 100,
                       "bars_held": i - pos["entry_idx"], "exit_time": dt[i]})

    return trades


# ============================================================
# 单周期回测
# ============================================================
def run_single_interval(interval):
    print(f"\n{'=' * 60}")
    print(f"回测周期: {interval}")
    print(f"{'=' * 60}")

    # 30 分钟对应的 K 线根数
    max_bars_map = {"1m": 30, "3m": 10, "5m": 6}
    max_bars = max_bars_map[interval]

    print(f"\n[1] 拉取 {SYMBOL} {interval} 最近 {DAYS} 天数据...")
    df = fetch_klines(SYMBOL, interval, DAYS)
    print(f"  获取 {len(df)} 根K线 ({df['datetime'].iloc[0]} → {df['datetime'].iloc[-1]})")

    print(f"\n[2] 计算 EMA TSS 分数...")
    tss_data = calc_ema_tss(df, TSS_PARAMS)
    tss_bull_count = tss_data["tss_bull"].sum()
    tss_bear_count = tss_data["tss_bear"].sum()
    print(f"  TSS 多头信号: {tss_bull_count} 个, 空头信号: {tss_bear_count} 个")

    print(f"\n[3] 计算超级趋势 (周期={BEST_ST_PERIOD}, 乘数={BEST_ST_MULTIPLIER})...")
    st_data = calc_supertrend(df, BEST_ST_PERIOD, BEST_ST_MULTIPLIER, "hl2")
    st_bull_count = (st_data["trend"] == 1).sum()
    st_bear_count = (st_data["trend"] == -1).sum()
    print(f"  超级趋势多头K线: {st_bull_count} 根, 空头K线: {st_bear_count} 根")

    print(f"\n[4] 回测 (TP={BEST_TP*100}%, SL={BEST_SL*100}%, 最大持仓={max_bars}根/{30}分钟)...")
    trades = backtest(df, tss_data, st_data, BEST_TP, BEST_SL, max_bars)

    if not trades:
        print("  无交易记录")
        return None

    trades_df = pd.DataFrame(trades)
    wins = (trades_df["profit_pct"] > 0).sum()
    total = len(trades_df)
    win_rate = wins / total * 100
    total_pnl = trades_df["profit_pct"].sum()
    avg_profit = trades_df["profit_pct"].mean()

    cum = (1 + trades_df["profit_pct"] / 100).cumprod()
    peak = cum.cummax()
    dd = (cum - peak) / peak
    max_dd = dd.min() * 100

    if trades_df["profit_pct"].std() > 0:
        sharpe = trades_df["profit_pct"].mean() / trades_df["profit_pct"].std() * np.sqrt(total)
    else:
        sharpe = 0

    gross_profit = trades_df.loc[trades_df["profit_pct"] > 0, "profit_pct"].sum()
    gross_loss = -trades_df.loc[trades_df["profit_pct"] < 0, "profit_pct"].sum()
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float('inf')

    # 多空分别
    longs = trades_df[trades_df["side"] == "long"]
    shorts = trades_df[trades_df["side"] == "short"]
    long_wr = (longs["profit_pct"] > 0).sum() / len(longs) * 100 if len(longs) > 0 else 0
    short_wr = (shorts["profit_pct"] > 0).sum() / len(shorts) * 100 if len(shorts) > 0 else 0
    long_pnl = longs["profit_pct"].sum() if len(longs) > 0 else 0
    short_pnl = shorts["profit_pct"].sum() if len(shorts) > 0 else 0

    print(f"\n  交易笔数: {total}")
    print(f"  胜率:     {win_rate:.1f}%")
    print(f"  总收益:   {total_pnl:+.2f}%")
    print(f"  平均收益: {avg_profit:+.2f}%")
    print(f"  最大回撤: {max_dd:.2f}%")
    print(f"  夏普比率: {sharpe:.2f}")
    print(f"  盈亏比:   {profit_factor:.2f}")
    print(f"\n  做多: {len(longs)} 笔, 胜率 {long_wr:.1f}%, 收益 {long_pnl:+.2f}%")
    print(f"  做空: {len(shorts)} 笔, 胜率 {short_wr:.1f}%, 收益 {short_pnl:+.2f}%")

    # 退出原因
    print(f"\n  出场原因:")
    for reason, count in trades_df["exit_reason"].value_counts().items():
        reason_cn = {"TP": "止盈", "SL": "止损", "30min_force": "30分钟强制平仓", "end": "回测结束未平仓"}.get(reason, reason)
        sub = trades_df[trades_df["exit_reason"] == reason]
        sub_pnl = sub["profit_pct"].sum()
        print(f"    {reason_cn}: {count} 次, 收益 {sub_pnl:+.2f}%")

    return {
        "interval": interval,
        "klines": len(df),
        "trades": total,
        "win_rate": win_rate,
        "total_pnl": total_pnl,
        "avg_profit": avg_profit,
        "max_drawdown": max_dd,
        "sharpe": sharpe,
        "profit_factor": profit_factor,
        "long_count": len(longs),
        "long_win_rate": long_wr,
        "long_pnl": long_pnl,
        "short_count": len(shorts),
        "short_win_rate": short_wr,
        "short_pnl": short_pnl,
        "trades_df": trades_df,
    }


# ============================================================
# 主程序
# ============================================================
def main():
    print("=" * 60)
    print(f"AKEUSDT 多周期回测")
    print(f"使用 1m 最佳参数: ST({BEST_ST_PERIOD},{BEST_ST_MULTIPLIER}), TP={BEST_TP*100}%, SL={BEST_SL*100}%")
    print("=" * 60)

    os.makedirs(SAVE_DIR, exist_ok=True)

    all_results = []
    all_trades = {}

    for interval in ["3m", "5m"]:
        result = run_single_interval(interval)
        if result:
            all_results.append({k: v for k, v in result.items() if k != "trades_df"})
            all_trades[interval] = result["trades_df"]

    # 1m 数据来自上次回测结果，这里也跑一次做对比
    print("\n" + "=" * 60)
    print("对比基准: 1m 周期")
    print("=" * 60)
    result_1m = run_single_interval("1m")
    if result_1m:
        all_results.insert(0, {k: v for k, v in result_1m.items() if k != "trades_df"})
        all_trades["1m"] = result_1m["trades_df"]

    # 汇总对比表
    print("\n" + "=" * 60)
    print("多周期对比汇总")
    print("=" * 60)

    summary_df = pd.DataFrame(all_results)
    summary_df = summary_df[["interval", "klines", "trades", "win_rate", "total_pnl",
                              "avg_profit", "max_drawdown", "sharpe", "profit_factor",
                              "long_count", "long_win_rate", "long_pnl",
                              "short_count", "short_win_rate", "short_pnl"]]
    summary_df.columns = ["周期", "K线数", "交易笔数", "胜率(%)", "总收益(%)",
                          "平均收益(%)", "最大回撤(%)", "夏普比率", "盈亏比",
                          "做多笔数", "做多胜率(%)", "做多收益(%)",
                          "做空笔数", "做空胜率(%)", "做空收益(%)"]

    print(summary_df.to_string(index=False))

    # 写入 Excel
    report_path = os.path.join(SAVE_DIR, "multi_interval_report.xlsx")
    with pd.ExcelWriter(report_path, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="多周期对比", index=False)

        for interval, trades_df in all_trades.items():
            # 中文化
            trades_cn = trades_df.copy()
            trades_cn["side"] = trades_cn["side"].map({"long": "做多", "short": "做空"})
            trades_cn["exit_reason"] = trades_cn["exit_reason"].map({
                "TP": "止盈", "SL": "止损",
                "30min_force": "30分钟强制平仓", "end": "回测结束未平仓"
            })
            trades_cn = trades_cn.rename(columns={
                "side": "方向", "entry": "入场价", "entry_time": "入场时间",
                "exit_price": "出场价", "exit_time": "出场时间",
                "exit_reason": "出场原因", "profit_pct": "收益率(%)",
                "bars_held": "持仓根数"
            })
            cols = ["方向", "入场时间", "出场时间", "入场价", "出场价",
                    "收益率(%)", "持仓根数", "出场原因"]
            trades_cn = trades_cn[[c for c in cols if c in trades_cn.columns]]
            trades_cn.to_excel(writer, sheet_name=f"{interval}交易记录", index=False)

    # 调整列宽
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
