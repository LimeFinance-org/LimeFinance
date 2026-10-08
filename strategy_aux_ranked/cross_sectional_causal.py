#!/usr/bin/env python3
"""Causal development test with same-timestamp cross-sectional features."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import FEATURES as BASE_FEATURES, load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_cross_sectional"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000
CONFIGS_TO_TEST = (9, 11, 12)
VARIANT = "xendcg"
CS_COLS = [
    "trend_alignment", "trend5_alignment", "ema_stack", "trend5_stack",
    "rsi_side", "atr_pct", "volume_ratio", "price_ema34", "slope34", "slope80",
]
CS_FEATURES = [f"cs_rank_{name}" for name in CS_COLS] + ["cs_side_fraction", "cs_event_count"]


def augment(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    grouped = out.groupby("signal_time", sort=False)
    for name in CS_COLS:
        out[f"cs_rank_{name}"] = grouped[name].rank(method="average", pct=True).astype(float)
    out["cs_side_fraction"] = grouped["side"].transform(lambda x: (x > 0).mean()).astype(float)
    out["cs_event_count"] = grouped["side"].transform("size").astype(float).clip(upper=1000.0)
    return out


def main() -> None:
    cms.FEATURES = BASE_FEATURES + CS_FEATURES
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    aux_events = augment(load_events())
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = augment(pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv"))
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    policies = [(mode, raw) for mode in ("global", "hour", "side", "hour_side") for raw in (200, 300, 400)]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        _, hold = configs[config_index]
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
            history_scores = cms.score_models(models, eval_train)
            validation_scores = cms.score_models(models, eval_events)
            for mode, raw in policies:
                thresholds = cms.calibrate_thresholds(eval_train, history_scores, raw, mode)
                metric = cms.select_causal(
                    eval_events, validation_scores, eval_labels[:, config_index], eval_exits[:, config_index],
                    train_end, val_end, thresholds, mode,
                )
                rows.append({
                    "variant": VARIANT, "feature_set": "rich_micro_mtf_plus_same_timestamp_percentiles",
                    "config_index": config_index, "risk_pct": configs[config_index][0] * 100,
                    "hold_3m_bars": hold, "mode": mode, "raw_per_day": raw, "fold": fold_index,
                    **metric,
                })
            print(f"finished cross-sectional config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(
        ["variant", "feature_set", "config_index", "risk_pct", "hold_3m_bars", "mode", "raw_per_day"], as_index=False,
    ).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct"], ascending=[False, False, False], kind="stable",
    ).iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.config_index == selected.config_index) & (summary.mode == selected.mode) &
        (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_config_index": int(selected["config_index"]), "risk_pct": float(selected["risk_pct"]),
        "hold_3m_bars": int(selected["hold_3m_bars"]), "selected_mode": str(selected["mode"]),
        "selected_raw_per_day": int(selected["raw_per_day"]), "feature_count": len(cms.FEATURES),
        "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
