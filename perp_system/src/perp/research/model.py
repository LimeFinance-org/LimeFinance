"""Walk-forward meta-model: predict net return of each exit policy for each candidate.

For validation month V the model is trained on the TRAIN_MONTHS months before V.
Training rows whose label window can reach into V (decision time later than
V start - max hold - 1 minute) are purged. Nothing from V or later is used.

    python -m perp.research.model 2025-01 2025-12      # dev walk-forward predictions
"""
from __future__ import annotations

import json
import sys
import time

import lightgbm as lgb
import numpy as np
import polars as pl

from perp import config
from perp.research.dataset import LABEL_COLS, OUT as DATASET_DIR
from perp.research.labels import HOLD, SL_K, TP_M

MIN_MS = 60_000
TRAIN_MONTHS = 12
PRED_DIR = config.DATA_DIR / "predictions" / "v1"
NON_FEATURES = {"time", "symbol"} | set(LABEL_COLS)
# Policy subset modelled (index into SL_K, TP_M, HOLD); covers every stop size, two
# target ratios and four holding times so the selector can trade off speed vs edge.
POLICIES = [(a, b, q) for a in range(len(SL_K)) for b in (1, 3) for q in (1, 2, 3, 5)]
PARAMS = dict(objective="huber", alpha=0.01, learning_rate=0.05, num_leaves=31,
              min_data_in_leaf=300, bagging_fraction=0.7, bagging_freq=1, feature_fraction=0.7,
              lambda_l2=1.0, verbose=-1, num_threads=4, seed=7)
N_ROUNDS = 300


def pol_col(p) -> str:
    return f"r_{p[0]}_{p[1]}_{p[2]}"


def _ym(s: str) -> tuple[int, int]:
    y, m = map(int, s.split("-"))
    return y, m


def _shift(y, m, k):
    t = y * 12 + (m - 1) + k
    return t // 12, t % 12 + 1


def load(months: list[tuple[int, int]]) -> pl.DataFrame:
    files = [DATASET_DIR / f"{y:04d}-{m:02d}.parquet" for y, m in months]
    files = [f for f in files if f.exists()]
    return pl.concat([pl.read_parquet(f) for f in files], how="vertical_relaxed") if files else pl.DataFrame()


def feature_cols(df: pl.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in NON_FEATURES]


def fit_predict(train: pl.DataFrame, val: pl.DataFrame) -> tuple[np.ndarray, list[str]]:
    feats = feature_cols(train)
    Xtr = train.select(feats).to_numpy().astype(np.float32)
    Xva = val.select(feats).to_numpy().astype(np.float32)
    preds = np.zeros((len(val), len(POLICIES)), np.float32)
    base = lgb.Dataset(Xtr, free_raw_data=False, params={"max_bin": 63})
    base.construct()
    for k, p in enumerate(POLICIES):
        y = np.clip(train[pol_col(p)].to_numpy(), -0.05, 0.05)
        ds = lgb.Dataset(Xtr, label=y, reference=base, params={"max_bin": 63})
        booster = lgb.train(PARAMS, ds, num_boost_round=N_ROUNDS)
        preds[:, k] = booster.predict(Xva)
    return preds, feats


def walk_forward(first: str, last: str) -> None:
    PRED_DIR.mkdir(parents=True, exist_ok=True)
    y, m = _ym(first)
    y2, m2 = _ym(last)
    while (y, m) <= (y2, m2):
        out = PRED_DIR / f"{y:04d}-{m:02d}.parquet"
        if not out.exists():
            t0 = time.time()
            val = load([(y, m)])
            train = load([_shift(y, m, -k) for k in range(TRAIN_MONTHS, 0, -1)])
            v_start = int(val["time"].min()) if len(val) else 0
            from datetime import datetime, timezone
            v_start = int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)
            purge = v_start - (int(HOLD.max()) + 1) * MIN_MS
            train = train.filter(pl.col("time") < purge)
            assert train["time"].max() < v_start and val["time"].min() >= v_start
            preds, feats = fit_predict(train, val)
            res = val.select("time", "symbol", "side", "etype", "rank", "atr_60", "vol_60", "qv_1440", "slip",
                             *[pol_col(p) for p in POLICIES])
            res = res.with_columns([pl.Series(f"p_{pol_col(p)}", preds[:, k]) for k, p in enumerate(POLICIES)])
            res.write_parquet(out)
            meta = {"train_rows": train.height, "val_rows": val.height, "train_from": str(_shift(y, m, -TRAIN_MONTHS)),
                    "purge_before_ms": purge, "features": feats, "policies": POLICIES, "params": PARAMS,
                    "seconds": round(time.time() - t0, 1)}
            out.with_suffix(".json").write_text(json.dumps(meta, indent=1))
            print(f"{y:04d}-{m:02d} train={train.height} val={val.height} sec={meta['seconds']}", flush=True)
        y, m = _shift(y, m, 1)


if __name__ == "__main__":
    walk_forward(*sys.argv[1:3])
