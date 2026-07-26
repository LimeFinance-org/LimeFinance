# -*- coding: utf-8 -*-
"""
带单者操作监测器
- 读取 list.txt（每行一个带单者主页URL，可用 # 昵称 标注）
- 每分钟检测新操作记录
- 新信号输出到控制台 + signal.log
"""
import os
import sys
import re
import time
import requests
from datetime import datetime, timezone, timedelta

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)   # exe 所在目录
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))  # py 脚本所在目录
LIST_FILE = os.path.join(BASE_DIR, "list.txt")
LOG_FILE = os.path.join(BASE_DIR, "signal.log")

ORDER_URL = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Content-Type": "application/json",
    "lang": "zh-CN",
    "Origin": "https://www.binance.com",
    "Referer": "https://www.binance.com/zh-CN/copy-trading",
}

tz_cst = timezone(timedelta(hours=8))
CHECK_INTERVAL = 60  # 检测间隔（秒）

# ---- 推送到 receiver.py 的配置 ----
RECEIVER_URL = "http://127.0.0.1:18888/signal"
PUSH_ENABLED = True          # 推送开关
PUSH_TIMEOUT = 5             # 推送超时秒数
PUSH_RETRY = 3               # 失败重试次数


def log(msg):
    """输出到控制台和日志文件"""
    line = f"[{datetime.now(tz_cst):%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def parse_list():
    """读取 list.txt，返回 [(portfolioId, nick), ...]"""
    if not os.path.exists(LIST_FILE):
        log(f"错误: {LIST_FILE} 不存在")
        return []
    result = []
    with open(LIST_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # 解析昵称（# 后面的内容）
            nick = ""
            if "#" in line:
                parts = line.split("#", 1)
                line = parts[0].strip()
                nick = parts[1].strip()
            # 解析URL中的portfolioId
            m = re.search(r"lead-details/(\d+)", line)
            if m:
                pid = m.group(1)
                if not nick:
                    nick = pid
                result.append((pid, nick))
    return result


def fetch_recent_orders(pid, since_ts):
    """获取since_ts之后的订单"""
    end_ts = int(time.time() * 1000)
    payload = {
        "portfolioId": pid,
        "startTime": since_ts,
        "endTime": end_ts,
        "pageSize": 50,
    }
    for attempt in range(3):
        try:
            r = requests.post(ORDER_URL, json=payload, headers=HEADERS, timeout=15)
            d = r.json()
            if d.get("code") == "000000":
                return (d.get("data") or {}).get("list") or []
            else:
                log(f"  {pid} API错误: {d.get('code')} {d.get('message')}")
                return []
        except Exception as e:
            if attempt == 2:
                log(f"  {pid} 请求失败: {e}")
            time.sleep(2)
    return []


def format_order(order, nick):
    """格式化订单为信号字符串"""
    symbol = order.get("symbol", "?")
    side = order.get("side", "")
    pside = order.get("positionSide", "")
    pnl = float(order.get("totalPnl", 0) or 0)
    price = order.get("avgPrice", 0) or order.get("price", 0) or 0
    qty = order.get("executedQty", 0) or order.get("origQty", 0) or 0
    leverage = order.get("leverage", 0) or 0
    otime = order.get("orderTime", 0) or 0
    time_str = datetime.fromtimestamp(otime / 1000, tz_cst).strftime("%H:%M:%S") if otime else "?"

    is_open = (pnl == 0)
    if is_open:
        # 开仓
        if side == "BUY" and pside in ("LONG", "BOTH"):
            action = "开多"
        elif side == "SELL" and pside in ("SHORT", "BOTH"):
            action = "开空"
        else:
            action = f"未知开仓({side}/{pside})"
    else:
        # 平仓
        if side == "SELL" and pside in ("LONG", "BOTH"):
            action = "平多"
        elif side == "BUY" and pside in ("SHORT", "BOTH"):
            action = "平空"
        else:
            action = f"未知平仓({side}/{pside})"

    if is_open:
        lev_str = f" 杠杆{leverage}x" if leverage else ""
        return f"[{nick}] {action} {symbol} @ {price} 数量{qty}{lev_str} ({time_str})"
    else:
        return f"[{nick}] {action} {symbol} @ {price} 盈亏{pnl:+.4f} ({time_str})"


def push_signal(order, nick):
    """检测到开仓信号时推送到 receiver。
    只推送开仓（totalPnl==0），平仓信号不推送（receiver 自带 TP/SL + 30分钟限时平仓）。
    push_time 用 time.time()（推送时刻）以通过 receiver 的 5 秒延迟检测；
    order_time 用带单员真实成交时间（毫秒）便于事后分析各带单者贡献。"""
    if not PUSH_ENABLED:
        return

    symbol = order.get("symbol", "")
    side = order.get("side", "")
    pside = order.get("positionSide", "")
    pnl = float(order.get("totalPnl", 0) or 0)
    price = float(order.get("avgPrice", 0) or order.get("price", 0) or 0)
    otime = order.get("orderTime", 0) or 0

    # 仅推送开仓（pnl==0），并推导 direction
    if pnl != 0 or price <= 0 or not symbol or otime <= 0:
        return
    if side == "BUY" and pside in ("LONG", "BOTH"):
        direction = "LONG"
    elif side == "SELL" and pside in ("SHORT", "BOTH"):
        direction = "SHORT"
    else:
        return

    payload = {
        "symbol": symbol,
        "direction": direction,
        "price": price,
        "push_time": time.time(),   # 推送时刻（秒）
        "order_time": otime,        # 带单员开单时刻（毫秒）
        "source": nick,             # 带单员昵称，便于分析
    }

    for attempt in range(PUSH_RETRY):
        try:
            r = requests.post(RECEIVER_URL, json=payload, timeout=PUSH_TIMEOUT)
            d = r.json()
            if d.get("ok"):
                log(f"✅ 推送成功 [{nick}] {direction} {symbol} @ {price}")
                return
            else:
                # receiver 拒绝（保证金/持仓/费率/延迟等），不重试
                log(f"⚠ 推送被拒 [{nick}] {direction} {symbol}: {d.get('reason')}")
                return
        except Exception as e:
            if attempt == PUSH_RETRY - 1:
                log(f"❌ 推送失败 [{nick}] {direction} {symbol}: {e}")
            time.sleep(1)


def main():
    leads = parse_list()
    if not leads:
        log("list.txt 为空或不存在，请添加带单者主页URL")
        return

    log(f"=== 监测启动，共 {len(leads)} 个带单者 ===")
    for pid, nick in leads:
        log(f"  {nick} ({pid})")
    log(f"检测间隔: {CHECK_INTERVAL}秒")
    log(f"日志文件: {LOG_FILE}")

    # 首次扫描：获取最近5分钟订单，记录最大时间戳，不输出历史信号
    now_ts = int(time.time() * 1000)
    init_since = now_ts - 5 * 60 * 1000  # 最近5分钟
    last_order_ts = {}
    for pid, nick in leads:
        orders = fetch_recent_orders(pid, init_since)
        max_ts = init_since
        for o in orders:
            otime = o.get("orderTime", 0) or 0
            if otime > max_ts:
                max_ts = otime
        last_order_ts[pid] = max_ts
        log(f"  {nick} 初始化完成，最后订单时间: {datetime.fromtimestamp(max_ts/1000, tz_cst):%H:%M:%S}")

    log("=== 首次扫描完成，等待新信号... ===\n")

    # 等待一个周期再开始轮询，避免和首次扫描请求连续
    time.sleep(CHECK_INTERVAL)

    round_count = 0
    while True:
        round_count += 1
        new_signal_count = 0
        for pid, nick in leads:
            since = last_order_ts.get(pid, 0)
            orders = fetch_recent_orders(pid, since)
            new_orders = []
            for o in orders:
                otime = o.get("orderTime", 0) or 0
                if otime > since:
                    new_orders.append(o)
                    if otime > last_order_ts.get(pid, 0):
                        last_order_ts[pid] = otime

            for o in new_orders:
                signal = format_order(o, nick)
                log(f"📢 新信号: {signal}")
                push_signal(o, nick)
                new_signal_count += 1

            time.sleep(0.5)  # 请求间延迟，避免限流

        # 每轮打印状态
        if new_signal_count > 0:
            log(f"✅ 第{round_count}轮: 发现 {new_signal_count} 个新信号")
        else:
            log(f"💤 第{round_count}轮: 无新信号")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
