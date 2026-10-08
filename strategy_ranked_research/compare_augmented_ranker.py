#!/usr/bin/env python3
"""Development-only ranker with causal cross-sectional feature augmentation."""

from __future__ import annotations

import json

import lightgbm as lgb
import numpy as np
import pandas as pd

import ranked_research as rr
from compare_variants import add_time_features


RESULTS = rr.RESULTS
BASE_FEATURES = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]


def augment(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    result = add_time_features(frame)
    extra: list[str] = []
    for feature in rr.FEATURES:
        name = f"{feature}_xrank"
        result[name] = result.groupby("signal_time", sort=False)[feature].rank(pct=True)
        extra.append(name)
    result["trend_stack_interaction"] = result.trend_alignment * result.ema_stack
    result["trend_slope_interaction"] = result.trend_alignment * (result.slope34 + result.slope80)
    result["pullback_quality"] = result.pullback * result.trend_alignment
    result["cross_quality"] = result.cross * result.trend_alignment
    result["volatility_score"] = np.log1p(np.maximum(result.atr_pct, 0.0) * 10.0)
    result["extension_abs"] = np.abs(result.price_ema34)
    extra.extend([
        "trend_stack_interaction", "trend_slope_interaction", "pullback_quality",
        "cross_quality", "volatility_score", "extension_abs",
    ])
    return result, BASE_FEATURES + extra


MODEL_PARAMS = {
    "regular": dict(n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4, min_child_samples=300, reg_alpha=0.5, reg_lambda=5.0),
    "shallow": dict(n_estimators=400, learning_rate=0.02, num_leaves=7, max_depth=3, min_child_samples=200, reg_alpha=1.0, reg_lambda=10.0),
    "medium": dict(n_estimators=300, learning_rate=0.02, num_leaves=31, max_depth=5, min_child_samples=1000, reg_alpha=1.0, reg_lambda=10.0),
}


def fit_ranker(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str], variant: str) -> np.ndarray:
    if len(train) < 100 or len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_day"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    work = work.sort_values(["_day", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_day", sort=False).size().to_numpy(dtype=np.int32)
    clean_train = work[features].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    clean_score = score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    params = MODEL_PARAMS[variant]
    model = lgb.LGBMRanker(
        objective="lambdarank", metric="ndcg", label_gain=[0, 1],
        **params, random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(clean_train, work["_label"].to_numpy(dtype=np.int8), group=groups)
    return model.predict(clean_score)


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str], variant: str) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit_ranker(
            train[train_mask], score[score_mask], y[train_mask], features, variant,
        )
    return output


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events, features = augment(pd.read_csv(RESULTS / "candidate_events.csv"))
    cached = np.load(RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    rr.TOP_PER_DAY = 50
    for variant in MODEL_PARAMS:
        for config_index, (risk, hold) in enumerate(configs):
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
                train_y = (labels[train.index, config_index] > 0).astype(int)
                scores = predict(train, events, train_y, features, variant)
                metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
                rows.append({"variant": variant, "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
            print(f"finished {variant} config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "augmented_ranker_development_folds.csv", index=False)
    summary = frame.groupby(["variant", "config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "variant", "config_index"],
        ascending=[False, False, False, True, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.variant == selected.variant) & (summary.config_index == selected.config_index)
    summary.to_csv(RESULTS / "augmented_ranker_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    selected_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, selected_index] > 0).astype(int), features, str(selected.variant))
    metric = rr.select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_variant": str(selected.variant), "selected_config_index": selected_index,
        "risk_pct": configs[selected_index][0] * 100, "hold_3m_bars": configs[selected_index][1],
        "feature_count": len(features), "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": metric, "real_orders_allowed": False,
    }
    (RESULTS / "augmented_ranker_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
