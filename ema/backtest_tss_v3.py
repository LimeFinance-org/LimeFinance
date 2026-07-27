# -*- coding: utf-8 -*-
"""
EMA TSS v3 策略回测
- 币种筛选: 符合 push.py 条件 (USDT永续 + 24h成交额>=30M + 非杠杆 + TRADING)
- 数据: 最近1个月 1分钟K线
- 信号: TSS上穿+65且EMA多头排列近期形成 -> LONG; TSS下穿-65且空头排列近期形成 -> SHORT
- 仓位规则: 已开仓未平仓时不重复开同方向仓位
- 止盈5% / 止损5% (用收盘价判断)
- 策略源: c:/Users/baby/Desktop/LimeFinance/v7.2/push/push.py
"""
import os
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import numpy as np
import requests

warnings.filterwarnings("ignore")

# ==================== 配置 ====================
FAPI = "https://fapi.binance.com"
MIN_QUOTE_VOLUME = 30_000_000  # 24h 最低成交额 (USDT)
KLINE_INTERVAL = "1m"
KLINE_LIMIT = 1500  # 每次请求最多 1500 根
ONE_MONTH_MS = 30 * 24 * 60 * 60 * 1000  # 1个月的毫秒数
MAX_KLINE_WORKERS = 20

# TP/SL
TP_PCT = 0.1
SL_PCT = 0.1

# ==================== EMA TSS v3 指标参数 (与 push.py 一致) ====================
EMA_LEN_1 = 34
EMA_LEN_2 = 60
EMA_LEN_3 = 80
EMA_LEN_4 = 200
ATR_LEN = 14
SLOPE_LOOKBACK_1 = 3
SLOPE_LOOKBACK_2 = 5
SLOPE_LOOKBACK_3 = 5
SLOPE_LOOKBACK_4 = 10
SLOPE_DEADZONE = 0.05
SLOPE_FULL = 0.50
DISTANCE_DEADZONE = 0.05
DISTANCE_FULL = 0.30
PERSISTENCE_LENGTH = 10
VOL_AVG_LEN = 20
VOL_RATIO_FULL = 1.5
VOL_RATIO_DEADZONE = 1.0
RSI_LEN = 14
RSI_BULL = 55
RSI_BEAR = 45
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
ATR_RATIO_FULL = 0.30
ATR_RATIO_DEADZONE = 0.10
W_ALIGNMENT = 20.0
W_SLOPE = 20.0
W_DISTANCE = 20.0
W_PERSISTENCE = 15.0
W_VOLUME = 15.0
W_MOMENTUM = 5.0
W_ATR = 5.0
TREND_THRESHOLD = 65.0
RECENT_CROSS_LOOKBACK = 9

OUTPUT_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"


# ==================== 指标计算 (复用 push.py) ====================
def ema(values, length):
    v = np.asarray(values, dtype=float)
    out = np.full_like(v, np.nan)
    if len(v) == 0:
        return out
    alpha = 2.0 / (length + 1)
    prev = v[0]
    out[0] = prev
    for i in range(1, len(v)):
        prev = alpha * v[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def sma(values, length):
    v = np.asarray(values, dtype=float)
    out = np.full_like(v, np.nan)
    if len(v) < length:
        return out
    cumsum = np.cumsum(v)
    out[length - 1:] = (cumsum[length - 1:] - np.concatenate(([0], cumsum[:-length]))) / length
    return out


def rsi(values, length):
    v = np.asarray(values, dtype=float)
    n = len(v)
    out = np.full(n, np.nan)
    if n <= length:
        return out
    diff = np.diff(v)
    gain = np.where(diff > 0, diff, 0.0)
    loss = np.where(diff < 0, -diff, 0.0)
    avg_gain = np.mean(gain[:length])
    avg_loss = np.mean(loss[:length])
    out[length] = 100 - 100 / (1 + (avg_gain / avg_loss if avg_loss != 0 else np.inf))
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gain[i - 1]) / length
        avg_loss = (avg_loss * (length - 1) + loss[i - 1]) / length
        if avg_loss == 0:
            out[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            out[i] = 100 - 100 / (1 + rs)
    return out


def true_range(highs, lows, closes):
    h = np.asarray(highs, dtype=float)
    l = np.asarray(lows, dtype=float)
    c = np.asarray(closes, dtype=float)
    n = len(c)
    tr = np.empty(n)
    tr[0] = h[0] - l[0]
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    return tr


def atr(highs, lows, closes, length):
    tr = true_range(highs, lows, closes)
    out = np.full_like(tr, np.nan)
    if len(tr) <= length:
        return out
    prev = np.mean(tr[:length])
    out[length - 1] = prev
    for i in range(length, len(tr)):
        prev = (prev * (length - 1) + tr[i]) / length
        out[i] = prev
    return out


def macd(values, fast, slow, signal_len):
    v = np.asarray(values, dtype=float)
    ema_fast = ema(v, fast)
    ema_slow = ema(v, slow)
    macd_line = ema_fast - ema_slow
    first_valid = np.where(~np.isnan(macd_line))[0]
    if len(first_valid) == 0:
        nan = np.full_like(v, np.nan)
        return nan, nan, nan
    start = first_valid[0]
    sig = np.full_like(v, np.nan)
    alpha = 2.0 / (signal_len + 1)
    prev = macd_line[start]
    sig[start] = prev
    for i in range(start + 1, len(v)):
        prev = alpha * macd_line[i] + (1 - alpha) * prev
        sig[i] = prev
    hist = macd_line - sig
    return macd_line, sig, hist


def normalize_score(value, deadzone, full_value):
    abs_v = abs(value)
    if abs_v <= deadzone:
        return 0.0
    if abs_v >= full_value:
        return 1.0 if value > 0 else -1.0
    mag = (abs_v - deadzone) / (full_value - deadzone)
    return mag if value > 0 else -mag


def normalize_positive(value, deadzone, full_value):
    if value <= deadzone:
        return 0.0
    if value >= full_value:
        return 1.0
    return (value - deadzone) / (full_value - deadzone)



# ==================== TSS 计算 (返回完整数组, 用于回测遍历) ====================
def compute_tss_array(klines):
    """计算 TSS 分数数组和排列布尔数组, 用于回测遍历所有信号点。
    返回 (tss, bull_align, bear_align) 或 None (数据不足)"""
    if not klines or len(klines) < EMA_LEN_4 + PERSISTENCE_LENGTH + 5:
        return None

    closes = np.array([float(k[4]) for k in klines], dtype=float)
    highs = np.array([float(k[2]) for k in klines], dtype=float)
    lows = np.array([float(k[3]) for k in klines], dtype=float)
    volumes = np.array([float(k[5]) for k in klines], dtype=float)
    opens = np.array([float(k[1]) for k in klines], dtype=float)
    n = len(closes)

    ema1 = ema(closes, EMA_LEN_1)
    ema2 = ema(closes, EMA_LEN_2)
    ema3 = ema(closes, EMA_LEN_3)
    ema4 = ema(closes, EMA_LEN_4)
    atr_arr = atr(highs, lows, closes, ATR_LEN)
    vol_sma = sma(volumes, VOL_AVG_LEN)
    vol_ratio_arr = np.where(vol_sma > 0, volumes / vol_sma, 1.0)
    rsi_arr = rsi(closes, RSI_LEN)
    _macd_line, _sig_line, macd_hist = macd(closes, MACD_FAST, MACD_SLOW, MACD_SIGNAL)
    macd_hist_norm = np.where(atr_arr != 0, macd_hist / atr_arr, 0.0)
    atr_ratio_arr = np.where(closes != 0, (atr_arr / closes) * 100.0, 0.0)

    # ---- 1) 排列分 ----
    align12 = np.where(ema1 > ema2, 1.0, np.where(ema1 < ema2, -1.0, 0.0))
    align23 = np.where(ema2 > ema3, 1.0, np.where(ema2 < ema3, -1.0, 0.0))
    align34 = np.where(ema3 > ema4, 1.0, np.where(ema3 < ema4, -1.0, 0.0))
    alignment_raw = align12 + align23 + align34
    alignment_score = alignment_raw / 3.0 * W_ALIGNMENT

    # ---- 2) 斜率分 ----
    def safe_slope(ema_arr, lookback):
        out = np.zeros(n)
        for i in range(n):
            if i < lookback or atr_arr[i] == 0 or np.isnan(ema_arr[i]) or np.isnan(ema_arr[i - lookback]):
                out[i] = 0.0
            else:
                out[i] = (ema_arr[i] - ema_arr[i - lookback]) / atr_arr[i]
        return out

    slope1 = safe_slope(ema1, SLOPE_LOOKBACK_1)
    slope2 = safe_slope(ema2, SLOPE_LOOKBACK_2)
    slope3 = safe_slope(ema3, SLOPE_LOOKBACK_3)
    slope4 = safe_slope(ema4, SLOPE_LOOKBACK_4)
    slope_score1 = np.array([normalize_score(x, SLOPE_DEADZONE, SLOPE_FULL) for x in slope1])
    slope_score2 = np.array([normalize_score(x, SLOPE_DEADZONE, SLOPE_FULL) for x in slope2])
    slope_score3 = np.array([normalize_score(x, SLOPE_DEADZONE, SLOPE_FULL) for x in slope3])
    slope_score4 = np.array([normalize_score(x, SLOPE_DEADZONE, SLOPE_FULL) for x in slope4])
    slope_weighted = slope_score1 * 0.35 + slope_score2 * 0.25 + slope_score3 * 0.20 + slope_score4 * 0.20
    slope_score = slope_weighted * W_SLOPE

    # ---- 3) 距离分 ----
    def safe_dist(a, b):
        out = np.zeros(n)
        for i in range(n):
            if atr_arr[i] == 0 or np.isnan(a[i]) or np.isnan(b[i]):
                out[i] = 0.0
            else:
                out[i] = (a[i] - b[i]) / atr_arr[i]
        return out

    dist12 = safe_dist(ema1, ema2)
    dist23 = safe_dist(ema2, ema3)
    dist34 = safe_dist(ema3, ema4)
    d_score12 = np.array([normalize_score(x, DISTANCE_DEADZONE, DISTANCE_FULL) for x in dist12])
    d_score23 = np.array([normalize_score(x, DISTANCE_DEADZONE, DISTANCE_FULL) for x in dist23])
    d_score34 = np.array([normalize_score(x, DISTANCE_DEADZONE, DISTANCE_FULL) for x in dist34])
    distance_weighted = d_score12 * 0.40 + d_score23 * 0.30 + d_score34 * 0.30
    distance_score = distance_weighted * W_DISTANCE

    # ---- 4) 持续性分 ----
    bull_align = (ema1 > ema2) & (ema2 > ema3) & (ema3 > ema4)
    bear_align = (ema1 < ema2) & (ema2 < ema3) & (ema3 < ema4)
    persistence_score = np.zeros(n)
    for i in range(n):
        if i < PERSISTENCE_LENGTH - 1:
            persistence_score[i] = 0.0
            continue
        bull_cnt = int(np.sum(bull_align[i - PERSISTENCE_LENGTH + 1: i + 1]))
        bear_cnt = int(np.sum(bear_align[i - PERSISTENCE_LENGTH + 1: i + 1]))
        persistence_score[i] = (bull_cnt - bear_cnt) / PERSISTENCE_LENGTH * W_PERSISTENCE

    # ---- 5) 量能分 ----
    vol_ratio_score = np.array([normalize_positive(x, VOL_RATIO_DEADZONE, VOL_RATIO_FULL) for x in vol_ratio_arr])
    trend_direction = np.where(alignment_raw > 0, 1.0, np.where(alignment_raw < 0, -1.0, 0.0))
    vol_direction = np.where(closes > opens, 1.0, np.where(closes < opens, -1.0, 0.0))
    vol_alignment = np.zeros(n)
    for i in range(n):
        td = trend_direction[i]
        vd = vol_direction[i]
        if td != 0 and vd == td:
            vol_alignment[i] = vol_ratio_score[i] * td
        elif td != 0 and vd == -td:
            vol_alignment[i] = -vol_ratio_score[i] * 0.5 * td
    volume_score = vol_alignment * W_VOLUME

    # ---- 6) 动能分 ----
    rsi_signal = np.zeros(n)
    for i in range(n):
        r = rsi_arr[i]
        if np.isnan(r):
            rsi_signal[i] = 0.0
        elif r > RSI_BULL:
            rsi_signal[i] = 1.0
        elif r < RSI_BEAR:
            rsi_signal[i] = -1.0
        elif r > 50:
            rsi_signal[i] = 0.3
        elif r < 50:
            rsi_signal[i] = -0.3
        else:
            rsi_signal[i] = 0.0
    macd_score = np.array([normalize_score(x, 0.01, 0.15) for x in macd_hist_norm])
    momentum_raw = rsi_signal * 0.6 + macd_score * 0.4
    momentum_score = momentum_raw * W_MOMENTUM

    # ---- 7) ATR 波动率过滤分 ----
    atr_env_score = np.zeros(n)
    for i in range(n):
        ar = atr_ratio_arr[i]
        if np.isnan(ar):
            atr_env_score[i] = 0.0
        elif ar >= ATR_RATIO_FULL:
            atr_env_score[i] = 1.0
        elif ar <= ATR_RATIO_DEADZONE:
            atr_env_score[i] = -0.5
        else:
            atr_env_score[i] = (ar - ATR_RATIO_DEADZONE) / (ATR_RATIO_FULL - ATR_RATIO_DEADZONE)
    atr_score_arr = np.zeros(n)
    for i in range(n):
        td = trend_direction[i]
        if td != 0:
            atr_score_arr[i] = atr_env_score[i] * td
        else:
            atr_score_arr[i] = atr_env_score[i] * 0.3
    atr_score = atr_score_arr * W_ATR

    # ---- TSS 总分 (clip -100..100) ----
    tss_raw = alignment_score + slope_score + distance_score + persistence_score + volume_score + momentum_score + atr_score
    tss = np.clip(tss_raw, -100.0, 100.0)

    return tss, bull_align, bear_align


def detect_signals(tss, bull_align, bear_align):
    """检测所有信号点: (index, direction) 列表。
    LONG: TSS 上穿 +65 且 EMA 多头排列近期形成 (lastNotBull <= 9)
    SHORT: TSS 下穿 -65 且 EMA 空头排列近期形成 (lastNotBear <= 9)"""
    n = len(tss)
    signals = []
    for i in range(1, n):
        if np.isnan(tss[i]) or np.isnan(tss[i - 1]):
            continue
        # LONG: crossover(tss, 65) and bull_recent_cross
        if tss[i - 1] < TREND_THRESHOLD and tss[i] >= TREND_THRESHOLD and bool(bull_align[i]):
            if _check_recent_cross(bull_align, i):
                signals.append((i, 'LONG'))
        # SHORT: crossunder(tss, -65) and bear_recent_cross
        if tss[i - 1] > -TREND_THRESHOLD and tss[i] <= -TREND_THRESHOLD and bool(bear_align[i]):
            if _check_recent_cross(bear_align, i):
                signals.append((i, 'SHORT'))
    return signals


def _check_recent_cross(aligned, i):
    """检查排列是否近期形成: 当前排列为 True 且过去 RECENT_CROSS_LOOKBACK 根内出现过 False"""
    start_j = max(0, i - RECENT_CROSS_LOOKBACK)
    for j in range(start_j, i):
        if not bool(aligned[j]):
            return True
    return False


# ==================== 回测引擎 ====================
def backtest_symbol(klines, tp_pct=TP_PCT, sl_pct=SL_PCT):
    """回测单个币种。
    规则:
      - 信号触发时开仓 (用收盘价)
      - 已开仓未平仓时不重复开同方向仓位 (本实现: 持仓期间不开任何新仓)
      - 止盈 tp_pct / 止损 sl_pct (用收盘价判断)
    返回交易记录列表"""
    result = compute_tss_array(klines)
    if result is None:
        return []
    tss, bull_align, bear_align = result
    signals = detect_signals(tss, bull_align, bear_align)
    if not signals:
        return []

    closes = np.array([float(k[4]) for k in klines])
    open_times = [int(k[0]) for k in klines]
    n = len(closes)

    # 信号按 index 索引 (便于按 K 线顺序遍历)
    sig_by_idx = {}
    for sig_idx, sig_dir in signals:
        sig_by_idx.setdefault(sig_idx, []).append(sig_dir)

    trades = []
    position = None  # {'direction', 'entry_price', 'entry_idx', 'entry_time'}

    for i in range(n):
        # 1) 检查平仓 (用收盘价)
        if position is not None:
            exit_price = None
            exit_reason = None
            if position['direction'] == 'LONG':
                if closes[i] >= position['entry_price'] * (1 + tp_pct):
                    exit_price = closes[i]
                    exit_reason = 'TP'
                elif closes[i] <= position['entry_price'] * (1 - sl_pct):
                    exit_price = closes[i]
                    exit_reason = 'SL'
            else:  # SHORT
                if closes[i] <= position['entry_price'] * (1 - tp_pct):
                    exit_price = closes[i]
                    exit_reason = 'TP'
                elif closes[i] >= position['entry_price'] * (1 + sl_pct):
                    exit_price = closes[i]
                    exit_reason = 'SL'

            if exit_price is not None:
                if position['direction'] == 'LONG':
                    pnl_pct = (exit_price - position['entry_price']) / position['entry_price'] * 100
                else:
                    pnl_pct = (position['entry_price'] - exit_price) / position['entry_price'] * 100
                trades.append({
                    'direction': position['direction'],
                    'entry_idx': position['entry_idx'],
                    'entry_time': position['entry_time'],
                    'entry_price': position['entry_price'],
                    'exit_idx': i,
                    'exit_time': open_times[i],
                    'exit_price': exit_price,
                    'exit_reason': exit_reason,
                    'pnl_pct': round(pnl_pct, 4),
                    'hold_bars': i - position['entry_idx'],
                    'tss_at_entry': round(float(tss[position['entry_idx']]), 2),
                })
                position = None

        # 2) 检查开仓 (只在无持仓时开仓, 避免重复开同方向仓位)
        if position is None and i in sig_by_idx:
            dirs = sig_by_idx[i]
            # 优先取第一个方向 (同一根 K 线理论上不会同时出现 LONG 和 SHORT)
            direction = dirs[0]
            position = {
                'direction': direction,
                'entry_price': closes[i],
                'entry_idx': i,
                'entry_time': open_times[i],
            }

    # 末尾未平仓的仓位, 用最后一根收盘价标记为 OPEN (未平仓)
    if position is not None:
        last_idx = n - 1
        exit_price = closes[last_idx]
        if position['direction'] == 'LONG':
            pnl_pct = (exit_price - position['entry_price']) / position['entry_price'] * 100
        else:
            pnl_pct = (position['entry_price'] - exit_price) / position['entry_price'] * 100
        trades.append({
            'direction': position['direction'],
            'entry_idx': position['entry_idx'],
            'entry_time': position['entry_time'],
            'entry_price': position['entry_price'],
            'exit_idx': last_idx,
            'exit_time': open_times[last_idx],
            'exit_price': exit_price,
            'exit_reason': 'OPEN',
            'pnl_pct': round(pnl_pct, 4),
            'hold_bars': last_idx - position['entry_idx'],
            'tss_at_entry': round(float(tss[position['entry_idx']]), 2),
        })

    return trades



# ==================== K线获取 (分页拉取最近1个月) ====================
import threading
_session_local = threading.local()


def _get_session():
    s = getattr(_session_local, "session", None)
    if s is None:
        s = requests.Session()
        _session_local.session = s
    return s


def fetch_klines_paged(symbol, interval, start_ms, end_ms):
    """分页拉取 [start_ms, end_ms] 区间的 K线, 每页最多 KLINE_LIMIT 根。
    返回 Binance 原始 kline list (按时间升序) 或 None。"""
    all_klines = []
    cur_start = start_ms
    sess = _get_session()
    while cur_start < end_ms:
        try:
            r = sess.get(f"{FAPI}/fapi/v1/klines",
                         params={"symbol": symbol, "interval": interval,
                                 "startTime": cur_start, "endTime": end_ms,
                                 "limit": KLINE_LIMIT},
                         timeout=10)
            k = r.json()
        except Exception:
            time.sleep(0.3)
            try:
                r = sess.get(f"{FAPI}/fapi/v1/klines",
                             params={"symbol": symbol, "interval": interval,
                                     "startTime": cur_start, "endTime": end_ms,
                                     "limit": KLINE_LIMIT},
                             timeout=10)
                k = r.json()
            except Exception:
                return None
        if not isinstance(k, list) or len(k) == 0:
            break
        all_klines.extend(k)
        # 下一页从最后一根 K线的 closeTime + 1ms 开始
        last_close_time = int(k[-1][6])
        cur_start = last_close_time + 1
        if len(k) < KLINE_LIMIT:
            break
    return all_klines if all_klines else None


def fetch_klines_for_symbol(sym, start_ms, end_ms):
    """并发任务: 拉取一个币的 1m K线"""
    k = fetch_klines_paged(sym, KLINE_INTERVAL, start_ms, end_ms)
    return sym, k


# ==================== 币种筛选 (与 push.py 一致) ====================
def get_candidate_symbols():
    """获取符合 push.py 筛选条件的币种列表"""
    print("[1/4] 获取交易对和24h行情...")
    try:
        exch = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=10).json()
        valid = {s["symbol"] for s in exch["symbols"] if s.get("status") == "TRADING"}
    except Exception as e:
        print(f"  exchangeInfo 失败: {e}")
        return []

    try:
        tickers = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=10).json()
    except Exception as e:
        print(f"  24hr ticker 失败: {e}")
        return []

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
        if valid and sym not in valid:
            continue
        candidates.append((sym, qv))

    # 按成交额降序
    candidates.sort(key=lambda x: -x[1])
    print(f"  符合筛选条件: {len(candidates)} 个币种 (USDT永续 + 24h成交额>={MIN_QUOTE_VOLUME/1e6:.0f}M + 非杠杆 + TRADING)")
    return candidates


# ==================== 主流程 ====================
def main():
    print("=" * 78)
    print("EMA TSS v3 回测 | 最近1个月 1m K线 | TP=5% SL=5% (收盘价)")
    print("规则: 已开仓未平仓时不重复开同方向仓位")
    print("=" * 78)

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 1) 获取候选币种
    candidates = get_candidate_symbols()
    if not candidates:
        print("无候选币种, 退出")
        return

    # 2) 计算时间范围 (最近1个月)
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - ONE_MONTH_MS
    print(f"\n[2/4] 时间范围: {datetime.utcfromtimestamp(start_ms/1000).strftime('%Y-%m-%d %H:%M')} ~ "
          f"{datetime.utcfromtimestamp(end_ms/1000).strftime('%Y-%m-%d %H:%M')} UTC")

    # 3) 并发拉取 K线
    print(f"\n[3/4] 并发拉取 1m K线 (最多 {MAX_KLINE_WORKERS} 线程)...")
    klines_cache = {}
    t_fetch_start = time.time()
    syms = [sym for sym, _ in candidates]
    with ThreadPoolExecutor(max_workers=MAX_KLINE_WORKERS) as ex:
        futures = {ex.submit(fetch_klines_for_symbol, sym, start_ms, end_ms): sym for sym in syms}
        done = 0
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                s, k = fut.result()
                if k and len(k) >= EMA_LEN_4 + PERSISTENCE_LENGTH + 5:
                    klines_cache[s] = k
                else:
                    pass
            except Exception as e:
                pass
            done += 1
            if done % 20 == 0 or done == len(syms):
                print(f"  进度: {done}/{len(syms)} ({time.time()-t_fetch_start:.0f}s)")
    fetch_elapsed = time.time() - t_fetch_start
    print(f"  K线拉取完成: {len(klines_cache)}/{len(syms)} 个币种有足够数据, 耗时 {fetch_elapsed:.1f}s")

    # 4) 串行回测
    print(f"\n[4/4] 回测中...")
    all_results = {}  # symbol -> trades list
    t_bt_start = time.time()
    for sym, qv in candidates:
        if sym not in klines_cache:
            continue
        k = klines_cache[sym]
        trades = backtest_symbol(k)
        if trades:
            all_results[sym] = trades
    bt_elapsed = time.time() - t_bt_start
    print(f"  回测完成: {len(all_results)} 个币种有交易, 耗时 {bt_elapsed:.1f}s")

    # 5) 输出报告
    print(f"\n生成报告...")
    generate_report(all_results, candidates, klines_cache, start_ms, end_ms)


def fmt_time(ms):
    """毫秒时间戳 -> 'YYYY-MM-DD HH:MM'"""
    return datetime.utcfromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M')


def generate_report(all_results, candidates, klines_cache, start_ms, end_ms):
    """生成 Excel 报告和 CSV"""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("  openpyxl 未安装, 使用 CSV 输出")
        generate_csv_only(all_results, candidates, klines_cache, start_ms, end_ms)
        return

    wb = openpyxl.Workbook()

    # ---- 样式 ----
    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", fgColor="4472C4")
    title_font = Font(bold=True, size=14, color="1F4E78")
    thin = Side(border_style="thin", color="CCCCCC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    green_fill = PatternFill("solid", fgColor="E2EFDA")
    red_fill = PatternFill("solid", fgColor="FCE4E4")
    yellow_fill = PatternFill("solid", fgColor="FFF2CC")

    # ==================== Sheet 1: 概览 ====================
    ws1 = wb.active
    ws1.title = "概览"
    ws1['A1'] = "EMA TSS v3 回测报告"
    ws1['A1'].font = title_font
    ws1.merge_cells('A1:F1')

    ws1['A3'] = "回测参数"
    ws1['A3'].font = Font(bold=True)
    params = [
        ("时间范围 (UTC)", f"{fmt_time(start_ms)} ~ {fmt_time(end_ms)}"),
        ("K线周期", "1分钟"),
        ("止盈", f"{TP_PCT*100}% (收盘价)"),
        ("止损", f"{SL_PCT*100}% (收盘价)"),
        ("仓位规则", "已开仓未平仓时不重复开同方向仓位"),
        ("信号条件", "TSS上穿+65且EMA多头排列近期形成=LONG; TSS下穿-65且空头排列近期形成=SHORT"),
        ("筛选条件", f"USDT永续 + 24h成交额>={MIN_QUOTE_VOLUME/1e6:.0f}M + 非杠杆 + TRADING"),
        ("候选币种数", str(len(candidates))),
        ("有数据币种数", str(len(klines_cache))),
        ("有交易币种数", str(len(all_results))),
    ]
    for i, (k, v) in enumerate(params, start=4):
        ws1.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws1.cell(row=i, column=2, value=v)

    # 汇总统计
    all_trades = []
    for sym, trades in all_results.items():
        for t in trades:
            t['symbol'] = sym
            all_trades.append(t)

    total_trades = len(all_trades)
    long_trades = [t for t in all_trades if t['direction'] == 'LONG']
    short_trades = [t for t in all_trades if t['direction'] == 'SHORT']
    tp_trades = [t for t in all_trades if t['exit_reason'] == 'TP']
    sl_trades = [t for t in all_trades if t['exit_reason'] == 'SL']
    open_trades = [t for t in all_trades if t['exit_reason'] == 'OPEN']

    win_trades = [t for t in all_trades if t['pnl_pct'] > 0]
    loss_trades = [t for t in all_trades if t['pnl_pct'] < 0]
    win_rate = len(win_trades) / total_trades * 100 if total_trades > 0 else 0
    total_pnl = sum(t['pnl_pct'] for t in all_trades)
    avg_pnl = total_pnl / total_trades if total_trades > 0 else 0
    avg_hold = sum(t['hold_bars'] for t in all_trades) / total_trades if total_trades > 0 else 0

    row = len(params) + 5
    ws1.cell(row=row, column=1, value="汇总统计").font = Font(bold=True, size=12)
    row += 1
    stats = [
        ("总交易笔数", total_trades),
        ("多头笔数", len(long_trades)),
        ("空头笔数", len(short_trades)),
        ("止盈笔数 (TP)", len(tp_trades)),
        ("止损笔数 (SL)", len(sl_trades)),
        ("未平仓笔数 (OPEN)", len(open_trades)),
        ("胜率", f"{win_rate:.2f}%"),
        ("总收益 (%)", f"{total_pnl:.2f}%"),
        ("平均每笔收益 (%)", f"{avg_pnl:.2f}%"),
        ("平均持仓 (根K线)", f"{avg_hold:.1f} ({avg_hold}分钟)"),
        ("多头收益 (%)", f"{sum(t['pnl_pct'] for t in long_trades):.2f}%"),
        ("空头收益 (%)", f"{sum(t['pnl_pct'] for t in short_trades):.2f}%"),
        ("多头胜率", f"{len([t for t in long_trades if t['pnl_pct']>0])}/{len(long_trades)}" if long_trades else "0/0"),
        ("空头胜率", f"{len([t for t in short_trades if t['pnl_pct']>0])}/{len(short_trades)}" if short_trades else "0/0"),
    ]
    for k, v in stats:
        ws1.cell(row=row, column=1, value=k).font = Font(bold=True)
        ws1.cell(row=row, column=2, value=v)
        row += 1

    ws1.column_dimensions['A'].width = 24
    ws1.column_dimensions['B'].width = 60

    # ==================== Sheet 2: 交易明细 ====================
    ws2 = wb.create_sheet("交易明细")
    headers = ['币种', '方向', '入场时间(UTC)', '入场价', '出场时间(UTC)', '出场价',
               '出场原因', '收益(%)', '持仓(分钟)', '入场TSS']
    for c, h in enumerate(headers, start=1):
        cell = ws2.cell(row=1, column=c, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
        cell.border = border

    for i, t in enumerate(sorted(all_trades, key=lambda x: x['entry_time']), start=2):
        ws2.cell(row=i, column=1, value=t['symbol'])
        cell_dir = ws2.cell(row=i, column=2, value=t['direction'])
        cell_dir.fill = green_fill if t['direction'] == 'LONG' else red_fill
        ws2.cell(row=i, column=3, value=fmt_time(t['entry_time']))
        ws2.cell(row=i, column=4, value=t['entry_price'])
        ws2.cell(row=i, column=5, value=fmt_time(t['exit_time']))
        ws2.cell(row=i, column=6, value=t['exit_price'])
        cell_reason = ws2.cell(row=i, column=7, value=t['exit_reason'])
        if t['exit_reason'] == 'TP':
            cell_reason.fill = green_fill
        elif t['exit_reason'] == 'SL':
            cell_reason.fill = red_fill
        else:
            cell_reason.fill = yellow_fill
        cell_pnl = ws2.cell(row=i, column=8, value=t['pnl_pct'])
        cell_pnl.fill = green_fill if t['pnl_pct'] > 0 else red_fill
        ws2.cell(row=i, column=9, value=t['hold_bars'])
        ws2.cell(row=i, column=10, value=t['tss_at_entry'])
        for c in range(1, len(headers) + 1):
            ws2.cell(row=i, column=c).border = border

    widths = [12, 8, 18, 12, 18, 12, 10, 10, 12, 10]
    for c, w in enumerate(widths, start=1):
        ws2.column_dimensions[get_column_letter(c)].width = w
    ws2.freeze_panes = 'A2'

    # ==================== Sheet 3: 币种统计 ====================
    ws3 = wb.create_sheet("币种统计")
    headers3 = ['币种', '24h成交额(M)', '总笔数', '多头', '空头', 'TP', 'SL', 'OPEN',
                '胜率(%)', '总收益(%)', '平均收益(%)', '平均持仓(分)']
    for c, h in enumerate(headers3, start=1):
        cell = ws3.cell(row=1, column=c, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')

    qv_map = {sym: qv for sym, qv in candidates}
    sym_stats = []
    for sym, trades in all_results.items():
        n = len(trades)
        wins = len([t for t in trades if t['pnl_pct'] > 0])
        pnl = sum(t['pnl_pct'] for t in trades)
        avg_p = pnl / n if n > 0 else 0
        avg_h = sum(t['hold_bars'] for t in trades) / n if n > 0 else 0
        sym_stats.append({
            'sym': sym,
            'qv': qv_map.get(sym, 0) / 1e6,
            'n': n,
            'long': len([t for t in trades if t['direction'] == 'LONG']),
            'short': len([t for t in trades if t['direction'] == 'SHORT']),
            'tp': len([t for t in trades if t['exit_reason'] == 'TP']),
            'sl': len([t for t in trades if t['exit_reason'] == 'SL']),
            'open': len([t for t in trades if t['exit_reason'] == 'OPEN']),
            'win_rate': wins / n * 100 if n > 0 else 0,
            'pnl': pnl,
            'avg_pnl': avg_p,
            'avg_hold': avg_h,
        })
    sym_stats.sort(key=lambda x: -x['pnl'])

    for i, s in enumerate(sym_stats, start=2):
        ws3.cell(row=i, column=1, value=s['sym'])
        ws3.cell(row=i, column=2, value=round(s['qv'], 1))
        ws3.cell(row=i, column=3, value=s['n'])
        ws3.cell(row=i, column=4, value=s['long'])
        ws3.cell(row=i, column=5, value=s['short'])
        ws3.cell(row=i, column=6, value=s['tp'])
        ws3.cell(row=i, column=7, value=s['sl'])
        ws3.cell(row=i, column=8, value=s['open'])
        ws3.cell(row=i, column=9, value=round(s['win_rate'], 1))
        cell_pnl = ws3.cell(row=i, column=10, value=round(s['pnl'], 2))
        cell_pnl.fill = green_fill if s['pnl'] > 0 else red_fill
        ws3.cell(row=i, column=11, value=round(s['avg_pnl'], 2))
        ws3.cell(row=i, column=12, value=round(s['avg_hold'], 1))
        for c in range(1, len(headers3) + 1):
            ws3.cell(row=i, column=c).border = border

    widths3 = [12, 14, 8, 8, 8, 8, 8, 8, 10, 12, 12, 12]
    for c, w in enumerate(widths3, start=1):
        ws3.column_dimensions[get_column_letter(c)].width = w
    ws3.freeze_panes = 'A2'

    # ==================== Sheet 4: 退出原因统计 ====================
    ws4 = wb.create_sheet("退出原因")
    headers4 = ['退出原因', '笔数', '占比(%)', '总收益(%)', '平均收益(%)', '胜率(%)']
    for c, h in enumerate(headers4, start=1):
        cell = ws4.cell(row=1, column=c, value=h)
        cell.font = header_font
        cell.fill = header_fill

    reasons = ['TP', 'SL', 'OPEN']
    reason_names = {'TP': '止盈', 'SL': '止损', 'OPEN': '未平仓'}
    for i, r in enumerate(reasons, start=2):
        r_trades = [t for t in all_trades if t['exit_reason'] == r]
        n = len(r_trades)
        pct = n / total_trades * 100 if total_trades > 0 else 0
        pnl = sum(t['pnl_pct'] for t in r_trades)
        avg = pnl / n if n > 0 else 0
        wr = len([t for t in r_trades if t['pnl_pct'] > 0]) / n * 100 if n > 0 else 0
        ws4.cell(row=i, column=1, value=reason_names[r])
        ws4.cell(row=i, column=2, value=n)
        ws4.cell(row=i, column=3, value=round(pct, 2))
        ws4.cell(row=i, column=4, value=round(pnl, 2))
        ws4.cell(row=i, column=5, value=round(avg, 2))
        ws4.cell(row=i, column=6, value=round(wr, 2))

    for c in range(1, 7):
        ws4.column_dimensions[get_column_letter(c)].width = 14

    # 保存
    out_path = os.path.join(OUTPUT_DIR, "backtest_tss_v3_report.xlsx")
    wb.save(out_path)
    print(f"\n  Excel 报告: {out_path}")

    # 同时输出 CSV (交易明细)
    csv_path = os.path.join(OUTPUT_DIR, "backtest_tss_v3_trades.csv")
    with open(csv_path, 'w', encoding='utf-8-sig') as f:
        f.write('symbol,direction,entry_time,entry_price,exit_time,exit_price,exit_reason,pnl_pct,hold_bars,tss_at_entry\n')
        for t in sorted(all_trades, key=lambda x: x['entry_time']):
            f.write(f"{t['symbol']},{t['direction']},{fmt_time(t['entry_time'])},{t['entry_price']},"
                    f"{fmt_time(t['exit_time'])},{t['exit_price']},{t['exit_reason']},"
                    f"{t['pnl_pct']},{t['hold_bars']},{t['tss_at_entry']}\n")
    print(f"  CSV 明细: {csv_path}")

    # 控制台汇总
    print(f"\n{'='*78}")
    print(f"回测汇总:")
    print(f"  总交易: {total_trades} 笔 (多 {len(long_trades)} / 空 {len(short_trades)})")
    print(f"  止盈: {len(tp_trades)} | 止损: {len(sl_trades)} | 未平仓: {len(open_trades)}")
    print(f"  胜率: {win_rate:.2f}% | 总收益: {total_pnl:.2f}% | 平均: {avg_pnl:.2f}%")
    print(f"  多头收益: {sum(t['pnl_pct'] for t in long_trades):.2f}% | 空头收益: {sum(t['pnl_pct'] for t in short_trades):.2f}%")
    print(f"  平均持仓: {avg_hold:.0f} 分钟")
    if sym_stats:
        best = sym_stats[0]
        worst = sym_stats[-1]
        print(f"  最佳币种: {best['sym']} ({best['pnl']:.2f}%, {best['n']}笔)")
        print(f"  最差币种: {worst['sym']} ({worst['pnl']:.2f}%, {worst['n']}笔)")
    print(f"{'='*78}")


def generate_csv_only(all_results, candidates, klines_cache, start_ms, end_ms):
    """无 openpyxl 时只输出 CSV"""
    csv_path = os.path.join(OUTPUT_DIR, "backtest_tss_v3_trades.csv")
    with open(csv_path, 'w', encoding='utf-8-sig') as f:
        f.write('symbol,direction,entry_time,entry_price,exit_time,exit_price,exit_reason,pnl_pct,hold_bars,tss_at_entry\n')
        for sym, trades in all_results.items():
            for t in sorted(trades, key=lambda x: x['entry_time']):
                f.write(f"{sym},{t['direction']},{fmt_time(t['entry_time'])},{t['entry_price']},"
                        f"{fmt_time(t['exit_time'])},{t['exit_price']},{t['exit_reason']},"
                        f"{t['pnl_pct']},{t['hold_bars']},{t['tss_at_entry']}\n")
    print(f"  CSV 明细: {csv_path}")


if __name__ == "__main__":
    main()
