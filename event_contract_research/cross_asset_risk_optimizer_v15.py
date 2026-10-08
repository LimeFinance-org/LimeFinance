#!/usr/bin/env python3
"""V15: add cross-asset state to the nested V11 campaign-risk model."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import risk_meta_optimizer_v11 as v11  # noqa: E402


base = v11.base
v3 = v11.v3
v6 = v11.v6
RESULTS_DIR = MODULE_DIR / "results_v15"
PRIMARY_MODEL = v11.PRIMARY_MODEL
MAX_ATTEMPTS = v11.MAX_ATTEMPTS
HISTORICAL_START = v11.HISTORICAL_START
HOLDOUT_DAYS = v11.HOLDOUT_DAYS
TARGET_PER_DAY = v11.TARGET_PER_DAY
BUFFER_PER_DAY = v11.BUFFER_PER_DAY

CROSS_COLUMNS = [
    "other_p_up",
    "other_p_correct",
    "other_predicted_label",
    "cross_p_up_diff",
    "cross_model_agree",
    "other_ret_1",
    "other_ret_3",
    "other_return_vol_12",
    "other_body",
    "other_prior_label_rate_3",
    "other_prior_label_rate_5",
    "other_prior_label_rate_8",
    "other_prior_return_mean_3",
    "other_prior_return_mean_5",
    "other_prior_return_mean_8",
]


def cross_features(
    frame: pd.DataFrame,
    reference_predictions: pd.DataFrame,
    events: pd.DataFrame,
) -> pd.DataFrame:
    """Add same-time other-symbol and prior other-symbol state features."""
    output = frame.copy()
    for column in CROSS_COLUMNS:
        output[column] = np.nan

    reference_map = {
        (row.event_time, int(row.horizon_minutes), row.symbol): row
        for row in reference_predictions.itertuples()
    }
    event_groups = {
        key: group.sort_values("event_time").reset_index(drop=True)
        for key, group in events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    event_positions = {
        key: {timestamp: i for i, timestamp in enumerate(group["event_time"])}
        for key, group in event_groups.items()
    }
    for index, row in output.iterrows():
        symbol = str(row["symbol"])
        other_symbol = "ETHUSDT" if symbol == "BTCUSDT" else "BTCUSDT"
        horizon = int(row["horizon_minutes"])
        other = reference_map.get((row["event_time"], horizon, other_symbol))
        if other is not None:
            output.loc[index, "other_p_up"] = float(other.p_up)
            output.loc[index, "other_p_correct"] = float(other.p_correct)
            output.loc[index, "other_predicted_label"] = float(other.predicted_label)
            output.loc[index, "cross_p_up_diff"] = float(row["p_up"] - other.p_up)
            output.loc[index, "cross_model_agree"] = float(int(row["predicted_label"]) == int(other.predicted_label))
        other_events = event_groups[(other_symbol, horizon)]
        position = event_positions[(other_symbol, horizon)].get(row["event_time"])
        if position is None or position == 0:
            continue
        prior = other_events.iloc[:position]
        for lookback in [3, 5, 8]:
            window = prior.tail(lookback)
            returns = window["future_return"].astype(float)
            output.loc[index, f"other_prior_label_rate_{lookback}"] = float(window["label"].mean())
            output.loc[index, f"other_prior_return_mean_{lookback}"] = float(returns.mean())
        current_other = other_events.iloc[position]
        for column in ["ret_1", "ret_3", "return_vol_12", "body"]:
            output.loc[index, f"other_{column}"] = float(current_other[column])
    return output


def risk_features_cross(frame: pd.DataFrame) -> pd.DataFrame:
    result = v11._ORIGINAL_RISK_FEATURES(frame)
    extras = frame.copy()
    for column in CROSS_COLUMNS:
        if column not in extras:
            extras[column] = np.nan
    return pd.concat([result, extras[CROSS_COLUMNS]], axis=1)


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    holdout_start = split.validation_end - pd.Timedelta(days=HOLDOUT_DAYS)
    pre_holdout_days = (holdout_start.normalize() - split.train_end.normalize()).days + 1
    holdout_days = (split.validation_end.normalize() - holdout_start.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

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

    historical = v11.walk_forward_predictions(events, split, PRIMARY_MODEL, HISTORICAL_START, holdout_start)
    historical = v11.add_richer_historical_state(historical, events)
    historical = v11.add_failure_target(historical, events)
    historical["target_end"] = historical["event_time"] + pd.to_timedelta(
        historical["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    historical = historical[historical["target_end"] <= holdout_start].copy()

    historical = cross_features(historical, historical, events)
    validation_holdout = cross_features(validation_holdout, validation, events)
    oos_selected = cross_features(oos_selected, oos, events)
    validation_all = validation[validation["event_time"] >= split.train_end].copy()
    validation_all = cross_features(validation_all, validation, events)

    v11._ORIGINAL_RISK_FEATURES = v11.risk_features
    v11.risk_features = risk_features_cross
    specs = [
        ("risk_histgb_global", "histgb", False),
        ("risk_lgbm_global", "lgbm", False),
        ("risk_histgb_group", "histgb", True),
        ("risk_lgbm_group", "lgbm", True),
    ]
    rows = []
    policies = {}
    for model_name, kind, grouped in specs:
        print(json.dumps({"status": "fit_risk", "model": model_name}, ensure_ascii=False), flush=True)
        scored, train_meta = v11.fit_and_score_risk(
            kind, grouped, historical, [validation_holdout, oos_selected]
        )
        holdout_scored, oos_scored = scored
        options = v11.make_risk_options(holdout_scored, validation_all)
        frontier = v11.policy_frontier(options, holdout_days)
        model_policies = {}
        for frontier_name, (policy, count, failures) in frontier.items():
            holdout_selected_scored = v11.apply_risk_policy(holdout_scored, policy)
            oos_selected_scored = v11.apply_risk_policy(oos_scored, policy)
            holdout_stats = v11.stats_for_policy(holdout_selected_scored, validation_all, holdout_days)
            oos_stats = v11.stats_for_policy(oos_selected_scored, oos, oos_days)
            rows.append(
                {
                    "model": model_name,
                    "frontier": frontier_name,
                    "policy_validation_signals_per_day": count / max(holdout_days, 1),
                    "policy_validation_failures": failures,
                    **{f"holdout_{key}": value for key, value in holdout_stats.items()},
                    **{f"oos_{key}": value for key, value in oos_stats.items()},
                    **train_meta,
                }
            )
            model_policies[frontier_name] = {f"{s}_{h}": float(t) for (s, h), t in policy.items()}
        policies[model_name] = model_policies
        print(json.dumps({"model": model_name, "status": "done"}, ensure_ascii=False), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "cross_asset_risk_frontier_v15.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v15.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "primary_model": PRIMARY_MODEL,
        "primary_policy": {f"{s}_{h}": float(t) for (s, h), t in primary_policy.items()},
        "primary_policy_meta": primary_meta,
        "cross_columns": CROSS_COLUMNS,
        "max_total_attempts": MAX_ATTEMPTS,
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v15.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# BTC/ETH 跨资产风险模型 V15",
        "",
        "在V11嵌套风险模型上增加另一种币同周期的当前模型输出、价格状态和已结算历史状态；所有特征在初始信号时可获得。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "阈值只在验证期后14天选择，OOS 仅用于冻结策略检验。",
    ]
    (RESULTS_DIR / "REPORT_V15.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
