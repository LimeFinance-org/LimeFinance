#!/usr/bin/env python3
"""V71: static multi-model consensus gates plus a small causal route set.

V70 showed that retry-direction policy alone does not remove five-loss
campaigns.  V71 checks the candidate layer that was not included in the V62
dynamic scan: agreement between pooled/group and LGBM/HistGB directions.  It
uses the saved V57 walk-forward predictions, so no new look-ahead is added.

Stage A scans candidate thresholds and gates with the normal current-model
direction.  Stage B applies a pre-declared small state-policy set to the best
validation candidate configurations and reports independent OOS results.
"""

from __future__ import annotations

import itertools
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v71"
TARGET_PER_DAY = 40.0
MODELS = (
    "lgbm_pooled",
    "lgbm_group",
    "histgb_pooled",
    "histgb_group",
    "blend_lgbm",
    "blend_all_static",
)
GATES = ("none", "symbol_same_direction", "model_agree", "both")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)

# These are deliberately hand-declared before looking at V71 outcomes.
ROUTE_POLICIES = [
    ("current", "current", "current", "current"),
    ("previous", "previous", "previous", "previous"),
    ("flip_current", "flip_current", "flip_current", "flip_current"),
    ("initial", "initial", "initial", "initial"),
    ("current", "current", "initial", "current"),
    ("current", "current", "initial", "initial"),
    ("current", "initial", "current", "current"),
    ("previous", "previous", "current", "current"),
    ("previous", "previous", "current", "initial"),
    ("current", "current", "previous", "previous"),
    ("flip_current", "flip_current", "current", "current"),
    ("flip_current", "current", "current", "current"),
    ("current", "flip_current", "current", "current"),
    ("current", "current", "flip_current", "current"),
    ("current", "current", "current", "initial"),
    ("previous", "current", "previous", "flip_initial"),
]


def _load() -> tuple[pd.DataFrame, pd.DataFrame]:
    validation, oos = v58._load_predictions()
    for frame in (validation, oos):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    rename = {
        "p_up__blend_all": "p_up__blend_all_static",
        "p_correct__blend_all": "p_correct__blend_all_static",
        "predicted_label__blend_all": "predicted_label__blend_all_static",
    }
    return validation.rename(columns=rename), oos.rename(columns=rename)


def _policy_name(policy: tuple[str, str, str, str]) -> str:
    return "a2_" + "_".join(policy)


def _stats_row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _prepare_cached(
    frame: pd.DataFrame,
    model_name: str,
    gate: str,
    initial: float,
    retry: float,
    contexts: dict[tuple[int, str], v58.FastContext],
) -> dict:
    """Reuse one FastContext per frame/model across all threshold scans."""
    key = (id(frame), model_name)
    context = contexts.get(key)
    if context is None:
        context = v58.FastContext(frame)
        contexts[key] = context
    columns = v58.v57._prediction_columns(model_name)
    return {
        "frame": frame,
        "context": context,
        "scores": frame[columns["p_correct"]].astype(float).to_numpy(),
        "base_preds": frame[columns["predicted_label"]].astype(int).to_numpy(),
        "labels": frame["label"].astype(int).to_numpy(),
        "p_up": frame[columns["p_up"]].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices(model_name, gate, initial),
        "retry_candidates": context.candidate_indices(model_name, gate, retry),
        "days": v70._days(frame),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, oos = _load()
    validation_days = v70._days(validation)
    oos_days = v70._days(oos)
    contexts: dict[tuple[int, str], v58.FastContext] = {}

    # Stage A: scan the candidate layer with the ordinary current direction.
    baseline_rows: list[dict] = []
    current_policy = ROUTE_POLICIES[0]
    for model_name, gate, initial, retry in itertools.product(
        MODELS, GATES, INITIAL_THRESHOLDS, RETRY_THRESHOLDS
    ):
        val_prepared = _prepare_cached(validation, model_name, gate, initial, retry, contexts)
        oos_prepared = _prepare_cached(oos, model_name, gate, initial, retry, contexts)
        val_stats, _ = v70._simulate(val_prepared, current_policy)
        oos_stats, _ = v70._simulate(oos_prepared, current_policy)
        baseline_rows.append({
            "model": model_name,
            "gate": gate,
            "initial_threshold": initial,
            "retry_threshold": retry,
            "policy": _policy_name(current_policy),
            **_stats_row("validation", val_stats),
            **_stats_row("oos", oos_stats),
        })
    baseline = pd.DataFrame(baseline_rows)
    eligible = baseline[baseline["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else baseline
    top_configs = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).head(24)

    # Stage B: apply the declared route policies only to the strongest
    # candidate configurations.  This is an exploratory extension; selection
    # is still made on validation, while OOS remains untouched for audit.
    rows: list[dict] = []
    for _, config in top_configs.iterrows():
        model_name = str(config["model"])
        gate = str(config["gate"])
        initial = float(config["initial_threshold"])
        retry = float(config["retry_threshold"])
        val_prepared = _prepare_cached(validation, model_name, gate, initial, retry, contexts)
        oos_prepared = _prepare_cached(oos, model_name, gate, initial, retry, contexts)
        for policy in ROUTE_POLICIES:
            val_stats, _ = v70._simulate(val_prepared, policy)
            oos_stats, _ = v70._simulate(oos_prepared, policy)
            rows.append({
                "model": model_name,
                "gate": gate,
                "initial_threshold": initial,
                "retry_threshold": retry,
                "policy": _policy_name(policy),
                "action_attempt_2": policy[0],
                "action_attempt_3": policy[1],
                "action_attempt_4": policy[2],
                "action_attempt_5": policy[3],
                **_stats_row("validation", val_stats),
                **_stats_row("oos", oos_stats),
            })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = f"v71_{chosen['model']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_{chosen['policy']}"

    prepared_oos = _prepare_cached(
        oos,
        str(chosen["model"]),
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        contexts,
    )
    policy = tuple(str(chosen[f"action_attempt_{index}"]) for index in range(2, 6))
    _, audit = v70._simulate(prepared_oos, policy, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v71.csv", index=False, encoding="utf-8-sig")

    baseline.to_csv(RESULTS_DIR / "consensus_baseline_v71.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["policy"].eq(chosen["policy"]).astype(int) & frontier["model"].eq(chosen["model"]).astype(int) & frontier["gate"].eq(chosen["gate"]).astype(int) & frontier["initial_threshold"].eq(chosen["initial_threshold"]).astype(int) & frontier["retry_threshold"].eq(chosen["retry_threshold"]).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_consensus_feasibility_v71.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m多模型一致性门控 V71",
        "",
        "V71 使用V57保存的因果walk-forward预测，测试 none、同一模型两资产同方向、pooled/group模型一致、两种一致性同时满足；每个战役仍为初始1笔+最多4笔补仓。",
        "",
        f"validation 选择策略：`{chosen_name}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整候选基线在 consensus_baseline_v71.csv；状态策略前沿在 sequential_10m_consensus_feasibility_v71.csv；逐战役OOS审计在 signal_audit_selected_v71.csv。",
    ]
    (RESULTS_DIR / "REPORT_V71.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation only; OOS audit",
        "chosen_policy": chosen_name,
        "route_policies": [_policy_name(policy) for policy in ROUTE_POLICIES],
    }
    (RESULTS_DIR / "run_metadata_v71.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failed_campaigns"]),
        "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
