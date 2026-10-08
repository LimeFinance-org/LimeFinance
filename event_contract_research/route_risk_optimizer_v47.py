#!/usr/bin/env python3
"""V47: route-level risk scoring for the strict V35 five-attempt campaign.

V39 scored only the first candidate's metadata.  V47 builds features from
the whole causal route that would be used by the model rule: the next four
candidate confidences, symbols, horizons, consensus metadata and direction
switches.  Labels are used only to train the historical risk model; validation
and OOS route features contain predictions only.
"""

from __future__ import annotations

import json
import sys
import warnings
from bisect import bisect_left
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

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import risk_rank_optimizer_v39 as v39  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v47"
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
BASE_RULE = "model"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BETAS = (0.0, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
FILTERS = (0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30, 0.50, float("inf"))


def candidate_frame(frame: pd.DataFrame) -> pd.DataFrame:
    eligible = v34.apply_mode(frame, BASE_MODE)
    candidates = eligible[eligible["p_correct"].ge(BASE_THRESHOLD)].copy()
    if candidates.empty:
        return candidates
    candidates["signal_id"] = candidates.apply(v39.signal_id, axis=1)
    return candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)


def _path(row: dict, by_time: dict[pd.Timestamp, list[dict]], times: list[pd.Timestamp]) -> list[dict]:
    current = row
    path = []
    for index in range(MAX_ATTEMPTS):
        path.append(current)
        if index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        position = bisect_left(times, next_time)
        if position >= len(times):
            break
        current = by_time[times[position]][0]
    return path


def route_table(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return candidates plus route-level causal features and target labels."""
    candidates = candidate_frame(frame)
    if candidates.empty:
        return candidates, pd.DataFrame()
    records = [row for _, row in candidates.iterrows()]
    rows_by_time: dict[pd.Timestamp, list[dict]] = {}
    for row in records:
        item = row.to_dict()
        rows_by_time.setdefault(item["event_time"], []).append(item)
    times = sorted(rows_by_time)
    for timestamp in times:
        rows_by_time[timestamp].sort(
            key=lambda item: (-float(item["p_correct"]), -int(item["horizon_minutes"]), str(item["symbol"]))
        )

    output = []
    for row in records:
        initial = row.to_dict()
        path = _path(initial, rows_by_time, times)
        predictions = np.array([int(item["predicted_label"]) for item in path], dtype=float)
        labels = np.array([int(item["label"]) for item in path], dtype=float)
        p_correct = np.array([float(item["p_correct"]) for item in path], dtype=float)
        p_up = np.array([float(item["p_up"]) for item in path], dtype=float)
        horizons = np.array([int(item["horizon_minutes"]) for item in path], dtype=float)
        symbols = np.array([int(str(item["symbol"]) == "ETHUSDT") for item in path], dtype=float)
        directions = predictions.astype(int)
        if len(p_correct) >= 2 and np.isfinite(p_correct).all():
            slope = float(np.polyfit(np.arange(len(p_correct)), p_correct, 1)[0])
        else:
            slope = np.nan
        row_out = {
            "signal_id": initial["signal_id"],
            "event_time": initial["event_time"],
            "symbol": initial["symbol"],
            "horizon_minutes": int(initial["horizon_minutes"]),
            "p_correct_initial": float(p_correct[0]),
            "p_correct_mean": float(p_correct.mean()),
            "p_correct_min": float(p_correct.min()),
            "p_correct_std": float(p_correct.std()),
            "p_correct_slope": slope,
            "p_up_mean": float(p_up.mean()),
            "p_up_std": float(p_up.std()),
            "direction_up_count": float(directions.sum()),
            "direction_switches": float(np.abs(np.diff(directions)).sum()),
            "all_same_direction": float(len(set(directions.tolist())) == 1),
            "horizon_unique": float(len(set(horizons.tolist()))),
            "symbol_unique": float(len(set(symbols.tolist()))),
            "route_horizon_mean": float(horizons.mean()),
            "route_horizon_std": float(horizons.std()),
            "route_eth_count": float(symbols.sum()),
            "campaign_failure_5": float(np.all(predictions != labels)) if len(path) == MAX_ATTEMPTS else np.nan,
        }
        for index in range(MAX_ATTEMPTS):
            item = path[index] if index < len(path) else None
            for key in ("p_correct", "p_up", "predicted_label", "horizon_minutes", "symbol_is_eth", "global_agreement", "symbol_agreement", "global_up"):
                if item is None:
                    value = np.nan
                else:
                    value = item.get(key, 0.0)
                if item is not None and key == "symbol_is_eth":
                    value = float(str(item["symbol"]) == "ETHUSDT")
                row_out[f"route_{index}_{key}"] = float(value)
        output.append(row_out)
    return candidates, pd.DataFrame(output)


def feature_frame(route_rows: pd.DataFrame, original: pd.DataFrame) -> pd.DataFrame:
    if route_rows.empty:
        return pd.DataFrame()
    base_features = v39.risk_features(original).reset_index(drop=True)
    base_features["signal_id"] = original["signal_id"].to_numpy()
    merged = route_rows.merge(base_features, on="signal_id", how="left", validate="one_to_one")
    drop = {"signal_id", "event_time", "symbol", "campaign_failure_5"}
    columns = [column for column in merged.columns if column not in drop]
    return merged[columns].replace([np.inf, -np.inf], np.nan)


def make_model(name: str):
    if name == "route_logistic":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                ("classifier", LogisticRegression(C=0.03, max_iter=1000, class_weight="balanced", random_state=19)),
            ]
        )
    if name == "route_histgb":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("classifier", HistGradientBoostingClassifier(max_iter=180, learning_rate=0.03, max_leaf_nodes=7, min_samples_leaf=60, l2_regularization=5.0, random_state=19)),
            ]
        )
    if name == "route_lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("classifier", LGBMClassifier(objective="binary", n_estimators=180, learning_rate=0.03, num_leaves=7, min_child_samples=70, reg_alpha=0.2, reg_lambda=5.0, random_state=19, n_jobs=1, verbosity=-1)),
            ]
        )
    raise ValueError(name)


def fit_score(model_name: str, train_rows: pd.DataFrame, validation_rows: pd.DataFrame, oos_rows: pd.DataFrame):
    train = train_rows.dropna(subset=["campaign_failure_5"]).copy()
    x_train = feature_frame(train, train.attrs["original"])
    # The attrs-based original frame is set immediately before this function.
    y = train["campaign_failure_5"].astype(int)
    model = make_model(model_name)
    positive = max(int(y.sum()), 1)
    weights = np.where(y.to_numpy() == 1, min(30.0, (len(y) - positive) / positive), 1.0)
    model.fit(x_train, y, classifier__sample_weight=weights)
    for rows in (validation_rows, oos_rows):
        x = feature_frame(rows, rows.attrs["original"])
        rows["risk_fail_prob"] = model.predict_proba(x)[:, 1]
    return validation_rows, oos_rows, {"risk_model": model_name, "risk_train_rows": int(len(train)), "risk_train_failures": int(y.sum()), "risk_feature_count": int(x_train.shape[1])}


def routes_for_policy(candidates: pd.DataFrame, score_mode: str, value: float) -> pd.DataFrame:
    if candidates.empty:
        return pd.DataFrame()
    scored = candidates.copy()
    if score_mode == "rank_initial_base_retry":
        scored["risk_rank_score"] = scored["p_correct"] - value * scored["risk_fail_prob"]
        initials = scored.sort_values(["event_time", "risk_rank_score", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, False, True]).groupby("event_time", sort=False, group_keys=False).head(1)
        return v39.ordered_routes(initials.reset_index(drop=True), scored, "p_correct")
    if score_mode == "rank_all":
        scored["risk_rank_score"] = scored["p_correct"] - value * scored["risk_fail_prob"]
        initials = scored.sort_values(["event_time", "risk_rank_score", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, False, True]).groupby("event_time", sort=False, group_keys=False).head(1)
        return v39.ordered_routes(initials.reset_index(drop=True), scored, "risk_rank_score")
    if score_mode == "filter_initial_base_retry":
        filtered = scored[scored["risk_fail_prob"].le(value)]
        initials = filtered.sort_values(["event_time", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, True]).groupby("event_time", sort=False, group_keys=False).head(1)
        return v39.ordered_routes(initials.reset_index(drop=True), scored, "p_correct")
    if score_mode == "filter_all":
        filtered = scored[scored["risk_fail_prob"].le(value)]
        initials = filtered.sort_values(["event_time", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, True]).groupby("event_time", sort=False, group_keys=False).head(1)
        return v39.ordered_routes(initials.reset_index(drop=True), filtered, "p_correct")
    raise ValueError(score_mode)


def route_stats(routes: pd.DataFrame, days: int) -> dict:
    if routes.empty:
        return {"selected_signals": 0, "signals_per_day": 0.0, "complete_campaigns": 0, "complete_campaigns_per_day": 0.0, "failed_campaigns": 0, "recovery_accuracy": np.nan, "first_accuracy": np.nan, "recovery_stake_pnl": 0.0}
    complete = routes[routes["route_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum())
    return {"selected_signals": int(len(routes)), "signals_per_day": float(len(routes) / max(days, 1)), "complete_campaigns": int(len(complete)), "complete_campaigns_per_day": float(len(complete) / max(days, 1)), "failed_campaigns": failures, "recovery_accuracy": float(1.0 - failures / max(len(complete), 1)), "first_accuracy": float(complete["first_correct"].mean()) if len(complete) else np.nan, "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum())}


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["validation_signals_per_day", "validation_failures"], ascending=[False, True]).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["validation_failures", "validation_signals_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "historical_predict"}), flush=True)
    starts = [pd.Timestamp("2026-03-15T00:00:00Z"), pd.Timestamp("2026-04-15T00:00:00Z"), pd.Timestamp("2026-05-15T00:00:00Z")]
    ends = [starts[1], starts[2], split.train_end]
    historical_frames = []
    for start, end in zip(starts, ends):
        historical_frames.append(v35.predict_window(events, features, start, start, end))
    historical_frame = pd.concat(historical_frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)
    validation_frame = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos_frame = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    print(json.dumps({"status": "route_features"}), flush=True)
    historical_candidates, historical_rows = route_table(historical_frame)
    validation_candidates, validation_rows = route_table(validation_frame)
    oos_candidates, oos_rows = route_table(oos_frame)
    for rows, original in ((historical_rows, historical_candidates), (validation_rows, validation_candidates), (oos_rows, oos_candidates)):
        rows.attrs["original"] = original
    print(json.dumps({"historical_rows": len(historical_rows), "historical_failures": int(historical_rows["campaign_failure_5"].sum()), "validation_rows": len(validation_rows), "oos_rows": len(oos_rows)}), flush=True)

    all_results = []
    policies = {}
    for model_name in ("route_logistic", "route_histgb", "route_lgbm"):
        print(json.dumps({"status": "fit_risk", "model": model_name}), flush=True)
        val_scored, oos_scored, risk_meta = fit_score(model_name, historical_rows, validation_rows.copy(), oos_rows.copy())
        # Candidate frames and scored rows share signal_id; risk is attached to
        # the full candidate pool so retry ordering remains causal.
        validation_scored = validation_candidates.merge(val_scored[["signal_id", "risk_fail_prob"]], on="signal_id", how="inner", validate="one_to_one")
        oos_scored_candidates = oos_candidates.merge(oos_scored[["signal_id", "risk_fail_prob"]], on="signal_id", how="inner", validate="one_to_one")
        for mode in ("rank_initial_base_retry", "rank_all", "filter_initial_base_retry", "filter_all"):
            values = BETAS if mode.startswith("rank") else FILTERS
            for value in values:
                val_routes = routes_for_policy(validation_scored, mode, float(value))
                oos_routes = routes_for_policy(oos_scored_candidates, mode, float(value))
                val_stats = route_stats(val_routes, validation_days)
                oos_stats = route_stats(oos_routes, oos_days)
                name = f"v47_{model_name}_{mode}_{value:.6g}"
                row = {"model": name, **risk_meta, "policy_mode": mode, "policy_value": value, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
                all_results.append(row)
                policies[name] = {**row, "selection_set": "validation only", "base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}

    comparison = pd.DataFrame(all_results)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    model_name = str(chosen["risk_model"])
    # Refitting on historical data again makes the selected audit independent
    # of any loop-local copy and freezes exactly the validation-selected rule.
    _, oos_scored, _ = fit_score(model_name, historical_rows, validation_rows.copy(), oos_rows.copy())
    oos_scored_candidates = oos_candidates.merge(oos_scored[["signal_id", "risk_fail_prob"]], on="signal_id", how="inner", validate="one_to_one")
    selected_routes = routes_for_policy(oos_scored_candidates, str(chosen["policy_mode"]), float(chosen["policy_value"]))
    selected_routes.insert(0, "policy", chosen_name)
    selected_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v47.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "route_risk_feasibility_v47.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v47.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v47.json").write_text(json.dumps({"base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = ["# 路线级五次全错风险 V47", "", "使用历史walk-forward预测构造完整五笔因果路线特征；风险模型只用历史训练，排序/过滤参数只在validation选择。严格总尝试为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v47.csv。"]
    (RESULTS_DIR / "REPORT_V47.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
