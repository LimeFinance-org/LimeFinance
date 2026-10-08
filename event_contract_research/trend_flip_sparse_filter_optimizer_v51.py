#!/usr/bin/env python3
"""V51: V48 trend flip plus sparse causal initial-signal filter."""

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
RESULTS_DIR = MODULE_DIR / "results_v51"
TARGET_PER_DAY = 40.0
MAX_ATTEMPTS = 5
FLIP_FEATURES = ("cross_return_diff_48", "cross_return_diff_24", "ret_24", "ret_48", "tech_di_spread_28", "tech_macd_hist")
FILTER_FEATURES = ("cross_return_diff_48", "cross_return_diff_24", "cross_return_mean_48", "ret_12", "ret_24", "ret_48", "ema_gap_12_36", "tech_di_spread_14", "tech_di_spread_28", "tech_macd_hist", "tech_bb_pos_48", "tech_return_ratio_12_48")
QUANTILES = (0.005, 0.01, 0.02, 0.03, 0.05, 0.08, 0.10)
P_CAPS = (0.64, 0.66, 0.68, 0.70, 0.75, 1.01)


def direction_conflict(frame: pd.DataFrame, feature: str) -> np.ndarray:
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    values = pd.to_numeric(frame[feature], errors="coerce").to_numpy(dtype=float)
    return sign * values


def mask_conflict(frame: pd.DataFrame, feature: str, cutoff: float, p_cap: float) -> np.ndarray:
    conflict = direction_conflict(frame, feature)
    return np.isfinite(conflict) & (conflict <= cutoff) & (frame["p_correct"].to_numpy(dtype=float) <= p_cap)


def install_flip(prepared: dict, mask: np.ndarray) -> None:
    frame = prepared["candidates"]
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    frame["__flip_feature__"] = np.where(mask, -sign, sign)


def subset_initials(prepared: dict, keep_mask: np.ndarray) -> dict:
    selected_positions = [pos for pos, idx in enumerate(prepared["initial_indices"]) if keep_mask[idx]]
    output = dict(prepared)
    output["initial_indices"] = [prepared["initial_indices"][pos] for pos in selected_positions]
    output["path_matrix"] = prepared["path_matrix"][selected_positions]
    output["path_lengths"] = prepared["path_lengths"][selected_positions]
    output["worst_exposure"] = prepared["worst_exposure"][selected_positions]
    return output


def evaluate(prepared: dict, flip_mask: np.ndarray, filter_mask: np.ndarray, scope: str, days: int, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    install_flip(prepared, flip_mask)
    kept = subset_initials(prepared, ~filter_mask)
    return v48.simulate_fast(kept, "__flip_feature__", 0.0, 1.01, scope, days, with_routes=with_routes)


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
    val_prepared = v48.prepare_fast(validation)
    oos_prepared = v48.prepare_fast(oos)
    val_frame = val_prepared["candidates"]
    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for flip_feature in FLIP_FEATURES:
        if flip_feature not in val_frame.columns:
            continue
        flip_conflict = direction_conflict(val_frame, flip_feature)
        flip_cutoffs = [float(pd.Series(flip_conflict[np.isfinite(flip_conflict)]).quantile(q)) for q in QUANTILES]
        for flip_cutoff in list(dict.fromkeys(flip_cutoffs)):
            for flip_p_cap in P_CAPS:
                flip_mask_val = mask_conflict(val_frame, flip_feature, flip_cutoff, flip_p_cap)
                for filter_feature in FILTER_FEATURES:
                    if filter_feature not in val_frame.columns:
                        continue
                    filter_conflict = direction_conflict(val_frame, filter_feature)
                    filter_cutoffs = [float(pd.Series(filter_conflict[np.isfinite(filter_conflict)]).quantile(q)) for q in QUANTILES]
                    for filter_cutoff in list(dict.fromkeys(filter_cutoffs)):
                        filter_mask_val = mask_conflict(val_frame, filter_feature, filter_cutoff, 1.01)
                        val_stats, _ = evaluate(val_prepared, flip_mask_val, filter_mask_val, "initial", validation_days)
                        oos_frame = oos_prepared["candidates"]
                        flip_mask_oos = mask_conflict(oos_frame, flip_feature, flip_cutoff, flip_p_cap)
                        filter_mask_oos = mask_conflict(oos_frame, filter_feature, filter_cutoff, 1.01)
                        oos_stats, _ = evaluate(oos_prepared, flip_mask_oos, filter_mask_oos, "initial", oos_days)
                        name = f"v51_flip_{flip_feature}_q{flip_cutoff:.7g}_pcap{flip_p_cap:.2f}_filter_{filter_feature}_q{filter_cutoff:.7g}"
                        row = {"model": name, "flip_feature": flip_feature, "flip_cutoff": flip_cutoff, "flip_p_cap": flip_p_cap, "filter_feature": filter_feature, "filter_cutoff": filter_cutoff, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "validation_flips": val_stats["flips"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"], "oos_flips": oos_stats["flips"]}
                        rows.append(row)
                        policies[name] = {**row, "selection_set": "validation only", "base_policy": "V35 global_5of6 p_correct>=0.60", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    oos_frame = oos_prepared["candidates"]
    flip_mask_oos = mask_conflict(oos_frame, str(chosen["flip_feature"]), float(chosen["flip_cutoff"]), float(chosen["flip_p_cap"]))
    filter_mask_oos = mask_conflict(oos_frame, str(chosen["filter_feature"]), float(chosen["filter_cutoff"]), 1.01)
    _, selected_oos = evaluate(oos_prepared, flip_mask_oos, filter_mask_oos, "initial", oos_days, with_routes=True)
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v51.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "trend_flip_sparse_filter_feasibility_v51.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v51.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v51.json").write_text(json.dumps({"selection_set": "validation only", "selected_policy": chosen_name, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V51.md").write_text("\n".join(["# 趋势翻转加稀疏风险过滤 V51", "", "在V48因果趋势翻转上增加少量初始信号过滤；翻转和过滤条件只在validation选择，严格总尝试为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v51.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
