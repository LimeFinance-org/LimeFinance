# -*- coding: utf-8 -*-
"""
TP/SL 参数扫描: TP 1%-10% x SL 1%-10% 共 100 种组合
预计算 TSS 信号点后, 快速扫描每种组合的回测结果。
"""
import os
import sys
import time
import pickle
import numpy as np
from concurrent.futures import ThreadPoolExecutor, as_completed

# 复用 backtest_tss_v3 的函数和常量
sys.path.insert(0, r'c:\Users\baby\Desktop\LimeFinance\ema')
from backtest_tss_v3 import (
    compute_tss_array, detect_signals, get_candidate_symbols,
    fetch_klines_for_symbol,
    EMA_LEN_4, PERSISTENCE_LENGTH, ONE_MONTH_MS,
    MAX_KLINE_WORKERS, OUTPUT_DIR,
)

# K线缓存文件 (避免重复请求 Binance API 被封)
KLINE_CACHE_FILE = os.path.join(OUTPUT_DIR, "kline_cache_1m.pkl")
CACHE_MAX_AGE = 2 * 3600  # 缓存最大有效期 2 小时


def load_kline_cache():
    """加载本地 K线缓存, 如果有效则返回 (klines_cache, candidates), 否则返回 None"""
    if not os.path.exists(KLINE_CACHE_FILE):
        return None
    age = time.time() - os.path.getmtime(KLINE_CACHE_FILE)
    if age > CACHE_MAX_AGE:
        print(f"缓存已过期 ({age/3600:.1f}小时前), 重新拉取")
        return None
    try:
        with open(KLINE_CACHE_FILE, 'rb') as f:
            data = pickle.load(f)
        print(f"从缓存加载 K线: {len(data['klines'])} 个币种, 候选 {len(data['candidates'])} 个 (缓存于 {time.ctime(data['ts'])})")
        return data['klines'], data['candidates']
    except Exception as e:
        print(f"缓存加载失败: {e}, 重新拉取")
        return None


def save_kline_cache(klines_cache, candidates):
    """保存 K线缓存到本地"""
    try:
        with open(KLINE_CACHE_FILE, 'wb') as f:
            pickle.dump({
                'klines': klines_cache,
                'candidates': candidates,
                'ts': time.time(),
            }, f)
        print(f"K线缓存已保存: {KLINE_CACHE_FILE}")
    except Exception as e:
        print(f"缓存保存失败: {e}")


def backtest_with_params(closes, signals, tp_pct, sl_pct):
    """用指定 TP/SL 回测单个币种 (信号已预计算, 只做仓位管理)。
    规则: 已开仓未平仓时不重复开同方向仓位。"""
    if not signals:
        return []
    n = len(closes)
    sig_by_idx = {}
    for sig_idx, sig_dir in signals:
        sig_by_idx.setdefault(sig_idx, []).append(sig_dir)

    trades = []
    position = None
    for i in range(n):
        # 1) 检查平仓 (用收盘价)
        if position is not None:
            exit_price = None
            exit_reason = None
            if position['direction'] == 'LONG':
                if closes[i] >= position['entry_price'] * (1 + tp_pct):
                    exit_price, exit_reason = closes[i], 'TP'
                elif closes[i] <= position['entry_price'] * (1 - sl_pct):
                    exit_price, exit_reason = closes[i], 'SL'
            else:
                if closes[i] <= position['entry_price'] * (1 - tp_pct):
                    exit_price, exit_reason = closes[i], 'TP'
                elif closes[i] >= position['entry_price'] * (1 + sl_pct):
                    exit_price, exit_reason = closes[i], 'SL'
            if exit_price is not None:
                if position['direction'] == 'LONG':
                    pnl = (exit_price - position['entry_price']) / position['entry_price'] * 100
                else:
                    pnl = (position['entry_price'] - exit_price) / position['entry_price'] * 100
                trades.append({
                    'direction': position['direction'],
                    'pnl_pct': round(pnl, 4),
                    'exit_reason': exit_reason,
                    'hold_bars': i - position['entry_idx'],
                })
                position = None
        # 2) 开仓 (只在无持仓时)
        if position is None and i in sig_by_idx:
            position = {
                'direction': sig_by_idx[i][0],
                'entry_price': closes[i],
                'entry_idx': i,
            }
    # 末尾未平仓
    if position is not None:
        last = n - 1
        ep = closes[last]
        if position['direction'] == 'LONG':
            pnl = (ep - position['entry_price']) / position['entry_price'] * 100
        else:
            pnl = (position['entry_price'] - ep) / position['entry_price'] * 100
        trades.append({
            'direction': position['direction'],
            'pnl_pct': round(pnl, 4),
            'exit_reason': 'OPEN',
            'hold_bars': last - position['entry_idx'],
        })
    return trades


def main():
    print("=" * 78)
    print("TP/SL 参数扫描 | TP 1%-10% x SL 1%-10% | 最近1个月 1m K线")
    print("=" * 78)

    # 1) 优先使用缓存, 避免重复请求 Binance API 被封
    cached = load_kline_cache()
    if cached:
        klines_cache, candidates = cached
    else:
        candidates = get_candidate_symbols()
        if not candidates:
            return
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - ONE_MONTH_MS
        print(f"\n拉取 K线...")
        klines_cache = {}
        syms = [sym for sym, _ in candidates]
        with ThreadPoolExecutor(max_workers=MAX_KLINE_WORKERS) as ex:
            futures = {ex.submit(fetch_klines_for_symbol, sym, start_ms, end_ms): sym for sym in syms}
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    s, k = fut.result()
                    if k and len(k) >= EMA_LEN_4 + PERSISTENCE_LENGTH + 5:
                        klines_cache[s] = k
                except:
                    pass
        print(f"有数据: {len(klines_cache)} 个币种")
        save_kline_cache(klines_cache, candidates)

    # 3) 预计算信号点 (只算一次)
    print(f"预计算 TSS 信号...")
    symbol_data = {}
    t_pre = time.time()
    for sym, k in klines_cache.items():
        result = compute_tss_array(k)
        if result is None:
            continue
        tss, bull_align, bear_align = result
        signals = detect_signals(tss, bull_align, bear_align)
        if not signals:
            continue
        closes = np.array([float(kl[4]) for kl in k])
        symbol_data[sym] = (closes, signals)
    print(f"有信号: {len(symbol_data)} 个币种, 预计算耗时 {time.time()-t_pre:.1f}s")

    # 4) 参数扫描
    tp_range = [i / 100 for i in range(1, 11)]
    sl_range = [i / 100 for i in range(1, 11)]
    total_combos = len(tp_range) * len(sl_range)
    print(f"\n参数扫描: {total_combos} 种组合")

    results = []
    t_sweep = time.time()
    for ti, tp in enumerate(tp_range):
        for si, sl in enumerate(sl_range):
            all_trades = []
            for sym, (closes, signals) in symbol_data.items():
                trades = backtest_with_params(closes, signals, tp, sl)
                for t in trades:
                    t['symbol'] = sym
                    all_trades.append(t)
            n = len(all_trades)
            if n == 0:
                continue
            wins = len([t for t in all_trades if t['pnl_pct'] > 0])
            total_pnl = sum(t['pnl_pct'] for t in all_trades)
            tp_n = len([t for t in all_trades if t['exit_reason'] == 'TP'])
            sl_n = len([t for t in all_trades if t['exit_reason'] == 'SL'])
            open_n = len([t for t in all_trades if t['exit_reason'] == 'OPEN'])
            long_pnl = sum(t['pnl_pct'] for t in all_trades if t['direction'] == 'LONG')
            short_pnl = sum(t['pnl_pct'] for t in all_trades if t['direction'] == 'SHORT')
            avg_hold = sum(t['hold_bars'] for t in all_trades) / n
            results.append({
                'tp': tp * 100, 'sl': sl * 100, 'trades': n,
                'win_rate': wins / n * 100, 'total_pnl': total_pnl,
                'avg_pnl': total_pnl / n, 'tp_n': tp_n, 'sl_n': sl_n,
                'open_n': open_n, 'long_pnl': long_pnl, 'short_pnl': short_pnl,
                'avg_hold': avg_hold,
            })
        print(f"  TP={tp*100:.0f}% 完成 ({ti+1}/{len(tp_range)}, 累计 {time.time()-t_sweep:.1f}s)")

    print(f"扫描完成, 耗时 {time.time()-t_sweep:.1f}s")
    generate_sweep_report(results)


def generate_sweep_report(results):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("openpyxl 未安装, 仅输出控制台")
        print_console(results)
        return

    wb = openpyxl.Workbook()
    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", fgColor="4472C4")
    green_fill = PatternFill("solid", fgColor="E2EFDA")
    red_fill = PatternFill("solid", fgColor="FCE4E4")
    yellow_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Side(border_style="thin", color="CCCCCC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ===== Sheet 1: 参数扫描明细 (按总收益降序) =====
    ws = wb.active
    ws.title = "参数扫描"
    headers = ['TP%', 'SL%', '总笔数', '胜率%', '总收益%', '平均收益%', 'TP笔数', 'SL笔数', '未平仓', '多头收益%', '空头收益%', '平均持仓(分)']
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')

    results.sort(key=lambda x: -x['total_pnl'])
    for i, r in enumerate(results, start=2):
        ws.cell(row=i, column=1, value=r['tp'])
        ws.cell(row=i, column=2, value=r['sl'])
        ws.cell(row=i, column=3, value=r['trades'])
        ws.cell(row=i, column=4, value=round(r['win_rate'], 2))
        cell_pnl = ws.cell(row=i, column=5, value=round(r['total_pnl'], 2))
        cell_pnl.fill = green_fill if r['total_pnl'] > 0 else red_fill
        ws.cell(row=i, column=6, value=round(r['avg_pnl'], 4))
        ws.cell(row=i, column=7, value=r['tp_n'])
        ws.cell(row=i, column=8, value=r['sl_n'])
        ws.cell(row=i, column=9, value=r['open_n'])
        ws.cell(row=i, column=10, value=round(r['long_pnl'], 2))
        ws.cell(row=i, column=11, value=round(r['short_pnl'], 2))
        ws.cell(row=i, column=12, value=round(r['avg_hold'], 1))
        for c in range(1, len(headers) + 1):
            ws.cell(row=i, column=c).border = border
        if i == 2:  # 最佳组合高亮
            for c in range(1, 3):
                ws.cell(row=i, column=c).fill = yellow_fill

    widths = [8, 8, 10, 10, 12, 12, 10, 10, 10, 12, 12, 14]
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = 'A2'

    # ===== Sheet 2: 收益矩阵 =====
    ws2 = wb.create_sheet("收益矩阵")
    ws2['A1'] = "总收益% (行=TP%, 列=SL%)"
    ws2['A1'].font = Font(bold=True, size=12)
    tp_values = sorted(set(r['tp'] for r in results))
    sl_values = sorted(set(r['sl'] for r in results))
    for j, sl in enumerate(sl_values, start=2):
        cell = ws2.cell(row=2, column=j, value=f"SL={sl:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for i, tp in enumerate(tp_values, start=3):
        cell = ws2.cell(row=i, column=1, value=f"TP={tp:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        for j, sl in enumerate(sl_values, start=2):
            r = next((x for x in results if x['tp'] == tp and x['sl'] == sl), None)
            if r:
                cell = ws2.cell(row=i, column=j, value=round(r['total_pnl'], 2))
                cell.fill = green_fill if r['total_pnl'] > 0 else red_fill
                cell.border = border
                cell.alignment = Alignment(horizontal='center')
    for c in range(1, len(sl_values) + 2):
        ws2.column_dimensions[get_column_letter(c)].width = 12

    # ===== Sheet 3: 胜率矩阵 =====
    ws3 = wb.create_sheet("胜率矩阵")
    ws3['A1'] = "胜率% (行=TP%, 列=SL%)"
    ws3['A1'].font = Font(bold=True, size=12)
    for j, sl in enumerate(sl_values, start=2):
        cell = ws3.cell(row=2, column=j, value=f"SL={sl:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for i, tp in enumerate(tp_values, start=3):
        cell = ws3.cell(row=i, column=1, value=f"TP={tp:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        for j, sl in enumerate(sl_values, start=2):
            r = next((x for x in results if x['tp'] == tp and x['sl'] == sl), None)
            if r:
                cell = ws3.cell(row=i, column=j, value=round(r['win_rate'], 2))
                cell.fill = green_fill if r['win_rate'] >= 50 else red_fill
                cell.border = border
                cell.alignment = Alignment(horizontal='center')
    for c in range(1, len(sl_values) + 2):
        ws3.column_dimensions[get_column_letter(c)].width = 12

    # ===== Sheet 4: 笔数矩阵 =====
    ws4 = wb.create_sheet("笔数矩阵")
    ws4['A1'] = "交易笔数 (行=TP%, 列=SL%)"
    ws4['A1'].font = Font(bold=True, size=12)
    for j, sl in enumerate(sl_values, start=2):
        cell = ws4.cell(row=2, column=j, value=f"SL={sl:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for i, tp in enumerate(tp_values, start=3):
        cell = ws4.cell(row=i, column=1, value=f"TP={tp:.0f}%")
        cell.font = header_font
        cell.fill = header_fill
        for j, sl in enumerate(sl_values, start=2):
            r = next((x for x in results if x['tp'] == tp and x['sl'] == sl), None)
            if r:
                cell = ws4.cell(row=i, column=j, value=r['trades'])
                cell.border = border
                cell.alignment = Alignment(horizontal='center')
    for c in range(1, len(sl_values) + 2):
        ws4.column_dimensions[get_column_letter(c)].width = 12

    out_path = os.path.join(OUTPUT_DIR, "sweep_tp_sl_report.xlsx")
    wb.save(out_path)
    print(f"\n报告: {out_path}")
    print_console(results)


def print_console(results):
    results.sort(key=lambda x: -x['total_pnl'])
    print(f"\n{'='*90}")
    print("Top 10 组合 (按总收益):")
    print(f"{'TP%':>5} {'SL%':>5} {'笔数':>6} {'胜率%':>8} {'总收益%':>10} {'平均%':>8} {'多头%':>10} {'空头%':>10} {'持仓(分)':>10}")
    for r in results[:10]:
        print(f"{r['tp']:>5.0f} {r['sl']:>5.0f} {r['trades']:>6} {r['win_rate']:>8.2f} {r['total_pnl']:>10.2f} "
              f"{r['avg_pnl']:>8.4f} {r['long_pnl']:>10.2f} {r['short_pnl']:>10.2f} {r['avg_hold']:>10.1f}")
    print(f"\nBottom 5 组合:")
    for r in results[-5:]:
        print(f"{r['tp']:>5.0f} {r['sl']:>5.0f} {r['trades']:>6} {r['win_rate']:>8.2f} {r['total_pnl']:>10.2f} "
              f"{r['avg_pnl']:>8.4f} {r['long_pnl']:>10.2f} {r['short_pnl']:>10.2f} {r['avg_hold']:>10.1f}")
    print(f"{'='*90}")


if __name__ == "__main__":
    main()
