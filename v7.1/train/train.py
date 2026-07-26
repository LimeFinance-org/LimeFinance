# -*- coding: utf-8 -*-
"""
策略回测脚本 - 1m+3m双周期共振 + 全参数扫描 (mom/vol/tp/sl)
用法:
  python train.py [-months 6]        默认: 全量训练所有USDT永续合约(结果存train.json)
  python train.py -SOLUSDT [-months 6]    单币种训练

策略:
  - 5根K线: mom = (closes[-1]-closes[-4])/closes[-4]*100
  - 放量: sum(近3根量)/sum(前2根量) > 阈值
  - 1m和3m必须同向爆发才开仓（双周期共振）
  - 持仓超时: 默认30分钟强制平仓 (按当根收盘价结算, 与实盘一致)
  - 扫描参数: mom_th, vol_th, tp%, sl% 四维网格搜索 (6×7×3×5=630组)
  - 多进程并行扫描: multiprocessing.Pool 加速, MAX_WORKERS 控制进程数 (默认=CPU核数-1)
- worker进程通过 initializer 加载本币种K线一次, 之后所有任务复用 (避免每任务序列化30MB数据)
  - 默认进行参数扫描: 前3个月训练、后3个月测试，迭代Top-K抗过拟合
  - -all 模式: 全量训练所有USDT永续合约, 结果增量保存到 train.json
    断点续训: 超过 REFRESH_DAYS(默认3天) 的旧参数自动重训, 期内则跳过
"""
import sys
import os
import csv
import time
import json
import multiprocessing
import requests
from datetime import datetime

BASE = "https://fapi.binance.com"

FEE = 0.1          # 默认开+平总手续费 %
TP_PCT = 0.05      # 默认止盈 5%
SL_PCT = 0.25      # 默认止损 25%
MOM_TH = 0.7       # 默认动量阈值 % (扫描起点)
VOL_TH = 2.0       # 默认放量倍数 (扫描起点)
REFRESH_DAYS = 7   # 全量训练(-all)时, 超过此天数的旧参数自动重训, 7天内则跳过

# ===== 与实盘 receiver.py 对齐的成交价模型 (让回测最接近实盘) =====
# TP: 移动止盈单 (TRAILING_STOP_MARKET)
#     激活价 = entry × (1 ± (tp_pct + TP_ACTIVATION_BUFFER))
#     激活后从高点回撤 TP_CALLBACK 才平仓, 最差情况成交价 ≈ entry × (1 ± (tp_pct - 0.003))
# SL: 限价止损单 (STOP_LOSS_LIMIT)
#     触发价 = entry × (1 ∓ sl_pct), 限价 = 触发价 × (1 ∓ SL_SLIPPAGE) (预留滑点确保成交)
# 开仓: 市价单 (MARKET), 成交价 ≈ close × (1 ± OPEN_SLIPPAGE) (taker 滑点)
# 冷却: 平仓后 COOLDOWN_SECONDS 内同方向不开仓 (与 receiver RECENT_CLOSE_BLOCK_SECONDS 一致)
TP_ACTIVATION_BUFFER = 0.002   # 移动止盈激活价 buffer 0.2%
TP_CALLBACK = 0.005            # 移动止盈回调 0.5% (激活后从高点回撤此比例才平仓)
SL_SLIPPAGE = 0.001            # 限价止损滑点 0.1%
OPEN_SLIPPAGE = 0.0005         # 开仓市价单滑点 0.05%
COOLDOWN_SECONDS = 180         # 平仓后同方向冷却 180 秒 (与 receiver.py 一致)
MIN_TEST_TRADES = 15           # 测试集最小交易笔数 (与 pusher.py MIN_TEST_TRADES 一致, 统计可靠性门槛)
# 多进程并行扫描: 每个币1470组参数扫描用多进程加速 (Python GIL限制纯CPU计算, 必须用进程而非线程)
# 自动检测 CPU 核数: 优先用物理核数 (避免超线程导致机器卡死), 兜底用逻辑核数
# 留 1 核给主进程 + 系统, 至少 1 个 worker
# 可通过命令行 -workers N 覆盖
def _detect_cpu_count():
    """获取物理CPU核数, 失败则回退到逻辑核数"""
    try:
        # Windows: wmic 已废弃, 改用 PowerShell
        if sys.platform == "win32":
            import subprocess
            r = subprocess.run(
                ["powershell", "-Command",
                 "(Get-CimInstance Win32_Processor).NumberOfCores"],
                capture_output=True, text=True, timeout=5)
            # 多CPU服务器会返回多行, 求和
            cores = [int(x.strip()) for x in r.stdout.strip().split("\n") if x.strip().isdigit()]
            if cores:
                return sum(cores)
    except Exception:
        pass
    # 兜底: 逻辑核数 (含超线程)
    return os.cpu_count() or 4


_PHYSICAL_CPU = _detect_cpu_count()
MAX_WORKERS = max(1, _PHYSICAL_CPU - 1)


_LOG_FP = None  # 日志文件句柄, init_logging() 初始化

def log(msg):
    """输出日志到控制台和文件(如已初始化)"""
    print(msg, flush=True)
    if _LOG_FP:
        try:
            _LOG_FP.write(f"{msg}\n")
            _LOG_FP.flush()
        except Exception:
            pass


def init_logging(base_dir):
    """初始化日志文件, 同时输出到控制台和 logs/train_YYYYMMDD_HHMMSS.log"""
    global _LOG_FP
    log_dir = os.path.join(base_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"train_{log_ts}.log")
    _LOG_FP = open(log_path, "w", encoding="utf-8")
    return log_path


def log_analysis_csv(base_dir, result):
    """将单个币种训练结果追加到 CSV 分析日志 (方便 Excel 分析, utf-8-sig 兼容 Excel 中文)"""
    csv_path = os.path.join(base_dir, "logs", "train_analysis.csv")
    file_exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
    with open(csv_path, "a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "trained_at", "symbol", "status", "rounds",
                "mom_th", "vol_th", "tp_pct(%)", "sl_pct(%)",
                "train_trades", "train_winrate(%)", "train_cum(%)",
                "test_trades", "test_winrate(%)", "test_cum(%)",
                "reason"
            ])
        if result:
            tp = result.get("tp_pct"); sl = result.get("sl_pct")
            tr_wr = result.get("train_winrate"); tr_cum = result.get("train_cum")
            te_wr = result.get("test_winrate"); te_cum = result.get("test_cum")
            writer.writerow([
                result.get("trained_at", ""),
                result.get("symbol", ""),
                result.get("status", ""),
                result.get("round", ""),
                result.get("mom_th", ""),
                result.get("vol_th", ""),
                f"{tp*100:.1f}" if tp is not None else "",
                f"{sl*100:.1f}" if sl is not None else "",
                result.get("train_trades", ""),
                f"{tr_wr:.1f}" if tr_wr is not None else "",
                f"{tr_cum:.2f}" if tr_cum is not None else "",
                result.get("test_trades", ""),
                f"{te_wr:.1f}" if te_wr is not None else "",
                f"{te_cum:.2f}" if te_cum is not None else "",
                result.get("reason", ""),
            ])


# ==================== 参数解析 ====================

def parse_args():
    """解析命令行参数
    用法:
      python train.py              [-months 6]   默认: 全量训练所有USDT永续合约
      python train.py -SOLUSDT    [-months 6]   单币种训练
      python train.py -all        [-months 6]   显式指定全量训练 (等同默认)
      python train.py -workers 8  [-months 6]    指定并行进程数 (默认=物理CPU-1)
    """
    symbol = None
    months = 6
    all_mode = False
    workers = None  # None=用默认自动检测
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-months", "--months") and i + 1 < len(args):
            months = int(args[i + 1])
            i += 2
            continue
        if a in ("-all", "--all"):
            all_mode = True
            i += 1
            continue
        if a in ("-workers", "--workers") and i + 1 < len(args):
            workers = int(args[i + 1])
            i += 2
            continue
        s = a.lstrip("-").upper()
        if s:
            symbol = s
        i += 1
    # 默认行为: 无参数时全量训练 (无需显式 -all)
    if not all_mode and not symbol:
        all_mode = True
    if symbol and not symbol.endswith("USDT"):
        symbol += "USDT"
    return symbol, months, all_mode, workers


# ==================== 币种筛选 (全量训练用) ====================

def fetch_all_symbols():
    """从 /fapi/v1/exchangeInfo 获取所有符合条件的 USDT 永续合约
    筛选条件:
      - contractType == PERPETUAL (永续合约)
      - quoteAsset == USDT (USDT本位)
      - status == TRADING (交易中)
      - 排除杠杆代币: baseAsset 含 BULL/BEAR/UP/DOWN
    """
    r = requests.get(f"{BASE}/fapi/v1/exchangeInfo", timeout=15)
    data = r.json()
    symbols = []
    for s in data.get("symbols", []):
        if s.get("contractType") != "PERPETUAL":
            continue
        if s.get("quoteAsset") != "USDT":
            continue
        if s.get("status") != "TRADING":
            continue
        base = s.get("baseAsset", "")
        # 杠杆代币命名通常为 BTCUP/BTCDOWN/ETHBULL/ETHBEAR 等
        if any(tag in base for tag in ("BULL", "BEAR", "UP", "DOWN")):
            continue
        symbols.append(s["symbol"])
    return sorted(symbols)


# ==================== K线获取（带本地缓存） ====================

# PyInstaller 打包后 __file__ 指向临时解压目录, 用 sys.executable 取 exe 所在目录
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "kline_data")

def cache_file(symbol, interval="1m"):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, f"kline_cache_{symbol}_{interval}.csv")


def load_cache(symbol, interval="1m"):
    path = cache_file(symbol, interval)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", newline="") as f:
        for r in csv.reader(f):
            rows.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])])
    return rows


def save_cache(symbol, rows, interval="1m"):
    with open(cache_file(symbol, interval), "w", newline="") as f:
        w = csv.writer(f)
        w.writerows(rows)


def fetch_klines(symbol, start_ms, end_ms, interval="1m"):
    """分页拉取 [start_ms, end_ms) 的K线, 返回 [open_time, o, h, l, c, v]
    日志策略: 拉取过程中静默, 完成后由调用方打印汇总 (避免510币种×5页=2550行噪音)
    """
    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
    out = []
    cur = start_ms
    pages = 0
    while cur < end_ms:
        try:
            r = requests.get(f"{BASE}/fapi/v1/klines", params={
                "symbol": symbol, "interval": interval,
                "startTime": cur, "endTime": end_ms, "limit": 1500,
            }, timeout=10)
            data = r.json()
        except Exception as e:
            log(f"  {symbol} {interval} 拉取失败 {e}, 3秒后重试...")
            time.sleep(3)
            continue
        if isinstance(data, dict):  # 错误响应(如后端超时), 重试
            log(f"  {symbol} {interval} API错误: {data}, 3秒后重试...")
            time.sleep(3)
            continue
        if not data:
            break
        for k in data:
            out.append([int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])])
        cur = int(data[-1][0]) + interval_ms
        pages += 1
        if len(data) < 1500:
            break
        time.sleep(0.15)
    return out


def get_klines(symbol, months, interval="1m"):
    now_ms = int(time.time() * 1000) // 60000 * 60000
    start_ms = now_ms - months * 30 * 86400 * 1000

    interval_ms = {"1m": 60000, "3m": 180000, "5m": 300000}[interval]
    cached = load_cache(symbol, interval)
    if cached:
        # 补前段: 缓存起点晚于所需起点
        if cached[0][0] > start_ms:
            front = fetch_klines(symbol, start_ms, cached[0][0], interval)
            cached = front + cached
        # 补尾部
        tail_start = cached[-1][0] + interval_ms
        if tail_start < now_ms:
            cached += fetch_klines(symbol, tail_start, now_ms, interval)
        save_cache(symbol, cached, interval)
        rows = [k for k in cached if k[0] >= start_ms]
        log(f"  {symbol} {interval}: 缓存补全完成, 共{len(rows)}根 "
            f"({datetime.fromtimestamp(rows[0][0]/1000).strftime('%Y-%m-%d')} ~ "
            f"{datetime.fromtimestamp(rows[-1][0]/1000).strftime('%Y-%m-%d %H:%M')})")
        return rows

    rows = fetch_klines(symbol, start_ms, now_ms, interval)
    save_cache(symbol, rows, interval)
    log(f"  {symbol} {interval}: 全量拉取完成, 共{len(rows)}根 "
        f"({datetime.fromtimestamp(rows[0][0]/1000).strftime('%Y-%m-%d')} ~ "
        f"{datetime.fromtimestamp(rows[-1][0]/1000).strftime('%Y-%m-%d %H:%M')})")
    return rows


# ==================== 回测核心 ====================

def compute_signal(closes, volumes, mom_th, vol_th):
    """根据5根K线计算方向, 返回 (direction, mom, vol_ratio)
    mom = (closes[-1]-closes[-4])/closes[-4]*100 → 3根K线跨度(3分钟)的价格动量
    vol_ratio = 近3根量 / 前2根量 → 5根K线的放量对比
    mom_th/vol_th 必传 (多进程下不能依赖全局变量, 避免worker内任务间状态污染)"""
    mom = (closes[-1] - closes[-4]) / closes[-4] * 100
    early_vol = volumes[0] + volumes[1]
    recent_vol = volumes[2] + volumes[3] + volumes[4]
    vol_ratio = recent_vol / early_vol if early_vol > 0 else 0
    if mom > mom_th and vol_ratio > vol_th:
        return "LONG", mom, vol_ratio
    elif mom < -mom_th and vol_ratio > vol_th:
        return "SHORT", mom, vol_ratio
    return None, mom, vol_ratio


def build_alignment(klines_1m, klines_target, interval_ms):
    """构建对齐: align[i] = 1m第i根K线收盘时最近已收盘的target蜡烛索引"""
    align = [-1] * len(klines_1m)
    j = 0
    for i in range(len(klines_1m)):
        t_1m_close = klines_1m[i][0] + 60000
        while j < len(klines_target) and klines_target[j][0] + interval_ms <= t_1m_close:
            j += 1
        align[i] = j - 1
    return align


def check_exit(pos, t, o, h, l, c, cum, trades, symbol, tp_pct, sl_pct, fee, max_hold_ms):
    """检查持仓止盈止损, 返回 (new_pos, new_cum, new_trades) 或原值
    tp_pct/sl_pct/fee 显式传入, 避免依赖全局变量(多进程安全)
    max_hold_ms: 最大持仓时间(毫秒), 超时按当根收盘价强平 (与实盘30分钟强平一致)

    成交价模型与实盘 receiver.py 对齐:
    - TP: 移动止盈单, 激活价 = entry×(1±(tp_pct+buffer)), 成交价 ≈ entry×(1±(tp_pct-0.003))
    - SL: 限价止损单, 触发价 = entry×(1∓sl_pct), 成交价 = entry×(1∓(sl_pct+slippage))
    注: 同根K线TP/SL均可能触发时, 保守按止损优先 (无法从OHLC判断先后)"""
    entry = pos["entry"]
    # TP 净回调 = 回调 - buffer (激活价预留 buffer 抵消部分回调)
    tp_net = TP_CALLBACK - TP_ACTIVATION_BUFFER  # 0.003
    if pos["direction"] == "LONG":
        tp_trigger = entry * (1 + tp_pct + TP_ACTIVATION_BUFFER)  # 激活价
        tp_fill    = entry * (1 + tp_pct - tp_net)                 # 最差成交价
        sl_trigger = entry * (1 - sl_pct)                          # 触发价
        sl_fill    = entry * (1 - sl_pct - SL_SLIPPAGE)            # 限价成交价
        hit_sl = l <= sl_trigger
        hit_tp = h >= tp_trigger
    else:
        tp_trigger = entry * (1 - tp_pct - TP_ACTIVATION_BUFFER)
        tp_fill    = entry * (1 - tp_pct + tp_net)
        sl_trigger = entry * (1 + sl_pct)
        sl_fill    = entry * (1 + sl_pct + SL_SLIPPAGE)
        hit_sl = h >= sl_trigger
        hit_tp = l <= tp_trigger
    if hit_sl:
        exit_price, result = sl_fill, "止损"
        pnl = (sl_fill - entry) / entry * 100 - fee
    elif hit_tp:
        exit_price, result = tp_fill, "止盈"
        pnl = (tp_fill - entry) / entry * 100 - fee
    elif max_hold_ms > 0 and (t - pos["entry_ts"]) >= max_hold_ms:
        # 超时强平: 按当根收盘价结算 (K线内已未触发TP/SL)
        exit_price, result = c, "超时强平"
        if pos["direction"] == "LONG":
            pnl = (c - entry) / entry * 100 - fee
        else:
            pnl = (entry - c) / entry * 100 - fee
    else:
        return pos, cum, trades
    cum += pnl
    trades.append({
        "symbol": symbol, "open_time": pos["entry_time"],
        "direction": pos["direction"], "entry": pos["entry"],
        "close_time": datetime.fromtimestamp(t / 1000),
        "result": result, "exit": exit_price, "pnl": pnl, "cum": cum,
    })
    return None, cum, trades


def force_close(pos, klines_1m, cum, trades, symbol, fee):
    """强平未平仓持仓 (fee 显式传入)"""
    if not pos:
        return cum, trades
    last = klines_1m[-1]
    c = last[4]
    if pos["direction"] == "LONG":
        pnl = (c - pos["entry"]) / pos["entry"] * 100 - fee
    else:
        pnl = (pos["entry"] - c) / pos["entry"] * 100 - fee
    cum += pnl
    trades.append({
        "symbol": symbol, "open_time": pos["entry_time"],
        "direction": pos["direction"], "entry": pos["entry"],
        "close_time": datetime.fromtimestamp(last[0] / 1000),
        "result": "到期强平", "exit": c, "pnl": pnl, "cum": cum,
    })
    return cum, trades


def open_position(direction, entry, t, tp_pct, sl_pct):
    """返回持仓字典 (tp_pct/sl_pct 显式传入)
    entry_ts 保留原始毫秒时间戳, 供超时强平判断使用"""
    if direction == "LONG":
        tp, sl = entry * (1 + tp_pct), entry * (1 - sl_pct)
    else:
        tp, sl = entry * (1 - tp_pct), entry * (1 + sl_pct)
    return {"direction": direction, "entry": entry,
            "entry_ts": t,
            "entry_time": datetime.fromtimestamp(t / 1000), "tp": tp, "sl": sl}


def backtest_resonance(symbol, klines_1m, klines_frames, mom_th, vol_th, tp_pct, sl_pct, fee=FEE, max_hold_ms=30*60*1000):
    """1m+确认周期必须同向爆发才开仓
    所有策略参数显式传入, 多进程下可安全并发执行
    max_hold_ms: 最大持仓时间(毫秒), 默认30分钟, 超时按收盘价强平 (与实盘一致)

    成交价模型与实盘对齐:
    - 开仓: 市价单, entry = close × (1 ± OPEN_SLIPPAGE) (taker 滑点)
    - TP/SL: 见 check_exit (移动止盈 + 限价止损)
    - 冷却: 平仓后 COOLDOWN_SECONDS 内同方向不开仓 (与 receiver.py 一致)"""
    trades = []
    pos = None
    cum = 0.0
    cooldown_ms = COOLDOWN_SECONDS * 1000
    last_close_ts = {}  # {direction: 平仓时间戳(ms)}, 同币种同方向冷却

    interval_ms_map = {"1m": 60000, "3m": 180000, "5m": 300000}
    alignments = {}
    for fn, kl in klines_frames.items():
        alignments[fn] = build_alignment(klines_1m, kl, interval_ms_map[fn])

    for i in range(4, len(klines_1m)):
        t, o, h, l, c, v = klines_1m[i]

        if pos:
            prev_dir = pos["direction"]
            pos, cum, trades = check_exit(pos, t, o, h, l, c, cum, trades, symbol, tp_pct, sl_pct, fee, max_hold_ms)
            if pos is None:
                # 刚平仓, 登记冷却时间 (同币种同方向)
                last_close_ts[prev_dir] = t
            continue

        # 1m信号
        c1 = [klines_1m[j][4] for j in range(i - 4, i + 1)]
        v1 = [klines_1m[j][5] for j in range(i - 4, i + 1)]
        d1, _, _ = compute_signal(c1, v1, mom_th, vol_th)
        if not d1:
            continue

        # P2: 冷却期检查 — 同币种同方向平仓后 COOLDOWN_SECONDS 内不开仓
        if d1 in last_close_ts and (t - last_close_ts[d1]) < cooldown_ms:
            continue

        # 逐级确认: 所有确认周期必须同向
        ok = True
        for fn, kl in klines_frames.items():
            idx = alignments[fn][i]
            if idx < 4:
                ok = False
                break
            cf = [kl[j][4] for j in range(idx - 4, idx + 1)]
            vf = [kl[j][5] for j in range(idx - 4, idx + 1)]
            df, _, _ = compute_signal(cf, vf, mom_th, vol_th)
            if df != d1:
                ok = False
                break
        if not ok:
            continue

        # P1+P2: 开仓价用当根极值 + 市价滑点 (保守估计实盘最差成交价)
        #   LONG  → 当根最高价 (买入最差价) + taker 滑点
        #   SHORT → 当根最低价 (卖出最差价) - taker 滑点
        if d1 == "LONG":
            entry_price = h * (1 + OPEN_SLIPPAGE)
        else:
            entry_price = l * (1 - OPEN_SLIPPAGE)
        pos = open_position(d1, entry_price, t, tp_pct, sl_pct)

    cum, trades = force_close(pos, klines_1m, cum, trades, symbol, fee)
    return trades


# ==================== 参数扫描 ====================

def split_klines(klines, split_ts):
    """按时间戳切分K线: 返回 (train_klines, test_klines)"""
    train = [k for k in klines if k[0] < split_ts]
    test = [k for k in klines if k[0] >= split_ts]
    return train, test


# ==================== 多进程 worker (PyInstaller --onefile 兼容) ====================
# PyInstaller --onefile 下 Pool 的 initializer 不可靠 (子进程 _WORKER 为空)
# 改为 worker 函数自己从缓存文件懒加载 K线, 首次任务时读磁盘, 之后复用进程内缓存
_WORKER = {}  # 进程内全局: key/symbol/klines_1m/klines_3m
import traceback as _traceback


def _ensure_loaded(symbol, split_ts, subset):
    """懒加载: 首次调用时从缓存文件读 K线并按 split_ts 切分。
    之后同进程内同 symbol+subset+split_ts 的任务直接复用进程内缓存。
    subset: 'train' (k[0] < split_ts) 或 'test' (k[0] >= split_ts) 或 'all' (不切分)"""
    cache_key = f"{symbol}_{subset}_{split_ts}"
    if _WORKER.get("cache_key") == cache_key:
        return
    # 从磁盘读完整 K线 (get_klines 调用时已保存到缓存文件)
    full_1m = load_cache(symbol, "1m")
    full_3m = load_cache(symbol, "3m")
    if split_ts > 0 and subset == "train":
        kl1m = [k for k in full_1m if k[0] < split_ts]
        kl3m = [k for k in full_3m if k[0] < split_ts]
    elif split_ts > 0 and subset == "test":
        kl1m = [k for k in full_1m if k[0] >= split_ts]
        kl3m = [k for k in full_3m if k[0] >= split_ts]
    else:
        kl1m, kl3m = full_1m, full_3m
    _WORKER["cache_key"] = cache_key
    _WORKER["symbol"] = symbol
    _WORKER["klines_1m"] = kl1m
    _WORKER["klines_3m"] = kl3m
    _WORKER["pid"] = multiprocessing.current_process().pid



def _run_backtest(args):
    """单个参数组合的回测任务 (在 worker 进程内执行)
    args: (symbol, mt, vt, tp, sl, split_ts, subset) 七元组
    返回: (cum, n, wr, mt, vt, tp, sl) 或 (0.0, 0, 0.0, mt, vt, tp, sl) 无交易时"""
    try:
        symbol, mt, vt, tp, sl, split_ts, subset = args
        _ensure_loaded(symbol, split_ts, subset)
        klines_1m = _WORKER["klines_1m"]
        klines_3m = _WORKER["klines_3m"]
        trades = backtest_resonance(symbol, klines_1m, {"3m": klines_3m},
                                    mom_th=mt, vol_th=vt, tp_pct=tp, sl_pct=sl, fee=FEE)
        if trades:
            n = len(trades)
            cum = trades[-1]["cum"]
            wins = sum(1 for t in trades if t["pnl"] > 0)
            wr = wins / n * 100 if n else 0
            return (cum, n, wr, mt, vt, tp, sl)
        return (0.0, 0, 0.0, mt, vt, tp, sl)
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        try:
            err_log = os.path.join(BASE_DIR, f"worker_error.log")
            with open(err_log, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now()}] _run_backtest pid={multiprocessing.current_process().pid} "
                        f"args={args} err={err_msg}\n{_traceback.format_exc()}\n")
        except Exception:
            pass
        raise


def _run_backtest_with_train(args):
    """测试集回测任务, 同时携带训练集指标便于后续筛选
    args: (symbol, mt, vt, tp, sl, tr_cum, tr_n, tr_wr, split_ts) 九元组
    返回: (mt, vt, tp, sl, tr_cum, tr_n, tr_wr, te_cum, te_n, te_wr)"""
    try:
        symbol, mt, vt, tp, sl, tr_cum, tr_n, tr_wr, split_ts = args
        _ensure_loaded(symbol, split_ts, "test")
        klines_1m = _WORKER["klines_1m"]
        klines_3m = _WORKER["klines_3m"]
        test_trades = backtest_resonance(symbol, klines_1m, {"3m": klines_3m},
                                         mom_th=mt, vol_th=vt, tp_pct=tp, sl_pct=sl, fee=FEE)
        if test_trades:
            te_n = len(test_trades)
            te_cum = test_trades[-1]["cum"]
            te_wins = sum(1 for t in test_trades if t["pnl"] > 0)
            te_wr = te_wins / te_n * 100 if te_n else 0
        else:
            te_n, te_cum, te_wr = 0, 0.0, 0.0
        return (mt, vt, tp, sl, tr_cum, tr_n, tr_wr, te_cum, te_n, te_wr)
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        try:
            err_log = os.path.join(BASE_DIR, f"worker_error.log")
            with open(err_log, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now()}] _run_backtest_with_train pid={multiprocessing.current_process().pid} "
                        f"args={args} err={err_msg}\n{_traceback.format_exc()}\n")
        except Exception:
            pass
        raise


def param_sweep(symbol, klines_1m, klines_3m, train_months=0):
    """网格扫描 MOM_TH × VOL_TH × TP_PCT × SL_PCT, 找最优参数组合。
       如果 train_months>0, 则前train_months训练、后(总-train_months)测试。
       多进程并行: 阶段1(1008组)和阶段2(每轮5个)都用 multiprocessing.Pool 加速"""
    global MOM_TH, VOL_TH, TP_PCT, SL_PCT
    mom_range = [0.3, 0.5, 0.7, 1.0, 1.5, 2.0]
    vol_range = [1.2, 1.5, 1.8, 2.0, 2.5, 3.0, 4.0]
    tp_range  = [0.03, 0.035, 0.04]
    sl_range  = [0.04, 0.045, 0.05, 0.055, 0.06]

    if train_months > 0:
        # 训练/测试集分离: 按时间切分
        split_ts = klines_1m[0][0] + train_months * 30 * 86400 * 1000
        train_1m, test_1m = split_klines(klines_1m, split_ts)
        train_3m, test_3m = split_klines(klines_3m, split_ts)
        log(f"\n训练/测试分离: 训练{len(train_1m)}根1m, 测试{len(test_1m)}根1m")
        if len(train_1m) < 5 or len(test_1m) < 5:
            log(f"  训练集或测试集数据不足 (需>=5根), 跳过")
            return [], {}
        log(f"  训练期: {datetime.fromtimestamp(train_1m[0][0]/1000)} ~ {datetime.fromtimestamp(train_1m[-1][0]/1000)}")
        log(f"  测试期: {datetime.fromtimestamp(test_1m[0][0]/1000)} ~ {datetime.fromtimestamp(test_1m[-1][0]/1000)}")
        subset_train = "train"
    else:
        train_1m, train_3m = klines_1m, klines_3m
        test_1m, test_3m = None, None
        split_ts = 0
        subset_train = "all"

    # --- 阶段1: 训练集扫描 (多进程并行) ---
    log("\n========== 阶段1: 训练集参数扫描 ==========")
    total = len(mom_range) * len(vol_range) * len(tp_range) * len(sl_range)
    # 每个 worker 任务携带 (symbol, mt, vt, tp, sl, split_ts, subset)
    # worker 进程自己从缓存文件懒加载 K线, 避免 initializer 在 PyInstaller 下失效
    all_params = [(symbol, mt, vt, tp, sl, split_ts, subset_train)
                  for mt in mom_range
                  for vt in vol_range
                  for tp in tp_range
                  for sl in sl_range]
    results = []

    t0 = time.time()
    if MAX_WORKERS > 1:
        log(f"  并行扫描: {MAX_WORKERS} 进程 × {total} 参数组合")
        log(f"  [DEBUG] 创建 Pool (无 initializer, worker 自加载缓存文件)")
        completed = 0
        try:
            pool = multiprocessing.Pool(processes=MAX_WORKERS)
        except Exception as e:
            log(f"  ✗ Pool 创建失败: {type(e).__name__}: {e}")
            import traceback as tb
            log(tb.format_exc())
            log(f"  回退到串行模式")
            pool = None

        if pool is not None:
            try:
                async_results = [pool.apply_async(_run_backtest, (p,)) for p in all_params]
                for ar in async_results:
                    completed += 1
                    try:
                        cum, n, wr, mt, vt, tp, sl = ar.get()
                    except Exception as e:
                        log(f"  ✗ worker 任务异常 (第{completed}个): {type(e).__name__}: {e}")
                        import traceback as tb
                        log(tb.format_exc())
                        # 跳过这个任务, 继续下一个
                        continue
                    if n > 0:
                        results.append((cum, n, wr, mt, vt, tp, sl))
                    if completed % 50 == 0 or completed == total:
                        elapsed = time.time() - t0
                        eta = elapsed / completed * (total - completed) if completed else 0
                        log(f"  进度 [{completed}/{total}] 已用{elapsed:.0f}s 剩余~{eta:.0f}s " +
                            f"(有交易{len(results)}组)")
            finally:
                pool.close()
                pool.join()
        else:
            # 串行兜底
            log(f"  串行扫描: {total} 参数组合")
            for idx, p in enumerate(all_params, 1):
                _, mt, vt, tp, sl, _, _ = p
                trades = backtest_resonance(symbol, train_1m, {"3m": train_3m},
                                            mom_th=mt, vol_th=vt, tp_pct=tp, sl_pct=sl, fee=FEE)
                if trades:
                    n = len(trades)
                    cum = trades[-1]["cum"]
                    wins = sum(1 for t in trades if t["pnl"] > 0)
                    wr = wins / n * 100 if n else 0
                    results.append((cum, n, wr, mt, vt, tp, sl))
                if idx % 50 == 0 or idx == total:
                    log(f"  进度 [{idx}/{total}] (有交易{len(results)}组)")
    else:
        # 串行兜底 (MAX_WORKERS=1 时)
        log(f"  串行扫描: {total} 参数组合")
        for idx, p in enumerate(all_params, 1):
            _, mt, vt, tp, sl, _, _ = p
            trades = backtest_resonance(symbol, train_1m, {"3m": train_3m},
                                        mom_th=mt, vol_th=vt, tp_pct=tp, sl_pct=sl, fee=FEE)
            if trades:
                n = len(trades)
                cum = trades[-1]["cum"]
                wins = sum(1 for t in trades if t["pnl"] > 0)
                wr = wins / n * 100 if n else 0
                results.append((cum, n, wr, mt, vt, tp, sl))
            if idx % 50 == 0 or idx == total:
                log(f"  进度 [{idx}/{total}] (有交易{len(results)}组)")
    elapsed1 = time.time() - t0
    log(f"  阶段1完成: 用时{elapsed1:.1f}s, 有交易{len(results)}组")

    results.sort(key=lambda x: x[0], reverse=True)

    log(f"\n========== 训练集 Top 20 (按累计收益排序) ==========")
    log(f"{'排名':<5}{'mom':<8}{'vol':<8}{'tp':<8}{'sl':<8}{'交易数':<8}{'胜率':<8}{'累计收益':<12}")
    log("-" * 70)
    for rank, (cum, n, wr, mt, vt, tp, sl) in enumerate(results[:20], 1):
        log(f"{rank:<5}{mt:<8}{vt:<8}{tp*100:<8.0f}{sl*100:<8.0f}{n:<8}{wr:<8.1f}{cum:<+12.2f}%")

    # --- 阶段2: 迭代式 Top-K 投票抗过拟合 (多进程并行每轮5个候选) ---
    # 每轮取训练集 Top5 (排除已黑名单), 在测试集验证全部5个
    # 通过条件: test_cum > 0 且 test_cum >= train_cum * 0.5
    # 若无通过者, 将这5个加入黑名单继续下一轮, 最多100轮
    if test_1m and results:
        MAX_ROUNDS = 100
        TOP_K = 5
        blacklisted = set()
        final_pick = None  # dict: mom_th/vol_th/tp_pct/sl_pct/train_*/test_*/round/status
        t2_start = time.time()

        for round_num in range(1, MAX_ROUNDS + 1):
            # 候选 = 训练集排序后排除黑名单的 TopK
            candidates = [r for r in results if (r[3], r[4], r[5], r[6]) not in blacklisted][:TOP_K]
            if not candidates:
                log(f"\n第{round_num}轮: 所有参数已尝试完毕, 无可用候选")
                break

            log(f"\n========== 第{round_num}轮: 测试 Top{len(candidates)} 候选 ==========")
            log(f"{'mom':<8}{'vol':<8}{'tp':<8}{'sl':<8}{'训练收益':<12}{'测试笔数':<10}{'测试胜率':<10}{'测试收益':<12}")
            log("-" * 78)

            # 构造测试任务: (symbol, mt, vt, tp, sl, tr_cum, tr_n, tr_wr, split_ts)
            # worker 自己从缓存文件读测试集 K线 (split_ts 切分)
            test_tasks = [(symbol, r[3], r[4], r[5], r[6], r[0], r[1], r[2], split_ts) for r in candidates]
            test_results = []

            if MAX_WORKERS > 1 and len(test_tasks) > 1:
                # 并行: 每轮新建池 (无 initializer, worker 自加载)
                log(f"  [DEBUG] 阶段2创建 Pool: processes={min(MAX_WORKERS, len(test_tasks))} (worker 自加载)")
                try:
                    pool = multiprocessing.Pool(processes=min(MAX_WORKERS, len(test_tasks)))
                    async_results = [pool.apply_async(_run_backtest_with_train, (t,)) for t in test_tasks]
                    test_results = []
                    for i, ar in enumerate(async_results):
                        try:
                            test_results.append(ar.get())
                        except Exception as e:
                            log(f"  ✗ 阶段2 worker 任务异常 (第{i+1}个): {type(e).__name__}: {e}")
                            import traceback as tb
                            log(tb.format_exc())
                    pool.close()
                    pool.join()
                except Exception as e:
                    log(f"  ✗ 阶段2 Pool 创建失败, 回退串行: {type(e).__name__}: {e}")
                    test_results = [_run_backtest_with_train(t) for t in test_tasks]
            else:
                # 串行兜底
                for t in test_tasks:
                    test_results.append(_run_backtest_with_train(t))

            for r in test_results:
                mt, vt, tp, sl, tr_cum, tr_n, tr_wr, te_cum, te_n, te_wr = r
                log(f"{mt:<8}{vt:<8}{tp*100:<8.0f}{sl*100:<8.0f}{tr_cum:<+12.2f}{te_n:<10}{te_wr:<10.1f}{te_cum:<+12.2f}")

            # 筛选通过者: test_cum > 0 且 test_cum >= train_cum * 0.5 且 test_trades >= MIN_TEST_TRADES
            passed = [r for r in test_results
                      if r[7] > 0 and r[7] >= r[4] * 0.5 and r[8] >= MIN_TEST_TRADES]

            if passed:
                # 通过者中选测试集收益最高的
                passed.sort(key=lambda x: x[7], reverse=True)
                mt, vt, tp, sl, tr_cum, tr_n, tr_wr, te_cum, te_n, te_wr = passed[0]
                final_pick = {
                    "mom_th": mt, "vol_th": vt, "tp_pct": tp, "sl_pct": sl,
                    "train_cum": tr_cum, "train_trades": tr_n, "train_winrate": tr_wr,
                    "test_cum": te_cum, "test_trades": te_n, "test_winrate": te_wr,
                    "round": round_num, "status": "passed",
                }
                log(f"\n  ✓ 第{round_num}轮找到通过参数: mom={mt} vol={vt} tp={tp*100:.0f}% sl={sl*100:.0f}%")
                log(f"    训练: {tr_n}笔 {tr_wr:.1f}% {tr_cum:+.2f}%")
                log(f"    测试: {te_n}笔 {te_wr:.1f}% {te_cum:+.2f}%")
                log(f"    条件: test>0 ✓ | test>=train*0.5 ({te_cum:+.2f}% >= {tr_cum*0.5:+.2f}%) ✓")
                break
            else:
                log(f"\n  ✗ 第{round_num}轮无参数通过 (需 test>0 且 test>=train*0.5)")
                log(f"  将本轮Top{len(candidates)}加入黑名单, 继续下一轮...")
                blacklisted.update((r[3], r[4], r[5], r[6]) for r in candidates)

        elapsed2 = time.time() - t2_start
        log(f"\n  阶段2完成: 用时{elapsed2:.1f}s ({round_num}轮)")

        # 兜底: 100轮无通过者, 回退到训练集Top1 (标记为 fallback)
        if not final_pick and results:
            log(f"\n✗ {MAX_ROUNDS}轮内未找到满足条件的参数, 回退到训练集Top1 (过拟合风险)")
            best_cum, best_n, best_wr, best_mt, best_vt, best_tp, best_sl = results[0]
            MOM_TH, VOL_TH, TP_PCT, SL_PCT = best_mt, best_vt, best_tp, best_sl
            final_pick = {
                "mom_th": best_mt, "vol_th": best_vt, "tp_pct": best_tp, "sl_pct": best_sl,
                "train_cum": best_cum, "train_trades": best_n, "train_winrate": best_wr,
                "test_cum": 0.0, "test_trades": 0, "test_winrate": 0.0,
                "round": 0, "status": "fallback",
            }
            log(f"  回退: mom={best_mt} vol={best_vt} tp={best_tp*100:.0f}% sl={best_sl*100:.0f}% (train {best_cum:+.2f}%)")

        # 输出最终对比表
        if final_pick:
            mt = final_pick["mom_th"]; vt = final_pick["vol_th"]
            tp = final_pick["tp_pct"]; sl = final_pick["sl_pct"]
            tr_cum = final_pick["train_cum"]; tr_n = final_pick["train_trades"]; tr_wr = final_pick["train_winrate"]
            te_cum = final_pick["test_cum"]; te_n = final_pick["test_trades"]; te_wr = final_pick["test_winrate"]
            rnd = final_pick["round"]
            MOM_TH, VOL_TH, TP_PCT, SL_PCT = mt, vt, tp, sl
            status = final_pick["status"]
            eval_str = "✓ 非过拟合" if status == "passed" else "✗ 过拟合(兜底)"
            log("")
            log(f"+{'-'*78}+")
            log(f"| {'最终参数':>12}{'mom=' + str(mt):<12}{'vol=' + str(vt):<12}{'tp=' + f'{tp*100:.0f}%':<12}{'sl=' + f'{sl*100:.0f}%':<12}{'第' + str(rnd) + '轮':<10} |")
            log(f"+{'-'*78}+")
            log(f"| {'':>12}{'笔数':<8}{'胜率':<10}{'收益':<14}{'评价':<16} |")
            log(f"| {'训练集':>12}{tr_n:<8}{tr_wr:<10.1f}{tr_cum:<+14.2f}{'基准':<16} |")
            log(f"| {'测试集':>12}{te_n:<8}{te_wr:<10.1f}{te_cum:<+14.2f}{eval_str:<16} |")
            log(f"+{'-'*78}+")

    return results, final_pick


# ==================== train.json 读写 (全量训练用) ====================

TRAIN_JSON = os.path.join(BASE_DIR, "train.json")


def load_train_json():
    """读取已训练参数: 返回 {symbol: param_dict}"""
    if not os.path.exists(TRAIN_JSON):
        return {}
    try:
        with open(TRAIN_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"  读取 train.json 失败: {e}, 视为空")
        return {}


def save_train_json(data):
    """保存训练参数到 train.json"""
    with open(TRAIN_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ==================== 单币种训练封装 ====================

def train_single_symbol(symbol, months, train_months):
    """训练单个币种, 返回结果 dict (含参数和指标) 或 None (数据不足)"""
    # 拉取K线 (get_klines 内部会打印一行汇总, 避免重复日志)
    klines_1m, klines_3m = None, None
    for f in ["1m", "3m"]:
        klines = get_klines(symbol, months, f)
        if len(klines) < 10:
            log(f"  {symbol}: {f} K线数据不足({len(klines)}根), 跳过")
            return None
        if f == "1m":
            klines_1m = klines
        else:
            klines_3m = klines

    # 参数扫描
    _, final_pick = param_sweep(symbol, klines_1m, klines_3m, train_months)

    if not final_pick:
        # 训练集完全无信号 (results为空) 或无测试集
        return {
            "symbol": symbol,
            "status": "no_signal",
            "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    # 补充元信息
    final_pick["symbol"] = symbol
    final_pick["trained_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    final_pick["train_months"] = train_months
    final_pick["test_months"] = months - train_months
    return final_pick


# ==================== MAIN ====================

if __name__ == "__main__":
    multiprocessing.freeze_support()  # PyInstaller --onefile 多进程支持
    symbol, months, all_mode, workers = parse_args()

    # 应用 -workers 参数 (覆盖自动检测值)
    if workers is not None and workers > 0:
        MAX_WORKERS = workers
    logical_cpu = os.cpu_count() or 4

    train_months = min(3, months - 1)

    # 初始化日志文件 (同时输出到控制台和 logs/train_YYYYMMDD_HHMMSS.log)
    log_path = init_logging(BASE_DIR)
    log(f"日志文件: {log_path}")
    log(f"扫描范围: mom=[0.3,0.5,0.7,1.0,1.5,2.0] vol=[1.2,1.5,1.8,2.0,2.5,3.0,4.0]")
    log(f"          tp=[3%,3.5%,4%] sl=[4%,4.5%,5%,5.5%,6%] (共{6*7*3*5}组)")
    log(f"手续费{FEE}% | 持仓上限30分钟强平")
    log(f"实盘对齐: 开仓滑点{OPEN_SLIPPAGE*100:g}% | TP激活+{TP_ACTIVATION_BUFFER*100:g}%/回调{TP_CALLBACK*100:g}% | SL滑点{SL_SLIPPAGE*100:g}% | 平仓冷却{COOLDOWN_SECONDS}s")
    log(f"多进程: MAX_WORKERS={MAX_WORKERS} "
        f"(物理CPU={_PHYSICAL_CPU}, 逻辑CPU={logical_cpu}"
        + (f", 命令行指定={workers}" if workers else ", 自动检测)"))

    if all_mode:
        # ============ 全量训练模式 ============
        log("=" * 78)
        log(f"全量训练模式 | 最近{months}个月 | 训练{train_months}月 + 测试{months-train_months}月")
        log(f"结果保存: {TRAIN_JSON}")
        log(f"刷新策略: 超过 {REFRESH_DAYS} 天的旧参数自动重训, {REFRESH_DAYS} 天内则跳过")
        log("=" * 78)

        log("获取币种列表 (/fapi/v1/exchangeInfo)...")
        symbols = fetch_all_symbols()
        log(f"筛选出 {len(symbols)} 个 USDT 永续合约 (PERPETUAL + TRADING, 排除杠杆代币)")

        train_data = load_train_json()
        log(f"已有训练结果: {len(train_data)} 个币种 (将跳过, 支持断点续训)\n")

        stats = {"passed": 0, "fallback": 0, "no_signal": 0, "failed": 0, "skipped": 0}
        for idx, sym in enumerate(symbols, 1):
            # 断点续训: 已训练且在 REFRESH_DAYS 天内的跳过, 否则重新训练
            if sym in train_data:
                existing = train_data[sym]
                trained_at_str = existing.get("trained_at")
                age_days = None
                if trained_at_str:
                    try:
                        trained_at = datetime.strptime(trained_at_str, "%Y-%m-%d %H:%M:%S")
                        age_days = (datetime.now() - trained_at).total_seconds() / 86400
                    except (ValueError, TypeError):
                        age_days = None

                if age_days is not None and age_days < REFRESH_DAYS:
                    stats["skipped"] += 1
                    log(f"[{idx}/{len(symbols)}] {sym} {age_days:.1f}天前训练(<{REFRESH_DAYS}天), 跳过 (status={existing.get('status')})")
                    continue
                elif age_days is not None:
                    log(f"[{idx}/{len(symbols)}] {sym} {age_days:.1f}天前训练(>={REFRESH_DAYS}天), 重新训练")
                else:
                    log(f"[{idx}/{len(symbols)}] {sym} trained_at异常, 重新训练")

            log("=" * 78)
            log(f"[{idx}/{len(symbols)}] === 训练 {sym} ===")
            log("=" * 78)
            try:
                result = train_single_symbol(sym, months, train_months)
                if result is None:
                    # K线数据不足
                    stats["failed"] += 1
                    train_data[sym] = {
                        "symbol": sym,
                        "status": "failed",
                        "reason": "K线数据不足",
                        "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                else:
                    status_val = result.get("status", "failed")
                    stats[status_val] = stats.get(status_val, 0) + 1
                    train_data[sym] = result
                    if result.get("status") in ("passed", "fallback"):
                        log(f"\n  ✓ {sym} 训练完成: mom={result['mom_th']} vol={result['vol_th']} "
                            f"tp={result['tp_pct']*100:.0f}% sl={result['sl_pct']*100:.0f}% | "
                            f"train {result['train_cum']:+.2f}% test {result['test_cum']:+.2f}% ({result['status']})")
                    else:
                        log(f"\n  - {sym} 无信号, 标记为 {result.get('status')}")
            except Exception as e:
                stats["failed"] += 1
                train_data[sym] = {
                    "symbol": sym,
                    "status": "failed",
                    "reason": f"异常: {e}",
                    "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                log(f"  ✗ {sym} 训练异常: {e}")

            # 每个币种训练后立即保存, 防中断丢失
            save_train_json(train_data)
            log_analysis_csv(BASE_DIR, train_data.get(sym))

        # 汇总
        log("\n" + "=" * 78)
        log("全量训练完成")
        log("=" * 78)
        log(f"总计: {len(symbols)} 个币种")
        log(f"  通过(passed):    {stats.get('passed', 0)}")
        log(f"  兜底(fallback):  {stats.get('fallback', 0)}")
        log(f"  无信号(no_signal): {stats.get('no_signal', 0)}")
        log(f"  失败(failed):    {stats.get('failed', 0)}")
        log(f"  跳过(skipped):   {stats.get('skipped', 0)} (断点续训)")
        log(f"结果文件: {TRAIN_JSON}")
        log(f"日志文件: {log_path}")
        log(f"分析CSV: {os.path.join(BASE_DIR, 'logs', 'train_analysis.csv')}")

    else:
        # ============ 单币种训练模式 ============
        # 复用 train_single_symbol, 结果也写入 train.json (与 -all 模式行为一致)
        log(f"回测 {symbol} | 最近{months}个月 | 共振模式 (1m+3m) [参数扫描]")
        log(f"结果将写入: {TRAIN_JSON}")

        result = train_single_symbol(symbol, months, train_months)

        # 写入 train.json (合并已有数据, 不覆盖其他币种)
        train_data = load_train_json()
        if result is None:
            log(f"\n✗ {symbol} K线数据不足, 未写入 train.json")
        else:
            train_data[symbol] = result
            save_train_json(train_data)
            log_analysis_csv(BASE_DIR, result)
            status = result.get("status", "unknown")
            if status in ("passed", "fallback"):
                log(f"\n✓ {symbol} 已保存到 train.json: mom={result['mom_th']} vol={result['vol_th']} "
                    f"tp={result['tp_pct']*100:.0f}% sl={result['sl_pct']*100:.0f}% | "
                    f"train {result['train_cum']:+.2f}% test {result['test_cum']:+.2f}% ({status})")
            else:
                log(f"\n- {symbol} 无信号, 已保存状态={status} 到 train.json")
            log(f"train.json 现共 {len(train_data)} 个币种")
