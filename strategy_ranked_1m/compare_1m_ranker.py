#!/usr/bin/env python3
"""Development-only 1m-entry/15m-trend LambdaRank experiment."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import lightgbm as lgb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_variants import add_time_features

from ranked_1m import DATA, FEATURES, HOLDS, RISKS, RESULTS, build_dataset, label_all


ROOT = base.ROOT
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"


def _fit_ranker(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    if len(train) < 100 or len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_group"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d-%H")
    work = work.sort_values(["_group", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_group", sort=False).size().to_numpy(dtype=np.int32)
    x_train = work[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    x_score = score[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    model = lgb.LGBMRanker(
        objective="lambdarank", metric="ndcg", label_gain=[0, 1],
        n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4,
        min_child_samples=300, reg_alpha=0.5, reg_lambda=5.0,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(x_train, work["_label"].to_numpy(dtype=np.int8), group=groups)
    return model.predict(x_score)


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = _fit_ranker(
            train[train_mask], score[score_mask], y[train_mask],
        )
    return output


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    event_path = RESULTS / "candidate_events.csv"
    label_path = RESULTS / "labels_and_exits.npz"
    if event_path.exists() and label_path.exists():
        events = pd.read_csv(event_path)
        cached = np.load(label_path)
        labels, exits = cached["labels"], cached["exits"]
    else:
        events, data = build_dataset(symbols, start_ms, oos_end)
        events, labels, exits = label_all(events, data)
        events.reset_index(drop=True, inplace=True)
        events = add_time_features(events)
        events.to_csv(event_path, index=False)
        np.savez_compressed(label_path, labels=labels, exits=exits)
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]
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
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int))
            metric = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_1m_bars": hold, "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_1m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"],
        ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    config_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int))
    old_oos = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_1m_bars": configs[config_index][1],
        "candidate_events": len(events), "feature_count": len(FEATURES),
        "selection_rule": "development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
