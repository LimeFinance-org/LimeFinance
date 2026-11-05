"""Dev test: calendar-anchored + round-number features on top of V1 features (same split as dev_models)."""
import gc, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA, SYMS
from dev_models import load, at_volumes, BASE

def anchors(sym):
    r = pd.read_parquet(DATA / f"{sym}_1m.parquet", columns=["i_close", "i_high", "i_low"])
    ts = pd.to_datetime(r.index, unit="ms"); c = r.i_close; lc = np.log(c)
    day = ts.floor("D"); hour = ts.floor("h")
    f = pd.DataFrame(index=r.index)
    g = lc.groupby(day)
    f["day_ret"] = lc - g.transform("first")
    f["day_pos"] = (lc - np.log(r.i_low).groupby(day).cummin()) / (np.log(r.i_high).groupby(day).cummax() - np.log(r.i_low).groupby(day).cummin())
    f["hour_ret"] = lc - lc.groupby(hour).transform("first")
    prev_close = lc.groupby(day).last().shift(1)
    f["vs_prev_day_close"] = lc - prev_close.reindex(day).values
    dh = np.log(r.i_high).groupby(day).max().shift(1).reindex(day).values
    dl = np.log(r.i_low).groupby(day).min().shift(1).reindex(day).values
    f["vs_prev_day_high"] = lc - dh; f["vs_prev_day_low"] = lc - dl
    step = 1000.0 if sym == "BTCUSDT" else 100.0
    for k, s in [("rn1", step), ("rn5", step * 5)]:
        f[f"{k}_dist"] = (c / s - np.round(c / s)) * s / c
    f["sym"] = float(SYMS.index(sym)); f["ts"] = ts
    return f.astype({c: "float32" for c in f.columns if c not in ("ts",)})

df, F = load()
a = pd.concat([anchors(s) for s in SYMS])
df = df.merge(a, on=["ts", "sym"], how="left"); del a; gc.collect()
F2 = F + ["day_ret", "day_pos", "hour_ret", "vs_prev_day_close", "vs_prev_day_high", "vs_prev_day_low", "rn1_dist", "rn5_dist"]
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
p = lgb.LGBMClassifier(**BASE).fit(df.loc[tr, F2], y).predict_proba(df.loc[ev, F2])[:, 1]
print("anchor", at_volumes(df.loc[ev, "ts"].values, np.abs(p - .5), df.loc[ev, "_ret_fwd"].values, p > .5), flush=True)
