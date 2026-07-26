# -*- coding: utf-8 -*-
"""
EMA排列扫描器：扫描币安全部USDT永续合约
多头排列：ema34 > ema60 > ema80 > ema200
空头排列：ema34 < ema60 < ema80 < ema200
默认使用4h K线，每5分钟自动扫描一次
"""

import json
import os
import sys
import time
import requests
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd

FAPI = "https://fapi.binance.com"
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))
KLINE_INTERVAL = "1m"
KLINE_LIMIT = 500
MAX_WORKERS = 20
MIN_VOLATILITY_PCT = 2     # 500根K线内振幅低于此值的视为波动小，排除
MIN_EMA_SPREAD_PCT = 0.5   # EMA34与EMA200差值须≥均价的此百分比，排除EMA线贴在一起的横盘
MIN_24H_VOLUME = 5_000_000  # 24h成交额(USDT)低于此值的视为冷门币，排除


def get_usdt_symbols():
    """获取所有USDT永续合约交易对"""
    resp = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=30)
    data = resp.json()
    symbols = []
    for s in data["symbols"]:
        if (s["quoteAsset"] == "USDT"
                and s["contractType"] == "PERPETUAL"
                and s["status"] == "TRADING"):
            symbols.append(s["symbol"])
    return symbols


def get_24h_volume_map():
    """获取所有币种的24h成交额（USDT），返回 {symbol: quoteVolume}"""
    try:
        resp = requests.get(f"{FAPI}/fapi/v1/ticker/24hr", timeout=30)
        data = resp.json()
        return {t["symbol"]: float(t["quoteVolume"]) for t in data}
    except Exception as e:
        print(f"  获取24h成交量失败: {e}")
        return {}


def get_klines(symbol):
    """获取单个币种的收盘价序列"""
    try:
        resp = requests.get(f"{FAPI}/fapi/v1/klines", params={
            "symbol": symbol,
            "interval": KLINE_INTERVAL,
            "limit": KLINE_LIMIT
        }, timeout=15)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not data or len(data) < 200:
            return None
        return [float(k[4]) for k in data]
    except Exception:
        return None


def calc_ema(closes, period):
    """计算EMA值"""
    s = pd.Series(closes)
    return s.ewm(span=period, adjust=False).mean().iloc[-1]


def scan():
    """执行一次全市场扫描"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n{'=' * 60}")
    print(f"[{ts}] 开始扫描 EMA 排列 ({KLINE_INTERVAL} K线)")
    print(f"{'=' * 60}")

    symbols = get_usdt_symbols()
    print(f"共 {len(symbols)} 个 USDT 永续合约，拉取成交量...")

    # 获取24h成交量，过滤冷门币
    volume_map = get_24h_volume_map()
    if volume_map:
        symbols = [s for s in symbols if volume_map.get(s, 0) >= MIN_24H_VOLUME]
        print(f"成交量过滤后剩余 {len(symbols)} 个 (阈值: ≥{MIN_24H_VOLUME/1e6:.0f}M USDT)")
    else:
        print("成交量获取失败，跳过成交量过滤")

    print("拉取 K 线中...")

    bullish = []
    bearish = []
    errors = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(get_klines, s): s for s in symbols}
        done = 0
        for f in as_completed(futures):
            sym = futures[f]
            done += 1
            closes = f.result()

            if closes is None:
                errors += 1
                if done % 50 == 0:
                    print(f"  进度: {done}/{len(symbols)}  (错误: {errors})")
                continue

            try:
                # 波动过滤：500根K线内振幅 < MIN_VOLATILITY_PCT 的排除
                mean_price = sum(closes) / len(closes)
                volatility = (max(closes) - min(closes)) / mean_price * 100
                if volatility < MIN_VOLATILITY_PCT:
                    continue

                e34 = calc_ema(closes, 34)
                e60 = calc_ema(closes, 60)
                e80 = calc_ema(closes, 80)
                e200 = calc_ema(closes, 200)

                # EMA间距过滤：EMA34与EMA200差值须≥均价的 MIN_EMA_SPREAD_PCT%，排除EMA贴在一起的横盘
                ema_spread = abs(e34 - e200) / mean_price * 100
                if ema_spread < MIN_EMA_SPREAD_PCT:
                    continue

                if e34 > e60 > e80 > e200:
                    bullish.append(sym)
                elif e34 < e60 < e80 < e200:
                    bearish.append(sym)
            except Exception:
                errors += 1

            if done % 50 == 0:
                print(f"  进度: {done}/{len(symbols)}  (错误: {errors})")

    # ---- 输出到控制台 ----
    print(f"\n扫描完成! 成功: {done - errors}, 错误: {errors}")
    print(f"{'=' * 60}")
    print(f"多头排列 (ema34 > ema60 > ema80 > ema200): {len(bullish)} 个")
    for s in sorted(bullish):
        print(f"  {s}")
    print(f"\n空头排列 (ema34 < ema60 < ema80 < ema200): {len(bearish)} 个")
    for s in sorted(bearish):
        print(f"  {s}")
    print(f"{'=' * 60}")

    # ---- 写入文件 ----
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    result = {
        "timestamp": ts,
        "interval": KLINE_INTERVAL,
        "bullish_count": len(bullish),
        "bullish": sorted(bullish),
        "bearish_count": len(bearish),
        "bearish": sorted(bearish),
        "total_scanned": len(symbols),
        "errors": errors,
    }

    # 每次扫描单独存档
    file_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    with open(os.path.join(OUTPUT_DIR, f"ema_{file_ts}.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    # 最新结果覆盖
    with open(os.path.join(OUTPUT_DIR, "ema_latest.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"结果已保存: {OUTPUT_DIR}")
    return len(bullish), len(bearish)


if __name__ == "__main__":
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print(f"EMA 排列扫描器启动")
    print(f"  K线周期: {KLINE_INTERVAL}")
    print(f"  扫描间隔: 5 分钟")
    print(f"  输出目录: {OUTPUT_DIR}")

    while True:
        try:
            scan()
        except Exception as e:
            print(f"[{datetime.now()}] 扫描异常: {e}")

        print(f"\n下一轮扫描将在 5 分钟后...")
        time.sleep(300)
