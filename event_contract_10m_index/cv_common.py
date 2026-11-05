"""V4 shared harness: BTC/ETH 2020-01-02..2026-11-04, V1 features, 4 time blocks, rolling-threshold evaluation."""
import json, gc
from pathlib import Path
import numpy as np, pandas as pd
from features import DATA
from rolling_threshold import rolling_select

V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
BLOCKS = [("B1_2020", "2020-01-02", "2021-01-01"), ("B2_2021_22", "2021-01-01", "2023-01-01"),
          ("B3_2023_24", "2023-01-01", "2025-01-01"), ("B4_2025_26", "2025-01-01", "2026-11-05")]
TARGETS = [10, 20, 40]
CACHE = DATA / "cv"


def build_cache():
    CACHE.mkdir(exist_ok=True)
    Xs, metas = [], []
    for k in ["holdout", "dev"]:
        d = pd.read_parquet(DATA / f"features_v3_{k}.parquet", columns=V1 + ["ts", "_ret_fwd", "_ret_fwd_delay"])
        d = d[d.ts >= "2020-01-02"]
        Xs.append(d[V1].to_numpy(np.float32)); metas.append(d[["ts", "sym", "_ret_fwd", "_ret_fwd_delay"]].reset_index(drop=True))
        del d; gc.collect()
    X = np.concatenate(Xs); meta = pd.concat(metas, ignore_index=True)
    np.save(CACHE / "X.npy", X); meta.to_parquet(CACHE / "meta.parquet")


def load():
    if not (CACHE / "X.npy").exists():
        build_cache()
    X = np.load(CACHE / "X.npy", mmap_mode="r")
    meta = pd.read_parquet(CACHE / "meta.parquet")
    return X, meta


def folds(meta):
    """yield (block_name, train_mask, test_mask); train excludes the test block +/- 1 day and keeps even minutes only."""
    ts = meta.ts.values
    even = (meta.ts.dt.minute.values % 2) == 0
    for name, a, b in BLOCKS:
        a, b = np.datetime64(pd.Timestamp(a)), np.datetime64(pd.Timestamp(b))
        test = (ts >= a) & (ts < b)
        buf = (ts >= a - np.timedelta64(1, "D")) & (ts < b + np.timedelta64(1, "D"))
        yield name, (~buf) & even, test


def evaluate(meta, p, label=""):
    rows = []
    up = p > 0.5; conf = np.abs(p - 0.5)
    win = np.where(up, meta._ret_fwd.values > 0, meta._ret_fwd.values < 0)
    for name, a, b in BLOCKS:
        m = ((meta.ts >= a) & (meta.ts < b)).values
        for t in TARGETS:
            s = rolling_select(meta.ts.values[m], conf[m], t)
            rows.append({"model": label, "block": name, "target": t, "n": int(s.sum()), "acc": float(win[m][s].mean())})
    return pd.DataFrame(rows)
