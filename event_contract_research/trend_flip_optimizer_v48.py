#!/usr/bin/env python3
"""V48: validation-selected causal trend-conflict direction override."""

from __future__ import annotations

import json
import sys
import warnings
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v48"
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
BASE_RULE = "model"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
FEATURES = (
    "ret_6", "ret_12", "ret_24", "ret_48",
    "ema_gap_3_9", "ema_gap_6_18", "ema_gap_12_36",
    "tech_di_spread_7", "tech_di_spread_14", "tech_di_spread_28",
    "tech_macd", "tech_macd_hist", "tech_bb_pos_12", "tech_bb_pos_24",
    "tech_stoch_k_9", "tech_stoch_k_14", "tech_stoch_k_28",
    "tech_return_ratio_3_12", "tech_return_ratio_6_24", "tech_return_ratio_12_48",
    "cross_return_mean_12", "cross_return_mean_24", "cross_return_mean_48",
    "cross_return_diff_12", "cross_return_diff_24", "cross_return_diff_48",
    "path_ret_10", "path_ret_15", "path_ret_30", "path_ret_60",
)
QUANTILES = (0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.25)
P_CAPS = (0.64, 0.66, 0.68, 0.70, 0.75, 0.80, 1.01)
SCOPES = ("initial", "all")


def prepare(frame: pd.DataFrame) -> pd.DataFrame:
    eligible = v34.apply_mode(frame, BASE_MODE)
    output = eligible[eligible["p_correct"].ge(BASE_THRESHOLD)].copy()
    if output.empty:
        return output
    output["signal_id"] = output.apply(lambda row: f"{row['symbol']}_{int(row['horizon_minutes'])}_{row['event_time'].isoformat()}", axis=1)
    return output.sort_values(["event_time", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, True]).reset_index(drop=True)


def conflict_values(frame: pd.DataFrame, feature: str) -> pd.Series:
    direction_sign = frame["predicted_label"].astype(float).mul(2.0).sub(1.0)
    return direction_sign * pd.to_numeric(frame[feature], errors="coerce")


def prepare_fast(frame: pd.DataFrame) -> dict:
    """Precompute model-rule paths; direction flips do not change path order."""
    candidates = prepare(frame)
    if candidates.empty:
        return {"candidates": candidates, "paths": [], "initial_indices": []}
    candidates = candidates.reset_index(drop=True)
    candidates["row_idx"] = np.arange(len(candidates), dtype=int)
    by_time: dict[pd.Timestamp, list[int]] = {}
    for idx, timestamp in enumerate(candidates["event_time"]):
        by_time.setdefault(timestamp, []).append(idx)
    times = sorted(by_time)
    paths: list[list[int]] = []
    for idx in range(len(candidates)):
        current = idx
        path = [current]
        for _ in range(MAX_ATTEMPTS - 1):
            next_time = candidates.iloc[current]["event_time"] + pd.Timedelta(
                minutes=int(candidates.iloc[current]["horizon_minutes"])
            )
            position = bisect_left(times, next_time)
            if position >= len(times):
                break
            current = by_time[times[position]][0]
            path.append(current)
        paths.append(path)
    initial_indices = candidates.groupby("event_time", sort=False, group_keys=False).head(1)["row_idx"].astype(int).tolist()
    path_matrix = np.full((len(initial_indices), MAX_ATTEMPTS), -1, dtype=int)
    path_lengths = np.zeros(len(initial_indices), dtype=int)
    worst_exposure = np.zeros(len(initial_indices), dtype=float)
    for route_index, initial_idx in enumerate(initial_indices):
        path = paths[initial_idx]
        path_matrix[route_index, : len(path)] = np.asarray(path, dtype=int)
        path_lengths[route_index] = len(path)
        cumulative_loss = 0.0
        for attempt_index, candidate_idx in enumerate(path):
            odds = float(base.ODDS[int(candidates.iloc[candidate_idx]["horizon_minutes"])])
            stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
            cumulative_loss += stake
        worst_exposure[route_index] = cumulative_loss
    return {
        "candidates": candidates,
        "paths": paths,
        "initial_indices": initial_indices,
        "path_matrix": path_matrix,
        "path_lengths": path_lengths,
        "worst_exposure": worst_exposure,
    }


def simulate_fast(
    prepared: dict,
    feature: str,
    cutoff: float,
    p_cap: float,
    scope: str,
    days: int,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Vectorized campaign replay; optionally materialize the selected audit."""
    candidates: pd.DataFrame = prepared["candidates"]
    if candidates.empty:
        return {}, pd.DataFrame()
    base_pred = candidates["predicted_label"].astype(int).to_numpy()
    labels = candidates["label"].astype(int).to_numpy()
    feature_values = pd.to_numeric(candidates[feature], errors="coerce").to_numpy(dtype=float)
    conflict = (2.0 * base_pred - 1.0) * feature_values
    flip_mask = np.isfinite(conflict) & (conflict <= cutoff) & (candidates["p_correct"].to_numpy(dtype=float) <= p_cap)
    if scope == "initial":
        initial_mask = np.zeros(len(candidates), dtype=bool)
        initial_mask[prepared["initial_indices"]] = True
        flip_mask &= initial_mask
    modified_pred = base_pred.copy()
    modified_pred[flip_mask] = 1 - modified_pred[flip_mask]

    matrix = prepared["path_matrix"]
    valid = matrix >= 0
    safe_matrix = np.where(valid, matrix, 0)
    correct = valid & (modified_pred[safe_matrix] == labels[safe_matrix])
    successes = correct.any(axis=1)
    complete = prepared["path_lengths"] == MAX_ATTEMPTS
    failures = complete & ~successes
    first_correct = correct[:, 0]
    complete_count = int(complete.sum())
    failure_count = int(failures.sum())
    pnl = np.where(successes, 1.0, -prepared["worst_exposure"])
    stats = {
        "selected_signals": int(len(matrix)),
        "signals_per_day": float(len(matrix) / max(days, 1)),
        "complete_campaigns": complete_count,
        "complete_campaigns_per_day": float(complete_count / max(days, 1)),
        "failed_campaigns": failure_count,
        "recovery_accuracy": float(1.0 - failure_count / max(complete_count, 1)),
        "first_accuracy": float(first_correct[complete].mean()) if complete_count else np.nan,
        "recovery_stake_pnl": float(pnl[complete].sum()) if complete_count else 0.0,
        "flips": int(flip_mask.sum()),
    }
    if not with_routes:
        return stats, pd.DataFrame()

    routes: list[dict] = []
    for route_index, initial_idx in enumerate(prepared["initial_indices"]):
        path = prepared["paths"][initial_idx]
        path_pred = modified_pred[path]
        path_labels = labels[path]
        path_correct = path_pred == path_labels
        success = bool(successes[route_index])
        first_correct_index = int(np.flatnonzero(path_correct)[0]) if success else len(path) - 1
        horizons = candidates.iloc[path]["horizon_minutes"].astype(int).tolist()
        symbols = candidates.iloc[path]["symbol"].astype(str).tolist()
        p_corrects = candidates.iloc[path]["p_correct"].astype(float).tolist()
        stakes = []
        cumulative_loss = 0.0
        for attempt_index, horizon in enumerate(horizons):
            odds = float(base.ODDS[horizon])
            stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
            stakes.append(stake)
            cumulative_loss += stake
        initial = candidates.iloc[initial_idx]
        routes.append({
            "signal_id": f"{initial['symbol']}_{int(initial['horizon_minutes'])}_{initial['event_time'].isoformat()}",
            "event_time": initial["event_time"], "symbol": str(initial["symbol"]),
            "horizon_minutes": int(initial["horizon_minutes"]),
            "odds_initial": float(base.ODDS[int(initial["horizon_minutes"])]),
            "direction": "UP" if path_pred[0] == 1 else "DOWN", "p_up": float(initial["p_up"]),
            "p_correct": float(initial["p_correct"]), "label": int(initial["label"]),
            "first_correct": int(path_correct[0]),
            "first_attempt_equal_stake_pnl": float(base.ODDS[int(initial["horizon_minutes"])] if path_correct[0] else -1.0),
            "route_rule": BASE_RULE, "route_complete": int(len(path) == MAX_ATTEMPTS),
            "available_attempts": len(path),
            "campaign_success_within_5_total_attempts": int(success) if len(path) == MAX_ATTEMPTS else np.nan,
            "campaign_loss_after_5_total_attempts": int(not success) if len(path) == MAX_ATTEMPTS else np.nan,
            "attempts_used": first_correct_index + 1 if success else len(path),
            "topups_used": first_correct_index if success else len(path) - 1,
            "recovery_stake_campaign_pnl": 1.0 if success else (-cumulative_loss if len(path) == MAX_ATTEMPTS else np.nan),
            "max_exposure_if_all_5_attempts_wrong": cumulative_loss if len(path) == MAX_ATTEMPTS else np.nan,
            "route_symbols": ";".join(symbols), "route_horizons": ";".join(str(value) for value in horizons),
            "route_directions": ";".join("UP" if value == 1 else "DOWN" for value in path_pred),
            "route_p_corrects": ";".join(f"{value:.6f}" for value in p_corrects),
            "route_attempt_stakes": ";".join(f"{value:.6f}" for value in stakes),
            "initial_future_return": float(initial["future_return"]), "model_name": str(initial.get("model_name", "")),
            "flip_applied": int(flip_mask[initial_idx]),
        })
    return stats, pd.DataFrame(routes)


def apply_flip(frame: pd.DataFrame, feature: str, cutoff: float, p_cap: float, scope: str) -> pd.DataFrame:
    output = frame.copy()
    if scope == "initial":
        initial_ids = output.groupby("event_time", sort=False, group_keys=False).head(1)["signal_id"]
        scope_mask = output["signal_id"].isin(set(initial_ids))
    else:
        scope_mask = pd.Series(True, index=output.index)
    conflict = conflict_values(output, feature)
    mask = scope_mask & conflict.le(cutoff) & output["p_correct"].le(p_cap)
    output.loc[mask, "predicted_label"] = 1 - output.loc[mask, "predicted_label"].astype(int)
    output.loc[mask, "direction"] = np.where(output.loc[mask, "predicted_label"].eq(1), "UP", "DOWN")
    output["flip_applied"] = mask.astype(int)
    return output


def evaluate(frame: pd.DataFrame, feature: str, cutoff: float, p_cap: float, scope: str, days: int) -> tuple[dict, pd.DataFrame]:
    candidates = prepare(frame)
    if candidates.empty:
        return {}, pd.DataFrame()
    modified = apply_flip(candidates, feature, cutoff, p_cap, scope)
    initials = modified.groupby("event_time", sort=False, group_keys=False).head(1)
    routes = v32.make_routes(initials.reset_index(drop=True), modified, BASE_RULE)
    complete = routes[routes["route_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    stats = {
        "selected_signals": int(len(routes)),
        "signals_per_day": float(len(routes) / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "failed_campaigns": failures,
        "recovery_accuracy": float(1.0 - failures / max(len(complete), 1)),
        "first_accuracy": float(complete["first_correct"].mean()) if len(complete) else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if len(complete) else 0.0,
        "flips": int(modified["flip_applied"].sum()),
    }
    return stats, routes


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
    print(json.dumps({"status": "predict"}), flush=True)
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    validation_fast = prepare_fast(validation)
    oos_fast = prepare_fast(oos)
    val_candidates = validation_fast["candidates"]
    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for feature in FEATURES:
        if feature not in val_candidates.columns:
            continue
        conflict = conflict_values(val_candidates, feature).dropna()
        if conflict.empty:
            continue
        cutoffs = [float(conflict.quantile(q)) for q in QUANTILES]
        for cutoff in list(dict.fromkeys(cutoffs)):
            for p_cap in P_CAPS:
                for scope in SCOPES:
                    val_stats, _ = simulate_fast(validation_fast, feature, cutoff, p_cap, scope, validation_days)
                    oos_stats, _ = simulate_fast(oos_fast, feature, cutoff, p_cap, scope, oos_days)
                    name = f"v48_{feature}_q{cutoff:.8g}_pcap{p_cap:.2f}_{scope}"
                    row = {"model": name, "feature": feature, "cutoff": cutoff, "p_cap": p_cap, "scope": scope, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "validation_flips": val_stats["flips"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"], "oos_flips": oos_stats["flips"]}
                    rows.append(row)
                    policies[name] = {**row, "selection_set": "validation only", "base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = simulate_fast(oos_fast, str(chosen["feature"]), float(chosen["cutoff"]), float(chosen["p_cap"]), str(chosen["scope"]), oos_days, with_routes=True)
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v48.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "trend_flip_feasibility_v48.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v48.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v48.json").write_text(json.dumps({"base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = ["# 因果趋势冲突翻转 V48", "", "仅当模型方向与当前可观测趋势特征强烈相反时翻转候选方向；特征、阈值、置信度上限和作用范围只在validation选择。总尝试严格为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v48.csv。"]
    (RESULTS_DIR / "REPORT_V48.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
