# -*- coding: utf-8 -*-
"""
推送端 (EMA TSS v3 策略): 每分钟扫描币安 USDⓈ-M 合约行情,
对每个候选币种计算 EMA TSS v3 趋势强度分数 (排列/斜率/距离/持续性/量能/动能/ATR),
当 TSS 上穿 +65 且 EMA 多头排列近期形成时推送 LONG 信号,
当 TSS 下穿 -65 且 EMA 空头排列近期形成时推送 SHORT 信号。

策略源: c:\\Users\\baby\\Desktop\\LimeFinance\\TradingView\\指标\\ema tss v3.txt
框架参考: c:\\Users\\baby\\Desktop\\LimeFinance\\v7.1\\sever\\pusher.py

主要推送字段: symbol / direction / price / push_time
辅助字段: tss / 分项分数 / mom / vol_ratio (receiver 不强制依赖, 仅日志参考)

多 receiver 支持: 从 pusher_ip.txt 读取 IP 列表 (一行一个), 多线程同时推送给所有 IP。
不填 IP 时默认推送给 127.0.0.1:18888/signal。

并发优化: 用 ThreadPoolExecutor 并发拉取 K线 + 并发推送到多 IP (网络I/O密集, 线程足够, 不受 GIL 限制)。
"""
import logging
import os
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import requests

warnings.filterwarnings("ignore")  # 屏蔽 numpy 除零等告警, 日志干净

# PyInstaller 打包后 __file__ 指向临时解压目录, 用 sys.executable 取 exe 所在目录
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

FAPI = "https://fapi.binance.com"
RECEIVER_PORT = 18888
RECEIVER_URLS = [f"http://127.0.0.1:{RECEIVER_PORT}/signal"]  # 默认本机, 启动时从 pusher_ip.txt 覆盖
LOG_FILE = os.path.join(BASE_DIR, "push.log")
PUSHER_IP_FILE = os.path.join(BASE_DIR, "pusher_ip.txt")
BLACKLIST_FILE = os.path.join(BASE_DIR, "blacklist.txt")

SCAN_INTERVAL = 60              # 扫描间隔 (秒)
MIN_QUOTE_VOLUME = 30_000_000  # 24h 最低成交额 (USDT) - 涨跌幅榜候选币过滤
SIGNAL_COOLDOWN = 300          # 同币种同方向信号冷却 (秒), 避免重复推送
MAX_KLINE_WORKERS = 20         # 并发拉取 K线 的线程数
TOP_N = 20                     # 涨幅/跌幅前 N 名 (单方向候选币数)
MOVERS_REFRESH_INTERVAL = 600  # 涨跌幅榜刷新间隔 (秒, 10 分钟)

# ==================== EMA TSS v3 指标参数 (与 Pine 脚本默认值一致) ====================
# EMA 周期
EMA_LEN_1 = 34
EMA_LEN_2 = 60
EMA_LEN_3 = 80
EMA_LEN_4 = 200

ATR_LEN = 14

# 斜率回看根数
SLOPE_LOOKBACK_1 = 3
SLOPE_LOOKBACK_2 = 5
SLOPE_LOOKBACK_3 = 5
SLOPE_LOOKBACK_4 = 10

# 斜率评分参数 (ATR 倍数)
SLOPE_DEADZONE = 0.05
SLOPE_FULL = 0.50

# 距离评分参数 (ATR 倍数)
DISTANCE_DEADZONE = 0.05
DISTANCE_FULL = 0.30

# 持续性
PERSISTENCE_LENGTH = 10

# 量能
VOL_AVG_LEN = 20
VOL_RATIO_FULL = 1.5
VOL_RATIO_DEADZONE = 1.0

# 动能 (RSI + MACD)
RSI_LEN = 14
RSI_BULL = 55
RSI_BEAR = 45
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

# ATR 波动率过滤 (ATR/价格 %)
ATR_RATIO_FULL = 0.30
ATR_RATIO_DEADZONE = 0.10

# 评分权重
W_ALIGNMENT = 20.0
W_SLOPE = 20.0
W_DISTANCE = 20.0
W_PERSISTENCE = 15.0
W_VOLUME = 15.0
W_MOMENTUM = 5.0
W_ATR = 5.0

# 趋势阈值
STRONG_THRESHOLD = 80.0
TREND_THRESHOLD = 65.0   # 信号触发阈值
WEAK_THRESHOLD = 40.0

# 排列近期形成窗口 (Pine: bullRecentCross 要求 lastNotBull <= 9)
RECENT_CROSS_LOOKBACK = 9

# K线条数: EMA200 需 ~200 根 + 持续性10 + 余量, 取 300
KLINE_LIMIT = 300
KLINE_INTERVAL = "1m"

# 有效交易对集合 (从 exchangeInfo 加载)
VALID_SYMBOLS = set()

# 黑名单币种集合 (从 blacklist.txt 加载, 一行一个, 支持 # 注释)
BLACKLIST = set()

# symbol+direction -> 上次推送时间戳
last_pushed = {}

# 涨跌幅榜缓存 (10 分钟刷新一次, 期间扫描间隔仍 1 分钟, 用此缓存作为候选币):
#   _movers_allowed: {symbol: "LONG" 或 "SHORT"}  涨幅榜只允许做多, 跌幅榜只允许做空
#   _movers_tickers: {symbol: ticker_dict}        缓存 24hr ticker, 取 lastPrice 用于推送
#   _movers_last_refresh: 上次刷新时间戳
_movers_allowed = {}
_movers_tickers = {}
_movers_last_refresh = 0.0


# ---- 日志: 同时输出到终端和 push.log ----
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


# ==================== 加载函数 (复用 pusher.py 框架) ====================

def load_symbols():
    global VALID_SYMBOLS
    try:
        data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=10).json()
        VALID_SYMBOLS = {s["symbol"] for s in data["symbols"] if s.get("status") == "TRADING"}
        log(f"交易对加载完成: {len(VALID_SYMBOLS)} 个")
    except Exception as e:
        log(f"交易对加载失败: {e}")


def load_ips():
    """从 pusher_ip.txt 读取 receiver IP 列表 (一行一个), 构建完整 URL。
    文件不存在或为空时默认推送给 127.0.0.1。"""
    global RECEIVER_URLS
    if not os.path.exists(PUSHER_IP_FILE):
        log(f"pusher_ip.txt 不存在, 默认推送给 127.0.0.1:{RECEIVER_PORT}")
        RECEIVER_URLS = [f"http://127.0.0.1:{RECEIVER_PORT}/signal"]
        return
    try:
        with open(PUSHER_IP_FILE, "r", encoding="utf-8-sig") as f:
            ips = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
    except Exception as e:
        log(f"读取 pusher_ip.txt 失败: {e}, 默认推送给 127.0.0.1:{RECEIVER_PORT}")
        RECEIVER_URLS = [f"http://127.0.0.1:{RECEIVER_PORT}/signal"]
        return
    if not ips:
        log(f"pusher_ip.txt 为空, 默认推送给 127.0.0.1:{RECEIVER_PORT}")
        RECEIVER_URLS = [f"http://127.0.0.1:{RECEIVER_PORT}/signal"]
        return
    RECEIVER_URLS = [f"http://{ip}:{RECEIVER_PORT}/signal" for ip in ips]
    log(f"Receiver IP 加载完成: {len(RECEIVER_URLS)} 个 -> {', '.join(ips)}")


def load_blacklist():
    """从 blacklist.txt 读取黑名单币种 (一行一个, 支持 # 注释)。
    文件不存在或为空时清空黑名单。"""
    global BLACKLIST
    if not os.path.exists(BLACKLIST_FILE):
        BLACKLIST = set()
        log(f"blacklist.txt 不存在, 无黑名单")
        return
    try:
        with open(BLACKLIST_FILE, "r", encoding="utf-8-sig") as f:
            syms = set()
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                sym = line.split("#", 1)[0].strip().upper()
                if sym:
                    syms.add(sym)
    except Exception as e:
        log(f"读取 blacklist.txt 失败: {e}, 黑名单清空")
        BLACKLIST = set()
        return
    BLACKLIST = syms
    log(f"黑名单加载完成: {len(BLACKLIST)} 个 -> {', '.join(sorted(BLACKLIST)) if BLACKLIST else '(空)'}")


# ==================== 涨跌幅榜刷新 (10 分钟一次) ====================

def refresh_top_movers(force=False):
    """从 24hr ticker 拉取涨幅前 N + 跌幅前 N, 每个币种标记允许的交易方向。

    memory 经验: 做空涨幅榜必亏 (-301%), 做空跌幅榜盈利 (+9%~+108%);
    对称地, 做多跌幅榜同样易亏。故:
    - 涨幅榜前 N: 只允许 LONG 信号
    - 跌幅榜前 N: 只允许 SHORT 信号

    缓存在 _movers_allowed / _movers_tickers, MOVERS_REFRESH_INTERVAL 秒内复用。
    force=True 时强制刷新 (用于启动初始化)。
    """
    global _movers_allowed, _movers_tickers, _movers_last_refresh
    now = time.time()
    if not force and (now - _movers_last_refresh) < MOVERS_REFRESH_INTERVAL:
        return  # 缓存未过期

    try:
        tickers = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=10).json()
    except Exception as e:
        log(f"获取 24hr 行情刷新涨跌幅榜失败: {e}")
        return

    if not isinstance(tickers, list):
        log(f"24hr 行情响应异常, 跳过刷新: {type(tickers)}")
        return

    # 第1步: 过滤出候选币 (USDT 永续 + 非杠杆代币 + TRADING + 非黑名单 + 成交额达标)
    filtered = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        if any(x in sym for x in ("BULL", "BEAR", "DOWN", "UP")):
            continue
        if VALID_SYMBOLS and sym not in VALID_SYMBOLS:
            continue
        if sym in BLACKLIST:
            continue
        try:
            pct = float(t.get("priceChangePercent", 0))
            qv = float(t.get("quoteVolume", 0))
        except (TypeError, ValueError):
            continue
        if qv < MIN_QUOTE_VOLUME:
            continue
        filtered.append((sym, pct, t))

    if not filtered:
        log(f"涨跌幅榜刷新: 无候选币 (24hr 行情={len(tickers)})")
        _movers_allowed = {}
        _movers_tickers = {}
        _movers_last_refresh = now
        return

    # 第2步: 按 24h 涨跌幅排序, 取涨幅前 N (做多候选) + 跌幅前 N (做空候选)
    filtered.sort(key=lambda x: x[1], reverse=True)  # 涨幅从高到低
    gainers = filtered[:TOP_N]                       # 涨幅前 N
    losers = filtered[-TOP_N:]                       # 跌幅前 N (取末尾 N 个)

    new_allowed = {}
    new_tickers = {}
    for sym, pct, t in gainers:
        new_allowed[sym] = "LONG"
        new_tickers[sym] = t
    for sym, pct, t in losers:
        # 涨幅榜与跌幅榜可能有重叠 (候选币数 < 2*TOP_N 时), 跌幅榜优先 (做空跌幅榜更稳健)
        new_allowed[sym] = "SHORT"
        new_tickers[sym] = t

    _movers_allowed = new_allowed
    _movers_tickers = new_tickers
    _movers_last_refresh = now

    gainers_disp = ", ".join(f"{s}({p:+.2f}%)" for s, p, _ in gainers[:5])
    losers_disp = ", ".join(f"{s}({p:+.2f}%)" for s, p, _ in losers[-5:])
    log(f"涨跌幅榜刷新: 涨幅前{TOP_N}(仅LONG) + 跌幅前{TOP_N}(仅SHORT) = {len(new_allowed)} 个候选币 "
        f"| 涨幅Top5: {gainers_disp} | 跌幅Top5: {losers_disp}")


# ==================== 指标计算 (Pine -> numpy 向量化) ====================

def ema(values, length):
    """EMA: 与 Pine ta.ema 一致, alpha = 2/(length+1)。
    返回与输入等长的 numpy 数组, 前 length-1 个为 warm-up (从第一个非 nan 处累积)。"""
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
    """SMA: 简单移动平均, 与 Pine ta.sma 一致 (前 length-1 个为 nan)。"""
    v = np.asarray(values, dtype=float)
    out = np.full_like(v, np.nan)
    if len(v) < length:
        return out
    cumsum = np.cumsum(v)
    out[length - 1:] = (cumsum[length - 1:] - np.concatenate(([0], cumsum[:-length]))) / length
    return out


def rsi(values, length):
    """RSI (Wilder smoothing), 与 Pine ta.rsi 一致。"""
    v = np.asarray(values, dtype=float)
    n = len(v)
    out = np.full(n, np.nan)
    if n <= length:
        return out
    diff = np.diff(v)
    gain = np.where(diff > 0, diff, 0.0)
    loss = np.where(diff < 0, -diff, 0.0)
    # Wilder smoothing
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
    """True Range: max(h-l, |h-prev_c|, |l-prev_c|)。第一根用 h-l。"""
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
    """ATR (RMA smoothing), 与 Pine ta.atr 一致: alpha = 1/length。"""
    tr = true_range(highs, lows, closes)
    out = np.full_like(tr, np.nan)
    if len(tr) <= length:
        return out
    # Wilder RMA: prev = (prev*(length-1) + val) / length  -> alpha=1/length
    prev = np.mean(tr[:length])
    out[length - 1] = prev
    for i in range(length, len(tr)):
        prev = (prev * (length - 1) + tr[i]) / length
        out[i] = prev
    return out


def macd(values, fast, slow, signal_len):
    """MACD: macdLine = ema(fast) - ema(slow); signalLine = ema(macdLine, signal); hist = macdLine - signal。
    与 Pine ta.macd 一致。"""
    v = np.asarray(values, dtype=float)
    ema_fast = ema(v, fast)
    ema_slow = ema(v, slow)
    macd_line = ema_fast - ema_slow
    # signal line: EMA of macd_line (从 macd_line 第一个非 nan 开始)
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


# ==================== 评分工具 (与 Pine normalizeScore / normalizePositive 一致) ====================

def normalize_score(value, deadzone, full_value):
    """有方向归一化: -1..1 (穿过死区与满分阈值)。"""
    abs_v = abs(value)
    if abs_v <= deadzone:
        return 0.0
    if abs_v >= full_value:
        return 1.0 if value > 0 else -1.0
    mag = (abs_v - deadzone) / (full_value - deadzone)
    return mag if value > 0 else -mag


def normalize_positive(value, deadzone, full_value):
    """正方向归一化: 0..1。"""
    if value <= deadzone:
        return 0.0
    if value >= full_value:
        return 1.0
    return (value - deadzone) / (full_value - deadzone)


# ==================== EMA TSS v3 信号计算 (核心) ====================

def compute_tss_signal(klines):
    """根据 1m K线计算 EMA TSS v3 信号。

    参数:
        klines: list of Binance 原始 K线 (每个 [openTime, o, h, l, c, vol, closeTime, ...])

    返回:
        None / dict:
            {
                "direction": "LONG"/"SHORT"/None,
                "tss": float,                    # 最新 TSS 总分
                "alignment": float, "slope": float, "distance": float,
                "persistence": float, "volume": float, "momentum": float, "atr": float,
                "mom": float,                    # 最近一根的 3 根动量 (%)
                "vol_ratio": float,              # 最近一根的量比
            }
        信号方向为 None 表示最新一根未触发 crossover/crossunder + 近期排列条件。
    """
    if not klines or len(klines) < EMA_LEN_4 + PERSISTENCE_LENGTH + 5:
        return None

    closes = np.array([float(k[4]) for k in klines], dtype=float)
    highs = np.array([float(k[2]) for k in klines], dtype=float)
    lows = np.array([float(k[3]) for k in klines], dtype=float)
    volumes = np.array([float(k[5]) for k in klines], dtype=float)
    opens = np.array([float(k[1]) for k in klines], dtype=float)
    n = len(closes)

    # ---- 基础指标 ----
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

    # 安全取值: 用 i_last = n-1, 要求所有指标都非 nan
    i_last = n - 1
    if any(np.isnan(x[i_last]) for x in [ema1, ema2, ema3, ema4, atr_arr, vol_sma, rsi_arr, macd_hist]):
        return None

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

    # ---- 信号检测: 最新一根 (i_last) ----
    # bullSignal = crossover(tss, TREND_THRESHOLD) and bullRecentCross
    # bearSignal = crossunder(tss, -TREND_THRESHOLD) and bearRecentCross
    if i_last < 1:
        direction = None
    else:
        prev_tss = tss[i_last - 1]
        cur_tss = tss[i_last]
        bull_now = bool(bull_align[i_last])
        bear_now = bool(bear_align[i_last])

        # bullRecentCross: 当前为多头排列 AND 过去 RECENT_CROSS_LOOKBACK 根内出现过非多头排列
        bull_recent = False
        if bull_now:
            start_j = max(0, i_last - RECENT_CROSS_LOOKBACK)
            for j in range(start_j, i_last):
                if not bool(bull_align[j]):
                    bull_recent = True
                    break
        # bearRecentCross: 当前为空头排列 AND 过去 RECENT_CROSS_LOOKBACK 根内出现过非空头排列
        bear_recent = False
        if bear_now:
            start_j = max(0, i_last - RECENT_CROSS_LOOKBACK)
            for j in range(start_j, i_last):
                if not bool(bear_align[j]):
                    bear_recent = True
                    break

        bull_cross = (prev_tss < TREND_THRESHOLD) and (cur_tss >= TREND_THRESHOLD)
        bear_cross = (prev_tss > -TREND_THRESHOLD) and (cur_tss <= -TREND_THRESHOLD)

        if bull_cross and bull_recent:
            direction = "LONG"
        elif bear_cross and bear_recent:
            direction = "SHORT"
        else:
            direction = None

    # 辅助字段: 最近一根 3 根动量 (%) 与量比
    if i_last >= 3 and closes[i_last - 3] != 0:
        mom = (closes[i_last] - closes[i_last - 3]) / closes[i_last - 3] * 100
    else:
        mom = 0.0
    vol_ratio_now = float(vol_ratio_arr[i_last]) if not np.isnan(vol_ratio_arr[i_last]) else 1.0

    return {
        "direction": direction,
        "tss": round(float(tss[i_last]), 2),
        "alignment": round(float(alignment_score[i_last]), 2),
        "slope": round(float(slope_score[i_last]), 2),
        "distance": round(float(distance_score[i_last]), 2),
        "persistence": round(float(persistence_score[i_last]), 2),
        "volume": round(float(volume_score[i_last]), 2),
        "momentum": round(float(momentum_score[i_last]), 2),
        "atr": round(float(atr_score[i_last]), 2),
        "mom": round(float(mom), 4),
        "vol_ratio": round(vol_ratio_now, 2),
    }


# ==================== K线获取 ====================

# requests.Session: 复用 HTTP 连接 (Keep-Alive), 节省 116+ 个币的 TCP 握手开销
# 线程局部 Session (每个工作线程独立, 避免跨线程使用 Session)
_session_local = threading.local()


def _get_session():
    """获取当前线程的 requests.Session (避免跨线程共享, 复用 Keep-Alive 连接)。"""
    s = getattr(_session_local, "session", None)
    if s is None:
        s = requests.Session()
        _session_local.session = s
    return s


def fetch_klines(symbol, interval, limit):
    """获取最近 limit 根已收盘的 1m K线 (多取1根应对最后一根未收盘)。
    返回 Binance 原始 kline list 或 None。"""
    try:
        s = _get_session()
        r = s.get(f"{FAPI}/fapi/v1/klines",
                  params={"symbol": symbol, "interval": interval, "limit": limit + 1},
                  timeout=5)
        k = r.json()
    except Exception:
        return None
    if not isinstance(k, list) or len(k) < limit:
        return None
    now_ms = int(time.time() * 1000)
    # 索引 6 = closeTime, 若最后一根未收盘则丢弃
    if int(k[-1][6]) > now_ms:
        k = k[:-1]
    if len(k) < limit:
        return None
    return k[-limit:]


def fetch_klines_for_symbol(sym):
    """并发任务: 拉取一个币的 1m K线, 返回 (sym, klines)"""
    k = fetch_klines(sym, KLINE_INTERVAL, KLINE_LIMIT)
    return sym, k


# ==================== 推送 ====================

def push_signal(symbol, direction, price, sig_extra):
    """多线程并发推送信号到所有 receiver IP。
    主字段: symbol / direction / price / push_time (receiver 必需);
    辅助字段: tss / 各分项 / mom / vol_ratio (仅日志与 receiver 上下文参考)。"""
    push_time = time.time()
    payload = {
        "symbol": symbol,
        "direction": direction,
        "price": price,
        "push_time": push_time,
        "tss": sig_extra["tss"],
        "alignment": sig_extra["alignment"],
        "slope": sig_extra["slope"],
        "distance": sig_extra["distance"],
        "persistence": sig_extra["persistence"],
        "volume": sig_extra["volume"],
        "momentum": sig_extra["momentum"],
        "atr": sig_extra["atr"],
        "mom": sig_extra["mom"],
        "vol_ratio": sig_extra["vol_ratio"],
    }

    def _push_to(url):
        try:
            r = requests.post(url, json=payload, timeout=5)
            return url, True, f"{r.status_code} {r.text[:200]}"
        except Exception as e:
            return url, False, str(e)

    with ThreadPoolExecutor(max_workers=max(1, len(RECEIVER_URLS))) as ex:
        futures = [ex.submit(_push_to, url) for url in RECEIVER_URLS]
        results = []
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                results.append(("?", False, str(e)))

    ok = sum(1 for _, s, _ in results if s)
    detail = "; ".join(f"{'OK' if s else 'FAIL'} {u} -> {msg[:80]}" for u, s, msg in results)
    log(f">>> 推送 {direction} {symbol} @ {price} TSS:{sig_extra['tss']} "
        f"排列:{sig_extra['alignment']} 斜率:{sig_extra['slope']} 距离:{sig_extra['distance']} "
        f"持续:{sig_extra['persistence']} 量能:{sig_extra['volume']} 动能:{sig_extra['momentum']} "
        f"ATR:{sig_extra['atr']} mom:{sig_extra['mom']}% vol:{sig_extra['vol_ratio']}x | "
        f"{ok}/{len(results)} 成功 | {detail}")


# ==================== 扫描 ====================

def scan_once():
    now = time.time()

    # 第1步: 刷新涨跌幅榜 (10 分钟一次, 期间复用缓存)
    refresh_top_movers()

    if not _movers_allowed:
        log("#扫描完成: 涨跌幅榜为空, 跳过本轮")
        return

    candidates = list(_movers_allowed.keys())

    # 第2步: 并发拉取 K线
    klines_cache = {}
    t_fetch_start = time.time()
    with ThreadPoolExecutor(max_workers=MAX_KLINE_WORKERS) as ex:
        futures = {ex.submit(fetch_klines_for_symbol, sym): sym for sym in candidates}
        for fut in as_completed(futures):
            try:
                sym, k = fut.result()
                klines_cache[sym] = k
            except Exception as e:
                log(f"K线拉取异常 {futures[fut]}: {e}")
    fetch_elapsed = time.time() - t_fetch_start

    # 第3步: 串行计算信号并推送 (CPU 计算快, 串行足够)
    stats = {"total": len(candidates), "kline_fail": 0, "no_signal": 0,
             "direction_filtered": 0, "cooldown": 0, "pushed": 0}
    for sym in candidates:
        k = klines_cache.get(sym)
        if not k:
            stats["kline_fail"] += 1
            continue

        result = compute_tss_signal(k)
        if not result:
            stats["kline_fail"] += 1
            continue

        direction = result["direction"]
        if not direction:
            stats["no_signal"] += 1
            continue

        # 方向过滤: 涨幅榜只允许 LONG, 跌幅榜只允许 SHORT
        # (memory 经验: 做空涨幅榜必亏, 做空跌幅榜盈利; 对称地, 做多跌幅榜易亏)
        allowed_dir = _movers_allowed.get(sym)
        if allowed_dir and direction != allowed_dir:
            stats["direction_filtered"] += 1
            continue

        # 冷却: 同币种同方向 SIGNAL_COOLDOWN 秒内不重复推送
        key = f"{sym}_{direction}"
        if now - last_pushed.get(key, 0) < SIGNAL_COOLDOWN:
            stats["cooldown"] += 1
            continue
        last_pushed[key] = now

        t = _movers_tickers.get(sym, {})
        try:
            price = float(t["lastPrice"])
        except (KeyError, TypeError, ValueError):
            price = float(k[-1][4])

        push_signal(sym, direction, price, result)
        stats["pushed"] += 1

    log(f"#扫描完成: 候选={stats['total']} K线拉取={fetch_elapsed:.1f}s "
        f"K线失败={stats['kline_fail']} 无信号={stats['no_signal']} "
        f"方向过滤={stats['direction_filtered']} 冷却中={stats['cooldown']} 推送={stats['pushed']}")


# ==================== MAIN ====================

def main():
    log("=" * 78)
    log(f"EMA TSS v3 推送端启动 | 扫描间隔: {SCAN_INTERVAL}s | K线: {KLINE_INTERVAL}×{KLINE_LIMIT} | "
        f"K线并发: {MAX_KLINE_WORKERS}线程")
    log(f"候选币: 涨幅前{TOP_N}(仅LONG) + 跌幅前{TOP_N}(仅SHORT) | 刷新间隔: {MOVERS_REFRESH_INTERVAL}s")
    log(f"信号阈值: TSS±{TREND_THRESHOLD} (强趋势±{STRONG_THRESHOLD}) | 排列近期窗口: {RECENT_CROSS_LOOKBACK}根 | "
        f"信号冷却: {SIGNAL_COOLDOWN}s")
    log(f"成交额门槛: {MIN_QUOTE_VOLUME/1e6:.0f}M USDT | EMA: {EMA_LEN_1}/{EMA_LEN_2}/{EMA_LEN_3}/{EMA_LEN_4} | "
        f"ATR: {ATR_LEN}")
    log("=" * 78)
    load_ips()
    load_blacklist()
    load_symbols()
    refresh_top_movers(force=True)  # 启动时立即拉取涨跌幅榜

    round_num = 0
    while True:
        round_num += 1
        # 每小时重新加载交易对 + IP + 黑名单 (方便热更新)
        if round_num % 60 == 1 and round_num > 1:
            load_symbols()
            load_ips()
            load_blacklist()
        t_start = time.time()
        try:
            scan_once()
        except Exception as e:
            log(f"扫描异常: {e}")
        # 等待下一轮, 对齐扫描间隔 (扣除本轮耗时)
        elapsed = time.time() - t_start
        sleep = max(1, SCAN_INTERVAL - elapsed)
        time.sleep(sleep)


if __name__ == "__main__":
    main()
