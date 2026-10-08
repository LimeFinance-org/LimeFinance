#!/usr/bin/env python3
"""V179: a low-dimensional model-agreement gate on the frozen V167 route.

V179 does not add a new feature or tune a new direction rule.  It asks one
specific causal question: does requiring the two independently trained
14-day models to agree on the direction, and optionally ranking by their
minimum confidence, reduce five-wrong campaigns without breaking the
40-initial-signals-per-day floor?

The V167 initial policy, opposite retry fallback, one-order-per-slot
controller, settlement ordering and five-total-attempt limit remain fixed.
The four variants are declared before the chronological audit.  The earliest
half of validation_first selects one; its late half, validation_second, old
OOS and recent data are holdouts.  A variant is promoted only when every
holdout keeps capacity, no holdout gains a failure/incomplete campaign, and at
least one holdout improves strictly.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v179"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MIN_INITIAL_SCORE = 0.62
MIN_INITIAL_MARGIN = 0.08
RETRY_SCORE = 0.56
VARIANTS = (
    "blend_v167",
    "blend_agreement_gate",
    "min_model_confidence",
    "min_model_confidence_agreement_gate",
)
HOLDOUT_NAMES = (
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)


def _component_fields(frame: pd.DataFrame) -> pd.DataFrame:
    """Add only deterministic component-direction fields used by V179."""
    output = frame.copy()
    hist = pd.to_numeric(output["p_up__dyn_hist_exp14"], errors="coerce").to_numpy(float)
    lgbm = pd.to_numeric(output["p_up__dyn_lgbm_exp14"], errors="coerce").to_numpy(float)
    output["component_agree_v179"] = (
        np.isfinite(hist)
        & np.isfinite(lgbm)
        & ((hist >= 0.5) == (lgbm >= 0.5))
    )
    output["component_min_p_correct_v179"] = np.minimum(
        np.maximum(hist, 1.0 - hist), np.maximum(lgbm, 1.0 - lgbm)
    )
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _recent_with_components() -> pd.DataFrame:
    """Rebuild the recent component probabilities with the same causal recipe as V94."""
    cache = RESULTS_DIR / "predictions_recent_components_v179.csv"
    if cache.exists():
        frame = pd.read_csv(cache, parse_dates=["event_time"])
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
        return _component_fields(frame)

    metadata = json.loads(
        (MODULE_DIR / "data_recent" / "manifest_recent.json").read_text(encoding="utf-8")
    )
    start = pd.Timestamp(metadata["start_time_utc"])
    end = pd.Timestamp(metadata["end_time_utc"])
    events = v94._build_events()
    hist = v62._dynamic_predictions(
        events, v21.FEATURE_COLUMNS, start, end, "hist", 14
    )
    lgbm = v62._dynamic_predictions(
        events, v21.FEATURE_COLUMNS, start, end, "lgbm", 14
    )
    keys = ["event_time", "symbol"]
    output = hist[
        keys + ["label", "future_return", "cross_return_diff_48", "p_up"]
    ].merge(
        lgbm[keys + ["p_up"]],
        on=keys,
        how="inner",
        validate="one_to_one",
        suffixes=("_hist", "_lgbm"),
    )
    output = output.rename(
        columns={
            "p_up_hist": "p_up__dyn_hist_exp14",
            "p_up_lgbm": "p_up__dyn_lgbm_exp14",
        }
    )
    p_up = 0.75 * output["p_up__dyn_hist_exp14"] + 0.25 * output[
        "p_up__dyn_lgbm_exp14"
    ]
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.sort_values(keys).reset_index(drop=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output.to_csv(cache, index=False, encoding="utf-8-sig")
    return _component_fields(output)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = _recent_with_components()
    validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
    old["event_time"] = pd.to_datetime(old["event_time"], utc=True)
    for frame in (validation, old):
        # V77's blend frame contains both component probabilities but not the
        # component labels; derive those labels without changing the V93 blend.
        frame = frame
    validation = _component_fields(validation)
    old = _component_fields(old)
    validation_first, validation_second = v92._split_validation(validation)
    validation_first_early, validation_first_late = v92._split_validation(validation_first)
    return {
        "validation_first_early": validation_first_early,
        "validation_first_late": validation_first_late,
        "validation_second": validation_second,
        "old_oos": old,
        "recent": recent,
    }


def _variant_scores(prepared: dict, variant: str) -> np.ndarray:
    frame = prepared["context"].frame
    blend = pd.to_numeric(
        frame["p_correct__blend_candidate"], errors="coerce"
    ).to_numpy(float)
    minimum = pd.to_numeric(
        frame["component_min_p_correct_v179"], errors="coerce"
    ).to_numpy(float)
    agree = frame["component_agree_v179"].astype(bool).to_numpy()
    if variant == "blend_v167":
        return blend
    if variant == "blend_agreement_gate":
        return np.where(agree, blend, np.nan)
    if variant == "min_model_confidence":
        return minimum
    if variant == "min_model_confidence_agreement_gate":
        return np.where(agree, minimum, np.nan)
    raise ValueError(variant)


def _initial_candidates(prepared: dict, scores: np.ndarray) -> tuple[np.ndarray, set[pd.Timestamp]]:
    context = prepared["context"]
    policy = v162.POLICY
    initial = v92._candidate_indices(
        context,
        scores,
        policy["initial_thresholds"],
        tuple(policy["adjustments"]),
    )
    fallback_times: set[pd.Timestamp] = set()
    for time_index in range(context.n_times):
        if int(initial[time_index]) >= 0:
            continue
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        values = scores[lo:hi]
        finite = np.flatnonzero(np.isfinite(values))
        if len(finite) < 2:
            continue
        ordered = finite[np.argsort(values[finite])[::-1]]
        best, second = int(ordered[0]), int(ordered[1])
        if (
            float(values[best]) >= MIN_INITIAL_SCORE
            and float(values[best] - values[second]) >= MIN_INITIAL_MARGIN
        ):
            initial[time_index] = lo + best
            fallback_times.add(pd.Timestamp(context.times[time_index]))
    return initial, fallback_times


def _prepare_variant(frame: pd.DataFrame, variant: str) -> dict:
    prepared = v92._prepare(frame, v162.POLICY)
    scores = _variant_scores(prepared, variant)
    prepared["scores"] = scores
    prepared["initial_candidates"], prepared["fallback_times"] = _initial_candidates(
        prepared, scores
    )
    return prepared


def _choose_variant(
    prepared: dict,
    time_index: int,
    action: str,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    selected = v167.ORIGINAL_CHOOSE(
        prepared, time_index, action, previous_direction, previous_symbol
    )
    if selected >= 0 or action != "current":
        return selected
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    values = scores[lo:hi]
    finite = np.flatnonzero(np.isfinite(values))
    if len(finite) == 0:
        return -1
    ordered = finite[np.argsort(values[finite])[::-1]]
    best = int(ordered[0])
    if (
        float(values[best]) >= RETRY_SCORE
        and int(base_preds[lo + best]) != int(previous_direction)
    ):
        return lo + best
    return -1


def _simulate_variant(
    frame: pd.DataFrame, variant: str
) -> tuple[dict, pd.DataFrame]:
    old_prepare = v162._prepare
    old_choose = v162._choose
    v162._prepare = lambda current: _prepare_variant(current, variant)
    v162._choose = _choose_variant
    try:
        return v162._simulate(frame, v167.ROUTE, with_routes=True)
    finally:
        v162._prepare = old_prepare
        v162._choose = old_choose


def _simulate_baseline(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    stats, audit, _ = v167._simulate_candidate(frame)
    return stats, audit


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _split_row(name: str, variant: str, stats: dict) -> dict:
    return {"variant": variant, "segment": name, **stats}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    all_variants = ("baseline_v167", *VARIANTS)
    stats: dict[tuple[str, str], dict] = {}
    audits: dict[tuple[str, str], pd.DataFrame] = {}

    for segment, frame in segments.items():
        baseline, baseline_audit = _simulate_baseline(frame)
        stats[(segment, "baseline_v167")] = baseline
        audits[(segment, "baseline_v167")] = baseline_audit
        for variant in VARIANTS:
            candidate, audit = _simulate_variant(frame, variant)
            stats[(segment, variant)] = candidate
            audits[(segment, variant)] = audit

    rows: list[dict] = []
    for segment in segments:
        for variant in all_variants:
            rows.append(_split_row(segment, variant, stats[(segment, variant)]))
    frontier = pd.DataFrame(rows)

    selection = frontier[
        (frontier["segment"] == "validation_first_early")
        & frontier["variant"].isin(VARIANTS)
    ].copy()
    eligible = selection[
        selection["initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else selection
    selected = pool.sort_values(
        ["failed_campaigns", "incomplete_campaigns", "first_accuracy", "initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_variant = str(selected["variant"])

    capacity_ok = all(
        float(stats[(segment, selected_variant)]["initial_signals_per_day"])
        >= TARGET_INITIAL_PER_DAY
        for segment in HOLDOUT_NAMES
    )
    no_worse = all(
        int(stats[(segment, selected_variant)]["failed_campaigns"])
        <= int(stats[(segment, "baseline_v167")]["failed_campaigns"])
        and int(stats[(segment, selected_variant)]["incomplete_campaigns"])
        <= int(stats[(segment, "baseline_v167")]["incomplete_campaigns"])
        for segment in HOLDOUT_NAMES
    )
    strict_improvement = any(
        int(stats[(segment, selected_variant)]["failed_campaigns"])
        < int(stats[(segment, "baseline_v167")]["failed_campaigns"])
        or int(stats[(segment, selected_variant)]["incomplete_campaigns"])
        < int(stats[(segment, "baseline_v167")]["incomplete_campaigns"])
        for segment in HOLDOUT_NAMES
    )
    guard = bool(capacity_ok and no_worse and strict_improvement)
    promoted = selected_variant if guard else "baseline_v167"

    frontier["selected_on_nested_early"] = (
        (frontier["segment"] == "validation_first_early")
        & frontier["variant"].eq(selected_variant)
    ).astype(int)
    frontier["capacity_ok_holdout"] = int(capacity_ok)
    frontier["no_worse_holdout"] = int(no_worse)
    frontier["strict_improvement_holdout"] = int(strict_improvement)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "model_agreement_frontier_v179.csv",
        index=False,
        encoding="utf-8-sig",
    )

    for segment in segments:
        audit = audits[(segment, promoted)].copy()
        audit.insert(0, "configuration", promoted)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v179.csv",
            index=False,
            encoding="utf-8-sig",
        )

    comparison = frontier[
        frontier["segment"].isin(HOLDOUT_NAMES)
        & frontier["variant"].isin(("baseline_v167", selected_variant))
    ].copy()
    comparison.to_csv(
        RESULTS_DIR / "model_agreement_holdout_comparison_v179.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 严格10m模型自身同向门控 V179",
        "",
        "V167首单规则、反向回退、单线程结算和最多5笔完全冻结；只测试两个独立14天因果模型的方向一致性及最小置信度作为信号质量门控。",
        f"嵌套选择：`{selected_variant}`；容量={capacity_ok}；失败/未完成不增加={no_worse}；严格改善={strict_improvement}；外层保护={'PASS' if guard else 'FAIL'}；实际保留=`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择只看 validation_first 的最早半段；validation_first 后半段、validation_second、old OOS 和 recent 均为留出审计。",
        "",
        "模型分歧门控是统计筛选，不构成未来五笔内100%命中保证；未通过保护的变体不替换V167。",
    ]
    (RESULTS_DIR / "REPORT_V179.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v179.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "variants": list(VARIANTS),
                "nested_selection": "validation_first_early_only",
                "selected_variant": selected_variant,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict_improvement),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "initial_min_score": MIN_INITIAL_SCORE,
                "initial_min_margin": MIN_INITIAL_MARGIN,
                "retry_score": RETRY_SCORE,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_variant": selected_variant,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict_improvement),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "holdout": {
                    segment: {
                        "candidate": stats[(segment, selected_variant)],
                        "baseline": stats[(segment, "baseline_v167")],
                    }
                    for segment in HOLDOUT_NAMES
                },
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
