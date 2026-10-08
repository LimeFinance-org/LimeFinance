#!/usr/bin/env python3
"""V49: fast validation-only search for two-feature trend flips."""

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
RESULTS_DIR = MODULE_DIR / "results_v49"
TARGET_PER_DAY = 40.0
MAX_ATTEMPTS = 5
PRIMARY_FEATURES = ("cross_return_diff_48", "cross_return_diff_24", "ret_24", "ret_48", "tech_di_spread_28", "tech_macd_hist")
SECONDARY_FEATURES = ("cross_return_diff_12", "cross_return_mean_24", "cross_return_mean_48", "ret_12", "ret_24", "ret_48", "ema_gap_12_36", "tech_di_spread_14", "tech_di_spread_28", "tech_macd_hist", "tech_bb_pos_48", "tech_return_ratio_12_48")
QUANTILES = (0.005, 0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15)
P_CAPS = (0.62, 0.64, 0.66, 0.68, 0.70, 0.75, 1.01)
COMBINES = ("and", "or")
SCOPES = ("initial", "all")


def direction_conflict(frame: pd.DataFrame, feature: str) -> np.ndarray:
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    values = pd.to_numeric(frame[feature], errors="coerce").to_numpy(dtype=float)
    return sign * values


def mask_for(frame: pd.DataFrame, feature: str, cutoff: float, p_cap: float) -> np.ndarray:
    conflict = direction_conflict(frame, feature)
    return np.isfinite(conflict) & (conflict <= cutoff) & (frame["p_correct"].to_numpy(dtype=float) <= p_cap)


def install_combo(prepared: dict, feature: str, mask: np.ndarray) -> None:
    frame = prepared["candidates"]
    sign = 2.0 * frame["predicted_label"].astype(float).to_numpy() - 1.0
    # The V48 vectorized simulator flips exactly where this synthetic feature
    # has negative directional conflict.
    frame[feature] = np.where(mask, -sign, sign)


def evaluate(prepared: dict, mask: np.ndarray, scope: str, days: int) -> dict:
    install_combo(prepared, "__combo_feature__", mask)
    stats, _ = v48.simulate_fast(prepared, "__combo_feature__", 0.0, 1.01, scope, days)
    return stats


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
    for primary in PRIMARY_FEATURES:
        if primary not in val_frame.columns:
            continue
        primary_values = direction_conflict(val_frame, primary)
        primary_cutoffs = [float(pd.Series(primary_values[np.isfinite(primary_values)]).quantile(q)) for q in QUANTILES]
        for secondary in SECONDARY_FEATURES:
            if secondary not in val_frame.columns:
                continue
            secondary_values = direction_conflict(val_frame, secondary)
            secondary_cutoffs = [float(pd.Series(secondary_values[np.isfinite(secondary_values)]).quantile(q)) for q in QUANTILES]
            for p_cap in P_CAPS:
                for primary_cutoff in list(dict.fromkeys(primary_cutoffs)):
                    mask1_val = mask_for(val_frame, primary, primary_cutoff, p_cap)
                    for secondary_cutoff in list(dict.fromkeys(secondary_cutoffs)):
                        mask2_val = mask_for(val_frame, secondary, secondary_cutoff, p_cap)
                        for combine in COMBINES:
                            val_mask = mask1_val & mask2_val if combine == "and" else mask1_val | mask2_val
                            val_stats = evaluate(val_prepared, val_mask, "initial", validation_days)
                            oos_frame = oos_prepared["candidates"]
                            mask1_oos = mask_for(oos_frame, primary, primary_cutoff, p_cap)
                            mask2_oos = mask_for(oos_frame, secondary, secondary_cutoff, p_cap)
                            oos_mask = mask1_oos & mask2_oos if combine == "and" else mask1_oos | mask2_oos
                            for scope in SCOPES:
                                # The same flip mask is replayed for both scopes;
                                # scope is included in the frozen policy.
                                val_stats_scope = val_stats if scope == "initial" else evaluate(val_prepared, val_mask, scope, validation_days)
                                oos_stats = evaluate(oos_prepared, oos_mask, scope, oos_days)
                                name = f"v49_{primary}_{secondary}_{combine}_q{primary_cutoff:.7g}_{secondary_cutoff:.7g}_pcap{p_cap:.2f}_{scope}"
                                row = {"model": name, "primary_feature": primary, "secondary_feature": secondary, "combine": combine, "primary_cutoff": primary_cutoff, "secondary_cutoff": secondary_cutoff, "p_cap": p_cap, "scope": scope, "validation_signals_per_day": val_stats_scope["signals_per_day"], "validation_complete_campaigns_per_day": val_stats_scope["complete_campaigns_per_day"], "validation_failures": val_stats_scope["failed_campaigns"], "validation_recovery_accuracy": val_stats_scope["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats_scope["recovery_stake_pnl"], "validation_flips": val_stats_scope["flips"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"], "oos_flips": oos_stats["flips"]}
                                rows.append(row)
                                policies[name] = {**row, "selection_set": "validation only", "base_policy": "V35 global_5of6 p_correct>=0.60", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    primary = str(chosen["primary_feature"]); secondary = str(chosen["secondary_feature"]); p_cap = float(chosen["p_cap"])
    val_frame = val_prepared["candidates"]; oos_frame = oos_prepared["candidates"]
    m1 = mask_for(oos_frame, primary, float(chosen["primary_cutoff"]), p_cap)
    m2 = mask_for(oos_frame, secondary, float(chosen["secondary_cutoff"]), p_cap)
    selected_mask = m1 & m2 if str(chosen["combine"]) == "and" else m1 | m2
    install_combo(oos_prepared, "__combo_feature__", selected_mask)
    _, selected_oos = v48.simulate_fast(oos_prepared, "__combo_feature__", 0.0, 1.01, str(chosen["scope"]), oos_days, with_routes=True)
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v49.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "trend_flip_combo_feasibility_v49.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v49.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v49.json").write_text(json.dumps({"selection_set": "validation only", "selected_policy": chosen_name, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V49.md").write_text("\n".join(["# 双趋势特征联合翻转 V49", "", "用两个因果趋势冲突条件的AND/OR组合，参数仅在validation选择；总尝试严格为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v49.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
