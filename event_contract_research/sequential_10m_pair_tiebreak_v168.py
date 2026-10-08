#!/usr/bin/env python3
"""V168: a small, predeclared BTC/ETH relative-strength tie-break probe.

The V167 controller is frozen.  This probe changes only the initial asset
chosen when both exact BTCUSDT/ETHUSDT rows already pass the V93 consensus
gate, their model scores are within a fixed 0.02, and a causal three-bar
relative-return tie-break is available.  It tests one momentum and one
mean-reversion direction.  The high-confidence V166 capacity fallback and
V167 opposite retry fallback remain unchanged.

The two variants are selected only with the two chronological validation
halves.  Old OOS and the recent window are guards; no recent result is used
to choose the variant.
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

import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v168"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
TIE_BREAK_PERIOD = 3
TIE_BREAK_MARGIN = 0.02
ROUTE = ("current",) * (MAX_ATTEMPTS - 1)
SEGMENT_NAMES = ("validation_first", "validation_second", "old_oos", "recent")
DEVELOPMENT_SEGMENTS = ("validation_first", "validation_second")
POLICY = v162.POLICY

MODEL_COLUMNS = [
    "event_time",
    "symbol",
    "p_up__blend_candidate",
    "p_correct__blend_candidate",
    "predicted_label__blend_candidate",
]
VARIANTS = (
    {"name": "v167_frozen", "tie_break": "none"},
    {"name": "relative_leader_margin002_p3", "tie_break": "leader"},
    {"name": "relative_mean_reversion_margin002_p3", "tie_break": "mean_reversion"},
)


def _load_segments() -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (events, validation, old_oos, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    predictions = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old_oos,
        "recent": recent,
    }
    segments: dict[str, pd.DataFrame] = {}
    for name, prediction in predictions.items():
        attached = events.merge(
            prediction[MODEL_COLUMNS].drop_duplicates(["event_time", "symbol"]),
            on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
        segments[name] = attached.sort_values(
            ["event_time", "symbol"]
        ).reset_index(drop=True)
    return segments


def _initial_candidates(prepared: dict, tie_break: str) -> np.ndarray:
    """Build V93 initial candidates, then apply one fixed asset tie-break."""
    context = prepared["context"]
    work = context.frame
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    symbols = context.symbols
    result = np.full(context.n_times, -1, dtype=np.int32)
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times])
    cross = work[f"cross_return_diff_{TIE_BREAK_PERIOD}"].to_numpy(dtype=float)

    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        thresholds = np.asarray(
            [float(POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(hour_blocks[time_index]):
                thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= thresholds)
        )
        if not len(eligible):
            continue
        selected = int(eligible[np.argmax(scores[lo:hi][eligible])])
        if tie_break != "none" and len(eligible) >= 2:
            score_values = scores[lo:hi][eligible]
            aligned = (2 * base_preds[lo:hi] - 1) * cross[lo:hi]
            close_scores = float(np.max(score_values) - np.min(score_values)) <= TIE_BREAK_MARGIN
            finite_signal = np.isfinite(aligned[eligible]).all()
            if close_scores and finite_signal:
                if tie_break == "leader":
                    candidate = int(np.argmax(aligned[eligible]))
                    use_candidate = float(aligned[eligible[candidate]]) > 0.0
                elif tie_break == "mean_reversion":
                    candidate = int(np.argmin(aligned[eligible]))
                    use_candidate = float(aligned[eligible[candidate]]) < 0.0
                else:
                    raise ValueError(tie_break)
                if use_candidate:
                    selected = int(eligible[candidate])
        result[time_index] = lo + selected
    return result


def _prepare(frame: pd.DataFrame, tie_break: str) -> dict:
    prepared = v92._prepare(frame, POLICY)
    prepared["initial_candidates"] = _initial_candidates(prepared, tie_break)
    # Preserve the fixed V166 capacity repair after the tie-break.  It is only
    # allowed when the V93 candidate remains absent at that time slot.
    initial, fallback_times = v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, tie_break: str) -> dict:
    old_prepare = v162._prepare
    old_choose = v162._choose
    v162._prepare = lambda value: _prepare(value, tie_break)
    v162._choose = v167._choose_with_opposite_fallback
    v167.LAST_RETRY_FALLBACK_TIMES = set()
    try:
        stats, _ = v162._simulate(frame, ROUTE, with_routes=True)
        return stats
    finally:
        v162._prepare = old_prepare
        v162._choose = old_choose


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_first_first_accuracy",
            "validation_first_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    rows: list[dict] = []
    for variant in VARIANTS:
        row = {"variant": variant["name"], "tie_break": variant["tie_break"]}
        for segment, frame in segments.items():
            row.update(_prefix(segment, _simulate(frame, variant["tie_break"])))
        rows.append(row)

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("v167_frozen")].iloc[0]
    selected_name = str(chosen["variant"])
    selected = frontier[frontier["variant"].eq(selected_name)].iloc[0]

    capacity_ok = all(
        float(selected[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in SEGMENT_NAMES
    )
    no_worse = all(
        int(selected[f"{segment}_failed_campaigns"])
        <= int(baseline[f"{segment}_failed_campaigns"])
        and int(selected[f"{segment}_incomplete_campaigns"])
        <= int(baseline[f"{segment}_incomplete_campaigns"])
        for segment in SEGMENT_NAMES
    )
    validation_improvement = any(
        int(selected[f"{segment}_failed_campaigns"])
        < int(baseline[f"{segment}_failed_campaigns"])
        for segment in DEVELOPMENT_SEGMENTS
    )
    guard = bool(capacity_ok and no_worse and validation_improvement)
    promoted = selected_name if guard else "v167_frozen"
    frontier["selected_on_validation"] = frontier["variant"].eq(selected_name).astype(int)
    frontier["capacity_ok"] = int(capacity_ok)
    frontier["no_worse_vs_v167"] = int(no_worse)
    frontier["validation_failure_improvement"] = int(validation_improvement)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "pair_tiebreak_frontier_v168.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m BTC/ETH相对强弱选边负对照 V168",
        "",
        "V167的首单高置信度回退、补仓当前方向优先/反向回退、单线程结算和最多5笔全部冻结。",
        f"只测试：当两资产都通过V93同向门控且分数差不超过`{TIE_BREAK_MARGIN:.2f}`时，用已完成K线的3根10m相对收益做一次动量/均值回归选边；不满足条件时仍选模型分数最高者。",
        f"验证两段容量与失败改善：`{bool(capacity_ok)}` / `{bool(validation_improvement)}`；四段对V167不变差：`{bool(no_worse)}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "该探针只作负对照；未通过外层保护的变体不进入推荐规则。",
    ]
    (RESULTS_DIR / "REPORT_V168.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v168.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "tie_break_period_10m_bars": TIE_BREAK_PERIOD,
                "tie_break_margin": TIE_BREAK_MARGIN,
                "variants": list(VARIANTS),
                "validation_selected": selected_name,
                "outer_guard": guard,
                "promoted": promoted,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_selected": selected_name,
                "outer_guard": guard,
                "promoted": promoted,
                "frontier": frontier.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
