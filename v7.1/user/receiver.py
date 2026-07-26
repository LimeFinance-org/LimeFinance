# -*- coding: utf-8 -*-
"""
接收端（端口 18888）：
1. 初始化账户：读取 config.json、校对币安服务器时间（每10分钟）、
   首次启动调整杠杆倍数、缓存精度、设置双向持仓、联合保证金模式。
2. 接收推送端信号 POST /signal，校验4个条件后市价开仓，
   并挂移动止盈单（激活价 = TP_PCT + 0.2%，回调 0.5%）和限价止损单（STOP, 限价 = stopPrice × (1 ∓ 0.1%)）。
   激活价预留 0.2% buffer 抵消部分回调(callback 0.5%), 最差平仓价 ≈ entry × (1 ± (TP_PCT - 0.3%))。
   止损用限价单(STOP)而非市价(STOP_MARKET), 节省手续费 (maker 0.02% vs taker 0.05%)。
"""
import hashlib
import hmac
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# PyInstaller 打包后 __file__ 指向临时解压目录, 用 sys.executable 取 exe 所在目录
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
INIT_STATE_FILE = os.path.join(BASE_DIR, "init_state.json")
LOG_FILE = os.path.join(BASE_DIR, "receiver.log")

FAPI = "https://fapi.binance.com"
PORT = 18888

# ---- 全局状态 ----
API_KEY = ""
API_SECRET = ""
ORDER_AMOUNT = 20.0          # 每单下单金额（USDT 名义价值），config.json 可覆盖
LEVERAGE = 20               # 杠杆倍数 (写死, 所有币种统一)
AUTO_ORDER_AMOUNT = False    # 是否自动计算每单下单金额（开启后 = 保证金余额）
LAST_MARGIN_BALANCE = 0.0    # 最近一次查询的保证金余额（check_margin_ratio 缓存, get_order_amount 复用）
AUTO_TP_SL = False           # 自动止盈止损开关: True=用信号的tp/sl, False=用config的tp/sl
TP_PCT = 0.03                # 固定止盈比例 (AUTO_TP_SL=False 时生效), 作为移动止盈激活价基准
SL_PCT = 0.12                # 固定止损比例 (AUTO_TP_SL=False 时生效), 作为限价止损触发比例
TRAILING_CALLBACK = 0.005    # 移动止盈回调比例 0.5% (激活后从最高点回撤此比例才平仓)
ACTIVATION_BUFFER = 0.002    # 激活价预留 buffer 0.2% (激活价 = entry × (1 ± (tp_pct + ACTIVATION_BUFFER)))
                            # 注意: buffer(0.2%) < callback(0.5%), 无法完全抵消回调,
                            # 最差平仓价 ≈ entry × (1 ± (tp_pct - 0.3%)), 略低于 train.py 训练语义的 tp_pct
SLIPPAGE_BUFFER = 0.001      # 限价止损单的限价 buffer 0.1% (限价 = stopPrice × (1 ∓ buffer))
                            # 预留 buffer 确保触发后限价单能立即成交 (maker 手续费 0.02% vs taker 0.05%, 节省约 60%)

TIME_OFFSET_MS = 0           # 币安服务器时间 - 本地时间（毫秒）
PRECISION = {}               # symbol -> {"pricePrecision": int, "quantityPrecision": int}
TRADING_SYMBOLS = []         # status=TRADING 的交易对列表

open_lock = threading.Lock() # 防止并发开仓

# ---- 3分钟内同方向禁止重开 ----
RECENT_CLOSE_BLOCK_SECONDS = 180  # 3分钟内同方向刚平仓则拒绝开仓 (通过查询历史成交订单实时判断)

# ---- 30分钟限时平仓 ----
FORCE_CLOSE_ENABLED = True         # 开关: False=只用tp_pct/sl_pct, 不做30分钟限时处理
FORCE_CLOSE_MINUTES = 30           # 开仓后30分钟触发检查
FORCE_CLOSE_MIN_PROFIT = 0.005     # 盈利 ≥ 0.5% → 直接市价平仓
FORCE_CLOSE_TP_PCT = 0.005         # 盈利 < 0.5% → 挂 entry ± 0.5% 限价止盈单等待成交
FORCE_CLOSE_CHECK_INTERVAL = 10    # 监控检查间隔(秒)
_pending_positions = {}            # {f"{symbol}_{direction}": {symbol, direction, entry_price, entry_time, tp_algo_id}}

# ---- 日志：同时输出到终端和 receiver.log ----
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


# ==================== 签名请求 ====================

def now_ms():
    """经过校对的币安服务器时间（毫秒）"""
    return int(time.time() * 1000) + TIME_OFFSET_MS


def signed_request(method, path, params=None):
    params = dict(params or {})
    params["timestamp"] = now_ms()
    params["recvWindow"] = 5000
    query = urllib.parse.urlencode(params)
    signature = hmac.new(API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"{FAPI}{path}?{query}&signature={signature}"
    headers = {"X-MBX-APIKEY": API_KEY}
    r = requests.request(method, url, headers=headers, timeout=10)
    try:
        data = r.json()
    except Exception:
        data = {"code": -1, "msg": r.text}
    return r.status_code, data


# ==================== 时间校对 ====================

def sync_time():
    """通过 /fapi/v1/time 校对本地与币安服务器时间，避免时间漂移"""
    global TIME_OFFSET_MS
    try:
        t0 = time.time()
        r = requests.get(f"{FAPI}/fapi/v1/time", timeout=5).json()
        t1 = time.time()
        server_time = int(r["serverTime"])
        # 用请求往返中点估算本地对应时刻，减少网络延迟影响
        local_mid = int((t0 + t1) / 2 * 1000)
        TIME_OFFSET_MS = server_time - local_mid
        log(f"时间校对完成: 偏移 {TIME_OFFSET_MS}ms")
    except Exception as e:
        log(f"时间校对失败: {e}")


def time_sync_loop():
    """每10分钟校对一次"""
    while True:
        time.sleep(600)
        sync_time()


def exchange_info_loop():
    """每10分钟刷新一次交易对精度缓存"""
    while True:
        time.sleep(600)
        try:
            load_exchange_info()
        except Exception as e:
            log(f"刷新交易规则失败: {e}")


# ==================== 账户初始化 ====================

def load_config():
    global API_KEY, API_SECRET, ORDER_AMOUNT, AUTO_ORDER_AMOUNT, AUTO_TP_SL, TP_PCT, SL_PCT, FORCE_CLOSE_ENABLED
    with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    API_KEY = cfg["api_key"]
    API_SECRET = cfg["api_secret"]
    ORDER_AMOUNT = float(cfg.get("order_amount", 20))
    AUTO_ORDER_AMOUNT = bool(cfg.get("auto_order_amount", False))
    AUTO_TP_SL = bool(cfg.get("auto_tp_sl", False))
    TP_PCT = float(cfg.get("tp_pct", 0.03))
    SL_PCT = float(cfg.get("sl_pct", 0.20))
    FORCE_CLOSE_ENABLED = bool(cfg.get("force_close_enabled", False))
    log(f"配置加载完成 | 每单金额: {ORDER_AMOUNT} USDT | 杠杆: {LEVERAGE}x | 自动下单金额: {'开启' if AUTO_ORDER_AMOUNT else '关闭'} | 自动止盈止损: {'开启' if AUTO_TP_SL else '关闭'} (TP={TP_PCT*100:.1f}% SL={SL_PCT*100:.1f}%) | 30分钟限时平仓: {'开启' if FORCE_CLOSE_ENABLED else '关闭'}")


def load_exchange_info():
    """获取所有 TRADING 交易对，并缓存价格/数量精度 + tickSize/stepSize。
    注意: pricePrecision 是显示精度, 实际下单必须用 tickSize/stepSize 取整,
    否则某些币种(如 1000BONKUSDT pricePrecision=7 但 tickSize=0.0000010=6位)
    会报 -4014 Price not increased by tick size。"""
    global TRADING_SYMBOLS, PRECISION
    data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=15).json()
    TRADING_SYMBOLS = []
    for s in data["symbols"]:
        sym = s["symbol"]
        tick_size = "0.0001"
        step_size = "1"
        for f in s.get("filters", []):
            if f.get("filterType") == "PRICE_FILTER":
                tick_size = f.get("tickSize", "0.0001")
            elif f.get("filterType") == "LOT_SIZE":
                step_size = f.get("stepSize", "1")
        PRECISION[sym] = {
            "pricePrecision": s.get("pricePrecision", 4),
            "quantityPrecision": s.get("quantityPrecision", 0),
            "tickSize": tick_size,
            "stepSize": step_size,
        }
        if s.get("status") == "TRADING":
            TRADING_SYMBOLS.append(sym)
    log(f"交易规则加载完成: TRADING 交易对 {len(TRADING_SYMBOLS)} 个")


def get_max_leverage(symbol):
    """查询该交易对最大可调整杠杆倍数"""
    code, data = signed_request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol})
    try:
        brackets = data[0]["brackets"] if isinstance(data, list) else data["brackets"]
        return max(b["initialLeverage"] for b in brackets)
    except Exception:
        return None


def set_leverage(symbol, leverage):
    code, data = signed_request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage})
    return code == 200, data


def setup_leverage(state):
    """首次启动调整杠杆：所有币种统一用 LEVERAGE 倍（写死 20x）"""
    log(f"开始为 {len(TRADING_SYMBOLS)} 个交易对设置杠杆（{LEVERAGE}x）...")
    results = {}
    fail_count = 0
    for sym in TRADING_SYMBOLS:
        target = LEVERAGE
        ok, data = set_leverage(sym, target)
        if not ok:
            # 设置失败，查询最大可调整倍数后重试
            max_lev = get_max_leverage(sym)
            if max_lev:
                use_lev = min(target, max_lev)
                ok, data = set_leverage(sym, use_lev)
                if ok:
                    target = use_lev
        results[sym] = target if ok else f"failed: {data.get('msg', data)}"
        if not ok:
            fail_count += 1
            log(f"杠杆设置失败 {sym}: {data}")
        time.sleep(0.1)  # 控制请求频率

    state["leverage"] = True
    state["leverage_results"] = results
    log(f"杠杆初始化完成: 成功 {len(results) - fail_count} / 失败 {fail_count}")


def setup_position_mode(state):
    """调整为双向持仓模式"""
    code, data = signed_request("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "true"})
    if code == 200 or data.get("code") == -4059:  # -4059: 无需变更
        log("双向持仓模式: OK")
        state["dual_position"] = True
    else:
        log(f"双向持仓模式设置失败: {data}")


def setup_multi_assets_margin(state):
    """调整为联合保证金模式"""
    code, data = signed_request("POST", "/fapi/v1/multiAssetsMargin", {"multiAssetsMargin": "true"})
    if code == 200 or data.get("code") == -4171:  # -4171: 无需变更
        log("联合保证金模式: OK")
        state["multi_assets_margin"] = True
    else:
        log(f"联合保证金模式设置失败: {data}")


def first_run_setup():
    """首次启动初始化：杠杆 + 双向持仓 + 联合保证金（完成项记录到 init_state.json，重启跳过）"""
    state = {}
    if os.path.exists(INIT_STATE_FILE):
        try:
            with open(INIT_STATE_FILE, "r", encoding="utf-8-sig") as f:
                state = json.load(f)
        except Exception:
            state = {}

    if not state.get("leverage"):
        setup_leverage(state)
    else:
        log("杠杆已初始化过，跳过")

    if not state.get("dual_position"):
        setup_position_mode(state)
    else:
        log("双向持仓模式已初始化过，跳过")

    if not state.get("multi_assets_margin"):
        setup_multi_assets_margin(state)
    else:
        log("联合保证金模式已初始化过，跳过")

    state["updated_at"] = datetime.now().isoformat()
    with open(INIT_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ==================== 条件检测 ====================

def check_margin_ratio():
    """条件2：保证金率 = 维持保证金 / 保证金余额，要求 < 18%。
    顺带缓存保证金余额到 LAST_MARGIN_BALANCE, 供 get_order_amount() 复用, 避免重复查询。"""
    global LAST_MARGIN_BALANCE
    code, data = signed_request("GET", "/fapi/v2/account")
    if code != 200:
        log(f"查询账户失败: {data}")
        return False
    maint = float(data.get("totalMaintMargin", 0))
    balance = float(data.get("totalMarginBalance", 0))
    LAST_MARGIN_BALANCE = balance * 0.36  # 缓存供 get_order_amount() 使用
    if balance <= 0:
        ratio = 0.0
    else:
        ratio = maint / balance * 100
    ok = ratio < 18.0
    log(f"保证金率: {round(ratio, 4)}% (余额 {balance} USDT) -> {'通过' if ok else '拒绝'}")
    return ok


def check_funding_rate(symbol, direction):
    """条件3：LONG 资金费率 < 0.3%，SHORT 资金费率 > -0.3%"""
    try:
        r = requests.get(f"{FAPI}/fapi/v1/premiumIndex?symbol={symbol}", timeout=5).json()
        rate = float(r["lastFundingRate"]) * 100  # 转百分比
    except Exception as e:
        log(f"查询资金费率失败 {symbol}: {e}")
        return False
    if direction == "LONG":
        ok = rate < 0.3
    else:
        ok = rate > -0.3
    log(f"资金费率 {symbol}: {round(rate, 4)}% -> {'通过' if ok else '拒绝'}")
    return ok


def close_position(symbol, position_side, qty=None):
    """市价平掉指定方向持仓。
    qty 有值时用 quantity 方式 (避免 closePosition=true 与 priceMatch 冲突报 -4136);
    qty 为 None 时回退到 closePosition=true + priceMatch=NONE。"""
    close_side = "SELL" if position_side == "LONG" else "BUY"
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "MARKET",
    }
    if qty is not None:
        prec = PRECISION.get(symbol, {"quantityPrecision": 0, "stepSize": "1"})
        params["quantity"] = fmt_tick(qty, prec["stepSize"], prec["quantityPrecision"])
    else:
        params["closePosition"] = "true"
        params["priceMatch"] = "NONE"
    code, order = signed_request("POST", "/fapi/v1/order", params)
    if code != 200:
        log(f"平仓失败 {symbol} {position_side}: {order}")
        return False
    log(f"已市价平仓 {symbol} {position_side} orderId={order.get('orderId')}")
    return True


def place_limit_tp(symbol, direction, entry, qty):
    """在 entry ± 0.5% 挂限价止盈单 (GTC, 等待盈利达0.5%后成交)"""
    prec = PRECISION.get(symbol, {"pricePrecision": 4, "quantityPrecision": 0, "tickSize": "0.0001", "stepSize": "1"})
    pp, qp = prec["pricePrecision"], prec["quantityPrecision"]
    tick, step = prec["tickSize"], prec["stepSize"]

    close_side = "SELL" if direction == "LONG" else "BUY"
    if direction == "LONG":
        tp_price = round_to_tick(entry * (1 + FORCE_CLOSE_TP_PCT), tick)
    else:
        tp_price = round_to_tick(entry * (1 - FORCE_CLOSE_TP_PCT), tick)

    qty_str = fmt_tick(qty, step, qp)
    price_str = fmt_tick(tp_price, tick, pp)

    code, order = signed_request("POST", "/fapi/v1/order", {
        "symbol": symbol,
        "side": close_side,
        "positionSide": direction,
        "type": "LIMIT",
        "timeInForce": "GTC",
        "quantity": qty_str,
        "price": price_str,
    })
    if code == 200:
        log(f"[限时平仓] 限价止盈单已挂 {symbol} {direction} @ {price_str} (距开仓{FORCE_CLOSE_TP_PCT*100:.1f}%) qty={qty_str} orderId={order.get('orderId')}")
        return True
    log(f"[限时平仓] 限价止盈单失败 {symbol} {direction}: {order}")
    return False


def check_no_position(symbol, direction):
    """条件4：持仓检查 + 反方向持仓决策。

    规则:
    - 同方向有持仓 -> 拒绝(已有同向仓位, 不重复开)
    - 反方向有持仓:
        - 盈利 -> 市价平掉反方向持仓后开新仓(反手, 锁定利润)
        - 亏损 -> 不平仓直接开新仓(对冲模式, 保留旧仓等止损)
    - 无持仓 -> 通过
    """
    code, data = signed_request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
    if code != 200:
        log(f"查询持仓失败 {symbol}: {data}")
        return False

    opposite_direction = "SHORT" if direction == "LONG" else "LONG"

    for p in data:
        if p.get("symbol") != symbol:
            continue
        ps = p.get("positionSide")
        amt = abs(float(p.get("positionAmt", 0)))
        if amt <= 0:
            continue

        if ps == direction:
            log(f"已存在 {symbol} {direction} 持仓 -> 拒绝")
            return False
        elif ps == opposite_direction:
            upnl = float(p.get("unRealizedProfit", 0))
            entry = float(p.get("entryPrice", 0))
            mark = float(p.get("markPrice", 0))
            if upnl > 0:
                # 盈利: 平掉反方向旧仓后开新仓(反手)
                log(f"{symbol} 反方向 {opposite_direction} 持仓盈利 (upnl={upnl:.4f} USDT, entry={entry} mark={mark}) -> 市价平仓后开新仓")
                if not close_position(symbol, opposite_direction, amt):
                    return False
                time.sleep(0.5)  # 等待交易所处理完平仓, 仓位清零后再开新仓
            else:
                # 亏损: 不平仓, 直接开新仓(对冲模式), 保留旧仓等止损
                log(f"{symbol} 反方向 {opposite_direction} 持仓亏损 (upnl={upnl:.4f} USDT, entry={entry} mark={mark}) -> 不平仓, 直接开新仓形成对冲")

    log(f"持仓检测 {symbol} {direction}: 通过")
    return True


def check_recent_close(symbol, direction):
    """条件0：3分钟内同方向刚平仓则拒绝 (避免止盈/止损触发后立即重开)。
    直接查询交易所历史成交订单, 实时准确, 无需维护本地状态。

    平仓成交判断: positionSide == direction 且 side 为平仓方向
      - LONG 仓位平仓: side=SELL, positionSide=LONG
      - SHORT 仓位平仓: side=BUY,  positionSide=SHORT
    """
    close_side = "SELL" if direction == "LONG" else "BUY"
    now = now_ms()
    start = now - RECENT_CLOSE_BLOCK_SECONDS * 1000
    code, data = signed_request("GET", "/fapi/v1/userTrades", {
        "symbol": symbol,
        "startTime": start,
        "endTime": now,
        "limit": 100,
    })
    if code != 200:
        log(f"查询历史成交失败 {symbol}: {data} -> 放行(查不到不阻塞开仓)")
        return True
    if not isinstance(data, list):
        log(f"历史成交响应格式异常 {symbol}: {data} -> 放行")
        return True
    for t in data:
        if (t.get("positionSide") == direction
                and t.get("side") == close_side
                and t.get("realizedPnl", "0") != "0"):  # 平仓成交才有已实现盈亏, 开仓为0
            close_time_ms = int(t.get("time", 0))
            elapsed = (now - close_time_ms) / 1000
            log(f"{symbol} {direction} {round(elapsed, 1)}秒前有平仓成交 (realizedPnl={t.get('realizedPnl')}) -> 拒绝")
            return False
    log(f"3分钟内无 {symbol} {direction} 平仓记录 -> 通过")
    return True


def get_order_amount():
    """获取每单下单金额（USDT 名义价值）。

    - AUTO_ORDER_AMOUNT=False: 使用 config.json 的 order_amount (固定金额)
    - AUTO_ORDER_AMOUNT=True: 每单名义价值 = 保证金余额
      例: 余额=120 USDT -> 每单下单 120 USDT 名义价值
      (配合 leverage=20x 实际占用保证金 = 120/20 = 6 USDT, 隐含满仓可持 20 单)
    """
    if not AUTO_ORDER_AMOUNT:
        return ORDER_AMOUNT
    if LAST_MARGIN_BALANCE <= 0:
        log("⚠ 自动下单金额开启但保证金余额未查询到, 回退到 ORDER_AMOUNT")
        return ORDER_AMOUNT
    log(f"自动计算下单金额: 余额 {LAST_MARGIN_BALANCE:.2f} USDT")
    return LAST_MARGIN_BALANCE


# ==================== 下单 ====================

def fmt(val, precision):
    return f"{val:.{precision}f}"


def round_to_tick(val, tick_str):
    """将价格/数量四舍五入到 tickSize/stepSize 的整数倍, 满足币安过滤器。
    用 Decimal 避免浮点误差 (否则 0.0019364 / 0.0000010 可能得 1936.3999...)"""
    from decimal import Decimal, ROUND_HALF_EVEN
    try:
        d_val = Decimal(str(val))
        d_tick = Decimal(str(tick_str))
        if d_tick <= 0:
            return val
        n = (d_val / d_tick).to_integral_value(rounding=ROUND_HALF_EVEN)
        return float(n * d_tick)
    except Exception:
        return val


def fmt_tick(val, tick_str, precision):
    """先用 tickSize/stepSize 取整, 再按精度格式化为字符串。下单参数必用此函数。"""
    return fmt(round_to_tick(val, tick_str), precision)


def place_orders(symbol, direction, ref_price, tp_pct, sl_pct):
    """市价开仓 + 移动止盈单 + 止损单（双向持仓模式）"""
    prec = PRECISION.get(symbol, {"pricePrecision": 4, "quantityPrecision": 0, "tickSize": "0.0001", "stepSize": "1"})
    pp, qp = prec["pricePrecision"], prec["quantityPrecision"]
    tick, step = prec["tickSize"], prec["stepSize"]  # 实际下单必须用 tickSize/stepSize 取整

    order_amount = get_order_amount()
    qty = order_amount / ref_price
    qty_str = fmt_tick(qty, step, qp)
    if float(qty_str) <= 0:
        log(f"{symbol} 数量精度化后为0，跳过（金额太小: {order_amount} USDT / {ref_price}）")
        return False

    open_side = "BUY" if direction == "LONG" else "SELL"
    close_side = "SELL" if direction == "LONG" else "BUY"

    # 1. 市价开仓
    code, order = signed_request("POST", "/fapi/v1/order", {
        "symbol": symbol,
        "side": open_side,
        "positionSide": direction,
        "type": "MARKET",
        "quantity": qty_str,
    })
    if code != 200:
        log(f"开仓失败 {symbol} {direction}: {order}")
        return False
    log(f"开仓成功 {symbol} {direction} qty={qty_str} orderId={order.get('orderId')}")

    # 查询实际开仓均价（下单即时响应不含成交价，需要查询订单/持仓）
    entry = ref_price
    try:
        time.sleep(0.5)
        code2, od = signed_request("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": order["orderId"]})
        if code2 == 200 and float(od.get("avgPrice", 0)) > 0:
            entry = float(od["avgPrice"])
    except Exception:
        pass
    log(f"{symbol} 开仓均价: {entry}")

    # 2. 移动止盈单：激活价 = tp_pct + ACTIVATION_BUFFER(0.2%), 回调 TRAILING_CALLBACK(0.5%)
    #    激活价预留 buffer 抵消部分回调, 最差情况(刚激活就回撤)平仓价 ≈ entry × (1 ± (tp_pct - 0.3%))
    # 注：条件单已迁移至 Algo 服务（2025-12-09 起），须使用 /fapi/v1/algoOrder，否则报 -4120
    if direction == "LONG":
        activation = round_to_tick(entry * (1 + tp_pct + ACTIVATION_BUFFER), tick)
    else:
        activation = round_to_tick(entry * (1 - tp_pct - ACTIVATION_BUFFER), tick)
    callback_rate_str = f"{TRAILING_CALLBACK * 100:g}"  # 0.005 -> "0.5"
    code, tp = signed_request("POST", "/fapi/v1/algoOrder", {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": close_side,
        "positionSide": direction,
        "type": "TRAILING_STOP_MARKET",
        "quantity": qty_str,
        "activatePrice": fmt_tick(activation, tick, pp),  # Algo 接口参数名为 activatePrice（非旧接口的 activationPrice）
        "callbackRate": callback_rate_str,
        "workingType": "MARK_PRICE",
    })
    if code == 200:
        real_act = tp.get("activatePrice")
        log(f"移动止盈单已挂 {symbol} 激活价={real_act}(期望{activation}, 距开仓{tp_pct*100+ACTIVATION_BUFFER*100:g}%) 回调={callback_rate_str}% algoId={tp.get('algoId', tp.get('orderId'))}")
    else:
        log(f"移动止盈单失败 {symbol}: {tp}")

    # 3. 限价止损单 (STOP): 触发后挂限价单, 节省手续费 (maker 0.02% vs taker 0.05%)
    #    stopPrice = entry × (1 ∓ sl_pct)  触发价, 与 train.py 一致
    #    price     = stopPrice × (1 ∓ SLIPPAGE_BUFFER)  限价, 预留 0.1% buffer 确保成交
    #    注意: STOP 不支持 closePosition, 必须显式传 quantity
    #          LONG 止损是卖出, 限价 < 触发价 (愿以更低价格卖出, 确保成交)
    #          SHORT 止损是买入, 限价 > 触发价 (愿以更高价格买入, 确保成交)
    if direction == "LONG":
        stop_price = round_to_tick(entry * (1 - sl_pct), tick)
        limit_price = round_to_tick(stop_price * (1 - SLIPPAGE_BUFFER), tick)
    else:
        stop_price = round_to_tick(entry * (1 + sl_pct), tick)
        limit_price = round_to_tick(stop_price * (1 + SLIPPAGE_BUFFER), tick)
    code, sl = signed_request("POST", "/fapi/v1/algoOrder", {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": close_side,
        "positionSide": direction,
        "type": "STOP",                            # 限价止损 (algoOrder 接口下 STOP = STOP_LOSS_LIMIT)
        "timeInForce": "GTC",                      # 挂单直到成交或撤销
        "quantity": qty_str,                       # 必须指定数量 (STOP 不支持 closePosition)
        "price": fmt_tick(limit_price, tick, pp),  # 限价: 触发后挂出的限价单价格
        "triggerPrice": fmt_tick(stop_price, tick, pp),  # 触发价 (Algo 接口用 triggerPrice, 旧 /fapi/v1/order 用 stopPrice)
        "workingType": "MARK_PRICE",
    })
    if code == 200:
        log(f"限价止损单已挂 {symbol} 触发价={stop_price} 限价={limit_price} (buffer {SLIPPAGE_BUFFER*100:g}%) qty={qty_str} algoId={sl.get('algoId', sl.get('orderId'))}")
    else:
        log(f"限价止损单失败 {symbol}: {sl}")

    # 4. 登记到限时平仓监控 (30分钟后检查)
    if FORCE_CLOSE_ENABLED:
        key = f"{symbol}_{direction}"
        _pending_positions[key] = {
            "symbol": symbol,
            "direction": direction,
            "entry_price": entry,
            "entry_time": time.time(),
        }
        log(f"[限时平仓] 已登记 {key} entry={entry} (30分钟后检查)")

    return True


# ==================== 信号处理 ====================

def handle_signal(sig):
    # ---- 入口字段校验:缺任一必填字段直接拒绝,避免默认值掩盖参数错误 ----
    # mom/vol_ratio 不在校验列表 (receiver 不使用这两个字段)
    # AUTO_TP_SL=True 时用信号的 TP/SL, 信号必须含 TP_PCT/SL_PCT;
    # AUTO_TP_SL=False 时用 config 的 TP/SL, 信号中可缺失
    required = ["symbol", "direction", "price", "push_time"]
    if AUTO_TP_SL:
        required += ["TP_PCT", "SL_PCT"]
    missing = [k for k in required if k not in sig]
    if missing:
        log(f"⚠ 信号字段缺失 {missing}, 拒绝开仓: {sig}")
        return {"ok": False, "reason": f"missing fields: {missing}"}

    # 字段已确认存在, 不再需要默认值 (避免漏推时静默用 0.05/0.025 等错误参数开仓)
    symbol = sig["symbol"]
    direction = sig["direction"]
    price = float(sig["price"])
    push_time = float(sig["push_time"])
    # 止盈/止损比例: AUTO_TP_SL=True 用信号的, 否则用 config 的
    if AUTO_TP_SL:
        tp_pct = float(sig["TP_PCT"])
        sl_pct = float(sig["SL_PCT"])
        log(f"自动止盈止损模式: 使用信号 TP={tp_pct*100:.1f}% SL={sl_pct*100:.1f}%")
    else:
        tp_pct = TP_PCT
        sl_pct = SL_PCT
        log(f"固定止盈止损模式: 使用配置 TP={tp_pct*100:.1f}% SL={sl_pct*100:.1f}%")

    if direction not in ("LONG", "SHORT") or not symbol or price <= 0:
        return {"ok": False, "reason": "参数无效"}
    if tp_pct <= 0 or sl_pct <= 0:
        return {"ok": False, "reason": "止盈/止损比例无效"}
    if symbol not in PRECISION:
        return {"ok": False, "reason": "未知交易对"}

    log(f"收到信号: {symbol} {direction} @ {price} | 止盈={tp_pct*100:.1f}% 止损={sl_pct*100:.1f}%")

    # 条件0：3分钟内同方向刚平仓则拒绝 (查交易所历史成交, 实时准确)
    if not check_recent_close(symbol, direction):
        return {"ok": False, "reason": f"{symbol} {direction} 3分钟内刚平仓"}

    # 条件1：push_time 与当前时间相差 < 5 秒
    delay = time.time() - push_time
    if abs(delay) >= 5:
        log(f"信号延迟 {round(delay, 2)}s >= 5s -> 拒绝")
        return {"ok": False, "reason": f"信号延迟{round(delay, 2)}s"}
    log(f"信号延迟: {round(delay, 2)}s -> 通过")

    # 条件2：保证金率 < 12%
    if not check_margin_ratio():
        return {"ok": False, "reason": "保证金率不满足"}

    # 条件3：资金费率
    if not check_funding_rate(symbol, direction):
        return {"ok": False, "reason": "资金费率不满足"}

    # 条件4：无同方向持仓（放最后，节约API请求权重）
    if not check_no_position(symbol, direction):
        return {"ok": False, "reason": "已有同方向持仓"}

    # 开仓（加锁避免并发信号重复开仓）
    with open_lock:
        ok = place_orders(symbol, direction, price, tp_pct, sl_pct)
    return {"ok": ok, "reason": "开仓完成" if ok else "开仓失败"}


# ==================== HTTP 服务 ====================

class SignalHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt_, *args):
        pass  # 关闭默认访问日志

    def _respond(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/signal":
            self._respond(404, {"ok": False, "reason": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            sig = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self._respond(400, {"ok": False, "reason": f"JSON解析失败: {e}"})
            return
        try:
            result = handle_signal(sig)
            self._respond(200, result)
        except Exception as e:
            log(f"处理信号异常: {e}")
            self._respond(500, {"ok": False, "reason": str(e)})


# ==================== 30分钟限时平仓 ====================

def scan_existing_positions():
    """启动时扫描已有持仓并登记到限时平仓监控 (用 positionRisk.updateTime 作为入场时间)"""
    code, data = signed_request("GET", "/fapi/v3/positionRisk", {})
    if code != 200:
        log(f"[限时平仓] 启动扫描持仓失败: {data}")
        return

    count = 0
    for p in data:
        amt = abs(float(p.get("positionAmt", 0)))
        if amt <= 0:
            continue
        symbol = p.get("symbol")
        direction = p.get("positionSide")
        entry = float(p.get("entryPrice", 0))
        update_ms = int(p.get("updateTime", 0))
        entry_time = update_ms / 1000.0 if update_ms else time.time()

        key = f"{symbol}_{direction}"
        _pending_positions[key] = {
            "symbol": symbol,
            "direction": direction,
            "entry_price": entry,
            "entry_time": entry_time,
        }
        count += 1
        elapsed = (time.time() - entry_time) / 60.0
        log(f"[限时平仓] 已登记已有持仓 {key} entry={entry} 已持仓{elapsed:.0f}分钟")

    if count:
        log(f"[限时平仓] 启动扫描完成, 共登记 {count} 个持仓")


def force_close_monitor_loop():
    """每 CHECK_INTERVAL 秒检查持仓是否满30分钟。
    满30分钟后:
    - 盈利 ≥ 0.5% → 撤销移动止盈单, 市价平仓
    - 盈利 < 0.5% → 撤销移动止盈单, 挂 entry ± 0.5% 限价止盈单 (等待盈利达0.5%再平)
    止损单始终保持有效。"""
    while True:
        time.sleep(FORCE_CLOSE_CHECK_INTERVAL)
        if not _pending_positions:
            continue

        snapshot = dict(_pending_positions)
        for key, info in snapshot.items():
            now = time.time()
            elapsed_min = (now - info["entry_time"]) / 60.0
            if elapsed_min < FORCE_CLOSE_MINUTES:
                continue

            symbol = info["symbol"]
            direction = info["direction"]
            entry = info["entry_price"]

            # 查持仓是否还在 (可能已被止盈/止损平掉)
            code, pos_data = signed_request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
            if code != 200:
                continue

            still_holding = False
            mark_price = 0.0
            qty = 0.0
            for p in pos_data:
                if p.get("symbol") == symbol and p.get("positionSide") == direction:
                    amt = abs(float(p.get("positionAmt", 0)))
                    if amt > 0:
                        still_holding = True
                        mark_price = float(p.get("markPrice", 0))
                        qty = amt
                    break

            if not still_holding or mark_price <= 0:
                _pending_positions.pop(key, None)
                continue

            # 计算盈利
            if direction == "LONG":
                profit_pct = (mark_price - entry) / entry
            else:
                profit_pct = (entry - mark_price) / entry

            # 从监控中移除 (只处理一次)
            _pending_positions.pop(key, None)

            with open_lock:
                # 统一挂 entry ± 0.5% 限价止盈单:
                # 盈利 ≥ 0.5% → 限价单 marketable, 立即成交
                # 盈利 < 0.5% → 等待价格回到 0.5% 再成交
                place_limit_tp(symbol, direction, entry, qty)
                log(f"[限时平仓] {key} 第{elapsed_min:.0f}分钟 盈利{profit_pct*100:.2f}% → 挂0.5%限价止盈单")


# ==================== 孤儿挂单清理 ====================

def cleanup_orphan_algo_orders():
    """撤销没有对应持仓的条件挂单（如止损触发平仓后残留的移动止盈单，反之亦然）"""
    # 1. 当前所有持仓 (symbol, positionSide)
    code, data = signed_request("GET", "/fapi/v3/positionRisk", {})
    if code != 200:
        log(f"[清理] 查询持仓失败: {data}")
        return
    held = {(p["symbol"], p["positionSide"]) for p in data if abs(float(p.get("positionAmt", 0))) > 0}

    # 2. 当前所有条件挂单
    code, orders = signed_request("GET", "/fapi/v1/openAlgoOrders", {})
    if code != 200:
        log(f"[清理] 查询条件挂单失败: {orders}")
        return
    order_list = orders.get("orders", orders) if isinstance(orders, dict) else orders
    if not isinstance(order_list, list):
        log(f"[清理] 条件挂单响应格式异常: {orders}")
        return

    # 3. 撤销没有对应持仓的挂单
    for o in order_list:
        key = (o.get("symbol"), o.get("positionSide"))
        if key not in held:
            code, res = signed_request("DELETE", "/fapi/v1/algoOrder", {
                "symbol": o["symbol"],
                "algoId": o["algoId"],
            })
            if code == 200:
                log(f"[清理] 已撤销孤儿挂单 {o['symbol']} {o.get('positionSide')} {o.get('orderType')} algoId={o['algoId']}")
            else:
                log(f"[清理] 撤单失败 {o['symbol']} algoId={o['algoId']}: {res}")


def cleanup_loop():
    """每60秒清理一次孤儿条件挂单（与开仓共用锁，避免开仓瞬间的新挂单被误判）"""
    while True:
        time.sleep(60)
        try:
            with open_lock:
                cleanup_orphan_algo_orders()
        except Exception as e:
            log(f"[清理] 异常: {e}")


# ==================== MAIN ====================

def main():
    log("=" * 60)
    log("接收端启动")
    log("=" * 60)

    # 一：初始化账户
    load_config()
    sync_time()
    load_exchange_info()
    first_run_setup()

    # 每10分钟校对一次时间
    threading.Thread(target=time_sync_loop, daemon=True).start()
    # 每10分钟刷新一次交易规则（精度、交易对列表）
    threading.Thread(target=exchange_info_loop, daemon=True).start()
    # 每60秒清理孤儿条件挂单
    threading.Thread(target=cleanup_loop, daemon=True).start()
    # 30分钟限时平仓监控
    if FORCE_CLOSE_ENABLED:
        scan_existing_positions()
        threading.Thread(target=force_close_monitor_loop, daemon=True).start()
        log("30分钟限时平仓监控已启动")
    else:
        log("30分钟限时平仓监控已关闭 (仅使用tp_pct/sl_pct)")

    server = ThreadingHTTPServer(("0.0.0.0", PORT), SignalHandler)
    log(f"HTTP 服务已启动，监听端口 {PORT}，等待信号 POST /signal ...")
    server.serve_forever()


if __name__ == "__main__":
    main()
