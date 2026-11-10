"""数据与多周期特征、反转候选点、固定百分比止盈止损标签。

特征 = strategy_fast_move_ml 的分钟级特征（64 个）+ 本文件的多周期反转特征。
多周期全部用“截至当前这一分钟的滚动窗口”计算（5/15/60/240/1440 分钟），只用已收盘的 1m K 线，
不存在“大周期 K 线未收盘就被使用”的问题。

候选点（模型只在这些点上判断）
- 做多候选：收盘价较过去 240 分钟最高价回落 ≥ max(DROP_MIN_PCT, DROP_SIGMA·σ)，且 60 分钟最低点出现在最近 FRESH_MIN 分钟内（刚跌完）；
- 做空候选：对称（较 240 分钟最低价上涨，且 60 分钟最高点刚出现）。

标签（t 收盘出信号，t+1 开盘进场）
- 在触及 −SL% 之前先到 +TP% 记 1；先止损或 HORIZON 分钟内都没到记 0；同一根 K 线同时触及按止损；遇数据缺口记 −1（不用）。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import wick_config as W

sys.path.insert(0, str(W.FAST_DIR))
import features as FF  # noqa: E402  (strategy_fast_move_ml/features.py)
from labeling import njit, sigma_pct  # noqa: E402

DROP_MIN_PCT = 0.015
DROP_SIGMA = 20.0
FRESH_MIN = 15
HORIZON = 720
COMBOS = [(0.02, 0.02), (0.03, 0.02), (0.01, 0.02), (0.01, 0.01), (0.02, 0.01)]   # (TP, SL)
F32 = np.float32


def combo_name(tp, sl):
    return f"tp{int(round(tp * 1000)):02d}_sl{int(round(sl * 1000)):02d}"


def kline_path(sym):
    p = W.FAST_DIR / "data" / f"{sym}_1m.parquet"
    return p if p.exists() else W.DATA_DIR / f"{sym}_1m.parquet"


def funding(sym) -> pd.DataFrame | None:
    for p in (W.BIG_DIR / "data" / f"{sym}_funding.csv", W.DATA_DIR / f"{sym}_funding.csv"):
        if p.exists():
            f = pd.read_csv(p).dropna()
            f["time"] = f["time"].astype("int64")
            return f.sort_values("time").reset_index(drop=True)
    return None


def load_klines(sym) -> pd.DataFrame:
    df = pd.read_parquet(kline_path(sym))
    df["time"] = pd.to_datetime(df["open_time"], unit="ms")
    df["close_ms"] = df["open_time"] + W.BAR_MS
    d = df["open_time"].diff().fillna(W.BAR_MS)
    df["segment"] = (d > FF.FEAT_GAP_MIN * W.BAR_MS).cumsum().astype(np.int32)
    df["contig"] = (d == W.BAR_MS).astype(bool)
    df["symbol"] = sym
    return df


@njit(cache=True)
def bars_since_ext(x, n, is_min):
    """滚动窗口 n 内极值（最小/最大）距当前的根数；O(len) 单调队列。"""
    m = len(x)
    out = np.full(m, np.nan)
    dq = np.empty(m, np.int64); head = 0; tail = 0
    for i in range(m):
        while tail > head and ((x[dq[tail - 1]] >= x[i]) if is_min else (x[dq[tail - 1]] <= x[i])):
            tail -= 1
        dq[tail] = i; tail += 1
        if dq[head] <= i - n:
            head += 1
        if i >= n - 1:
            out[i] = i - dq[head]
    return out


def _mtf(g: pd.DataFrame) -> pd.DataFrame:
    c, h, l, o, v = g["close"], g["high"], g["low"], g["open"], g["volume"]
    sig = sigma_pct(g)
    f = {}
    d = c.diff()
    up, dn = d.clip(lower=0), (-d).clip(lower=0)
    for name, n in (("5m", 5), ("15m", 15), ("1h", 60), ("4h", 240), ("1d", 1440)):
        a = 1 / (14 * n)
        ru = up.ewm(alpha=a, adjust=False, min_periods=14 * n // 4).mean()
        rd = dn.ewm(alpha=a, adjust=False, min_periods=14 * n // 4).mean()
        f[f"rsi_{name}"] = 100 - 100 / (1 + ru / rd.replace(0, np.nan))
    for n in (5, 15, 60, 240):
        wo = o.shift(n - 1); wh = h.rolling(n).max(); wl = l.rolling(n).min()
        rng = (wh - wl).replace(0, np.nan)
        f[f"w{n}_body"] = (c - wo) / rng
        f[f"w{n}_lower_shadow"] = (np.minimum(wo, c) - wl) / rng
        f[f"w{n}_upper_shadow"] = (wh - np.maximum(wo, c)) / rng
        f[f"w{n}_range_sig"] = (wh / wl - 1) / (sig * np.sqrt(n))
        f[f"w{n}_rebound_sig"] = (c / wl - 1) / sig
        f[f"w{n}_pullback_sig"] = (c / wh - 1) / sig
    for n in (60, 240, 1440):
        mu = c.rolling(n).mean(); sd = c.rolling(n).std()
        f[f"bbz_{n}"] = (c - mu) / sd
        f[f"dd_pct_{n}"] = c / h.rolling(n).max() - 1
        f[f"ru_pct_{n}"] = c / l.rolling(n).min() - 1
    lo, hi = l.to_numpy(), h.to_numpy()
    for n in (15, 60, 240, 1440):
        f[f"lo_age_{n}"] = bars_since_ext(lo, n, True) / n
        f[f"hi_age_{n}"] = bars_since_ext(hi, n, False) / n
    f["vol_surge_240"] = np.log((v.rolling(240).mean() + 1e-12) / (v.rolling(1440).mean() + 1e-12))
    f["sigma_pct"] = sig
    f["ret5_min_60"] = (np.log(c) - np.log(c.shift(5))).rolling(60).min() / (sig * np.sqrt(5))
    f["ret5_max_60"] = (np.log(c) - np.log(c.shift(5))).rolling(60).max() / (sig * np.sqrt(5))
    return pd.DataFrame(f, index=g.index).astype(F32)


def build_symbol(sym: str) -> pd.DataFrame:
    df = load_klines(sym)
    parts = []
    for _, g in df.groupby("segment", sort=True):
        parts.append(pd.concat([FF._seg(g), _mtf(g)], axis=1))
    df = pd.concat([df, pd.concat(parts).loc[df.index]], axis=1)
    df = FF.add_funding(df, funding(sym))
    df["hour"] = df["time"].dt.hour.astype(np.int8)
    df["dow"] = df["time"].dt.dayofweek.astype(np.int8)
    return df


BTC_CTX = FF.BTC_CTX + ["rsi_15m", "rsi_1h", "rsi_4h", "dd_pct_240", "ru_pct_240", "w15_body", "w60_body",
                        "lo_age_60", "hi_age_60"]


def add_btc_context(df: pd.DataFrame, btc: pd.DataFrame) -> pd.DataFrame:
    ctx = btc[["open_time"] + BTC_CTX].rename(columns={c: f"btc_{c}" for c in BTC_CTX})
    out = df.merge(ctx, on="open_time", how="left")
    out["rel_ret_15"] = (out["ret_15"] - out["btc_ret_15"]).astype(F32)
    out["rel_ret_60"] = (out["ret_60"] - out["btc_ret_60"]).astype(F32)
    out["rel_dd_240"] = (out["dd_pct_240"] - out["btc_dd_pct_240"]).astype(F32)
    out["rel_ru_240"] = (out["ru_pct_240"] - out["btc_ru_pct_240"]).astype(F32)
    return out


def candidate_masks(df: pd.DataFrame):
    sig = df["sigma_pct"].to_numpy()
    thr = np.maximum(DROP_MIN_PCT, DROP_SIGMA * sig)
    ok = df["valid_feat"].to_numpy()
    long = ok & (df["dd_pct_240"].to_numpy() <= -thr) & (df["lo_age_60"].to_numpy() * 60 <= FRESH_MIN)
    short = ok & (df["ru_pct_240"].to_numpy() >= thr) & (df["hi_age_60"].to_numpy() * 60 <= FRESH_MIN)
    return long, short


@njit(cache=True)
def tb_pct(o, h, l, contig, idx, side, tp, sl, horizon, through):
    """对 idx 中的信号 K 线模拟 t+1 开盘进场后的结局。
    返回 (ret, kind)：ret = 方向调整后的毛收益率（NaN 不可用）；kind 1 止盈 / 0 止损 / 2 超时 / -1 不可用。
    止盈为限价单（需穿过 through 才算成交，按止盈价）；止损遇跳空按开盘价；同一根同时触及按止损；
    超时在第 horizon 根之后的下一根开盘平仓；持仓途中遇数据缺口不可用。"""
    n = len(o)
    ret = np.full(len(idx), np.nan); kind = np.full(len(idx), -1, np.int8)
    for q in range(len(idx)):
        i = idx[q]
        if i + 1 >= n or not contig[i + 1]:
            continue
        e = o[i + 1]
        end = i + 1 + horizon
        if end >= n:
            continue
        bad = False
        for j in range(i + 1, end):
            if j > i + 1 and not contig[j]:
                bad = True; break
            if side == 1:
                stop = e * (1 - sl); tgt = e * (1 + tp)
                if o[j] <= stop and j > i + 1:
                    ret[q] = o[j] / e - 1; kind[q] = 0; break
                if l[j] <= stop:
                    ret[q] = -sl; kind[q] = 0; break
                if h[j] >= tgt * (1 + through):
                    ret[q] = tp; kind[q] = 1; break
            else:
                stop = e * (1 + sl); tgt = e * (1 - tp)
                if o[j] >= stop and j > i + 1:
                    ret[q] = 1 - o[j] / e; kind[q] = 0; break
                if h[j] >= stop:
                    ret[q] = -sl; kind[q] = 0; break
                if l[j] <= tgt * (1 - through):
                    ret[q] = tp; kind[q] = 1; break
        if bad or kind[q] != -1:
            continue
        if not contig[end]:
            continue
        ret[q] = side * (o[end] / e - 1); kind[q] = 2
    return ret, kind


ENTRY_COST = W.TAKER_FEE + W.MKT_SLIPPAGE
EXIT_COST = {1: W.MAKER_FEE, 0: W.TAKER_FEE + W.STOP_SLIPPAGE, 2: W.TAKER_FEE + W.MKT_SLIPPAGE}


def net_label(ret, kind):
    cost = np.array([EXIT_COST.get(int(k), np.nan) for k in kind]) + ENTRY_COST
    return ret - cost


NON_FEATURES = FF.NON_FEATURES | {"cand_long", "cand_short"}


def feature_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in NON_FEATURES and not c.startswith("y_")]
