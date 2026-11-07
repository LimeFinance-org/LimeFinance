"""生成分钟级数据集：因果特征 + 急涨急跌标签。

输出
- data/ds_{SYMBOL}.parquet        逐分钟特征与标签
- data/fast_moves_{SYMBOL}.csv    每一次急涨 / 急跌事件（起止时间、幅度、持续分钟）
- artifacts/label_summary.json    事件统计：次数、每天次数、幅度、时长分布（≤15 / 15–60 / 60–180 / 180–360 分钟）
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import config as C
from features import add_btc_context, build_symbol
from labeling import label_symbol

BUCKETS = [(0, 15, "≤15分钟"), (15, 60, "15–60分钟"), (60, 180, "1–3小时"), (180, 360, "3–6小时")]


def split_of(t: pd.Series) -> pd.Series:
    s = pd.Series("none", index=t.index)
    s[(t >= C.DEV_START) & (t <= C.DEV_END)] = "dev"
    s[(t >= C.TEST_START) & (t <= C.TEST_END)] = "test"
    return s


def event_stats(ev: pd.DataFrame, days: float) -> dict:
    out = {"events": int(len(ev)), "per_day": round(len(ev) / days, 2)}
    for d, name in (("up", "急涨"), ("down", "急跌")):
        x = ev[ev.direction == d]
        out[name] = {"count": int(len(x)),
                     "median_pct": round(float(x.magnitude.median() * 100), 2) if len(x) else None,
                     "p90_pct": round(float(x.magnitude.quantile(.9) * 100), 2) if len(x) else None}
    out["duration_share"] = {name: round(float(((ev.minutes > a) & (ev.minutes <= b)).mean()), 3)
                             for a, b, name in BUCKETS}
    out["median_minutes"] = float(ev.minutes.median()) if len(ev) else None
    return out


def main():
    C.ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    btc = build_symbol("BTCUSDT")
    summary = {}
    for sym in C.SYMBOLS:
        df = btc.copy() if sym == "BTCUSDT" else build_symbol(sym)
        lab, ev = label_symbol(df)
        df = pd.concat([df, lab], axis=1)
        df = add_btc_context(df, btc)
        df["split"] = split_of(df["time"])
        df.to_parquet(C.DATA_DIR / f"ds_{sym}.parquet", index=False)
        ev.to_csv(C.DATA_DIR / f"fast_moves_{sym}.csv", index=False)
        ev["split"] = split_of(ev["start_time"])
        s = {}
        for sp in ("dev", "test"):
            t = df.loc[df.split == sp, "time"]
            days = (t.max() - t.min()).total_seconds() / 86400 if len(t) else 1
            s[sp] = event_stats(ev[ev.split == sp], days)
        lab_ok = df[df.entry.notna() & df.valid_feat]
        s["entry_label_share"] = {"long_zone": round(float((lab_ok.entry == 1).mean()), 4),
                                  "short_zone": round(float((lab_ok.entry == 2).mean()), 4)}
        s["valid_rows"] = int(df.valid_feat.sum())
        summary[sym] = s
        print(sym, json.dumps(s, ensure_ascii=False))
        del df
    (C.ARTIFACT_DIR / "label_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    np.random.seed(C.RANDOM_SEED)
    main()
