#!/usr/bin/env python3
"""
币安U本位合约 K线异动监控程序
每分钟监控所有交易对的近10根1分钟K线（即近10分钟），涨跌幅超过10%则推送Telegram通知
同一币种同一方向10分钟内只推送一次
"""

import time
import logging
import requests
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

# ==================== 配置项 ====================
BINANCE_BASE_URL = "https://fapi.binance.com"
TELEGRAM_BOT_URL = (
    "https://api.telegram.org/bot8260349328:AAH9exciZQWLMAYsqNBfBsXo3U27cOQpMvI"
    "/sendMessage?chat_id=6312362101&text={text}"
)

KLINE_INTERVAL = "1m"          # K线周期
KLINE_LIMIT = 11               # 多取1根，排除最新未收盘K线，实际分析10根
ALERT_THRESHOLD = 10.0         # 触发阈值（%）
COOLDOWN_SECONDS = 600         # 同币同方向推送冷却时间（10分钟）
MIN_24H_VOLUME = 30_000_000    # 24小时交易额最低门槛（USDT）
SCAN_INTERVAL = 60             # 每轮扫描间隔（秒）
MAX_WORKERS = 20               # 并发线程数
REQUEST_TIMEOUT = 10           # 请求超时（秒）

# ==================== 日志配置 ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("monitor.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

# ==================== 推送冷却记录 ====================
# key: (symbol, direction)  value: 上次推送时间戳
alert_cooldown: dict[tuple, float] = {}


def get_all_symbols() -> list[str]:
    """获取所有状态为 TRADING 的永续合约交易对，且24h交易额超过门槛"""
    url = f"{BINANCE_BASE_URL}/fapi/v1/exchangeInfo"
    resp = requests.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    symbols = [
        s["symbol"]
        for s in data.get("symbols", [])
        if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
    ]
    logger.info(f"获取到 {len(symbols)} 个永续合约交易对，开始获取24h交易额...")

    ticker_url = f"{BINANCE_BASE_URL}/fapi/v1/ticker/24hr"
    resp = requests.get(ticker_url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    all_tickers = resp.json()

    volume_map = {ticker["symbol"]: float(ticker.get("quoteVolume", 0)) for ticker in all_tickers}

    filtered_symbols = [
        symbol for symbol in symbols
        if volume_map.get(symbol, 0) >= MIN_24H_VOLUME
    ]

    logger.info(f"过滤后剩余 {len(filtered_symbols)} 个高交易额交易对（24h交易额 > {MIN_24H_VOLUME/1e6}M USDT）")
    return filtered_symbols


def get_klines(symbol: str) -> list | None:
    """
    获取指定交易对的最近 KLINE_LIMIT 根1分钟K线
    返回列表，每根K线: [开盘时间, 开盘价, 最高价, 最低价, 收盘价, ...]
    """
    url = f"{BINANCE_BASE_URL}/fapi/v1/klines"
    params = {
        "symbol": symbol,
        "interval": KLINE_INTERVAL,
        "limit": KLINE_LIMIT,
    }
    try:
        resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.warning(f"[{symbol}] 获取K线失败: {e}")
        return None


def send_telegram(text: str):
    """推送消息到 Telegram"""
    try:
        url = TELEGRAM_BOT_URL.format(text=requests.utils.quote(text))
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200:
            logger.info(f"Telegram 推送成功: {text[:60]}...")
        else:
            logger.warning(f"Telegram 推送失败 HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Telegram 推送异常: {e}")


def check_cooldown(symbol: str, direction: str) -> bool:
    """
    检查是否在冷却期内
    返回 True 表示可以推送（不在冷却期），False 表示跳过
    """
    key = (symbol, direction)
    now = time.time()
    last_sent = alert_cooldown.get(key, 0)
    if now - last_sent >= COOLDOWN_SECONDS:
        alert_cooldown[key] = now
        return True
    return False


def analyze_symbol(symbol: str) -> str | None:
    """
    分析单个交易对：
    - 取最近 KLINE_LIMIT 根K线（11根）
    - 去掉最后一根（当前未收盘）
    - 用前10根已收盘K线：最早开盘价 → 最新收盘价，计算近10分钟涨跌幅
    - 若超过阈值且不在冷却期，返回告警消息
    """
    klines = get_klines(symbol)
    if not klines or len(klines) < KLINE_LIMIT:
        return None

    # 去掉最后一根未完成K线，取前10根已收盘K线
    closed_klines = klines[:-1][-10:]

    open_price = float(closed_klines[0][1])   # 最早一根开盘价
    close_price = float(closed_klines[-1][4])  # 最新已收盘价
    current_price = float(klines[-1][4])       # 当前最新价（含未收盘）

    if open_price == 0:
        return None

    change_pct = (close_price - open_price) / open_price * 100
    n_minutes = len(closed_klines)

    if abs(change_pct) < ALERT_THRESHOLD:
        return None

    direction = "拉盘" if change_pct > 0 else "砸盘"

    if not check_cooldown(symbol, direction):
        logger.debug(f"[{symbol}] {direction} {change_pct:.2f}% 在冷却期内，跳过推送")
        return None

    # 格式化当前价格：去除尾随0
    price_str = f"{current_price:.8f}".rstrip("0").rstrip(".")

    msg = (
        f"{symbol} 近{n_minutes}分钟{direction} {abs(change_pct):.2f}%\n"
        f"当前价格：{price_str}"
    )
    return msg


def scan_once(symbols: list[str]):
    """并发扫描所有交易对，触发告警则推送"""
    logger.info(f"开始扫描 {len(symbols)} 个交易对 ...")
    alerts = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_symbol = {executor.submit(analyze_symbol, s): s for s in symbols}
        for future in as_completed(future_to_symbol):
            symbol = future_to_symbol[future]
            try:
                result = future.result()
                if result:
                    alerts.append(result)
            except Exception as e:
                logger.warning(f"[{symbol}] 分析异常: {e}")

    logger.info(f"本轮扫描完成，触发告警 {len(alerts)} 个")
    for msg in alerts:
        logger.info(f"告警: {msg}")
        send_telegram(msg)


def main():
    logger.info("=" * 50)
    logger.info("币安合约异动监控程序启动")
    logger.info(f"阈值: {ALERT_THRESHOLD}%  冷却: {COOLDOWN_SECONDS}s  间隔: {SCAN_INTERVAL}s")
    logger.info("=" * 50)

    symbols = get_all_symbols()

    while True:
        start = time.time()
        try:
            scan_once(symbols)
        except Exception as e:
            logger.error(f"扫描异常: {e}")

        # 每隔一段时间刷新交易对列表（每10轮）
        if not hasattr(main, "_counter"):
            main._counter = 0
        main._counter += 1
        if main._counter % 10 == 0:
            try:
                symbols = get_all_symbols()
            except Exception as e:
                logger.warning(f"刷新交易对列表失败: {e}")

        elapsed = time.time() - start
        sleep_time = max(0, SCAN_INTERVAL - elapsed)
        logger.info(f"本轮耗时 {elapsed:.1f}s，等待 {sleep_time:.1f}s 后下一轮")
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()