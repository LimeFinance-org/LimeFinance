#!/usr/bin/env python3
"""V64: causal 10m models with explicit recent direction-state features.

V64 keeps the V57/V62 execution contract unchanged:

* only rolling 10-minute BTCUSDT/ETHUSDT events are eligible;
* one global order at most per 10-minute slot;
* a retry is considered only after the previous result is known;
* one campaign is initial order plus at most four topups;
* an incomplete OOS-boundary campaign is not silently counted as a loss.

The model experiment adds only information available at the signal timestamp:
recent close-to-close direction, rolling direction rates, direction run length,
and the synchronized other-asset recent return/direction.  The purpose is to
test whether those explicit sequence states improve the single-signal ranking
and reduce five-consecutive-miss campaigns.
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
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v64"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60, 0.62, 0.64)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64)
GATES = ("none", "symbol_same_direction")
# The fixed opposite-retry rule was already tested extensively in V58/V63 and
# is not a reliable improvement.  Keep the primary scan focused on the model
# route so the full threshold frontier remains reproducible in a reasonable
# time; the strict state machine itself still permits no more than four
# topups.
ROUTE_RULES = ("model",)
SEARCH_MODEL_NAMES = (
    "aug_lgbm_pool",
    "aug_lgbm_group",
    "aug_hist_group",
    "aug_blend_lgbm",
    "aug_blend_all",
    "aug_blend_mixed",
    "baseline_blend_all",
)


def _causal_sequence_features(events: pd.DataFrame, base_features: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """Add direction-state features without using any future label."""
    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    frame = frame.sort_values(["symbol", "event_time"]).reset_index(drop=True)
    log_close = np.log(frame["close"].astype(float))

    frame["seq_ret_1"] = frame.groupby("symbol")["close"].transform(
        lambda values: np.log(values.astype(float)).diff(1)
    )
    for period in (2, 3, 6, 12, 24, 48):
        frame[f"seq_ret_{period}"] = frame.groupby("symbol")["close"].transform(
            lambda values, period=period: np.log(values.astype(float)).diff(period)
        )

    frame["seq_last_direction"] = (frame["seq_ret_1"] > 0.0).astype(float)
    for period in (2, 3, 6, 12, 24):
        frame[f"seq_up_rate_{period}"] = frame.groupby("symbol")["seq_last_direction"].transform(
            lambda values, period=period: values.rolling(period, min_periods=period).mean()
        )

    def run_length(values: pd.Series) -> pd.Series:
        array = values.to_numpy(dtype=float)
        output = np.ones(len(array), dtype=float)
        for index in range(1, len(array)):
            if np.isfinite(array[index]) and array[index] == array[index - 1]:
                output[index] = output[index - 1] + 1.0
        return pd.Series(output, index=values.index)

    frame["seq_direction_run"] = frame.groupby("symbol")["seq_last_direction"].transform(run_length)

    close_table = frame.pivot(index="event_time", columns="symbol", values="close").sort_index()
    for symbol in base.SYMBOLS:
        other = "ETHUSDT" if symbol == "BTCUSDT" else "BTCUSDT"
        other_log = np.log(close_table[other].astype(float))
        mask = frame["symbol"].eq(symbol)
        timestamps = frame.loc[mask, "event_time"]
        for period in (1, 2, 3, 6, 12, 24):
            other_return = other_log.diff(period)
            frame.loc[mask, f"seq_other_ret_{period}"] = timestamps.map(other_return).to_numpy()
        other_last = timestamps.map(other_log.diff(1)).to_numpy()
        frame.loc[mask, "seq_other_last_direction"] = (other_last > 0.0).astype(float)
        own_last = frame.loc[mask, "seq_last_direction"].to_numpy(dtype=float)
        frame.loc[mask, "seq_cross_last_same"] = (
            own_last == frame.loc[mask, "seq_other_last_direction"].to_numpy(dtype=float)
        ).astype(float)

    minute_of_day = frame["event_time"].dt.hour * 60 + frame["event_time"].dt.minute
    frame["seq_slot_sin"] = np.sin(2.0 * np.pi * minute_of_day.to_numpy() / 1440.0)
    frame["seq_slot_cos"] = np.cos(2.0 * np.pi * minute_of_day.to_numpy() / 1440.0)

    frame = frame.replace([np.inf, -np.inf], np.nan)
    sequence_features = [
        "seq_ret_1",
        *[f"seq_ret_{period}" for period in (2, 3, 6, 12, 24, 48)],
        "seq_last_direction",
        *[f"seq_up_rate_{period}" for period in (2, 3, 6, 12, 24)],
        "seq_direction_run",
        *[f"seq_other_ret_{period}" for period in (1, 2, 3, 6, 12, 24)],
        "seq_other_last_direction",
        "seq_cross_last_same",
        "seq_slot_sin",
        "seq_slot_cos",
    ]
    features = list(dict.fromkeys([*base_features, *sequence_features]))
    return frame, features


def _make_estimator(kind: str):
    if kind == "lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=160,
                        learning_rate=0.035,
                        num_leaves=15,
                        min_child_samples=80,
                        subsample=0.9,
                        colsample_bytree=0.85,
                        reg_alpha=0.20,
                        reg_lambda=4.0,
                        random_state=21,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    if kind == "hist":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=160,
                        learning_rate=0.035,
                        max_leaf_nodes=15,
                        min_samples_leaf=80,
                        l2_regularization=4.0,
                        random_state=21,
                    ),
                ),
            ]
        )
    if kind == "logit":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                ("classifier", LogisticRegression(C=0.05, max_iter=300, solver="lbfgs")),
            ]
        )
    raise ValueError(kind)


def _fit_prediction_frame(
    events: pd.DataFrame,
    features: list[str],
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
    kind: str,
    group_by_symbol: bool,
) -> pd.DataFrame:
    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    outputs: list[pd.DataFrame] = []
    grouped = frame.groupby(["symbol"] if group_by_symbol else lambda _: True, sort=True)
    for _, group in grouped:
        label_end = group["event_time"] + pd.Timedelta(minutes=HORIZON)
        train = group[group["event_time"].lt(train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"].ge(eval_start)].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=HORIZON) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = _make_estimator(kind)
        model.fit(train[features], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[features])[:, 1]
        output = evaluation[
            ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
        ].copy()
        output["p_up"] = p_up
        output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
        output["predicted_label"] = (p_up >= 0.5).astype(int)
        outputs.append(output)
    if not outputs:
        raise RuntimeError(f"no predictions for {kind}, group={group_by_symbol}")
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _columns(name: str) -> dict[str, str]:
    return {
        "p_up": f"p_up__{name}",
        "p_correct": f"p_correct__{name}",
        "predicted_label": f"predicted_label__{name}",
    }


def _as_named(prediction: pd.DataFrame, name: str) -> pd.DataFrame:
    columns = _columns(name)
    output = prediction.copy()
    return output.rename(
        columns={
            "p_up": columns["p_up"],
            "p_correct": columns["p_correct"],
            "predicted_label": columns["predicted_label"],
        }
    )


def _blend(frames: dict[str, pd.DataFrame], components: tuple[str, ...], name: str) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = frames[components[0]][keys + ["label", "future_return", "cross_return_diff_48"]].copy()
    p_columns: list[str] = []
    for component in components:
        columns = _columns(component)
        right = frames[component][keys + [columns["p_up"]]]
        output = output.merge(right, on=keys, how="inner", validate="one_to_one")
        p_columns.append(columns["p_up"])
    p_up = output[p_columns].mean(axis=1)
    columns = _columns(name)
    output[columns["p_up"]] = p_up
    output[columns["p_correct"]] = np.maximum(p_up, 1.0 - p_up)
    output[columns["predicted_label"]] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _load_or_fit(
    events: pd.DataFrame,
    features: list[str],
    split: v3.base.Split,
    name: str,
    kind: str,
    group_by_symbol: bool,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    validation_path = RESULTS_DIR / f"predictions_validation_{name}.csv"
    oos_path = RESULTS_DIR / f"predictions_oos_{name}.csv"
    if validation_path.exists() and oos_path.exists():
        validation = pd.read_csv(validation_path, parse_dates=["event_time"])
        oos = pd.read_csv(oos_path, parse_dates=["event_time"])
        validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
        oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)
        return validation, oos
    validation = _as_named(
        _fit_prediction_frame(
            events,
            features,
            split.train_end,
            split.train_end,
            split.validation_end,
            kind,
            group_by_symbol,
        ),
        name,
    )
    oos = _as_named(
        _fit_prediction_frame(
            events,
            features,
            split.validation_end,
            split.validation_end,
            None,
            kind,
            group_by_symbol,
        ),
        name,
    )
    validation.to_csv(validation_path, index=False, encoding="utf-8-sig")
    oos.to_csv(oos_path, index=False, encoding="utf-8-sig")
    return validation, oos


def _stats(
    context: v58.FastContext,
    model_name: str,
    gate: str,
    initial_threshold: float,
    retry_threshold: float,
    route_rule: str,
    days: int,
) -> dict:
    stats, _ = v58.simulate(
        context,
        model_name,
        gate,
        initial_threshold,
        retry_threshold,
        route_rule,
        "none",
        None,
        None,
        days,
    )
    return stats


def _scan(
    validation_frames: dict[str, pd.DataFrame],
    oos_frames: dict[str, pd.DataFrame],
    validation_days: int,
    oos_days: int,
) -> pd.DataFrame:
    rows: list[dict] = []
    for model_name in SEARCH_MODEL_NAMES:
        validation = validation_frames[model_name]
        oos = oos_frames[model_name]
        validation_context = v58.FastContext(validation)
        oos_context = v58.FastContext(oos)
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        val = _stats(
                            validation_context,
                            model_name,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                            validation_days,
                        )
                        oos_stats = _stats(
                            oos_context,
                            model_name,
                            gate,
                            initial_threshold,
                            retry_threshold,
                            route_rule,
                            oos_days,
                        )
                        rows.append(
                            {
                                "model": f"v64_{model_name}_{gate}_i{initial_threshold:.2f}_r{retry_threshold:.2f}_{route_rule}",
                                "model_name": model_name,
                                "gate": gate,
                                "initial_threshold": initial_threshold,
                                "retry_threshold": retry_threshold,
                                "route_rule": route_rule,
                                "validation_initial_signals_per_day": val["initial_signals_per_day"],
                                "validation_orders_per_day": val["orders_per_day"],
                                "validation_complete_campaigns_per_day": val["complete_campaigns_per_day"],
                                "validation_failures": val["failed_campaigns"],
                                "validation_first_accuracy": val["first_accuracy"],
                                "validation_recovery_accuracy": val["recovery_accuracy"],
                                "validation_average_attempts": val["average_attempts"],
                                "oos_initial_signals_per_day": oos_stats["initial_signals_per_day"],
                                "oos_orders_per_day": oos_stats["orders_per_day"],
                                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                                "oos_failures": oos_stats["failed_campaigns"],
                                "oos_first_accuracy": oos_stats["first_accuracy"],
                                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                                "oos_average_attempts": oos_stats["average_attempts"],
                                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                            }
                        )
    return pd.DataFrame(rows)


def _choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    if target.empty:
        target = frontier.copy()
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, base_features = v35.build_dataset()
    events, features = _causal_sequence_features(events, base_features)
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    specs = {
        "aug_lgbm_pool": ("lgbm", False),
        "aug_lgbm_group": ("lgbm", True),
        "aug_hist_pool": ("hist", False),
        "aug_hist_group": ("hist", True),
        "aug_logit_pool": ("logit", False),
        "aug_logit_group": ("logit", True),
    }
    validation_frames: dict[str, pd.DataFrame] = {}
    oos_frames: dict[str, pd.DataFrame] = {}
    for name, (kind, group_by_symbol) in specs.items():
        print(json.dumps({"status": "fit_or_load", "model": name}), flush=True)
        validation_frames[name], oos_frames[name] = _load_or_fit(
            events, features, split, name, kind, group_by_symbol
        )

    for name, components in {
        "aug_blend_lgbm": ("aug_lgbm_pool", "aug_lgbm_group"),
        "aug_blend_all": (
            "aug_lgbm_pool",
            "aug_lgbm_group",
            "aug_hist_pool",
            "aug_hist_group",
        ),
        "aug_blend_mixed": (
            "aug_lgbm_pool",
            "aug_hist_group",
            "aug_logit_group",
        ),
    }.items():
        validation_frames[name] = _blend(validation_frames, components, name)
        oos_frames[name] = _blend(oos_frames, components, name)

    # A frozen V57 ensemble is included as a comparator.  It is never used to
    # train the augmented models and cannot change the causal split.
    static_validation, static_oos = v58._load_predictions()
    for frame in (static_validation, static_oos):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_frames["baseline_blend_all"] = static_validation.rename(
        columns={
            "p_up__blend_all": "p_up__baseline_blend_all",
            "p_correct__blend_all": "p_correct__baseline_blend_all",
            "predicted_label__blend_all": "predicted_label__baseline_blend_all",
        }
    )
    oos_frames["baseline_blend_all"] = static_oos.rename(
        columns={
            "p_up__blend_all": "p_up__baseline_blend_all",
            "p_correct__blend_all": "p_correct__baseline_blend_all",
            "predicted_label__blend_all": "predicted_label__baseline_blend_all",
        }
    )

    comparison = _scan(validation_frames, oos_frames, validation_days, oos_days)
    chosen = _choose(comparison)
    chosen_name = str(chosen["model"])
    selected_model = str(chosen["model_name"])
    selected_oos_stats, selected_oos_audit = v58.simulate(
        v58.FastContext(oos_frames[selected_model]),
        selected_model,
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
    selected_oos_audit.insert(0, "policy", chosen_name)
    selected_oos_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v64.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "sequential_10m_aug_feasibility_v64.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "run_metadata_v64.json").write_text(
        json.dumps(
            {
                "feature_count": len(features),
                "sequence_features": [feature for feature in features if feature.startswith("seq_")],
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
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
    report = [
        "# 严格10m序列状态增强 V64",
        "",
        "只使用10分钟BTCUSDT/ETHUSDT；一时段全局最多一单；上一单结算后才允许下一单；初始1笔加最多4次补仓，共5笔。",
        "",
        "新增特征均由当前已收盘价及历史已知方向构造，不使用未来标签。阈值、门控和路线只在validation选择；OOS仅作审计。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选中策略的逐周期OOS审计保存在signal_audit_selected_v64.csv。",
    ]
    (RESULTS_DIR / "REPORT_V64.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
