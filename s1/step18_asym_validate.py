# -*- coding: utf-8 -*-
"""
step18_asym_validate.py —— 不对称盈亏比(TP<SL)提升胜率 + 全币训练/测试验证
============================================================
1) 样本筛查不对称 (tp,sl) × 增强器
2) 对达到≥70%胜率且净利>0 的配置做全币验证 + 训练/测试切分
如实报告胜率与盈亏比(此时非 1:1)的权衡。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas,
                    backtest, save_json)

MIN_TRADES = 30
SAMPLE = ["TUTUSDT", "UNIUSDT", "OPUSDT", "SUIUSDT", "INJUSDT", "DOGEUSDT",
          "SOLUSDT", "AAVEUSDT", "LINKUSDT", "ARBUSDT", "JUPUSDT", "AVAXUSDT"]
_ASYM = [(0.02, 0.08), (0.02, 0.10), (0.03, 0.08), (0.03, 0.10),
         (0.03, 0.15), (0.05, 0.10), (0.05, 0.15), (0.02, 0.15)]
_BOOST = ["base", "long_only", "t55_lon", "t60_lon", "t55+vol", "roc+slope"]

_cache = {}


def get_df(sym):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["taker_ratio"] = (df["taker_buy_base"] / df["volume"]).fillna(0.5)
        df["vol_ma20"] = df["volume"].rolling(20).mean()
        df["vol_ratio"] = (df["volume"] / df["vol_ma20"]).fillna(1.0)
        df["roc5"] = df["close"].pct_change(5).fillna(0.0)
        df["ema34_up"] = df["ema34"] > df["ema34"].shift(5)
        _cache[sym] = df
    return _cache[sym]


def boost(df, name):
    ones = np.ones(len(df), bool); zeros = np.zeros(len(df), bool)
    tr = df["taker_ratio"]; vr = df["vol_ratio"]
    roc = df["roc5"]; up = df["ema34_up"]
    m = {
        "base":      (ones, ones),
        "long_only": (ones, zeros),
        "t55_lon":   (tr > .55, zeros),
        "t60_lon":   (tr > .60, zeros),
        "t55+vol":   ((tr > .55) & (vr > 1.2), (tr < .45) & (vr > 1.2)),
        "roc+slope": ((roc > .005) & up, (roc < -.005) & (~up)),
    }
    return m[name]


def signal(df, booster):
    le, se = boost(df, booster)
    l = (df["close"] > df["ema34"]).values & le
    s = (df["close"] < df["ema34"]).values & se
    return df, l, s


def main():
    t0 = time.time()
    # ---- 阶段A: 样本筛查 ----
    rows = []
    for tp, sl in _ASYM:
        for bo in _BOOST:
            sts = []
            for sym in SAMPLE:
                try:
                    df, l, s = signal(get_df(sym), bo)
                    st = backtest(df, l, s, sl=sl, tp=tp,
                                  long_only=(bo == "long_only"))[1]
                    if st["trades"] >= MIN_TRADES:
                        sts.append(st)
                except Exception:
                    pass
            if not sts:
                continue
            a = pd.DataFrame(sts)
            rows.append({
                "booster": bo, "tp_pct": tp * 100, "sl_pct": sl * 100,
                "n_coins": len(a), "total_trades": int(a["trades"].sum()),
                "avg_winrate": round(a["winrate"].mean(), 1),
                "avg_net": round(a["net"].mean(), 2),
                "avg_pf": round(a["profit_factor"].replace([np.inf], np.nan).mean(), 2),
                "pct_profit_coins": round((a["net"] > 0).mean() * 100, 1),
            })
    g = pd.DataFrame(rows)
    g.to_csv(os.path.join(RESULT_DIR, "asym_screen.csv"), index=False)
    print(f"[A] 不对称筛查 {len(rows)} 组合，耗时 {time.time()-t0:.0f}s\n样本内 胜率>=70 且 净利>0：")
    cand = g[(g["avg_winrate"] >= 70) & (g["avg_net"] > 0) & (g["n_coins"] >= 6)]
    print(cand.sort_values("avg_winrate", ascending=False).to_string(index=False))
    print("\n样本内 Top (按胜率)：")
    print(g.sort_values("avg_winrate", ascending=False).head(18).to_string(index=False))

    # ---- 阶段B: 全币验证 + 训练/测试 ----
    if cand.empty:
        print("\n!! 样本内无稳健≥70%配置，取样本内胜率最高的 6 个做全币验证看真实表现。")
        cand = g.sort_values("avg_winrate", ascending=False).head(6)
    all_coins = sorted(f.split("_15m.csv")[0]
                       for f in os.listdir(os.path.join(DATA_RAW, "15m"))
                       if f.endswith("_15m.csv"))
    out = []
    for _, r in cand.iterrows():
        tp, sl, bo = r["tp_pct"] / 100, r["sl_pct"] / 100, r["booster"]
        ncoin = prof = 0
        wr, te_wr, net, te_net = [], [], [], []
        for sym in all_coins:
            try:
                df, l, s = signal(get_df(sym), bo)
                idf = df.index
                cut = idf[int(len(idf) * 0.7)]
                tr, te = idf < cut, idf >= cut
                st = backtest(df, l, s, sl=sl, tp=tp, long_only=(bo == "long_only"))[1]
                if st["trades"] < MIN_TRADES:
                    continue
                ncoin += 1
                if st["net"] > 0:
                    prof += 1
                st_tr = backtest(df[tr], l[tr], s[tr], sl=sl, tp=tp,
                                 long_only=(bo == "long_only"))[1]
                st_te = backtest(df[te], l[te], s[te], sl=sl, tp=tp,
                                 long_only=(bo == "long_only"))[1]
                wr.append(st_tr["winrate"]); te_wr.append(st_te["winrate"])
                net.append(st_tr["net"] + st_te["net"]); te_net.append(st_te["net"])
            except Exception:
                pass
        out.append({
            "booster": bo, "tp_pct": r["tp_pct"], "sl_pct": r["sl_pct"],
            "n_coins": ncoin, "pct_profit_coins": round(prof / max(ncoin, 1) * 100, 1),
            "train_winrate": round(pd.Series(wr).mean(), 1) if wr else 0,
            "test_winrate": round(pd.Series(te_wr).mean(), 1) if te_wr else 0,
            "wr_diff": round((pd.Series(wr).mean() - pd.Series(te_wr).mean()), 1) if (wr and te_wr) else 0,
            "full_net": round(pd.Series(net).mean(), 2) if net else 0,
            "test_net": round(pd.Series(te_net).mean(), 2) if te_net else 0,
        })
    v = pd.DataFrame(out)
    v.to_csv(os.path.join(RESULT_DIR, "asym_validation.csv"), index=False)
    print("\n[B] 全币验证 + 训练/测试切分：")
    print(v.to_string(index=False))
    hit70 = v[(v["test_winrate"] >= 70) & (v["full_net"] > 0)]
    print(f"\n达成 测试胜率>=70% 且 净利>0： {len(hit70)} 个")
    if len(hit70):
        print(hit70.to_string(index=False))
    save_json("asym_meta.json", {"sample": SAMPLE, "asym": _ASYM, "boosters": _BOOST})
    print(f"\n总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()