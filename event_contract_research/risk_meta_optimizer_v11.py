#!/usr/bin/env python3
"""V11: nested walk-forward meta-risk filtering for five-total-attempt campaigns.

V5 trained the all-five-wrong risk model only on the earliest historical
folds.  This pass uses a nested time split: primary signals are created by
rolling walk-forward fits, risk labels are trained only before the late
validation holdout, risk thresholds are frozen on that holdout, and OOS is
then scored once.  Risk thresholds may differ by symbol/horizon.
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
ROOT = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import optimize_v4 as v4  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v11"
PRIMARY_MODEL = "histgb_pooled"
MAX_ATTEMPTS = 5
HISTORICAL_START = pd.Timestamp("2026-04-01T00:00:00Z")
HOLDOUT_DAYS = 14
TARGET_PER_DAY = 40.0
BUFFER_PER_DAY = 50.0
FOLD_DAYS = 14


def add_richer_historical_state(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Add only-before-signal outcome and return state features."""
    output = v4.add_historical_state(predictions, events).copy()
    extra_lookbacks = [3, 5, 8, 20]
    for lookback in extra_lookbacks:
        output[f"prior_label_rate_{lookback}"] = 0.5
        output[f"prior_return_mean_{lookback}"] = 0.0
        output[f"prior_return_std_{lookback}"] = 0.0
        output[f"prior_abs_return_mean_{lookback}"] = 0.0

    event_groups = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        event_frame = event_groups[key]
        positions = {timestamp: i for i, timestamp in enumerate(event_frame["event_time"])}
        for row_index, row in frame.iterrows():
            position = positions.get(row["event_time"])
            if position is None or position == 0:
                continue
            prior = event_frame.iloc[:position]
            for lookback in extra_lookbacks:
                window = prior.tail(lookback)
                output.loc[row_index, f"prior_label_rate_{lookback}"] = float(window["label"].mean())
                returns = window["future_return"].astype(float)
                output.loc[row_index, f"prior_return_mean_{lookback}"] = float(returns.mean())
                output.loc[row_index, f"prior_return_std_{lookback}"] = float(returns.std(ddof=0))
                output.loc[row_index, f"prior_abs_return_mean_{lookback}"] = float(returns.abs().mean())
    return output


def add_failure_target(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Label whether the next five fixed-direction outcomes are all wrong."""
    output = predictions.copy()
    output["campaign_failure_5"] = np.nan
    output["campaign_target_complete"] = 0
    event_groups = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        event_frame = event_groups[key]
        positions = {timestamp: i for i, timestamp in enumerate(event_frame["event_time"])}
        labels = event_frame["label"].astype(int).to_numpy()
        for row_index, row in frame.iterrows():
            position = positions.get(row["event_time"])
            if position is None or position + MAX_ATTEMPTS > len(labels):
                continue
            direction = int(row["predicted_label"])
            window = labels[position : position + MAX_ATTEMPTS]
            output.loc[row_index, "campaign_failure_5"] = int(np.all(window != direction))
            output.loc[row_index, "campaign_target_complete"] = 1
    return output


def walk_forward_predictions(
    events: pd.DataFrame,
    split: base.Split,
    model_name: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Create historical primary predictions without fitting on future labels."""
    frames: list[pd.DataFrame] = []
    cursor = start
    step = pd.Timedelta(days=FOLD_DAYS)
    while cursor < end:
        fold_end = min(cursor + step, end)
        frames.append(
            v3.v2.predict_window(
                events,
                split,
                model_name,
                train_cutoff=cursor,
                eval_start=cursor,
                eval_end=fold_end,
            )
        )
        cursor = fold_end
    if not frames:
        raise RuntimeError("no historical walk-forward folds")
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def risk_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Build risk features available at the initial signal timestamp."""
    output = frame.copy()
    required = ["horizon_minutes", "symbol_is_eth", "p_up", "p_correct", "predicted_label"]
    for column in required:
        if column not in output:
            output[column] = np.nan

    # Direction-relative versions let the risk model distinguish trend-aligned
    # and counter-trend signals without using the future label.
    sign = 2.0 * output["predicted_label"].astype(float) - 1.0
    for column in [
        "ret_1", "ret_2", "ret_3", "ret_6", "ret_12", "ret_24", "ret_48",
        "ema_gap_3_9", "ema_gap_6_18", "ema_gap_12_36", "body", "upper_wick", "lower_wick",
    ]:
        if column in output:
            output[f"signed_{column}"] = sign * output[column].astype(float)
    output["p_margin"] = 2.0 * output["p_correct"].astype(float) - 1.0
    output["p_up_distance"] = (output["p_up"].astype(float) - 0.5).abs()
    output["abs_ret_1"] = output["ret_1"].abs()
    output["trend_strength"] = (
        output["ema_gap_3_9"].abs()
        + output["ema_gap_6_18"].abs()
        + output["ema_gap_12_36"].abs()
    )

    state_columns = [
        "prior_wrong_run",
        "prior_wrong_count_3", "prior_wrong_rate_3",
        "prior_wrong_count_5", "prior_wrong_rate_5",
        "prior_wrong_count_8", "prior_wrong_rate_8",
    ]
    for lookback in [3, 5, 8, 20]:
        state_columns.extend(
            [
                f"prior_label_rate_{lookback}",
                f"prior_return_mean_{lookback}",
                f"prior_return_std_{lookback}",
                f"prior_abs_return_mean_{lookback}",
            ]
        )
    columns = list(dict.fromkeys(list(base.FEATURE_COLUMNS) + required + state_columns + [
        "p_margin", "p_up_distance", "abs_ret_1", "trend_strength",
        *[f"signed_{column}" for column in [
            "ret_1", "ret_2", "ret_3", "ret_6", "ret_12", "ret_24", "ret_48",
            "ema_gap_3_9", "ema_gap_6_18", "ema_gap_12_36", "body", "upper_wick", "lower_wick",
        ]],
    ]))
    for column in columns:
        if column not in output:
            output[column] = np.nan
    return output[columns]


def make_risk_estimator(kind: str):
    if kind == "histgb":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=220,
                        learning_rate=0.03,
                        max_leaf_nodes=7,
                        min_samples_leaf=60,
                        l2_regularization=4.0,
                        random_state=7,
                    ),
                ),
            ]
        )
    if kind == "lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=240,
                        learning_rate=0.03,
                        num_leaves=7,
                        min_child_samples=60,
                        subsample=0.9,
                        colsample_bytree=0.9,
                        reg_alpha=0.15,
                        reg_lambda=4.0,
                        random_state=7,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    if kind == "logistic":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(C=0.03, max_iter=700, class_weight="balanced", random_state=7),
                ),
            ]
        )
    raise ValueError(kind)


def fit_and_score_risk(
    kind: str,
    grouped: bool,
    train: pd.DataFrame,
    frames: list[pd.DataFrame],
) -> tuple[list[pd.DataFrame], dict]:
    """Fit risk model(s) and score validation holdout plus OOS frames."""
    train = train[train["campaign_target_complete"].eq(1)].dropna(subset=["campaign_failure_5"]).copy()
    if train.empty or train["campaign_failure_5"].nunique() < 2:
        raise RuntimeError(f"risk target has insufficient classes for {kind}/{grouped}")
    x_train = risk_features(train)
    y_train = train["campaign_failure_5"].astype(int)
    positive = max(int(y_train.sum()), 1)
    negative = max(len(y_train) - positive, 1)
    pos_weight = min(25.0, negative / positive)
    weights = np.where(y_train.to_numpy() == 1, pos_weight, 1.0)

    models: dict[tuple[str, int], object] = {}
    if grouped:
        for key, group in train.groupby(["symbol", "horizon_minutes"], sort=True):
            if group["campaign_failure_5"].nunique() < 2:
                continue
            model = make_risk_estimator(kind)
            model.fit(risk_features(group), group["campaign_failure_5"].astype(int), classifier__sample_weight=np.where(
                group["campaign_failure_5"].to_numpy() == 1,
                min(25.0, max(len(group) - int(group["campaign_failure_5"].sum()), 1) / max(int(group["campaign_failure_5"].sum()), 1)),
                1.0,
            ))
            models[key] = model
    global_model = make_risk_estimator(kind)
    global_model.fit(x_train, y_train, classifier__sample_weight=weights)

    scored: list[pd.DataFrame] = []
    for frame in frames:
        output = frame.copy()
        output["risk_fail_prob"] = np.nan
        if grouped:
            for key, group in output.groupby(["symbol", "horizon_minutes"], sort=False):
                model = models.get(key, global_model)
                output.loc[group.index, "risk_fail_prob"] = model.predict_proba(risk_features(group))[:, 1]
        else:
            output["risk_fail_prob"] = global_model.predict_proba(risk_features(output))[:, 1]
        scored.append(output)
    return scored, {
        "train_rows": int(len(train)),
        "train_failures": int(y_train.sum()),
        "train_fail_rate": float(y_train.mean()),
        "positive_weight": float(pos_weight),
    }


def risk_threshold_candidates(group: pd.DataFrame) -> list[float]:
    values = group["risk_fail_prob"].dropna().to_numpy(dtype=float)
    if values.size == 0:
        return [-np.inf, np.inf]
    quantiles = np.linspace(0.0, 1.0, 21)
    candidates = [-np.inf, np.inf]
    candidates.extend(float(np.quantile(values, q)) for q in quantiles)
    return sorted(set(candidates))


def make_risk_options(
    frame: pd.DataFrame,
    all_events: pd.DataFrame,
) -> dict[tuple[str, int], list[dict]]:
    """Create per-group risk-threshold options for the DP policy search."""
    options: dict[tuple[str, int], list[dict]] = {}
    recovery = v3.make_recovery_rows_limit(frame, all_events)
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = key
        group_recovery = recovery[
            recovery["symbol"].eq(symbol) & recovery["horizon_minutes"].eq(horizon)
        ]
        rows: list[dict] = []
        for threshold in risk_threshold_candidates(group):
            selected = group[group["risk_fail_prob"] <= threshold].copy()
            first = v3.v2.first_stats(selected, 1)
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            rows.append(
                {
                    "threshold": float(threshold),
                    "signals": int(first["signals"]),
                    "pnl": float(first["pnl"]),
                    "complete_campaigns": int(len(complete)),
                    "loss_rate": failures / len(complete) if len(complete) else np.nan,
                    "failed_campaigns": failures,
                    "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum())
                    if not complete.empty else 0.0,
                }
            )
        options[key] = rows
    return options


def apply_risk_policy(frame: pd.DataFrame, policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        threshold = policy.get(key, np.inf)
        pieces.append(group[group["risk_fail_prob"] <= threshold])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def stats_for_policy(
    frame: pd.DataFrame,
    all_events: pd.DataFrame,
    days: int,
) -> dict:
    selected = frame.copy()
    recovery = v3.make_recovery_rows_limit(selected, all_events)
    complete = recovery[recovery["recovery_window_complete"].eq(1)].copy()
    first = v3.v2.first_stats(selected, days)
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(selected)),
        "signals_per_day": float(len(selected) / max(days, 1)),
        "first_accuracy": float(first["accuracy"]),
        "first_pnl": float(first["pnl"]),
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def policy_frontier(options, days: int) -> dict[str, tuple[dict, int, int]]:
    result: dict[str, tuple[dict, int, int]] = {}
    for name, per_day in [("target40", TARGET_PER_DAY), ("buffer50", BUFFER_PER_DAY)]:
        target_count = int(np.ceil(per_day * days))
        count, failures, pnl, policy = v6.combine_min_failures(options, target_count)
        result[name] = (policy, count, failures)
    zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
    result["zero_failure"] = (zero_policy, zero_count, 0)
    return result


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    holdout_start = split.validation_end - pd.Timedelta(days=HOLDOUT_DAYS)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    pre_holdout_days = (holdout_start.normalize() - split.train_end.normalize()).days + 1
    holdout_days = (split.validation_end.normalize() - holdout_start.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    print(json.dumps({"status": "build_primary", "model": PRIMARY_MODEL}, ensure_ascii=False), flush=True)
    validation = v3.v2.predict_window(
        events, split, PRIMARY_MODEL, train_cutoff=split.train_end,
        eval_start=split.train_end, eval_end=split.validation_end,
    )
    oos = v3.v2.predict_window(
        events, split, PRIMARY_MODEL, train_cutoff=split.validation_end,
        eval_start=split.validation_end, eval_end=None,
    )
    validation, oos = v3.v2.add_buckets(validation, oos)
    early_validation = validation[validation["event_time"] < holdout_start].copy()
    primary_policy, primary_meta = v3.v2.choose_group_thresholds(early_validation, pre_holdout_days)
    validation_selected = v3.apply_policy(validation, primary_policy)
    oos_selected = v3.apply_policy(oos, primary_policy)
    validation_holdout = validation_selected[validation_selected["event_time"] >= holdout_start].copy()

    print(json.dumps({"status": "build_risk_history", "start": HISTORICAL_START.isoformat(), "end": holdout_start.isoformat()}, ensure_ascii=False), flush=True)
    historical = walk_forward_predictions(events, split, PRIMARY_MODEL, HISTORICAL_START, holdout_start)
    historical = add_richer_historical_state(historical, events)
    historical = add_failure_target(historical, events)
    historical["target_end"] = historical["event_time"] + pd.to_timedelta(
        historical["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    historical = historical[historical["target_end"] <= holdout_start].copy()

    validation_holdout = add_richer_historical_state(validation_holdout, events)
    oos_selected = add_richer_historical_state(oos_selected, events)
    # Only validation events are available when selecting the frozen risk policy.
    validation_all = validation[validation["event_time"] < split.validation_end].copy()
    validation_all = validation_all[validation_all["event_time"] >= split.train_end].copy()
    validation_all = add_richer_historical_state(validation_all, events)

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    model_specs = [
        ("risk_histgb_global", "histgb", False),
        ("risk_lgbm_global", "lgbm", False),
        ("risk_histgb_group", "histgb", True),
        ("risk_lgbm_group", "lgbm", True),
        ("risk_logistic_global", "logistic", False),
    ]
    # The training frame is scored once per model; all labels end before the
    # holdout, so fitting cannot use the threshold-selection period or OOS.
    for model_name, kind, grouped in model_specs:
        print(json.dumps({"status": "fit_risk", "model": model_name}, ensure_ascii=False), flush=True)
        scored, train_meta = fit_and_score_risk(
            kind, grouped, historical, [validation_holdout, oos_selected]
        )
        holdout_scored, oos_scored = scored
        # Keep all validation rows for a diagnostic; risk options only use the
        # late holdout, and all-events is the complete validation prediction set.
        options = make_risk_options(holdout_scored, validation_all)
        frontier = policy_frontier(options, holdout_days)
        model_policies: dict[str, dict] = {}
        for frontier_name, (policy, count, failures) in frontier.items():
            if policy:
                selected_holdout = apply_risk_policy(holdout_scored, policy)
                selected_oos = apply_risk_policy(oos_scored, policy)
                holdout_stats = stats_for_policy(selected_holdout, validation_all, holdout_days)
                oos_stats = stats_for_policy(selected_oos, oos, oos_days)
            else:
                selected_holdout = holdout_scored.iloc[0:0].copy()
                selected_oos = oos_scored.iloc[0:0].copy()
                holdout_stats = stats_for_policy(selected_holdout, validation_all, holdout_days)
                oos_stats = stats_for_policy(selected_oos, oos, oos_days)
            row = {
                "model": model_name,
                "frontier": frontier_name,
                "policy_validation_signals_per_day": count / max(holdout_days, 1),
                "policy_validation_failures": failures,
                **{f"holdout_{key}": value for key, value in holdout_stats.items()},
                **{f"oos_{key}": value for key, value in oos_stats.items()},
                **train_meta,
            }
            rows.append(row)
            model_policies[frontier_name] = {f"{s}_{h}": float(t) for (s, h), t in policy.items()}
        policies[model_name] = model_policies
        print(json.dumps({"model": model_name, "frontier": rows[-3:]}, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "risk_meta_frontier_v11.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v11.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "primary_model": PRIMARY_MODEL,
        "primary_policy": {f"{s}_{h}": float(t) for (s, h), t in primary_policy.items()},
        "primary_policy_meta": primary_meta,
        "risk_training_start": HISTORICAL_START.isoformat(),
        "risk_training_end": holdout_start.isoformat(),
        "holdout_start": holdout_start.isoformat(),
        "validation_end": split.validation_end.isoformat(),
        "oos_start": split.validation_end.isoformat(),
        "max_total_attempts": MAX_ATTEMPTS,
        "target_per_day": TARGET_PER_DAY,
        "buffer_per_day": BUFFER_PER_DAY,
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v11.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")

    report = [
        "# 嵌套时间验证风险模型 V11",
        "",
        "主模型使用早期 validation 选择分组信号阈值；风险模型只使用 holdout 之前已完成五笔窗口的样本；风险阈值只在 validation 后14天选择，最后冻结到 OOS。最多5次总尝试 = 初始1次 + 最多4次补仓。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "V11 的目的不是把 holdout 零失败直接当作实盘保证，而是检验更长风险训练窗口和分组风险阈值能否改善跨阶段表现。",
    ]
    (RESULTS_DIR / "REPORT_V11.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
