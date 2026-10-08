#!/usr/bin/env python3
"""Strict causal hard-filter test on the frozen feature architecture."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_hard_filters"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000
VARIANT = "xendcg"
CONFIGS_TO_TEST = (11, 12)


def filters(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    return {
        "all": np.ones(len(frame), dtype=bool),
        "trend15_ge1": frame.trend_alignment.to_numpy(float) >= 1.0,
        "trend15_ge15": frame.trend_alignment.to_numpy(float) >= 1.5,
        "trend5_ge1": frame.trend5_alignment.to_numpy(float) >= 1.0,
        "trend_both_ge1": (frame.trend_alignment.to_numpy(float) >= 1.0) & (frame.trend5_alignment.to_numpy(float) >= 1.0),
        "ema_stack_ge333": frame.ema_stack.to_numpy(float) >= (1.0 / 3.0),
        "ema_and_trend5": (frame.ema_stack.to_numpy(float) >= (1.0 / 3.0)) & (frame.trend5_alignment.to_numpy(float) >= 1.0),
        "agreement_ge1": frame.trend_agreement.to_numpy(float) >= 1.0,
        "pull_or_cross": (frame.pullback.to_numpy(float) + frame.cross.to_numpy(float) + frame.false_break.to_numpy(float)) > 0.0,
        "not_extreme": frame.range_extreme.to_numpy(float) < 0.5,
    }


def main() -> None:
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
                aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0,
                eval_labels[eval_train.index, config_index] > 0,
            ]).astype(np.int8)
            models = cms.train_models(train, train_y, VARIANT)
            for filter_name, mask_train in filters(eval_train).items():
                history = eval_train.loc[mask_train].copy().reset_index(drop=True)
                history["_score_pos"] = np.arange(len(history), dtype=np.int64)
                history_scores = cms.score_models(models, history)
                mask_current = filters(eval_events)[filter_name]
                current_positions = eval_events.index[mask_current].to_numpy("int64")
                current = eval_events.loc[mask_current].copy().reset_index(drop=True)
                current_scores = cms.score_models(models, current)
                current_labels = eval_labels[current_positions, config_index]
                current_exits = eval_exits[current_positions, config_index]
                for mode in ("global", "side"):
                    for raw in (300, 400, 500):
                        thresholds = cms.calibrate_thresholds(history, history_scores, raw, mode)
                        metric = cms.select_causal(current, current_scores, current_labels, current_exits, train_end, val_end, thresholds, mode)
                        rows.append({
                            "variant": VARIANT, "config_index": config_index, "risk_pct": risk * 100,
                            "hold_3m_bars": hold, "filter": filter_name, "mode": mode, "raw_per_day": raw,
                            "fold": fold_index, **metric,
                        })
            print(f"finished hard-filter config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["variant", "config_index", "risk_pct", "hold_3m_bars", "filter", "mode", "raw_per_day"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.config_index == selected.config_index) & (summary.filter == selected.filter) &
        (summary.mode == selected.mode) & (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_config_index": int(selected["config_index"]), "risk_pct": float(selected["risk_pct"]),
        "hold_3m_bars": int(selected["hold_3m_bars"]), "selected_filter": str(selected["filter"]),
        "selected_mode": str(selected["mode"]), "selected_raw_per_day": int(selected["raw_per_day"]),
        "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
