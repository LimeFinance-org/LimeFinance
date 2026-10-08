#!/usr/bin/env python3
"""V61: a causal meta-model for the strict 10-minute state machine.

The V57--V60 baselines forecast direction directly.  This pass adds a second
model whose target is *whether the selected base direction will be correct*.
It is trained only from historical walk-forward base predictions and causal
bar features.  The execution semantics remain unchanged:

* only BTCUSDT/ETHUSDT 10m events are eligible;
* at most one order is placed in each 10m slot across both symbols;
* the next order is considered only after the previous result is known;
* a campaign has one initial order and at most four topups (five total);
* an unfinished campaign at the OOS boundary is excluded from completed-cycle
  accuracy, and is reported separately.

Policy selection uses validation only.  OOS metrics are an audit, never a
selection input.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_optimizer_v57 as v57  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v61"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

BASE_MODEL_SPECS = {
    "lgbm_pooled": ("lgbm", False),
    "lgbm_group": ("lgbm", True),
    "histgb_pooled": ("histgb", False),
    "histgb_group": ("histgb", True),
}
BASE_MODEL_NAMES = tuple(BASE_MODEL_SPECS)

META_ESTIMATORS = {
    "hist_meta": Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "classifier",
                HistGradientBoostingClassifier(
                    max_iter=180,
                    learning_rate=0.035,
                    max_leaf_nodes=15,
                    min_samples_leaf=90,
                    l2_regularization=5.0,
                    random_state=31,
                ),
            ),
        ]
    ),
    "hist_meta_small": Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "classifier",
                HistGradientBoostingClassifier(
                    max_iter=220,
                    learning_rate=0.03,
                    max_leaf_nodes=7,
                    min_samples_leaf=70,
                    l2_regularization=5.0,
                    random_state=37,
                ),
            ),
        ]
    ),
    "lgbm_meta": Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "classifier",
                LGBMClassifier(
                    objective="binary",
                    n_estimators=160,
                    learning_rate=0.03,
                    num_leaves=15,
                    min_child_samples=90,
                    subsample=0.9,
                    colsample_bytree=0.85,
                    reg_alpha=0.25,
                    reg_lambda=5.0,
                    random_state=41,
                    n_jobs=1,
                    verbosity=-1,
                ),
            ),
        ]
    ),
}

# The threshold grid is deliberately broad.  A later report presents both
# the requested 40/day frontier and the high-confidence/zero-failure frontier.
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64, 0.66)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64)
GATES = ("none", "symbol_same_direction", "model_agree", "both")
# Simple retry flips were already checked in V58--V60 and were not a stable
# improvement.  Keep the V61 scan focused on the model-direction route; the
# five-attempt limit is still enforced by the simulator.
ROUTE_RULES = ("model",)
SEARCH_META_MODELS = (
    "meta_blend_all_hist_meta",
    "meta_blend_all_hist_meta_small",
    "meta_blend_all_lgbm_meta",
)

HISTORICAL_WINDOWS = (
    ("2026-03-15", "2026-04-01"),
    ("2026-04-01", "2026-04-15"),
    ("2026-04-15", "2026-05-01"),
    ("2026-05-01", "2026-05-15"),
    ("2026-05-15", "2026-06-01"),
)


def _prediction_columns(name: str) -> dict[str, str]:
    return v57._prediction_columns(name)


def _ensemble_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """Add the same causal ensembles used by V57."""
    frame = frame.copy()
    for ensemble_name, components in {
        "blend_lgbm": ("lgbm_pooled", "lgbm_group"),
        "blend_all": BASE_MODEL_NAMES,
    }.items():
        p_up_columns = [_prediction_columns(name)["p_up"] for name in components]
        frame[f"p_up__{ensemble_name}"] = frame[p_up_columns].mean(axis=1)
        frame[f"p_correct__{ensemble_name}"] = np.maximum(
            frame[f"p_up__{ensemble_name}"], 1.0 - frame[f"p_up__{ensemble_name}"]
        )
        frame[f"predicted_label__{ensemble_name}"] = (
            frame[f"p_up__{ensemble_name}"] >= 0.5
        ).astype(int)
    return frame


def _base_prediction_frame(
    events: pd.DataFrame,
    features: list[str],
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    """Build a common causal frame for one walk-forward evaluation window."""
    frame = events[
        events["horizon_minutes"].eq(HORIZON)
        & events["event_time"].ge(eval_start)
    ].copy()
    if eval_end is not None:
        frame = frame[
            frame["event_time"] + pd.Timedelta(minutes=HORIZON) <= eval_end
        ].copy()
    frame = frame[
        [
            "event_time",
            "symbol",
            "horizon_minutes",
            "label",
            "future_return",
            "cross_return_diff_48",
        ]
    ].drop_duplicates(["event_time", "symbol"])
    for name, (model_kind, group_by_symbol) in BASE_MODEL_SPECS.items():
        prediction = v57._fit_predict(
            events,
            features,
            model_kind,
            group_by_symbol,
            train_cutoff,
            eval_start,
            eval_end,
        )
        columns = _prediction_columns(name)
        keep = prediction[
            ["event_time", "symbol", "p_up", "p_correct", "predicted_label"]
        ].rename(
            columns={
                "p_up": columns["p_up"],
                "p_correct": columns["p_correct"],
                "predicted_label": columns["predicted_label"],
            }
        )
        frame = frame.merge(
            keep,
            on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
    return _ensemble_columns(frame).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def build_historical_meta_base(
    events: pd.DataFrame, features: list[str]
) -> pd.DataFrame:
    """Create out-of-sample base predictions for meta-model training."""
    parts = []
    for start_text, end_text in HISTORICAL_WINDOWS:
        start = pd.Timestamp(start_text, tz="UTC")
        end = pd.Timestamp(end_text, tz="UTC")
        print(
            json.dumps(
                {
                    "status": "historical_base_predictions",
                    "train_cutoff": str(start),
                    "eval_end": str(end),
                }
            ),
            flush=True,
        )
        parts.append(_base_prediction_frame(events, features, start, start, end))
    output = pd.concat(parts, ignore_index=True)
    return output.drop_duplicates(["event_time", "symbol"]).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _merge_raw_features(
    predictions: pd.DataFrame, events: pd.DataFrame, features: list[str]
) -> pd.DataFrame:
    """Attach causal raw features without duplicating existing metadata."""
    keys = ["event_time", "symbol"]
    source = events[events["horizon_minutes"].eq(HORIZON)]
    keep_features = [name for name in features if name not in predictions.columns]
    source = source[keys + keep_features].drop_duplicates(keys)
    return predictions.merge(source, on=keys, how="inner", validate="one_to_one")


def _meta_feature_columns(frame: pd.DataFrame, raw_features: list[str]) -> list[str]:
    columns: list[str] = []
    for name in BASE_MODEL_NAMES + ("blend_lgbm", "blend_all"):
        columns.extend(
            [
                _prediction_columns(name)["p_up"],
                _prediction_columns(name)["p_correct"],
                _prediction_columns(name)["predicted_label"],
            ]
        )
    p_correct_columns = [
        _prediction_columns(name)["p_correct"]
        for name in BASE_MODEL_NAMES + ("blend_lgbm", "blend_all")
    ]
    p_up_columns = [
        _prediction_columns(name)["p_up"]
        for name in BASE_MODEL_NAMES + ("blend_lgbm", "blend_all")
    ]
    frame["meta_pc_mean"] = frame[p_correct_columns].mean(axis=1)
    frame["meta_pc_std"] = frame[p_correct_columns].std(axis=1, ddof=0)
    frame["meta_pc_min"] = frame[p_correct_columns].min(axis=1)
    frame["meta_pc_max"] = frame[p_correct_columns].max(axis=1)
    frame["meta_pu_mean"] = frame[p_up_columns].mean(axis=1)
    frame["meta_pu_std"] = frame[p_up_columns].std(axis=1, ddof=0)
    frame["meta_direction_agreement"] = frame[
        [_prediction_columns(name)["predicted_label"] for name in BASE_MODEL_NAMES]
    ].nunique(axis=1).eq(1).astype(int)
    frame["meta_symbol_code"] = frame["symbol"].eq("BTCUSDT").astype(int)
    utc_hour = frame["event_time"].dt.hour + frame["event_time"].dt.minute / 60.0
    frame["meta_hour_sin"] = np.sin(2.0 * np.pi * utc_hour / 24.0)
    frame["meta_hour_cos"] = np.cos(2.0 * np.pi * utc_hour / 24.0)
    frame["meta_weekday"] = frame["event_time"].dt.weekday.astype(float)
    derived = [
        "meta_pc_mean",
        "meta_pc_std",
        "meta_pc_min",
        "meta_pc_max",
        "meta_pu_mean",
        "meta_pu_std",
        "meta_direction_agreement",
        "meta_symbol_code",
        "meta_hour_sin",
        "meta_hour_cos",
        "meta_weekday",
    ]
    usable_raw = [name for name in raw_features if name in frame.columns]
    return list(dict.fromkeys(columns + derived + usable_raw))


def _fit_meta_scores(
    train: pd.DataFrame,
    evaluation: pd.DataFrame,
    target_base_model: str,
    estimator_name: str,
    feature_columns: list[str],
) -> pd.DataFrame:
    """Fit a correctness model and return its score on evaluation rows."""
    target_prediction = _prediction_columns(target_base_model)["predicted_label"]
    train = train.copy()
    evaluation = evaluation.copy()
    train["meta_target"] = train[target_prediction].astype(int).eq(
        train["label"].astype(int)
    ).astype(int)
    estimator = META_ESTIMATORS[estimator_name]
    estimator.fit(train[feature_columns], train["meta_target"])
    p_correct = estimator.predict_proba(evaluation[feature_columns])[:, 1]
    output_name = f"meta_{target_base_model}_{estimator_name}"
    p_up_col = _prediction_columns(target_base_model)["p_up"]
    pred_col = _prediction_columns(target_base_model)["predicted_label"]
    evaluation[_prediction_columns(output_name)["p_correct"]] = p_correct
    evaluation[_prediction_columns(output_name)["p_up"]] = evaluation[p_up_col].astype(float)
    evaluation[_prediction_columns(output_name)["predicted_label"]] = evaluation[pred_col].astype(int)
    evaluation["meta_base_model"] = target_base_model
    evaluation["meta_estimator"] = estimator_name
    return evaluation


def _attach_meta_predictions(
    historical: pd.DataFrame,
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    events: pd.DataFrame,
    raw_features: list[str],
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Fit meta models for validation and OOS with the correct causal history."""
    historical = _merge_raw_features(historical, events, raw_features)
    validation = _merge_raw_features(validation, events, raw_features)
    oos = _merge_raw_features(oos, events, raw_features)
    feature_columns = _meta_feature_columns(historical, raw_features)
    # Recompute the derived columns on all frames; _meta_feature_columns creates
    # them on its input frame only.
    for frame in (validation, oos):
        _meta_feature_columns(frame, raw_features)

    validation_scores: dict[str, pd.DataFrame] = {}
    oos_scores: dict[str, pd.DataFrame] = {}
    for target_base_model in ("blend_all", "lgbm_pooled", "histgb_pooled"):
        for estimator_name in META_ESTIMATORS:
            output_name = f"meta_{target_base_model}_{estimator_name}"
            print(
                json.dumps(
                    {
                        "status": "fit_meta",
                        "target_base_model": target_base_model,
                        "estimator": estimator_name,
                        "train_rows": len(historical),
                    }
                ),
                flush=True,
            )
            # Validation must not use validation labels to fit its meta-model.
            val_scored = _fit_meta_scores(
                historical,
                validation,
                target_base_model,
                estimator_name,
                feature_columns,
            )
            # For OOS, validation outcomes are now known and can be added to
            # the historical meta-training set.
            oos_train = pd.concat([historical, validation], ignore_index=True)
            oos_scored = _fit_meta_scores(
                oos_train,
                oos,
                target_base_model,
                estimator_name,
                feature_columns,
            )
            validation_scores[output_name] = val_scored
            oos_scores[output_name] = oos_scored
    return validation_scores, oos_scores


def _add_prediction_alias(frame: pd.DataFrame, output_name: str) -> pd.DataFrame:
    """Make a compact frame with a custom model alias for FastContext."""
    frame = frame.copy()
    columns = _prediction_columns(output_name)
    required = [
        "event_time",
        "symbol",
        "horizon_minutes",
        "label",
        "future_return",
        "cross_return_diff_48",
        columns["p_up"],
        columns["p_correct"],
        columns["predicted_label"],
        "predicted_label__lgbm_pooled",
        "predicted_label__lgbm_group",
    ]
    return frame[required].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _policy_name(
    model_name: str,
    gate: str,
    initial_threshold: float,
    retry_threshold: float,
    route_rule: str,
) -> str:
    return (
        f"v61_{model_name}_{gate}_i{initial_threshold:.2f}_r{retry_threshold:.2f}_"
        f"{route_rule}"
    )


def _scan(
    validation_frames: dict[str, pd.DataFrame],
    oos_frames: dict[str, pd.DataFrame],
    validation_days: int,
    oos_days: int,
) -> tuple[pd.DataFrame, dict[str, dict]]:
    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for model_name, validation in validation_frames.items():
        oos = oos_frames[model_name]
        model_alias = model_name
        cv = v58.FastContext(_add_prediction_alias(validation, model_alias))
        co = v58.FastContext(_add_prediction_alias(oos, model_alias))
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        val_stats, _ = v58.simulate(
                            cv,
                            model_alias,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                            "none",
                            None,
                            None,
                            validation_days,
                        )
                        oos_stats, _ = v58.simulate(
                            co,
                            model_alias,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                            "none",
                            None,
                            None,
                            oos_days,
                        )
                        name = _policy_name(
                            model_alias,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                        )
                        row = {
                            "model": name,
                            "model_name": model_alias,
                            "gate": gate,
                            "initial_threshold": initial_threshold,
                            "retry_threshold": retry_threshold,
                            "route_rule": route_rule,
                            "validation_initial_signals_per_day": val_stats["initial_signals_per_day"],
                            "validation_orders_per_day": val_stats["orders_per_day"],
                            "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                            "validation_failures": val_stats["failed_campaigns"],
                            "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                            "validation_first_accuracy": val_stats["first_accuracy"],
                            "validation_average_attempts": val_stats["average_attempts"],
                            "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                            "validation_max_attempts": val_stats["max_attempts"],
                            "validation_max_topups": val_stats["max_topups"],
                            "oos_initial_signals_per_day": oos_stats["initial_signals_per_day"],
                            "oos_orders_per_day": oos_stats["orders_per_day"],
                            "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                            "oos_failures": oos_stats["failed_campaigns"],
                            "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                            "oos_first_accuracy": oos_stats["first_accuracy"],
                            "oos_average_attempts": oos_stats["average_attempts"],
                            "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                            "oos_max_attempts": oos_stats["max_attempts"],
                            "oos_max_topups": oos_stats["max_topups"],
                        }
                        rows.append(row)
                        policies[name] = {
                            **row,
                            "selection_set": "validation only",
                            "horizon_minutes": HORIZON,
                            "max_total_attempts": MAX_ATTEMPTS,
                        }
    return pd.DataFrame(rows), policies


def _choose(frontier: pd.DataFrame) -> pd.Series:
    """Choose on validation, retaining a high-capacity fallback."""
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    if not target.empty:
        return target.sort_values(
            [
                "validation_failures",
                "validation_first_accuracy",
                "validation_initial_signals_per_day",
                "validation_recovery_stake_pnl",
            ],
            ascending=[True, False, False, False],
        ).iloc[0]
    zero = frontier[frontier["validation_failures"].eq(0)].copy()
    if not zero.empty:
        return zero.sort_values(
            [
                "validation_initial_signals_per_day",
                "validation_first_accuracy",
                "validation_recovery_stake_pnl",
            ],
            ascending=[False, False, False],
        ).iloc[0]
    return frontier.sort_values(
        [
            "validation_failures",
            "validation_first_accuracy",
            "validation_initial_signals_per_day",
        ],
        ascending=[True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, raw_features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    validation, oos = v58._load_predictions()
    validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
    oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)

    historical_cache = RESULTS_DIR / "historical_base_predictions_10m_v61.csv"
    if historical_cache.exists():
        historical = pd.read_csv(historical_cache, parse_dates=["event_time"])
        historical["event_time"] = pd.to_datetime(historical["event_time"], utc=True)
        print(json.dumps({"status": "load_historical_base_cache", "rows": len(historical)}), flush=True)
    else:
        historical = build_historical_meta_base(events, raw_features)
        historical.to_csv(historical_cache, index=False, encoding="utf-8-sig")

    validation_scores, oos_scores = _attach_meta_predictions(
        historical, validation, oos, events, raw_features
    )

    # Add a strong non-meta comparator using the same common base frame.
    base_val = _merge_raw_features(validation, events, raw_features)
    base_oos = _merge_raw_features(oos, events, raw_features)
    validation_frames = {"blend_all": base_val}
    oos_frames = {"blend_all": base_oos}
    for name, frame in validation_scores.items():
        if name in SEARCH_META_MODELS:
            validation_frames[name] = frame
            oos_frames[name] = oos_scores[name]

    comparison, policies = _scan(validation_frames, oos_frames, validation_days, oos_days)
    chosen = _choose(comparison)
    chosen_name = str(chosen["model"])
    selected_oos_frame = oos_frames[str(chosen["model_name"])]
    selected_alias = str(chosen["model_name"])
    _, selected_oos = v58.simulate(
        v58.FastContext(_add_prediction_alias(selected_oos_frame, selected_alias)),
        selected_alias,
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        str(chosen["route_rule"]),
        "none",
        None,
        None,
        oos_days,
        with_routes=True,
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(
        RESULTS_DIR / "signal_audit_selected_v61.csv", index=False, encoding="utf-8-sig"
    )

    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "validation_failures", "validation_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(
        RESULTS_DIR / "sequential_10m_meta_feasibility_v61.csv",
        index=False,
        encoding="utf-8-sig",
    )
    for name, frame in validation_scores.items():
        frame[
            [
                "event_time",
                "symbol",
                "label",
                _prediction_columns(name)["p_up"],
                _prediction_columns(name)["p_correct"],
                _prediction_columns(name)["predicted_label"],
            ]
        ].to_csv(
            RESULTS_DIR / f"predictions_validation_{name}_v61.csv",
            index=False,
            encoding="utf-8-sig",
        )
        oos_scores[name][
            [
                "event_time",
                "symbol",
                "label",
                _prediction_columns(name)["p_up"],
                _prediction_columns(name)["p_correct"],
                _prediction_columns(name)["predicted_label"],
            ]
        ].to_csv(
            RESULTS_DIR / f"predictions_oos_{name}_v61.csv",
            index=False,
            encoding="utf-8-sig",
        )

    (RESULTS_DIR / "policies_v61.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v61.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
                "historical_windows": HISTORICAL_WINDOWS,
                "selected_policy": chosen_name,
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )

    zero_oos = comparison[comparison["oos_failures"].eq(0)]
    report = [
        "# 仅10m单线程顺序执行 V61：正确性元模型",
        "",
        "V61 在 V57--V60 的严格执行语义上增加了因果正确性元模型：元模型的训练标签是基础方向是否正确；历史元训练样本来自多段 walk-forward 预测，验证和 OOS 使用不同的训练边界。策略只用验证集选择，OOS 仅审计。",
        "",
        f"选中策略：`{chosen_name}`。验证初始战役/天：{float(chosen['validation_initial_signals_per_day']):.4f}；验证五笔失败：{int(chosen['validation_failures'])}；OOS 初始战役/天：{float(chosen['oos_initial_signals_per_day']):.4f}；OOS 下单/天：{float(chosen['oos_orders_per_day']):.4f}；OOS 五笔失败：{int(chosen['oos_failures'])}。",
        "",
        "注意：表格同时保留 OOS 零失败但信号较少的前沿；它们不能替代按验证集冻结的选中策略。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"OOS 零失败策略数量：{len(zero_oos)}。逐战役 OOS 审计在 `signal_audit_selected_v61.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V61.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]),
                "oos_orders_per_day": float(chosen["oos_orders_per_day"]),
                "oos_zero_failure_policies": int(len(zero_oos)),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
