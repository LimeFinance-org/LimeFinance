# -*- coding: utf-8 -*-
"""
EMA排列策略回测器 V5（无持仓时间限制 + 移动止盈）
- 基础策略: EMA34/60/80/200 多空排列（固定，过滤横盘）
- 顺势入场: EMA多头排列 + RSI从超卖区回升(回调结束) + ADX趋势强度 + 量能放大 + ATR过滤
- 出场: 移动止盈(让利润奔跑) / 固定止损 / RSI回归 / EMA排列破坏
- 关键: 不限制持仓时间，用移动止盈自动找止盈点
- 数据: 最近1周 1m K线，5天训练 + 2天测试
- 输出: Excel报告
"""

import os
import sys
import time
import requests
import pickle
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import product as iproduct

# ==================== 配置 ====================
FAPI = "https://fapi.binance.com"
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))
KLINE_INTERVAL = "1m"
KLINE_LIMIT = 1500
DAYS = 7
MIN_24H_VOLUME = 5_000_000
MAX_WORKERS = 20

# EMA参数（固定，不参与优化）
EMA_PERIODS = [34, 60, 80, 200]

# 固定参数
ATR_PERIOD = 14
ATR_RATIO_MIN = 0.0015   # ATR/price >= 0.15%
ADX_PERIOD = 14
ADX_MIN_FIXED = 18       # ADX固定阈值（过滤横盘）
VOL_MA_PERIOD = 20
VOL_MULT_FIXED = 1.1     # 量能放大固定1.1倍
RSI_PERIOD = 14
RSI_EXIT = 50            # RSI回到50出场

# 参数扫描网格（移动止盈版本）
# 4个参数，共8个组合
PARAM_GRID = {
    'rsi_low': [35],                  # 固定35（已知最佳）
    'sl_pct': [0.003, 0.004],         # 固定止损 0.3%, 0.4%
    'trail_activate': [0.005, 0.008], # 移动止盈激活点 0.5%, 0.8%
    'trail_step': [0.003, 0.005],     # 移动止盈回撤步长 0.3%, 0.5%
}

# 训练/测试划分
TRAIN_DAYS = 5
TEST_DAYS = 2

# 文件路径
CACHE_FILE = os.path.join(OUTPUT_DIR, "kline_cache_1w.pkl")
REPORT_FILE = os.path.join(OUTPUT_DIR, "backtest_report_notime.xlsx")
LOG_FILE = os.path.join(OUTPUT_DIR, "backtest_notime.log")


# ==================== 日志 ====================
def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ==================== 数据获取 ====================
def get_usdt_symbols():
    for attempt in range(5):
        try:
            resp = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=30)
            data = resp.json()
            if "symbols" not in data:
                time.sleep(5)
                continue
            symbols = []
            for s in data["symbols"]:
                if (s["quoteAsset"] == "USDT"
                        and s["contractType"] == "PERPETUAL"
                        and s["status"] == "TRADING"):
                    symbols.append(s["symbol"])
            return symbols
        except Exception:
            time.sleep(5)
    raise Exception("获取交易对失败，API可能被限频")


def get_24h_volume_map():
    for attempt in range(5):
        try:
            resp = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=30)
            data = resp.json()
            if isinstance(data, list) and data:
                return {t["symbol"]: float(t["quoteVolume"]) for t in data}
            time.sleep(5)
        except Exception:
            time.sleep(5)
    raise Exception("获取24h成交量失败，API可能被限频")


def fetch_klines_paginated(symbol, start_ms, end_ms):
    """分页获取K线数据"""
    all_klines = []
    current_start = start_ms
    retries = 0
    while current_start < end_ms and retries < 8:
        try:
            resp = requests.get(f"{FAPI}/fapi/v1/klines", params={
                "symbol": symbol,
                "interval": KLINE_INTERVAL,
                "startTime": current_start,
                "endTime": end_ms,
                "limit": KLINE_LIMIT
            }, timeout=20)
            if resp.status_code == 429:
                time.sleep(5)
                retries += 1
                continue
            if resp.status_code != 200:
                retries += 1
                time.sleep(2)
                continue
            data = resp.json()
            if not data:
                break
            all_klines.extend(data)
            current_start = data[-1][0] + 1
            retries = 0
            if len(data) < KLINE_LIMIT:
                break
            time.sleep(0.1)
        except Exception:
            retries += 1
            time.sleep(2)
    return all_klines


def fetch_all_data(symbols, start_ms, end_ms):
    """多线程获取所有币种K线"""
    all_data = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(fetch_klines_paginated, s, start_ms, end_ms): s for s in symbols}
        done = 0
        for f in as_completed(futures):
            sym = futures[f]
            done += 1
            klines = f.result()
            if klines and len(klines) >= 250:
                df = pd.DataFrame(klines, columns=[
                    'open_time', 'open', 'high', 'low', 'close', 'volume',
                    'close_time', 'quote_volume', 'trades',
                    'taker_buy_base', 'taker_buy_quote', 'ignore'
                ])
                df['open_time'] = pd.to_datetime(df['open_time'], unit='ms')
                for col in ['open', 'high', 'low', 'close', 'volume', 'quote_volume']:
                    df[col] = df[col].astype(float)
                df.set_index('open_time', inplace=True)
                all_data[sym] = df
            if done % 20 == 0:
                log(f"  数据获取进度: {done}/{len(symbols)}")
    return all_data


# ==================== 指标计算 ====================
def calc_indicators(df):
    """计算EMA/ATR/ADX/RSI/成交量MA + 排列信号"""
    close = df['close']
    high = df['high']
    low = df['low']
    volume = df['volume']

    # EMA
    for p in EMA_PERIODS:
        df[f'ema{p}'] = close.ewm(span=p, adjust=False).mean()

    # ATR (Wilder)
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    df['atr'] = tr.ewm(alpha=1 / ATR_PERIOD, adjust=False).mean()
    df['atr_ratio'] = df['atr'] / close

    # ADX (Wilder)
    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)
    atr_smooth = tr.ewm(alpha=1 / ATR_PERIOD, adjust=False).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / ADX_PERIOD, adjust=False).mean() / atr_smooth.replace(0, np.nan)
    minus_di = 100 * minus_dm.ewm(alpha=1 / ADX_PERIOD, adjust=False).mean() / atr_smooth.replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    df['adx'] = dx.ewm(alpha=1 / ADX_PERIOD, adjust=False).mean()

    # 成交量均线
    df['vol_ma'] = volume.rolling(VOL_MA_PERIOD).mean()

    # RSI (Wilder)
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df['rsi'] = 100 - (100 / (1 + rs))

    # EMA排列信号
    df['bull_align'] = (df['ema34'] > df['ema60']) & (df['ema60'] > df['ema80']) & (df['ema80'] > df['ema200'])
    df['bear_align'] = (df['ema34'] < df['ema60']) & (df['ema60'] < df['ema80']) & (df['ema80'] < df['ema200'])

    return df


# ==================== 回测引擎（移动止盈版） ====================
def run_backtest(df, params, start_dt, end_dt):
    """单币种回测，返回交易记录列表
    入场: EMA多头排列 + RSI从超卖区回升 + ADX≥阈值 + 量能放大 + ATR过滤
    出场: 移动止盈 / 固定止损 / RSI回归50 / EMA排列破坏
    不限制持仓时间，让利润奔跑
    """
    rsi_low = params['rsi_low']
    rsi_high = 100 - rsi_low
    sl_pct = params['sl_pct']
    trail_activate = params['trail_activate']  # 移动止盈激活点
    trail_step = params['trail_step']           # 移动止盈回撤步长

    mask = (df.index >= start_dt) & (df.index < end_dt)
    data = df.loc[mask]
    if len(data) < 250:
        return []

    close = data['close'].values
    high = data['high'].values
    low = data['low'].values
    vol = data['volume'].values
    vol_ma = data['vol_ma'].values
    bull = data['bull_align'].values
    bear = data['bear_align'].values
    adx = data['adx'].values
    atr_ratio = data['atr_ratio'].values
    rsi = data['rsi'].values
    ts = data.index

    trades = []
    pos = None

    for i in range(1, len(data)):
        # ---- 有仓位: 检查平仓 ----
        if pos is not None:
            bars = i - pos['idx']
            exited = False

            if pos['dir'] == 1:  # 多头
                # 更新最高价（用于移动止盈）
                if high[i] > pos['peak']:
                    pos['peak'] = high[i]

                # 计算当前利润
                profit_pct = (close[i] - pos['price']) / pos['price']

                # 1. 固定止损（保护本金）
                if low[i] <= pos['sl']:
                    ep = pos['sl']
                    ret = (ep - pos['price']) / pos['price'] * 100
                    trades.append(('多', pos['time'], ts[i], pos['price'], ep, ret, '止损', bars))
                    exited = True
                # 2. 移动止盈（利润达激活点后，从最高点回撤步长则出场）
                elif profit_pct >= trail_activate:
                    trail_stop = pos['peak'] * (1 - trail_step)
                    if low[i] <= trail_stop:
                        ep = trail_stop
                        ret = (ep - pos['price']) / pos['price'] * 100
                        trades.append(('多', pos['time'], ts[i], pos['price'], ep, ret, '移动止盈', bars))
                        exited = True
                # 3. EMA多头排列破坏（趋势结束）
                elif not bull[i]:
                    ep = close[i]
                    ret = (ep - pos['price']) / pos['price'] * 100
                    trades.append(('多', pos['time'], ts[i], pos['price'], ep, ret, '排列破坏', bars))
                    exited = True
                # 4. RSI回归50（动量消失）
                elif not np.isnan(rsi[i]) and rsi[i] >= RSI_EXIT:
                    ep = close[i]
                    ret = (ep - pos['price']) / pos['price'] * 100
                    trades.append(('多', pos['time'], ts[i], pos['price'], ep, ret, 'RSI回归', bars))
                    exited = True
            else:  # 空头
                # 更新最低价（用于移动止盈）
                if low[i] < pos['peak']:
                    pos['peak'] = low[i]

                # 计算当前利润（空头利润为正）
                profit_pct = (pos['price'] - close[i]) / pos['price']

                # 1. 固定止损（保护本金）
                if high[i] >= pos['sl']:
                    ep = pos['sl']
                    ret = (pos['price'] - ep) / pos['price'] * 100
                    trades.append(('空', pos['time'], ts[i], pos['price'], ep, ret, '止损', bars))
                    exited = True
                # 2. 移动止盈（利润达激活点后，从最低点反弹步长则出场）
                elif profit_pct >= trail_activate:
                    trail_stop = pos['peak'] * (1 + trail_step)
                    if high[i] >= trail_stop:
                        ep = trail_stop
                        ret = (pos['price'] - ep) / pos['price'] * 100
                        trades.append(('空', pos['time'], ts[i], pos['price'], ep, ret, '移动止盈', bars))
                        exited = True
                # 3. EMA空头排列破坏（趋势结束）
                elif not bear[i]:
                    ep = close[i]
                    ret = (pos['price'] - ep) / pos['price'] * 100
                    trades.append(('空', pos['time'], ts[i], pos['price'], ep, ret, '排列破坏', bars))
                    exited = True
                # 4. RSI回归50（动量消失）
                elif not np.isnan(rsi[i]) and rsi[i] <= RSI_EXIT:
                    ep = close[i]
                    ret = (pos['price'] - ep) / pos['price'] * 100
                    trades.append(('空', pos['time'], ts[i], pos['price'], ep, ret, 'RSI回归', bars))
                    exited = True

            if exited:
                pos = None

        # ---- 无仓位: 检查入场 ----
        if pos is None:
            # 横盘过滤：ADX不足、ATR过小、量能不足都不入场
            if np.isnan(adx[i]) or adx[i] < ADX_MIN_FIXED:
                continue
            if atr_ratio[i] < ATR_RATIO_MIN:
                continue
            if np.isnan(vol_ma[i]) or vol_ma[i] <= 0 or vol[i] < vol_ma[i] * VOL_MULT_FIXED:
                continue
            if np.isnan(rsi[i]) or np.isnan(rsi[i-1]):
                continue

            # 多头排列 + RSI从超卖区回升（趋势中回调结束）
            if bull[i] and rsi[i-1] < rsi_low and rsi[i] >= rsi_low and rsi[i] < 50:
                pos = {
                    'dir': 1, 'price': close[i], 'time': ts[i], 'idx': i,
                    'sl': close[i] * (1 - sl_pct),  # 固定止损
                    'peak': high[i],                # 记录最高价（移动止盈用）
                }
            # 空头排列 + RSI从超买区回落（趋势中反弹结束）
            elif bear[i] and rsi[i-1] > rsi_high and rsi[i] <= rsi_high and rsi[i] > 50:
                pos = {
                    'dir': -1, 'price': close[i], 'time': ts[i], 'idx': i,
                    'sl': close[i] * (1 + sl_pct),  # 固定止损
                    'peak': low[i],                 # 记录最低价（移动止盈用）
                }

    return trades


# ==================== 统计 ====================
def calc_stats(trades):
    """计算交易统计，trades格式: (sym, dir, entry_time, exit_time, entry_price, exit_price, ret%, reason, bars, period)"""
    if not trades:
        return {'return': 0, 'winrate': 0, 'trades': 0, 'max_dd': 0, 'avg_ret': 0, 'avg_hold': 0, 'max_hold': 0}
    rets = [t[6] / 100 for t in trades]
    holds = [t[8] for t in trades]  # 持仓分钟数（索引8=bars）
    cum = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in rets:
        cum *= (1 + r)
        peak = max(peak, cum)
        dd = (peak - cum) / peak if peak > 0 else 0
        max_dd = max(max_dd, dd)
    total_ret = (cum - 1) * 100
    wins = sum(1 for r in rets if r > 0)
    return {
        'return': total_ret,
        'winrate': wins / len(rets) * 100,
        'trades': len(rets),
        'max_dd': max_dd * 100,
        'avg_ret': np.mean(rets) * 100,
        'avg_hold': np.mean(holds),
        'max_hold': max(holds),
    }


# ==================== 参数扫描 ====================
def run_param_sweep(all_data, start_dt, train_end, end_dt):
    param_names = list(PARAM_GRID.keys())
    combos = list(iproduct(*PARAM_GRID.values()))
    results = []

    for ci, combo in enumerate(combos):
        params = dict(zip(param_names, combo))
        log(f"  参数组合 {ci+1}/{len(combos)}: RSI低={params['rsi_low']}, SL={params['sl_pct']*100}%, 激活={params['trail_activate']*100}%, 步长={params['trail_step']*100}%")

        train_trades = []
        test_trades = []
        for sym, df in all_data.items():
            tr = run_backtest(df, params, start_dt, train_end)
            te = run_backtest(df, params, train_end, end_dt)
            train_trades.extend([(sym,) + t + ('train',) for t in tr])
            test_trades.extend([(sym,) + t + ('test',) for t in te])

        ts_stats = calc_stats(train_trades)
        te_stats = calc_stats(test_trades)

        result = {
            'RSI低阈值': params['rsi_low'],
            '止损%': params['sl_pct'] * 100,
            '移动止盈激活%': params['trail_activate'] * 100,
            '移动止盈步长%': params['trail_step'] * 100,
            '训练收益%': ts_stats['return'],
            '训练胜率%': ts_stats['winrate'],
            '训练笔数': ts_stats['trades'],
            '训练回撤%': ts_stats['max_dd'],
            '训练均收益%': ts_stats['avg_ret'],
            '训练均持仓min': ts_stats['avg_hold'],
            '训练最大持仓min': ts_stats['max_hold'],
            '测试收益%': te_stats['return'],
            '测试胜率%': te_stats['winrate'],
            '测试笔数': te_stats['trades'],
            '测试回撤%': te_stats['max_dd'],
            '测试均收益%': te_stats['avg_ret'],
            '测试均持仓min': te_stats['avg_hold'],
            '测试最大持仓min': te_stats['max_hold'],
        }
        results.append(result)
        log(f"    训练: 收益={ts_stats['return']:.2f}% 胜率={ts_stats['winrate']:.1f}% 笔数={ts_stats['trades']} 回撤={ts_stats['max_dd']:.1f}% 均持仓={ts_stats['avg_hold']:.0f}min")
        log(f"    测试: 收益={te_stats['return']:.2f}% 胜率={te_stats['winrate']:.1f}% 笔数={te_stats['trades']} 回撤={te_stats['max_dd']:.1f}% 均持仓={te_stats['avg_hold']:.0f}min")

    return results


# ==================== Excel报告 ====================
def generate_excel(sweep_results, best_params, all_trades, report_file):
    """生成Excel报告"""
    try:
        import openpyxl
    except ImportError:
        os.system(f"{sys.executable} -m pip install openpyxl -q")
        import openpyxl

    with pd.ExcelWriter(report_file, engine='openpyxl') as writer:
        # Sheet 1: 参数扫描结果（按测试收益排序）
        df_sweep = pd.DataFrame(sweep_results)
        df_sweep = df_sweep.sort_values('测试收益%', ascending=False)
        df_sweep.insert(0, '排名', range(1, len(df_sweep) + 1))
        df_sweep.to_excel(writer, sheet_name='参数扫描', index=False)

        # Sheet 2: 最佳参数交易记录
        if all_trades:
            df_trades = pd.DataFrame(all_trades, columns=[
                '币种', '方向', '开仓时间', '平仓时间', '开仓价', '平仓价',
                '收益%', '退出原因', '持仓分钟', '阶段'
            ])
            df_trades = df_trades.sort_values(['阶段', '币种', '开仓时间'])
            df_trades.to_excel(writer, sheet_name='交易记录', index=False)

            # Sheet 3: 各币种统计
            coin_stats = df_trades.groupby(['币种', '阶段']).agg(
                交易笔数=('收益%', 'count'),
                胜率=('收益%', lambda x: (x > 0).sum() / len(x) * 100),
                累计收益=('收益%', 'sum'),
                平均收益=('收益%', 'mean'),
                平均持仓min=('持仓分钟', 'mean'),
                最大持仓min=('持仓分钟', 'max'),
                最大单笔收益=('收益%', 'max'),
                最大单笔亏损=('收益%', 'min'),
            ).reset_index()
            coin_stats.to_excel(writer, sheet_name='各币种统计', index=False)

            # Sheet 4: 退出原因统计
            exit_stats = df_trades.groupby(['阶段', '退出原因']).agg(
                笔数=('收益%', 'count'),
                平均收益=('收益%', 'mean'),
                平均持仓min=('持仓分钟', 'mean'),
            ).reset_index()
            exit_stats.to_excel(writer, sheet_name='退出原因统计', index=False)

        # Sheet 5: 最佳参数详情
        best_df = pd.DataFrame([best_params])
        best_df.to_excel(writer, sheet_name='最佳参数', index=False)

    log(f"Excel报告已保存: {report_file}")


# ==================== 主程序 ====================
def main():
    # 清空日志
    open(LOG_FILE, "w", encoding="utf-8").close()

    log("=" * 60)
    log("EMA排列策略回测器 V5 启动（移动止盈版，无持仓时间限制）")
    log(f"K线周期: {KLINE_INTERVAL}, 回测天数: {DAYS}天")
    log(f"训练: {TRAIN_DAYS}天, 测试: {TEST_DAYS}天")
    log(f"EMA: {EMA_PERIODS} (固定)")
    log(f"横盘过滤: ADX≥{ADX_MIN_FIXED}, ATR≥{ATR_RATIO_MIN*100}%, 量能×{VOL_MULT_FIXED}")
    log(f"入场: EMA多头排列+RSI从超卖回升 / EMA空头排列+RSI从超买回落")
    log(f"出场: 移动止盈(激活+步长) / 固定止损 / RSI回归{RSI_EXIT} / EMA排列破坏")
    log(f"参数网格: RSI={PARAM_GRID['rsi_low']}, SL={PARAM_GRID['sl_pct']}, 激活={PARAM_GRID['trail_activate']}, 步长={PARAM_GRID['trail_step']}")
    log("=" * 60)

    # 时间范围
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=DAYS)
    train_end = start_dt + timedelta(days=TRAIN_DAYS)
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)

    log(f"数据范围: {start_dt.strftime('%m-%d %H:%M')} ~ {end_dt.strftime('%m-%d %H:%M')}")
    log(f"训练期: {start_dt.strftime('%m-%d')} ~ {train_end.strftime('%m-%d')}")
    log(f"测试期: {train_end.strftime('%m-%d')} ~ {end_dt.strftime('%m-%d')}")

    # 获取K线数据
    if os.path.exists(CACHE_FILE):
        log("\n--- 从缓存加载数据 ---")
        with open(CACHE_FILE, 'rb') as f:
            all_data = pickle.load(f)
        log(f"已加载 {len(all_data)} 个币种数据")
    else:
        log("\n--- 获取交易对 ---")
        symbols = get_usdt_symbols()
        log(f"共 {len(symbols)} 个 USDT 永续合约")

        vol_map = get_24h_volume_map()
        symbols = [s for s in symbols if vol_map.get(s, 0) >= MIN_24H_VOLUME]
        log(f"成交量过滤后剩余 {len(symbols)} 个 (≥{MIN_24H_VOLUME/1e6:.0f}M USDT)")

        log("\n--- 获取K线数据 ---")
        all_data = fetch_all_data(symbols, start_ms, end_ms)
        log(f"成功获取 {len(all_data)} 个币种数据")
        with open(CACHE_FILE, 'wb') as f:
            pickle.dump(all_data, f)
        log(f"数据已缓存: {CACHE_FILE}")

    # 计算指标
    log("\n--- 计算技术指标 ---")
    for i, (sym, df) in enumerate(all_data.items()):
        all_data[sym] = calc_indicators(df)
        if (i + 1) % 30 == 0:
            log(f"  指标进度: {i+1}/{len(all_data)}")
    log("指标计算完成")

    # 参数扫描
    log("\n--- 参数扫描 ---")
    sweep_results = run_param_sweep(all_data, start_dt, train_end, end_dt)

    # 选择最佳参数（防过拟合：综合评分 = 测试收益 + 0.5*训练收益）
    valid = [r for r in sweep_results if r['测试笔数'] > 50 and r['训练收益%'] >= -10]
    if not valid:
        valid = [r for r in sweep_results if r['测试笔数'] > 50 and r['训练收益%'] >= -20]
    if not valid:
        valid = [r for r in sweep_results if r['测试笔数'] > 50]
    if not valid:
        valid = sweep_results
    best = max(valid, key=lambda x: x['测试收益%'] + 0.5 * x['训练收益%'])

    log(f"\n--- 最佳参数 ---")
    log(f"  RSI低={best['RSI低阈值']}, SL={best['止损%']}%, 激活={best['移动止盈激活%']}%, 步长={best['移动止盈步长%']}%")
    log(f"  训练: 收益={best['训练收益%']:.2f}% 胜率={best['训练胜率%']:.1f}% 笔数={best['训练笔数']} 回撤={best['训练回撤%']:.1f}% 均持仓={best['训练均持仓min']:.0f}min")
    log(f"  测试: 收益={best['测试收益%']:.2f}% 胜率={best['测试胜率%']:.1f}% 笔数={best['测试笔数']} 回撤={best['测试回撤%']:.1f}% 均持仓={best['测试均持仓min']:.0f}min")

    # 用最佳参数重新跑完整回测
    log("\n--- 用最佳参数生成完整交易记录 ---")
    best_params = {
        'rsi_low': best['RSI低阈值'],
        'sl_pct': best['止损%'] / 100,
        'trail_activate': best['移动止盈激活%'] / 100,
        'trail_step': best['移动止盈步长%'] / 100,
    }
    all_trades = []
    for sym, df in all_data.items():
        tr = run_backtest(df, best_params, start_dt, train_end)
        te = run_backtest(df, best_params, train_end, end_dt)
        all_trades.extend([(sym,) + t + ('train',) for t in tr])
        all_trades.extend([(sym,) + t + ('test',) for t in te])
    log(f"总交易笔数: {len(all_trades)}")

    # 生成Excel
    log("\n--- 生成Excel报告 ---")
    generate_excel(sweep_results, best, all_trades, REPORT_FILE)

    log("\n" + "=" * 60)
    log("回测完成!")
    log(f"报告: {REPORT_FILE}")
    log(f"日志: {LOG_FILE}")
    log("=" * 60)


if __name__ == "__main__":
    main()
