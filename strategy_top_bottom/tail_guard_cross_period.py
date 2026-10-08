#!/usr/bin/env python3
"""Cross-period tail-guard experiment.

This experiment keeps the channel and execution protocol fixed, but changes
the score target from plain expected return to a tail-penalised utility.  It
is intentionally evaluated on an earlier-month development sample and a
later frozen forward sample.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HIST_OUT = HERE / "results_cross_period"
TEST_OUT = HERE / "results_ranked"
OUT = HERE / "results_tail_guard"
OUT.mkdir(parents=True, exist_ok=True)

Q = (0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80)
TARGETS = ("net", "tail_guard")
EXIT_INDEX = 0  # 10% catastrophe backstop + midpoint target + 24h cap
TAIL_START = 0.02
TAIL_LAMBDA = 0.75


def fit_model(events: pd.DataFrame, labels: np.ndarray, indices: np.ndarray, target_mode: str) -> tuple[object, np.ndarray]:
    valid = np.isfinite(labels[indices, EXIT_INDEX])
    idx = indices[valid]
    x = events.loc[idx, list(r.FEATURES)].to_numpy(float)
    y = labels[idx, EXIT_INDEX].astype(float)
    finite = np.isfinite(x).all(axis=1) & np.isfinite(y)
    x = x[finite]
    y = y[finite]
    idx = idx[finite]
    if target_mode == "tail_guard":
        y = y - TAIL_LAMBDA * np.maximum(-y - TAIL_START, 0.0)
    elif target_mode != "net":
        raise ValueError(target_mode)
    y = np.clip(y, -0.20, 0.08)
    model = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(x, y)
    score = np.full(len(events), np.nan, dtype=float)
    score[idx] = model.predict(x)
    return model, score


def predict(model: object, events: pd.DataFrame, indices: np.ndarray) -> np.ndarray:
    score = np.full(len(events), np.nan, dtype=float)
    if len(indices):
        x = events.loc[indices, list(r.FEATURES)].to_numpy(float)
        finite = np.isfinite(x).all(axis=1)
        values = np.full(len(indices), np.nan, dtype=float)
        if finite.any():
            values[finite] = model.predict(x[finite])
        score[indices] = values
    return score


def fit_fold(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, fold: dict[str, int]) -> pd.DataFrame:
    times = events.signal_time.to_numpy(np.int64)
    train_mask = (times >= fold["train_start"]) & (times < fold["val_start"] - r.PURGE_BARS * r.STEP_MS)
    val_mask = (times >= fold["val_start"]) & (times < fold["val_end"])
    rows: list[dict[str, object]] = []
    for target_mode in TARGETS:
        for spec in r.STRUCTURES:
            structure = spec["id"]
            train_idx = np.flatnonzero(train_mask & (events.structure_id.to_numpy() == structure))
            model, train_score = fit_model(events, labels, train_idx, target_mode)
            val_idx = np.flatnonzero(val_mask & (events.structure_id.to_numpy() == structure))
            val_score = predict(model, events, val_idx)
            for state in r.STATE_MODES:
                state_train = train_mask & (events.structure_id.to_numpy() == structure) & r.state_mask(events, state) & np.isfinite(train_score)
                if state_train.sum() < 100:
                    continue
                for quantile in Q:
                    threshold = float(np.quantile(train_score[state_train], quantile))
                    mask = (
                        (events.structure_id.to_numpy() == structure)
                        & r.state_mask(events, state)
                        & np.isfinite(val_score)
                        & (val_score >= threshold)
                    )
                    metric = r.metric_for_full_days(events, labels, exits, mask, EXIT_INDEX, fold["val_start"], fold["val_end"])
                    rows.append({
                        "target_mode": target_mode, "structure_id": structure, "state_mode": state,
                        "score_quantile": quantile, "score_threshold": threshold, "fold": fold["fold"], **metric,
                    })
    return pd.DataFrame(rows)


def summarize(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["target_mode", "structure_id", "state_mode", "score_quantile"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"), worst_trade_pct=("worst_trade_pct", "min"), p05_trade_pct=("p05_trade_pct", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_sum_pct > 0.0
    summary["risk_score"] = summary.min_net_sum_pct - 0.20 * summary.max_drawdown_pct
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(["min_net_sum_pct", "risk_score", "min_win_rate_pct"], ascending=[False, False, False], kind="stable").iloc[0]
    return summary, selected


def final_fit(events: pd.DataFrame, labels: np.ndarray, selected: pd.Series, end: int) -> tuple[object, float]:
    times = events.signal_time.to_numpy(np.int64)
    structure = str(selected.structure_id)
    target_mode = str(selected.target_mode)
    train_mask = (times >= int(times.min())) & (times < end - r.PURGE_BARS * r.STEP_MS) & (events.structure_id.to_numpy() == structure)
    train_idx = np.flatnonzero(train_mask)
    model, train_score = fit_model(events, labels, train_idx, target_mode)
    state_train = train_mask & r.state_mask(events, str(selected.state_mode)) & np.isfinite(train_score)
    threshold = float(np.quantile(train_score[state_train], float(selected.score_quantile)))
    return model, threshold


def test_metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, selected: pd.Series, model: object, threshold: float, start: int, end: int) -> dict[str, object]:
    structure = str(selected.structure_id)
    state = str(selected.state_mode)
    idx = np.flatnonzero((events.signal_time.to_numpy(np.int64) >= start) & (events.signal_time.to_numpy(np.int64) < end) & (events.structure_id.to_numpy() == structure))
    score = predict(model, events, idx)
    mask = (events.structure_id.to_numpy() == structure) & r.state_mask(events, state) & np.isfinite(score) & (score >= threshold)
    return r.metric_for_full_days(events, labels, exits, mask, EXIT_INDEX, start, end)


def main() -> None:
    history_events = pd.read_csv(HIST_OUT / "history_events.csv")
    history_cache = np.load(HIST_OUT / "history_labels_and_exits.npz")
    history_labels, history_exits = history_cache["labels"], history_cache["exits"]
    times = history_events.signal_time.to_numpy(np.int64)
    start, end = int(times.min()), int(times.max()) + r.STEP_MS
    span = end - start
    folds = [
        {"fold": 1, "train_start": start, "val_start": start + span * 2 // 10 + r.PURGE_BARS * r.STEP_MS, "val_end": start + span * 4 // 10},
        {"fold": 2, "train_start": start, "val_start": start + span * 4 // 10 + r.PURGE_BARS * r.STEP_MS, "val_end": start + span * 6 // 10},
        {"fold": 3, "train_start": start, "val_start": start + span * 6 // 10 + r.PURGE_BARS * r.STEP_MS, "val_end": start + span * 8 // 10},
    ]
    detail = pd.concat([fit_fold(history_events, history_labels, history_exits, fold) for fold in folds], ignore_index=True)
    detail.to_csv(OUT / "tail_guard_history_folds.csv", index=False)
    summary, selected = summarize(detail)
    summary["selected_for_forward"] = (
        (summary.target_mode == selected.target_mode) & (summary.structure_id == selected.structure_id)
        & (summary.state_mode == selected.state_mode) & (summary.score_quantile == selected.score_quantile)
    )
    summary.to_csv(OUT / "tail_guard_history_summary.csv", index=False)
    print("history selected", selected.to_dict(), flush=True)

    test_events = pd.read_csv(TEST_OUT / "ranked_candidate_events.csv")
    test_cache = np.load(TEST_OUT / "ranked_labels_and_exits.npz")
    test_labels, test_exits = test_cache["labels"], test_cache["exits"]
    audit = json.loads(r.AUDIT.read_text(encoding="utf-8"))
    test_start = int(audit["study_start_ms"])
    test_data_end = int(test_events.signal_time.max()) + r.STEP_MS
    config = r.EXIT_CONFIGS[EXIT_INDEX]
    test_end = test_data_end - int(config["hold"]) * r.STEP_MS
    model, threshold = final_fit(history_events, history_labels, selected, end)
    forward = test_metric(test_events, test_labels, test_exits, selected, model, threshold, test_start, test_end)
    result = {
        "status": "PASS", "study": "top_bottom_tail_guard_cross_period", "history_symbols": int(history_events.symbol.nunique()),
        "history_start": pd.to_datetime(start, unit="ms", utc=True).isoformat(), "history_end": pd.to_datetime(end, unit="ms", utc=True).isoformat(),
        "forward_start": pd.to_datetime(test_start, unit="ms", utc=True).isoformat(), "forward_complete_end": pd.to_datetime(test_end, unit="ms", utc=True).isoformat(),
        "tail_start_pct": TAIL_START * 100.0, "tail_lambda": TAIL_LAMBDA,
        "selected": {**selected.to_dict(), "exit_name": config["name"], "score_threshold": threshold},
        "history_development": selected.to_dict(), "forward_frozen": forward,
        "target_met": bool(forward["signals_min_day"] >= 50 and forward["win_rate_pct"] >= 70.0 and forward["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
    }
    (OUT / "tail_guard_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
