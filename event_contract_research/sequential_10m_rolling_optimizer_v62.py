#!/usr/bin/env python3
"""V62: strict 10m execution with causal 14-day rolling retraining.

V57--V61 showed that one model frozen at the split is too slow to adapt to
the changing 10m regime.  V62 retrains direction models every 14 days using
only data available at that cutoff, then evaluates the same single-thread
five-attempt state machine.  It compares expanding and 60-day training
windows, plus a simple causal blend.

No order is opened in parallel.  A retry is considered only after the
previous 10m result is known.  A campaign closes on its first correct attempt
or after exactly five wrong attempts; an OOS-boundary incomplete campaign is
reported separately and is not silently counted as a failure.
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


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v62"
HORIZON = 10
MAX_ATTEMPTS = 5
STEP_DAYS = 14
TARGET_INITIAL_PER_DAY = 40.0

INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.57, 0.58, 0.59, 0.60, 0.62)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64)
GATES = ("none", "symbol_same_direction")
ROUTE_RULES = ("model",)


def _columns(name: str) -> dict[str, str]:
    return v58.v57._prediction_columns(name)


def _make_estimator(kind: str):
    if kind == "lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=120,
                        learning_rate=0.04,
                        num_leaves=15,
                        min_child_samples=70,
                        subsample=0.9,
                        colsample_bytree=0.85,
                        reg_alpha=0.15,
                        reg_lambda=3.0,
                        random_state=17,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "classifier",
                HistGradientBoostingClassifier(
                    max_iter=120,
                    learning_rate=0.04,
                    max_leaf_nodes=15,
                    min_samples_leaf=70,
                    l2_regularization=3.0,
                    random_state=17,
                ),
            ),
        ]
    )


def _dynamic_predictions(
    event_frame: pd.DataFrame,
    features: list[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    kind: str,
    window_days: int | None,
) -> pd.DataFrame:
    """Fit one pooled model at each 14-day causal cutoff."""
    parts: list[pd.DataFrame] = []
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        train = event_frame[
            (event_frame["event_time"] < cursor)
            & (event_frame["event_time"] + pd.Timedelta(minutes=HORIZON) <= cursor)
        ].copy()
        if window_days is not None:
            train = train[train["event_time"] >= cursor - pd.Timedelta(days=window_days)]
        evaluation = event_frame[
            (event_frame["event_time"] >= cursor)
            & (event_frame["event_time"] + pd.Timedelta(minutes=HORIZON) <= block_end)
        ].copy()
        model = _make_estimator(kind)
        model.fit(train[features], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[features])[:, 1]
        evaluation = evaluation[
            ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
        ].copy()
        evaluation["p_up"] = p_up
        evaluation["p_correct"] = np.maximum(p_up, 1.0 - p_up)
        evaluation["predicted_label"] = (p_up >= 0.5).astype(int)
        parts.append(evaluation)
        print(
            json.dumps(
                {
                    "status": "rolling_fit",
                    "kind": kind,
                    "window_days": window_days,
                    "cutoff": str(cursor),
                    "train_rows": len(train),
                    "evaluation_rows": len(evaluation),
                }
            ),
            flush=True,
        )
        cursor = block_end
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _as_model_frame(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    columns = _columns(name)
    output = frame.copy()
    output[columns["p_up"]] = output.pop("p_up").astype(float)
    output[columns["p_correct"]] = output.pop("p_correct").astype(float)
    output[columns["predicted_label"]] = output.pop("predicted_label").astype(int)
    return output


def _blend_frames(
    left: pd.DataFrame,
    right: pd.DataFrame,
    left_name: str,
    right_name: str,
    output_name: str,
    left_weight: float = 0.5,
) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    left_cols = _columns(left_name)
    right_cols = _columns(right_name)
    output = left[keys + ["label", "future_return", "cross_return_diff_48"]].merge(
        right[keys + [right_cols["p_up"]]],
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    output[left_cols["p_up"]] = left.set_index(keys).loc[
        output.set_index(keys).index, left_cols["p_up"]
    ].to_numpy()
    p_up = left_weight * output[left_cols["p_up"]] + (1.0 - left_weight) * output[
        right_cols["p_up"]
    ]
    output = output.drop(columns=[left_cols["p_up"], right_cols["p_up"]])
    columns = _columns(output_name)
    output[columns["p_up"]] = p_up
    output[columns["p_correct"]] = np.maximum(p_up, 1.0 - p_up)
    output[columns["predicted_label"]] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _scan(
    validation_frames: dict[str, pd.DataFrame],
    oos_frames: dict[str, pd.DataFrame],
    validation_days: int,
    oos_days: int,
) -> pd.DataFrame:
    rows: list[dict] = []
    for model_name, validation in validation_frames.items():
        oos = oos_frames[model_name]
        validation_context = v58.FastContext(validation)
        oos_context = v58.FastContext(oos)
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        policy = (
                            f"v62_{model_name}_{gate}_i{initial_threshold:.2f}_"
                            f"r{retry_threshold:.2f}_{route_rule}"
                        )
                        val_stats, _ = v58.simulate(
                            validation_context,
                            model_name,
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
                            oos_context,
                            model_name,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                            "none",
                            None,
                            None,
                            oos_days,
                        )
                        rows.append(
                            {
                                "model": policy,
                                "model_name": model_name,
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
                        )
    return pd.DataFrame(rows)


def _choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    if not target.empty:
        return target.sort_values(
            ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
            ascending=[True, False, False],
        ).iloc[0]
    zero = frontier[frontier["validation_failures"].eq(0)]
    if not zero.empty:
        return zero.sort_values(
            ["validation_initial_signals_per_day", "validation_first_accuracy"],
            ascending=[False, False],
        ).iloc[0]
    return frontier.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    event_frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    model_specs = {
        "dyn_lgbm_exp14": ("lgbm", None),
        "dyn_lgbm_60d14": ("lgbm", 60),
        "dyn_hist_exp14": ("hist", None),
        "dyn_hist_60d14": ("hist", 60),
    }
    validation_frames: dict[str, pd.DataFrame] = {}
    oos_frames: dict[str, pd.DataFrame] = {}
    for name, (kind, window_days) in model_specs.items():
        val_cache = RESULTS_DIR / f"predictions_validation_{name}.csv"
        oos_cache = RESULTS_DIR / f"predictions_oos_{name}.csv"
        if val_cache.exists() and oos_cache.exists():
            validation = pd.read_csv(val_cache, parse_dates=["event_time"])
            oos = pd.read_csv(oos_cache, parse_dates=["event_time"])
            validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
            oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)
            print(json.dumps({"status": "load_cache", "model": name}), flush=True)
        else:
            validation = _as_model_frame(
                _dynamic_predictions(
                    event_frame,
                    features,
                    split.train_end,
                    split.validation_end,
                    kind,
                    window_days,
                ),
                name,
            )
            oos = _as_model_frame(
                _dynamic_predictions(
                    event_frame,
                    features,
                    split.validation_end,
                    events["event_time"].max() + pd.Timedelta(minutes=1),
                    kind,
                    window_days,
                ),
                name,
            )
            validation.to_csv(val_cache, index=False, encoding="utf-8-sig")
            oos.to_csv(oos_cache, index=False, encoding="utf-8-sig")
        validation_frames[name] = validation
        oos_frames[name] = oos

    # Include a static blend comparator, and two dynamic 50/50 blends.
    static_val, static_oos = v58._load_predictions()
    static_val["event_time"] = pd.to_datetime(static_val["event_time"], utc=True)
    static_oos["event_time"] = pd.to_datetime(static_oos["event_time"], utc=True)
    validation_frames["blend_all_static"] = static_val.rename(
        columns={
            "p_up__blend_all": "p_up__blend_all_static",
            "p_correct__blend_all": "p_correct__blend_all_static",
            "predicted_label__blend_all": "predicted_label__blend_all_static",
        }
    )
    oos_frames["blend_all_static"] = static_oos.rename(
        columns={
            "p_up__blend_all": "p_up__blend_all_static",
            "p_correct__blend_all": "p_correct__blend_all_static",
            "predicted_label__blend_all": "predicted_label__blend_all_static",
        }
    )
    validation_frames["dyn_blend_exp14"] = _blend_frames(
        validation_frames["dyn_hist_exp14"],
        validation_frames["dyn_lgbm_exp14"],
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        "dyn_blend_exp14",
    )
    oos_frames["dyn_blend_exp14"] = _blend_frames(
        oos_frames["dyn_hist_exp14"],
        oos_frames["dyn_lgbm_exp14"],
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        "dyn_blend_exp14",
    )
    validation_frames["dyn_blend_60d14"] = _blend_frames(
        validation_frames["dyn_hist_60d14"],
        validation_frames["dyn_lgbm_60d14"],
        "dyn_hist_60d14",
        "dyn_lgbm_60d14",
        "dyn_blend_60d14",
    )
    oos_frames["dyn_blend_60d14"] = _blend_frames(
        oos_frames["dyn_hist_60d14"],
        oos_frames["dyn_lgbm_60d14"],
        "dyn_hist_60d14",
        "dyn_lgbm_60d14",
        "dyn_blend_60d14",
    )

    comparison = _scan(validation_frames, oos_frames, validation_days, oos_days)
    chosen = _choose(comparison)
    chosen_name = str(chosen["model"])
    selected_model_name = str(chosen["model_name"])
    selected_oos = oos_frames[selected_model_name]
    _, selected_audit = v58.simulate(
        v58.FastContext(selected_oos),
        selected_model_name,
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
    selected_audit.insert(0, "policy", chosen_name)
    selected_audit.to_csv(
        RESULTS_DIR / "signal_audit_selected_v62.csv", index=False, encoding="utf-8-sig"
    )
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "validation_failures", "validation_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(
        RESULTS_DIR / "sequential_10m_rolling_feasibility_v62.csv",
        index=False,
        encoding="utf-8-sig",
    )
    (RESULTS_DIR / "run_metadata_v62.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "retrain_step_days": STEP_DAYS,
                "selection_set": "validation only",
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
    zero_val = comparison[comparison["validation_failures"].eq(0)]
    report = [
        "# 仅10m单线程顺序执行 V62：14天因果滚动重训",
        "",
        "每14天重新训练10m pooled direction model，训练只使用该截止时点前且标签已经结束的数据；每个10m时段全局最多一单，上一单结果出来后才允许下一单，最多5笔。",
        "",
        f"按验证集冻结的选中策略：`{chosen_name}`；验证初始战役/天 {float(chosen['validation_initial_signals_per_day']):.4f}，验证五笔失败 {int(chosen['validation_failures'])}；OOS 初始战役/天 {float(chosen['oos_initial_signals_per_day']):.4f}，OOS 下单/天 {float(chosen['oos_orders_per_day']):.4f}，OOS 五笔失败 {int(chosen['oos_failures'])}，OOS 五笔内准确率 {float(chosen['oos_recovery_accuracy']):.6f}。",
        "",
        f"验证零失败前沿共有 {len(zero_val)} 个策略；OOS 零失败前沿共有 {len(zero_oos)} 个策略。OOS 零失败前沿只用于展示容量/风险边界，不能替代验证集冻结选择。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役 OOS 审计在 signal_audit_selected_v62.csv；每一行至多5次 attempts_used，topups_used 不超过4。",
    ]
    (RESULTS_DIR / "REPORT_V62.md").write_text(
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
                "zero_validation_policies": int(len(zero_val)),
                "zero_oos_policies": int(len(zero_oos)),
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
