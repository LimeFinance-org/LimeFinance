#!/usr/bin/env python3
"""V77: causal model-probability blending under the strict 10m state machine.

All component predictions are already causal walk-forward artifacts.  Only the
blend weight, threshold and gate are selected on validation; OOS is an audit.
The execution remains one global order at a time with at most five attempts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_consensus_v71 as v71  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v77"
TARGET_INITIAL_PER_DAY = 40.0
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.52, 0.54, 0.55, 0.56)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54)
WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)

PAIRS = (
    ("dyn_hist_exp14", "dyn_lgbm_exp14"),
    ("dyn_hist_exp14", "dyn_hist_60d14"),
    ("dyn_lgbm_exp14", "dyn_lgbm_60d14"),
    ("dyn_hist_exp14", "blend_all_static"),
    ("dyn_hist_exp14", "lgbm_pooled"),
    ("dyn_lgbm_exp14", "blend_all_static"),
    ("blend_all_static", "lgbm_pooled"),
)


def _component_column(name: str) -> str:
    if name == "blend_all_static":
        return "p_up__blend_all_static"
    return f"p_up__{name}"


def _small(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    return frame[
        ["event_time", "symbol", "label", "cross_return_diff_48", _component_column(name)]
    ].copy()


def _load() -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    dynamic_names = {
        "dyn_hist_exp14",
        "dyn_hist_60d14",
        "dyn_lgbm_exp14",
        "dyn_lgbm_60d14",
    }
    names = set(dynamic_names)
    for left, right in PAIRS:
        names.add(left)
        names.add(right)

    val: dict[str, pd.DataFrame] = {}
    oos: dict[str, pd.DataFrame] = {}
    for name in sorted(names & dynamic_names):
        val_path = v62.RESULTS_DIR / f"predictions_validation_{name}.csv"
        oos_path = v62.RESULTS_DIR / f"predictions_oos_{name}.csv"
        val[name] = _small(pd.read_csv(val_path, parse_dates=["event_time"]), name)
        oos[name] = _small(pd.read_csv(oos_path, parse_dates=["event_time"]), name)

    static_val, static_oos = v58._load_predictions()
    rename = {
        "p_up__blend_all": "p_up__blend_all_static",
    }
    static_val = static_val.rename(columns=rename)
    static_oos = static_oos.rename(columns=rename)
    for name in sorted(names - dynamic_names):
        val[name] = _small(static_val, name)
        oos[name] = _small(static_oos, name)
    return val, oos


def _blend(frames: dict[str, pd.DataFrame], left: str, right: str, weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    metadata = ["label", "cross_return_diff_48"]
    output = frames[left][keys + metadata + [_component_column(left)]].merge(
        frames[right][keys + [_component_column(right)]],
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    p_up = float(weight) * output[_component_column(left)].astype(float) + (1.0 - float(weight)) * output[
        _component_column(right)
    ].astype(float)
    output["p_up__blend_candidate"] = p_up.to_numpy()
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up).to_numpy()
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int).to_numpy()
    return output.sort_values(keys).reset_index(drop=True)


def _stats(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_frames, oos_frames = _load()
    rows: list[dict] = []

    for left, right in PAIRS:
        for weight in WEIGHTS:
            val_frame = _blend(validation_frames, left, right, weight)
            oos_frame = _blend(oos_frames, left, right, weight)
            # Keep these frame objects alive for the whole threshold scan.
            # V71's cache is keyed by id(frame); resetting it per blend avoids
            # an id-reuse collision after an old frame is garbage-collected.
            contexts: dict[tuple[int, str], v58.FastContext] = {}
            for gate in GATES:
                for initial in INITIAL_THRESHOLDS:
                    for retry in RETRY_THRESHOLDS:
                        val_prepared = v71._prepare_cached(
                            val_frame, "blend_candidate", gate, initial, retry, contexts
                        )
                        oos_prepared = v71._prepare_cached(
                            oos_frame, "blend_candidate", gate, initial, retry, contexts
                        )
                        val_stats, _ = v70._simulate(val_prepared, ("current",) * 4)
                        oos_stats, _ = v70._simulate(oos_prepared, ("current",) * 4)
                        rows.append({
                            "left_model": left,
                            "right_model": right,
                            "left_weight": weight,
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
        f"v77_{chosen['left_model']}_w{float(chosen['left_weight']):.2f}_"
        f"{chosen['right_model']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_"
        f"r{float(chosen['retry_threshold']):.2f}"
    )

    selected_val = _blend(
        validation_frames,
        str(chosen["left_model"]),
        str(chosen["right_model"]),
        float(chosen["left_weight"]),
    )
    selected_oos = _blend(
        oos_frames,
        str(chosen["left_model"]),
        str(chosen["right_model"]),
        float(chosen["left_weight"]),
    )
    selected_contexts: dict[tuple[int, str], v58.FastContext] = {}
    oos_prepared = v71._prepare_cached(
        selected_oos,
        "blend_candidate",
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        selected_contexts,
    )
    _, audit = v70._simulate(oos_prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v77.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_validation"] = (
        frontier["left_model"].eq(chosen["left_model"])
        & frontier["right_model"].eq(chosen["right_model"])
        & frontier["left_weight"].eq(chosen["left_weight"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_model_blend_feasibility_v77.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V77.md").write_text(
        "\n".join([
            "# 严格10m因果模型概率融合 V77",
            "",
            "融合已有因果滚动模型与静态模型的方向概率；验证集选择权重、门槛和门控，OOS仅审计。执行仍为单线程、最多5笔。",
            "",
            f"validation 选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_model_blend_feasibility_v77.csv；逐战役OOS审计在 signal_audit_selected_v77.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v77.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_set": "validation only",
                "selected_policy": chosen_name,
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
