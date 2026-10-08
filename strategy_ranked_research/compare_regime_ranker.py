#!/usr/bin/env python3
"""Development-only regime-separated daily ranker."""

from __future__ import annotations

import json

import lightgbm as lgb
import numpy as np
import pandas as pd

import ranked_research as rr
from compare_variants import add_time_features


RESULTS = rr.RESULTS
CONFIGS_TO_TEST = (9, 14)
REGIME_THRESHOLD = 1.5


def fit_one(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    if len(train) < 100 or len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_day"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    work = work.sort_values(["_day", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_day", sort=False).size().to_numpy(dtype=np.int32)
    model = lgb.LGBMRanker(
        objective="lambdarank", metric="ndcg", label_gain=[0, 1],
        n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4,
        min_child_samples=300, reg_alpha=0.5, reg_lambda=5.0,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(work[features].replace([np.inf, -np.inf], np.nan).fillna(0.0), work["_label"].to_numpy(), group=groups)
    return model.predict(score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    train_regime = train.trend_alignment.abs().to_numpy() >= REGIME_THRESHOLD
    score_regime = score.trend_alignment.abs().to_numpy() >= REGIME_THRESHOLD
    for regime in (False, True):
        for side in (-1, 1):
            train_mask = train_regime & (train.side.to_numpy() == side) & (regime == train_regime)
            score_mask = score_regime & (score.side.to_numpy() == side) & (regime == score_regime)
            if not score_mask.any():
                continue
            output[score.index[score_mask].to_numpy("int64")] = fit_one(
                train[train_mask], score[score_mask], y[train_mask], features,
            )
    return output


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(RESULTS / "candidate_events.csv"))
    cached = np.load(RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
            metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "fold": fold_index, **metric})
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "regime_ranker_development_folds.csv", index=False)
    summary = frame.groupby(["config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    selected = summary.sort_values(["min_net_sum_pct", "min_win_rate_pct", "config_index"], ascending=[False, False, True], kind="stable").iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "regime_ranker_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    selected_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, selected_index] > 0).astype(int), features)
    metric = rr.select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": selected_index, "regime_threshold": REGIME_THRESHOLD,
        "risk_pct": 10.0 if selected_index == 9 else 15.0, "hold_bars": 20 if selected_index == 9 else 240,
        "selection_rule": "development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": metric, "real_orders_allowed": False,
    }
    (RESULTS / "regime_ranker_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
