# -*- coding: utf-8 -*-
"""
动量策略实时信号监控器 (Binance USDT永续, 1m)

入场 (动量延续, 31天全量166币验证, 前后段均盈利):
  做多: ROC30 > +3%  且 量比(20) ≥ 1.5   (放量急涨后继续上涨)
  做空: ROC30 < -3%  且 量比(20) ≥ 1.5   (放量急跌后继续下跌)

出场 (与 user.py 接收端实盘严格一致, 测试=实盘, 全部由币安条件单实时触发):
  硬止损 8%: STOP_MARKET条件单, 开仓即挂, 全程兜底防闪崩
  移动止盈: TRAILING_STOP_MARKET条件单, 开仓即挂, 盈利≥1%激活, 激活后从极值回撤0.5%平仓
  held ≥ 720根: 强制平仓(检测式兜底); 出场后冷却3根
  无20分钟限制, 无5%提前止盈, 无0.5%-1%直接平仓。

说明:
- 信号K线收盘价入场(±滑点), 与回测严格一致; 无未来函数。
- 每轮对「自上次扫描以来所有新收盘K线」逐根判定: 有持仓先做出场检查, 无持仓再判断入场。
- 同一币种同一时间最多一个持仓, 冷却期内不再开仓。
- 数据源: https://fapi.binance.com (公开接口, 无需密钥)。

用法:
  python f3_live_monitor.py                 # 默认每30秒扫描一轮
  python f3_live_monitor.py --interval 10   # 每10秒扫描一轮
  python f3_live_monitor.py --once          # 只扫描一轮后退出(用于测试)
  python f3_live_monitor.py --min-qv 20000000  # 只扫24h成交额≥2000万USDT的币
  python f3_live_monitor.py --replay-start "2026-08-03 00:00:00"  # 从该时刻起回放并推送
"""
import os, time, json, threading, argparse
import urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

BASE = "https://fapi.binance.com"
DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(DIR, "signals.log")

# ---- 动量入场参数 (31天全量166币验证) ----
BIG_COINS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
             "ADAUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "DOTUSDT"}
ROC_N = 30           # 动量周期
ROC_THRESH = 3.0     # ROC30 阈值: > +3% 做多, < -3% 做空
VOL_MA = 20
VOL_MIN = 1.5        # 量比阈值

# ---- 出场参数 (与 user.py 实盘严格一致: 全部由币安条件单实时触发) ----
SLIPPAGE = 0.001     # 滑点 (开仓+平仓各0.1%, 共0.2%)
COST_PCT = 0.10      # 双边手续费(%) (币安吃单0.05%×2, 开仓+平仓)
COOLDOWN = 3         # 出场后冷却根数
SL_PCT = 0.08        # 硬止损 8% (STOP_MARKET条件单, 开仓即挂, 全程兜底)
TRAIL_ACTIVATE = 0.01  # 移动止盈激活门槛: 盈利≥1% (TRAILING_STOP_MARKET activationPrice)
TRAIL_CALLBACK = 0.005 # 移动止盈回撤比例 0.5% (TRAILING_STOP_MARKET callbackRatio)
HOLD_N = 720         # 兜底强平根数 (720根=12小时, 检测式)

MIN_REQ_INTERVAL = 0.1   # 请求最小间隔(秒), 按并发数自动调整
MAX_RETRY = 3

_gate_lock = threading.Lock()
_last_req_ts = 0.0
_sig_no = 0              # 信号编号计数器


# ---- HTTP 工具 (沿用 tv_data 现有风格) ----
def _gate():
    global _last_req_ts
    with _gate_lock:
        now = time.monotonic()
        wait = MIN_REQ_INTERVAL - (now - _last_req_ts)
        if wait > 0:
            time.sleep(wait)
        _last_req_ts = time.monotonic()


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "f3-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def get_with_retry(url):
    delay = 2.0
    for i in range(MAX_RETRY):
        _gate()
        try:
            return http_get(url)
        except urllib.error.HTTPError as e:
            code = e.code
            body = e.read().decode("utf-8", errors="ignore")
            if code == 418:
                time.sleep(60); delay = 5.0; continue
            if code == 429:
                time.sleep(delay); delay = min(delay * 2, 30); continue
            if code == 400 and "No data" in body:
                return []
            raise RuntimeError(f"HTTP {code}: {body[:200]}")
        except Exception:
            if i == MAX_RETRY - 1:
                raise
            time.sleep(delay); delay = min(delay * 2, 30)


# ---- 指标 (与 final_validate3.py 一致) ----
def sma(x, n):
    out = [0.0] * len(x); s = 0.0
    for i in range(len(x)):
        s += x[i]
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def rolling_std(x, n, mean):
    out = [0.0] * len(x); s2 = 0.0
    for i in range(len(x)):
        s2 += x[i] * x[i]
        if i >= n:
            s2 -= x[i - n] * x[i - n]
        if i >= n - 1:
            v = s2 / n - mean[i] * mean[i]
            out[i] = (v ** 0.5) if v > 0 else 0.0
    return out


def calc_rsi(closes, n=14):
    out = [50.0] * len(closes)
    if len(closes) < n + 1:
        return out
    gains = 0.0; losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d > 0: gains += d
        else: losses += -d
    avg_gain = gains / n; avg_loss = losses / n
    out[n] = 100 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0; l = -d if d < 0 else 0
        avg_gain = (avg_gain * (n - 1) + g) / n
        avg_loss = (avg_loss * (n - 1) + l) / n
        out[i] = 100 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


# ---- 数据获取 ----
def fetch_bars(symbol, limit):
    """1m klines 7列: ts,o,h,l,c,vol,taker_buy_base (第9列=taker主动买入量)"""
    url = f"{BASE}/fapi/v1/klines?symbol={symbol}&interval=1m&limit={limit}"
    rows = get_with_retry(url)
    out = []
    for r in rows:
        out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                    float(r[5]), float(r[9])])
    return out


def get_symbols(min_qv):
    """枚举所有 USDT 永续(排除10大市值币), 可选最低24h成交额过滤"""
    data = get_with_retry(f"{BASE}/fapi/v1/ticker/24hr")
    syms = []
    for d in data:
        s = d["symbol"]
        if not s.endswith("USDT") or s in BIG_COINS:
            continue
        try:
            qv = float(d.get("quoteVolume", 0))
        except Exception:
            continue
        if qv < min_qv:
            continue
        syms.append(s)
    return sorted(syms)


# ---- 信号判定 (入场, 逐根, 与回测一致) ----
def build_taker_map(closed, now_ms):
    """每根已收盘1m线 -> 该线时刻之前最近3个完整15m桶的 taker 买入占比均值
    (只用已完整收盘的桶, 无未来函数, 与 f3_replay.py 一致)。数据不足的位置返回 -1 哨兵。"""
    span15 = 15 * 60000
    buckets = {}
    for b in closed:
        if b[0] + 60000 > now_ms:   # 未收盘不计入桶
            continue
        buckets.setdefault((b[0] // span15) * span15, []).append(b)
    comp = sorted(b for b, g in buckets.items() if b + span15 <= now_ms and len(g) == 15)
    ratio_of = {}
    for b in comp:
        grp = buckets[b]
        tv = sum(x[5] for x in grp)
        ratio_of[b] = sum(x[6] for x in grp) / tv if tv > 0 else 0.5
    out = [-1.0] * len(closed)
    usable = []
    j = 0
    for i in range(len(closed)):
        ts = closed[i][0]
        while j < len(comp) and comp[j] + span15 <= ts:
            usable.append(comp[j]); j += 1
        if len(usable) >= 3:
            last3 = usable[-3:]
            out[i] = sum(ratio_of[bb] for bb in last3) / 3
    return out


def evaluate_at(closed, i):
    """判定第 i 根已收盘1m K线是否命中动量信号 (只用到第 i 根及之前数据, 无未来函数)。
    做多: ROC30 > +3% 且 量比>=1.5; 做空: ROC30 < -3% 且 量比>=1.5"""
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
        return {"dir": "做多", "price": closes[i], "high": closed[i][2], "low": closed[i][3], "bar_ts": closed[i][0]}
    if roc30 < -ROC_THRESH and vol_ratio >= VOL_MIN:
        return {"dir": "做空", "price": closes[i], "high": closed[i][2], "low": closed[i][3], "bar_ts": closed[i][0]}
    return None


# ---- 出场判定 (与 user.py 接收端严格一致: 模拟币安条件单实时触发) ----
def check_exit_at(sig, bar):
    """检测单根K线上持仓是否出场, 并更新持仓期极值 sig['peak']。
    规则 (与 user.py 实盘完全一致, 无20分钟限制):
      8%硬止损: bar low/high 触及 entry±8% → SL (模拟STOP_MARKET条件单)
      移动止盈: 盈利≥1%激活, 激活后从极值回撤0.5% → SL (模拟TRAILING_STOP_MARKET条件单)
      held >= HOLD_N(720): 强制平仓
    出场价: 平多用最低价(卖出便宜), 平空用最高价(买入贵) + 滑点0.1% (接近真实场景)
    命中返回 (reason, exit_px, exit_ts, held), 否则 None"""
    direction = sig["dir"]
    entry_px = sig["entry_px"]
    entry_ts = sig["bar_ts"]
    held = int((bar[0] - entry_ts) / 60000)
    if direction == "做多":
        sig["peak"] = max(sig["peak"], bar[2])  # bar[2]=最高价
        exit_px = bar[3] * (1 - SLIPPAGE)  # 平多用最低价 + 滑点
        # 硬SL 8% 全程兜底 (模拟STOP_MARKET条件单)
        if bar[3] <= entry_px * (1 - SL_PCT):
            return "SL", exit_px, bar[0], held
        # 移动止盈 (模拟TRAILING_STOP_MARKET: 盈利≥1%激活, 回撤0.5%)
        if not sig.get("trail_active", False):
            if sig["peak"] >= entry_px * (1 + TRAIL_ACTIVATE):
                sig["trail_active"] = True  # 激活
        if sig.get("trail_active", False):
            stop = sig["peak"] * (1 - TRAIL_CALLBACK)
            if bar[3] <= stop:
                return "SL", exit_px, bar[0], held
    else:  # 做空
        sig["peak"] = min(sig["peak"], bar[3])  # bar[3]=最低价
        exit_px = bar[2] * (1 + SLIPPAGE)  # 平空用最高价 + 滑点
        # 硬SL 8% 全程兜底 (模拟STOP_MARKET条件单)
        if bar[2] >= entry_px * (1 + SL_PCT):
            return "SL", exit_px, bar[0], held
        # 移动止盈 (模拟TRAILING_STOP_MARKET: 盈利≥1%激活, 回撤0.5%)
        if not sig.get("trail_active", False):
            if sig["peak"] <= entry_px * (1 - TRAIL_ACTIVATE):
                sig["trail_active"] = True  # 激活
        if sig.get("trail_active", False):
            stop = sig["peak"] * (1 + TRAIL_CALLBACK)
            if bar[2] >= stop:
                return "SL", exit_px, bar[0], held
    if held >= HOLD_N:
        return "HOLD", exit_px, bar[0], held
    return None


# ---- 编号与推送 ----
def next_no():
    global _sig_no
    _sig_no += 1
    return f"F3-{_sig_no:04d}"


def emit(line):
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def fmt_ts(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d %H:%M")


def push_entry(no, sym, direction, price, bar_ts):
    if direction == "做多":
        stop_desc = f"移动止盈激活{price*(1+TRAIL_ACTIVATE):.10g} 回撤{TRAIL_CALLBACK*100:.1f}%"
    else:
        stop_desc = f"移动止盈激活{price*(1-TRAIL_ACTIVATE):.10g} 回撤{TRAIL_CALLBACK*100:.1f}%"
    line = (f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] #{no} 开仓 {direction} {sym} "
            f"@ {price:.10g} | {stop_desc} | 硬SL {SL_PCT*100:.0f}% (信号K线: {fmt_ts(bar_ts)})")
    emit(line)


def push_exit(no, sym, direction, entry_px, exit_px, exit_ts, reason, held, pnl, cum_pnl, n_closed):
    """推送平仓信号 (pnl 单笔收益率含成本, cum_pnl 已含本笔)"""
    line = (f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] #{no} 平仓 {direction} {sym} "
            f"@ {exit_px:.10g} | 原因: {reason} | 盈亏: {pnl:+.2f}% | 累计: {cum_pnl:+.2f}% "
            f"({n_closed}笔) | 持仓{held}根 (出场K线: {fmt_ts(exit_ts)})")
    emit(line)


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---- 单币逐根扫描 ----
def scan_coin(sym, depth, active, busy_until, last_ts):
    """拉取该币K线, 对「last_ts 之后所有新收盘K线」逐根处理(有持仓先出场检查, 无持仓再判断入场)。

    返回 (events, sig, b_until, new_last_ts):
      events:   按时间序的 [("open", sig) | ("exit", sig, (reason, exit_px, exit_ts, held))]
      sig:      处理后的最终持仓(可能 None)
      b_until:  处理后的冷却截止时间戳
      new_last_ts: 已处理到的最新收盘K线时间(取数失败时返回传入的 last_ts)"""
    now_ms = int(time.time() * 1000)
    try:
        bars = fetch_bars(sym, depth)
    except Exception:
        return [], active.get(sym), busy_until.get(sym, 0), last_ts, None
    if not bars:
        return [], active.get(sym), busy_until.get(sym, 0), last_ts, None
    closed = [b for b in bars if b[0] + 60000 <= now_ms]
    if len(closed) < 2:
        return [], active.get(sym), busy_until.get(sym, 0), last_ts, None

    # 起点: last_ts 之后的第一根; 冷启动(last_ts=None)只处理最后一根已收盘K线, 不回放重建持仓
    if last_ts is None:
        start = len(closed) - 1
    else:
        start = next((i for i, b in enumerate(closed) if b[0] > last_ts), len(closed))
    if start >= len(closed):
        # 无新收盘K线: 保留当前持仓状态, 不能清空
        return [], active.get(sym), busy_until.get(sym, 0), last_ts, None

    taker_m = [0.0] * len(closed)   # 动量信号不需要 taker, 占位
    sig = active.get(sym)
    b_until = busy_until.get(sym, 0)
    events = []
    for i in range(start, len(closed)):
        bar = closed[i]
        if sig is not None:            # 有持仓 -> 先逐根做出场检查
            ex = check_exit_at(sig, bar)
            if ex:
                events.append(("exit", sig, ex))
                sig = None
                b_until = ex[2] + COOLDOWN * 60000
                continue
        else:                          # 无持仓 -> 判断入场
            if bar[0] < b_until:       # 冷却中
                continue
            hit = evaluate_at(closed, i)
            if hit:
                direction = hit["dir"]
                # 开多用最高价(买入贵), 开空用最低价(卖出便宜) + 滑点0.1%
                entry_px = hit["high"] * (1 + SLIPPAGE) if direction == "做多" else hit["low"] * (1 - SLIPPAGE)
                sig = {"sym": sym, "dir": direction, "entry_px": entry_px,
                       "peak": entry_px, "bar_ts": hit["bar_ts"], "no": None,
                       "trail_active": False}
                events.append(("open", sig))
    return events, sig, b_until, closed[-1][0], closed[-1][4]


# ---- 主循环 ----
def main():
    ap = argparse.ArgumentParser(description="F3 实时信号监控器 (Binance USDT永续)")
    ap.add_argument("--interval", type=float, default=30, help="扫描间隔秒 (默认30)")
    ap.add_argument("--workers", type=int, default=10, help="并发请求数 (默认10)")
    ap.add_argument("--min-qv", type=float, default=0.0, help="最低24h成交额USDT (默认0=全部)")
    ap.add_argument("--limit", type=int, default=120, help="每币每轮拉取的1m根数 (默认120)")
    ap.add_argument("--replay-depth", type=int, default=360,
                    help="冷启动静默回放根数 (默认360≈6小时, 需覆盖指标预热窗口)")
    ap.add_argument("--replay-start", default=None,
                    help="从该时刻起回放并推送信号 (格式 YYYY-MM-DD HH:MM:SS), 用于与回测逐笔对比")
    ap.add_argument("--once", action="store_true", help="只扫描一轮后退出")
    ap.add_argument("--keep-log", action="store_true", help="保留旧日志(默认重启时清空 signals.log)")
    args = ap.parse_args()

    # 重启时清空旧日志, 避免信号编号冲突与历史污染 (除非显式 --keep-log)
    if not args.keep_log:
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] === 监控重启, 已清空旧日志 ===\n")

    global MIN_REQ_INTERVAL
    MIN_REQ_INTERVAL = max(0.05, 2.0 / max(args.workers, 1))

    replay_start_ms = None
    if args.replay_start:
        replay_start_ms = int(datetime.strptime(args.replay_start, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)

    log(f"动量策略实时监控启动 | 间隔{args.interval:.0f}s | 并发{args.workers} | 日志: {LOG_PATH}")
    log(f"入场: ROC{ROC_N}{'>+' if ROC_THRESH else ''}{ROC_THRESH}%(多)/<-{ROC_THRESH}%(空) 量比>={VOL_MIN} | "
        f"出场(与实盘一致): 硬SL{SL_PCT*100:.0f}% 移动止盈激活{TRAIL_ACTIVATE*100:.0f}%回撤{TRAIL_CALLBACK*100:.1f}% | Hold{HOLD_N}根 冷却{COOLDOWN}根")
    log("判定模式: 逐根判定(有持仓先出场检查, 无持仓再判断入场) | 冷启动只处理最新K线, 不回放重建持仓")

    active = {}        # sym -> 持仓信号
    busy_until = {}    # sym -> 冷却截止ts
    last_ts = {}       # sym -> 已处理到的最新收盘K线时间
    last_price = {}    # sym -> 最新收盘价(用于浮动盈亏)
    cum_pnl = 0.0      # 累计收益率(已平仓, 含成本)
    n_closed = 0       # 已平仓笔数
    syms = []
    round_no = 0

    while True:
        round_no += 1
        # 定时刷新币种列表 (每60轮≈30分钟), 新上架的币会被纳入
        if not syms or round_no % 60 == 1:
            try:
                syms = get_symbols(args.min_qv)
                log(f"币种列表刷新: {len(syms)} 个 USDT 永续 (已排除10大市值币) | 当前持仓 {len(active)} 个")
            except Exception as e:
                log(f"获取币种列表失败: {e}")

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {}
            for s in syms:
                # 冷启动: replay-start 模式用 replay_depth 回放历史; 否则用 limit 预热指标即可
                if s not in last_ts:
                    depth = args.replay_depth if replay_start_ms is not None else args.limit
                else:
                    depth = args.limit
                futs[ex.submit(scan_coin, s, depth, active, busy_until, last_ts.get(s))] = s
            for fut in as_completed(futs):
                s = futs[fut]
                try:
                    events, sig, b_until, new_last, last_close = fut.result()
                except Exception:
                    continue
                busy_until[s] = b_until
                if new_last is not None:
                    last_ts[s] = new_last
                if last_close is not None:
                    last_price[s] = last_close

                # 冷启动不回放, 无静默段, 直接推送; replay-start 模式用时间过滤
                do_push = True

                for ev in events:
                    if ev[0] == "open":
                        osig = ev[1]
                        osig["no"] = next_no()   # 静默段也占号, 保证后续出场推送有编号
                        if not do_push:
                            continue
                        if replay_start_ms is not None and osig["bar_ts"] < replay_start_ms:
                            continue
                        push_entry(osig["no"], osig["sym"], osig["dir"], osig["entry_px"],
                                   osig["bar_ts"])
                    else:  # "exit"
                        esig, ex = ev[1], ev[2]
                        if not do_push:
                            continue
                        reason, exit_px, exit_ts, held = ex
                        if replay_start_ms is not None and exit_ts < replay_start_ms:
                            continue
                        pos = 1 if esig["dir"] == "做多" else -1
                        pnl = (exit_px - esig["entry_px"]) / esig["entry_px"] * 100 * pos - COST_PCT
                        n_closed += 1
                        cum_pnl += pnl
                        push_exit(esig["no"], esig["sym"], esig["dir"], esig["entry_px"],
                                  exit_px, exit_ts, reason, held, pnl, cum_pnl, n_closed)

                if sig is None:
                    active.pop(s, None)
                else:
                    active[s] = sig

        elapsed = time.time() - t0
        log(f"第{round_no}轮扫描完成 ({len(syms)}币, 持仓{len(active)}, 耗时{elapsed:.0f}s)")
        # 输出当前持仓浮动盈亏(按编号排序)
        if active:
            parts = []
            pnls = []
            for sym, sig in sorted(active.items(), key=lambda x: x[1].get("no") or ""):
                if sym in last_price and sig.get("no"):
                    pos = 1 if sig["dir"] == "做多" else -1
                    pnl = (last_price[sym] - sig["entry_px"]) / sig["entry_px"] * 100 * pos - COST_PCT
                    parts.append(f"#{sig['no']} {pnl:+.2f}%")
                    pnls.append(pnl)
            if parts:
                total_pnl = sum(pnls)
                log(f"持仓盈亏{total_pnl:+.2f}% : {' | '.join(parts)}")
        if args.once:
            break
        time.sleep(max(1.0, args.interval - elapsed))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("监控已停止")
