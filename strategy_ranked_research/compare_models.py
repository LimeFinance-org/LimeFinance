#!/usr/bin/env python3
"""Compare two predeclared ranking models on development folds, then freeze one."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

from ranked_research import (
    FEATURES, HOLDS, RISKS, TOP_PER_DAY, EMA_AUDIT, RESULTS,
    fit_predict, select_and_measure,
)


def hgb_predict(train: pd.DataFrame, score_frame: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    x_train = train[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    x_score = score_frame[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    if len(np.unique(y)) < 2:
        return np.full(len(score_frame), float(y.mean()) if len(y) else 0.0)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weights = np.where(y == 1, len(y) / (2.0 * positive), len(y) / (2.0 * negative))
    model = HistGradientBoostingClassifier(
        learning_rate=0.05, max_iter=150, max_leaf_nodes=15,
        min_samples_leaf=200, l2_regularization=2.0,
        random_state=20260811,
    )
    model.fit(x_train, y, sample_weight=weights)
    return model.predict_proba(x_score)[:, 1]


def main() -> None:
    audit = json.loads(EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(RESULTS / "candidate_events.csv")
    cached = np.load(RESULTS / "labels_and_exits.npz")
    labels = cached["labels"]
    exits = cached["exits"]
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]
    model_names = ["logit", "hgb"]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for model_name in model_names:
        for config_index, (risk, hold) in enumerate(configs):
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
                val = events[(events.signal_time >= train_end) & (events.signal_time < val_end)]
                y = (labels[train.index, config_index] > 0).astype(int)
                if len(train) < 100 or val.empty:
                    continue
                scores = fit_predict(train, events, y) if model_name == "logit" else hgb_predict(train, events, y)
                metric = select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
                rows.append({"model": model_name, "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
    folds_frame = pd.DataFrame(rows)
    folds_frame.to_csv(RESULTS / "model_development_folds.csv", index=False)
    summary = folds_frame.groupby(["model", "config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_signals_per_day=("signals_per_day", "mean"),
        min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= TOP_PER_DAY
    pool = summary[summary.eligible_frequency]
    if pool.empty:
        pool = summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_signals_per_day", "model", "config_index"],
        ascending=[False, False, False, True, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.model == selected.model) & (summary.config_index == selected.config_index)
    summary.to_csv(RESULTS / "model_development_summary.csv", index=False)

    selected_model = str(selected.model)
    selected_index = int(selected.config_index)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    y = (labels[train.index, selected_index] > 0).astype(int)
    if selected_model == "logit":
        scores = fit_predict(train, events, y)
    else:
        scores = hgb_predict(train, events, y)
    oos = select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_model": selected_model, "selected_config_index": selected_index,
        "selected_risk_pct": float(configs[selected_index][0] * 100),
        "selected_hold_3m_bars": int(configs[selected_index][1]),
        "selection_rule": "development folds only: highest minimum fold net, then minimum fold win rate",
        "oos": oos, "real_orders_allowed": False,
    }
    (RESULTS / "model_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
