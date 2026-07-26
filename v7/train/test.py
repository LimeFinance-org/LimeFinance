# -*- coding: utf-8 -*-
"""
策略回测脚本
用法: python test.py -BNBUSDT [-months 6]

策略（与 monitor.py 完全一致）:
  - 5根1m K线: mom = (closes[-1]-closes[-4])/closes[-4]*100
  - 放量: sum(近3根量)/sum(前2根量) > 2.0
  - mom > 0.7  且放量 -> LONG
  - mom < -0.7 且放量 -> SHORT
  - 已有持仓时不再重复开仓
  - 止盈 +5% / 止损 -2.5%（做空反向）
  - 开仓+平仓总手续费 0.1%
"""
import sys
import os
import csv
import time
import requests
from datetime import datetime

import openpyxl
from openpyxl.styles import PatternFill, Font
from openpyxl.utils import get_column_letter

BASE = "https://fapi.binance.com"

FEE = 0.1          # 开+平总手续费 %
TP_PCT = 0.08      # 止盈 5%  0.05
SL_PCT = 0.15     # 止损 2.5%  0.025
MOM_TH = 0.3       # 动量阈值 %  0.7 
VOL_TH = 3.0       # 放量倍数  2.0


def log(msg):
    print(msg, flush=True)


# ==================== 参数解析 ====================

def parse_args():
    symbol = None
    months = 6
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-months", "--months") and i + 1 < len(args):
            months = int(args[i + 1])
            i += 2
            continue
        s = a.lstrip("-").upper()
        if s:
            symbol = s
        i += 1
    if not symbol:
        log("用法: python test.py -BNBUSDT [-months 6]")
        sys.exit(1)
    if not symbol.endswith("USDT"):
        symbol += "USDT"
    return symbol, months


# ==================== K线获取（带本地缓存） ====================

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kline_data")

def cache_file(symbol, interval="1m"):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, f"kline_cache_{symbol}_{interval}.csv")


def load_cache(symbol, interval="1m"):
    path = cache_file(symbol, interval)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", newline="") as f:
        for r in csv.reader(f):
            rows.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])])
    return rows


def save_cache(symbol, rows, interval="1m"):
    with open(cache_file(symbol, interval), "w", newline="") as f:
        w = csv.writer(f)
        w.writerows(rows)


def fetch_klines(symbol, start_ms, end_ms, interval="1m"):
    """分页拉取 [start_ms, end_ms) 的K线, 返回 [open_time, o, h, l, c, v]"""
    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
    out = []
    cur = start_ms
    while cur < end_ms:
        try:
            r = requests.get(f"{BASE}/fapi/v1/klines", params={
                "symbol": symbol, "interval": interval,
                "startTime": cur, "endTime": end_ms, "limit": 1500,
            }, timeout=10)
            data = r.json()
        except Exception as e:
            log(f"  拉取失败 {e}, 3秒后重试...")
            time.sleep(3)
            continue
        if isinstance(data, dict):  # 错误响应
            log(f"  API错误: {data}")
            sys.exit(1)
        if not data:
            break
        for k in data:
            out.append([int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])])
        cur = int(data[-1][0]) + interval_ms
        log(f"  已获取至 {datetime.fromtimestamp(cur/1000).strftime('%Y-%m-%d %H:%M')} (共{len(out)}根)")
        if len(data) < 1500:
            break
        time.sleep(0.15)
    return out


def get_klines(symbol, months, interval="1m"):
    now_ms = int(time.time() * 1000) // 60000 * 60000
    start_ms = now_ms - months * 30 * 86400 * 1000

    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
    cached = load_cache(symbol, interval)
    if cached:
        log(f"本地缓存({interval}): {len(cached)} 根 ({datetime.fromtimestamp(cached[0][0]/1000)} ~ {datetime.fromtimestamp(cached[-1][0]/1000)})")
        # 补前段: 缓存起点晚于所需起点
        if cached[0][0] > start_ms:
            log(f"补前段({interval})...")
            front = fetch_klines(symbol, start_ms, cached[0][0], interval)
            cached = front + cached
        # 补尾部
        tail_start = cached[-1][0] + interval_ms
        if tail_start < now_ms:
            log(f"增量更新缓存尾部({interval})...")
            cached += fetch_klines(symbol, tail_start, now_ms, interval)
        save_cache(symbol, cached, interval)
        return [k for k in cached if k[0] >= start_ms]

    log(f"拉取 {symbol} 最近{months}个月 {interval} K线 (约{months*30*1440}根)...")
    rows = fetch_klines(symbol, start_ms, now_ms, interval)
    save_cache(symbol, rows, interval)
    return rows


# ==================== 回测 ====================

def backtest(symbol, klines):
    """滚动回测: 每根K线收盘时刻判定信号, 持仓期间不重复开仓"""
    trades = []
    pos = None  # dict: direction, entry, entry_time, tp, sl
    cum = 0.0

    for i in range(4, len(klines)):
        t, o, h, l, c, v = klines[i]

        # ---- 持仓中: 检查止盈/止损 (用最高/最低价判定盘中触发, 同根先触止损保守处理) ----
        if pos:
            if pos["direction"] == "LONG":
                hit_sl = l <= pos["sl"]
                hit_tp = h >= pos["tp"]
            else:
                hit_sl = h >= pos["sl"]
                hit_tp = l <= pos["tp"]

            if hit_sl:  # 同根同时触发时保守按止损算
                exit_price, result = pos["sl"], "止损"
                pnl = -SL_PCT * 100 - FEE
            elif hit_tp:
                exit_price, result = pos["tp"], "止盈"
                pnl = TP_PCT * 100 - FEE
            else:
                exit_price = None

            if exit_price is not None:
                cum += pnl
                trades.append({
                    "symbol": symbol,
                    "open_time": pos["entry_time"],
                    "direction": pos["direction"],
                    "entry": pos["entry"],
                    "close_time": datetime.fromtimestamp(t / 1000),
                    "result": result,
                    "exit": exit_price,
                    "pnl": pnl,
                    "cum": cum,
                })
                pos = None
            continue  # 持仓期间(含刚平仓这根)不开新仓

        # ---- 空仓: 判定信号 (与 monitor.py 相同的5根窗口) ----
        closes = [klines[j][4] for j in range(i - 4, i + 1)]
        volumes = [klines[j][5] for j in range(i - 4, i + 1)]
        mom = (closes[-1] - closes[-4]) / closes[-4] * 100
        early_vol = volumes[0] + volumes[1]
        recent_vol = volumes[2] + volumes[3] + volumes[4]
        vol_ratio = recent_vol / early_vol if early_vol > 0 else 0

        direction = None
        if mom > MOM_TH and vol_ratio > VOL_TH:
            direction = "LONG"
        elif mom < -MOM_TH and vol_ratio > VOL_TH:
            direction = "SHORT"

        if direction:
            entry = c
            if direction == "LONG":
                tp, sl = entry * (1 + TP_PCT), entry * (1 - SL_PCT)
            else:
                tp, sl = entry * (1 - TP_PCT), entry * (1 + SL_PCT)
            pos = {
                "direction": direction, "entry": entry,
                "entry_time": datetime.fromtimestamp(t / 1000),
                "tp": tp, "sl": sl,
            }

    # 回测结束仍有持仓 -> 按最后收盘价强平
    if pos:
        last = klines[-1]
        c = last[4]
        if pos["direction"] == "LONG":
            pnl = (c - pos["entry"]) / pos["entry"] * 100 - FEE
        else:
            pnl = (pos["entry"] - c) / pos["entry"] * 100 - FEE
        cum += pnl
        trades.append({
            "symbol": symbol,
            "open_time": pos["entry_time"],
            "direction": pos["direction"],
            "entry": pos["entry"],
            "close_time": datetime.fromtimestamp(last[0] / 1000),
            "result": "到期强平",
            "exit": c,
            "pnl": pnl,
            "cum": cum,
        })

    return trades


# ==================== 输出 ====================

def lerp_color(c1, c2, ratio):
    """在两个RGB颜色之间插值, 返回 'RRGGBB'"""
    return "".join(f"{int(a + (b - a) * ratio):02X}" for a, b in zip(c1, c2))


def row_color(pnl):
    if pnl >= 0:
        i = min(pnl / (TP_PCT * 100), 1.0)          # 0~5% 映射
        return lerp_color((220, 245, 220), (60, 160, 60), i)   # 浅绿 -> 深绿
    else:
        i = min(-pnl / (SL_PCT * 100 + FEE), 1.0)   # 0~2.6% 映射
        return lerp_color((250, 225, 225), (200, 60, 60), i)   # 浅红 -> 深红


def fmt_price(p):
    return f"{p:.8f}".rstrip("0").rstrip(".")


def output(symbol, months, trades, klines):
    headers = ["币种", "开仓时间", "方向", "开仓价", "平仓时间", "止盈/止损", "平仓价格", "收益率", "累计收益率"]

    # ---- 终端表格 ----
    log("")
    log("-" * 128)
    log(f"{'币种':<10}{'开仓时间':<21}{'方向':<7}{'开仓价':<14}{'平仓时间':<21}{'止盈/止损':<9}{'平仓价格':<14}{'收益率':<10}{'累计收益率':<10}")
    log("-" * 128)
    for tr in trades:
        log(f"{tr['symbol']:<10}"
            f"{tr['open_time'].strftime('%Y-%m-%d %H:%M'):<21}"
            f"{tr['direction']:<7}"
            f"{fmt_price(tr['entry']):<14}"
            f"{tr['close_time'].strftime('%Y-%m-%d %H:%M'):<21}"
            f"{tr['result']:<9}"
            f"{fmt_price(tr['exit']):<14}"
            f"{tr['pnl']:+.2f}%    "
            f"{tr['cum']:+.2f}%")
    log("-" * 128)

    # ---- 统计 ----
    n = len(trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    longs = [t for t in trades if t["direction"] == "LONG"]
    shorts = [t for t in trades if t["direction"] == "SHORT"]
    cum = trades[-1]["cum"] if trades else 0.0
    log("")
    log(f"回测区间: {datetime.fromtimestamp(klines[0][0]/1000)} ~ {datetime.fromtimestamp(klines[-1][0]/1000)}  (最近{months}个月, {len(klines)}根1m K线)")
    log(f"总交易: {n} 笔 | 多: {len(longs)} 空: {len(shorts)}")
    if n:
        log(f"止盈: {len(wins)} 笔 | 止损: {len(losses)} 笔 | 胜率: {len(wins)/n*100:.1f}%")
    log(f"手续费: 每笔 {FEE}% | 止盈 {TP_PCT*100}% / 止损 {SL_PCT*100}%")
    log(f"累计收益率(单利): {cum:+.2f}%")

    # ---- Excel ----
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"{symbol}回测"
    widths = [12, 18, 8, 14, 18, 10, 14, 10, 12]
    for col, (h, w) in enumerate(zip(headers, widths), 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.fill = PatternFill(start_color="C0C0C0", end_color="C0C0C0", fill_type="solid")
        cell.font = Font(bold=True)
        ws.column_dimensions[get_column_letter(col)].width = w
    ws.freeze_panes = "A2"

    for r, tr in enumerate(trades, 2):
        row = [
            tr["symbol"],
            tr["open_time"].strftime("%Y-%m-%d %H:%M"),
            tr["direction"],
            fmt_price(tr["entry"]),
            tr["close_time"].strftime("%Y-%m-%d %H:%M"),
            tr["result"],
            fmt_price(tr["exit"]),
            f"{tr['pnl']:+.2f}%",
            f"{tr['cum']:+.2f}%",
        ]
        color = row_color(tr["pnl"])
        fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
        for col, val in enumerate(row, 1):
            cell = ws.cell(row=r, column=col, value=val)
            cell.fill = fill

    # 末尾统计行
    sr = len(trades) + 3
    ws.cell(row=sr, column=1, value=f"总交易 {n} 笔 | 胜率 {len(wins)/n*100:.1f}% | 累计收益率(单利) {cum:+.2f}%" if n else "无交易").font = Font(bold=True)

    out_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"backtest_{symbol}.xlsx")
    wb.save(out_file)
    log(f"\nExcel已保存: {out_file}")


# ==================== MAIN ====================

if __name__ == "__main__":
    symbol, months = parse_args()
    log(f"回测 {symbol} | 最近{months}个月 | 1m K线 | 策略: 动量±{MOM_TH}% + 放量{VOL_TH}x | 止盈{TP_PCT*100}%/止损{SL_PCT*100}% | 手续费{FEE}%")
    klines = get_klines(symbol, months)
    if len(klines) < 10:
        log("K线数据不足, 退出")
        sys.exit(1)
    log(f"K线就绪: {len(klines)} 根")
    trades = backtest(symbol, klines)
    output(symbol, months, trades, klines)
