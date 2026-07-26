#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EMA TSS v3 信号扫描器
每分钟扫描全市场合约，筛选交易状态+24h额>1000万
检测到信号时记录日志：币种、时间、方向、价格
"""
import requests, numpy as np, pandas as pd, time, os, json, warnings
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
warnings.filterwarnings('ignore', category=RuntimeWarning)

# 屏蔽数值计算警告
np.seterr(divide='ignore', invalid='ignore')

SAVE_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"
LOG_FILE = os.path.join(SAVE_DIR, "signal_log.csv")
STATE_FILE = os.path.join(SAVE_DIR, "scanner_state.json")
MIN_VOLUME_USDT = 10_000_000  # 24h交易额最低1000万USDT
SCAN_INTERVAL = 60  # 扫描间隔60秒
KLINE_LIMIT = 300  # 拉取300根1m K线足够计算
MAX_WORKERS = 20  # 并发拉取K线线程数

# 连接池复用
SESSION = requests.Session()
ADAPTER = requests.adapters.HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
SESSION.mount('https://', ADAPTER)


# ============================================================
# TSS v3 指标计算
# ============================================================

def calc_rma(s, n):
    return s.ewm(alpha=1.0/n, adjust=False).mean()

def calc_atr(df, n):
    h, l, c = df["high"], df["low"], df["close"]
    tr = pd.concat([h-l, (h-c.shift(1)).abs(), (l-c.shift(1)).abs()], axis=1).max(axis=1)
    return calc_rma(tr, n)

def calc_rsi(c, n):
    d = c.diff(); g = d.where(d>0, 0.0); lo = (-d).where(d<0, 0.0)
    return 100.0 - 100.0 / (1.0 + calc_rma(g, n) / calc_rma(lo, n))

def calc_macd(c, f, s, sig):
    ef = c.ewm(span=f, adjust=False).mean()
    es = c.ewm(span=s, adjust=False).mean()
    ml = ef - es; sl = ml.ewm(span=sig, adjust=False).mean()
    return ml, sl, ml - sl

def normalize_score(v, dz, fv):
    av = np.abs(v); r = np.zeros_like(v, dtype=float)
    r[av <= dz] = 0.0
    r[av >= fv] = np.where(v[av >= fv] > 0, 1.0, -1.0)
    mm = (av > dz) & (av < fv)
    r[mm] = np.where(v[mm] > 0, (av[mm]-dz)/(fv-dz), -(av[mm]-dz)/(fv-dz))
    return r

def normalize_positive(v, dz, fv):
    r = np.zeros_like(v, dtype=float)
    r[v <= dz] = 0.0; r[v >= fv] = 1.0
    mm = (v > dz) & (v < fv); r[mm] = (v[mm]-dz)/(fv-dz)
    return r

def bars_since_not(cond):
    r = np.full(len(cond), np.nan); ln = -1
    for i in range(len(cond)):
        if not cond[i]: ln = i
        if ln >= 0: r[i] = i - ln
    return r


# V3 权重配置
W = {"align":20, "slope":20, "dist":20, "persist":15, "vol":15, "mom":5, "atr":5}
TREND_THRESHOLD = 65
PERSIST_LEN = 10


def calc_tss_v3_signals(df):
    """
    计算 TSS v3 信号，返回最新bar的 bull_signal / bear_signal
    信号条件：
      bullSignal = crossover(TSS, 65) and bullRecentCross
      bearSignal = crossunder(TSS, -65) and bearRecentCross
      bullRecentCross = bullAlignNow and barssince(not bullAlignNow) <= 9
    """
    close, open_, vol = df["close"], df["open"], df["volume"]
    e1 = close.ewm(span=34, adjust=False).mean()
    e2 = close.ewm(span=60, adjust=False).mean()
    e3 = close.ewm(span=80, adjust=False).mean()
    e4 = close.ewm(span=200, adjust=False).mean()
    atr = calc_atr(df, 14); a = atr.values

    # EMA 排列
    a12 = np.where(e1 > e2, 1.0, np.where(e1 < e2, -1.0, 0.0))
    a23 = np.where(e2 > e3, 1.0, np.where(e2 < e3, -1.0, 0.0))
    a34 = np.where(e3 > e4, 1.0, np.where(e3 < e4, -1.0, 0.0))
    ar = a12 + a23 + a34
    align_s = ar / 3.0 * W["align"]

    # EMA 斜率
    s1 = np.where(a != 0, (e1.values - e1.shift(3).values) / a, 0)
    s2 = np.where(a != 0, (e2.values - e2.shift(5).values) / a, 0)
    s3 = np.where(a != 0, (e3.values - e3.shift(5).values) / a, 0)
    s4 = np.where(a != 0, (e4.values - e4.shift(10).values) / a, 0)
    slope_s = (normalize_score(np.nan_to_num(s1), 0.05, 0.50) * 0.35 +
               normalize_score(np.nan_to_num(s2), 0.05, 0.50) * 0.25 +
               normalize_score(np.nan_to_num(s3), 0.05, 0.50) * 0.20 +
               normalize_score(np.nan_to_num(s4), 0.05, 0.50) * 0.20) * W["slope"]

    # EMA 距离
    d12 = np.where(a != 0, (e1.values - e2.values) / a, 0)
    d23 = np.where(a != 0, (e2.values - e3.values) / a, 0)
    d34 = np.where(a != 0, (e3.values - e4.values) / a, 0)
    dist_s = (normalize_score(np.nan_to_num(d12), 0.05, 0.30) * 0.40 +
              normalize_score(np.nan_to_num(d23), 0.05, 0.30) * 0.30 +
              normalize_score(np.nan_to_num(d34), 0.05, 0.30) * 0.30) * W["dist"]

    # 持续性
    ba = ((e1 > e2) & (e2 > e3) & (e3 > e4)).values
    br = ((e1 < e2) & (e2 < e3) & (e3 < e4)).values
    bc = np.zeros(len(df)); rc = np.zeros(len(df))
    for i in range(PERSIST_LEN):
        sb = np.zeros(len(df), dtype=bool)
        sb[i:] = ba[:-i] if i > 0 else ba; bc += sb.astype(float)
        sr = np.zeros(len(df), dtype=bool)
        sr[i:] = br[:-i] if i > 0 else br; rc += sr.astype(float)
    persist_s = (bc - rc) / PERSIST_LEN * W["persist"]

    # 量能确认
    vsma = vol.rolling(20).mean()
    vr = np.where(vsma.values > 0, vol.values / vsma.values, 1.0)
    vrs = normalize_positive(vr, 1.0, 1.5)
    td = np.where(ar > 0, 1.0, np.where(ar < 0, -1.0, 0.0))
    vd = np.where(close.values > open_.values, 1.0, np.where(close.values < open_.values, -1.0, 0.0))
    va = np.zeros(len(df))
    m1 = (td != 0) & (vd == td); m2 = (td != 0) & (vd == -td)
    va[m1] = vrs[m1] * td[m1]; va[m2] = -vrs[m2] * 0.5 * td[m2]
    vol_s = va * W["vol"]

    # 动能确认
    rsivals = calc_rsi(close, 14).values
    _, _, mh = calc_macd(close, 12, 26, 9)
    mhn = np.where(a != 0, mh.values / a, 0)
    rs = np.zeros(len(df))
    rs[rsivals > 55] = 1.0; rs[rsivals < 45] = -1.0
    rs[(rsivals > 50) & (rsivals <= 55)] = 0.3
    rs[(rsivals < 50) & (rsivals >= 45)] = -0.3
    mom_s = (rs * 0.6 + normalize_score(np.nan_to_num(mhn), 0.01, 0.15) * 0.4) * W["mom"]

    # ATR 波动率过滤
    arr = np.where(close.values != 0, (a / close.values) * 100.0, 0.0)
    ae = np.zeros(len(df))
    ae[arr >= 0.30] = 1.0; ae[arr <= 0.10] = -0.5
    mm2 = (arr > 0.10) & (arr < 0.30); ae[mm2] = (arr[mm2] - 0.10) / 0.20
    atr_s = np.zeros(len(df))
    mtd = td != 0; atr_s[mtd] = ae[mtd] * td[mtd] * W["atr"]
    atr_s[~mtd] = ae[~mtd] * 0.3 * W["atr"]

    # TSS
    tss = np.clip(align_s + slope_s + dist_s + persist_s + vol_s + mom_s + atr_s, -100, 100)

    # 信号条件
    bull_align_now = ba
    bear_align_now = br
    lnb = bars_since_not(ba); lnr = bars_since_not(br)
    bull_recent = bull_align_now & ~np.isnan(lnb) & (lnb <= 9)
    bear_recent = bear_align_now & ~np.isnan(lnr) & (lnr <= 9)

    # crossover: 当前bar TSS > 65 且 前一bar TSS <= 65
    tp_ = np.roll(tss, 1); tp_[0] = tss[0]
    bull_cross = (tss > TREND_THRESHOLD) & (tp_ <= TREND_THRESHOLD)
    bear_cross = (tss < -TREND_THRESHOLD) & (tp_ >= -TREND_THRESHOLD)

    bull_signal = bull_cross & bull_recent
    bear_signal = bear_cross & bear_recent

    # 只返回最新bar
    return bull_signal[-1], bear_signal[-1], tss[-1]


# ============================================================
# Binance API
# ============================================================

def get_active_symbols():
    """获取所有交易中的USDT永续合约，24h交易额>1000万"""
    # 获取交易对信息
    info_url = "https://fapi.binance.com/fapi/v1/exchangeInfo"
    info_resp = SESSION.get(info_url, timeout=15)
    symbols_info = {s["symbol"]: s for s in info_resp.json()["symbols"]}

    # 获取24h行情
    ticker_url = "https://fapi.binance.com/fapi/v1/ticker/24hr"
    ticker_resp = SESSION.get(ticker_url, timeout=15)
    tickers = ticker_resp.json()

    valid = []
    for t in tickers:
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        # 交易状态检查
        si = symbols_info.get(sym)
        if si is None or si.get("status") != "TRADING":
            continue
        # 24h交易额 (quoteVolume 是USDT计价)
        try:
            quote_vol = float(t.get("quoteVolume", 0))
        except:
            continue
        if quote_vol < MIN_VOLUME_USDT:
            continue
        valid.append({"symbol": sym, "volume": quote_vol, "price": float(t["lastPrice"])})

    valid.sort(key=lambda x: -x["volume"])
    return valid


def fetch_klines_1m(symbol, limit=KLINE_LIMIT):
    """拉取最近N根1m K线"""
    url = "https://fapi.binance.com/fapi/v1/klines"
    try:
        resp = SESSION.get(url, params={"symbol": symbol, "interval": "1m",
                                         "limit": limit}, timeout=10)
        data = resp.json()
        if not data: return None
        df = pd.DataFrame(data, columns=["open_time","open","high","low","close","volume",
            "close_time","qav","trades","tbb","tbq","ignore"])
        for c in ["open","high","low","close","volume"]:
            df[c] = df[c].astype(float)
        return df
    except:
        return None


# ============================================================
# 日志记录
# ============================================================

def load_logged_signals():
    """加载已记录的信号，避免重复"""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except:
            pass
    return set()

def save_logged_signals(logged):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(list(logged)[-500:], f)  # 只保留最近500条

def log_signal(symbol, direction, price, tss_score, ts):
    """记录信号到CSV日志"""
    is_new = False
    file_exists = os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", encoding="utf-8-sig") as f:
        if not file_exists:
            f.write("时间,币种,方向,价格,TSS分数\n")
        f.write(f"{ts},{symbol},{direction},{price},{tss_score:.1f}\n")
    print(f"  [信号] {ts} | {symbol} | {direction} | 价格={price} | TSS={tss_score:.1f}", flush=True)


# ============================================================
# 主扫描循环
# ============================================================

def fetch_and_calc(symbol):
    """并发任务：拉取K线 + 计算信号"""
    try:
        df = fetch_klines_1m(symbol)
        if df is None or len(df) < 250:
            return None
        bull, bear, tss = calc_tss_v3_signals(df)
        close_price = df["close"].iloc[-1]
        kline_time = int(df["open_time"].iloc[-1] // 60000)
        return {"symbol": symbol, "bull": bull, "bear": bear, "tss": tss,
                "price": close_price, "kline_time": kline_time}
    except:
        return None


def scan_once(symbols):
    """并发扫描所有币种"""
    logged = load_logged_signals()
    new_signals = 0
    sym_list = [s["symbol"] for s in symbols]

    # 并发拉取K线并计算信号
    results = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(fetch_and_calc, sym): sym for sym in sym_list}
        for future in as_completed(futures):
            r = future.result()
            if r is not None:
                results.append(r)

    # 处理信号
    now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    for r in results:
        sym = r["symbol"]
        if r["bull"]:
            key = f"{sym}_多_{r['kline_time']}"
            if key not in logged:
                log_signal(sym, "做多", r["price"], r["tss"], now_str)
                logged.add(key)
                new_signals += 1
        if r["bear"]:
            key = f"{sym}_空_{r['kline_time']}"
            if key not in logged:
                log_signal(sym, "做空", r["price"], r["tss"], now_str)
                logged.add(key)
                new_signals += 1

    save_logged_signals(logged)
    return new_signals


def main():
    os.makedirs(SAVE_DIR, exist_ok=True)
    print("=" * 60, flush=True)
    print("EMA TSS v3 信号扫描器", flush=True)
    print(f"筛选条件: 交易状态 + 24h额>{MIN_VOLUME_USDT/1e6:.0f}M USDT", flush=True)
    print(f"扫描间隔: {SCAN_INTERVAL}秒", flush=True)
    print(f"日志文件: {LOG_FILE}", flush=True)
    print("=" * 60, flush=True)

    symbols_cache = []
    last_symbol_refresh = 0
    SYMBOL_REFRESH_INTERVAL = 300  # 5分钟刷新一次币种列表

    scan_count = 0
    while True:
        try:
            now = time.time()

            # 定期刷新币种列表
            if now - last_symbol_refresh > SYMBOL_REFRESH_INTERVAL or not symbols_cache:
                print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 刷新币种列表...", flush=True)
                symbols_cache = get_active_symbols()
                print(f"  符合条件的合约: {len(symbols_cache)}个", flush=True)
                last_symbol_refresh = now

            scan_count += 1
            t0 = time.time()
            print(f"\n[第{scan_count}轮扫描] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
            print(f"  扫描 {len(symbols_cache)} 个合约...", flush=True)

            new_sigs = scan_once(symbols_cache)
            elapsed = time.time() - t0

            if new_sigs > 0:
                print(f"  发现 {new_sigs} 个新信号!", flush=True)
            else:
                print(f"  无新信号 (耗时{elapsed:.0f}秒)", flush=True)

            # 等待下一轮
            wait = max(1, SCAN_INTERVAL - int(elapsed))
            print(f"  等待 {wait}秒后下一轮...", flush=True)
            time.sleep(wait)

        except KeyboardInterrupt:
            print("\n\n扫描器已停止。", flush=True)
            break
        except Exception as e:
            print(f"  [错误] {e}", flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()
