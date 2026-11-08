"""v2 数据：在 ds_{SYM}.parquet 基础上
- 把持续 ≤ MIN_ENTRY_EVENT_MIN 分钟的急涨/急跌从开仓标签中去掉（置 0）；
- 增加三重障碍结果 tb_long / tb_short（二次确认模型目标）。
输出 data/ds2_{SYM}.parquet 与 artifacts/v2/label_summary.json
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import config_v2 as C
from meta import triple_barrier


def main():
    C.ARTIFACT_DIR_V2.mkdir(parents=True, exist_ok=True)
    summ = {}
    for sym in C.SYMBOLS:
        df = pd.read_parquet(C.DATA_DIR / f"ds_{sym}.parquet")
        ev = pd.read_csv(C.DATA_DIR / f"fast_moves_{sym}.csv", parse_dates=["start_time", "end_time"])
        short = ev[ev.minutes <= C.MIN_ENTRY_EVENT_MIN]
        t = df["time"].to_numpy()
        a = np.searchsorted(t, short.start_time.to_numpy()); b = np.searchsorted(t, short.end_time.to_numpy())
        mask = np.zeros(len(df), bool)
        for i, j in zip(a, b):
            mask[i:j] = True
        before = int(df.entry.isin([1, 2]).sum())
        df.loc[mask & df.entry.isin([1, 2]).to_numpy(), "entry"] = 0
        tl, ts = triple_barrier(df.open.to_numpy(), df.high.to_numpy(), df.low.to_numpy(),
                                df.sigma.to_numpy().astype(np.float64), df.contig.to_numpy(),
                                C.TB_TP_SIGMA, C.TB_SL_SIGMA, C.TB_HORIZON)
        df["tb_long"] = tl; df["tb_short"] = ts
        df.to_parquet(C.DATA_DIR / f"ds2_{sym}.parquet", index=False)
        dev = df[(df.split == "dev") & df.valid_feat]
        summ[sym] = {"entry_rows_removed_short_events": before - int(df.entry.isin([1, 2]).sum()),
                     "short_events": int(len(short)),
                     "tb_long_win_rate_dev": round(float((dev.tb_long == 1).sum() / (dev.tb_long >= 0).sum()), 4),
                     "tb_short_win_rate_dev": round(float((dev.tb_short == 1).sum() / (dev.tb_short >= 0).sum()), 4)}
        print(sym, summ[sym])
    (C.ARTIFACT_DIR_V2 / "label_summary.json").write_text(json.dumps(summ, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
