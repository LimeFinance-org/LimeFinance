# -*- coding: utf-8 -*-
"""
push.log 信号回测:
- 同币+同方向 10分钟内不重复开单
- 5% 止盈 / 5% 止损
- K线缓存到 ./缓存/ 目录
"""
import os
import re
import sys
import time
import csv
import requests
from datetime import datetime, timedelta
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE, 'push.log')
CACHE_DIR = os.path.join(BASE, '缓存')
FAPI = 'https://fapi.binance.com/fapi/v1/klines'
TZ_OFFSET = 8  # 北京时区

# 回测参数
COOLDOWN_SEC = 10 * 60       # 10 分钟冷却
TP_PCT = 0.05                # 5% 止盈
SL_PCT = 0.05                # 5% 止损
MAX_HOLD_HOURS = 24          # 最长持仓 24h (超时按平仓价计算)
KLINE_INTERVAL = '1m'

os.makedirs(CACHE_DIR, exist_ok=True)


def bj_to_utc_ms(dt):
    utc = dt - timedelta(hours=TZ_OFFSET)
    return int(utc.timestamp() * 1000)


def parse_signals(path):
    """解析 push.log, 提取所有推送信号"""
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
    """同币+同方向 10 分钟内只保留第一个"""
    filtered = []
    last_time = {}  # (symbol, direction) -> last signal time
    for s in sorted(signals, key=lambda x: x['time']):
        key = (s['symbol'], s['direction'])
        if key in last_time:
            gap = (s['time'] - last_time[key]).total_seconds()
            if gap < COOLDOWN_SEC:
                continue
        last_time[key] = s['time']
        filtered.append(s)
    return filtered


def fetch_klines(symbol, start_ms, end_ms):
    """从币安拉取 1m K线, 自动分页"""
    all_klines = []
    cur = start_ms
    while cur < end_ms:
        params = {
            'symbol': symbol,
            'interval': KLINE_INTERVAL,
            'startTime': cur,
            'endTime': end_ms,
            'limit': 1500,
        }
        try:
            r = requests.get(FAPI, params=params, timeout=15)
            if r.status_code != 200:
                print(f'  [!] {symbol} HTTP {r.status_code}: {r.text[:100]}')
                break
            data = r.json()
            if not isinstance(data, list) or not data:
                break
            for k in data:
                all_klines.append({
                    'ts': k[0],
                    'open': float(k[1]),
                    'high': float(k[2]),
                    'low': float(k[3]),
                    'close': float(k[4]),
                    'vol': float(k[5]),
                })
            last_ts = data[-1][0]
            cur = last_ts + 60000  # 下一页从最后一条+1分钟开始
            if len(data) < 1500:
                break
            time.sleep(0.1)  # 避免触发限频
        except Exception as e:
            print(f'  [!] {symbol} 拉取异常: {e}')
            break
    return all_klines


def load_or_fetch_klines(symbol, start_dt, end_dt):
    """加载缓存或拉取 K线, 保存为 CSV"""
    cache_file = os.path.join(CACHE_DIR, f'{symbol}_1m.csv')
    start_ms = bj_to_utc_ms(start_dt)
    end_ms = bj_to_utc_ms(end_dt)

    # 尝试加载缓存
    cached = []
    if os.path.exists(cache_file):
        with open(cache_file, 'r', newline='', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                cached.append({
                    'ts': int(row['ts']),
                    'open': float(row['open']),
                    'high': float(row['high']),
                    'low': float(row['low']),
                    'close': float(row['close']),
                    'vol': float(row['vol']),
                })

    # 检查缓存是否覆盖所需范围
    if cached:
        c_start = cached[0]['ts']
        c_end = cached[-1]['ts']
        need_before = c_start > start_ms
        need_after = c_end < end_ms

        if not need_before and not need_after:
            # 缓存足够, 直接使用
            return [k for k in cached if start_ms <= k['ts'] <= end_ms]

        # 需要补充拉取
        new_klines = []
        if need_before:
            new_klines = fetch_klines(symbol, start_ms, c_start - 60000) + new_klines
        if need_after:
            new_klines = new_klines + fetch_klines(symbol, c_end + 60000, end_ms)

        if new_klines:
            # 合并去重
            existing_ts = {k['ts'] for k in cached}
            for k in new_klines:
                if k['ts'] not in existing_ts:
                    cached.append(k)
                    existing_ts.add(k['ts'])
            cached.sort(key=lambda x: x['ts'])

    else:
        # 无缓存, 全量拉取
        cached = fetch_klines(symbol, start_ms, end_ms)

    # 保存缓存
    if cached:
        with open(cache_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=['ts', 'open', 'high', 'low', 'close', 'vol'])
            writer.writeheader()
            for k in cached:
                writer.writerow(k)

    return [k for k in cached if start_ms <= k['ts'] <= end_ms]


def evaluate_signal(sig, klines):
    """
    评估单笔信号: 5% TP / 5% SL
    返回: 'win' / 'loss' / 'timeout' / 'no_data'
    以及平仓价、持仓时间
    """
    if not klines:
        return 'no_data', None, None

    entry = sig['price']
    is_long = sig['direction'] == 'LONG'

    if is_long:
        tp_price = entry * (1 + TP_PCT)
        sl_price = entry * (1 - SL_PCT)
    else:
        tp_price = entry * (1 - TP_PCT)
        sl_price = entry * (1 + SL_PCT)

    signal_ts = bj_to_utc_ms(sig['time'])
    max_hold_ms = signal_ts + MAX_HOLD_HOURS * 3600 * 1000

    for k in klines:
        if k['ts'] <= signal_ts:
            continue  # 跳过信号前的K线
        if k['ts'] > max_hold_ms:
            # 超时, 用收盘价平仓
            return 'timeout', k['close'], (k['ts'] - signal_ts) / 60000

        if is_long:
            if k['low'] <= sl_price:
                return 'loss', sl_price, (k['ts'] - signal_ts) / 60000
            if k['high'] >= tp_price:
                return 'win', tp_price, (k['ts'] - signal_ts) / 60000
        else:
            if k['high'] >= sl_price:
                return 'loss', sl_price, (k['ts'] - signal_ts) / 60000
            if k['low'] <= tp_price:
                return 'win', tp_price, (k['ts'] - signal_ts) / 60000

    # 没有触发 TP/SL 也没超时 (K线数据不够)
    last = klines[-1]
    return 'no_data', last['close'], (last['ts'] - signal_ts) / 60000


def main():
    print(f'=== push.log 信号回测 ===')
    print(f'规则: 同币+同方向 {COOLDOWN_SEC//60}分钟冷却 | TP={TP_PCT*100:.0f}% SL={SL_PCT*100:.0f}% | 最长持仓 {MAX_HOLD_HOURS}h')
    print()

    # 1. 解析信号
    signals = parse_signals(LOG_FILE)
    print(f'[1] 解析信号: {len(signals)} 个')

    # 2. 10分钟冷却过滤
    filtered = filter_cooldown(signals)
    print(f'[2] 冷却过滤后: {len(filtered)} 个 (过滤 {len(signals) - len(filtered)} 个)')
    print()

    # 3. 按币种分组, 拉取并缓存K线
    by_symbol = defaultdict(list)
    for s in filtered:
        by_symbol[s['symbol']].append(s)

    print(f'[3] 涉及币种: {len(by_symbol)} 个, 开始拉取K线...')
    symbol_klines = {}
    for i, (symbol, sigs) in enumerate(sorted(by_symbol.items()), 1):
        start_dt = min(s['time'] for s in sigs) - timedelta(minutes=10)
        end_dt = max(s['time'] for s in sigs) + timedelta(hours=MAX_HOLD_HOURS + 1)
        klines = load_or_fetch_klines(symbol, start_dt, end_dt)
        symbol_klines[symbol] = klines
        status = f'{len(klines)}根' if klines else '失败'
        print(f'  [{i}/{len(by_symbol)}] {symbol}: {status}')
    print()

    # 4. 逐信号评估
    print(f'[4] 评估每笔信号...')
    results = []
    for sig in sorted(filtered, key=lambda x: x['time']):
        klines = symbol_klines.get(sig['symbol'], [])
        result, exit_price, hold_min = evaluate_signal(sig, klines)

        if result == 'win':
            pnl_pct = TP_PCT
        elif result == 'loss':
            pnl_pct = -SL_PCT
        elif result == 'timeout' and exit_price is not None:
            pnl_pct = (exit_price - sig['price']) / sig['price']
            if sig['direction'] == 'SHORT':
                pnl_pct = -pnl_pct
        else:
            pnl_pct = None

        results.append({
            'time': sig['time'],
            'symbol': sig['symbol'],
            'direction': sig['direction'],
            'entry': sig['price'],
            'result': result,
            'exit': exit_price,
            'hold_min': hold_min,
            'pnl_pct': pnl_pct,
        })

    # 5. 输出结果
    print()
    print('=' * 120)
    print(f'{"#":>3} {"时间":<20} {"币种":<16} {"方向":<6} {"开仓价":<12} {"结果":<8} '
          f'{"平仓价":<12} {"持仓(分)":<10} {"盈亏%":<8}')
    print('-' * 120)

    for i, r in enumerate(results, 1):
        time_s = r['time'].strftime('%m-%d %H:%M:%S')
        exit_s = f'{r["exit"]:.6g}' if r['exit'] else '-'
        hold_s = f'{r["hold_min"]:.1f}' if r['hold_min'] is not None else '-'
        pnl_s = f'{r["pnl_pct"]*100:+.2f}%' if r['pnl_pct'] is not None else '-'
        print(f'{i:>3} {time_s:<20} {r["symbol"]:<16} {r["direction"]:<6} '
              f'{r["entry"]:<12.6g} {r["result"]:<8} {exit_s:<12} {hold_s:<10} {pnl_s:<8}')

    # 6. 汇总
    print('=' * 120)
    total = len(results)
    wins = sum(1 for r in results if r['result'] == 'win')
    losses = sum(1 for r in results if r['result'] == 'loss')
    timeouts = sum(1 for r in results if r['result'] == 'timeout')
    no_data = sum(1 for r in results if r['result'] == 'no_data')
    valid = wins + losses + timeouts

    print()
    print(f'===== 汇总 =====')
    print(f'  总信号数(冷却后): {total}')
    print(f'  止盈(TP): {wins}')
    print(f'  止损(SL): {losses}')
    print(f'  超时平仓: {timeouts}')
    print(f'  无K线数据: {no_data}')
    print(f'  有效交易数: {valid}')
    if valid > 0:
        print(f'  胜率: {wins/valid*100:.1f}%')
    if wins + losses > 0:
        print(f'  TP/SL胜率(不含超时): {wins/(wins+losses)*100:.1f}%')

    # 盈亏统计 (每单100元)
    valid_results = [r for r in results if r['pnl_pct'] is not None]
    if valid_results:
        total_pnl = sum(100 * r['pnl_pct'] for r in valid_results)
        avg_pnl = total_pnl / len(valid_results)
        print(f'  每单100元累计盈亏: {total_pnl:+.2f} USDT')
        print(f'  平均每笔: {avg_pnl:+.4f} USDT')

    # 按方向汇总
    print()
    print(f'===== 按方向汇总 =====')
    for direction in ('LONG', 'SHORT'):
        dir_results = [r for r in results if r['direction'] == direction]
        d_wins = sum(1 for r in dir_results if r['result'] == 'win')
        d_losses = sum(1 for r in dir_results if r['result'] == 'loss')
        d_valid = d_wins + d_losses + sum(1 for r in dir_results if r['result'] == 'timeout')
        d_pnl = sum(100 * r['pnl_pct'] for r in dir_results if r['pnl_pct'] is not None)
        if d_valid > 0:
            print(f'  {direction}: {d_valid}笔, 胜率={d_wins/d_valid*100:.1f}%, 每单100元累计={d_pnl:+.2f} USDT')

    # 按币种汇总 (Top 10)
    print()
    print(f'===== 按币种汇总 (按胜率排序) =====')
    sym_stats = defaultdict(lambda: {'total': 0, 'win': 0, 'loss': 0, 'timeout': 0, 'pnl': 0})
    for r in valid_results:
        s = sym_stats[r['symbol']]
        s['total'] += 1
        if r['result'] == 'win':
            s['win'] += 1
        elif r['result'] == 'loss':
            s['loss'] += 1
        elif r['result'] == 'timeout':
            s['timeout'] += 1
        s['pnl'] += 100 * r['pnl_pct']

    for sym, st in sorted(sym_stats.items(), key=lambda x: -x[1]['win']/max(x[1]['total'], 1)):
        wr = st['win'] / st['total'] * 100 if st['total'] > 0 else 0
        print(f'  {sym:<16} {st["total"]}笔 胜={st["win"]} 负={st["loss"]} 超时={st["timeout"]} '
              f'胜率={wr:.0f}% 累计={st["pnl"]:+.2f}')


if __name__ == '__main__':
    main()
