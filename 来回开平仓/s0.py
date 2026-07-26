# -*- coding: utf-8 -*-
"""
横盘震荡币种扫描器
用法: python s0.py

筛选逻辑:
  1. 从 /fapi/v1/exchangeInfo 加载 TRADING 状态的有效交易对
  2. 从 24hr ticker 初筛: USDT 交易对 / 成交额>=5000万美金 / 排除杠杆代币
  3. 拉取最近2小时1分钟K线，检测是否处于 1%~2% 波动区间的横盘状态
输出: 适合 s.py 来回买卖操作的币种列表
"""
import hashlib
import hmac
import json
import os
import time
import urllib.parse
from datetime import datetime, timedelta

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
FAPI = "https://fapi.binance.com"

# 杠杆代币关键词
LEVERAGED_TOKENS = ("BULL", "BEAR", "DOWN", "UP")

# 筛选参数
MIN_QUOTE_VOLUME = 50_000_000   # 24h 成交额最低 5000万 USDT
RANGE_LOW_PCT = 1.0             # 横盘波动下限 1%
RANGE_HIGH_PCT = 2.0            # 横盘波动上限 2%
KLINE_LIMIT = 120               # 2小时 = 120根1分钟K线


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg["api_key"], cfg["api_secret"]


def signed_request(api_key, api_secret, method, path, params=None):
    headers = {"X-MBX-APIKEY": api_key}
    p = dict(params or {})
    p["timestamp"] = int(time.time() * 1000)
    p["recvWindow"] = 5000
    query = urllib.parse.urlencode(p)
    signature = hmac.new(api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"{FAPI}{path}?{query}&signature={signature}"
    r = requests.request(method, url, headers=headers, timeout=10)
    return r.json()


def fetch_exchange_info():
    """获取所有 TRADING 状态的 USDT 合约交易对"""
    log("加载交易对信息...")
    data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=15).json()
    trading = set()
    for s in data["symbols"]:
        if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL":
            trading.add(s["symbol"])
    log(f"  有效 USDT 永续合约: {len(trading)} 个")
    return trading


def fetch_24hr_tickers():
    """获取24小时行情"""
    log("获取24小时行情...")
    data = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=15).json()
    log(f"  共 {len(data)} 个交易对")
    return data


def is_leveraged_token(symbol):
    """排除杠杆代币: 名称中包含 BULL/BEAR/DOWN/UP"""
    name = symbol.replace("USDT", "")
    for kw in LEVERAGED_TOKENS:
        if kw in name:
            return True
    return False


def fetch_klines(symbol, limit=KLINE_LIMIT):
    """拉取1分钟K线, 返回 [(open, high, low, close), ...]"""
    params = {
        "symbol": symbol,
        "interval": "1m",
        "limit": limit,
    }
    try:
        data = requests.get(f"{FAPI}/fapi/v1/klines", params=params, timeout=10).json()
        if not isinstance(data, list):
            return None
        candles = []
        for k in data:
            candles.append((float(k[1]), float(k[2]), float(k[3]), float(k[4])))
        return candles
    except Exception:
        return None


def check_sideways(candles):
    """
    检测最近2小时是否处于横盘震荡状态, 波动在 1%~2% 之间。
    判断逻辑:
      - 计算整个区间内的最高价和最低价
      - 波动率 = (最高价 - 最低价) / 最低价 * 100
      - 波动率在 [RANGE_LOW_PCT, RANGE_HIGH_PCT] 之间
      - 单根1分钟K线平均振幅必须 >= MIN_AVG_CANDLE_RANGE (避免死横盘)
      - 同时检查开盘-收盘趋势: 整体涨跌幅不超过波动区间的60% (避免单边行情)
    返回 (is_sideways, range_pct, details_dict)
    """
    MIN_AVG_CANDLE_RANGE = 0.01  # 单根1分钟K线平均振幅不低于 0.01%

    if not candles or len(candles) < 30:
        return False, 0, {}

    highs = [c[1] for c in candles]
    lows = [c[2] for c in candles]
    opens = [c[0] for c in candles]
    closes = [c[3] for c in candles]

    highest = max(highs)
    lowest = min(lows)
    open_first = opens[0]
    close_last = closes[-1]

    if lowest <= 0:
        return False, 0, {}

    range_pct = (highest - lowest) / lowest * 100

    # 波动必须在 1%~2% 之间
    if range_pct < RANGE_LOW_PCT or range_pct > RANGE_HIGH_PCT:
        return False, range_pct, {"reason": f"波动{range_pct:.3f}%不在{RANGE_LOW_PCT}%~{RANGE_HIGH_PCT}%"}

    # 单根1分钟K线平均振幅: 排除死横盘 (整体区间够但每根K线几乎不动)
    candle_ranges = [(c[1] - c[2]) / c[2] * 100 for c in candles if c[2] > 0]
    avg_candle_range = sum(candle_ranges) / len(candle_ranges) if candle_ranges else 0
    if avg_candle_range < MIN_AVG_CANDLE_RANGE:
        return False, range_pct, {"reason": f"1分钟K线平均振幅仅{avg_candle_range:.4f}% (<{MIN_AVG_CANDLE_RANGE}%), 死横盘",
                                  "avg_candle_range": avg_candle_range}

    # 排除单边趋势: 整体涨跌幅不应超过波动区间的60%
    trend_pct = (close_last - open_first) / open_first * 100
    if abs(trend_pct) > range_pct * 0.6:
        return False, range_pct, {"reason": f"单边趋势{trend_pct:+.3f}%超过波动{range_pct:.3f}%的60%",
                                  "trend_pct": trend_pct}

    # 计算中轴位置, 确认价格大部分时间在区间内震荡 (而非单边突破)
    mid_price = (highest + lowest) / 2
    cross_count = 0
    prev_above = closes[0] > mid_price
    for i in range(1, len(closes)):
        cur_above = closes[i] > mid_price
        if cur_above != prev_above:
            cross_count += 1
            prev_above = cur_above

    # 至少穿过中轴 3 次以上, 说明是震荡而非单边
    if cross_count < 3:
        return False, range_pct, {"reason": f"穿轴仅{cross_count}次 (<3), 不够震荡",
                                  "cross_count": cross_count, "trend_pct": trend_pct}

    return True, range_pct, {
        "highest": highest,
        "lowest": lowest,
        "open": open_first,
        "close": close_last,
        "trend_pct": trend_pct,
        "cross_count": cross_count,
        "avg_candle_range": avg_candle_range,
    }


def main():
    api_key, api_secret = load_config()

    # 1. 加载有效交易对
    valid_symbols = fetch_exchange_info()

    # 2. 获取24h行情并初筛
    tickers = fetch_24hr_tickers()

    candidates = []
    for t in tickers:
        sym = t["symbol"]
        if sym not in valid_symbols:
            continue
        if not sym.endswith("USDT"):
            continue
        if is_leveraged_token(sym):
            continue
        quote_vol = float(t.get("quoteVolume", 0))
        if quote_vol < MIN_QUOTE_VOLUME:
            continue
        candidates.append(sym)

    log(f"初筛后候选币种: {len(candidates)} 个")
    log(f"开始检测2小时横盘状态 (波动 {RANGE_LOW_PCT}%~{RANGE_HIGH_PCT}%)...")
    print()

    results = []

    for i, sym in enumerate(candidates):
        candles = fetch_klines(sym, KLINE_LIMIT)
        if candles is None:
            log(f"  [{i+1}/{len(candidates)}] {sym} - K线获取失败, 跳过")
            continue

        ok, range_pct, details = check_sideways(candles)
        if ok:
            last_price = candles[-1][3]
            result = {
                "symbol": sym,
                "range_pct": round(range_pct, 3),
                "last_price": last_price,
                "low": details["lowest"],
                "high": details["highest"],
                "trend_pct": round(details["trend_pct"], 3),
                "cross_count": details["cross_count"],
                "avg_candle_range": round(details["avg_candle_range"], 4),
            }
            results.append(result)
            log(f"  [{i+1}/{len(candidates)}] {sym} ✓ 横盘 {range_pct:.3f}%  "
                f"区间 [{details['lowest']:.4f}, {details['highest']:.4f}] "
                f"当前 {last_price:.4f} 趋势 {details['trend_pct']:+.3f}% "
                f"穿轴{details['cross_count']}次 均烛幅{details['avg_candle_range']:.4f}%")
        else:
            reason = details.get("reason", f"波动{range_pct:.3f}%")
            log(f"  [{i+1}/{len(candidates)}] {sym} ✗ ({reason})")

        time.sleep(0.05)  # 限速, 避免被ban

    # 按波动率排序输出
    results.sort(key=lambda x: x["range_pct"])

    print()
    print("=" * 90)
    print(f"扫描完成! 符合条件 ({RANGE_LOW_PCT}%~{RANGE_HIGH_PCT}% 横盘震荡) 的币种共 {len(results)} 个:")
    print("=" * 90)
    print(f"{'币种':<20} {'波动%':>8} {'当前价':>12} {'区间低':>12} {'区间高':>12} {'趋势%':>8} {'穿轴':>6} {'均烛幅%':>8}")
    print("-" * 90)
    for r in results:
        print(f"{r['symbol']:<20} {r['range_pct']:>8.3f} {r['last_price']:>12.4f} "
              f"{r['low']:>12.4f} {r['high']:>12.4f} {r['trend_pct']:>+8.3f} {r['cross_count']:>6} "
              f"{r['avg_candle_range']:>8.4f}")
    print("-" * 90)

    if results:
        print()
        print("适合 s.py 操作的币种 (横盘+震荡, 可在区间内来回买卖):")
        for r in results:
            # 建议的买卖区间
            buy_zone = r['low'] + (r['high'] - r['low']) * 0.2
            sell_zone = r['high'] - (r['high'] - r['low']) * 0.2
            print(f"  {r['symbol']}: 建议买入区 ~{buy_zone:.4f}  卖出区 ~{sell_zone:.4f}  "
                  f"(当前 {r['last_price']:.4f}, 波动 {r['range_pct']:.3f}%)")

if __name__ == "__main__":
    main()
