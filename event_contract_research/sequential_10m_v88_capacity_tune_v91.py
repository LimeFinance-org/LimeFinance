#!/usr/bin/env python3
"""V91: tune thresholds around the V88 initial-only trend guard."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_trend_guard_v87 as v87  # noqa: E402
import sequential_10m_trend_guard_v88 as v88  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v91"
TARGET_PER_DAY = 40.0
FEATURES = ("trend_medium",)
MODES = ("current", "flip_initial_both")
GATES = ("symbol_same_direction",)
INITIALS = (0.52, 0.54)
RETRIES = (0.54,)
CAPS = (0.54, 1.01)
QUANTILES = (0.20, 0.40)


def _split(frame: pd.DataFrame):
    return v88._split(frame)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    val = v87._attach_raw(v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_validation_v69.pkl"))
    oos = v87._attach_raw(v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_oos_v69.pkl"))
    val_first, val_second = _split(val)
    rows: list[dict] = []
    for feature_name in FEATURES:
        fields = v87.FEATURE_SETS[feature_name]
        mean = val[list(fields)].astype(float).mean()
        scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
        val["trend_score"] = v87._trend_score(val, fields, mean, scale)
        oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
        val_first["trend_score"] = v87._trend_score(val_first, fields, mean, scale)
        val_second["trend_score"] = v87._trend_score(val_second, fields, mean, scale)
        alignment = ((2.0 * val["predicted_label__blend_candidate"].astype(int) - 1.0) * val["trend_score"]).dropna()
        cutoff_values = [float(alignment.quantile(q)) for q in QUANTILES]
        for mode in MODES:
            mode_cutoffs = (0.0,) if mode == "current" else cutoff_values
            for cutoff in mode_cutoffs:
                for cap in ((1.01,) if mode == "current" else CAPS):
                    for gate in GATES:
                        for initial in INITIALS:
                            for retry in RETRIES:
                                v88.GATE = gate
                                v88.INITIAL = initial
                                v88.RETRY = retry
                                first, _, first_changes = v88._simulate(val_first, mode, cutoff, cap)
                                second, _, second_changes = v88._simulate(val_second, mode, cutoff, cap)
                                full, _, full_changes = v88._simulate(val, mode, cutoff, cap)
                                oos_stats, _, oos_changes = v88._simulate(oos, mode, cutoff, cap)
                                rows.append({
                                    "feature_set": feature_name,
                                    "mode": mode,
                                    "cutoff": cutoff,
                                    "cap": cap,
                                    "gate": gate,
                                    "initial_threshold": initial,
                                    "retry_threshold": retry,
                                    "validation_first_changes": first_changes,
                                    "validation_second_changes": second_changes,
                                    "validation_full_changes": full_changes,
                                    "oos_changes": oos_changes,
                                    **{f"validation_first_half_{k}": v for k, v in first.items()},
                                    **{f"validation_second_half_{k}": v for k, v in second.items()},
                                    **{f"validation_full_{k}": v for k, v in full.items()},
                                    **{f"oos_{k}": v for k, v in oos_stats.items()},
                                })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY) & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day", "validation_full_changes"], ascending=[True, True, False, False, True]).iloc[0]
    v88.GATE = str(chosen["gate"])
    v88.INITIAL = float(chosen["initial_threshold"])
    v88.RETRY = float(chosen["retry_threshold"])
    fields = v87.FEATURE_SETS[str(chosen["feature_set"])]
    mean = val[list(fields)].astype(float).mean()
    scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
    oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
    _, audit, _ = v88._simulate(oos, str(chosen["mode"]), float(chosen["cutoff"]), float(chosen["cap"]))
    policy = f"v91_{chosen['feature_set']}_{chosen['mode']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_c{float(chosen['cutoff']):.5g}_cap{float(chosen['cap']):.2f}"
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v91.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["feature_set"].eq(chosen["feature_set"]) & frontier["mode"].eq(chosen["mode"]) & frontier["cutoff"].eq(chosen["cutoff"]) & frontier["cap"].eq(chosen["cap"]) & frontier["gate"].eq(chosen["gate"]) & frontier["initial_threshold"].eq(chosen["initial_threshold"]) & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_v88_capacity_feasibility_v91.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V91.md").write_text("\n".join([
        "# V88趋势保护的产能/阈值细化 V91",
        "",
        "围绕 V88 首单-only 趋势保护扫描初始/补仓阈值和门控，验证前后两段共同选择，OOS只审计。",
        "",
        f"稳健选择策略：`{policy}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_v88_capacity_feasibility_v91.csv；逐战役 OOS 审计在 signal_audit_selected_v91.csv。",
    ]) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v91.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation first half + second half",
        "selected_policy": policy,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": policy,
        "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
        "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
        "validation_full_initial_per_day": float(chosen["validation_full_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_first_accuracy": float(chosen["oos_first_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
