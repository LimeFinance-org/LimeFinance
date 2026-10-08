#!/usr/bin/env python3
"""Strict causal ranker using continuous post-cost return targets."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import FEATURES, load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_continuous"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000
VARIANT = "lgbm_regressor"
CONFIGS_TO_TEST = (2, 5, 8, 11, 14)


def train_models(train: pd.DataFrame, y: np.ndarray) -> list[tuple[object | None, float]]:
    models: list[tuple[object | None, float]] = []
    for side in (-1, 1):
        mask = train.side.to_numpy() == side
        part = train.loc[mask]
        target = y[mask]
        if len(part) < 100 or len(np.unique(target)) < 2:
            models.append((None, float(target.mean()) if len(target) else 0.0))
            continue
        model = lgb.LGBMRegressor(
            objective="regression", metric="l2", n_estimators=400, learning_rate=0.03,
            num_leaves=31, max_depth=6, min_child_samples=500,
            reg_alpha=0.5, reg_lambda=5.0, random_state=20260812,
            n_jobs=-1, verbosity=-1,
        )
        model.fit(part[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0), target.astype(float))
        models.append((model, float(target.mean())))
    return models


def score_models(models: list[tuple[object | None, float]], frame: pd.DataFrame) -> np.ndarray:
    out = np.zeros(len(frame), dtype=float)
    for side, (model, fallback) in zip((-1, 1), models):
        mask = frame.side.to_numpy() == side
        if not mask.any():
            continue
        x = frame.loc[mask, FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        out[np.flatnonzero(mask)] = fallback if model is None else model.predict(x)
    return out


def main() -> None:
    cms.FEATURES = FEATURES
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    aux_events = load_events()
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        risk, hold = configs[config_index]
        purge = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
            eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)].copy()
            eval_train["_score_pos"] = np.arange(len(eval_train), dtype=np.int64)
            train = pd.concat([aux_train, eval_train], ignore_index=True)
            train_y = np.concatenate([
                aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index],
                eval_labels[eval_train.index, config_index],
            ]).astype(float)
            models = train_models(train, train_y)
            history_scores = score_models(models, eval_train)
            validation_scores = score_models(models, eval_events)
            for mode in ("global", "hour", "side", "hour_side"):
                for raw in (300, 400, 500):
                    thresholds = cms.calibrate_thresholds(eval_train, history_scores, raw, mode)
                    metric = cms.select_causal(
                        eval_events, validation_scores, eval_labels[:, config_index], eval_exits[:, config_index],
                        train_end, val_end, thresholds, mode,
                    )
                    rows.append({
                        "variant": VARIANT, "config_index": config_index, "risk_pct": risk * 100,
                        "hold_3m_bars": hold, "mode": mode, "raw_per_day": raw, "fold": fold_index,
                        **metric,
                    })
            print(f"finished continuous config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["variant", "config_index", "risk_pct", "hold_3m_bars", "mode", "raw_per_day"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.config_index == selected.config_index) & (summary.mode == selected.mode) & (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_config_index": int(selected["config_index"]), "risk_pct": float(selected["risk_pct"]),
        "hold_3m_bars": int(selected["hold_3m_bars"]), "selected_mode": str(selected["mode"]),
        "selected_raw_per_day": int(selected["raw_per_day"]), "variant": VARIANT,
        "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
