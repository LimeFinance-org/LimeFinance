#!/usr/bin/env python3
"""V39: causal campaign-failure risk ranking on the rolling-start route.

V35/V38 already found the best high-capacity base route in this dataset:
rolling 30m/60m starts, global 5/6 direction agreement, and a pooled
LightGBM direction model.  The remaining OOS failures are rare and clustered,
so V39 trains a secondary model for the event "this candidate's causal
five-attempt route is all wrong".

The risk model is trained only on completed historical walk-forward folds
strictly before the primary training cutoff.  It is then scored on validation
and OOS.  Risk rank/filter settings are selected on validation only.  The OOS
comparison is diagnostic; only the validation-selected policy is executable.

The default route keeps the original candidate pool for retries, so a risk
filter cannot silently manufacture an incomplete five-attempt cycle.  The
optional ``rank_all`` policy also tests risk ordering for retries, while the
strict audit keeps total attempts at 5 (initial + at most 4 topups).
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
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v39"
MAX_ATTEMPTS = 5
BASE_THRESHOLD = 0.60
BASE_MODE = "global_5of6"
BASE_RULE = "model"
TARGET_PER_DAY = 40.0

# The risk score is used to choose the initial candidate.  Keeping a separate
# retry-pool mode lets us test whether risk ordering is useful after a loss,
# without allowing an aggressive filter to make a route incomplete.
RANK_BETAS = (0.0, 0.05, 0.10, 0.20, 0.50, 1.0, 2.0, 5.0, 10.0)
FILTER_FIXED_THRESHOLDS = (0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30, 0.50)


def signal_id(row: pd.Series) -> str:
    return f"{row['symbol']}_{int(row['horizon_minutes'])}_{row['event_time'].isoformat()}"


def candidate_frame(frame: pd.DataFrame, threshold: float = BASE_THRESHOLD) -> pd.DataFrame:
    """Apply the frozen V35 base gate and return the retry candidate pool."""
    eligible = v34.apply_mode(frame, BASE_MODE)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates
    candidates["signal_id"] = candidates.apply(signal_id, axis=1)
    candidates["candidate_rank_at_time"] = candidates.groupby("event_time")["p_correct"].rank(
        method="first", ascending=False, pct=True
    )
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    return candidates


def label_candidate_routes(frame: pd.DataFrame) -> pd.DataFrame:
    """Label every eligible candidate as if it were the initial signal.

    This uses only the historical prediction frame and the already-observed
    labels.  Incomplete routes at the end of a fold are dropped from risk
    training, which avoids treating missing future data as a successful route.
    """
    candidates = candidate_frame(frame)
    if candidates.empty:
        return candidates
    routes = v32.make_routes(candidates, candidates, BASE_RULE)
    routes = routes[routes["route_complete"].eq(1)].copy()
    if routes.empty:
        return candidates.iloc[0:0].copy()
    labels = routes[["signal_id", "campaign_loss_after_5_total_attempts"]].rename(
        columns={"campaign_loss_after_5_total_attempts": "campaign_failure_5"}
    )
    output = candidates.merge(labels, on="signal_id", how="inner", validate="one_to_one")
    output["campaign_failure_5"] = output["campaign_failure_5"].astype(int)
    return output


def temporal_features(frame: pd.DataFrame) -> pd.DataFrame:
    event_time = pd.to_datetime(frame["event_time"], utc=True)
    hour = event_time.dt.hour + event_time.dt.minute / 60.0
    weekday = event_time.dt.dayofweek.astype(float)
    output = pd.DataFrame(index=frame.index)
    output["event_hour_sin"] = np.sin(2.0 * np.pi * hour / 24.0)
    output["event_hour_cos"] = np.cos(2.0 * np.pi * hour / 24.0)
    output["event_weekday_sin"] = np.sin(2.0 * np.pi * weekday / 7.0)
    output["event_weekday_cos"] = np.cos(2.0 * np.pi * weekday / 7.0)
    output["event_minute"] = event_time.dt.minute.astype(float)
    return output


def risk_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Use only causal primary features and same-timestamp model metadata."""
    output = frame.copy()
    if "symbol_is_eth" not in output:
        output["symbol_is_eth"] = output["symbol"].eq("ETHUSDT").astype(float)
    if "symbol_n" not in output or "global_n" not in output:
        output = v34.add_votes(output)
    output["confidence_margin"] = output["p_correct"].astype(float) - 0.5
    output["direction_margin"] = (output["p_up"].astype(float) - 0.5).abs()
    output["candidate_count_at_time"] = output.groupby("event_time")["signal_id"].transform("size")
    output["candidate_rank_at_time"] = output.groupby("event_time")["p_correct"].rank(
        method="first", ascending=False, pct=True
    )
    metadata = [
        "horizon_minutes",
        "symbol_is_eth",
        "p_up",
        "p_correct",
        "predicted_label",
        "symbol_n",
        "symbol_up",
        "symbol_agreement",
        "symbol_consensus",
        "global_n",
        "global_up",
        "global_agreement",
        "global_consensus",
        "confidence_margin",
        "direction_margin",
        "candidate_count_at_time",
        "candidate_rank_at_time",
    ]
    columns = list(dict.fromkeys(list(v21.FEATURE_COLUMNS) + metadata))
    numeric = pd.DataFrame(index=output.index)
    for column in columns:
        numeric[column] = output[column] if column in output else 0.0
    numeric = pd.concat([numeric, temporal_features(output)], axis=1)
    return numeric.replace([np.inf, -np.inf], np.nan)


def make_risk_model(model_name: str):
    if model_name == "risk_logistic":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.03,
                        max_iter=800,
                        class_weight="balanced",
                        random_state=7,
                    ),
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
                        max_iter=180,
                        learning_rate=0.03,
                        max_leaf_nodes=7,
                        min_samples_leaf=60,
                        l2_regularization=5.0,
                        random_state=7,
                    ),
                ),
            ]
        )
    raise ValueError(model_name)


def fit_score_risk(model_name: str, train_frame: pd.DataFrame, validation: pd.DataFrame, oos: pd.DataFrame):
    train = train_frame.dropna(subset=["campaign_failure_5"]).copy()
    if train.empty or train["campaign_failure_5"].nunique() < 2:
        raise RuntimeError(f"risk target has fewer than two classes for {model_name}")
    model = make_risk_model(model_name)
    y = train["campaign_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    pos_weight = min(30.0, negative / positive)
    weights = np.where(y.to_numpy() == 1, pos_weight, 1.0)
    model.fit(risk_features(train), y, classifier__sample_weight=weights)
    validation = validation.copy()
    oos = oos.copy()
    validation["risk_fail_prob"] = model.predict_proba(risk_features(validation))[:, 1]
    oos["risk_fail_prob"] = model.predict_proba(risk_features(oos))[:, 1]
    return validation, oos, {
        "risk_model": model_name,
        "risk_train_rows": int(len(train)),
        "risk_train_failures": int(y.sum()),
        "risk_train_fail_rate": float(y.mean()),
        "risk_feature_count": int(risk_features(train).shape[1]),
    }


def ordered_routes(initials: pd.DataFrame, candidates: pd.DataFrame, order_column: str) -> pd.DataFrame:
    """Build causal routes using a chosen same-time order for retries."""
    if initials.empty or candidates.empty:
        return pd.DataFrame()
    ordered = candidates.sort_values(
        ["event_time", order_column, "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, False, True],
    ).reset_index(drop=True)
    by_time = {timestamp: group.reset_index(drop=True) for timestamp, group in ordered.groupby("event_time", sort=True)}
    times = list(by_time.keys())
    return pd.DataFrame(
        [v32.route_campaign(row, by_time, times, BASE_RULE) for _, row in initials.iterrows()]
    )


def evaluate_scored(frame: pd.DataFrame, score_mode: str, value: float, days: int):
    """Evaluate a risk policy; retries use either the base or ranked pool."""
    # ``main`` scores an already-gated candidate pool.  Reapplying the global
    # 5/6 gate here would count only the surviving subset and collapse the
    # signal rate.  Raw prediction frames (used by ad-hoc callers) still go
    # through candidate_frame once.
    candidates = frame.copy() if "signal_id" in frame.columns else candidate_frame(frame)
    if candidates.empty:
        return {"policy_mode": score_mode, "policy_value": value, **v32.route_stats(pd.DataFrame(), days)}, pd.DataFrame()
    candidates["risk_rank_score"] = candidates["p_correct"].astype(float)
    if score_mode in {"rank_initial_base_retry", "rank_all"}:
        candidates["risk_rank_score"] = candidates["p_correct"] - value * candidates["risk_fail_prob"]
        initials = candidates.sort_values(
            ["event_time", "risk_rank_score", "p_correct", "horizon_minutes", "symbol"],
            ascending=[True, False, False, False, True],
        ).groupby("event_time", sort=False, group_keys=False).head(1)
        if score_mode == "rank_initial_base_retry":
            routes = ordered_routes(initials.reset_index(drop=True), candidates, "p_correct")
        else:
            routes = ordered_routes(initials.reset_index(drop=True), candidates, "risk_rank_score")
    elif score_mode in {"filter_initial_base_retry", "filter_all"}:
        filtered = candidates[candidates["risk_fail_prob"].le(value)].copy()
        initials = filtered.sort_values(
            ["event_time", "p_correct", "horizon_minutes", "symbol"],
            ascending=[True, False, False, True],
        ).groupby("event_time", sort=False, group_keys=False).head(1)
        if score_mode == "filter_initial_base_retry":
            routes = ordered_routes(initials.reset_index(drop=True), candidates, "p_correct")
        else:
            routes = ordered_routes(initials.reset_index(drop=True), filtered, "p_correct")
    else:
        raise ValueError(score_mode)
    stats = {
        "policy_mode": score_mode,
        "policy_value": float(value),
        **v32.route_stats(routes, days),
    }
    return stats, routes


def policy_values(validation: pd.DataFrame) -> list[tuple[str, float]]:
    values: list[tuple[str, float]] = []
    for beta in RANK_BETAS:
        values.append(("rank_initial_base_retry", float(beta)))
        values.append(("rank_all", float(beta)))
    risk = validation["risk_fail_prob"].dropna().to_numpy()
    if risk.size:
        quantiles = np.quantile(risk, [0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 0.98])
        for threshold in [*FILTER_FIXED_THRESHOLDS, *[float(x) for x in quantiles]]:
            values.append(("filter_initial_base_retry", float(threshold)))
            values.append(("filter_all", float(threshold)))
    values.append(("filter_initial_base_retry", float("inf")))
    values.append(("filter_all", float("inf")))
    return list(dict.fromkeys(values))


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_complete_campaigns_per_day", "validation_failures", "validation_recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        [
            "validation_failures",
            "validation_complete_campaigns_per_day",
            "validation_recovery_accuracy",
            "validation_recovery_stake_pnl",
        ],
        ascending=[True, False, False, False],
    ).iloc[0]


def build_historical_predictions(events: pd.DataFrame, split: base.Split) -> pd.DataFrame:
    """Walk-forward primary predictions used only to create risk labels."""
    starts = [
        pd.Timestamp("2026-03-15T00:00:00Z"),
        pd.Timestamp("2026-04-15T00:00:00Z"),
        pd.Timestamp("2026-05-15T00:00:00Z"),
    ]
    ends = [starts[1], starts[2], split.train_end]
    frames = []
    for start, end in zip(starts, ends):
        print(json.dumps({"status": "historical_predict", "start": str(start), "end": str(end)}), flush=True)
        frames.append(v35.predict_window(events, v21.FEATURE_COLUMNS, start, start, end))
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    historical_predictions = build_historical_predictions(events, split)
    historical = label_candidate_routes(historical_predictions)
    print(
        json.dumps(
            {
                "status": "risk_labels",
                "rows": int(len(historical)),
                "failures": int(historical["campaign_failure_5"].sum()) if not historical.empty else 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    validation = candidate_frame(validation)
    oos = candidate_frame(oos)
    if validation.empty or oos.empty:
        raise RuntimeError("validation or OOS candidate pool is empty")

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for model_name in ["risk_logistic", "risk_histgb"]:
        print(json.dumps({"status": "fit_risk", "model": model_name}), flush=True)
        validation_scored, oos_scored, risk_meta = fit_score_risk(model_name, historical, validation, oos)
        for mode, value in policy_values(validation_scored):
            val_stats, _ = evaluate_scored(validation_scored, mode, value, validation_days)
            oos_stats, oos_routes = evaluate_scored(oos_scored, mode, value, oos_days)
            row = {
                "model": f"v39_{model_name}_{mode}_{value:.6g}",
                **risk_meta,
                "policy_mode": mode,
                "policy_value": value,
                "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                "validation_selected_signals_per_day": val_stats["signals_per_day"],
                "validation_failures": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                "oos_failures": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
            }
            rows.append(row)
            key = row["model"]
            policies[key] = {
                **risk_meta,
                "policy_mode": mode,
                "policy_value": value,
                "selection_set": "validation only",
                "base_mode": BASE_MODE,
                "base_threshold": BASE_THRESHOLD,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "validation": val_stats,
                "oos": oos_stats,
            }
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_model = str(chosen["risk_model"])
    chosen_mode = str(chosen["policy_mode"])
    chosen_value = float(chosen["policy_value"])
    # Re-score the selected model once more so the audit contains only the
    # validation-frozen policy, not whichever transparent OOS row was printed.
    validation_scored, oos_scored, _ = fit_score_risk(chosen_model, historical, validation, oos)
    _, oos_routes = evaluate_scored(oos_scored, chosen_mode, chosen_value, oos_days)
    oos_routes.insert(0, "policy", str(chosen["model"]))
    oos_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v39.csv", index=False, encoding="utf-8-sig")

    comparison["selected_on_validation"] = (
        comparison["model"].eq(str(chosen["model"]))
    ).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "risk_rank_feasibility_v39.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v39.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v39.json").write_text(
        json.dumps(
            {
                "rolling_start_every_minutes": 10,
                "base_mode": BASE_MODE,
                "base_threshold": BASE_THRESHOLD,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
                "historical_risk_rows": int(len(historical)),
                "historical_risk_failures": int(historical["campaign_failure_5"].sum()) if not historical.empty else 0,
                "selected_policy": str(chosen["model"]),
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
        "# 五次全错风险排序 V39",
        "",
        "V39在V35/V38的每10分钟滚动起始 + 全局5/6一致性基础上，用历史walk-forward已完成的五次路由训练风险模型。风险模型、排序/过滤模式和阈值只在validation选择并冻结。",
        "",
        "默认风险过滤只影响初始候选，补仓保留V35原始候选池；因此不会用过滤器制造不完整周期。总尝试严格为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "validation选中的策略逐信号OOS审计保存在signal_audit_selected_v39.csv。",
        "如果OOS仍有失败，不能将validation或历史风险模型解释为五次100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V39.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": str(chosen["model"]),
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
