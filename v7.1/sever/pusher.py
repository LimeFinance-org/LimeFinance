# -*- coding: utf-8 -*-
"""
推送端：每分钟扫描币安 USDⓈ-M 合约行情，检测符合动量+放量+双周期共振条件的币种，
将信号通过 HTTP POST 推送给接收端。

多 receiver 支持: 从 pusher_ip.txt 读取 IP 列表（一行一个），多线程同时推送给所有 IP。
不填 IP 时默认推送给 127.0.0.1:18888/signal。

策略 (与 train.py 训练逻辑完全一致):
- USDT 交易对，24h 成交额 >= 1000 万
- 排除 BULL/BEAR/UP/DOWN 杠杆代币
- 启动时加载 train.json 获取每个币的训练参数 (mom_th/vol_th/tp_pct/sl_pct)
- 同时拉取 5根 1m + 5根 3m 已收盘 K线
- 1m 和 3m 必须同向爆发才推送 (双周期共振)
- 推送时附带 TP_PCT/SL_PCT (大写, 与 receiver.py 字段一致) 让接收端直接使用

并发优化: 用 ThreadPoolExecutor 并发拉取 K线 + 并发推送到多 IP (网络I/O密集, 线程足够, 不受 GIL 限制)
"""
import json
import logging
import os
import sys
import requests
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

# PyInstaller 打包后 __file__ 指向临时解压目录, 用 sys.executable 取 exe 所在目录
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

FAPI = "https://fapi.binance.com"
RECEIVER_PORT = 18888
RECEIVER_URLS = ["http://127.0.0.1:18888/signal"]  # 默认推送给本机, 启动时从 pusher_ip.txt 读取覆盖
LOG_FILE = os.path.join(BASE_DIR, "pusher.log")
TRAIN_JSON = os.path.join(BASE_DIR, "train.json")
PUSHER_IP_FILE = os.path.join(BASE_DIR, "pusher_ip.txt")
BLACKLIST_FILE = os.path.join(BASE_DIR, "blacklist.txt")

SCAN_INTERVAL = 60              # 扫描间隔（秒）
MIN_QUOTE_VOLUME = 10_000_000  # 24h 最低成交额
SIGNAL_COOLDOWN = 600          # 同币种同方向信号冷却（秒），避免每分钟重复推送
MAX_KLINE_WORKERS = 20         # 并发拉取K线的线程数

# 训练参数缓存: {symbol: {mom_th, vol_th, tp_pct, sl_pct, ...}}
PARAMS = {}

# 有效交易对集合（从 exchangeInfo 加载）
VALID_SYMBOLS = set()

# 黑名单币种集合（从 blacklist.txt 加载, 一行一个, 支持 # 注释）
BLACKLIST = set()

# symbol+direction -> 上次推送时间戳
last_pushed = {}


# ---- 日志：同时输出到终端和 pusher.log ----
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


# ==================== 训练参数加载 ====================

def load_params():
    """加载 train.json 中每个币的训练参数。
    只接受 status=passed 的币种 (训练通过且有完整参数)。
    每小时自动重载一次, 方便训练更新后及时生效。"""
    global PARAMS
    if not os.path.exists(TRAIN_JSON):
        log(f"⚠ 训练参数文件不存在: {TRAIN_JSON}")
        log(f"  请先运行: python train.py -all  或  python train.py -SOLUSDT")
        PARAMS = {}
        return
    try:
        with open(TRAIN_JSON, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        log(f"⚠ 读取 train.json 失败: {e}")
        PARAMS = {}
        return
    # 质量过滤阈值
    MIN_TEST_WINRATE = 70.0
    MIN_TEST_TRADES = 15
    MIN_SL_PCT       = 0.04
    MAX_OVERFIT_DIFF = 10.0
    MAX_ROUND        = 20

    params = {}
    skipped = {"low_winrate": 0, "low_trades": 0, "overfit": 0,
               "high_round": 0, "low_sl": 0}
    for sym, info in data.items():
        status = info.get("status")
        if status != "passed":
            continue
        try:
            test_wr = float(info.get("test_winrate", 0))
            test_tr = int(info.get("test_trades", 0))
            train_wr = float(info.get("train_winrate", 0))
            tp_pct   = float(info["tp_pct"])
            sl_pct   = float(info["sl_pct"])
            rnd      = int(info.get("round", 99))
        except (KeyError, ValueError, TypeError) as e:
            log(f"⚠ 跳过 {sym} 参数异常: {e}")
            continue

        # 质量过滤
        if test_wr < MIN_TEST_WINRATE:
            skipped["low_winrate"] += 1; continue
        if test_tr < MIN_TEST_TRADES:
            skipped["low_trades"] += 1; continue
        if train_wr - test_wr > MAX_OVERFIT_DIFF:
            skipped["overfit"] += 1; continue
        if rnd > MAX_ROUND:
            skipped["high_round"] += 1; continue
        if sl_pct < MIN_SL_PCT:
            skipped["low_sl"] += 1; continue

        params[sym] = {
            "mom_th": float(info["mom_th"]),
            "vol_th": float(info["vol_th"]),
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
            "status": status,
            "trained_at": info.get("trained_at", ""),
        }
    PARAMS = params
    log(f"训练参数加载完成: {len(PARAMS)} 个币种 "
        f"(过滤: 胜率<{MIN_TEST_WINRATE}%={skipped['low_winrate']}, "
        f"笔数<{MIN_TEST_TRADES}={skipped['low_trades']}, "
        f"过拟合={skipped['overfit']}, 轮数>{MAX_ROUND}={skipped['high_round']}, "
        f"SL<{MIN_SL_PCT*100:.0f}%={skipped['low_sl']})")

# ==================== 交易对加载 ====================

def load_symbols():
    global VALID_SYMBOLS
    try:
        data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=10).json()
        VALID_SYMBOLS = {s["symbol"] for s in data["symbols"] if s.get("status") == "TRADING"}
        log(f"交易对加载完成: {len(VALID_SYMBOLS)} 个")
    except Exception as e:
        log(f"交易对加载失败: {e}")


def load_ips():
    """从 pusher_ip.txt 读取 receiver IP 列表（一行一个），构建完整 URL。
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
    """从 blacklist.txt 读取黑名单币种（一行一个，支持 # 注释）。
    文件不存在或为空时清空黑名单（即不屏蔽任何币）。"""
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
                # 支持行内注释: 取 # 前的内容作为 symbol
                sym = line.split("#", 1)[0].strip().upper()
                if sym:
                    syms.add(sym)
    except Exception as e:
        log(f"读取 blacklist.txt 失败: {e}, 黑名单清空")
        BLACKLIST = set()
        return
    BLACKLIST = syms
    log(f"黑名单加载完成: {len(BLACKLIST)} 个 -> {', '.join(sorted(BLACKLIST)) if BLACKLIST else '(空)'}")


# ==================== 信号计算 (与 train.py compute_signal 完全一致) ====================

def compute_direction(closes, volumes, mom_th, vol_th):
    """根据5根K线计算方向, 返回 (direction, mom, vol_ratio)。
    mom = 3根K线跨度(3分钟)的价格动量, vol_ratio = 5根K线的放量对比。
    与 train.py compute_signal 逻辑完全一致, 确保实盘信号与训练回测同源。"""
    mom = (closes[-1] - closes[-4]) / closes[-4] * 100
    early_vol = volumes[0] + volumes[1]
    recent_vol = volumes[2] + volumes[3] + volumes[4]
    vol_ratio = recent_vol / early_vol if early_vol > 0 else 0
    if mom > mom_th and vol_ratio > vol_th:
        return "LONG", mom, vol_ratio
    elif mom < -mom_th and vol_ratio > vol_th:
        return "SHORT", mom, vol_ratio
    return None, mom, vol_ratio


# ==================== K线获取 ====================

def fetch_recent_klines(symbol, interval, count=5):
    """获取最近 count 根已收盘的 K线。
    多取1根应对最后一根未收盘的情况 (Binance klines 最后一根通常是当前未收盘的)。
    返回 list (每个元素是 Binance 原始 kline 数组) 或 None。"""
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
    # 检查最后一根是否未收盘 (索引6是 close_time)
    if int(k[-1][6]) > now_ms:
        k = k[:-1]
    if len(k) < count:
        return None
    return k[-count:]


def fetch_klines_for_symbol(sym):
    """并发任务: 拉取一个币的 1m + 3m K线, 返回 (sym, k1m, k3m)"""
    k1m = fetch_recent_klines(sym, "1m", 5)
    k3m = fetch_recent_klines(sym, "3m", 5)
    return sym, k1m, k3m


# ==================== 推送 ====================

def push_signal(symbol, direction, price, mom, vol_ratio, tp_pct, sl_pct):
    """多线程并发推送信号到所有 receiver IP"""
    payload = {
        "symbol": symbol,
        "direction": direction,          # LONG / SHORT
        "price": price,
        "mom": round(mom, 4),
        "vol_ratio": round(vol_ratio, 2),
        "push_time": time.time(),        # 推送时刻（本地 epoch 秒）, receiver 用此判断延迟
        "TP_PCT": tp_pct,                # 大写, 与 receiver.py 字段一致
        "SL_PCT": sl_pct,                # 大写, 与 receiver.py 字段一致
    }

    def _push_to(url):
        try:
            r = requests.post(url, json=payload, timeout=5)
            return url, True, f"{r.status_code} {r.text[:200]}"
        except Exception as e:
            return url, False, str(e)

    # 并发推送到所有 IP
    with ThreadPoolExecutor(max_workers=len(RECEIVER_URLS)) as ex:
        futures = [ex.submit(_push_to, url) for url in RECEIVER_URLS]
        results = []
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                results.append(("?", False, str(e)))

    ok = sum(1 for _, s, _ in results if s)
    fail = len(results) - ok
    detail = "; ".join(f"{'OK' if s else 'FAIL'} {u} -> {msg[:80]}" for u, s, msg in results)
    log(f">>> 推送 {direction} {symbol} @ {price} mom:{round(mom,2)}% vol:{round(vol_ratio,1)}x "
        f"TP:{tp_pct*100:.1f}% SL:{sl_pct*100:.1f}% | {ok}/{len(results)} 成功 | {detail}")


# ==================== 扫描 ====================

def scan_once():
    if not PARAMS:
        log("⚠ 无训练参数, 跳过本轮扫描 (请先运行 train.py -all 或 train.py -SOLUSDT)")
        return

    try:
        tickers = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=10).json()
    except Exception as e:
        log(f"获取24hr行情失败: {e}")
        return

    now = time.time()

    # 第1步: 过滤出候选币 (有训练参数 + 成交额达标 + 非杠杆代币 + TRADING状态)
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
        if sym in BLACKLIST:  # 黑名单币种跳过, 不扫描不推送
            continue
        if sym not in PARAMS:  # 只扫描有训练参数的币
            continue
        candidates.append(sym)
        ticker_by_sym[sym] = t

    if not candidates:
        log(f"#扫描完成: 无候选币 (PARAMS={len(PARAMS)} 24hr行情={len(tickers)})")
        return

    # 第2步: 并发拉取所有候选币的 1m + 3m K线 (网络I/O并发, 加速明显)
    klines_cache = {}
    t_fetch_start = time.time()
    with ThreadPoolExecutor(max_workers=MAX_KLINE_WORKERS) as ex:
        futures = {ex.submit(fetch_klines_for_symbol, sym): sym for sym in candidates}
        for fut in as_completed(futures):
            try:
                sym, k1m, k3m = fut.result()
                klines_cache[sym] = (k1m, k3m)
            except Exception as e:
                log(f"K线拉取异常 {futures[fut]}: {e}")
    fetch_elapsed = time.time() - t_fetch_start

    # 第3步: 串行计算信号并推送 (CPU计算很快, 串行足够)
    stats = {"total": len(candidates), "kline_fail": 0, "filtered": 0,
             "resonance_fail": 0, "cooldown": 0, "pushed": 0}
    for sym in candidates:
        k1m, k3m = klines_cache.get(sym, (None, None))
        if not k1m or not k3m:
            stats["kline_fail"] += 1
            continue

        params = PARAMS[sym]
        mom_th = params["mom_th"]
        vol_th = params["vol_th"]

        closes_1m = [float(k[4]) for k in k1m]
        volumes_1m = [float(k[5]) for k in k1m]
        closes_3m = [float(k[4]) for k in k3m]
        volumes_3m = [float(k[5]) for k in k3m]

        # 1m 信号
        d1, mom1, vol1 = compute_direction(closes_1m, volumes_1m, mom_th, vol_th)
        if not d1:
            stats["filtered"] += 1
            continue

        # 3m 共振确认: 必须同向
        d3, mom3, vol3 = compute_direction(closes_3m, volumes_3m, mom_th, vol_th)
        if d3 != d1:
            stats["resonance_fail"] += 1
            continue

        # 通过双周期共振, 检查冷却时间后推送
        key = f"{sym}_{d1}"
        if now - last_pushed.get(key, 0) < SIGNAL_COOLDOWN:
            stats["cooldown"] += 1
            continue
        last_pushed[key] = now

        t = ticker_by_sym[sym]
        try:
            price = float(t["lastPrice"])
        except (KeyError, TypeError, ValueError):
            price = closes_1m[-1]

        push_signal(sym, d1, price, mom1, vol1, params["tp_pct"], params["sl_pct"])
        stats["pushed"] += 1

    log(f"#扫描完成: 候选={stats['total']} K线拉取={fetch_elapsed:.1f}s "
        f"K线失败={stats['kline_fail']} 1m过滤={stats['filtered']} "
        f"共振失败={stats['resonance_fail']} 冷却中={stats['cooldown']} 推送={stats['pushed']}")


# ==================== MAIN ====================

def main():
    log("=" * 78)
    log(f"推送端启动 | 扫描间隔: {SCAN_INTERVAL}s | 双周期共振(1m+3m) | K线并发: {MAX_KLINE_WORKERS}线程")
    load_ips()
    load_blacklist()
    log(f"训练参数: {TRAIN_JSON}")
    log(f"成交额门槛: {MIN_QUOTE_VOLUME/1e6:.0f}M USDT | 信号冷却: {SIGNAL_COOLDOWN}s")
    log("=" * 78)
    load_params()
    load_symbols()

    round_num = 0
    while True:
        round_num += 1
        # 每小时重新加载交易对列表 + 训练参数 + IP 列表 + 黑名单 (方便更新后及时生效)
        if round_num % 60 == 1 and round_num > 1:
            load_symbols()
            load_params()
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