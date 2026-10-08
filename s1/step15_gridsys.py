# -*- coding: utf-8 -*-
"""
step15_gridsys.py —— 系统性网格测试：周期组合 × EMA 组合 × 固定盈亏比
============================================================
测试目标：
  - 周期：1m / 3m / 5m / 15m（含跨周期：大周期定方向、小周期择时）
  - EMA：34 / 60 / 80 / 200（基于收盘价 close）
  - 风险：5 组固定盈亏比 1:1 → 1%:1% 3%:3% 5%:5% 10%:10% 15%:15%

阶段：
  1) 网格筛查（样本币）→ 全配置 × 每币结果
  2) 按 胜率/盈亏比/净利 排序，选出稳健候选
  3) 全币验证 + 训练/测试切分（防过拟合）

输出：results/gridsys.*.csv + gridsys_validation.csv + GRIDSYS_REPORT.md
"""
import os, json, argparse, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas,
                    backtest, summarize, save_json, EMA_LENS)

# ---------------- 配置 ----------------
SINGLE_TFS = [("1m", "1m"), ("3m", "3m"), ("5m", "5m"), ("15m", "15m")]
CROSS_TFS  = [("3m", "1m"), ("5m", "1m"), ("5m", "3m"),
              ("15m", "1m"), ("15m", "3m"), ("15m", "5m")]
RULES      = ["R1", "R2", "R3", "R4", "R5"]
PL_RATIOS  = [0.01, 0.03, 0.05, 0.10, 0.15]   # sl=tp=该值，1:1
MIN_TRADES = 30          # 统计显著性：单币最少笔数
SAMPLE_COINS = [
    "TUTUSDT", "UNIUSDT", "OPUSDT", "SUIUSDT", "INJUSDT", "DOGEUSDT",
    "SOLUSDT", "AAVEUSDT", "LINKUSDT", "ARBUSDT", "JUPUSDT", "AVAXUSDT",
]

_ema_cache = {}   # (tf, sym) -> df(with ema cols)


def get_df(sym, tf):
    key = (tf, sym)
    if key not in _ema_cache:
        _ema_cache[key] = add_emas(load_kline(sym, tf))
    return _ema_cache[key]


def align_bool(series_trend, entry_index):
    """大周期信号对齐到小周期索引，shift(1) 防未来函数，ffill 前向填充。"""
    return series_trend.shift(1).reindex(entry_index).ffill().fillna(False).values


def entry_conds(df, rule):
    """基于收盘价的入场条件 (l, s)。"""
    c, e34, e60, e80, e200 = (df["close"], df["ema34"], df["ema60"],
                              df["ema80"], df["ema200"])
    r34up = e34 > e34.shift(5)
    if rule == "R1":
        l = c > e200; s = c < e200
    elif rule == "R2":
        l = c > e34; s = c < e34
    elif rule == "R3":
        l = (c > e200) & (c > e34); s = (c < e200) & (c < e34)
    elif rule == "R4":
        l = (c > e200) & r34up; s = (c < e200) & (~r34up)
    elif rule == "R5":
        l = (c > e200) & (c > e80) & (c > e60) & (c > e34)
        s = (c < e200) & (c < e80) & (c < e60) & (c < e34)
    return l.values, s.values


def build_signal(sym, trend_tf, entry_tf, rule):
    """返回 (entry_df, long_cond, short_cond)。"""
    edf = get_df(sym, entry_tf)
    l, s = entry_conds(edf, rule)
    if trend_tf != entry_tf:
        tdf = get_df(sym, trend_tf)
        tl = align_bool(tdf["close"] > tdf["ema200"], edf.index)
        ts = align_bool(tdf["close"] < tdf["ema200"], edf.index)
        l = l & tl; s = s & ts
    return edf, l, s


def run_config(sym, trend_tf, entry_tf, rule, sl):
    edf, l, s = build_signal(sym, trend_tf, entry_tf, rule)
    trades, st = backtest(edf, l, s, sl=sl, tp=sl)   # 1:1
    return st


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--valid", action="store_true", help="只跑阶段3全币验证")
    ap.add_argument("--sample", nargs="+", default=SAMPLE_COINS)
    args = ap.parse_args()

    t_start = time.time()
    schemes = SINGLE_TFS + CROSS_TFS
    os.makedirs(RESULT_DIR, exist_ok=True)

    # ---------- 阶段1+2：网格筛查 ----------
    if not args.valid:
        rows = []
        for (trend_tf, entry_tf) in schemes:
            for rule in RULES:
                for sl in PL_RATIOS:
                    stats_list = []
                    for sym in args.sample:
                        try:
                            st = run_config(sym, trend_tf, entry_tf, rule, sl)
                            if st["trades"] >= MIN_TRADES:
                                stats_list.append(st)
                        except Exception:
                            pass
                    if not stats_list:
                        continue
                    a = pd.DataFrame(stats_list)
                    rows.append({
                        "trend_tf": trend_tf, "entry_tf": entry_tf,
                        "scheme": f"{trend_tf}>{entry_tf}",
                        "rule": rule, "sl_pct": sl * 100,
                        "n_coins": len(a), "total_trades": int(a["trades"].sum()),
                        "avg_winrate": round(a["winrate"].mean(), 1),
                        "avg_net": round(a["net"].mean(), 2),
                        "avg_pf": round(a["profit_factor"].replace([np.inf], np.nan).mean(), 2),
                        "avg_avg": round(a["avg"].mean(), 3),
                        "pct_profit_coins": round((a["net"] > 0).mean() * 100, 1),
                        "avg_maxdd": round(a["max_dd"].mean(), 2),
                    })
        grid = pd.DataFrame(rows)
        grid.to_csv(os.path.join(RESULT_DIR, "gridsys_all.csv"), index=False)
        print(f"[网格] 阶段1完成，共 {len(rows)} 组配置，耗时 {time.time()-t_start:.0f}s")
        print(grid.sort_values("avg_winrate", ascending=False).head(15).to_string(index=False))

        # 排序：优先胜率，需净利>0 且足够样本
        valid = grid[(grid["pct_profit_coins"] > 0) & (grid["total_trades"] >= 500)]
        valid = valid.copy()
        valid["score"] = (valid["avg_winrate"] * 0.5 +
                          np.minimum(valid["avg_pf"], 3) / 3 * 100 * 0.3 +
                          valid["pct_profit_coins"] * 0.2)
        top = valid.sort_values("score", ascending=False).head(20)
        top.to_csv(os.path.join(RESULT_DIR, "gridsys_top.csv"), index=False)
        print("\n[网格] 综合评分 Top20：")
        print(top.to_string(index=False))
        save_json("gridsys_meta.json", {
            "schemes": schemes, "rules": RULES, "pl_ratios": PL_RATIOS,
            "sample_coins": args.sample, "min_trades": MIN_TRADES,
        })

    # ---------- 阶段3：全币验证 + 训练/测试切分 ----------
    # 取 top 配置（若无网格则读存档）
    top_path = os.path.join(RESULT_DIR, "gridsys_top.csv")
    if os.path.exists(top_path):
        top_df = pd.read_csv(top_path)
    else:
        raise SystemExit("请先运行阶段1生成 gridsys_top.csv")
    top_configs = top_df[["trend_tf", "entry_tf", "rule", "sl_pct"]].head(8).to_dict("records")

    # 收集全币列表
    all_coins = {}
    for tf in ["1m", "3m", "5m", "15m"]:
        d = os.path.join(DATA_RAW, tf)
        all_coins[tf] = [f.split(f"_{tf}.csv")[0] for f in os.listdir(d) if f.endswith(f"_{tf}.csv")]

    val_rows = []
    for cfg in top_configs:
        trend_tf, entry_tf, rule, sl_pct = cfg["trend_tf"], cfg["entry_tf"], cfg["rule"], cfg["sl_pct"]
        sl = sl_pct / 100
        coins = all_coins[entry_tf]
        ncoin = profits = 0
        tr_wr, te_wr, tr_net, te_net = [], [], [], []
        for sym in coins:
            try:
                edf, l, s = build_signal(sym, trend_tf, entry_tf, rule)
                st_full = backtest(edf, l, s, sl=sl, tp=sl)[1]
                if st_full["trades"] < MIN_TRADES:
                    continue
                ncoin += 1
                if st_full["net"] > 0:
                    profits += 1
                # 训练/测试切分（按时间前70%/后30%）
                idx = edf.index
                cut = idx[int(len(idx) * 0.7)]
                train, test = idx < cut, idx >= cut
                st_tr = backtest(edf[train], l[train], s[train], sl=sl, tp=sl)[1]
                st_te = backtest(edf[test], l[test], s[test], sl=sl, tp=sl)[1]
                tr_wr.append(st_tr["winrate"]); te_wr.append(st_te["winrate"])
                tr_net.append(st_tr["net"]); te_net.append(st_te["net"])
            except Exception:
                pass
        val_rows.append({
            "scheme": f"{trend_tf}>{entry_tf}", "rule": rule, "sl_pct": sl_pct,
            "n_coins": ncoin, "pct_profit_coins": round(profits / max(ncoin, 1) * 100, 1),
            "avg_winrate_full": round(pd.Series(tr_wr).mean(), 1) if tr_wr else 0,
            "avg_net_full": round(pd.Series(tr_net + te_net).mean(), 2) if (tr_net or te_net) else 0,
            "train_winrate": round(pd.Series(tr_wr).mean(), 1) if tr_wr else 0,
            "test_winrate": round(pd.Series(te_wr).mean(), 1) if te_wr else 0,
            "train_net": round(pd.Series(tr_net).mean(), 2) if tr_net else 0,
            "test_net": round(pd.Series(te_net).mean(), 2) if te_net else 0,
            "wr_diff_tr_te": round((pd.Series(tr_wr).mean() - pd.Series(te_wr).mean()), 1) if (tr_wr and te_wr) else 0,
        })
    val = pd.DataFrame(val_rows)
    val.to_csv(os.path.join(RESULT_DIR, "gridsys_validation.csv"), index=False)
    print("\n[验证] 全币 + 训练/测试切分：")
    print(val.to_string(index=False))
    print(f"\n总耗时 {time.time()-t_start:.0f}s")


if __name__ == "__main__":
    main()