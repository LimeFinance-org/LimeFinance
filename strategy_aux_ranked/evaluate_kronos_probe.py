#!/usr/bin/env python3
"""Causal evaluation of frozen Kronos representations for signal ranking.

This is a deliberately modest first-stage test.  Kronos is frozen; only a
small linear head is fitted on chronological training windows.  The target is
the already-built next-bar/stop-target label, not a future candle supplied to
the model.  All scalers are fit inside each training fold and the validation
window is purged by the label horizon.

The 10k representation cache is a stratified-in-time stride sample, so this
report measures predictive/ranking lift rather than a production signal count.
It is not a license to trade the model.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
EVENTS_PATH = HERE / "results_kronos_probe" / "events_10000.csv"
HIDDEN_PATH = HERE / "results_kronos_probe" / "hidden_10000.npz"
LABEL_PATH = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT_PATH = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
OUT = HERE / "results_kronos_probe"

# The full 5 x 3 grid is retained in this diagnostic.  No configuration is
# selected for live use here; selection must happen on development folds only.
CONFIGS = tuple(range(15))
STEP_MS = 180_000
TOP_FRACTIONS = (0.10, 0.25, 0.50)
MODEL_NAMES = ("baseline", "kronos", "combined")


def make_model() -> Pipeline:
    # Fixed before looking at the result.  The head is intentionally low
    # capacity to make it harder for a frozen embedding to overfit this test.
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            (
                "head",
                LogisticRegression(
                    C=0.1,
                    class_weight="balanced",
                    solver="lbfgs",
                    max_iter=300,
                    random_state=20260812,
                ),
            ),
        ]
    )


def safe_matrix(frame: pd.DataFrame, columns: list[str]) -> np.ndarray:
    values = frame[columns].replace([np.inf, -np.inf], np.nan).to_numpy(dtype=np.float64)
    return values


def metric_row(
    model_name: str,
    config_index: int,
    split: str,
    fold: int,
    frame: pd.DataFrame,
    scores: np.ndarray,
    returns: np.ndarray,
    start_ms: int,
    end_ms: int,
) -> dict[str, object]:
    timestamps = frame.signal_time.to_numpy(dtype=np.int64)
    mask = (timestamps >= start_ms) & (timestamps < end_ms)
    positions = np.flatnonzero(mask)
    if len(positions) == 0:
        return {
            "model": model_name,
            "config_index": config_index,
            "split": split,
            "fold": fold,
            "rows": 0,
        }

    y_return = returns[positions]
    y_win = (y_return > 0).astype(np.int8)
    score = scores[positions]
    row: dict[str, object] = {
        "model": model_name,
        "config_index": config_index,
        "split": split,
        "fold": fold,
        "rows": int(len(positions)),
        "raw_win_rate_pct": float(100.0 * y_win.mean()),
        "raw_mean_return_pct": float(100.0 * y_return.mean()),
        "raw_net_sum_pct": float(100.0 * y_return.sum()),
    }
    if np.unique(y_win).size > 1:
        row["roc_auc"] = float(roc_auc_score(y_win, score))
        row["average_precision"] = float(average_precision_score(y_win, score))
    else:
        row["roc_auc"] = np.nan
        row["average_precision"] = np.nan

    order = np.argsort(-score, kind="stable")
    for fraction in TOP_FRACTIONS:
        n = max(1, int(np.ceil(len(order) * fraction)))
        top = y_return[order[:n]]
        tag = f"top_{int(fraction * 100)}pct"
        row[f"{tag}_rows"] = int(n)
        row[f"{tag}_win_rate_pct"] = float(100.0 * (top > 0).mean())
        row[f"{tag}_mean_return_pct"] = float(100.0 * top.mean())
        row[f"{tag}_net_sum_pct"] = float(100.0 * top.sum())
    return row


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    events = pd.read_csv(EVENTS_PATH)
    hidden_cache = np.load(HIDDEN_PATH)
    hidden = hidden_cache["hidden"].astype(np.float64)
    original_rows = hidden_cache["original_event_row"].astype(np.int64)
    if len(events) != len(hidden) or len(events) != len(original_rows):
        raise ValueError("event and embedding cache lengths do not match")

    # The probe cache was generated in signal-time order.  Keep this check and
    # reorder defensively so the result cannot silently depend on CSV order.
    order = np.argsort(events.signal_time.to_numpy(dtype=np.int64), kind="stable")
    events = events.iloc[order].reset_index(drop=True)
    hidden = hidden[order]
    original_rows = original_rows[order]

    label_cache = np.load(LABEL_PATH)
    all_labels = label_cache["labels"]
    selected_labels = all_labels[original_rows]

    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    study_start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    dev_span = dev_end - study_start
    folds = [
        (study_start, study_start + dev_span * 4 // 10, study_start + dev_span * 5 // 10),
        (study_start, study_start + dev_span * 5 // 10, study_start + dev_span * 6 // 10),
        (study_start, study_start + dev_span * 6 // 10, study_start + dev_span * 7 // 10),
    ]

    excluded = {"idx", "entry_idx", "signal_time", "symbol", "original_event_row"}
    base_columns = [
        column
        for column in events.columns
        if column not in excluded and pd.api.types.is_numeric_dtype(events[column])
    ]
    baseline = safe_matrix(events, base_columns)
    feature_sets = {
        "baseline": baseline,
        "kronos": hidden,
        "combined": np.column_stack([baseline, hidden]),
    }

    rows: list[dict[str, object]] = []

    def evaluate_window(
        split: str,
        fold: int,
        train_start: int,
        train_end: int,
        eval_start: int,
        eval_end: int,
        config_index: int,
    ) -> None:
        hold = (config_index % 3)  # 0=20, 1=60, 2=240 bars
        hold_bars = (20, 60, 240)[hold]
        purge_end = train_end - (hold_bars + 1) * STEP_MS
        timestamps = events.signal_time.to_numpy(dtype=np.int64)
        train_mask = (timestamps >= train_start) & (timestamps < purge_end)
        eval_mask = (timestamps >= eval_start) & (timestamps < eval_end)
        if train_mask.sum() < 100 or eval_mask.sum() < 50:
            return
        y_train = (selected_labels[:, config_index][train_mask] > 0).astype(np.int8)
        if np.unique(y_train).size < 2:
            return
        y_return = selected_labels[:, config_index]
        for name, matrix in feature_sets.items():
            model = make_model()
            model.fit(matrix[train_mask], y_train)
            scores = model.decision_function(matrix)
            rows.append(
                metric_row(name, config_index, split, fold, events, scores, y_return, eval_start, eval_end)
            )

    for config_index in CONFIGS:
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            for name in ("development",):
                # Name is only for readability; all model names are emitted by
                # metric_row.  The call is outside any future-dependent loop.
                evaluate_window(name, fold_index, train_start, train_end, train_end, val_end, config_index)
        # Frozen OOS: train once on the complete development portion after a
        # config-specific purge, and score the untouched chronological tail.
        evaluate_window("frozen_oos", 0, study_start, dev_end, dev_end, study_end, config_index)

    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "probe_metrics.csv", index=False)

    dev = detail[detail.split == "development"].copy()
    summary = (
        dev.groupby(["model", "config_index"], as_index=False)
        .agg(
            folds=("fold", "count"),
            mean_auc=("roc_auc", "mean"),
            min_auc=("roc_auc", "min"),
            mean_win_rate_pct=("raw_win_rate_pct", "mean"),
            mean_top25_win_rate_pct=("top_25pct_win_rate_pct", "mean"),
            min_top25_win_rate_pct=("top_25pct_win_rate_pct", "min"),
            mean_top25_return_pct=("top_25pct_mean_return_pct", "mean"),
            min_top25_return_pct=("top_25pct_mean_return_pct", "min"),
            mean_top25_net_sum_pct=("top_25pct_net_sum_pct", "mean"),
        )
    )
    summary.to_csv(OUT / "probe_development_summary.csv", index=False)
    oos = detail[detail.split == "frozen_oos"].copy()
    oos.to_csv(OUT / "probe_frozen_oos.csv", index=False)

    report = {
        "status": "DIAGNOSTIC_ONLY",
        "rows": int(len(events)),
        "symbols": int(events.symbol.nunique()),
        "base_feature_count": len(base_columns),
        "hidden_feature_count": int(hidden.shape[1]),
        "development_folds": 3,
        "label_configs": list(CONFIGS),
        "split": "three chronological development folds with config-specific purge; one frozen chronological OOS",
        "target_definition": "labels_and_exits.npz labels > 0, using the existing next-bar/stop-target simulator",
        "selection_note": "No result is approved for live use; this cache is a stride sample and is for representation lift only.",
        "output_files": ["probe_metrics.csv", "probe_development_summary.csv", "probe_frozen_oos.csv"],
    }
    (OUT / "probe_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
