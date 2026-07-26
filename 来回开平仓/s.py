# -*- coding: utf-8 -*-
"""
持仓移动止盈-回落再开仓循环工具 (GUI)
用法: python s.py

功能:
  1. 启动时读取当前所有合约持仓, GUI 每行显示: 币种/数量/开仓价/激活%/回调%/再开仓间隔%/基准/开关
  2. 开关打开后 -> 立即向币安挂 TRAILING_STOP_MARKET 原生 Algo 订单（服务端执行）
  3. 每秒5次检测持仓是否被平掉（= 移动止盈触发）
  4. 平仓后 -> 查询条件单获取真实成交价 -> 按所选基准(平仓价/开仓价)挂限价单等回落再开仓 -> 循环
支持双向持仓 (LONG/SHORT 独立成行)。
"""
import hashlib
import hmac
import json
import os
import queue
import threading
import time
import urllib.parse
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN

import requests
import tkinter as tk
from tkinter import ttk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
FAPI = "https://fapi.binance.com"

CHECK_INTERVAL = 0.2   # 每秒5次
DEFAULT_ACTIVATE = 1.2  # 移动止盈激活比例 %
DEFAULT_TRAIL = 0.2     # 移动止盈回调比例 %
DEFAULT_RE = 1.0        # 默认再开仓间隔 %

BASIS_EXIT = "平仓价"
BASIS_ENTRY = "开仓价"

API_KEY = ""
API_SECRET = ""
TIME_OFFSET_MS = 0
PRECISION = {}         # symbol -> {"pricePrecision": int, "quantityPrecision": int}

log_q = queue.Queue()
new_row_q = queue.Queue()   # 后台线程发现新持仓 -> GUI 主线程添加行
remove_row_q = queue.Queue()  # 后台线程发现已平仓(开关关闭) -> GUI 主线程移除行


def log(msg):
    log_q.put(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


# ==================== 签名请求 ====================

def now_ms():
    return int(time.time() * 1000) + TIME_OFFSET_MS


def signed_request(method, path, params=None, retries=2):
    """带重试的签名请求; 网络异常时返回 (0, {...}) 而不是抛异常"""
    headers = {"X-MBX-APIKEY": API_KEY}
    last_err = None
    for attempt in range(retries + 1):
        p = dict(params or {})
        p["timestamp"] = now_ms()  # 每次重试重新生成时间戳
        p["recvWindow"] = 5000
        query = urllib.parse.urlencode(p)
        signature = hmac.new(API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{FAPI}{path}?{query}&signature={signature}"
        try:
            r = requests.request(method, url, headers=headers, timeout=10)
            try:
                data = r.json()
            except Exception:
                data = {"code": -1, "msg": r.text}
            return r.status_code, data
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    return 0, {"code": -1, "msg": f"网络异常: {last_err}"}


def sync_time():
    global TIME_OFFSET_MS
    try:
        t0 = time.time()
        r = requests.get(f"{FAPI}/fapi/v1/time", timeout=5).json()
        t1 = time.time()
        TIME_OFFSET_MS = int(r["serverTime"]) - int((t0 + t1) / 2 * 1000)
    except Exception as e:
        log(f"时间校对失败: {e}")


def load_config():
    global API_KEY, API_SECRET
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    API_KEY = cfg["api_key"]
    API_SECRET = cfg["api_secret"]


def load_precision():
    data = requests.get(f"{FAPI}/fapi/v1/exchangeInfo", timeout=15).json()
    for s in data["symbols"]:
        tick_size = "0"
        step_size = "0"
        for f in s.get("filters", []):
            if f.get("filterType") == "PRICE_FILTER":
                tick_size = f.get("tickSize", "0")
            elif f.get("filterType") == "LOT_SIZE":
                step_size = f.get("stepSize", "0")
        PRECISION[s["symbol"]] = {
            "pricePrecision": s.get("pricePrecision", 4),
            "quantityPrecision": s.get("quantityPrecision", 0),
            "tickSize": tick_size,
            "stepSize": step_size,
        }


def get_positions():
    """
    返回 {symbol_positionSide: {"qty": float, "entry": float}} 仅非零持仓
    请求失败时返回 None (调用方必须区分 None 和 {}!)
    """
    code, data = signed_request("GET", "/fapi/v3/positionRisk")
    if code != 200 or not isinstance(data, list):
        return None
    out = {}
    for p in data:
        amt = float(p.get("positionAmt", 0))
        if abs(amt) < 1e-12:
            continue
        key = f"{p['symbol']}_{p.get('positionSide', 'BOTH')}"
        out[key] = {
            "qty": abs(amt),
            "entry": float(p.get("entryPrice", 0)),
        }
    return out


def get_all_prices():
    try:
        data = requests.get(f"{FAPI}/fapi/v1/ticker/price", timeout=5).json()
        return {d["symbol"]: float(d["price"]) for d in data}
    except Exception:
        return {}


def fmt_qty(symbol, qty):
    prec = PRECISION.get(symbol, {})
    step = prec.get("stepSize", "0")
    if step and Decimal(step) > 0:
        d = (Decimal(str(qty)) / Decimal(step)).to_integral_value(rounding=ROUND_DOWN) * Decimal(step)
        return format(d.normalize(), "f")
    return f"{qty:.{prec.get('quantityPrecision', 0)}f}"


def fmt_price(symbol, price):
    """按 tickSize 对齐价格 (避免 -4014 Price not increased by tick size)"""
    prec = PRECISION.get(symbol, {})
    tick = prec.get("tickSize", "0")
    if tick and Decimal(tick) > 0:
        d = (Decimal(str(price)) / Decimal(tick)).to_integral_value(rounding=ROUND_HALF_UP) * Decimal(tick)
        return format(d.normalize(), "f")
    return f"{price:.{prec.get('pricePrecision', 4)}f}"


def limit_order(symbol, side, position_side, qty, price):
    """限价单, 返回 (成功, 订单ID)"""
    code, order = signed_request("POST", "/fapi/v1/order", {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "LIMIT",
        "timeInForce": "GTC",
        "quantity": fmt_qty(symbol, qty),
        "price": fmt_price(symbol, price),
    })
    if code != 200:
        log(f"限价单失败 {symbol} {side} {position_side} @ {price}: {order}")
        return False, None
    return True, order.get("orderId")


def place_trailing_stop(symbol, position_side, qty, entry_price, activate_pct, trail_pct):
    """
    下 TRAILING_STOP_MARKET 条件单 (币安原生 Algo)
    返回 (成功, algoId) 或 (False, error_msg)
    """
    is_long = position_side != "SHORT"
    side = "SELL" if is_long else "BUY"

    if is_long:
        activate_price = entry_price * (1 + activate_pct / 100)
    else:
        activate_price = entry_price * (1 - activate_pct / 100)

    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "algoType": "CONDITIONAL",
        "type": "TRAILING_STOP_MARKET",
        "quantity": fmt_qty(symbol, qty),
        "activateprice": fmt_price(symbol, activate_price),
        "callbackRate": str(trail_pct),
        "workingType": "CONTRACT_PRICE",
    }

    code, resp = signed_request("POST", "/fapi/v1/algoOrder", params)
    if code != 200:
        err_code = resp.get("code", 0)
        err_msg = resp.get("msg", str(resp))

        # -2021: 订单会立即触发（当前价已超过激活价）, 用最新价重试
        if err_code == -2021:
            log(f"⚠️ {symbol} 移动止盈立即触发, 用最新价重试")
            prices = get_all_prices()
            latest = prices.get(symbol, 0)
            if latest <= 0:
                latest = entry_price
            if is_long:
                activate_price = latest * (1 + activate_pct / 100)
            else:
                activate_price = latest * (1 - activate_pct / 100)
            params["activateprice"] = fmt_price(symbol, activate_price)

            code, resp = signed_request("POST", "/fapi/v1/algoOrder", params)
            if code != 200:
                return False, f"重试失败: {resp.get('msg', resp)}"
        else:
            return False, f"{err_code}: {err_msg}"

    algo_id = resp.get("algoId")
    if not algo_id:
        return False, f"缺少 algoId: {resp}"
    return True, int(algo_id)


def query_algo_order(symbol, algo_id):
    """查询条件单, 返回 (avgPrice, status) 或 (0, "")"""
    code, od = signed_request("GET", "/fapi/v1/algoOrder", {
        "symbol": symbol,
        "algoId": str(algo_id),
    })
    if code == 200:
        try:
            return float(od.get("avgPrice", 0) or 0), od.get("totalAlgoStatus", od.get("algoStatus", ""))
        except (ValueError, TypeError):
            pass
    return 0, ""


def cancel_algo_order(symbol, algo_id):
    """取消指定条件单"""
    code, resp = signed_request("DELETE", "/fapi/v1/algoOrder", {
        "symbol": symbol,
        "algoId": str(algo_id),
    })
    if code != 200:
        log(f"取消条件单失败 {symbol} algoId={algo_id}: {resp}")
        return False
    return True


# ==================== 每行持仓的状态机 ====================

class Row:
    """
    状态: HOLDING(持仓+移动止盈已挂) -> WAITING(已止盈,挂限价单等成交) -> HOLDING ...
    """

    def __init__(self, pos_qty, pos_entry, symbol, position_side):
        self.symbol = symbol
        self.position_side = position_side  # LONG / SHORT
        self.qty = pos_qty
        self.entry = pos_entry        # 当前(或最近一次)持仓的开仓价
        self.last_exit = None         # 最近一次平仓价
        self.state = "HOLDING"
        self.tp_count = 0

        # 币安原生条件单
        self.trailing_algo_id = None  # 移动止盈 algoId
        # 再开仓限价单
        self.reentry_order_id = None
        self.reentry_price_target = None

        self.lock = threading.Lock()
        # 挂单失败冷却, 避免刷请求
        self.place_cooldown_until = 0
        self.last_algo_check = 0  # 上次检查移动止盈条件单状态的时间

        # GUI 变量
        self.enabled_var = None
        self.activate_var = None
        self.trail_var = None
        self.re_var = None
        self.basis_var = None         # 再开仓基准: 平仓价 / 开仓价
        self.status_var = None
        self.entry_var = None
        self.qty_var = None

    def _f(self, var, default):
        try:
            return float(var.get())
        except (ValueError, tk.TclError):
            return default

    def is_long(self):
        return self.position_side != "SHORT"

    def _reentry_target(self, exit_price, re_pct):
        """按 GUI 选择的基准计算再开仓目标价"""
        try:
            basis_choice = self.basis_var.get()
        except tk.TclError:
            basis_choice = BASIS_EXIT
        # 开仓价基准: 用刚平掉那笔仓位的开仓价; 平仓价基准: 用真实平仓价
        basis = self.entry if basis_choice == BASIS_ENTRY else exit_price
        if self.is_long():
            return basis * (1 - re_pct)
        return basis * (1 + re_pct)

    def tick(self, price, current_positions):
        """后台线程每0.2秒调用一次; current_positions 为 None 表示本轮持仓查询失败"""
        if self.enabled_var is None:  # GUI 行还没创建好
            return
        if not self.enabled_var.get() or price <= 0:
            return
        if not self.lock.acquire(blocking=False):
            return
        try:
            activate_pct = self._f(self.activate_var, DEFAULT_ACTIVATE)
            trail_pct = self._f(self.trail_var, DEFAULT_TRAIL)
            re_pct = self._f(self.re_var, DEFAULT_RE) / 100

            if self.state == "HOLDING":
                # 持仓查询失败时绝不能误判为已平仓
                if current_positions is None:
                    return
                pos = current_positions.get(f"{self.symbol}_{self.position_side}")
                has_position = pos is not None and pos["qty"] > 1e-12

                if not has_position:
                    # 二次确认: 单独查一次持仓, 防止瞬时数据异常导致误判
                    confirm = get_positions()
                    if confirm is None:
                        return  # 网络异常, 下轮再说
                    if confirm.get(f"{self.symbol}_{self.position_side}", {}).get("qty", 0) > 1e-12:
                        return  # 实际还有持仓, 忽略本次误报

                    # 确认移动止盈已触发, 持仓已平
                    self.tp_count += 1

                    # 查询条件单获取真实平仓价
                    exit_price = price
                    if self.trailing_algo_id:
                        avg, status = query_algo_order(self.symbol, self.trailing_algo_id)
                        log(f"✅ 移动止盈触发 {self.symbol} {self.position_side} "
                            f"algoId={self.trailing_algo_id} 状态={status}")
                        if avg > 0:
                            exit_price = avg
                            log(f"   真实平仓价: {exit_price:g}")
                        self.trailing_algo_id = None
                    self.last_exit = exit_price

                    pnl = (exit_price - self.entry) / self.entry * 100
                    if not self.is_long():
                        pnl = -pnl
                    log(f"*** 移动止盈平仓 {self.symbol} {self.position_side} "
                        f"{fmt_qty(self.symbol, self.qty)} @ {exit_price:g} "
                        f"盈利{pnl:+.2f}% (第{self.tp_count}次)")

                    # 按所选基准挂限价单等回落再开仓
                    target = self._reentry_target(exit_price, re_pct)
                    reentry_side = "BUY" if self.is_long() else "SELL"
                    ok, order_id = limit_order(self.symbol, reentry_side,
                                               self.position_side, self.qty, target)
                    if ok:
                        self.reentry_order_id = order_id
                        self.reentry_price_target = target
                        self.state = "WAITING"
                        log(f"📋 挂限价单 {self.symbol} {self.position_side} "
                            f"{fmt_qty(self.symbol, self.qty)} @ {target:g} "
                            f"(基准: {self.basis_var.get()})")
                        self.set_status(f"挂单中 {target:g}")
                    else:
                        # 挂单失败仍进入 WAITING, 下轮重试挂单
                        self.reentry_price_target = target
                        self.state = "WAITING"
                        self.set_status(f"挂单失败,将重试 {target:g}")

                elif self.trailing_algo_id is None and time.time() >= self.place_cooldown_until:
                    # 有持仓但没挂移动止盈 -> 立即挂
                    self._do_place_trailing(activate_pct, trail_pct)
                elif self.trailing_algo_id is not None and time.time() - self.last_algo_check >= 5:
                    # 定期检查移动止盈条件单是否被手动撤销
                    self.last_algo_check = time.time()
                    _, algo_status = query_algo_order(self.symbol, self.trailing_algo_id)
                    if algo_status and ("CANCEL" in algo_status.upper() or "EXPIRE" in algo_status.upper()):
                        log(f"⚠️ {self.symbol} {self.position_side} 移动止盈被撤销(状态={algo_status}), 自动关闭开关")
                        self.trailing_algo_id = None
                        self.enabled_var.set(False)
                        self.set_status(f"条件单{algo_status},开关已关")

            elif self.state == "WAITING":
                if self.reentry_order_id is None:
                    # 上次挂限价单失败 -> 重试
                    if self.reentry_price_target and time.time() >= self.place_cooldown_until:
                        reentry_side = "BUY" if self.is_long() else "SELL"
                        ok, order_id = limit_order(self.symbol, reentry_side,
                                                   self.position_side, self.qty,
                                                   self.reentry_price_target)
                        if ok:
                            self.reentry_order_id = order_id
                            log(f"📋 重试挂限价单成功 {self.symbol} @ {self.reentry_price_target:g}")
                            self.set_status(f"挂单中 {self.reentry_price_target:g}")
                        else:
                            self.place_cooldown_until = time.time() + 10
                    return

                # 检查限价单是否成交
                code, od = signed_request("GET", "/fapi/v1/order", {
                    "symbol": self.symbol,
                    "orderId": str(self.reentry_order_id),
                })
                if code != 200:
                    return  # 查询失败, 下轮再查
                status = od.get("status")
                if status == "FILLED":
                    try:
                        avg = float(od.get("avgPrice", 0) or 0)
                    except (ValueError, TypeError):
                        avg = 0
                    if avg <= 0:
                        avg = self.reentry_price_target
                    self.entry = avg
                    self.state = "HOLDING"
                    self.reentry_order_id = None
                    self.reentry_price_target = None
                    log(f">>> 限价单成交 {self.symbol} {self.position_side} "
                        f"{fmt_qty(self.symbol, self.qty)} @ {avg:g}")
                    self.entry_var.set(f"{avg:g}")
                    self.set_status("持仓中")
                    # 立刻挂新的移动止盈
                    self._do_place_trailing(activate_pct, trail_pct)
                elif status in ("CANCELED", "REJECTED", "EXPIRED"):
                    log(f"❌ 限价单{status} {self.symbol}")
                    self.reentry_order_id = None
                    self.reentry_price_target = None
                    self.set_status(f"挂单{status}")
        finally:
            self.lock.release()

    def _do_place_trailing(self, activate_pct, trail_pct):
        """挂 TRAILING_STOP_MARKET, 处理失败冷却"""
        ok, result = place_trailing_stop(
            self.symbol, self.position_side, self.qty,
            self.entry, activate_pct, trail_pct)
        if ok:
            self.trailing_algo_id = result
            self.last_algo_check = time.time()
            log(f"🔒 挂移动止盈 {self.symbol} {self.position_side} "
                f"algoId={result} 激活{activate_pct}% 回调{trail_pct}%")
            self.set_status("移动止盈已挂")
        else:
            log(f"❌ 挂移动止盈失败 {self.symbol}: {result}")
            self.set_status(f"挂失败: {result}")
            # 冷却10秒避免刷请求
            self.place_cooldown_until = time.time() + 10

    def disable(self):
        """关闭开关: 取消移动止盈条件单"""
        if self.trailing_algo_id:
            cancel_algo_order(self.symbol, self.trailing_algo_id)
            log(f"🔓 取消移动止盈 {self.symbol} {self.position_side} algoId={self.trailing_algo_id}")
            self.trailing_algo_id = None
        # 不取消限价再开仓单, 让用户自己决定

    def set_status(self, text):
        self.status_var.set(text)


# ==================== 后台监控线程 ====================

def monitor_loop(rows):
    while True:
        t0 = time.time()
        try:
            positions = get_positions()   # None = 查询失败
            prices = get_all_prices()

            if positions is None:
                log("⚠️ 持仓查询失败, 本轮跳过检测")

            # 检测手动新开的持仓 -> 通知 GUI 添加新行
            if positions is not None:
                known = {f"{r.symbol}_{r.position_side}" for r in rows}
                for key, pos in positions.items():
                    if key not in known:
                        parts = key.rsplit("_", 1)
                        new_row = Row(pos["qty"], pos["entry"], parts[0],
                                      parts[1] if len(parts) > 1 else "BOTH")
                        rows.append(new_row)
                        new_row_q.put(new_row)
                        log(f"➕ 发现新持仓 {new_row.symbol} {new_row.position_side} "
                            f"数量{fmt_qty(new_row.symbol, new_row.qty)} 开仓价{new_row.entry:g}")

            # 检测开关关闭下已平仓的行 -> 通知 GUI 移除
            if positions is not None:
                candidates = []
                for row in rows:
                    if getattr(row, "removing", False):
                        continue
                    if row.enabled_var is None or row.enabled_var.get():
                        continue
                    if row.state != "HOLDING":
                        continue  # WAITING 状态有挂单, 不自动移除
                    if f"{row.symbol}_{row.position_side}" not in positions:
                        candidates.append(row)
                if candidates:
                    confirm = get_positions()
                    if confirm is not None:
                        for row in candidates:
                            if f"{row.symbol}_{row.position_side}" not in confirm:
                                row.removing = True
                                remove_row_q.put(row)
                                log(f"➖ 移除已平仓 {row.symbol} {row.position_side}")

            if prices:
                for row in rows:
                    try:
                        row.tick(prices.get(row.symbol, 0), positions)
                    except Exception as e:
                        log(f"处理异常 {row.symbol}: {e}")

            # 更新状态栏
            for row in rows:
                if row.enabled_var is None:
                    continue
                p = prices.get(row.symbol, 0) if prices else 0
                if not p:
                    continue
                if row.state == "HOLDING" and not row.enabled_var.get():
                    row.set_status(f"持仓中 {p:g} (未启动)")
                elif row.state == "HOLDING":
                    pnl = (p - row.entry) / row.entry * 100
                    if not row.is_long():
                        pnl = -pnl
                    if row.trailing_algo_id:
                        row.set_status(f"移动止盈 {p:g} ({pnl:+.2f}%)")
                    else:
                        row.set_status(f"持仓中 {p:g} ({pnl:+.2f}%)")
                elif row.state == "WAITING" and row.reentry_price_target:
                    row.set_status(f"等回落 {p:g} -> {row.reentry_price_target:g}")
        except Exception as e:
            log(f"监控循环异常: {e}")

        elapsed = time.time() - t0
        time.sleep(max(0.0, CHECK_INTERVAL - elapsed))


# ==================== GUI ====================

def build_gui(rows):
    root = tk.Tk()
    root.title("移动止盈-回落循环开仓")
    root.geometry("1060x480")

    headers = ["币种", "方向", "数量", "开仓价", "激活%", "回调%", "再开仓间隔%", "基准", "开关", "状态"]
    widths = [14, 7, 12, 12, 8, 8, 12, 10, 6, 36]
    frame = ttk.Frame(root, padding=8)
    frame.pack(fill="both", expand=True)

    for c, (h, w) in enumerate(zip(headers, widths)):
        ttk.Label(frame, text=h, width=w, font=("", 10, "bold")).grid(row=0, column=c, padx=2, pady=4)

    next_row_index = [1]
    empty_label = [None]

    def add_gui_row(row):
        if empty_label[0] is not None:
            empty_label[0].destroy()
            empty_label[0] = None
        r = next_row_index[0]
        next_row_index[0] += 1

        row.activate_var = tk.StringVar(value=f"{DEFAULT_ACTIVATE}")
        row.trail_var = tk.StringVar(value=f"{DEFAULT_TRAIL}")
        row.re_var = tk.StringVar(value=f"{DEFAULT_RE}")
        row.basis_var = tk.StringVar(value=BASIS_EXIT)
        row.status_var = tk.StringVar(value="持仓中 (未启动)")
        row.entry_var = tk.StringVar(value=f"{row.entry:g}")
        row.qty_var = tk.StringVar(value=fmt_qty(row.symbol, row.qty))
        enabled_var = tk.BooleanVar(value=False)

        row.widgets = []

        def _w(widget, col, **gkw):
            widget.grid(row=r, column=col, **gkw)
            row.widgets.append(widget)

        _w(ttk.Label(frame, text=row.symbol, width=14), 0, padx=2)
        _w(ttk.Label(frame, text="多" if row.is_long() else "空", width=7), 1)
        _w(ttk.Label(frame, textvariable=row.qty_var, width=12), 2)
        _w(ttk.Label(frame, textvariable=row.entry_var, width=12), 3)
        _w(ttk.Entry(frame, textvariable=row.activate_var, width=8, justify="center"), 4, padx=2)
        _w(ttk.Entry(frame, textvariable=row.trail_var, width=8, justify="center"), 5, padx=2)
        _w(ttk.Entry(frame, textvariable=row.re_var, width=12, justify="center"), 6, padx=2)
        _w(ttk.Combobox(frame, textvariable=row.basis_var, width=8, state="readonly",
                        values=[BASIS_EXIT, BASIS_ENTRY]), 7, padx=2)
        cb = ttk.Checkbutton(frame, variable=enabled_var)
        _w(cb, 8)
        _w(ttk.Label(frame, textvariable=row.status_var, width=36), 9, sticky="w")

        def toggle(*_):
            if enabled_var.get():
                # 开关打开 -> 下一轮 tick 会自动挂移动止盈
                log(f"🔛 开启 {row.symbol} {row.position_side}")
            else:
                row.disable()
                log(f"🔚 关闭 {row.symbol} {row.position_side}")

        enabled_var.trace_add("write", toggle)
        # enabled_var 最后赋值: 保证后台线程看到它时其余 GUI 变量都已就绪
        row.enabled_var = enabled_var

    for row in rows:
        add_gui_row(row)

    if not rows:
        empty_label[0] = ttk.Label(frame, text="当前无持仓", font=("", 12))
        empty_label[0].grid(row=1, column=0, columnspan=10, pady=20)
        next_row_index[0] = 2

    # 日志区
    log_box = tk.Text(root, height=10, state="disabled")
    log_box.pack(fill="both", expand=False, padx=8, pady=(0, 8))

    def poll_logs():
        while not log_q.empty():
            msg = log_q.get_nowait()
            log_box.configure(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        # 后台线程发现的新持仓 -> 添加新行
        while not new_row_q.empty():
            add_gui_row(new_row_q.get_nowait())
        # 后台线程发现的已平仓(开关关闭) -> 移除行
        while not remove_row_q.empty():
            row = remove_row_q.get_nowait()
            for w in getattr(row, "widgets", []):
                w.destroy()
            if row in rows:
                rows.remove(row)
        root.after(200, poll_logs)

    poll_logs()
    return root


def main():
    load_config()
    sync_time()
    load_precision()
    positions = get_positions()
    if positions is None:
        print("启动时查询持仓失败, 请检查网络后重试")
        return

    rows = []
    for key, pos in positions.items():
        parts = key.rsplit("_", 1)
        symbol = parts[0]
        position_side = parts[1] if len(parts) > 1 else "BOTH"
        rows.append(Row(pos["qty"], pos["entry"], symbol, position_side))

    root = build_gui(rows)
    log(f"已加载 {len(rows)} 个持仓 | 检测频率: 每秒{int(1/CHECK_INTERVAL)}次 | "
        f"默认激活{DEFAULT_ACTIVATE}% / 回调{DEFAULT_TRAIL}% / 再开仓间隔{DEFAULT_RE}%")
    for row in rows:
        log(f"  {row.symbol} {row.position_side} 数量{fmt_qty(row.symbol, row.qty)} 开仓价{row.entry:g}")

    threading.Thread(target=monitor_loop, args=(rows,), daemon=True).start()
    root.mainloop()


if __name__ == "__main__":
    main()
