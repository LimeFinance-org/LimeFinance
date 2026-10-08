#!/usr/bin/env python3
"""Development-only comparison of low-complexity ranking variants."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import ranked_research as rr


HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"


def add_time_features(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    dt = pd.to_datetime(result.signal_time, unit="ms", utc=True)
    minute = dt.dt.hour * 60 + dt.dt.minute
    angle = 2.0 * np.pi * minute.to_numpy(float) / 1440.0
    result["hour_sin"] = np.sin(angle)
    result["hour_cos"] = np.cos(angle)
    result["weekday"] = dt.dt.dayofweek.to_numpy(float) / 6.0
    return result


def fit_pipeline(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    x_train = train[features].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    x_score = score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    if len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    model = Pipeline([
        ("scale", StandardScaler()),
        ("logit", LogisticRegression(C=0.30, class_weight="balanced", max_iter=300, random_state=20260811)),
    ])
    model.fit(x_train, y)
    return model.predict_proba(x_score)[:, 1]


def predict_variant(name: str, train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    if name == "pooled_time":
        return fit_pipeline(train, score, y, features)
    if name == "separate_side":
        output = np.zeros(len(score), dtype=float)
        for side in (-1, 1):
            train_side = train[train.side == side]
            score_side = score[score.side == side]
            if score_side.empty:
                continue
            train_side_mask = train.side.to_numpy() == side
            output[score_side.index.to_numpy("int64")] = fit_pipeline(
                train_side, score_side, y[train_side_mask], features
            )
        return output
    raise ValueError(name)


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
    for variant in ("pooled_time", "separate_side"):
        for config_index, (risk, hold) in enumerate(configs):
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
                val = events[(events.signal_time >= train_end) & (events.signal_time < val_end)]
                if len(train) < 100 or val.empty:
                    continue
                scores = predict_variant(variant, train, events, (labels[train.index, config_index] > 0).astype(int), features)
                metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
                rows.append({"variant": variant, "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "variant_development_folds.csv", index=False)
    summary = frame.groupby(["variant", "config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    pool = summary[summary.eligible_frequency]
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "variant", "config_index"], ascending=[False, False, True, True], kind="stable"
    ).iloc[0]
    summary["selected_for_oos"] = (summary.variant == selected.variant) & (summary.config_index == selected.config_index)
    summary.to_csv(RESULTS / "variant_development_summary.csv", index=False)

    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    selected_index = int(selected.config_index)
    scores = predict_variant(str(selected.variant), train, events, (labels[train.index, selected_index] > 0).astype(int), features)
    metric = rr.select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_variant": str(selected.variant), "selected_config_index": selected_index,
        "risk_pct": configs[selected_index][0] * 100, "hold_3m_bars": configs[selected_index][1],
        "selection_rule": "development folds only: highest minimum net, then minimum win rate",
        "oos": metric, "real_orders_allowed": False,
    }
    (RESULTS / "variant_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
