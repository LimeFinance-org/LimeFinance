#!/usr/bin/env python3
"""V55: sparse initial filters from the planned causal five-slot route shape."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import trend_flip_optimizer_v48 as v48  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v55"
TARGET_PER_DAY = 40.0
MAX_ATTEMPTS = 5
BASE_FLIPS = ("none", "cross_return_diff_48")
FILTERS = ("same_count", "switches", "p_min", "p_mean", "p_std", "p_slope", "majority_count", "horizon_unique", "symbol_unique")
QUANTILES = (0.005, 0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15)


def route_shape(prepared: dict) -> pd.DataFrame:
    candidates = prepared["candidates"]
    rows = []
    for route_pos, initial_idx in enumerate(prepared["initial_indices"]):
        path = prepared["paths"][initial_idx]
        predictions = candidates.iloc[path]["predicted_label"].astype(int).to_numpy()
        p_values = candidates.iloc[path]["p_correct"].astype(float).to_numpy()
        horizons = candidates.iloc[path]["horizon_minutes"].astype(int).to_numpy()
        symbols = candidates.iloc[path]["symbol"].astype(str).to_numpy()
        counts = np.bincount(predictions, minlength=2)
        rows.append({"initial_idx": initial_idx, "same_count": int(counts.max()), "switches": int(np.abs(np.diff(predictions)).sum()), "p_min": float(p_values.min()), "p_mean": float(p_values.mean()), "p_std": float(p_values.std()), "p_slope": float(np.polyfit(np.arange(len(p_values)), p_values, 1)[0]) if len(p_values) >= 2 else np.nan, "majority_count": int(counts.max()), "horizon_unique": int(len(set(horizons.tolist()))), "symbol_unique": int(len(set(symbols.tolist()))), "route_len": len(path)})
    return pd.DataFrame(rows)


def direction_conflict(frame: pd.DataFrame, feature: str) -> np.ndarray:
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    values = pd.to_numeric(frame[feature], errors="coerce").to_numpy(dtype=float)
    return sign * values


def install_flip(prepared: dict, mask: np.ndarray) -> None:
    frame = prepared["candidates"]
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    frame["__flip_feature__"] = np.where(mask, -sign, sign)


def subset_initials(prepared: dict, filter_mask: np.ndarray) -> dict:
    positions = [pos for pos, idx in enumerate(prepared["initial_indices"]) if not filter_mask[idx]]
    output = dict(prepared)
    output["initial_indices"] = [prepared["initial_indices"][pos] for pos in positions]
    output["path_matrix"] = prepared["path_matrix"][positions]
    output["path_lengths"] = prepared["path_lengths"][positions]
    output["worst_exposure"] = prepared["worst_exposure"][positions]
    return output


def evaluate(prepared: dict, flip_mask: np.ndarray, filter_mask: np.ndarray, days: int, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    install_flip(prepared, flip_mask)
    return v48.simulate_fast(subset_initials(prepared, filter_mask), "__flip_feature__", 0.0, 1.01, "initial", days, with_routes=with_routes)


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
    val_prepared = v48.prepare_fast(validation); oos_prepared = v48.prepare_fast(oos)
    val_shapes = route_shape(val_prepared); oos_shapes = route_shape(oos_prepared)
    val_frame = val_prepared["candidates"]; oos_frame = oos_prepared["candidates"]
    rows = []; policies = {}
    for base_flip in BASE_FLIPS:
        if base_flip == "none":
            base_flip_mask_val = np.zeros(len(val_frame), dtype=bool); base_flip_mask_oos = np.zeros(len(oos_frame), dtype=bool); flip_cutoff = np.nan
        else:
            values = direction_conflict(val_frame, base_flip); finite = values[np.isfinite(values)]; flip_cutoff = float(pd.Series(finite).quantile(0.01)); base_flip_mask_val = np.isfinite(values) & (values <= flip_cutoff) & (val_frame["p_correct"].to_numpy(dtype=float) <= 0.66)
            oos_values = direction_conflict(oos_frame, base_flip); base_flip_mask_oos = np.isfinite(oos_values) & (oos_values <= flip_cutoff) & (oos_frame["p_correct"].to_numpy(dtype=float) <= 0.66)
        for filter_feature in FILTERS:
            values = pd.to_numeric(val_shapes[filter_feature], errors="coerce").to_numpy(dtype=float); finite = values[np.isfinite(values)]
            if len(finite) == 0: continue
            cutoffs = [float(pd.Series(finite).quantile(q)) for q in QUANTILES]
            for side in ("low", "high"):
                for cutoff in list(dict.fromkeys(cutoffs)):
                    val_by_initial = val_shapes[filter_feature].to_numpy(dtype=float) <= cutoff if side == "low" else val_shapes[filter_feature].to_numpy(dtype=float) >= cutoff
                    oos_by_initial = oos_shapes[filter_feature].to_numpy(dtype=float) <= cutoff if side == "low" else oos_shapes[filter_feature].to_numpy(dtype=float) >= cutoff
                    val_filter = np.zeros(len(val_frame), dtype=bool); oos_filter = np.zeros(len(oos_frame), dtype=bool)
                    val_filter[val_shapes["initial_idx"].astype(int).to_numpy()] = np.nan_to_num(val_by_initial, nan=False).astype(bool)
                    oos_filter[oos_shapes["initial_idx"].astype(int).to_numpy()] = np.nan_to_num(oos_by_initial, nan=False).astype(bool)
                    val_stats, _ = evaluate(val_prepared, base_flip_mask_val, val_filter, validation_days); oos_stats, _ = evaluate(oos_prepared, base_flip_mask_oos, oos_filter, oos_days)
                    name = f"v55_{base_flip}_{filter_feature}_{side}_q{cutoff:.8g}"
                    row = {"model": name, "base_flip": base_flip, "base_flip_cutoff": flip_cutoff, "filter_feature": filter_feature, "filter_side": side, "filter_cutoff": cutoff, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "validation_flips": val_stats["flips"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"], "oos_flips": oos_stats["flips"]}
                    rows.append(row); policies[name] = {**row, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows); chosen = choose(comparison); chosen_name = str(chosen["model"])
    base_flip = str(chosen["base_flip"]); flip_cutoff = float(chosen["base_flip_cutoff"]) if np.isfinite(float(chosen["base_flip_cutoff"])) else None
    if base_flip == "none": flip_mask_oos = np.zeros(len(oos_frame), dtype=bool)
    else:
        vals = direction_conflict(oos_frame, base_flip); flip_mask_oos = np.isfinite(vals) & (vals <= float(flip_cutoff)) & (oos_frame["p_correct"].to_numpy(dtype=float) <= 0.66)
    values = oos_shapes[str(chosen["filter_feature"])].to_numpy(dtype=float); cutoff = float(chosen["filter_cutoff"]); filter_by_initial = values <= cutoff if str(chosen["filter_side"]) == "low" else values >= cutoff
    filter_oos = np.zeros(len(oos_frame), dtype=bool); filter_oos[oos_shapes["initial_idx"].astype(int).to_numpy()] = np.nan_to_num(filter_by_initial, nan=False).astype(bool)
    _, selected_oos = evaluate(oos_prepared, flip_mask_oos, filter_oos, oos_days, with_routes=True); selected_oos.insert(0, "policy", chosen_name); selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v55.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int); comparison.to_csv(RESULTS_DIR / "route_shape_filter_feasibility_v55.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v55.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V55.md").write_text("\n".join(["# 五笔计划路线形状过滤 V55", "", "只用当前时刻可知的后续候选预测形状做少量初始过滤；过滤和趋势翻转参数只在validation选择，严格总尝试为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v55.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
