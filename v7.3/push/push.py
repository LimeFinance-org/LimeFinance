# -*- coding: utf-8 -*-
"""
推送端 (动量延续策略, 与 f3_live_monitor.py 一致): 每轮扫描币安 USDⓈ-M 合约行情,
对每个候选币种用 1m K线计算动量延续信号。

信号 (动量延续, 31天166币回测验证, 前后段均盈利, 无未来函数):
  做多: ROC30 > +3%  且 量比(SMA20) ≥ 1.5   (放量急涨后继续上涨)
  做空: ROC30 < -3%  且 量比(SMA20) ≥ 1.5   (放量急跌后继续下跌)

出场 (由接收端 user.py 轮询K线判定, 与 f3_live_monitor check_exit_at 严格一致):
  最少持有20根 (期间只防硬SL 8%) -> 之后启动移动止损 (极值回撤0.3%离场) -> 720根强平
  接收端不挂币安条件单, 每30秒拉取1m K线逐根判定, 完全复刻策略时间逻辑

候选池: 从 24hr ticker 全量筛选 (USDT本位 + 排除10大市值币 + 24h成交额≥2000万),
        每60轮(约30分钟)刷新一次, 新上架的币自动纳入。

策略源: c:\\Users\\baby\\Desktop\\LimeFinance\\v7.3\\f3_live_monitor.py
框架参考: c:\\Users\\baby\\Desktop\\LimeFinance\\v7.3\\push\\push.py (原 F3 反手版)

主要推送字段: symbol / direction / price / push_time
辅助字段: roc30 / vol_ratio / bar_ts (receiver 不强制依赖, 仅日志参考)

多 receiver 支持: 从 pusher_ip.txt 读取 IP 列表 (一行一个), 多线程同时推送给所有 IP。
不填 IP 时默认推送给 127.0.0.1:18888/signal。

并发优化: 用 ThreadPoolExecutor 并发拉取 K线 + 并发推送到多 IP。
"""
import logging
import os
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

warnings.filterwarnings("ignore")  # 屏蔽告警, 日志干净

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

SCAN_INTERVAL = 30              # 扫描间隔 (秒, 与 f3_live_monitor 默认一致)
MIN_QUOTE_VOLUME = 20_000_000   # 24h 最低成交额 (USDT) - 候选币过滤 (硬编码 2000万)
SIGNAL_COOLDOWN = 180          # 同币种同方向信号冷却 (秒, 3根1m=180s, 与 F3 COOLDOWN=3 一致)
MAX_KLINE_WORKERS = 20         # 并发拉取 K线 的线程数

# ==================== 动量策略参数 (与 f3_live_monitor.py 一致) ====================
# 排除10大市值币 (订单流信号接近随机)
BIG_COINS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
             "ADAUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "DOTUSDT"}

ROC_N = 30           # 动量周期
ROC_THRESH = 3.0     # ROC30 阈值: > +3% 做多, < -3% 做空
VOL_MA = 20
VOL_MIN = 1.5        # 量比阈值

# K线条数: ROC30 预热 30 根 + 量比SMA20 预热 20 根 + 缓冲, 取 120
KLINE_LIMIT = 120
KLINE_INTERVAL = "1m"

# symbol+direction -> {"time": 上次推送时间戳}
last_pushed = {}

# 候选币 ticker 缓存 (每轮扫描时从 24hr 实时拉取, 过滤后作为候选池)
_candidate_tickers = {}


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


# ==================== 加载函数 ====================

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


# ==================== 候选池刷新 (每60轮刷新一次) ====================

def refresh_candidates():
    """从 24hr ticker 拉取所有满足条件的候选币。
    过滤条件: USDT本位 + 排除10大市值币 + 24h成交额≥2000万。"""
    global _candidate_tickers
    try:
        tickers = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=10).json()
    except Exception as e:
        log(f"获取 24hr 行情失败: {e}")
        _candidate_tickers = {}
        return

    if not isinstance(tickers, list):
        log(f"24hr 行情响应异常, 候选池为空: {type(tickers)}")
        _candidate_tickers = {}
        return

    filtered = {}
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT") or sym in BIG_COINS:
            continue
        try:
            qv = float(t.get("quoteVolume", 0))
        except (TypeError, ValueError):
            continue
        if qv < MIN_QUOTE_VOLUME:
            continue
        filtered[sym] = t

    _candidate_tickers = filtered
    log(f"候选池刷新: {len(_candidate_tickers)} 个候选币 (24h成交额≥{MIN_QUOTE_VOLUME/1e6:.0f}M, 已排除10大市值币)")


# ==================== 指标计算 (与 f3_live_monitor.py 严格一致, 纯 Python) ====================

def sma(x, n):
    """简单移动平均 (与 f3 的 sma 一致, 前 n-1 个为 0.0 而非 nan, 便于逐根判定)"""
    out = [0.0] * len(x)
    s = 0.0
    for i in range(len(x)):
        s += x[i]
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def roc(closes, n):
    """ROC(n): (close[i] - close[i-n]) / close[i-n] * 100, 前 n 个为 0.0"""
    out = [0.0] * len(closes)
    for i in range(n, len(closes)):
        base = closes[i - n]
        if base > 0:
            out[i] = (closes[i] - base) / base * 100
    return out


# ==================== 动量信号判定 (入场, 与 f3_live_monitor 一致) ====================

def evaluate_at(closed, i):
    """判定第 i 根已收盘1m K线是否命中动量信号 (只用到第 i 根及之前的数据, 无未来函数)。
    做多: ROC30 > +3% 且 量比>=1.5; 做空: ROC30 < -3% 且 量比>=1.5。
    命中返回 dict(方向/价格/K线时间), 否则 None。"""
    if i < ROC_N:
        return None
    closes = [b[4] for b in closed[:i + 1]]
    vols = [b[5] for b in closed[:i + 1]]
    vol_ma = sma(vols, VOL_MA)
    if vol_ma[i] <= 0 or closes[i - ROC_N] <= 0:
        return None
    roc30 = (closes[i] - closes[i - ROC_N]) / closes[i - ROC_N] * 100
    vol_ratio = vols[i] / vol_ma[i]
    if roc30 > ROC_THRESH and vol_ratio >= VOL_MIN:
        return {"dir": "LONG", "price": closes[i], "bar_ts": closed[i][0]}
    if roc30 < -ROC_THRESH and vol_ratio >= VOL_MIN:
        return {"dir": "SHORT", "price": closes[i], "bar_ts": closed[i][0]}
    return None


# ==================== K线获取 ====================

# requests.Session: 复用 HTTP 连接 (Keep-Alive), 节省 TCP 握手开销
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
    返回精简格式 [ts, o, h, l, c, vol, takerBuyBase] (与 f3 一致) 或 None。
    Binance klines 字段: [openTime, o, h, l, c, vol, closeTime, quoteVol, trades, takerBuyBase, ...]
    """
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
    # 最后一根若未收盘 (closeTime > now) 则丢弃
    if int(k[-1][6]) > now_ms:
        k = k[:-1]
    if len(k) < limit:
        return None
    k = k[-limit:]
    # 精简为 f3 格式: [ts, o, h, l, c, vol, takerBuyBase]
    return [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
             float(r[5]), float(r[9])] for r in k]


def fetch_klines_for_symbol(sym):
    """并发任务: 拉取一个币的 1m K线, 返回 (sym, klines)"""
    k = fetch_klines(sym, KLINE_INTERVAL, KLINE_LIMIT)
    return sym, k


# ==================== 动量信号计算 (核心: 对最新一根已收盘K线判定) ====================

def compute_momentum_signal(klines):
    """根据 1m K线计算动量信号 (判定最后一根已收盘K线)。

    返回:
        None / dict:
            {
                "direction": "LONG"/"SHORT",
                "price": float,                 # 信号K线收盘价
                "roc30": float, "vol_ratio": float,
                "bar_ts": int,                  # 信号K线时间戳
            }
        None 表示最新一根未命中动量入场条件。
    """
    if not klines or len(klines) < 50:
        return None

    now_ms = int(time.time() * 1000)
    # 已收盘K线 (openTime + 60000 <= now_ms)
    closed = [b for b in klines if b[0] + 60000 <= now_ms]
    if len(closed) < 2:
        return None

    i = len(closed) - 1   # 最新一根已收盘K线
    hit = evaluate_at(closed, i)
    if not hit:
        return None

    # 辅助字段 (供 receiver 日志展示)
    closes = [b[4] for b in closed[:i + 1]]
    vols = [b[5] for b in closed[:i + 1]]
    vol_ma = sma(vols, VOL_MA)
    roc30 = (closes[i] - closes[i - ROC_N]) / closes[i - ROC_N] * 100
    vol_ratio = vols[i] / vol_ma[i] if vol_ma[i] > 0 else 0.0

    return {
        "direction": hit["dir"],
        "price": hit["price"],
        "roc30": round(roc30, 2),
        "vol_ratio": round(vol_ratio, 4),
        "bar_ts": hit["bar_ts"],
    }


# ==================== 推送 ====================

def push_signal(symbol, direction, price, sig_extra):
    """多线程并发推送信号到所有 receiver IP。
    主字段: symbol / direction / price / push_time (receiver 必需);
    辅助字段: roc30 / vol_ratio / bar_ts (仅日志参考)。"""
    push_time = time.time()
    payload = {
        "symbol": symbol,
        "direction": direction,
        "price": price,
        "push_time": push_time,
        "roc30": sig_extra["roc30"],
        "vol_ratio": sig_extra["vol_ratio"],
        "bar_ts": sig_extra["bar_ts"],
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
    log(f">>> 推送 {direction} {symbol} @ {price} | ROC30:{sig_extra['roc30']}% "
        f"量比:{sig_extra['vol_ratio']} | {ok}/{len(results)} 成功 | {detail}")


# ==================== 扫描 ====================

def scan_once(round_num):
    now = time.time()

    # 第1步: 刷新候选池 (每60轮≈30分钟刷新一次, 或首次为空时刷新)
    if round_num % 60 == 1 or not _candidate_tickers:
        refresh_candidates()

    if not _candidate_tickers:
        log("#扫描完成: 候选池为空, 跳过本轮")
        return

    candidates = list(_candidate_tickers.keys())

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
             "cooldown": 0, "pushed": 0}
    for sym in candidates:
        k = klines_cache.get(sym)
        if not k:
            stats["kline_fail"] += 1
            continue

        result = compute_momentum_signal(k)
        if not result:
            stats["no_signal"] += 1
            continue

        direction = result["direction"]

        # 取最新价格 (优先用 ticker 实时价, 回退到 K线收盘价)
        t = _candidate_tickers.get(sym, {})
        try:
            price = float(t["lastPrice"])
        except (KeyError, TypeError, ValueError):
            price = float(k[-1][4])

        # 同币种同方向 SIGNAL_COOLDOWN 秒内不重复推送 (与 F3 COOLDOWN=3根1m=180s 一致)
        key = f"{sym}_{direction}"
        last = last_pushed.get(key)
        if last:
            elapsed = now - last["time"]
            if elapsed < SIGNAL_COOLDOWN:
                stats["cooldown"] += 1
                continue
        last_pushed[key] = {"time": now}

        push_signal(sym, direction, price, result)
        stats["pushed"] += 1

    log(f"#扫描完成: 候选={stats['total']} K线拉取={fetch_elapsed:.1f}s "
        f"K线失败={stats['kline_fail']} 无信号={stats['no_signal']} "
        f"冷却中={stats['cooldown']} 推送={stats['pushed']}")


# ==================== MAIN ====================

def main():
    log("=" * 78)
    log(f"动量策略推送端启动 (与 f3_live_monitor.py 一致) | 扫描间隔: {SCAN_INTERVAL}s | "
        f"K线: {KLINE_INTERVAL}×{KLINE_LIMIT} | K线并发: {MAX_KLINE_WORKERS}线程")
    log(f"候选池: 全量筛选 (USDT本位 + 排除10大市值币 + 24h成交额≥{MIN_QUOTE_VOLUME/1e6:.0f}M) | "
        f"每60轮(≈30分钟)刷新币种列表")
    log(f"信号: ROC30(动量) + 量比(SMA20) | 做多: ROC30>+{ROC_THRESH}% 量比≥{VOL_MIN} | "
        f"做空: ROC30<-{ROC_THRESH}% 量比≥{VOL_MIN} | 信号冷却: {SIGNAL_COOLDOWN}s")
    log("出场(接收端执行): 硬SL 8% + 移动止损0.3% + 持仓720根强平")
    log("=" * 78)
    load_ips()

    round_num = 0
    while True:
        round_num += 1
        # 每小时重新加载 IP (方便热更新)
        if round_num % 120 == 1 and round_num > 1:  # 30s*120=3600s=1小时
            load_ips()
        t_start = time.time()
        try:
            scan_once(round_num)
        except Exception as e:
            log(f"扫描异常: {e}")
        # 等待下一轮, 对齐扫描间隔 (扣除本轮耗时)
        elapsed = time.time() - t_start
        sleep = max(1, SCAN_INTERVAL - elapsed)
        time.sleep(sleep)


if __name__ == "__main__":
    main()
