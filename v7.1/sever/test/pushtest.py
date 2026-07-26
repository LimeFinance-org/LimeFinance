# -*- coding: utf-8 -*-
"""
信号验证测试工具：模拟 pusher.py 的信号扫描逻辑 + receiver.py 的退出策略。
用1m K线回放模拟真实退出（移动止盈 / 曲线止盈 / 止损），
输出：币种、方向、信号时间、开仓价格、退出方式、退出时间、退出盈利%、
最高盈利%、累计盈利%。同时输出到 xlsx 文件方便统计。

运行方式: python pushtest.py
终止: Ctrl+C
依赖: pip install openpyxl
"""
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
import openpyxl

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

FAPI = "https://fapi.binance.com"
TRAIN_JSON = os.path.join(BASE_DIR, "..", "train.json")
LOG_FILE = os.path.join(BASE_DIR, "pushtest.log")
XLSX_FILE = os.path.join(BASE_DIR, "signal_test_results.xlsx")

SCAN_INTERVAL = 60              # 扫描间隔（秒）
MIN_QUOTE_VOLUME = 10_000_000  # 24h 最低成交额
SIGNAL_COOLDOWN = 600          # 同币种同方向信号冷却（秒）
MAX_KLINE_WORKERS = 20         # 并发拉K线线程数
VERIFY_MINUTES = 30            # 验证周期（分钟）

# ---- 退出策略参数: 固定止盈止损 ----
FIXED_TP = 0.012    # 固定止盈 1.2%
FIXED_SL = 0.005    # 固定止损 0.5%

PARAMS = {}
VALID_SYMBOLS = set()
last_pushed = {}

# 待验证信号列表: {symbol, direction, signal_time, entry_price, mom, vol_ratio}
pending_signals = []
# 已验证结果列表
verified_results = []
# 累计盈利
cumulative_profit = 0.0

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)


def log(msg):
    logging.info(msg)


# ==================== 训练参数加载 (与 pusher.py 一致) ====================

def load_params():
    global PARAMS
    if not os.path.exists(TRAIN_JSON):
        log(f"⚠ 训练参数文件不存在: {TRAIN_JSON}")
        PARAMS = {}
        return
    try:
        with open(TRAIN_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log(f"⚠ 读取 train.json 失败: {e}")
        PARAMS = {}
        return

    MIN_TEST_WINRATE = 70.0
    MIN_TEST_TRADES = 15
    MIN_SL_PCT = 0.10
    MAX_OVERFIT_DIFF = 10.0
    MAX_ROUND = 20

    params = {}
    for sym, info in data.items():
        if info.get("status") != "passed":
            continue
        try:
            test_wr = float(info.get("test_winrate", 0))
            test_tr = int(info.get("test_trades", 0))
            train_wr = float(info.get("train_winrate", 0))
            tp_pct = float(info["tp_pct"])
            sl_pct = float(info["sl_pct"])
            rnd = int(info.get("round", 99))
        except (KeyError, ValueError, TypeError):
            continue
        if test_wr < MIN_TEST_WINRATE:
            continue
        if test_tr < MIN_TEST_TRADES:
            continue
        if train_wr - test_wr > MAX_OVERFIT_DIFF:
            continue
        if rnd > MAX_ROUND:
            continue
        if sl_pct < MIN_SL_PCT:
            continue
        params[sym] = {
            "mom_th": float(info["mom_th"]),
            "vol_th": float(info["vol_th"]),
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
        }
    PARAMS = params
    log(f"训练参数加载完成: {len(PARAMS)} 个币种")


def load_symbols():
    global VALID_SYMBOLS
    try:
        data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=10).json()
        VALID_SYMBOLS = {s["symbol"] for s in data["symbols"] if s.get("status") == "TRADING"}
        log(f"交易对加载完成: {len(VALID_SYMBOLS)} 个")
    except Exception as e:
        log(f"交易对加载失败: {e}")


def load_exit_config():
    """输出退出策略参数"""
    log(f"退出策略: 固定止盈 {FIXED_TP*100:.1f}% + 固定止损 {FIXED_SL*100:.1f}%")


# ==================== 信号计算 (与 pusher.py 完全一致) ====================

def compute_direction(closes, volumes, mom_th, vol_th):
    mom = (closes[-1] - closes[-4]) / closes[-4] * 100
    early_vol = volumes[0] + volumes[1]
    recent_vol = volumes[2] + volumes[3] + volumes[4]
    vol_ratio = recent_vol / early_vol if early_vol > 0 else 0
    if mom > mom_th and vol_ratio > vol_th:
        return "LONG", mom, vol_ratio
    elif mom < -mom_th and vol_ratio > vol_th:
        return "SHORT", mom, vol_ratio
    return None, mom, vol_ratio


def fetch_recent_klines(symbol, interval, count=5):
    try:
        r = requests.get(f"{FAPI}/fapi/v1/klines",
                         params={"symbol": symbol, "interval": interval, "limit": count + 1},
                         timeout=3)
        k = r.json()
    except Exception:
        return None
    if not isinstance(k, list) or len(k) < count:
        return None
    now_ms = int(time.time() * 1000)
    if int(k[-1][6]) > now_ms:
        k = k[:-1]
    if len(k) < count:
        return None
    return k[-count:]


def fetch_klines_for_symbol(sym):
    k1m = fetch_recent_klines(sym, "1m", 5)
    k3m = fetch_recent_klines(sym, "3m", 5)
    return sym, k1m, k3m


# ==================== 验证: K线回放模拟真实退出 ====================

def fetch_klines_range(symbol, start_ms, end_ms):
    """拉取指定时间范围的 1m K线"""
    try:
        r = requests.get(f"{FAPI}/fapi/v1/klines",
                         params={"symbol": symbol, "interval": "1m",
                                 "startTime": start_ms, "endTime": end_ms, "limit": 60},
                         timeout=10)
        k = r.json()
    except Exception:
        return None
    if not isinstance(k, list) or len(k) == 0:
        return None
    return k


def simulate_exit(entry_price, direction, klines, tp_pct=None, sl_pct=None):
    """用1m K线逐根回放, 固定止盈止损。

    规则:
    1. 止盈: 价格触及 entry × (1 ± FIXED_TP) → 在该价位平仓
    2. 止损: 价格触及 entry × (1 ∓ FIXED_SL) → 在该价位平仓
    3. 30分钟到期未触发 → 按收盘价平仓

    返回: (exit_price, exit_type, exit_minute, max_profit_pct, real_profit_pct)
    """
    max_profit_pct = 0.0

    for i, k in enumerate(klines):
        minute = i + 1
        h = float(k[2])   # high
        l = float(k[3])   # low
        c = float(k[4])   # close

        # ---- 更新最高盈利 ----
        if direction == "LONG":
            profit_at_extreme = (h - entry_price) / entry_price
        else:
            profit_at_extreme = (entry_price - l) / entry_price
        if profit_at_extreme > max_profit_pct:
            max_profit_pct = profit_at_extreme

        # ---- 同一根K线内先检查止损再检查止盈 ----
        # 止损
        if direction == "LONG" and l <= entry_price * (1 - FIXED_SL):
            exit_price = entry_price * (1 - FIXED_SL)
            real_profit = (exit_price - entry_price) / entry_price
            return exit_price, "止损", minute, max_profit_pct, real_profit
        if direction == "SHORT" and h >= entry_price * (1 + FIXED_SL):
            exit_price = entry_price * (1 + FIXED_SL)
            real_profit = (entry_price - exit_price) / entry_price
            return exit_price, "止损", minute, max_profit_pct, real_profit

        # 止盈
        if direction == "LONG" and h >= entry_price * (1 + FIXED_TP):
            exit_price = entry_price * (1 + FIXED_TP)
            real_profit = (exit_price - entry_price) / entry_price
            return exit_price, "止盈", minute, max_profit_pct, real_profit
        if direction == "SHORT" and l <= entry_price * (1 - FIXED_TP):
            exit_price = entry_price * (1 - FIXED_TP)
            real_profit = (entry_price - exit_price) / entry_price
            return exit_price, "止盈", minute, max_profit_pct, real_profit

    # ---- 30分钟到期未触发 → 持有到期 ----
    final_close = float(klines[-1][4])
    if direction == "LONG":
        real_profit = (final_close - entry_price) / entry_price
    else:
        real_profit = (entry_price - final_close) / entry_price
    return final_close, "持有到期", len(klines), max_profit_pct, real_profit


def verify_signal(sig):
    """验证信号: 拉取K线, 模拟退出, 返回结果"""
    start_ms = int(sig["signal_time"] * 1000)
    end_ms = start_ms + VERIFY_MINUTES * 60 * 1000

    klines = fetch_klines_range(sig["symbol"], start_ms, end_ms)
    if not klines:
        return None

    exit_price, exit_type, exit_min, max_profit, real_profit = simulate_exit(
        sig["entry_price"], sig["direction"], klines,
    )

    return {
        "exit_type": exit_type,
        "exit_minute": exit_min,
        "exit_price": round(exit_price, 6),
        "max_profit_pct": round(max_profit * 100, 2),
        "exit_profit_pct": round(real_profit * 100, 2),
    }


# ==================== XLSX 输出 ====================

def init_xlsx():
    """初始化 xlsx 文件, 写入表头"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "信号验证结果"
    headers = ["序号", "币种", "方向", "信号时间", "开仓价格",
               "退出方式", "退出席分钟", "最高盈利%", "退出盈利%", "累计盈利%"]
    ws.append(headers)
    widths = [6, 14, 8, 20, 12, 10, 10, 12, 12, 12]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    wb.save(XLSX_FILE)


def append_to_xlsx(idx, sig, result, cumulative):
    """追加一行到 xlsx"""
    wb = openpyxl.load_workbook(XLSX_FILE)
    ws = wb.active
    row = [
        idx,
        sig["symbol"],
        sig["direction"],
        datetime.fromtimestamp(sig["signal_time"]).strftime("%Y-%m-%d %H:%M:%S"),
        sig["entry_price"],
        result["exit_type"],
        result["exit_minute"],
        result["max_profit_pct"],
        result["exit_profit_pct"],
        round(cumulative, 2),
    ]
    ws.append(row)
    wb.save(XLSX_FILE)


# ==================== 扫描 + 验证 ====================

def scan_once():
    global pending_signals, cumulative_profit

    now = time.time()

    # ---- 1. 验证已到期的待验证信号 ----
    still_pending = []
    for sig in pending_signals:
        elapsed = now - sig["signal_time"]
        if elapsed >= VERIFY_MINUTES * 60:
            result = verify_signal(sig)
            if result:
                cumulative_profit += result["exit_profit_pct"]
                idx = len(verified_results) + 1
                verified_results.append({
                    "idx": idx,
                    "symbol": sig["symbol"],
                    "direction": sig["direction"],
                    "signal_time": sig["signal_time"],
                    "entry_price": sig["entry_price"],
                    "exit_type": result["exit_type"],
                    "exit_minute": result["exit_minute"],
                    "max_profit_pct": result["max_profit_pct"],
                    "exit_profit_pct": result["exit_profit_pct"],
                    "cumulative_profit": cumulative_profit,
                })
                time_str = datetime.fromtimestamp(sig["signal_time"]).strftime("%m-%d %H:%M:%S")
                log(f"✓ 验证 #{idx} | {sig['symbol']} {sig['direction']} | 信号时间:{time_str} | "
                    f"开仓:{sig['entry_price']} | 退出:{result['exit_type']}({result['exit_minute']}min) | "
                    f"最高盈利:{result['max_profit_pct']:+.2f}% | "
                    f"退出盈利:{result['exit_profit_pct']:+.2f}% | 累计:{cumulative_profit:+.2f}%")
                append_to_xlsx(idx, sig, result, cumulative_profit)
            else:
                log(f"✗ 验证失败 {sig['symbol']} {sig['direction']} (K线拉取失败, 下一轮重试)")
                still_pending.append(sig)  # 验证失败, 保留到下一轮重试
        else:
            still_pending.append(sig)
    pending_signals = still_pending

    if pending_signals:
        log(f"待验证信号: {len(pending_signals)} 个")

    # ---- 2. 正常扫描新信号 ----
    if not PARAMS:
        log("⚠ 无训练参数, 跳过本轮扫描")
        return

    try:
        tickers = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=10).json()
    except Exception as e:
        log(f"获取24hr行情失败: {e}")
        return

    ticker_by_sym = {}
    candidates = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        try:
            qv = float(t.get("quoteVolume", 0))
        except (TypeError, ValueError):
            continue
        if qv < MIN_QUOTE_VOLUME:
            continue
        if any(x in sym for x in ("BULL", "BEAR", "DOWN", "UP")):
            continue
        if VALID_SYMBOLS and sym not in VALID_SYMBOLS:
            continue
        if sym not in PARAMS:
            continue
        candidates.append(sym)
        ticker_by_sym[sym] = t

    if not candidates:
        log(f"#扫描完成: 无候选币 (PARAMS={len(PARAMS)})")
        return

    # 并发拉取K线
    klines_cache = {}
    t_fetch_start = time.time()
    with ThreadPoolExecutor(max_workers=MAX_KLINE_WORKERS) as ex:
        futures = {ex.submit(fetch_klines_for_symbol, sym): sym for sym in candidates}
        for fut in as_completed(futures):
            try:
                sym, k1m, k3m = fut.result()
                klines_cache[sym] = (k1m, k3m)
            except Exception:
                pass
    fetch_elapsed = time.time() - t_fetch_start

    # 串行计算信号
    stats = {"total": len(candidates), "filtered": 0, "resonance_fail": 0,
             "cooldown": 0, "pushed": 0}
    for sym in candidates:
        k1m, k3m = klines_cache.get(sym, (None, None))
        if not k1m or not k3m:
            continue
        params = PARAMS[sym]
        mom_th = params["mom_th"]
        vol_th = params["vol_th"]

        closes_1m = [float(k[4]) for k in k1m]
        volumes_1m = [float(k[5]) for k in k1m]
        closes_3m = [float(k[4]) for k in k3m]
        volumes_3m = [float(k[5]) for k in k3m]

        d1, mom1, vol1 = compute_direction(closes_1m, volumes_1m, mom_th, vol_th)
        if not d1:
            stats["filtered"] += 1
            continue

        d3, mom3, vol3 = compute_direction(closes_3m, volumes_3m, mom_th, vol_th)
        if d3 != d1:
            stats["resonance_fail"] += 1
            continue

        key = f"{sym}_{d1}"
        if now - last_pushed.get(key, 0) < SIGNAL_COOLDOWN:
            stats["cooldown"] += 1
            continue
        last_pushed[key] = now

        # 检查同币种+同方向是否已有待验证信号（相当于持仓中，不重复开）
        if any(p["symbol"] == sym and p["direction"] == d1 for p in pending_signals):
            stats["holding"] = stats.get("holding", 0) + 1
            continue

        t = ticker_by_sym[sym]
        try:
            price = float(t["lastPrice"])
        except (KeyError, TypeError, ValueError):
            price = closes_1m[-1]

        # 记录信号 (不推送, 仅记录)
        sig = {
            "symbol": sym,
            "direction": d1,
            "signal_time": now,
            "entry_price": price,
            "mom": round(mom1, 2),
            "vol_ratio": round(vol1, 2),
        }
        pending_signals.append(sig)
        stats["pushed"] += 1

        time_str = datetime.fromtimestamp(now).strftime("%H:%M:%S")
        log(f">>> 记录信号 {d1} {sym} @ {price} 时间:{time_str} "
            f"TP:{FIXED_TP*100:.1f}% SL:{FIXED_SL*100:.1f}% "
            f"mom:{round(mom1, 2)}% vol:{round(vol1, 1)}x | 待验证({VERIFY_MINUTES}分钟后)")

    log(f"#扫描完成: 候选={stats['total']} K线={fetch_elapsed:.1f}s "
        f"1m过滤={stats['filtered']} 共振失败={stats['resonance_fail']} "
        f"冷却={stats['cooldown']} 持仓中={stats.get('holding', 0)} 新信号={stats['pushed']} "
        f"待验证={len(pending_signals)} 已验证={len(verified_results)} "
        f"累计={cumulative_profit:+.2f}%")


# ==================== MAIN ====================

def main():
    log("=" * 78)
    log(f"信号验证测试工具启动 | 扫描间隔: {SCAN_INTERVAL}s | 验证周期: {VERIFY_MINUTES}分钟")
    log(f"训练参数: {TRAIN_JSON}")
    log(f"输出文件: {XLSX_FILE}")
    log("=" * 78)

    load_params()
    load_symbols()
    load_exit_config()
    init_xlsx()

    round_num = 0
    try:
        while True:
            round_num += 1
            # 每小时重新加载
            if round_num % 60 == 1 and round_num > 1:
                load_symbols()
                load_params()
            t_start = time.time()
            try:
                scan_once()
            except Exception as e:
                log(f"扫描异常: {e}")
            elapsed = time.time() - t_start
            sleep = max(1, SCAN_INTERVAL - elapsed)
            time.sleep(sleep)
    except KeyboardInterrupt:
        log("\n" + "=" * 78)
        log(f"程序终止 | 共验证 {len(verified_results)} 个信号 | 累计盈利: {cumulative_profit:+.2f}%")
        if verified_results:
            wins = sum(1 for r in verified_results if r["exit_profit_pct"] > 0)
            log(f"胜率: {wins}/{len(verified_results)} = {wins/len(verified_results)*100:.1f}%")
            # 按退出方式统计
            from collections import Counter
            exit_stats = Counter(r["exit_type"] for r in verified_results)
            for etype, count in exit_stats.most_common():
                log(f"  {etype}: {count}次")
        log(f"结果已保存到: {XLSX_FILE}")
        log("=" * 78)


if __name__ == "__main__":
    main()
