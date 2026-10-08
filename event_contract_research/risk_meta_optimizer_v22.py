#!/usr/bin/env python3
"""V22: nested meta-model for the probability of five consecutive failures.

The primary classifier predicts the next event direction.  This pass creates
historical out-of-sample primary predictions, labels whether the following
five fixed-direction outcomes would all be wrong, and trains a second model
to reject high-risk entries.  The risk model is trained before the validation
holdout; risk thresholds are selected on that holdout and then frozen for OOS.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v22"
PRIMARY_MODEL = "lgbm_group"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
HISTORICAL_START = pd.Timestamp("2026-04-01T00:00:00Z")
FOLD_DAYS = 14
HOLDOUT_DAYS = 14
P_FLOORS = (0.50, 0.55, 0.60)


def walk_forward_predictions(
    events: pd.DataFrame,
    split: base.Split,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    frames = []
    cursor = start
    while cursor < end:
        fold_end = min(cursor + pd.Timedelta(days=FOLD_DAYS), end)
        frames.append(
            v21.predict_window(
                events,
                split,
                PRIMARY_MODEL,
                train_cutoff=cursor,
                eval_start=cursor,
                eval_end=fold_end,
            )
        )
        cursor = fold_end
    if not frames:
        raise RuntimeError("no historical primary folds")
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ).reset_index(drop=True)


def add_failure_target(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Label all-five-wrong for the prediction's fixed initial direction."""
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
            window = labels[position : position + MAX_ATTEMPTS]
            output.loc[row_index, "campaign_failure_5"] = int(
                np.all(window != int(row["predicted_label"]))
            )
            output.loc[row_index, "campaign_target_complete"] = 1
    output["target_end"] = output["event_time"] + pd.to_timedelta(
        output["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    return output


def add_prior_state(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Join state based only on outcomes whose bars ended before the signal."""
    state_frames = []
    for (symbol, horizon), frame in events.groupby(
        ["symbol", "horizon_minutes"], sort=False
    ):
        ordered = frame.sort_values("event_time").copy()
        state = ordered[["event_time", "symbol", "horizon_minutes"]].copy()
        prior_label = ordered["label"].shift(1)
        prior_return = ordered["future_return"].shift(1)
        for period in [3, 5, 8, 12, 20]:
            state[f"risk_prior_label_rate_{period}"] = prior_label.rolling(
                period, min_periods=period
            ).mean().to_numpy()
            state[f"risk_prior_return_mean_{period}"] = prior_return.rolling(
                period, min_periods=period
            ).mean().to_numpy()
            state[f"risk_prior_return_std_{period}"] = prior_return.rolling(
                period, min_periods=period
            ).std(ddof=0).to_numpy()
            state[f"risk_prior_abs_return_mean_{period}"] = prior_return.abs().rolling(
                period, min_periods=period
            ).mean().to_numpy()
        state_frames.append(state)
    state = pd.concat(state_frames, ignore_index=True)
    keys = ["event_time", "symbol", "horizon_minutes"]
    return predictions.merge(state, on=keys, how="left", validate="many_to_one")


RISK_STATE_COLUMNS = [
    f"risk_prior_{kind}_{period}"
    for period in [3, 5, 8, 12, 20]
    for kind in ["label_rate", "return_mean", "return_std", "abs_return_mean"]
]
RISK_FEATURE_COLUMNS = list(dict.fromkeys(
    list(v21.FEATURE_COLUMNS)
    + ["p_up", "p_correct", "predicted_label", "horizon_minutes", "p_margin"]
    + RISK_STATE_COLUMNS
))


def risk_features(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["p_margin"] = 2.0 * output["p_correct"].astype(float) - 1.0
    for column in RISK_FEATURE_COLUMNS:
        if column not in output:
            output[column] = np.nan
    return output[RISK_FEATURE_COLUMNS]


def make_risk_estimator() -> Pipeline:
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "classifier",
                LGBMClassifier(
                    objective="binary",
                    n_estimators=140,
                    learning_rate=0.035,
                    num_leaves=7,
                    min_child_samples=50,
                    subsample=0.9,
                    colsample_bytree=0.85,
                    reg_alpha=0.20,
                    reg_lambda=4.0,
                    random_state=22,
                    n_jobs=1,
                    verbosity=-1,
                ),
            ),
        ]
    )


def fit_and_score_risk(
    train: pd.DataFrame,
    frames: list[pd.DataFrame],
    *,
    retrain_with_extra: pd.DataFrame | None = None,
) -> tuple[list[pd.DataFrame], dict]:
    train = train[
        train["campaign_target_complete"].eq(1)
        & train["campaign_failure_5"].notna()
    ].copy()
    fit_frame = train
    if retrain_with_extra is not None:
        extra = retrain_with_extra[
            retrain_with_extra["campaign_target_complete"].eq(1)
            & retrain_with_extra["campaign_failure_5"].notna()
        ].copy()
        fit_frame = pd.concat([train, extra], ignore_index=True)
    y = fit_frame["campaign_failure_5"].astype(int)
    if y.nunique() < 2 or y.sum() < 3:
        raise RuntimeError("risk target has insufficient positive examples")
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weight = min(20.0, negative / positive)
    sample_weight = np.where(y.to_numpy() == 1, weight, 1.0)

    models = {}
    for key, group in fit_frame.groupby(["symbol", "horizon_minutes"], sort=True):
        if group["campaign_failure_5"].nunique() < 2 or group["campaign_failure_5"].sum() < 2:
            continue
        model = make_risk_estimator()
        group_y = group["campaign_failure_5"].astype(int)
        group_weight = min(
            20.0,
            max(len(group) - int(group_y.sum()), 1) / max(int(group_y.sum()), 1),
        )
        model.fit(
            risk_features(group),
            group_y,
            classifier__sample_weight=np.where(group_y.to_numpy() == 1, group_weight, 1.0),
        )
        models[key] = model
    global_model = make_risk_estimator()
    global_model.fit(risk_features(fit_frame), y, classifier__sample_weight=sample_weight)

    scored = []
    for frame in frames:
        output = frame.copy()
        output["risk_fail_prob"] = np.nan
        for key, group in output.groupby(["symbol", "horizon_minutes"], sort=False):
            model = models.get(key, global_model)
            output.loc[group.index, "risk_fail_prob"] = model.predict_proba(
                risk_features(group)
            )[:, 1]
        scored.append(output)
    return scored, {
        "risk_train_rows": int(len(fit_frame)),
        "risk_train_failures": int(y.sum()),
        "risk_train_failure_rate": float(y.mean()),
        "risk_positive_weight": float(weight),
    }


def risk_threshold_candidates(group: pd.DataFrame) -> list[float]:
    values = group["risk_fail_prob"].dropna().to_numpy(dtype=float)
    if values.size == 0:
        return [-np.inf, np.inf]
    fixed = [0.005, 0.01, 0.015, 0.02, 0.03, 0.04, 0.05, 0.075, 0.10, 0.15, 0.20, 0.30, 0.50]
    quantiles = [float(np.quantile(values, q)) for q in np.linspace(0.0, 1.0, 21)]
    return sorted(set([-np.inf, np.inf, *fixed, *quantiles]))


def make_risk_options(
    frame: pd.DataFrame,
    all_events: pd.DataFrame,
    p_floor: float,
) -> dict[tuple[str, int], list[dict]]:
    options = {}
    recovery = v3.make_recovery_rows_limit(frame, all_events)
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = key
        group_recovery = recovery[
            recovery["symbol"].eq(symbol) & recovery["horizon_minutes"].eq(horizon)
        ]
        rows = []
        for threshold in risk_threshold_candidates(group):
            selected = group[
                group["p_correct"].ge(p_floor)
                & group["risk_fail_prob"].le(threshold)
            ]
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
                    "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
                }
            )
        options[key] = rows
    return options


def apply_risk_policy(
    frame: pd.DataFrame,
    policy: dict[tuple[str, int], float],
    p_floor: float,
) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        threshold = policy.get(key, -np.inf)
        pieces.append(
            group[
                group["p_correct"].ge(p_floor)
                & group["risk_fail_prob"].le(threshold)
            ]
        )
    if not pieces:
        return frame.iloc[0:0].copy()
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def stats_for_policy(frame: pd.DataFrame, all_events: pd.DataFrame, days: int) -> dict:
    recovery = v3.make_recovery_rows_limit(frame, all_events)
    complete = recovery[recovery["recovery_window_complete"].eq(1)].copy()
    first = v3.v2.first_stats(frame, days)
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(frame)),
        "signals_per_day": float(len(frame) / max(days, 1)),
        "first_accuracy": float(first["accuracy"]),
        "first_pnl": float(first["pnl"]),
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v21.build_dataset_v21()
    split = base.make_split(events)
    holdout_start = split.validation_end - pd.Timedelta(days=HOLDOUT_DAYS)
    holdout_days = (split.validation_end.normalize() - holdout_start.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    print(json.dumps({"status": "primary_validation_oos"}), flush=True)
    validation = v21.predict_window(
        events, split, PRIMARY_MODEL, train_cutoff=split.train_end,
        eval_start=split.train_end, eval_end=split.validation_end,
    )
    oos = v21.predict_window(
        events, split, PRIMARY_MODEL, train_cutoff=split.validation_end,
        eval_start=split.validation_end, eval_end=None,
    )
    validation, oos = v3.v2.add_buckets(validation, oos)
    validation = add_prior_state(validation, events)
    oos = add_prior_state(oos, events)

    print(json.dumps({"status": "historical_primary", "start": HISTORICAL_START.isoformat(), "end": holdout_start.isoformat()}), flush=True)
    historical = walk_forward_predictions(events, split, HISTORICAL_START, holdout_start)
    historical = add_prior_state(historical, events)
    historical = add_failure_target(historical, events)
    historical = historical[historical["target_end"] <= holdout_start].copy()

    validation = add_failure_target(validation, events)
    oos = add_failure_target(oos, events)
    holdout = validation[
        (validation["event_time"] >= holdout_start)
        & (validation["target_end"] <= split.validation_end)
    ].copy()
    # Risk fitting is done before the holdout.  This scored model is the
    # conservative frozen variant; all holdout outcomes are used only to pick
    # risk thresholds.
    print(json.dumps({"status": "fit_risk", "scope": "pre_holdout"}), flush=True)
    scored_holdout_list, train_meta = fit_and_score_risk(historical, [holdout, oos])
    scored_holdout, scored_oos = scored_holdout_list

    rows = []
    policies = {}
    for p_floor in P_FLOORS:
        options = make_risk_options(scored_holdout, holdout, p_floor)
        target_count = int(np.ceil(TARGET_PER_DAY * holdout_days))
        # Avoid changing feasibility_v6's global threshold convention: its
        # exact DP is imported directly and is agnostic to threshold meaning.
        import feasibility_v6 as v6
        count, failures, pnl, policy = v6.combine_min_failures(options, target_count)
        zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
        for frontier, selected_policy, selected_count, selected_failures in [
            ("target40", policy, count, failures),
            ("zero_failure", zero_policy, zero_count, 0),
        ]:
            if selected_policy:
                selected_holdout = apply_risk_policy(scored_holdout, selected_policy, p_floor)
                selected_oos = apply_risk_policy(scored_oos, selected_policy, p_floor)
            else:
                selected_holdout = scored_holdout.iloc[0:0].copy()
                selected_oos = scored_oos.iloc[0:0].copy()
            holdout_stats = stats_for_policy(selected_holdout, holdout, holdout_days)
            oos_stats = stats_for_policy(selected_oos, oos, oos_days)
            row = {
                "model": f"v22_{PRIMARY_MODEL}",
                "p_floor": p_floor,
                "frontier": frontier,
                "policy_holdout_signals_per_day": selected_count / max(holdout_days, 1),
                "policy_holdout_failures": selected_failures,
                **{f"holdout_{key}": value for key, value in holdout_stats.items()},
                **{f"oos_{key}": value for key, value in oos_stats.items()},
                **train_meta,
            }
            rows.append(row)
            policy_key = f"p{p_floor:.2f}_{frontier}"
            policies[policy_key] = {
                "p_floor": p_floor,
                "risk_thresholds": {f"{s}_{h}": float(t) for (s, h), t in selected_policy.items()},
                "holdout": holdout_stats,
                "oos": oos_stats,
            }
            if frontier == "target40":
                audit = selected_oos.copy()
                audit.insert(0, "policy", policy_key)
                audit.to_csv(
                    RESULTS_DIR / f"signal_audit_{policy_key}_v22.csv",
                    index=False,
                    encoding="utf-8-sig",
                )
            print(json.dumps({"policy": policy_key, "row": row}, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "risk_meta_feasibility_v22.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v22.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v22.json").write_text(
        json.dumps(
            {
                "primary_model": PRIMARY_MODEL,
                "historical_start": HISTORICAL_START.isoformat(),
                "holdout_start": holdout_start.isoformat(),
                "validation_end": split.validation_end.isoformat(),
                "max_total_attempts": MAX_ATTEMPTS,
                "p_floors": list(P_FLOORS),
                "risk_feature_count": len(RISK_FEATURE_COLUMNS),
                "selection_set": "holdout only after pre-holdout risk fit",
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
        "# 五笔全错风险元模型 V22",
        "",
        "主模型只预测下一周期方向；风险模型用更早的walk-forward主模型预测生成‘未来5笔全错’标签，并在holdout上选择风险阈值。OOS只使用冻结后的风险规则。严格口径为初始1次+最多4次补仓，共5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号风险评分保存在signal_audit_*_v22.csv。",
    ]
    (RESULTS_DIR / "REPORT_V22.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
