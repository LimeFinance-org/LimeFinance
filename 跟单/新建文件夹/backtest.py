# -*- coding: utf-8 -*-
"""
跟单信号回测脚本
- 解析 signal.log
- 拉取对应时间的1分钟K线
- 配对开仓/平仓信号
- 假设每单100元, 计算每笔盈利
"""
import re
import sys
import time
import json
import requests
from datetime import datetime, timedelta
from collections import defaultdict

LOG_FILE = r'c:\Users\baby\Desktop\LimeFinance\跟单\新建文件夹\signal.log'
FAPI = 'https://fapi.binance.com/fapi/v1/klines'
SAPI = 'https://api.binance.com/api/v3/klines'
TIMEZONE_OFFSET = 8  # 日志时间为北京时区 UTC+8


def bj_to_utc_ms(dt):
    """北京时间转UTC毫秒时间戳"""
    utc = dt - timedelta(hours=TIMEZONE_OFFSET)
    return int(utc.timestamp() * 1000)


def parse_log(path):
    """解析日志, 返回 (opens, closes)"""
    pat = re.compile(
        r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] .*?\[(.+?)\] '
        r'(开多|开空|平多|平空) (\S+) @ ([\d.]+) '
        r'(?:数量([\d.]+)|盈亏([+-]?[\d.]+)) \((\d{2}:\d{2}:\d{2})\)'
    )
    opens, closes = [], []
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            m = pat.search(line)
            if not m:
                continue
            log_time_s, trader, action, sym, price, qty, pnl, sig_s = m.groups()
            log_dt = datetime.strptime(log_time_s, '%Y-%m-%d %H:%M:%S')
            # 信号时间为当天
            hh, mm, ss = map(int, sig_s.split(':'))
            sig_dt = log_dt.replace(hour=hh, minute=mm, second=ss)
            # 若信号时间明显大于日志时间(>1h), 视为前一天
            if sig_dt > log_dt and (sig_dt - log_dt).total_seconds() > 3600:
                sig_dt -= timedelta(days=1)

            entry = {
                'trader': trader,
                'action': action,
                'symbol': sym,
                'price': float(price),
                'signal_time': sig_dt,
                'log_time': log_dt,
            }
            if qty:
                entry['qty'] = float(qty)
            if pnl:
                entry['pnl'] = float(pnl)

            if action in ('开多', '开空'):
                entry['dir'] = 'long' if action == '开多' else 'short'
                opens.append(entry)
            else:
                entry['dir'] = 'long' if action == '平多' else 'short'
                closes.append(entry)
    return opens, closes


def match_pairs(opens, closes):
    """
    配对: 每个平仓找最近一次同 trader+symbol+dir 且 time<=close 的开仓
    允许一个开仓对应多个平仓(部分平仓), 也允许一个平仓匹配多个开仓(合并平仓)
    """
    pairs = []
    # 按 trader+symbol+dir 分组的开仓列表
    open_pool = defaultdict(list)
    for o in sorted(opens, key=lambda x: x['signal_time']):
        open_pool[(o['trader'], o['symbol'], o['dir'])].append(o)

    used_opens = defaultdict(int)  # 记录每个开仓被匹配的次数
    for c in sorted(closes, key=lambda x: x['signal_time']):
        key = (c['trader'], c['symbol'], c['dir'])
        candidates = open_pool.get(key, [])
        # 找 signal_time <= c.signal_time 中最近的
        match = None
        for o in reversed(candidates):
            if o['signal_time'] <= c['signal_time']:
                match = o
                break
        if match:
            pairs.append({'open': match, 'close': c})
        else:
            pairs.append({'open': None, 'close': c})
    return pairs


_kline_cache = {}


def get_kline(symbol, dt, interval='1m'):
    """获取包含dt的1分钟K线"""
    ts = bj_to_utc_ms(dt)
    cache_key = (symbol, ts // 60000 * 60000, interval)
    if cache_key in _kline_cache:
        return _kline_cache[cache_key]

    start = ts - 60000
    end = ts + 60000
    params = {'symbol': symbol, 'interval': interval,
              'startTime': start, 'endTime': end, 'limit': 5}

    for api in (FAPI, SAPI):
        try:
            r = requests.get(api, params=params, timeout=10)
            if r.status_code != 200:
                continue
            data = r.json()
            if isinstance(data, list) and data:
                # 找包含ts的K线
                for k in data:
                    if k[0] <= ts <= k[6]:
                        result = {'open': float(k[1]), 'high': float(k[2]),
                                  'low': float(k[3]), 'close': float(k[4])}
                        _kline_cache[cache_key] = result
                        return result
                result = {'open': float(data[0][1]), 'high': float(data[0][2]),
                          'low': float(data[0][3]), 'close': float(data[0][4])}
                _kline_cache[cache_key] = result
                return result
        except Exception as e:
            continue
    _kline_cache[cache_key] = None
    return None


def main():
    opens, closes = parse_log(LOG_FILE)
    print(f"[解析] 开仓信号: {len(opens)} 个, 平仓信号: {len(closes)} 个")

    pairs = match_pairs(opens, closes)
    matched = sum(1 for p in pairs if p['open'])
    print(f"[配对] 成功: {matched} 个, 缺失开仓: {len(pairs) - matched} 个")
    print('=' * 130)

    results = []
    for i, p in enumerate(pairs, 1):
        cl = p['close']
        op = p['open']

        # 拉取平仓时刻K线
        kline_close = get_kline(cl['symbol'], cl['signal_time'])

        if op:
            kline_open = get_kline(op['symbol'], op['signal_time'])
            open_log = op['price']
            close_log = cl['price']
            open_kl = kline_open['close'] if kline_open else None
            close_kl = kline_close['close'] if kline_close else None

            # 用日志价格计算
            if cl['dir'] == 'long':
                pct_log = (close_log - open_log) / open_log
            else:
                pct_log = (open_log - close_log) / open_log
            profit_log = 100 * pct_log

            # 用K线价格计算
            if open_kl and close_kl:
                if cl['dir'] == 'long':
                    pct_kl = (close_kl - open_kl) / open_kl
                else:
                    pct_kl = (open_kl - close_kl) / open_kl
                profit_kl = 100 * pct_kl
            else:
                profit_kl = None

            results.append({
                'idx': i,
                'trader': cl['trader'],
                'symbol': cl['symbol'],
                'dir': cl['dir'],
                'open_time': op['signal_time'].strftime('%m-%d %H:%M:%S'),
                'close_time': cl['signal_time'].strftime('%m-%d %H:%M:%S'),
                'open_log': open_log,
                'close_log': close_log,
                'open_kl': open_kl,
                'close_kl': close_kl,
                'log_pnl': cl.get('pnl'),
                'profit_log': profit_log,
                'profit_kl': profit_kl,
                'matched': True,
            })
        else:
            # 没有匹配的开仓, 仅展示平仓PnL
            results.append({
                'idx': i,
                'trader': cl['trader'],
                'symbol': cl['symbol'],
                'dir': cl['dir'],
                'open_time': '(无开仓)',
                'close_time': cl['signal_time'].strftime('%m-%d %H:%M:%S'),
                'open_log': None,
                'close_log': cl['price'],
                'open_kl': None,
                'close_kl': kline_close['close'] if kline_close else None,
                'log_pnl': cl.get('pnl'),
                'profit_log': None,
                'profit_kl': None,
                'matched': False,
            })

    # 输出表格
    print(f"{'#':>3} {'交易员':<12} {'币种':<16} {'方向':<5} {'开仓时间':<15} {'平仓时间':<15} "
          f"{'开仓价(日志)':<13} {'平仓价(日志)':<13} {'开仓价(K线)':<13} {'平仓价(K线)':<13} "
          f"{'每100元盈利(日志)':<16} {'每100元盈利(K线)':<16} {'日志PnL':<10}")
    print('-' * 200)
    for r in results:
        def fmt(v, fmt_str='{:.6g}'):
            if v is None:
                return '-'
            if isinstance(v, (int, float)):
                return fmt_str.format(v)
            return str(v)
        print(f"{r['idx']:>3} {r['trader']:<12} {r['symbol']:<16} {r['dir']:<5} "
              f"{r['open_time']:<15} {r['close_time']:<15} "
              f"{fmt(r['open_log']):<13} {fmt(r['close_log']):<13} "
              f"{fmt(r['open_kl']):<13} {fmt(r['close_kl']):<13} "
              f"{fmt(r['profit_log'], '{:+.4f}'):<16} {fmt(r['profit_kl'], '{:+.4f}'):<16} "
              f"{fmt(r['log_pnl'], '{:+.4f}'):<10}")

    # 汇总
    print('=' * 200)
    matched_results = [r for r in results if r['matched']]
    wins = [r for r in matched_results if r['profit_log'] > 0]
    losses = [r for r in matched_results if r['profit_log'] < 0]

    total_log = sum(r['profit_log'] for r in matched_results)
    total_kl = sum(r['profit_kl'] for r in matched_results if r['profit_kl'] is not None)
    total_pnl = sum(r['log_pnl'] for r in results if r['log_pnl'] is not None)

    print(f"\n[汇总] (假设每单100元)")
    print(f"  配对成功的交易数: {len(matched_results)}")
    print(f"  盈利笔数: {len(wins)}, 亏损笔数: {len(losses)}, 胜率: {len(wins)/max(len(matched_results),1)*100:.1f}%")
    print(f"  日志价格累计盈利: {total_log:+.4f} USDT (每单100元)")
    print(f"  K线价格累计盈利:  {total_kl:+.4f} USDT (每单100元)")
    print(f"  原始日志PnL累计:  {total_pnl:+.4f} USDT (实际仓位)")
    print(f"  平均每笔(日志):   {total_log/max(len(matched_results),1):+.4f} USDT")

    # 按交易员汇总
    print(f"\n[按交易员汇总] (每单100元, 日志价格)")
    by_trader = defaultdict(lambda: {'count': 0, 'profit': 0, 'wins': 0})
    for r in matched_results:
        t = by_trader[r['trader']]
        t['count'] += 1
        t['profit'] += r['profit_log']
        if r['profit_log'] > 0:
            t['wins'] += 1
    for trader, v in sorted(by_trader.items(), key=lambda x: -x[1]['profit']):
        print(f"  {trader:<20} 笔数={v['count']:<4} 胜率={v['wins']/max(v['count'],1)*100:.1f}%  累计盈利={v['profit']:+.4f} USDT")

    # 按币种汇总
    print(f"\n[按币种汇总] (每单100元, 日志价格)")
    by_sym = defaultdict(lambda: {'count': 0, 'profit': 0, 'wins': 0})
    for r in matched_results:
        s = by_sym[r['symbol']]
        s['count'] += 1
        s['profit'] += r['profit_log']
        if r['profit_log'] > 0:
            s['wins'] += 1
    for sym, v in sorted(by_sym.items(), key=lambda x: -x[1]['profit']):
        print(f"  {sym:<20} 笔数={v['count']:<4} 胜率={v['wins']/max(v['count'],1)*100:.1f}%  累计盈利={v['profit']:+.4f} USDT")


if __name__ == '__main__':
    main()
