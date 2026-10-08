#!/usr/bin/env python3
"""Strict causal evaluation of a separately trained opposite-direction model."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import FEATURES


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_flip_model"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
FLIP_LABELS = HERE / "results_flip" / "flipped_labels.npz"
STEP = 180_000
VARIANT = "xendcg"
CONFIGS_TO_TEST = (2, 5, 8, 11, 14)

FLIP_FEATURES = {
    "trend_alignment", "ema_stack", "price_ema34", "price_ema60", "price_ema80",
    "ema34_60", "ema60_80", "ema80_200", "slope34", "slope80", "slope200", "rsi_side",
    "body_side", "close_location_side", "trend5_alignment", "trend5_stack", "trend5_slope34",
    "trend5_slope80", "wick_imbalance",
}
FLIP_FEATURES.update(name for name in FEATURES if name.endswith("_side"))


def transform(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["side"] = -out.side.astype(int)
    for name in FLIP_FEATURES:
        if name in out.columns:
            out[name] = -out[name].to_numpy(float)
    return out


def main() -> None:
    cms.FEATURES = FEATURES
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exCLUSIVE_ms"] if "development_end_EXCLUSIVE_ms" in audit else audit["development_end_exclusive_ms"])
    events = transform(pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv"))
    cache = np.load(FLIP_LABELS)
    labels, exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    policies = [(mode, raw) for mode in ("global", "hour", "side", "hour_side") for raw in (200, 300, 400, 500)]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        risk, hold = configs[config_index]
        purge = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
            train["_score_pos"] = np.arange(len(train), dtype=np.int64)
            train_y = (labels[train.index, config_index] > 0).astype(np.int8)
            models = cms.train_models(train, train_y, VARIANT)
            history_scores = cms.score_models(models, train)
            validation_scores = cms.score_models(models, events)
            for mode, raw in policies:
                thresholds = cms.calibrate_thresholds(train, history_scores, raw, mode)
                metric = cms.select_causal(events, validation_scores, labels[:, config_index], exits[:, config_index], train_end, val_end, thresholds, mode)
                rows.append({
                    "variant": VARIANT, "strategy": "opposite_direction_retrained", "config_index": config_index,
                    "risk_pct": risk * 100, "hold_3m_bars": hold, "mode": mode, "raw_per_day": raw,
                    "fold": fold_index, **metric,
                })
            print(f"finished flip-model config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["variant", "strategy", "config_index", "risk_pct", "hold_3m_bars", "mode", "raw_per_day"], as_index=False).agg(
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
        "selected_raw_per_day": int(selected["raw_per_day"]), "strategy": "opposite_direction_retrained",
        "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
