#!/usr/bin/env python3
"""V124: small capacity-replenishment probe on the V123 consensus filter.

V123 found that multi-model majority agreement reduced capacity below the
40/day requirement in the old OOS.  V124 tests only a predeclared handful of
small initial-threshold reductions (0.01/0.02, global or one asset) while
keeping the majority filter and the V93 retry state machine unchanged.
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

import sequential_10m_consensus_filter_v123 as v123  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v124"
TARGET_INITIAL_PER_DAY = 40.0
POLICY = v123.POLICY

# These are defined before any result is loaded.  ``none_base`` is the frozen
# V93 reference; all other rows use the V123 majority filter.
VARIANTS = (
    ("none_base", "none", {}),
    ("majority_base", "majority", {}),
    ("majority_lower_both_0.01", "majority", {"BTCUSDT": -0.01, "ETHUSDT": -0.01}),
    ("majority_lower_both_0.02", "majority", {"BTCUSDT": -0.02, "ETHUSDT": -0.02}),
    ("majority_lower_btc_0.01", "majority", {"BTCUSDT": -0.01}),
    ("majority_lower_eth_0.01", "majority", {"ETHUSDT": -0.01}),
    ("majority_lower_btc_0.02", "majority", {"BTCUSDT": -0.02}),
    ("majority_lower_eth_0.02", "majority", {"ETHUSDT": -0.02}),
)


def _candidate_indices(
    context,
    score: np.ndarray,
    mask: np.ndarray,
    threshold_delta: dict[str, float],
) -> np.ndarray:
    result = np.full(context.n_times, -1, dtype=np.int32)
    gate_mask = context.gate_mask("blend_candidate", "symbol_same_direction")
    symbols = context.symbols
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    base_thresholds = POLICY["initial_thresholds"]
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        row_thresholds = np.asarray(
            [
                float(base_thresholds[str(symbol)])
                + float(threshold_delta.get(str(symbol), 0.0))
                for symbol in symbols[lo:hi]
            ],
            dtype=float,
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) != int(hour_blocks[time_index]):
                continue
            row_thresholds[
                symbols[lo:hi] == str(adjustment["symbol"])
            ] += float(adjustment["delta"])
        eligible = (
            gate_mask[lo:hi]
            & mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
        candidates = np.flatnonzero(eligible)
        if len(candidates):
            result[time_index] = lo + int(candidates[np.argmax(score[lo:hi][candidates])])
    return result


def _prepare(frame: pd.DataFrame, filter_name: str, threshold_delta: dict[str, float]) -> dict:
    work = frame.copy()
    p_up = work["p_base"].astype(float)
    work["p_up__blend_candidate"] = p_up
    work["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    work["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    prepared = v92._prepare(work, POLICY)
    mask = v123._filter_mask(work, filter_name)
    prepared["initial_candidates"] = _candidate_indices(
        prepared["context"], prepared["scores"], mask, threshold_delta
    )
    return prepared


def _stats(
    frame: pd.DataFrame,
    filter_name: str,
    threshold_delta: dict[str, float],
) -> tuple[dict, pd.DataFrame]:
    return v70._simulate(
        _prepare(frame, filter_name, threshold_delta),
        ("current",) * 4,
        with_routes=True,
    )


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _make_merged_sets() -> tuple[dict[str, pd.DataFrame], pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp]:
    recent_meta = json.loads(v123.v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])
    validation_components, old_components = v123.v77._load()
    bases = {
        "validation": v123._compact(
            v123.v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
        ),
        "old_oos": v123._compact(
            v123.v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
        ),
        "recent": v123._compact(
            pd.read_csv(v123.v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"])
        ),
    }
    validation_start = bases["validation"]["event_time"].min()
    old_start = bases["old_oos"]["event_time"].min()
    old_end = bases["old_oos"]["event_time"].max()
    events = v123.v94._build_events()
    predictions = {
        name: v123._load_model_predictions(events, name, recent_start, recent_end)
        for name in v123.MODEL_NAMES
    }
    model_sets: dict[str, dict[str, pd.DataFrame]] = {}
    for set_name in bases:
        start, end = {
            "validation": (validation_start, old_start),
            "old_oos": (old_start, old_end),
            "recent": (recent_start, recent_end),
        }[set_name]
        model_sets[set_name] = {
            name: prediction[
                prediction["event_time"].ge(start) & prediction["event_time"].le(end)
            ].reset_index(drop=True)
            for name, prediction in predictions.items()
        }
    merged = {
        set_name: v123._attach_model_scores(base, model_sets[set_name])
        for set_name, base in bases.items()
    }
    validation_first, validation_second = v92._split_validation(bases["validation"])
    first_times = set(validation_first["event_time"])
    second_times = set(validation_second["event_time"])
    merged["validation_first"] = merged["validation"][
        merged["validation"]["event_time"].isin(first_times)
    ].reset_index(drop=True)
    merged["validation_second"] = merged["validation"][
        merged["validation"]["event_time"].isin(second_times)
    ].reset_index(drop=True)
    return merged, validation_start, old_start, old_end, recent_start, recent_end


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    merged, validation_start, old_start, old_end, recent_start, recent_end = _make_merged_sets()
    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for name, filter_name, threshold_delta in VARIANTS:
        row = {"variant": name, "filter": filter_name, "threshold_delta": json.dumps(threshold_delta, sort_keys=True)}
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _stats(merged[set_name], filter_name, threshold_delta)
            row.update(_prefix(set_name, stats))
            audits[(name, set_name)] = audit
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "variant",
                    "variant": name,
                    "old_per_day": float(row["old_oos_initial_signals_per_day"]),
                    "old_failures": int(row["old_oos_failed_campaigns"]),
                    "recent_per_day": float(row["recent_initial_signals_per_day"]),
                    "recent_failures": int(row["recent_failed_campaigns"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["variant"].eq("none_base")].iloc[0]
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    eligible["validation_worst_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    eligible["validation_sum_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    chosen = (
        eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
            ascending=[True, True, False],
        ).iloc[0]
        if not eligible.empty
        else baseline
    )
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
    ]
    promoted = str(chosen["variant"]) if str(chosen["variant"]) in set(guard["variant"]) else "none_base"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "consensus_capacity_frontier_v124.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v124.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m一致性过滤容量补回 V124",
        "",
        "固定V93的五笔状态机和补仓方向，仅在V123多数一致初始过滤上测试少量预先声明的门槛补回；验证双半段选择，旧OOS和最新窗口保护。",
        "",
        f"validation选择：`{chosen['variant']}`；留出保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(baseline['old_oos_failed_campaigns'])}，最新窗口五连错 {int(baseline['recent_failed_campaigns'])}。",
        "",
        "若门槛补回只能恢复容量但增加历史五连错，则不进入推荐。",
    ]
    (RESULTS_DIR / "REPORT_V124.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v124.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "variants": [
                    {"name": name, "filter": filter_name, "threshold_delta": delta}
                    for name, filter_name, delta in VARIANTS
                ],
                "selected_on_validation": str(chosen["variant"]),
                "promoted": promoted,
                "guard_count": int(len(guard)),
                "recent_manifest": str(v123.v94.RECENT_MANIFEST),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "promoted": promoted, "guard_count": int(len(guard))}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
