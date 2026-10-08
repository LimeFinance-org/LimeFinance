#!/usr/bin/env python3
"""V191: nested consistency gate and capacity-fallback scan.

V191 keeps the currently promoted V189 retry controller fixed: one global
10-minute order, wait for settlement, at most five total attempts, and the
V189 ``any_after2`` alternate-asset retry margin.  It only tests a small,
predeclared initial-signal family:

* the V188 component-consistency gate (pair/support-3/support-4), and
* the single-asset capacity fallback score and score-margin thresholds.

The four component predictions are already causal predictions available at
the decision timestamp.  Candidate selection happens only on the earliest
chronological validation sub-segment.  Every candidate is then replayed on
the later validation, old OOS and recent windows as diagnostics; those outer
windows never choose the rule.  A new rule is promoted only if it preserves
capacity and has zero five-loss campaigns on every outer window while also
improving on the frozen V189 baseline.  Otherwise V189 remains the policy.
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

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v188_model_consistency as v188  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v191"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5

# This is the V189 route selected before this probe.  V191 does not search the
# retry route at the same time as the initial gate, which keeps the experiment
# low-dimensional and limits multiple-comparison pressure.
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06

# Predeclared before any outer segment is evaluated.
GATES = ("pair", "support3", "support4", "component_pair3")
FALLBACK_MIN_SCORES = (0.56, 0.58, 0.60, 0.62, 0.64)
FALLBACK_MIN_MARGINS = (0.00, 0.04, 0.08)

BASELINE = {
    "candidate": "v189_baseline_pair_fb0.62_m0.08_retry_any_after2_m0.06",
    "gate": "pair",
    "fallback_min_score": 0.62,
    "fallback_min_margin": 0.08,
}
SEGMENTS = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
OUTER_SEGMENTS = SEGMENTS[1:]


def _candidate_name(gate: str, min_score: float, min_margin: float) -> str:
    return f"gate_{gate}__fb{min_score:.2f}__m{min_margin:.2f}"


def _prepare_factory(
    gate: str,
    fallback_min_score: float,
    fallback_min_margin: float,
):
    """Build one frozen, causal V92+V166-style initial selector."""

    policy = v162.POLICY

    def prepare(frame: pd.DataFrame) -> dict:
        prepared = v92._prepare(frame, policy)
        context = prepared["context"]
        score = prepared["scores"]
        symbols = context.symbols
        allowed = v188._consistency_gate(context, gate)
        initial = np.full(context.n_times, -1, dtype=np.int32)
        hours = [timestamp.hour // 4 for timestamp in context.times]

        # This is V92's fixed policy threshold logic with the consistency gate
        # inserted before selection.  It uses no labels or future bars.
        for time_index in range(context.n_times):
            lo = int(context.starts[time_index])
            hi = min(int(context.ends[time_index]), len(score))
            thresholds = np.asarray(
                [
                    float(policy["initial_thresholds"][str(symbol)])
                    for symbol in symbols[lo:hi]
                ],
                dtype=float,
            )
            for adjustment in policy["adjustments"]:
                if int(adjustment["hour_block_utc"]) != int(hours[time_index]):
                    continue
                thresholds[
                    symbols[lo:hi] == str(adjustment["symbol"])
                ] += float(adjustment["delta"])
            eligible = np.flatnonzero(
                allowed[lo:hi]
                & np.isfinite(score[lo:hi])
                & (score[lo:hi] >= thresholds)
            )
            if len(eligible):
                initial[time_index] = lo + int(
                    eligible[np.argmax(score[lo:hi][eligible])]
                )

        # V166's fallback is deliberately not consistency-gated: it repairs
        # capacity only when the primary consensus candidate is absent.
        fallback_times: set[pd.Timestamp] = set()
        for time_index in range(context.n_times):
            if int(initial[time_index]) >= 0:
                continue
            lo = int(context.starts[time_index])
            hi = min(int(context.ends[time_index]), len(score))
            values = score[lo:hi]
            if len(values) < 2 or not np.all(np.isfinite(values)):
                continue
            order = np.argsort(values)[::-1]
            best = int(order[0])
            second = int(order[1])
            if (
                float(values[best]) >= float(fallback_min_score)
                and float(values[best] - values[second])
                >= float(fallback_min_margin)
            ):
                initial[time_index] = lo + best
                fallback_times.add(pd.Timestamp(context.times[time_index]))
        prepared["initial_candidates"] = initial
        prepared["fallback_times"] = fallback_times
        return prepared

    return prepare


def _simulate(frame: pd.DataFrame, candidate: dict):
    """Replay the fixed V189 route using one candidate initial selector."""

    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _prepare_factory(
        str(candidate["gate"]),
        float(candidate["fallback_min_score"]),
        float(candidate["fallback_min_margin"]),
    )
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _row(candidate: dict, frame: pd.DataFrame, segment: str) -> dict:
    stats, _ = _simulate(frame, candidate)
    return {
        "candidate": str(candidate["candidate"]),
        "gate": str(candidate["gate"]),
        "fallback_min_score": float(candidate["fallback_min_score"]),
        "fallback_min_margin": float(candidate["fallback_min_margin"]),
        "segment": segment,
        **_prefix("stats", stats),
    }


def _make_candidates() -> list[dict]:
    candidates = []
    for gate in GATES:
        for min_score in FALLBACK_MIN_SCORES:
            for min_margin in FALLBACK_MIN_MARGINS:
                candidates.append(
                    {
                        "candidate": _candidate_name(gate, min_score, min_margin),
                        "gate": gate,
                        "fallback_min_score": float(min_score),
                        "fallback_min_margin": float(min_margin),
                    }
                )
    return candidates


def _select_on_early(inner: pd.DataFrame) -> pd.Series:
    eligible = inner[
        inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else inner.copy()
    return pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "fallback_min_score",
            "fallback_min_margin",
        ],
        ascending=[True, True, False, False, False, False],
    ).iloc[0]


def _baseline_candidate() -> dict:
    return dict(BASELINE)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    raw_segments = v173._load_segments()
    component_segments = v188._load_components(raw_segments)
    frames = {
        segment: v188._variant_frame(frame, "baseline75")
        for segment, frame in component_segments.items()
    }
    validation_early, validation_late = v92._split_validation(
        frames["validation_first"]
    )
    eval_frames = {
        "validation_first_early": validation_early,
        "validation_first_late": validation_late,
        "validation_second": frames["validation_second"],
        "old_oos": frames["old_oos"],
        "recent": frames["recent"],
    }

    candidates = _make_candidates()
    inner_rows = [
        _row(candidate, eval_frames["validation_first_early"], "validation_first_early")
        for candidate in candidates
    ]
    inner = pd.DataFrame(inner_rows)
    selected_row = _select_on_early(inner)
    selected_name = str(selected_row["candidate"])
    selected = next(item for item in candidates if item["candidate"] == selected_name)

    # Evaluate all predeclared candidates on the outer windows only for a
    # diagnostic frontier.  Selection remains based exclusively on inner.
    outer_rows: list[dict] = []
    for candidate in candidates:
        for segment in OUTER_SEGMENTS:
            row = _row(candidate, eval_frames[segment], segment)
            row["selected_on_early_validation"] = int(
                candidate["candidate"] == selected_name
            )
            outer_rows.append(row)
    outer_frontier = pd.DataFrame(outer_rows)

    baseline_rows = []
    for segment in OUTER_SEGMENTS:
        stats, _ = _simulate(eval_frames[segment], _baseline_candidate())
        baseline_rows.append(
            {
                "holdout": segment,
                **_prefix("baseline", stats),
            }
        )
    baseline = pd.DataFrame(baseline_rows)

    selected_outer = outer_frontier[
        outer_frontier["candidate"].eq(selected_name)
    ].merge(baseline, left_on="segment", right_on="holdout", how="left")
    capacity_ok = bool(
        selected_outer["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    zero_five_loss = bool(
        selected_outer["stats_failed_campaigns"].eq(0).all()
    )
    no_worse = bool(
        (
            selected_outer["stats_failed_campaigns"]
            <= selected_outer["baseline_failed_campaigns"]
        ).all()
        and (
            selected_outer["stats_incomplete_campaigns"]
            <= selected_outer["baseline_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            selected_outer["stats_failed_campaigns"]
            < selected_outer["baseline_failed_campaigns"]
        ).any()
        or (
            selected_outer["stats_incomplete_campaigns"]
            < selected_outer["baseline_incomplete_campaigns"]
        ).any()
    )
    promotion_guard = bool(capacity_ok and zero_five_loss and no_worse and strict)

    # Hard-risk diagnostics over the complete predeclared frontier.  These
    # are not used to select a candidate, but make the unattainable boundary
    # explicit instead of hiding it behind the inner-validation winner.
    grouped = outer_frontier.groupby("candidate", as_index=False).agg(
        outer_min_capacity_per_day=("stats_initial_signals_per_day", "min"),
        outer_max_failed_campaigns=("stats_failed_campaigns", "max"),
        outer_sum_failed_campaigns=("stats_failed_campaigns", "sum"),
        outer_max_incomplete_campaigns=("stats_incomplete_campaigns", "max"),
        outer_min_first_accuracy=("stats_first_accuracy", "min"),
    )
    grouped["outer_capacity_ok"] = grouped["outer_min_capacity_per_day"].ge(
        TARGET_INITIAL_PER_DAY
    ).astype(int)
    grouped["outer_zero_five_loss"] = grouped["outer_max_failed_campaigns"].eq(0).astype(int)
    grouped["outer_hard_target_ok"] = (
        grouped["outer_capacity_ok"].eq(1)
        & grouped["outer_zero_five_loss"].eq(1)
    ).astype(int)
    inner = inner.merge(grouped, on="candidate", how="left")
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    outer_frontier["selected_candidate"] = outer_frontier["candidate"].eq(selected_name).astype(int)

    promoted = selected_name if promotion_guard else "v189_baseline"
    inner["promotion_guard"] = int(promotion_guard)
    outer_frontier["promotion_guard"] = int(promotion_guard)

    inner.to_csv(
        RESULTS_DIR / "nested_early_frontier_v191.csv",
        index=False,
        encoding="utf-8-sig",
    )
    outer_frontier.to_csv(
        RESULTS_DIR / "nested_outer_frontier_v191.csv",
        index=False,
        encoding="utf-8-sig",
    )
    selected_outer.to_csv(
        RESULTS_DIR / "selected_outer_comparison_v191.csv",
        index=False,
        encoding="utf-8-sig",
    )

    metadata = {
        "version": "V191",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "model_variant": "baseline75",
        "selection_segment": "validation_first_early",
        "outer_segments": list(OUTER_SEGMENTS),
        "candidate_count": len(candidates),
        "gates": list(GATES),
        "fallback_min_scores": list(FALLBACK_MIN_SCORES),
        "fallback_min_margins": list(FALLBACK_MIN_MARGINS),
        "retry_config": RETRY_CONFIG,
        "retry_margin": RETRY_MARGIN,
        "selected_candidate": selected_name,
        "capacity_ok": capacity_ok,
        "zero_five_loss": zero_five_loss,
        "no_worse_than_v189": no_worse,
        "strict_improvement": strict,
        "promotion_guard": promotion_guard,
        "promoted": promoted,
    }
    (RESULTS_DIR / "run_metadata_v191.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    selected_outer_display = selected_outer[
        [
            "segment",
            "stats_initial_signals_per_day",
            "stats_first_accuracy",
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "baseline_initial_signals_per_day",
            "baseline_first_accuracy",
            "baseline_failed_campaigns",
            "baseline_incomplete_campaigns",
        ]
    ].copy()
    report = [
        "# 严格10m一致性门槛与回退阈值嵌套扫描 V191",
        "",
        "V191冻结V189的补仓路线（any_after2、margin=0.06），只扫描首单的一致性门槛和容量回退阈值。候选总数为 "
        f"{len(candidates)} 个；只在 validation_first 的最早子段选择，后续四个时间窗口只做外部检验。",
        "",
        f"最早验证选择：`{selected_name}`。",
        f"容量保护：`{'PASS' if capacity_ok else 'FAIL'}`；五连错为零：`{'PASS' if zero_five_loss else 'FAIL'}`；"
        f"相对V189不恶化：`{'PASS' if no_worse else 'FAIL'}`；严格改善：`{'PASS' if strict else 'FAIL'}`。",
        f"新规则晋级：`{'PASS' if promotion_guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        selected_outer_display.to_markdown(index=False, floatfmt=".4f"),
        "",
        "`nested_early_frontier_v191.csv` 是内层选择前沿；`nested_outer_frontier_v191.csv` 是所有预声明候选的外层风险诊断，不参与选择。",
        "若外层没有同时满足容量和五连错为零，不能把局部验证结果当作安全执行规则。",
    ]
    (RESULTS_DIR / "REPORT_V191.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )

    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "capacity_ok": capacity_ok,
                "zero_five_loss": zero_five_loss,
                "no_worse_than_v189": no_worse,
                "strict_improvement": strict,
                "promotion_guard": promotion_guard,
                "promoted": promoted,
                "selected_outer": selected_outer_display.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
