# -*- coding: utf-8 -*-
"""
s1 公共模块：配置、数据加载、EMA 计算、回测引擎、结果保存
所有 EMA 组合策略分析复用的基础设施。
"""
import os
import json
import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# 路径配置
# ---------------------------------------------------------------------------
ROOT       = os.path.dirname(os.path.abspath(__file__))
S1_DIR     = ROOT
DATA_RAW   = r"c:\Users\baby\Desktop\LimeFinance\kline_1mos"
DATA_PROC  = os.path.join(S1_DIR, "data")
CHARTS_DIR = os.path.join(S1_DIR, "charts")
RESULT_DIR = os.path.join(S1_DIR, "results")

for _d in (DATA_PROC, CHARTS_DIR, RESULT_DIR):
    os.makedirs(_d, exist_ok=True)

# ---------------------------------------------------------------------------
# 参数配置
# ---------------------------------------------------------------------------
EMA_LENS       = [34, 60, 80, 200]
TIMEFRAMES     = ["1m", "3m", "5m", "15m"]
MAIN_COIN      = "TUTUSDT"
# 用于交叉验证的其他币种（不同市值/板块）
VAL_COINS      = ["SOLUSDT", "DOGEUSDT", "UNIUSDT", "OPUSDT", "SUIUSDT", "INJUSDT"]

# 交易成本（与项目既有约定一致）
SLIP            = 0.001   # 单边滑点 0.1%
FEE             = 0.001   # 来回手续费 0.1%

# 训练/样本外划分（针对 TUTUSDT）
# 数据范围 07-05 13:15 ~ 08-04 13:00 (UTC)
# 最近三个自然日 = 训练窗；更早数据 = TUTUSDT 样本外
TRAIN_DAYS      = 3       # 最近 N 个自然日作为训练窗
UTC_END         = pd.Timestamp("2026-08-04 13:00", tz="UTC")


def tf_seconds(tf: str) -> int:
    return {"1m": 60, "3m": 180, "5m": 300, "15m": 900}[tf]


def data_path(symbol: str, tf: str) -> str:
    return os.path.join(DATA_RAW, tf, f"{symbol}_{tf}.csv")


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------
def load_kline(symbol: str, tf: str) -> pd.DataFrame:
    """加载 K 线，解析时间戳并建立 DatetimeIndex。"""
    df = pd.read_csv(data_path(symbol, tf))
    df = df.rename(columns={"open_time": "ts"})
    df["time"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.set_index("time").sort_index()
    # 只保留必要列
    cols = [c for c in ["open", "high", "low", "close", "volume", "taker_buy_base"] if c in df.columns]
    df = df[cols].astype(float)
    return df


# ---------------------------------------------------------------------------
# EMA 计算
# ---------------------------------------------------------------------------
def add_emas(df: pd.DataFrame, lens=None) -> pd.DataFrame:
    lens = lens or EMA_LENS
    d = df.copy()
    for n in lens:
        d[f"ema{n}"] = d["close"].ewm(span=n, adjust=False).mean()
    return d


# ---------------------------------------------------------------------------
# EMA 斜率（相对 ATR 标准化）
# ---------------------------------------------------------------------------
def add_ema_slopes(df: pd.DataFrame, atr_len=14, lookback=5, lens=None) -> pd.DataFrame:
    lens = lens or EMA_LENS
    d = df.copy()
    tr = pd.concat([
        d["high"] - d["low"],
        (d["high"] - d["close"].shift()).abs(),
        (d["low"] - d["close"].shift()).abs(),
    ], axis=1).max(axis=1)
    d["atr"] = tr.ewm(span=atr_len, adjust=False).mean()
    for n in lens:
        d[f"slope{n}"] = (d[f"ema{n}"] - d[f"ema{n}"].shift(lookback)) / d["atr"]
    return d


# ---------------------------------------------------------------------------
# 回测引擎（信号→持有直到反向信号，或固定 SL/TP）
# ---------------------------------------------------------------------------
def backtest(df: pd.DataFrame, long_cond, short_cond,
             sl=None, tp=None, max_bars=None, verbose=False,
             slip=None, fee=None, long_only=False, short_only=False):
    """
    通用回测：在 bar 收盘判断信号，下一根 bar 开盘进场。
    出场：反向信号 / 固定止损 / 固定止盈 / 最长持有bar数。
    slip/fee 若未指定则用模块级默认(0.1%单边滑点, 0.1%来回手续费)；传 0 可关闭。
    返回 (trades, stats_dict)。
    """
    slip = SLIP if slip is None else slip
    fee  = FEE  if fee  is None else fee
    close = df["close"].values
    openp = df["open"].values
    high  = df["high"].values
    low   = df["low"].values
    n     = len(df)

    lc = np.asarray(long_cond, dtype=bool)
    sc = np.asarray(short_cond, dtype=bool)

    trades = []
    pos = 0          # +1 多, -1 空, 0 空仓
    entry_price = 0.0
    entry_idx   = 0
    bars_held   = 0

    for i in range(1, n):
        # 1) 持仓时先检查出场（用本根 K 线高低点）
        if pos != 0:
            bars_held += 1
            if pos == 1:
                stop = entry_price * (1 - sl) if sl else None
                take = entry_price * (1 + tp) if tp else None
                exit_price = None
                if stop is not None and low[i] <= stop:
                    exit_price = stop
                elif take is not None and high[i] >= take:
                    exit_price = take
                elif (max_bars and bars_held >= max_bars):
                    exit_price = close[i]
                elif sc[i]:
                    exit_price = openp[i]
                if exit_price is not None:
                    exit_price = exit_price * (1 - slip)
                    ret = (exit_price / entry_price - 1) - fee
                    trades.append({"side": "L", "entry": entry_price, "exit": exit_price,
                                   "ret": ret, "bars": bars_held,
                                   "ei": entry_idx, "xi": i, "fee": fee, "slip": slip})
                    pos = 0
            else:  # short
                stop = entry_price * (1 + sl) if sl else None
                take = entry_price * (1 - tp) if tp else None
                exit_price = None
                if stop is not None and high[i] >= stop:
                    exit_price = stop
                elif take is not None and low[i] <= take:
                    exit_price = take
                elif (max_bars and bars_held >= max_bars):
                    exit_price = close[i]
                elif lc[i]:
                    exit_price = openp[i]
                if exit_price is not None:
                    exit_price = exit_price * (1 + slip)
                    ret = (entry_price / exit_price - 1) - fee
                    trades.append({"side": "S", "entry": entry_price, "exit": exit_price,
                                   "ret": ret, "bars": bars_held,
                                   "ei": entry_idx, "xi": i, "fee": fee, "slip": slip})
                    pos = 0

        # 2) 开新仓
        if pos == 0:
            if lc[i] and not short_only:
                pos = 1
                entry_price = openp[i] * (1 + slip)
                entry_idx   = i
                bars_held   = 0
            elif sc[i] and not long_only:
                pos = -1
                entry_price = openp[i] * (1 - slip)
                entry_idx   = i
                bars_held   = 0

    # 数据末尾强制平仓
    if pos != 0:
        exit_price = close[n - 1] * (1 - slip if pos == 1 else 1 + slip)
        if pos == 1:
            ret = (exit_price / entry_price - 1) - fee
        else:
            ret = (entry_price / exit_price - 1) - fee
        trades.append({"side": "L" if pos == 1 else "S", "entry": entry_price,
                       "exit": exit_price, "ret": ret, "bars": bars_held,
                       "ei": entry_idx, "xi": n - 1, "fee": fee, "slip": slip})

    stats = summarize(trades)
    return trades, stats


def summarize(trades):
    """汇总交易统计。"""
    if not trades:
        return {"trades": 0, "win": 0, "loss": 0, "winrate": 0.0,
                "net": 0.0, "avg": 0.0, "profit_factor": 0.0, "max_dd": 0.0}
    rets = np.array([t["ret"] for t in trades])
    wins  = int((rets > 0).sum())
    losses = int((rets <= 0).sum())
    gross_win = rets[rets > 0].sum()
    gross_los = -rets[rets <= 0].sum()
    # 最大回撤（按累计净值）
    eq = np.cumsum(np.concatenate([[0], rets]))
    peak = np.maximum.accumulate(eq)
    dd = (peak - eq).max()
    return {
        "trades": len(trades),
        "win": wins,
        "loss": losses,
        "winrate": round(wins / len(trades) * 100, 1),
        "net": round(rets.sum() * 100, 2),
        "avg": round(rets.mean() * 100, 3),
        "profit_factor": round(gross_win / gross_los, 2) if gross_los > 0 else float("inf"),
        "max_dd": round(dd * 100, 2),
    }


# ---------------------------------------------------------------------------
# 结果保存
# ---------------------------------------------------------------------------
def save_json(name, data):
    path = os.path.join(RESULT_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    return path


def save_chart(fig, name):
    path = os.path.join(CHARTS_DIR, name)
    fig.savefig(path, dpi=110, bbox_inches="tight")
    return path