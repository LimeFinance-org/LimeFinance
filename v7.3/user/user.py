# -*- coding: utf-8 -*-
"""
接收端（端口 18888） - 动量延续策略 (入场与 f3_live_monitor.py 一致, 出场自定义):
1. 初始化账户：读取 config.json、校对币安服务器时间（每10分钟）、
   首次启动调整杠杆倍数、缓存精度、设置双向持仓、联合保证金模式。
2. 接收推送端(动量策略版)信号 POST /signal，校验4个条件（信号延迟/保证金率/资金费率/亏损阈值）后市价开仓。
   每个信号独立开仓（允许同币种+同方向多仓），每单金额 = 交易所最小名义价值(minNotional)。
   开仓时同时挂两个币安条件单: STOP_MARKET 8%硬止损 + TRAILING_STOP_MARKET (盈利≥1%激活, 回撤0.5%平仓)。
   虚拟仓位记录 entry_px/entry_ts/qty/sl_algo_id/trail_algo_id。
3. 出场检查 (exit_check_loop, 每30秒轮询K线, 接收端自定义规则):
   - 币安 SL 单 8%: 全程兜底防闪崩即时触发 (STOP_MARKET条件单, 开仓即挂)
   - 币安移动止盈: 盈利≥1%激活, 回撤0.5%平仓 (TRAILING_STOP_MARKET条件单, 开仓即挂, 实时追踪)
   - held >= HOLD_N(720根=12小时): 强制市价平仓 + 撤销所有条件单 (检测式兜底)
   - SL/移动止盈条件单被币安触发时: 检测 algoId 消失 → 移除虚拟仓位

策略源: c:\\Users\\baby\\Desktop\\LimeFinance\\v7.3\\f3_live_monitor.py
出场规则: 全部由币安条件单实时触发 (无20分钟限制, 无检测延迟), HOLD为检测式兜底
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
LOG_FILE = os.path.join(BASE_DIR, "user.log")
VIRTUAL_POSITIONS_FILE = os.path.join(BASE_DIR, "virtual_positions.json")

FAPI = "https://fapi.binance.com"
PORT = 18888

# ---- 全局状态 ----
API_KEY = ""
API_SECRET = ""
ORDER_AMOUNT = 20.0          # 每单下单金额（USDT 名义价值），auto_order_amount=false 时使用
AUTO_ORDER_AMOUNT = True     # true=每单用交易所最小名义值(minNotional), false=用 order_amount 固定金额
LEVERAGE = 20               # 杠杆倍数 (写死, 所有币种统一)
LAST_MARGIN_BALANCE = 0.0    # 最近一次查询的保证金余额（check_margin_ratio 缓存）
# ---- 出场参数 (接收端自定义, 与 f3_live_monitor 严格一致) ----
# 开仓即挂两个币安条件单, 无20分钟限制, 全部由币安实时触发:
# 1. STOP_MARKET 8% 硬止损 (防闪崩, 全程兜底)
# 2. TRAILING_STOP_MARKET 盈利≥1%激活, 回撤0.5%平仓 (移动止盈)
SL_PCT = 0.08                # 硬止损 8% (STOP_MARKET条件单, 开仓即挂)
TRAIL_ACTIVATE = 0.01        # 移动止盈激活门槛: 盈利≥1% (TRAILING_STOP_MARKET activationPrice)
TRAIL_CALLBACK = 0.005       # 移动止盈回撤比例 0.5% (TRAILING_STOP_MARKET callbackRatio)
SLIPPAGE = 0.001             # 出场滑点
HOLD_N = 720                 # 兜底强平根数 (720根1m=12小时, 检测式)
COOLDOWN = 3                 # 出场后冷却根数 (推送端 SIGNAL_COOLDOWN=180s 对应)
LOSS_THRESHOLD = 0.02        # 亏损补仓阈值: 同币种同方向有持仓时, 新价格需比上次开仓价亏损≥2%才再次开仓
                            # 做多: price ≤ last × (1-2%); 做空: price ≥ last × (1+2%)
TIME_OFFSET_MS = 0           # 币安服务器时间 - 本地时间（毫秒）
PRECISION = {}               # symbol -> {"pricePrecision", "quantityPrecision", "tickSize", "stepSize", "minNotional"}
TRADING_SYMBOLS = []         # status=TRADING 的交易对列表

# ---- 虚拟仓位跟踪 ----
# 每个信号独立开仓, 交易所只维护一个合并仓位, 本地跟踪每个"虚拟仓位"的出场判定
# 结构: [{symbol, direction, entry_px, entry_ts, qty, sl_algo_id, open_time}]
#   entry_px:  实际成交均价 (用于计算止损价)
#   entry_ts:  信号K线时间戳 (用于计算 held 根数, 与 f3_live_monitor 一致)
#   sl_algo_id: 币安 SL 止损单 algoId (8% 硬止损, 防闪崩即时触发)
#   peak:      持仓期极值 (运行时从 K线逐根更新, 不持久化; 重启后从 entry_ts 重新计算)
VIRTUAL_POSITIONS = []

open_lock = threading.Lock() # 防止并发开仓 + 清理

# ---- 亏损补仓跟踪 ----
# key = f"{symbol}_{direction}", value = 上次开仓的推送价格
# 同币种同方向有持仓时, 新信号价格需比上次亏损≥LOSS_THRESHOLD 才再次开仓
last_open_price = {}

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
    global API_KEY, API_SECRET, ORDER_AMOUNT, AUTO_ORDER_AMOUNT, SL_PCT
    with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    API_KEY = cfg["api_key"]
    API_SECRET = cfg["api_secret"]
    ORDER_AMOUNT = float(cfg.get("order_amount", 20))
    AUTO_ORDER_AMOUNT = bool(cfg.get("auto_order_amount", True))
    SL_PCT = float(cfg.get("sl_pct", 0.08))
    amount_desc = "交易所最小名义值(minNotional)" if AUTO_ORDER_AMOUNT else f"{ORDER_AMOUNT} USDT(固定)"
    log(f"配置加载完成 | 每单金额: {amount_desc} | 杠杆: {LEVERAGE}x | "
        f"出场: 硬SL={SL_PCT*100:.0f}% 移动止盈激活{TRAIL_ACTIVATE*100:.0f}%回撤{TRAIL_CALLBACK*100:.1f}% 强平{HOLD_N}根")


def load_exchange_info():
    """获取所有 TRADING 交易对，并缓存价格/数量精度 + tickSize/stepSize + minNotional。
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
        min_notional = 5.0
        for f in s.get("filters", []):
            if f.get("filterType") == "PRICE_FILTER":
                tick_size = f.get("tickSize", "0.0001")
            elif f.get("filterType") == "LOT_SIZE":
                step_size = f.get("stepSize", "1")
            elif f.get("filterType") == "MIN_NOTIONAL":
                min_notional = float(f.get("notional", 5.0))
        PRECISION[sym] = {
            "pricePrecision": s.get("pricePrecision", 4),
            "quantityPrecision": s.get("quantityPrecision", 0),
            "tickSize": tick_size,
            "stepSize": step_size,
            "minNotional": min_notional,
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
    """条件2：保证金率 = 维持保证金 / 保证金余额，要求 < 18%。"""
    global LAST_MARGIN_BALANCE
    code, data = signed_request("GET", "/fapi/v2/account")
    if code != 200:
        log(f"查询账户失败: {data}")
        return False
    maint = float(data.get("totalMaintMargin", 0))
    balance = float(data.get("totalMarginBalance", 0))
    LAST_MARGIN_BALANCE = balance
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


def check_loss_threshold(symbol, direction, price):
    """条件4: 亏损补仓检查。
    同币种同方向有持仓时, 新信号价格需比上次开仓价亏损≥LOSS_THRESHOLD(2%)才再次开仓:
      LONG  → price ≤ last_open_price × (1 - 2%)  (价格下跌≥2%才加多)
      SHORT → price ≥ last_open_price × (1 + 2%)  (价格上涨≥2%才加空)
    无持仓则直接通过。"""
    code, data = signed_request("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
    if code != 200:
        log(f"亏损阈值检查 {symbol} {direction}: 查询持仓失败 {data} -> 放行")
        return True

    has_position = False
    entry_price = 0.0
    for p in data:
        if p.get("symbol") != symbol:
            continue
        if p.get("positionSide") == direction and abs(float(p.get("positionAmt", 0))) > 0:
            has_position = True
            entry_price = float(p.get("entryPrice", 0))
            break

    if not has_position:
        log(f"亏损阈值检查 {symbol} {direction}: 无持仓 -> 通过")
        return True

    key = f"{symbol}_{direction}"
    last_price = last_open_price.get(key)
    if last_price is None or last_price <= 0:
        # 无记录时用持仓均价作为基准 (程序重启后 fallback)
        if entry_price > 0:
            last_price = entry_price
            log(f"亏损阈值检查 {symbol} {direction}: 无记录, 用持仓均价 {entry_price} 作为基准")
        else:
            log(f"亏损阈值检查 {symbol} {direction}: 有持仓但无基准价 -> 通过")
            return True

    if direction == "LONG":
        threshold = last_price * (1 - LOSS_THRESHOLD)
        ok = price <= threshold
        log(f"亏损阈值检查 {symbol} {direction}: 当前 {price} vs 上次 {last_price} (需≤{threshold:.10g}) -> {'通过' if ok else '拒绝(亏损不足2%)'}")
    else:  # SHORT
        threshold = last_price * (1 + LOSS_THRESHOLD)
        ok = price >= threshold
        log(f"亏损阈值检查 {symbol} {direction}: 当前 {price} vs 上次 {last_price} (需≥{threshold:.10g}) -> {'通过' if ok else '拒绝(亏损不足2%)'}")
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


def get_order_amount(symbol):
    """获取每单下单金额（USDT 名义价值）。
    - AUTO_ORDER_AMOUNT=True: 使用交易所最小名义价值 (minNotional), 每单只开最小金额
    - AUTO_ORDER_AMOUNT=False: 使用 config.json 的 order_amount (固定金额)"""
    if not AUTO_ORDER_AMOUNT:
        return ORDER_AMOUNT
    prec = PRECISION.get(symbol, {})
    min_notional = prec.get("minNotional", 5.0)
    return max(min_notional, 5.0) + 1.0  # MIN_NOTIONAL + 1 USDT


# ==================== 虚拟仓位跟踪 ====================

def load_virtual_positions():
    """从 JSON 文件加载虚拟仓位列表 (程序重启后恢复跟踪)。
    兼容旧格式 (entry/tp_algo_id/sl_algo_id) -> 新格式 (entry_px/entry_ts)。"""
    global VIRTUAL_POSITIONS
    if os.path.exists(VIRTUAL_POSITIONS_FILE):
        try:
            with open(VIRTUAL_POSITIONS_FILE, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            # 兼容旧格式: entry -> entry_px, 用 open_time 推算 entry_ts
            migrated = []
            for vp in raw:
                if "entry_px" not in vp and "entry" in vp:
                    vp["entry_px"] = vp.pop("entry")
                if "entry_ts" not in vp:
                    # 旧格式没有 entry_ts, 用 open_time 转换
                    try:
                        dt = datetime.fromisoformat(vp.get("open_time", ""))
                        vp["entry_ts"] = int(dt.timestamp() * 1000)
                    except Exception:
                        vp["entry_ts"] = int(time.time() * 1000)
                vp.pop("tp_algo_id", None)  # 旧版 TP 单已不再使用
                # 保留 sl_algo_id (旧版 SL 单可能还挂在币安)
                migrated.append(vp)
            VIRTUAL_POSITIONS = migrated
            if migrated:
                save_virtual_positions()  # 保存迁移后的格式
            log(f"虚拟仓位加载完成: {len(VIRTUAL_POSITIONS)} 个")
        except Exception as e:
            log(f"虚拟仓位加载失败: {e}, 从空列表开始")
            VIRTUAL_POSITIONS = []
    else:
        VIRTUAL_POSITIONS = []


def save_virtual_positions():
    """保存虚拟仓位列表到 JSON 文件"""
    try:
        with open(VIRTUAL_POSITIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(VIRTUAL_POSITIONS, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"虚拟仓位保存失败: {e}")


def add_virtual_position(symbol, direction, entry_px, entry_ts, qty_str, sl_algo_id="", trail_algo_id=""):
    """记录一个新的虚拟仓位 (开仓后调用)。
    entry_px: 实际成交均价 (用于计算止损价)
    entry_ts: 信号K线时间戳ms (用于计算 held 根数, 与 f3_live_monitor 一致)
    sl_algo_id: 币安 SL 止损单 algoId (8%硬止损, 防闪崩即时触发)
    trail_algo_id: 币安 TRAILING_STOP_MARKET 移动止盈 algoId (开仓即挂, 盈利≥1%激活)"""
    vp = {
        "symbol": symbol,
        "direction": direction,
        "entry_px": entry_px,
        "entry_ts": entry_ts,
        "qty": qty_str,
        "sl_algo_id": str(sl_algo_id) if sl_algo_id else "",
        "trail_algo_id": str(trail_algo_id) if trail_algo_id else "",
        "open_time": datetime.now().isoformat(),
    }
    VIRTUAL_POSITIONS.append(vp)
    save_virtual_positions()
    log(f"虚拟仓位记录: {symbol} {direction} entry_px={entry_px} entry_ts={entry_ts} qty={qty_str} (总计 {len(VIRTUAL_POSITIONS)} 个)")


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


def place_orders(symbol, direction, ref_price, bar_ts):
    """市价开仓 + 同时挂两个币安条件单 (双向持仓模式):
    1. STOP_MARKET 8% 硬止损 (防闪崩, 全程兜底)
    2. TRAILING_STOP_MARKET 盈利≥1%激活, 回撤0.5%平仓 (移动止盈)
    HOLD(720根=12小时)由 exit_check_loop 检测式兜底。"""
    prec = PRECISION.get(symbol, {"pricePrecision": 4, "quantityPrecision": 0, "tickSize": "0.0001", "stepSize": "1", "minNotional": 5.0})
    pp, qp = prec["pricePrecision"], prec["quantityPrecision"]
    tick, step = prec["tickSize"], prec["stepSize"]

    order_amount = get_order_amount(symbol)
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

    # 查询实际开仓均价（下单即时响应不含成交价，需要查询订单）
    entry_px = ref_price
    try:
        time.sleep(0.5)
        code2, od = signed_request("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": order["orderId"]})
        if code2 == 200 and float(od.get("avgPrice", 0)) > 0:
            entry_px = float(od["avgPrice"])
    except Exception:
        pass
    log(f"{symbol} 开仓均价: {entry_px} (信号K线bar_ts={bar_ts})")

    # 2. 挂 STOP_MARKET 硬止损单 (8%, 防闪崩即时触发)
    if direction == "LONG":
        stop_price = round_to_tick(entry_px * (1 - SL_PCT), tick)
    else:
        stop_price = round_to_tick(entry_px * (1 + SL_PCT), tick)
    sl_algo_id = ""
    code, sl = signed_request("POST", "/fapi/v1/algoOrder", {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": close_side,
        "positionSide": direction,
        "type": "STOP_MARKET",
        "quantity": qty_str,
        "triggerPrice": fmt_tick(stop_price, tick, pp),
        "workingType": "MARK_PRICE",
    })
    if code == 200:
        sl_algo_id = str(sl.get("algoId", sl.get("orderId", "")))
        log(f"止损单已挂 {symbol} 触发价={stop_price} qty={qty_str} algoId={sl_algo_id}")
    else:
        log(f"止损单失败 {symbol}: {sl}")

    # 3. 挂 TRAILING_STOP_MARKET 移动止盈单 (盈利≥1%激活, 回撤0.5%平仓)
    trail_algo_id = place_trailing_stop_market(symbol, direction, entry_px, qty_str)

    # 4. 记录虚拟仓位 (HOLD由exit_check_loop检测式兜底)
    add_virtual_position(symbol, direction, entry_px, bar_ts, qty_str, sl_algo_id, trail_algo_id)

    return True


# ==================== 信号处理 ====================

def handle_signal(sig):
    # ---- 入口字段校验: 缺任一必填字段直接拒绝, 避免默认值掩盖参数错误 ----
    # 推送端 (push.py 动量版) 始终发送: symbol/direction/price/push_time + 辅助字段
    # (roc30/vol_ratio/bar_ts)
    # receiver 核心只需前 4 个; 辅助字段仅用于日志展示, 不参与开仓决策。
    # 出场: 开仓即挂币安 STOP_MARKET SL 8% (防闪崩), 移动止损/强平由 exit_check_loop
    # 每30秒轮询K线判定 (与 f3_live_monitor check_exit_at 严格一致)。
    required = ["symbol", "direction", "price", "push_time"]
    missing = [k for k in required if k not in sig]
    if missing:
        log(f"⚠ 信号字段缺失 {missing}, 拒绝开仓: {sig}")
        return {"ok": False, "reason": f"missing fields: {missing}"}

    symbol = sig["symbol"]
    direction = sig["direction"]
    try:
        price = float(sig["price"])
        push_time = float(sig["push_time"])
    except (TypeError, ValueError) as e:
        return {"ok": False, "reason": f"price/push_time 类型无效: {e}"}

    # 辅助字段 (推送端总会发送, 此处仅展示用, 缺失也不阻塞)
    roc30       = sig.get("roc30")
    vol_ratio   = sig.get("vol_ratio")
    bar_ts      = sig.get("bar_ts")

    if direction not in ("LONG", "SHORT") or not symbol or price <= 0:
        return {"ok": False, "reason": "参数无效"}
    if symbol not in PRECISION:
        return {"ok": False, "reason": "未知交易对"}

    # 收到信号日志: 主字段 + 辅助字段 (与 push 推送字段对齐)
    def _fmt(v, suffix=""):
        return f"{v}{suffix}" if v is not None else "-"
    log(f"收到信号: {symbol} {direction} @ {price} | "
        f"ROC30={_fmt(roc30, '%')} 量比={_fmt(vol_ratio, 'x')} bar_ts={_fmt(bar_ts)}")

    # 条件1：push_time 与当前时间相差 < 10 秒
    delay = time.time() - push_time
    if abs(delay) >= 10:
        log(f"信号延迟 {round(delay, 2)}s >= 10s -> 拒绝")
        return {"ok": False, "reason": f"信号延迟{round(delay, 2)}s"}
    log(f"信号延迟: {round(delay, 2)}s -> 通过")

    # 条件2：保证金率 < 18%
    if not check_margin_ratio():
        return {"ok": False, "reason": "保证金率不满足"}

    # 条件3：资金费率
    if not check_funding_rate(symbol, direction):
        return {"ok": False, "reason": "资金费率不满足"}

    # 条件4: 亏损补仓阈值 (有持仓时, 新价格需比上次开仓价亏损≥2%才再次开仓)
    if not check_loss_threshold(symbol, direction, price):
        return {"ok": False, "reason": "亏损阈值不满足"}

    # 每个信号独立开仓, 不检查已有持仓 (允许同币种+同方向多仓)
    # 出场由 exit_check_loop 轮询K线判定 (与 f3_live_monitor check_exit_at 严格一致)
    # bar_ts 缺失时用当前时间 (信号K线时间, 用于计算 held 根数)
    sig_entry_ts = int(bar_ts) if bar_ts else int(time.time() * 1000)
    with open_lock:
        ok = place_orders(symbol, direction, price, sig_entry_ts)
        if ok:
            last_open_price[f"{symbol}_{direction}"] = price  # 更新上次开仓价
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


# ==================== Algo 挂单工具 (SL 止损单) ====================

def cancel_algo_order(symbol, algo_id):
    """撤销单个 Algo 挂单"""
    if not algo_id:
        return
    code, res = signed_request("DELETE", "/fapi/v1/algoOrder", {
        "symbol": symbol,
        "algoId": algo_id,
    })
    if code == 200:
        log(f"[清理] 已撤销 algoId={algo_id} {symbol}")
    else:
        log(f"[清理] 撤单失败 {symbol} algoId={algo_id}: {res}")


def place_trailing_stop_market(symbol, direction, entry_px, qty_str):
    """挂 TRAILING_STOP_MARKET 移动止盈条件单 (开仓时调用)。
    盈利≥1%时激活, 激活后从极值回撤0.5%即触发平仓 (币安实时追踪, 无检测延迟)。
    返回 algoId (失败返回空字符串)。"""
    prec = PRECISION.get(symbol, {"pricePrecision": 4, "quantityPrecision": 0, "tickSize": "0.0001", "stepSize": "1", "minNotional": 5.0})
    pp = prec["pricePrecision"]
    tick = prec["tickSize"]
    close_side = "SELL" if direction == "LONG" else "BUY"
    if direction == "LONG":
        act_price = round_to_tick(entry_px * (1 + TRAIL_ACTIVATE), tick)
    else:
        act_price = round_to_tick(entry_px * (1 - TRAIL_ACTIVATE), tick)
    code, res = signed_request("POST", "/fapi/v1/algoOrder", {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": close_side,
        "positionSide": direction,
        "type": "TRAILING_STOP_MARKET",
        "quantity": qty_str,
        "callbackRate": f"{TRAIL_CALLBACK * 100}",
        "activatePrice": fmt_tick(act_price, tick, pp),
        "workingType": "MARK_PRICE",
    })
    if code == 200:
        algo_id = str(res.get("algoId", res.get("orderId", "")))
        log(f"移动止损条件单已挂 {symbol} {direction} 激活价={act_price} 回撤={TRAIL_CALLBACK*100:.1f}% qty={qty_str} algoId={algo_id}")
        return algo_id
    else:
        log(f"移动止损条件单失败 {symbol}: {res}")
        return ""


def get_open_algo_ids():
    """查询所有 open algo orders, 返回 algoId 集合。
    用于检测 SL 单是否已被币安触发 (不在集合中 = 已触发)。"""
    try:
        code, orders = signed_request("GET", "/fapi/v1/openAlgoOrders", {})
        if code != 200:
            return set()
        order_list = orders.get("orders", orders) if isinstance(orders, dict) else orders
        if not isinstance(order_list, list):
            return set()
        return {str(o.get("algoId")) for o in order_list}
    except Exception:
        return set()


# ==================== 出场检查 (与 f3_live_monitor.py check_exit_at 严格一致) ====================
# 开仓时挂 STOP_MARKET SL 8% (防闪崩, 即时触发) + TRAILING_STOP_MARKET (盈利≥1%激活, 回撤0.5%);
# 两个条件单均由币安实时触发, exit_check_loop 每30秒轮询K线仅检测 HOLD(720根)强平;
# 检测到 SL/TRAIL 条件单消失时移除虚拟仓位。

def fetch_klines_for_exit(symbol):
    """拉取最近 750 根 1m K线用于出场检查 (公开接口, 无需签名)。
    750根覆盖 HOLD_N=720 + 缓冲, 确保从 entry_ts 到现在的所有K线都在。
    返回 [ts, o, h, l, c, vol] 列表 (只含已收盘K线)。"""
    try:
        r = requests.get(f"{FAPI}/fapi/v1/klines",
                        params={"symbol": symbol, "interval": "1m", "limit": 750},
                        timeout=10)
        k = r.json()
    except Exception:
        return None
    if not isinstance(k, list):
        return None
    now_ms = int(time.time() * 1000)
    out = []
    for row in k:
        ts = int(row[0])
        if ts + 60000 > now_ms:  # 跳过未收盘K线
            continue
        out.append([ts, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])])
    return out


def check_virtual_position_exit(vp, klines):
    """对虚拟仓位逐根检查HOLD兜底出场 (接收端自定义规则, 与 f3_live_monitor 严格一致):

    8%硬止损 + 1%激活移动止盈(回撤0.5%) 均由币安条件单实时触发, 本函数不检测。
    仅检测 held >= HOLD_N(720根=12小时) → 强制平仓 (检测式兜底)。

    返回 (reason, exit_px, exit_ts, held) 或 None(未触发出场)"""
    direction = vp["direction"]
    entry_ts = vp["entry_ts"]

    for bar in klines:
        if bar[0] <= entry_ts:  # 只处理 entry_ts 之后的K线
            continue
        held = int((bar[0] - entry_ts) / 60000)

        if held >= HOLD_N:
            exit_px = bar[4] * (1 - SLIPPAGE if direction == "LONG" else 1 + SLIPPAGE)
            return "HOLD", exit_px, bar[0], held
    return None


def exit_check_loop():
    """每30秒轮询所有虚拟仓位的K线, 判定HOLD兜底出场 (接收端自定义规则):
    - 8%硬止损 + 1%激活移动止盈(回撤0.5%) 均由币安条件单实时触发, exit_check_loop不检测
    - 仅检测 HOLD(720根=12小时) → 强制平仓 (检测式兜底)

    协调逻辑:
    - 开仓即挂 STOP_MARKET SL 8% + TRAILING_STOP_MARKET (盈利≥1%激活, 回撤0.5%)
    - 检测 SL/TRAIL 条件单是否已被币安触发 (algoId 不在 openAlgoOrders) → 移除虚拟仓位
    - HOLD(720根)触发时 → 撤销所有条件单 + 市价平仓 + 移除虚拟仓位"""
    while True:
        time.sleep(30)
        try:
            with open_lock:
                if not VIRTUAL_POSITIONS:
                    continue
                # 1. 查询所有还挂着的 algo orders (检测条件单是否已被币安触发)
                algo_ids = get_open_algo_ids()
                # 2. 收集需要拉K线的symbol (去重)
                symbols = list(set(vp["symbol"] for vp in VIRTUAL_POSITIONS))
                klines_map = {}
                for sym in symbols:
                    k = fetch_klines_for_exit(sym)
                    if k:
                        klines_map[sym] = k
                # 3. 逐个虚拟仓位判定
                for vp in list(VIRTUAL_POSITIONS):
                    sym = vp["symbol"]
                    direction = vp["direction"]
                    sl_id = vp.get("sl_algo_id", "")
                    trail_id = vp.get("trail_algo_id", "")
                    # 3a. 检测 SL 单是否已被币安触发 (algoId 不在集合中 = 已触发)
                    if sl_id and sl_id not in algo_ids:
                        log(f"[出场] {sym} {direction} 币安SL单已触发 algoId={sl_id} → 移除虚拟仓位")
                        if trail_id:
                            cancel_algo_order(sym, trail_id)
                        if vp in VIRTUAL_POSITIONS:
                            VIRTUAL_POSITIONS.remove(vp)
                        continue
                    # 3b. 检测移动止盈条件单是否已被币安触发
                    if trail_id and trail_id not in algo_ids:
                        log(f"[出场] {sym} {direction} 币安移动止盈单已触发 algoId={trail_id} → 移除虚拟仓位")
                        if sl_id:
                            cancel_algo_order(sym, sl_id)
                        if vp in VIRTUAL_POSITIONS:
                            VIRTUAL_POSITIONS.remove(vp)
                        continue
                    # 3c. 检测 HOLD(720根) 兜底强平
                    k = klines_map.get(sym)
                    if not k:
                        continue
                    result = check_virtual_position_exit(vp, k)
                    if result:
                        reason, exit_px, exit_ts, held = result
                        # 撤销所有条件单 (SL + 移动止盈)
                        if sl_id:
                            cancel_algo_order(sym, sl_id)
                        if vp.get("trail_algo_id"):
                            cancel_algo_order(sym, vp["trail_algo_id"])
                        # 市价平仓 (用 vp 的 qty, 只平掉本虚拟仓位的数量)
                        try:
                            qty = float(vp.get("qty", 0))
                        except (TypeError, ValueError):
                            qty = None
                        close_position(sym, direction, qty if qty and qty > 0 else None)
                        # 盈亏日志
                        pos = 1 if direction == "LONG" else -1
                        pnl = (exit_px - vp["entry_px"]) / vp["entry_px"] * 100 * pos
                        log(f"[出场] {sym} {direction} @ {exit_px} 原因:{reason} "
                            f"盈亏:{pnl:+.2f}% 持仓{held}根 (出场K线: "
                            f"{datetime.fromtimestamp(exit_ts/1000).strftime('%Y-%m-%d %H:%M')})")
                        # 移除虚拟仓位
                        if vp in VIRTUAL_POSITIONS:
                            VIRTUAL_POSITIONS.remove(vp)
                save_virtual_positions()
        except Exception as e:
            log(f"[出场检查] 异常: {e}")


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
    load_virtual_positions()

    # 每10分钟校对一次时间
    threading.Thread(target=time_sync_loop, daemon=True).start()
    # 每10分钟刷新一次交易规则（精度、交易对列表）
    threading.Thread(target=exchange_info_loop, daemon=True).start()
    # 每30秒轮询K线检查HOLD兜底出场 (与 f3_live_monitor check_exit_at 严格一致)
    # 8%硬止损 + 1%激活移动止盈(回撤0.5%) 由币安条件单实时触发, exit_check_loop仅检测HOLD(720根)
    threading.Thread(target=exit_check_loop, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), SignalHandler)
    log(f"HTTP 服务已启动，监听端口 {PORT}，等待信号 POST /signal ...")
    server.serve_forever()


if __name__ == "__main__":
    main()
