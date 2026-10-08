# -*- coding: utf-8 -*-
"""
push.log 信号回测 - 参数扫描版
- 同币+同方向 10分钟内不重复开单
- 扫描多组 TP/SL 参数
- 复用已缓存的K线数据
"""
import os
import re
import csv
from datetime import datetime, timedelta
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE, 'push.log')
CACHE_DIR = os.path.join(BASE, '缓存')
TZ_OFFSET = 8
COOLDOWN_SEC = 10 * 60
MAX_HOLD_HOURS = 24

# 扫描参数组合
TP_SL_LIST = [
    (0.005, 0.005),  # 0.5% / 0.5%
    (0.005, 0.008),  # 0.5% / 0.8%
    (0.008, 0.005),  # 0.8% / 0.5%
    (0.008, 0.008),  # 0.8% / 0.8%
    (0.010, 0.005),  # 1.0% / 0.5%
    (0.010, 0.008),  # 1.0% / 0.8%
    (0.010, 0.010),  # 1.0% / 1.0%
    (0.012, 0.005),  # 1.2% / 0.5%
    (0.012, 0.008),  # 1.2% / 0.8%
    (0.012, 0.010),  # 1.2% / 1.0%
    (0.015, 0.010),  # 1.5% / 1.0%
    (0.020, 0.010),  # 2.0% / 1.0%
]


def bj_to_utc_ms(dt):
    utc = dt - timedelta(hours=TZ_OFFSET)
    return int(utc.timestamp() * 1000)


def parse_signals(path):
    pat = re.compile(
        r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] '
        r'>>> 推送 (LONG|SHORT) (\S+) @ ([\d.]+)'
    )
    signals = []
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            m = pat.search(line)
            if not m:
                continue
            ts_str, direction, symbol, price = m.groups()
            dt = datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S')
            signals.append({
                'time': dt,
                'direction': direction,
                'symbol': symbol,
                'price': float(price),
            })
    return signals


def filter_cooldown(signals):
    filtered = []
    last_time = {}
    for s in sorted(signals, key=lambda x: x['time']):
        key = (s['symbol'], s['direction'])
        if key in last_time:
            gap = (s['time'] - last_time[key]).total_seconds()
            if gap < COOLDOWN_SEC:
                continue
        last_time[key] = s['time']
        filtered.append(s)
    return filtered


def load_cached_klines(symbol):
    """从缓存目录加载已下载的K线"""
    cache_file = os.path.join(CACHE_DIR, f'{symbol}_1m.csv')
    if not os.path.exists(cache_file):
        return []
    klines = []
    with open(cache_file, 'r', newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            klines.append({
                'ts': int(row['ts']),
                'open': float(row['open']),
                'high': float(row['high']),
                'low': float(row['low']),
                'close': float(row['close']),
            })
    return klines


def evaluate_signal(sig, klines, tp_pct, sl_pct):
    """评估单笔信号, 返回 (result, exit_price, hold_min, pnl_pct)"""
    if not klines:
        return 'no_data', None, None, None

    entry = sig['price']
    is_long = sig['direction'] == 'LONG'

    if is_long:
        tp_price = entry * (1 + tp_pct)
        sl_price = entry * (1 - sl_pct)
    else:
        tp_price = entry * (1 - tp_pct)
        sl_price = entry * (1 + sl_pct)

    signal_ts = bj_to_utc_ms(sig['time'])
    max_hold_ms = signal_ts + MAX_HOLD_HOURS * 3600 * 1000

    for k in klines:
        if k['ts'] <= signal_ts:
            continue
        if k['ts'] > max_hold_ms:
            # 超时按收盘价平仓
            pnl = (k['close'] - entry) / entry
            if not is_long:
                pnl = -pnl
            return 'timeout', k['close'], (k['ts'] - signal_ts) / 60000, pnl

        if is_long:
            if k['low'] <= sl_price:
                return 'loss', sl_price, (k['ts'] - signal_ts) / 60000, -sl_pct
            if k['high'] >= tp_price:
                return 'win', tp_price, (k['ts'] - signal_ts) / 60000, tp_pct
        else:
            if k['high'] >= sl_price:
                return 'loss', sl_price, (k['ts'] - signal_ts) / 60000, -sl_pct
            if k['low'] <= tp_price:
                return 'win', tp_price, (k['ts'] - signal_ts) / 60000, tp_pct

    last = klines[-1]
    pnl = (last['close'] - entry) / entry
    if not is_long:
        pnl = -pnl
    return 'no_data', last['close'], (last['ts'] - signal_ts) / 60000, pnl


def main():
    print(f'=== push.log 参数扫描回测 ===')
    print(f'规则: 10分钟冷却 | 最长持仓 {MAX_HOLD_HOURS}h | K线来自缓存')
    print()

    signals = parse_signals(LOG_FILE)
    filtered = filter_cooldown(signals)
    print(f'信号: {len(signals)} -> 冷却后: {len(filtered)}')
    print()

    # 加载所有缓存K线
    symbols = set(s['symbol'] for s in filtered)
    symbol_klines = {}
    missing = []
    for sym in symbols:
        kl = load_cached_klines(sym)
        if kl:
            symbol_klines[sym] = kl
        else:
            missing.append(sym)
    print(f'缓存K线: {len(symbol_klines)}/{len(symbols)} 个币种')
    if missing:
        print(f'  缺失: {missing}')
    print()

    # 扫描每组参数
    print(f'{"TP/SL":<12} {"总笔":<6} {"胜":<5} {"负":<5} {"超时":<5} {"无数据":<6} '
          f'{"胜率(含超时)":<14} {"胜率(纯TP/SL)":<14} {"每100元累计":<14} {"平均持仓(分)":<12}')
    print('-' * 110)

    all_results = []
    for tp_pct, sl_pct in TP_SL_LIST:
        wins = losses = timeouts = no_data = 0
        total_pnl = 0
        valid_count = 0
        hold_times = []

        for sig in filtered:
            klines = symbol_klines.get(sig['symbol'], [])
            result, exit_price, hold_min, pnl_pct = evaluate_signal(sig, klines, tp_pct, sl_pct)

            if result == 'win':
                wins += 1
            elif result == 'loss':
                losses += 1
            elif result == 'timeout':
                timeouts += 1
            else:
                no_data += 1

            if pnl_pct is not None:
                total_pnl += 100 * pnl_pct
                valid_count += 1
                if hold_min is not None:
                    hold_times.append(hold_min)

        total = len(filtered)
        valid = wins + losses + timeouts
        wr_all = wins / valid * 100 if valid > 0 else 0
        wr_pure = wins / (wins + losses) * 100 if (wins + losses) > 0 else 0
        avg_hold = sum(hold_times) / len(hold_times) if hold_times else 0

        label = f'{tp_pct*100:.1f}/{sl_pct*100:.1f}%'
        print(f'{label:<12} {total:<6} {wins:<5} {losses:<5} {timeouts:<5} {no_data:<6} '
              f'{wr_all:<14.1f} {wr_pure:<14.1f} {total_pnl:<+14.2f} {avg_hold:<12.1f}')

        all_results.append({
            'tp': tp_pct, 'sl': sl_pct, 'wins': wins, 'losses': losses,
            'timeouts': timeouts, 'no_data': no_data, 'wr_all': wr_all,
            'wr_pure': wr_pure, 'total_pnl': total_pnl, 'avg_hold': avg_hold,
        })

    print('-' * 110)
    print()

    # 找出最优参数
    best_pnl = max(all_results, key=lambda x: x['total_pnl'])
    best_wr = max(all_results, key=lambda x: x['wr_pure'])
    print(f'===== 最优参数 =====')
    print(f'  最高收益: TP={best_pnl["tp"]*100:.1f}% SL={best_pnl["sl"]*100:.1f}% '
          f'-> 累计={best_pnl["total_pnl"]:+.2f} USDT (每100元), 胜率={best_pnl["wr_pure"]:.1f}%')
    print(f'  最高胜率: TP={best_wr["tp"]*100:.1f}% SL={best_wr["sl"]*100:.1f}% '
          f'-> 胜率={best_wr["wr_pure"]:.1f}%, 累计={best_wr["total_pnl"]:+.2f} USDT')

    # 详细输出最优参数的逐笔情况
    print()
    print(f'===== 最优参数 (TP={best_pnl["tp"]*100:.1f}% SL={best_pnl["sl"]*100:.1f}%) 逐笔明细 =====')
    print(f'{"#":>3} {"时间":<20} {"币种":<16} {"方向":<6} {"开仓价":<12} {"结果":<8} '
          f'{"平仓价":<12} {"持仓(分)":<10} {"盈亏%":<8}')
    print('-' * 100)

    tp, sl = best_pnl['tp'], best_pnl['sl']
    for i, sig in enumerate(sorted(filtered, key=lambda x: x['time']), 1):
        klines = symbol_klines.get(sig['symbol'], [])
        result, exit_price, hold_min, pnl_pct = evaluate_signal(sig, klines, tp, sl)
        time_s = sig['time'].strftime('%m-%d %H:%M:%S')
        exit_s = f'{exit_price:.6g}' if exit_price else '-'
        hold_s = f'{hold_min:.1f}' if hold_min is not None else '-'
        pnl_s = f'{pnl_pct*100:+.2f}%' if pnl_pct is not None else '-'
        print(f'{i:>3} {time_s:<20} {sig["symbol"]:<16} {sig["direction"]:<6} '
              f'{sig["price"]:<12.6g} {result:<8} {exit_s:<12} {hold_s:<10} {pnl_s:<8}')

    # 按方向汇总 (最优参数)
    print()
    print(f'===== 最优参数按方向 =====')
    for direction in ('LONG', 'SHORT'):
        d_wins = d_losses = d_timeouts = 0
        d_pnl = 0
        d_count = 0
        for sig in filtered:
            if sig['direction'] != direction:
                continue
            klines = symbol_klines.get(sig['symbol'], [])
            result, _, _, pnl_pct = evaluate_signal(sig, klines, tp, sl)
            if result == 'win':
                d_wins += 1
            elif result == 'loss':
                d_losses += 1
            elif result == 'timeout':
                d_timeouts += 1
            if pnl_pct is not None:
                d_pnl += 100 * pnl_pct
                d_count += 1
        d_valid = d_wins + d_losses + d_timeouts
        if d_valid > 0:
            print(f'  {direction}: {d_valid}笔 胜={d_wins} 负={d_losses} 超时={d_timeouts} '
                  f'胜率={d_wins/d_valid*100:.1f}% 累计={d_pnl:+.2f} USDT')


if __name__ == '__main__':
    main()
