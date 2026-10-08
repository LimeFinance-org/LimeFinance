#!/usr/bin/env python3
"""V67: causal online expert aggregation for the strict 10m state machine.

The previous passes mostly froze one model or a fixed ensemble.  V67 treats
the available causal predictors as experts and updates their weights from
outcomes that have already settled.  At event time ``t`` the newest outcome
allowed into the weight state is the event at ``t - 10m``; no current label is
used.  The resulting adaptive probability is then passed through the same
one-order-per-slot, wait-for-settlement, five-total-attempt simulator.

This is an experiment in signal adaptation, not a change to execution
semantics.  Validation selects the policy and OOS is an audit only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v67"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BASE_MODELS = (
    "lgbm_pooled",
    "lgbm_group",
    "histgb_pooled",
    "histgb_group",
    "blend_lgbm",
    "blend_all",
    "dyn_hist_exp14",
    "dyn_hist_60d14",
    "dyn_lgbm_exp14",
    "dyn_lgbm_60d14",
    "aug_lgbm_pool",
    "aug_lgbm_group",
    "aug_hist_group",
    "aug_blend_lgbm",
    "aug_blend_all",
)

VARIANTS = (
    ("global_acc_w12_e20", "global_acc", 12, 20.0),
    ("global_acc_w36_e20", "global_acc", 36, 20.0),
    ("global_acc_w72_e20", "global_acc", 72, 20.0),
    ("global_acc_w144_e20", "global_acc", 144, 20.0),
    ("symbol_acc_w12_e20", "symbol_acc", 12, 20.0),
    ("symbol_acc_w36_e20", "symbol_acc", 36, 20.0),
    ("symbol_acc_w72_e20", "symbol_acc", 72, 20.0),
    ("symbol_acc_w144_e20", "symbol_acc", 144, 20.0),
    ("global_logloss_w36_e20", "global_logloss", 36, 20.0),
    ("global_logloss_w72_e20", "global_logloss", 72, 20.0),
    ("symbol_logloss_w36_e20", "symbol_logloss", 36, 20.0),
    ("symbol_logloss_w72_e20", "symbol_logloss", 72, 20.0),
)
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60, 0.62)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)
GATES = ("none", "symbol_same_direction")


def _cols(name: str) -> dict[str, str]:
    return v58.v57._prediction_columns(name)


def _load_source(path: Path, keep_models: tuple[str, ...]) -> pd.DataFrame:
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    keep = ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
    for model in keep_models:
        columns = _cols(model)
        keep.extend(
            [
                columns["p_up"],
                columns["p_correct"],
                columns["predicted_label"],
            ]
        )
    keep = [column for column in keep if column in frame.columns]
    return frame[keep].drop_duplicates(["event_time", "symbol"]).copy()


def _load_prediction_set(split_name: str) -> pd.DataFrame:
    suffix = "validation" if split_name == "validation" else "oos"
    root57 = MODULE_DIR / "results_v57"
    root62 = MODULE_DIR / "results_v62"
    root64 = MODULE_DIR / "results_v64"
    output = _load_source(
        root57 / f"predictions_{suffix}_10m_v57.csv",
        ("lgbm_pooled", "lgbm_group", "histgb_pooled", "histgb_group", "blend_lgbm", "blend_all"),
    )
    dynamic_models = (
        "dyn_hist_exp14",
        "dyn_hist_60d14",
        "dyn_lgbm_exp14",
        "dyn_lgbm_60d14",
    )
    for model in dynamic_models:
        source = _load_source(root62 / f"predictions_{suffix}_{model}.csv", (model,))
        output = output.merge(
            source[["event_time", "symbol", *_cols(model).values()]],
            on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
    augmented_models = (
        "aug_lgbm_pool",
        "aug_lgbm_group",
        "aug_hist_group",
    )
    for model in augmented_models:
        source = _load_source(root64 / f"predictions_{suffix}_{model}.csv", (model,))
        output = output.merge(
            source[["event_time", "symbol", *_cols(model).values()]],
            on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
    for model, components in {
        "aug_blend_lgbm": ("aug_lgbm_pool", "aug_lgbm_group"),
        "aug_blend_all": ("aug_lgbm_pool", "aug_lgbm_group", "aug_hist_group"),
    }.items():
        p_columns = [_cols(component)["p_up"] for component in components]
        p_up = output[p_columns].astype(float).mean(axis=1)
        output[_cols(model)["p_up"]] = p_up
        output[_cols(model)["p_correct"]] = np.maximum(p_up, 1.0 - p_up)
        output[_cols(model)["predicted_label"]] = (p_up >= 0.5).astype(int)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _prior_state(
    frame: pd.DataFrame,
    model: str,
    mode: str,
    window: int,
) -> pd.DataFrame:
    """Return a row-aligned prior accuracy or prior loss state."""
    columns = _cols(model)
    p_up = frame[columns["p_up"]].astype(float).clip(1e-5, 1.0 - 1e-5)
    label = frame["label"].astype(float)
    if mode.endswith("acc"):
        value = p_up.ge(0.5).eq(label).astype(float)
    else:
        value = -(label * np.log(p_up) + (1.0 - label) * np.log(1.0 - p_up))
    work = pd.DataFrame({"event_time": frame["event_time"], "symbol": frame["symbol"], "value": value})
    if mode.startswith("global"):
        by_time = work.groupby("event_time", sort=True)["value"].mean()
        if mode.endswith("acc"):
            state = by_time.shift(1).ewm(span=window, adjust=False, min_periods=3).mean().fillna(0.5)
        else:
            state = by_time.shift(1).ewm(span=window, adjust=False, min_periods=3).mean().fillna(float(np.log(2.0)))
        return frame["event_time"].map(state).astype(float)

    work = work.sort_values(["symbol", "event_time"])
    if mode.endswith("acc"):
        state = work.groupby("symbol", sort=False)["value"].transform(
            lambda series: series.shift(1).ewm(span=window, adjust=False, min_periods=3).mean()
        ).fillna(0.5)
    else:
        state = work.groupby("symbol", sort=False)["value"].transform(
            lambda series: series.shift(1).ewm(span=window, adjust=False, min_periods=3).mean()
        ).fillna(float(np.log(2.0)))
    work["state"] = state.to_numpy()
    return frame[["event_time", "symbol"]].merge(
        work[["event_time", "symbol", "state"]],
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )["state"].astype(float)


def _build_adaptive(frame: pd.DataFrame, name: str, mode: str, window: int, eta: float) -> pd.DataFrame:
    output = frame.copy()
    scores: list[pd.Series] = []
    weights: list[pd.Series] = []
    for model in BASE_MODELS:
        columns = _cols(model)
        prior = _prior_state(output, model, mode, window)
        if mode.endswith("acc"):
            centered = prior - 0.5
            weight = np.exp(np.clip(eta * centered, -8.0, 8.0))
        else:
            centered = prior - float(np.log(2.0))
            weight = np.exp(np.clip(-eta * centered, -8.0, 8.0))
        scores.append(output[columns["p_up"]].astype(float))
        weights.append(weight.astype(float))
    p_matrix = np.column_stack([series.to_numpy() for series in scores])
    weight_matrix = np.column_stack([series.to_numpy() for series in weights])
    p_up = (p_matrix * weight_matrix).sum(axis=1) / np.maximum(weight_matrix.sum(axis=1), 1e-12)
    columns = _cols(name)
    output[columns["p_up"]] = p_up
    output[columns["p_correct"]] = np.maximum(p_up, 1.0 - p_up)
    output[columns["predicted_label"]] = (p_up >= 0.5).astype(int)
    return output


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _scan_variant(
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    model_name: str,
) -> list[dict]:
    validation_context = v58.FastContext(validation)
    oos_context = v58.FastContext(oos)
    rows: list[dict] = []
    for gate in GATES:
        for initial in INITIAL_THRESHOLDS:
            for retry in RETRY_THRESHOLDS:
                val, _ = v58.simulate(
                    validation_context,
                    model_name,
                    gate,
                    initial,
                    retry,
                    "model",
                    "none",
                    None,
                    None,
                    _days(validation),
                )
                out, _ = v58.simulate(
                    oos_context,
                    model_name,
                    gate,
                    initial,
                    retry,
                    "model",
                    "none",
                    None,
                    None,
                    _days(oos),
                )
                rows.append(
                    {
                        "model": model_name,
                        "gate": gate,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        **{f"validation_{key}": value for key, value in val.items()},
                        **{f"oos_{key}": value for key, value in out.items()},
                    }
                )
    return rows


def _choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        target = frontier.copy()
    zero = target[target["validation_failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_raw = _load_prediction_set("validation")
    oos_raw = _load_prediction_set("oos")
    print(
        json.dumps(
            {
                "status": "loaded",
                "validation_rows": len(validation_raw),
                "oos_rows": len(oos_raw),
                "validation_start": str(validation_raw.event_time.min()),
                "oos_start": str(oos_raw.event_time.min()),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    all_rows: list[dict] = []
    adaptive_frames: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    for name, mode, window, eta in VARIANTS:
        print(json.dumps({"status": "build_variant", "variant": name}), flush=True)
        validation = _build_adaptive(validation_raw, name, mode, window, eta)
        oos = _build_adaptive(oos_raw, name, mode, window, eta)
        adaptive_frames[name] = (validation, oos)
        # Single-signal diagnostic before the more expensive campaign scan.
        for dataset_name, frame in (("validation", validation), ("oos", oos)):
            candidate = frame[frame[_cols(name)["p_correct"]].ge(0.54)].copy()
            candidate = candidate.sort_values(
                ["event_time", _cols(name)["p_correct"]], ascending=[True, False]
            ).groupby("event_time", sort=False).head(1)
            correct = candidate[_cols(name)["predicted_label"]].eq(candidate["label"])
            print(
                json.dumps(
                    {
                        "status": "single_diagnostic",
                        "variant": name,
                        "dataset": dataset_name,
                        "signals_per_day": len(candidate) / _days(frame),
                        "accuracy": float(correct.mean()) if len(candidate) else None,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        all_rows.extend(_scan_variant(validation, oos, name))

    frontier = pd.DataFrame(all_rows)
    chosen = pd.DataFrame(
        [_choose(group) for _, group in frontier.groupby("model", sort=False)]
    ).reset_index(drop=True)
    frontier["selected_on_validation"] = frontier.apply(
        lambda row: int(
            any(
                row["model"] == item["model"]
                and row["gate"] == item["gate"]
                and row["initial_threshold"] == item["initial_threshold"]
                and row["retry_threshold"] == item["retry_threshold"]
                for item in chosen.to_dict(orient="records")
            )
        ),
        axis=1,
    )
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_expert_feasibility_v67.csv", index=False, encoding="utf-8-sig")
    chosen.to_csv(RESULTS_DIR / "sequential_10m_expert_selected_v67.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V67 因果在线专家聚合",
        "",
        "专家权重只使用已经结算的历史10m结果；执行仍为每10m全局最多一单、等待前单结果、初始1笔+最多4次补仓。",
        "",
        chosen.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V67.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selection_set": "validation only",
        "variants": [name for name, _, _, _ in VARIANTS],
        "base_models": list(BASE_MODELS),
        "selected": chosen.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v67.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", "selected": chosen.to_dict(orient="records"), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
