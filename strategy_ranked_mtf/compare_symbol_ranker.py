#!/usr/bin/env python3
"""Development-only ranker with a regularized symbol categorical feature."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from micro_features import MICRO_FEATURES
from mtf_ranker import FEATURES as MTF_FEATURES
from rich_features import RICH_FEATURES


ROOT = base.ROOT
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_symbol"
RESULTS.mkdir(parents=True, exist_ok=True)
BASE_FEATURES = MTF_FEATURES + RICH_FEATURES + MICRO_FEATURES


def fit_ranker(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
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
    model.fit(
        work[features].replace([np.inf, -np.inf], np.nan).fillna(0.0),
        work["_label"].to_numpy(dtype=np.int8), group=groups,
        categorical_feature=["symbol_code"],
    )
    return model.predict(score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit_ranker(
            train[train_mask], score[score_mask], y[train_mask], features,
        )
    return output


def main() -> None:
    audit = json.loads(base.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(HERE / "results_micro" / "micro_candidate_events.csv")
    symbols = {s: i for i, s in enumerate(sorted(events.symbol.astype(str).unique()))}
    events["symbol_code"] = events.symbol.astype(str).map(symbols).astype("int32")
    features = BASE_FEATURES + ["symbol_code"]
    cached = np.load(base.RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index, (risk, hold) in enumerate(configs):
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
            metric = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "symbol_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"], ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "symbol_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    config_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
    old_oos = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": configs[config_index][1],
        "feature_count": len(features), "symbol_count": len(symbols), "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "symbol_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
