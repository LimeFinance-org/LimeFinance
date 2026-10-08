#!/usr/bin/env python3
"""V16: periodically retrain campaign-risk filters using only matured OOS labels."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import cross_asset_risk_optimizer_v15 as v15  # noqa: E402
import risk_meta_optimizer_v11 as v11  # noqa: E402


base = v11.base
v3 = v11.v3
v6 = v11.v6
RESULTS_DIR = MODULE_DIR / "results_v16"
PRIMARY_MODEL = v11.PRIMARY_MODEL
MAX_ATTEMPTS = v11.MAX_ATTEMPTS
HISTORICAL_START = v11.HISTORICAL_START
HOLDOUT_DAYS = v11.HOLDOUT_DAYS
UPDATE_DAYS = 7


def fit_online_models(kind: str, grouped: bool, train: pd.DataFrame):
    train = train[train["campaign_target_complete"].eq(1)].dropna(subset=["campaign_failure_5"]).copy()
    if train.empty or train["campaign_failure_5"].nunique() < 2:
        return {}, None
    x_train = v11.risk_features(train)
    y_train = train["campaign_failure_5"].astype(int)
    positive = max(int(y_train.sum()), 1)
    negative = max(len(y_train) - positive, 1)
    weights = np.where(y_train.to_numpy() == 1, min(25.0, negative / positive), 1.0)
    global_model = v11.make_risk_estimator(kind)
    global_model.fit(x_train, y_train, classifier__sample_weight=weights)
    models = {}
    if grouped:
        for key, group in train.groupby(["symbol", "horizon_minutes"], sort=True):
            target = group["campaign_failure_5"].astype(int)
            if target.nunique() < 2 or len(group) < 100:
                continue
            positive_group = max(int(target.sum()), 1)
            negative_group = max(len(group) - positive_group, 1)
            model = v11.make_risk_estimator(kind)
            model.fit(
                v11.risk_features(group),
                target,
                classifier__sample_weight=np.where(
                    target.to_numpy() == 1,
                    min(25.0, negative_group / positive_group),
                    1.0,
                ),
            )
            models[key] = model
    return models, global_model


def score_online(frame: pd.DataFrame, models: dict, global_model, grouped: bool) -> pd.DataFrame:
    output = frame.copy()
    output["risk_fail_prob"] = np.nan
    if global_model is None:
        output["risk_fail_prob"] = 0.5
        return output
    if grouped:
        for key, group in output.groupby(["symbol", "horizon_minutes"], sort=False):
            model = models.get(key, global_model)
            output.loc[group.index, "risk_fail_prob"] = model.predict_proba(v11.risk_features(group))[:, 1]
    else:
        output["risk_fail_prob"] = global_model.predict_proba(v11.risk_features(output))[:, 1]
    return output


def apply_fraction_policy(frame: pd.DataFrame, keep_fractions: dict[tuple[str, int], float]) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        fraction = float(np.clip(keep_fractions.get(key, 1.0), 0.0, 1.0))
        if fraction >= 1.0:
            pieces.append(group)
        elif fraction <= 0.0 or group.empty:
            continue
        else:
            threshold = float(group["risk_fail_prob"].quantile(fraction, interpolation="higher"))
            pieces.append(group[group["risk_fail_prob"] <= threshold])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def recovery_stats(selected: pd.DataFrame, all_events: pd.DataFrame, days: int) -> dict:
    recovery = v3.make_recovery_rows_limit(selected, all_events)
    complete = recovery[recovery["recovery_window_complete"].eq(1)]
    first = v3.v2.first_stats(selected, days)
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(selected)),
        "signals_per_day": len(selected) / max(days, 1),
        "first_accuracy": first["accuracy"],
        "first_pnl": first["pnl"],
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    # Keep the V15 cross-asset risk features in the online model as well.
    v11._ORIGINAL_RISK_FEATURES = v11.risk_features
    v11.risk_features = v15.risk_features_cross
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
    historical = v15.cross_features(historical, historical, events)

    validation_all = validation[validation["event_time"] >= split.train_end].copy()
    validation_all = v11.add_richer_historical_state(validation_all, events)
    validation_all = v11.add_failure_target(validation_all, events)
    validation_all["target_end"] = validation_all["event_time"] + pd.to_timedelta(
        validation_all["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    validation_all = v15.cross_features(validation_all, validation, events)
    oos_all = oos.copy()
    oos_all = v11.add_richer_historical_state(oos_all, events)
    oos_all = v11.add_failure_target(oos_all, events)
    oos_all["target_end"] = oos_all["event_time"] + pd.to_timedelta(
        oos_all["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    oos_all = v15.cross_features(oos_all, oos, events)

    # Fit a frozen pre-holdout model only to select the holdout risk fractions.
    frozen_train = historical.copy()
    holdout_scored = validation_holdout.copy()
    model_specs = [("risk_lgbm_group", "lgbm", True)]
    rows = []
    policies = {}
    pre_oos_train_pool = pd.concat(
        [historical, validation_all[validation_all["event_time"] >= holdout_start]],
        ignore_index=True,
    )
    for model_name, kind, grouped in model_specs:
        print(json.dumps({"status": "select_holdout_fraction", "model": model_name}, ensure_ascii=False), flush=True)
        scored, train_meta = v11.fit_and_score_risk(kind, grouped, frozen_train, [holdout_scored, oos_selected])
        frozen_holdout, _ = scored
        options = v11.make_risk_options(frozen_holdout, validation_all)
        frontier = v11.policy_frontier(options, holdout_days)

        # The online model scores are independent of the eventual keep
        # fraction.  Compute this rolling path once, then reuse it for all
        # three frontier policies.
        scored_chunks = []
        cursor = split.validation_end
        update_step = pd.Timedelta(days=UPDATE_DAYS)
        while cursor < events["event_time"].max():
            next_cursor = min(cursor + update_step, events["event_time"].max() + pd.Timedelta(minutes=1))
            train_pool = pre_oos_train_pool[
                (pre_oos_train_pool["target_end"] <= cursor)
                & (pre_oos_train_pool["event_time"] < cursor)
            ].copy()
            past_oos = oos_all[(oos_all["target_end"] <= cursor) & (oos_all["event_time"] < cursor)]
            train_pool = pd.concat([train_pool, past_oos], ignore_index=True)
            models, global_model = fit_online_models(kind, grouped, train_pool)
            block = oos_selected[
                (oos_selected["event_time"] >= cursor)
                & (oos_selected["event_time"] < next_cursor)
            ].copy()
            if not block.empty:
                block = v15.cross_features(block, oos, events)
                scored_chunks.append(score_online(block, models, global_model, grouped))
            cursor = next_cursor
        online_scored = pd.concat(scored_chunks, ignore_index=True) if scored_chunks else oos_selected.iloc[0:0].copy()

        for frontier_name, (threshold_policy, count, failures) in frontier.items():
            selected_holdout = v11.apply_risk_policy(frozen_holdout, threshold_policy)
            keep_fractions = {}
            for key, group in frozen_holdout.groupby(["symbol", "horizon_minutes"], sort=True):
                chosen = selected_holdout[
                    selected_holdout["symbol"].eq(key[0])
                    & selected_holdout["horizon_minutes"].eq(key[1])
                ]
                keep_fractions[key] = len(chosen) / max(len(group), 1)
            selected_oos = apply_fraction_policy(online_scored, keep_fractions)
            selected_holdout_frozen = selected_holdout
            holdout_stats = recovery_stats(selected_holdout_frozen, validation_all, holdout_days)
            oos_stats = recovery_stats(selected_oos, oos, oos_days)
            rows.append(
                {
                    "model": model_name,
                    "frontier": frontier_name,
                    "holdout_policy_signals_per_day": count / max(holdout_days, 1),
                    "holdout_policy_failures": failures,
                    **{f"holdout_{key}": value for key, value in holdout_stats.items()},
                    **{f"oos_{key}": value for key, value in oos_stats.items()},
                    "update_days": UPDATE_DAYS,
                    **train_meta,
                }
            )
            policies[f"{model_name}__{frontier_name}"] = {
                "keep_fractions": {f"{s}_{h}": float(q) for (s, h), q in keep_fractions.items()},
            }
            print(json.dumps(rows[-1], ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "online_risk_frontier_v16.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v16.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "primary_model": PRIMARY_MODEL,
        "primary_policy": {f"{s}_{h}": float(t) for (s, h), t in primary_policy.items()},
        "primary_policy_meta": primary_meta,
        "update_days": UPDATE_DAYS,
        "max_total_attempts": MAX_ATTEMPTS,
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v16.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 在线滚动风险模型 V16",
        "",
        "风险阈值/保留比例只在 validation 后14天冻结；OOS 每3天仅使用已经完成五笔窗口的历史标签重训风险模型，再评分下一段信号。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V16.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
