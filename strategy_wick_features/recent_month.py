"""最近一个月（2026-10-13 → 2026-11-12）插针多单的信号数和盈亏：规则沿用冻结方案，不重新调参。

方案：深度 max(24σ, 5%)，止盈 0.8×深度，止损 1.0×深度，最长 120 分钟，只挂买单；
BTC 过去 60 分钟 z 值 < frozen.json 阈值时不挂；熔断 3 笔 / 240 分钟；每笔风险 0.5% 复利。
币种：2025–26 研究用过的全部币（286 个）+ 12 个主流币（算大盘面板）。数据来自 data.binance.vision：
10 月月度 1 分钟 K 线（前 12 天只做预热）+ 11 月 1–12 日日度文件；资金费率只有 10 月的月度文件（11 月持仓不计资金费）。
"""
from __future__ import annotations

import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

import wf_data as W
from wf_data import PF

sys.path.insert(0, str(PF.parent / "strategy_fast_move_ml"))
from fetch_data import KLINE_COLS, fetch_zip, read_zip_csv  # noqa: E402
from mk_data import WINDOWS, _prep  # noqa: E402
import opt_dev as O  # noqa: E402
import pf_trades as P  # noqa: E402
from pf_sim import breaker, simulate  # noqa: E402

UM = "https://data.binance.vision/data/futures/um"
OUT = W.ROOT / "data" / "recent"
START, END = "2026-10-13", "2026-11-12 23:59"
DAYS = pd.date_range("2026-11-01", "2026-11-12").strftime("%Y-%m-%d")
FROZEN = json.loads((W.ROOT / "frozen.json").read_text())["thresholds"]
COLS = ["open_time", "open", "high", "low", "close", "volume", "quote_volume"]


def symbols():
    s = {x[0] for x in W.universes() if x[3] >= "2026"}
    return sorted(s | set(P.ORIG))


def one(sym):
    p = OUT / f"{sym}_1m.parquet"
    if p.exists():
        return sym, "cached"
    raw = OUT / "raw" / sym; raw.mkdir(parents=True, exist_ok=True)
    kl = []
    b = fetch_zip(f"{UM}/monthly/klines/{sym}/1m/{sym}-1m-2026-10.zip", raw)
    if b is None:
        shutil.rmtree(raw, ignore_errors=True); return sym, "no_oct"
    kl.append(read_zip_csv(b, KLINE_COLS))
    miss = []
    for d in DAYS:
        b = fetch_zip(f"{UM}/daily/klines/{sym}/1m/{sym}-1m-{d}.zip", raw)
        (kl.append(read_zip_csv(b, KLINE_COLS)) if b is not None else miss.append(d))
    fb = fetch_zip(f"{UM}/monthly/fundingRate/{sym}/{sym}-fundingRate-2026-10.zip", raw)
    if fb is not None:
        f = read_zip_csv(fb, None); f.columns = [str(c) for c in f.columns]
        tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
        f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"}).to_csv(OUT / f"{sym}_funding.csv", index=False)
    df = pd.concat(kl, ignore_index=True)[COLS].astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in COLS[1:]:
        df[c] = df[c].astype("float64")
    df.to_parquet(p, index=False, compression="zstd")
    shutil.rmtree(raw, ignore_errors=True)
    return sym, ("ok" if not miss else f"missing {len(miss)} days")


def load(sym):
    return _prep(sym, OUT / f"{sym}_1m.parquet", OUT / f"{sym}_funding.csv")


def panel():
    cols = {}
    for s in P.ORIG:
        df, _ = load(s); lc = np.log(df.close)
        cols[s] = pd.Series(((lc - lc.shift(60)) / (df.sigma_pct * np.sqrt(60))).to_numpy(), index=df.open_time.to_numpy())
    return cols["BTCUSDT"].rename("btc_z60")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    syms = symbols()
    with ThreadPoolExecutor(4) as ex:
        status = dict(ex.map(one, syms))
    bad = {s: v for s, v in status.items() if v not in ("ok", "cached")}
    print("下载", len(syms), "异常", bad, flush=True)
    btc = panel(); parts = []
    for s in syms:
        if not (OUT / f"{s}_1m.parquet").exists():
            continue
        df, fund = load(s)
        tr = W.fills(df, fund, START, END)
        if len(tr):
            tr["btc_z60"] = btc.reindex(df.open_time.to_numpy()[tr.i_fill.to_numpy() - 1]).to_numpy()
            parts.append(tr)
    t = pd.concat(parts, ignore_index=True).sort_values("entry_time")
    t.to_parquet(OUT.parent / "recent_fills.parquet", index=False)
    res = {}
    for name, m in {"原方案（只熔断）": np.ones(len(t), bool), "推荐：BTC 过滤 + 熔断": ~(t.btc_z60 < FROZEN["btc_z60"]).to_numpy()}.items():
        b = breaker(t[m], 3, 240)
        s = simulate(b, {"WICK": 0.005}, START, END)
        daily = b.groupby(b.entry_time.dt.date).size()
        res[name] = {"成交笔数": int(len(b)), "有成交的天数": int(len(daily)), "每天平均": round(len(b) / 31, 2), "单日最多": int(daily.max()) if len(daily) else 0,
                     "胜率": round(float((b.net > 0).mean()), 3), "每笔平均R": round(float(b.R.mean()), 3), "合计R": round(float(b.R.sum()), 2),
                     "每笔平均净收益%": round(float(b.net.mean() * 100), 2), "账户收益%（每笔风险0.5%复利）": s.get("total_return_pct"),
                     "最大回撤%": s.get("max_dd_pct"), "平仓原因": b.reason.value_counts().to_dict()}
        print(name, json.dumps(res[name], ensure_ascii=False), flush=True)
    cols = ["symbol", "entry_time", "exit_time", "entry_price", "exit_price", "net", "R", "reason", "btc_z60"]
    keep = breaker(t[~(t.btc_z60 < FROZEN["btc_z60"]).to_numpy()], 3, 240)
    keep[cols].assign(net=lambda x: (x.net * 100).round(2), R=lambda x: x.R.round(2), btc_z60=lambda x: x.btc_z60.round(2)).to_csv(W.ROOT / "artifacts" / "recent_month_trades.csv", index=False)
    json.dump({"window": [START, END], "symbols": len(syms), "download_issues": bad, "results": res}, open(W.ROOT / "artifacts" / "recent_month.json", "w"), ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main()
