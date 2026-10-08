# -*- coding: utf-8 -*-
"""
build_data.py
对 kline_1mos 下所有币、所有周期（15m/5m/3m/1m）计算 EMA200 策略回测（SL6%/TP3%），
生成：
  1. 汇总表格 results/回测汇总.xlsx（每周期一个 sheet）+ results/回测汇总_15m.csv
  2. 逐笔交易明细 results/trades_{tf}/{coin}.csv
  3. Web 端索引 results/coins_{tf}.json（币列表 + 汇总，供下拉选择）
用于交互式 Web 图表查看器。
"""
import os, json, glob, time
import numpy as np
import pandas as pd
from common import ROOT, DATA_RAW, load_kline, add_emas, backtest, save_json

SL = 0.06   # 止损 6%
TP = 0.03   # 止盈 3%
TFS = ["15m", "5m", "3m", "1m"]

RESULT_DIR = os.path.join(ROOT, "results")


def run_coin(sym, tf, d):
    """对单币单周期回测，返回 (summary_dict, trades_df)。"""
    df = add_emas(load_kline(sym, tf))
    e = df["close"] > df["ema200"]
    trades, stats = backtest(df, e, ~e, sl=SL, tp=TP)
    s = dict(stats)
    s["coin"] = sym
    s["tf"] = tf
    s["sl"] = SL * 100
    s["tp"] = TP * 100
    # 逐笔明细（带时间）
    rows = []
    idx = df.index
    for t in trades:
        rows.append({
            "coin": sym, "tf": tf,
            "side": "多" if t["side"] == "L" else "空",
            "entry_time": str(idx[t["ei"]]),
            "exit_time": str(idx[t["xi"]]),
            "entry": t["entry"], "exit": t["exit"],
            "ret_pct": round(t["ret"] * 100, 3),
            "bars": t["bars"],
        })
    return s, pd.DataFrame(rows)


def main():
    t0 = time.time()
    os.makedirs(os.path.join(RESULT_DIR, "trades"), exist_ok=True)
    all_summary = {}
    excel_writer = None
    xlsx_path = os.path.join(RESULT_DIR, "回测汇总.xlsx")

    for tf in TFS:
        tf_dir = os.path.join(DATA_RAW, tf)
        files = sorted(glob.glob(os.path.join(tf_dir, f"*_{tf}.csv")))
        coins = [os.path.basename(f)[: -len(f"_{tf}.csv")] for f in files]
        print(f"\n[{tf}] 共 {len(coins)} 个币，开始回测...")
        trade_dir = os.path.join(RESULT_DIR, "trades", tf)
        os.makedirs(trade_dir, exist_ok=True)

        summary = []
        for k, sym in enumerate(coins, 1):
            try:
                s, tdf = run_coin(sym, tf, None)
                summary.append(s)
                if len(tdf):
                    tdf.to_csv(os.path.join(trade_dir, f"{sym}.csv"), index=False)
            except Exception as ex:
                print(f"  跳过 {sym}: {ex}")
            if k % 100 == 0:
                print(f"  进度 {k}/{len(coins)}  耗时 {time.time()-t0:.0f}s")
        sdf = pd.DataFrame(summary).sort_values("net", ascending=False)
        sdf = sdf[["coin", "tf", "net", "trades", "win", "loss", "winrate",
                    "avg", "profit_factor", "max_dd", "sl", "tp"]]
        sdf.to_csv(os.path.join(RESULT_DIR, f"回测汇总_{tf}.csv"), index=False)
        all_summary[tf] = sdf
        # 进程内保存 json 索引
        save_json(f"coins_{tf}.json", {
            "tf": tf, "sl": SL, "tp": TP,
            "coins": sdf.to_dict(orient="records"),
        })
        print(f"[{tf}] 完成，盈利币 {int((sdf['net']>0).sum())}/{len(sdf)}，"
              f"平均净利 {sdf['net'].mean():+.1f}%，平均胜率 {sdf['winrate'].mean():.1f}%")

    # 汇总 Excel（每周期一个 sheet）
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as w:
        for tf in TFS:
            all_summary[tf].to_excel(w, sheet_name=tf, index=False)
    print(f"\n完成，总耗时 {time.time()-t0:.0f}s")
    print("汇总表  :", xlsx_path)
    for tf in TFS:
        print(f"  CSV   :", os.path.join(RESULT_DIR, f"回测汇总_{tf}.csv"))
        print(f"  JSON  :", os.path.join(RESULT_DIR, f"coins_{tf}.json"))


if __name__ == "__main__":
    main()