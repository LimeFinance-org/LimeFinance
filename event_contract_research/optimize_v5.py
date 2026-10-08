#!/usr/bin/env python3
"""V5: train a no-lookahead classifier for five-attempt campaign failure.

The V3 primary model and thresholds remain the base policy.  A secondary
model learns from historical, already-completed five-attempt windows and
filters signals with high predicted probability of all-five-wrong failure.
The risk threshold is selected on validation only and then frozen for OOS.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
ROOT = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import optimize_v4 as v4  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v5"
PRIMARY_MODEL = "histgb_pooled"
MAX_ATTEMPTS = 5
# Use a development buffer above the hard 40/day requirement so the frozen
# policy is less likely to fall below 40/day in the OOS regime.
MIN_SIGNALS_PER_DAY = 50.0


def add_failure_target(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Label whether the next five same-group outcomes all oppose the signal."""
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


def risk_features(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    for column in ["horizon_minutes", "symbol_is_eth", "p_up", "p_correct", "predicted_label"]:
        if column not in output:
            output[column] = 0.0
    state_columns = [
        "prior_wrong_run",
        "prior_wrong_count_3",
        "prior_wrong_rate_3",
        "prior_wrong_count_5",
        "prior_wrong_rate_5",
        "prior_wrong_count_8",
        "prior_wrong_rate_8",
    ]
    for column in state_columns:
        if column not in output:
            output[column] = 0.0
    columns = list(dict.fromkeys(list(base.FEATURE_COLUMNS) + [
        "horizon_minutes",
        "symbol_is_eth",
        "p_up",
        "p_correct",
        "predicted_label",
    ] + state_columns))
    return output[columns]


def fit_risk_model(model_name: str):
    if model_name == "risk_logistic":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(C=0.05, max_iter=600, class_weight="balanced", random_state=7),
                ),
            ]
        )
    if model_name == "risk_histgb":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=160,
                        learning_rate=0.035,
                        max_leaf_nodes=7,
                        min_samples_leaf=80,
                        l2_regularization=3.0,
                        random_state=7,
                    ),
                ),
            ]
        )
    raise ValueError(model_name)


def train_and_score(
    model_name: str,
    train_frame: pd.DataFrame,
    validation: pd.DataFrame,
    oos: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    train = train_frame[train_frame["campaign_target_complete"].eq(1)].copy()
    train = train.dropna(subset=["campaign_failure_5"])
    if train["campaign_failure_5"].nunique() < 2:
        raise RuntimeError(f"risk target has fewer than two classes for {model_name}")
    model = fit_risk_model(model_name)
    x_train = risk_features(train)
    y_train = train["campaign_failure_5"].astype(int)
    positive = max(int(y_train.sum()), 1)
    negative = max(len(y_train) - positive, 1)
    pos_weight = min(20.0, negative / positive)
    weights = np.where(y_train.to_numpy() == 1, pos_weight, 1.0)
    model.fit(x_train, y_train, classifier__sample_weight=weights)

    validation = v4.add_historical_state(validation, events_global)
    oos = v4.add_historical_state(oos, events_global)
    validation = validation.copy()
    oos = oos.copy()
    validation["risk_fail_prob"] = model.predict_proba(risk_features(validation))[:, 1]
    oos["risk_fail_prob"] = model.predict_proba(risk_features(oos))[:, 1]
    return validation, oos, {"train_rows": len(train), "train_fail_rate": float(y_train.mean())}


def thresholds(validation_selected: pd.DataFrame) -> list[float]:
    values = validation_selected["risk_fail_prob"].dropna().to_numpy()
    if values.size == 0:
        return [float("inf")]
    fixed = [float(value) for value in np.round(np.arange(0.300, 0.501, 0.005), 3)]
    quantiles = [
        float(np.quantile(values, q))
        for q in [0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 0.98]
    ]
    candidates = [float("inf"), *fixed, *quantiles]
    return sorted(set(candidates))


def score_threshold(
    threshold: float,
    frame: pd.DataFrame,
    recovery_rows: pd.DataFrame,
    days: int,
    model_name: str,
) -> dict:
    selected = frame[frame["risk_fail_prob"] <= threshold].copy()
    ids = set(selected["event_time"].tolist())
    complete = recovery_rows[
        recovery_rows["event_time"].isin(ids)
        & recovery_rows["recovery_window_complete"].eq(1)
    ].copy()
    first = v4.first_stats(selected)
    failed = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    success = (
        float(complete["campaign_success_within_5_total_attempts"].mean())
        if not complete.empty
        else np.nan
    )
    return {
        "risk_model": model_name,
        "risk_threshold": threshold,
        "selected_signals": int(first["signals"]),
        "signals_per_day": float(first["signals"] / max(days, 1)),
        "first_accuracy": float(first["accuracy"]),
        "first_pnl": float(first["pnl"]),
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failed,
        "recovery_accuracy_within_5": success,
        "loss_rate_after_5": 1.0 - success if not np.isnan(success) else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum())
        if not complete.empty
        else 0.0,
    }


def choose(validation_scores: pd.DataFrame) -> pd.Series:
    feasible = validation_scores[validation_scores["signals_per_day"] >= MIN_SIGNALS_PER_DAY].copy()
    if feasible.empty:
        raise RuntimeError("risk filter removed validation capacity below 40/day")
    zero = feasible[feasible["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else feasible
    if zero.empty:
        return pool.sort_values(
            ["failed_campaigns", "loss_rate_after_5", "first_pnl"],
            ascending=[True, True, False],
        ).iloc[0]
    return pool.sort_values(["first_pnl", "selected_signals"], ascending=[False, False]).iloc[0]


def make_fold_predictions(events: pd.DataFrame, split: base.Split) -> pd.DataFrame:
    """Create primary predictions in three historical walk-forward folds."""
    starts = [
        pd.Timestamp("2026-03-15T00:00:00Z"),
        pd.Timestamp("2026-04-15T00:00:00Z"),
        pd.Timestamp("2026-05-15T00:00:00Z"),
    ]
    ends = [starts[1], starts[2], split.train_end]
    frames = []
    for start, end in zip(starts, ends):
        frames.append(
            v3.v2.predict_window(
                events,
                split,
                PRIMARY_MODEL,
                train_cutoff=start,
                eval_start=start,
                eval_end=end,
            )
        )
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    global events_global
    events_global = events
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    validation = v3.v2.predict_window(
        events,
        split,
        PRIMARY_MODEL,
        train_cutoff=split.train_end,
        eval_start=split.train_end,
        eval_end=split.validation_end,
    )
    oos = v3.v2.predict_window(
        events,
        split,
        PRIMARY_MODEL,
        train_cutoff=split.validation_end,
        eval_start=split.validation_end,
        eval_end=None,
    )
    validation, oos = v3.v2.add_buckets(validation, oos)
    policy, policy_meta = v3.v2.choose_group_thresholds(validation, validation_days)
    selected_validation = v3.apply_policy(validation, policy)
    selected_oos = v3.apply_policy(oos, policy)

    # Historical risk training uses only labels whose full five-attempt targets
    # end before the V3 training cutoff.
    historical = make_fold_predictions(events, split)
    historical = v4.add_historical_state(historical, events)
    historical = add_failure_target(historical, events)
    historical["target_end"] = historical["event_time"] + pd.to_timedelta(
        historical["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    historical = historical[
        historical["target_end"] <= split.train_end
    ].copy()

    validation = add_failure_target(validation, events)
    validation = v4.add_historical_state(validation, events)
    oos = v4.add_historical_state(oos, events)

    validation_recovery = v3.make_recovery_rows_limit(selected_validation, validation)
    oos_recovery = v3.make_recovery_rows_limit(selected_oos, oos)

    validation_scores = []
    oos_scores = []
    details = {}
    for risk_model_name in ["risk_logistic", "risk_histgb"]:
        val_scored, oos_scored, train_meta = train_and_score(
            risk_model_name, historical, validation, oos
        )
        val_selected = val_scored[
            val_scored["event_time"].isin(set(selected_validation["event_time"]))
        ].copy()
        oos_selected = oos_scored[
            oos_scored["event_time"].isin(set(selected_oos["event_time"]))
        ].copy()
        for threshold in thresholds(val_selected):
            validation_scores.append(
                {**score_threshold(threshold, val_selected, validation_recovery, validation_days, risk_model_name), **train_meta}
            )
            oos_scores.append(
                {**score_threshold(threshold, oos_selected, oos_recovery, oos_days, risk_model_name), **train_meta}
            )
        details[risk_model_name] = (val_scored, oos_scored)

    validation_scores_frame = pd.DataFrame(validation_scores)
    oos_scores_frame = pd.DataFrame(oos_scores)
    chosen = choose(validation_scores_frame)
    chosen_model = str(chosen["risk_model"])
    chosen_threshold = float(chosen["risk_threshold"])
    val_scored, oos_scored = details[chosen_model]
    selected_validation = val_scored[
        (val_scored["event_time"].isin(set(selected_validation["event_time"])))
        & (val_scored["risk_fail_prob"] <= chosen_threshold)
    ].copy()
    selected_oos = oos_scored[
        (oos_scored["event_time"].isin(set(selected_oos["event_time"])))
        & (oos_scored["risk_fail_prob"] <= chosen_threshold)
    ].copy()
    complete_validation = validation_recovery[
        validation_recovery["event_time"].isin(set(selected_validation["event_time"]))
        & validation_recovery["recovery_window_complete"].eq(1)
    ].copy()
    complete_oos = oos_recovery[
        oos_recovery["event_time"].isin(set(selected_oos["event_time"]))
        & oos_recovery["recovery_window_complete"].eq(1)
    ].copy()

    validation_scores_frame.to_csv(
        RESULTS_DIR / "risk_thresholds_validation_v5.csv", index=False, encoding="utf-8-sig"
    )
    oos_scores_frame.to_csv(
        RESULTS_DIR / "risk_thresholds_oos_v5.csv", index=False, encoding="utf-8-sig"
    )
    selected_oos.to_csv(RESULTS_DIR / "signals_oos_v5.csv", index=False, encoding="utf-8-sig")
    complete_oos.to_csv(
        RESULTS_DIR / "complete_campaigns_oos_v5.csv", index=False, encoding="utf-8-sig"
    )
    selected_validation.to_csv(
        RESULTS_DIR / "signals_validation_v5.csv", index=False, encoding="utf-8-sig"
    )

    groups = v3.group_summary_v3(complete_oos, selected_oos)
    pooled = v3.pooled_summary_v3(complete_oos, selected_oos)
    daily = v3.daily_summary_v3(selected_oos, complete_oos)
    buckets = v3.bucket_summary_v3(complete_oos)
    groups.to_csv(RESULTS_DIR / "oos_summary_by_group_v5.csv", index=False, encoding="utf-8-sig")
    pooled.to_csv(RESULTS_DIR / "oos_summary_v5.csv", index=False, encoding="utf-8-sig")
    daily.to_csv(RESULTS_DIR / "oos_daily_v5.csv", index=False, encoding="utf-8-sig")
    buckets.to_csv(RESULTS_DIR / "oos_probability_bucket_v5.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "primary_model": PRIMARY_MODEL,
        "primary_policy": {f"{symbol}_{horizon}": threshold for (symbol, horizon), threshold in policy.items()},
        "risk_model": chosen_model,
        "risk_threshold": chosen_threshold,
        "selection_set": "validation only",
        "max_total_attempts": MAX_ATTEMPTS,
        "minimum_validation_signals_per_day": MIN_SIGNALS_PER_DAY,
        "historical_risk_rows": len(historical),
        "historical_risk_fail_rate": float(historical["campaign_failure_5"].mean()),
        "validation_start_utc": split.train_end.isoformat(),
        "validation_end_utc": split.validation_end.isoformat(),
        "oos_start_utc": split.validation_end.isoformat(),
        "oos_end_utc": events["event_time"].max().isoformat(),
        "chosen_validation": chosen.to_dict(),
    }
    (RESULTS_DIR / "run_metadata_v5.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )

    oos_choice = oos_scores_frame[
        (oos_scores_frame["risk_model"].eq(chosen_model))
        & (oos_scores_frame["risk_threshold"].eq(chosen_threshold))
    ].iloc[0]
    report = [
        "# BTC/ETH 事件合约优化 V5：五笔全错风险模型",
        "",
        f"主模型：`{PRIMARY_MODEL}`；风险模型：`{chosen_model}`；风险阈值：`{chosen_threshold:.6g}`。",
        "风险模型只使用历史已完成的五笔窗口训练；风险模型和阈值只在 validation 选择，OOS 未参与选择。",
        "最多5次总尝试 = 初始1次 + 最多4次补仓；validation 选择要求日均至少40个信号。",
        "",
        "## Validation 风险阈值比较",
        "",
        validation_scores_frame.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## OOS 对照",
        "",
        oos_scores_frame.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"冻结后的 OOS 失败战役数：{int(oos_choice['failed_campaigns'])}；五笔内成功率：{oos_choice['recovery_accuracy_within_5']:.4f}；日均信号：{oos_choice['signals_per_day']:.2f}。",
        f"OOS 每日最低信号：{daily['selected_signals'].min()}；低于40个的天数：{int(daily['selected_signals_below_40'].sum())}。",
        "",
        groups.to_markdown(index=False, floatfmt=".4f"),
        "",
        buckets.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果 OOS 仍有失败战役，说明仅凭历史特征无法保证未来五笔100%命中；不能把 validation 的结果外推成实盘保证。",
    ]
    (RESULTS_DIR / "REPORT_V5.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "PASS",
                "risk_model": chosen_model,
                "risk_threshold": chosen_threshold,
                "validation_failed_campaigns": int(chosen["failed_campaigns"]),
                "oos_failed_campaigns": int(oos_choice["failed_campaigns"]),
                "oos_recovery_accuracy": float(oos_choice["recovery_accuracy_within_5"]),
                "oos_signals": int(oos_choice["selected_signals"]),
                "oos_signals_per_day": float(oos_choice["signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
