"""用冻结模型给出最新一根已收盘 K 线的开仓/平仓信号（只输出信号，不下单）。

python predict.py                       # 从 fapi.binance.com 拉取最近 3000 根 1h K 线（需可访问币安的网络）
python predict.py --position ETHUSDT=long BTCUSDT=short   # 告诉脚本当前持仓，输出是否该平仓/反手

注意：这只是研究信号；PROTOCOL.md 的 OOS 结果不代表未来表现，接入实盘前需要再做一段新的前向验证。
"""
from __future__ import annotations

import argparse
import json
import urllib.request

import lightgbm as lgb
import numpy as np
import pandas as pd

import config as C
from features import _segment_features, add_btc_context, add_funding

API = "https://fapi.binance.com"


def _get(path: str):
    with urllib.request.urlopen(API + path, timeout=30) as r:
        return json.loads(r.read())


def fetch(symbol: str, pages: int = 2) -> tuple[pd.DataFrame, pd.DataFrame]:
    """拉取最近 pages×1500 根 K 线（EMA500 等长周期特征需要足够预热）。"""
    rows, end = [], None
    for _ in range(pages):
        q = f"/fapi/v1/klines?symbol={symbol}&interval={C.INTERVAL}&limit=1500"
        page = _get(q + (f"&endTime={end}" if end else ""))
        if not page:
            break
        rows = page + rows
        end = page[0][0] - 1
    cols = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume",
            "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
    df = pd.DataFrame(rows, columns=cols).drop(columns="ignore").astype(float)
    df["open_time"] = df["open_time"].astype("int64")
    df = df.drop_duplicates("open_time").sort_values("open_time")
    now_ms = pd.Timestamp.now("UTC").value // 1_000_000
    df = df[df["close_time"] < now_ms].reset_index(drop=True)   # 丢掉未收盘的 K 线
    fr = pd.DataFrame(_get(f"/fapi/v1/fundingRate?symbol={symbol}&limit=100"))
    fund = pd.DataFrame({"time": fr["fundingTime"].astype("int64"), "rate": fr["fundingRate"].astype(float)})
    return df, fund


def build(df: pd.DataFrame, fund: pd.DataFrame, symbol: str) -> pd.DataFrame:
    df["time"] = pd.to_datetime(df["open_time"], unit="ms")
    df["close_ms"] = df["open_time"] + C.BAR_MS
    df["segment"] = (df["open_time"].diff().fillna(C.BAR_MS) != C.BAR_MS).cumsum()
    df["symbol"] = symbol
    feats = pd.concat([_segment_features(g) for _, g in df.groupby("segment", sort=True)])
    df = pd.concat([df, feats.loc[df.index]], axis=1)
    df = add_funding(df, fund)
    df["hour"] = df["time"].dt.hour
    df["dow"] = df["time"].dt.dayofweek
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="*", default=C.SYMBOLS)
    ap.add_argument("--position", nargs="*", default=[], help="如 ETHUSDT=long BTCUSDT=short")
    a = ap.parse_args()
    pos = dict(p.split("=") for p in a.position)

    frozen = json.loads((C.ARTIFACT_DIR / "frozen_selection.json").read_text())
    feats = frozen["feature_columns"]; th_e = frozen["th_entry"]; th_x = frozen["th_exit"]
    models = {k: lgb.Booster(model_file=str(C.ARTIFACT_DIR / "models" / f"{k}.txt"))
              for k in ("entry", "exit_long", "exit_short")}

    btc = build(*fetch("BTCUSDT"), "BTCUSDT")
    for sym in a.symbols:
        df = btc.copy() if sym == "BTCUSDT" else build(*fetch(sym), sym)
        df = add_btc_context(df, btc)
        last = df.iloc[[-1]]
        if not bool(last["valid_feat"].iloc[0]) or last[feats].isna().any(axis=None):
            print(f"{sym}: 预热数据不足或特征缺失，跳过"); continue
        pe = models["entry"].predict(last[feats])[0]
        pl, ps = float(pe[1]), float(pe[2])
        pxl = float(models["exit_long"].predict(last[feats])[0])
        pxs = float(models["exit_short"].predict(last[feats])[0])
        atr = float(last["atr24"].iloc[0]); close = float(last["close"].iloc[0])
        want_long = pl >= th_e and pl > ps
        want_short = ps >= th_e and ps > pl
        cur = pos.get(sym, "flat")
        if cur == "long":
            act = "反手做空" if want_short else ("平多" if pxl >= th_x else "继续持有多单")
        elif cur == "short":
            act = "反手做多" if want_long else ("平空" if pxs >= th_x else "继续持有空单")
        else:
            act = "开多" if want_long else ("开空" if want_short else "观望")
        stop = close * (1 - C.STOP_ATR_MULT * atr) if "多" in act and "平" not in act else \
            close * (1 + C.STOP_ATR_MULT * atr) if "空" in act and "平" not in act else np.nan
        print(f"{sym} {last['time'].iloc[0]} 收盘 {close:g} | P多 {pl:.3f} P空 {ps:.3f} "
              f"P平多 {pxl:.3f} P平空 {pxs:.3f} | 阈值 开 {th_e} 平 {th_x} | 当前 {cur} → {act}"
              + (f"（下一根开盘执行，参考止损 {stop:g}）" if not np.isnan(stop) else ""))


if __name__ == "__main__":
    main()
