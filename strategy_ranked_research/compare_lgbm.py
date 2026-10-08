#!/usr/bin/env python3
"""Development-only, strongly regularized LightGBM ranking comparison."""

from __future__ import annotations

import json

import lightgbm as lgb
import numpy as np
import pandas as pd

import ranked_research as rr
from compare_variants import add_time_features


RESULTS = rr.RESULTS


def fit_lgbm(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    x_train = train[features].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    x_score = score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    if len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    model = lgb.LGBMClassifier(
        n_estimators=200, learning_rate=0.03, num_leaves=7, max_depth=3,
        min_child_samples=500, subsample=0.8, colsample_bytree=0.8,
        reg_alpha=0.5, reg_lambda=5.0, class_weight="balanced",
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(x_train, y)
    return model.predict_proba(x_score)[:, 1]


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit_lgbm(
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
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index, (risk, hold) in enumerate(configs):
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            val = events[(events.signal_time >= train_end) & (events.signal_time < val_end)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
            metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "lgbm_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "config_index"], ascending=[False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "lgbm_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    selected_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, selected_index] > 0).astype(int), features)
    metric = rr.select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": selected_index, "risk_pct": configs[selected_index][0] * 100,
        "hold_3m_bars": configs[selected_index][1], "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": metric, "real_orders_allowed": False,
    }
    (RESULTS / "lgbm_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
