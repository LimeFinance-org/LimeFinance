#!/usr/bin/env python3
"""V78: dynamic 14-day retraining with causal sequence features."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_aug_optimizer_v64 as v64  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v78"
HORIZON = 10
STEP_DAYS = 14
TARGET_INITIAL_PER_DAY = 40.0
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54)
MODEL_SPECS = {
    "dyn_aug_lgbm_pool": ("lgbm", False),
    "dyn_aug_lgbm_group": ("lgbm", True),
    "dyn_aug_hist_pool": ("hist", False),
    "dyn_aug_hist_group": ("hist", True),
    "dyn_aug_logit_pool": ("logit", False),
}


def _named(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    output = frame.copy()
    columns = v58.v57._prediction_columns(name)
    output[columns["p_up"]] = output.pop("p_up").astype(float)
    output[columns["p_correct"]] = output.pop("p_correct").astype(float)
    output[columns["predicted_label"]] = output.pop("predicted_label").astype(int)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _fit_dynamic(
    frame: pd.DataFrame,
    features: list[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    kind: str,
    group_by_symbol: bool,
) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        if group_by_symbol:
            groups = frame.groupby("symbol", sort=True)
        else:
            groups = [("pooled", frame)]
        for _, group in groups:
            label_end = group["event_time"] + pd.Timedelta(minutes=HORIZON)
            train = group[group["event_time"].lt(cursor) & label_end.le(cursor)]
            evaluation = group[
                (group["event_time"].ge(cursor))
                & (group["event_time"] + pd.Timedelta(minutes=HORIZON) <= block_end)
            ].copy()
            if train.empty or evaluation.empty or train["label"].nunique() < 2:
                continue
            model = v64._make_estimator(kind)
            model.fit(train[features], train["label"].astype(int))
            p_up = model.predict_proba(evaluation[features])[:, 1]
            output = evaluation[
                ["event_time", "symbol", "label", "cross_return_diff_48"]
            ].copy()
            output["p_up"] = p_up
            output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
            output["predicted_label"] = (p_up >= 0.5).astype(int)
            parts.append(output)
        print(
            json.dumps(
                {
                    "status": "rolling_fit",
                    "kind": kind,
                    "group_by_symbol": group_by_symbol,
                    "cutoff": str(cursor),
                    "parts": len(parts),
                }
            ),
            flush=True,
        )
        cursor = block_end
    if not parts:
        raise RuntimeError(f"no predictions for {kind}, group={group_by_symbol}")
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _prepare(
    frame: pd.DataFrame,
    name: str,
    gate: str,
    initial: float,
    retry: float,
    context: v58.FastContext | None = None,
) -> dict:
    if context is None:
        context = v58.FastContext(frame)
    # FastContext sorts and resets rows.  Read every array from that sorted
    # frame so candidate indices and model arrays always share coordinates.
    work = context.frame
    columns = v58.v57._prediction_columns(name)
    return {
        "frame": work,
        "context": context,
        "scores": work[columns["p_correct"]].astype(float).to_numpy(),
        "base_preds": work[columns["predicted_label"]].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work[columns["p_up"]].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices(name, gate, initial),
        "retry_candidates": context.candidate_indices(name, gate, retry),
        "days": v70._days(work),
    }


def _stats(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, base_features = v62.v35.build_dataset()
    events, features = v64._causal_sequence_features(events, base_features)
    split = v62.base.make_split(events)
    validation: dict[str, pd.DataFrame] = {}
    oos: dict[str, pd.DataFrame] = {}
    for name, (kind, group_by_symbol) in MODEL_SPECS.items():
        val_path = RESULTS_DIR / f"predictions_validation_{name}.csv"
        oos_path = RESULTS_DIR / f"predictions_oos_{name}.csv"
        if val_path.exists() and oos_path.exists():
            val = pd.read_csv(val_path, parse_dates=["event_time"])
            test = pd.read_csv(oos_path, parse_dates=["event_time"])
            val["event_time"] = pd.to_datetime(val["event_time"], utc=True)
            test["event_time"] = pd.to_datetime(test["event_time"], utc=True)
        else:
            val = _named(
                _fit_dynamic(events, features, split.train_end, split.validation_end, kind, group_by_symbol),
                name,
            )
            test = _named(
                _fit_dynamic(
                    events,
                    features,
                    split.validation_end,
                    events["event_time"].max() + pd.Timedelta(minutes=1),
                    kind,
                    group_by_symbol,
                ),
                name,
            )
            val.to_csv(val_path, index=False, encoding="utf-8-sig")
            test.to_csv(oos_path, index=False, encoding="utf-8-sig")
        validation[name] = val
        oos[name] = test

    # Add a causal 50/50 blend of the two pooled augmented learners.
    for frames, name in ((validation, "dyn_aug_blend_pool"), (oos, "dyn_aug_blend_pool")):
        left = frames["dyn_aug_lgbm_pool"]
        right = frames["dyn_aug_hist_pool"]
        keys = ["event_time", "symbol"]
        output = left[keys + ["label", "cross_return_diff_48"]].merge(
            right[keys + [v58.v57._prediction_columns("dyn_aug_hist_pool")["p_up"]]],
            on=keys,
            how="inner",
            validate="one_to_one",
        )
        left_col = v58.v57._prediction_columns("dyn_aug_lgbm_pool")["p_up"]
        right_col = v58.v57._prediction_columns("dyn_aug_hist_pool")["p_up"]
        # The left p_up is carried from the left frame after the merge.
        output[left_col] = left.set_index(keys).loc[output.set_index(keys).index, left_col].to_numpy()
        p_up = 0.5 * output[left_col].astype(float) + 0.5 * output[right_col].astype(float)
        name_cols = v58.v57._prediction_columns(name)
        output[name_cols["p_up"]] = p_up.to_numpy()
        output[name_cols["p_correct"]] = np.maximum(p_up, 1.0 - p_up).to_numpy()
        output[name_cols["predicted_label"]] = (p_up >= 0.5).astype(int).to_numpy()
        frames[name] = output.sort_values(keys).reset_index(drop=True)
    MODEL_NAMES = tuple(validation)

    val_contexts = {name: v58.FastContext(frame) for name, frame in validation.items()}
    oos_contexts = {name: v58.FastContext(frame) for name, frame in oos.items()}
    rows: list[dict] = []
    for name in MODEL_NAMES:
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    val_prepared = _prepare(validation[name], name, gate, initial, retry, val_contexts[name])
                    oos_prepared = _prepare(oos[name], name, gate, initial, retry, oos_contexts[name])
                    val_stats, _ = v70._simulate(val_prepared, ("current",) * 4)
                    oos_stats, _ = v70._simulate(oos_prepared, ("current",) * 4)
                    rows.append({
                        "model_name": name,
                        "gate": gate,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        **_stats("validation", val_stats),
                        **_stats("oos", oos_stats),
                    })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = (
        f"v78_{chosen['model_name']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_"
        f"r{float(chosen['retry_threshold']):.2f}"
    )
    prepared = _prepare(
        oos[str(chosen["model_name"])],
        str(chosen["model_name"]),
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        oos_contexts[str(chosen["model_name"])],
    )
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v78.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["model_name"].eq(chosen["model_name"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_dynamic_aug_feasibility_v78.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V78.md").write_text(
        "\n".join([
            "# 严格10m动态序列增强 V78",
            "",
            "每14天只用已完成标签重新训练序列增强模型；执行仍为全局单线程、最多5笔（初始1笔+最多4次补仓）。",
            "",
            f"validation 选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_dynamic_aug_feasibility_v78.csv；逐战役OOS审计在 signal_audit_selected_v78.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v78.json").write_text(
        json.dumps(
            {
                "step_days": STEP_DAYS,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_set": "validation only",
                "selected_policy": chosen_name,
                "feature_count": len(features),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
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
