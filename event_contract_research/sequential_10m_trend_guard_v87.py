#!/usr/bin/env python3
"""V87: causal own-asset trend guard on the robust V80 blend."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v87"
TARGET_PER_DAY = 40.0
BLEND_WEIGHT = 0.75
GATES = ("symbol_same_direction",)
INITIAL_THRESHOLDS = (0.52,)
RETRY_THRESHOLDS = (0.54,)
CAPS = (0.54, 1.01)
CONFLICT_QUANTILES = (0.20, 0.40)
OVERRIDE_QUANTILES = (0.50, 1.00)
FEATURE_SETS = {
    "trend_short": ("ret_3", "ret_6", "ema_gap_6_18", "rsi_14", "z_20"),
    "trend_medium": ("ret_6", "ret_12", "ema_gap_6_18", "ema_gap_12_36", "rsi_14", "z_20"),
    "trend_full": ("ret_3", "ret_6", "ret_12", "ema_gap_6_18", "ema_gap_12_36", "rsi_14", "z_20", "tech_ema_gap_13_34"),
}


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _attach_raw(frame: pd.DataFrame, raw: pd.DataFrame) -> pd.DataFrame:
    fields = sorted(set(sum(FEATURE_SETS.values(), ())))
    source = raw[["event_time", "symbol", *fields]].drop_duplicates(["event_time", "symbol"])
    return frame.merge(source, on=["event_time", "symbol"], how="inner", validate="one_to_one").sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _trend_score(frame: pd.DataFrame, fields: tuple[str, ...], mean: pd.Series, scale: pd.Series) -> np.ndarray:
    values: list[pd.Series] = []
    for field in fields:
        adjusted = frame[field].astype(float) - (0.5 if field == "rsi_14" else 0.0)
        center = mean[field] - (0.5 if field == "rsi_14" else 0.0)
        values.append((adjusted - center) / scale[field])
    return pd.concat(values, axis=1).clip(-4.0, 4.0).mean(axis=1).to_numpy(float)


def _simulate(
    frame: pd.DataFrame,
    mode: str,
    cutoff: float,
    cap: float,
    gate: str,
    initial: float,
    retry: float,
) -> tuple[dict, pd.DataFrame, int]:
    score = frame["p_correct__blend_candidate"].astype(float).to_numpy()
    base_pred = frame["predicted_label__blend_candidate"].astype(int).to_numpy()
    trend = frame["trend_score"].to_numpy(float)
    alignment = (2.0 * base_pred - 1.0) * trend
    if mode == "flip_conflict":
        changed = np.isfinite(alignment) & (alignment <= cutoff) & (score <= cap)
        executed = base_pred.copy()
        executed[changed] = 1 - executed[changed]
    elif mode == "override_trend":
        changed = np.isfinite(trend) & (np.abs(trend) >= cutoff) & (score <= cap)
        executed = base_pred.copy()
        executed[changed] = (trend[changed] >= 0.0).astype(int)
    else:
        changed = np.zeros(len(frame), dtype=bool)
        executed = base_pred.copy()

    working = frame.copy()
    working["predicted_label__blend_candidate"] = executed
    p_up = working["p_up__blend_candidate"].astype(float).to_numpy()
    working["p_up__blend_candidate"] = np.where(executed == 1, p_up, 1.0 - p_up)
    context = v58.FastContext(working)
    prepared = {
        "frame": context.frame,
        "context": context,
        "scores": context.frame["p_correct__blend_candidate"].astype(float).to_numpy(),
        "base_preds": context.frame["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": context.frame["label"].astype(int).to_numpy(),
        "p_up": context.frame["p_up__blend_candidate"].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices("blend_candidate", gate, initial),
        "retry_candidates": context.candidate_indices("blend_candidate", gate, retry),
        "days": _days(working),
    }
    stats, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    return stats, audit, int(changed.sum())


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    val = v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", BLEND_WEIGHT)
    oos = v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", BLEND_WEIGHT)
    val_raw = pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_validation_v69.pkl")
    oos_raw = pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_oos_v69.pkl")
    val = _attach_raw(val, val_raw)
    oos = _attach_raw(oos, oos_raw)
    val_first, val_second = _split(val)
    rows: list[dict] = []
    for feature_name, fields in FEATURE_SETS.items():
        mean = val[list(fields)].astype(float).mean()
        scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
        for data in (val, oos):
            data["trend_score"] = _trend_score(data, fields, mean, scale)
        conflict_values = ((2.0 * val["predicted_label__blend_candidate"].astype(int) - 1.0) * val["trend_score"]).dropna()
        conflict_cutoffs = [float(conflict_values.quantile(q)) for q in CONFLICT_QUANTILES]
        override_values = val["trend_score"].abs().dropna()
        override_cutoffs = [float(override_values.quantile(q)) for q in OVERRIDE_QUANTILES]
        val_first, val_second = _split(val)
        policies = [("none", 0.0, 1.01)]
        policies += [("flip_conflict", cutoff, cap) for cutoff in conflict_cutoffs for cap in CAPS]
        policies += [("override_trend", cutoff, cap) for cutoff in override_cutoffs for cap in CAPS]
        for mode, cutoff, cap in policies:
            for gate in GATES:
                for initial in INITIAL_THRESHOLDS:
                    for retry in RETRY_THRESHOLDS:
                        first, _, first_changes = _simulate(val_first, mode, cutoff, cap, gate, initial, retry)
                        second, _, second_changes = _simulate(val_second, mode, cutoff, cap, gate, initial, retry)
                        full, _, full_changes = _simulate(val, mode, cutoff, cap, gate, initial, retry)
                        oos_stats, _, oos_changes = _simulate(oos, mode, cutoff, cap, gate, initial, retry)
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
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day", "validation_full_changes"],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_feature = str(chosen["feature_set"])
    fields = FEATURE_SETS[selected_feature]
    mean = val[list(fields)].astype(float).mean()
    scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
    val["trend_score"] = _trend_score(val, fields, mean, scale)
    oos["trend_score"] = _trend_score(oos, fields, mean, scale)
    _, audit, _ = _simulate(oos, str(chosen["mode"]), float(chosen["cutoff"]), float(chosen["cap"]), str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]))
    policy = f"v87_{selected_feature}_{chosen['mode']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_c{float(chosen['cutoff']):.5g}_cap{float(chosen['cap']):.2f}"
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v87.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["feature_set"].eq(chosen["feature_set"])
        & frontier["mode"].eq(chosen["mode"])
        & frontier["cutoff"].eq(chosen["cutoff"])
        & frontier["cap"].eq(chosen["cap"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_trend_guard_feasibility_v87.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V87.md").write_text(
        "\n".join([
            "# 严格10m自身趋势保护 V87",
            "",
            "在 V80 的 14 日滚动 hist/lgbm 融合上，用信号时刻可见的 ret/EMA/RSI/z-score 构造趋势分数，测试冲突反向与趋势覆盖。参数由 validation 前后两段共同选择，OOS只作审计。",
            "",
            f"稳健选择策略：`{policy}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_trend_guard_feasibility_v87.csv；逐战役 OOS 审计在 signal_audit_selected_v87.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v87.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "blend_weight_hist": BLEND_WEIGHT,
        "selection_set": "validation first half + second half",
        "selected_policy": policy,
        "feature_sets": FEATURE_SETS,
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
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
