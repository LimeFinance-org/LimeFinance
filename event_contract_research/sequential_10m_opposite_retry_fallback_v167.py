#!/usr/bin/env python3
"""V167: high-confidence opposite-direction retry fallback.

V167 starts from the fixed V166 capacity-repair initial selector.  During a
campaign, the frozen V93/V162 current-direction retry is tried first.  Only
when no current-direction retry candidate exists in the settled next 10m
slot, V167 may use the strongest available 10m row whose model direction is
opposite to the previous executed direction and whose p_correct is at least
0.56.

This is deliberately a fallback, not an unconditional flip: an existing
current-direction candidate is never replaced.  There is one global order,
the next decision follows settlement, and each campaign has five total
attempts.  The fixed threshold is audited on both validation halves, old OOS
and the recent independent window.  A development-coverage guard requires
the fallback to have actually occurred in each validation half and in old
OOS before it can be considered for promotion.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v167"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
OPPOSITE_RETRY_MIN_SCORE = 0.56
ROUTE = ("current",) * (MAX_ATTEMPTS - 1)
SEGMENT_NAMES = ("validation_first", "validation_second", "old_oos", "recent")
DEVELOPMENT_SEGMENTS = ("validation_first", "validation_second", "old_oos")

ORIGINAL_PREPARE = v162._prepare
ORIGINAL_CHOOSE = v162._choose
LAST_RETRY_FALLBACK_TIMES: set[pd.Timestamp] = set()


def _choose_with_opposite_fallback(
    prepared: dict,
    time_index: int,
    action: str,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    """Try V162 current-direction selection, then a fixed opposite fallback."""
    global LAST_RETRY_FALLBACK_TIMES
    selected = ORIGINAL_CHOOSE(
        prepared,
        time_index,
        action,
        previous_direction,
        previous_symbol,
    )
    if selected >= 0 or action != "current":
        return selected

    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    lo = int(context.starts[time_index])
    hi = int(context.ends[time_index])
    values = scores[lo:hi]
    if len(values) < 2 or not np.all(np.isfinite(values)):
        return -1
    order = np.argsort(values)[::-1]
    best = int(order[0])
    if (
        float(values[best]) >= OPPOSITE_RETRY_MIN_SCORE
        and int(base_preds[lo + best]) != int(previous_direction)
    ):
        LAST_RETRY_FALLBACK_TIMES.add(pd.Timestamp(context.times[time_index]))
        return lo + best
    return -1


def _simulate_candidate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame, set[pd.Timestamp]]:
    global LAST_RETRY_FALLBACK_TIMES
    LAST_RETRY_FALLBACK_TIMES = set()
    old_prepare = v162._prepare
    old_choose = v162._choose
    v162._prepare = v166._prepare_with_fallback
    v162._choose = _choose_with_opposite_fallback
    try:
        stats, audit = v162._simulate(frame, ROUTE, with_routes=True)
        return stats, audit, set(LAST_RETRY_FALLBACK_TIMES)
    finally:
        v162._prepare = old_prepare
        v162._choose = old_choose


def _simulate_baseline(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    v162._prepare = ORIGINAL_PREPARE
    v162._choose = ORIGINAL_CHOOSE
    return v162._simulate(frame, ROUTE, with_routes=True)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    for frame in (validation, old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old,
        "recent": recent,
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _annotate_audit(
    audit: pd.DataFrame,
    frame: pd.DataFrame,
    retry_fallback_times: set[pd.Timestamp],
) -> pd.DataFrame:
    output = v166._annotate_fallback(audit, frame)
    output["retry_fallback_used"] = output["route_times"].map(
        lambda value: int(
            any(
                pd.Timestamp(item) in retry_fallback_times
                for item in str(value).split(";")
                if item
            )
        )
    )
    return output


def _accuracy_summary(audits: dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows: list[dict] = []
    for segment, audit in audits.items():
        for selection, group in audit.groupby(
            "initial_selection", dropna=False, observed=False
        ):
            rows.append(
                {
                    "segment": segment,
                    "initial_selection": selection,
                    "initial_signals": int(len(group)),
                    "first_correct": int(group["first_correct"].sum()),
                    "first_accuracy": float(group["first_correct"].mean()),
                    "five_loss_campaigns": int(group["failure_after_5"].sum()),
                    "retry_fallback_campaigns": int(
                        group["retry_fallback_used"].sum()
                    ),
                }
            )
    return pd.DataFrame(rows)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    candidate_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    candidate_audits: dict[str, pd.DataFrame] = {}
    retry_fallback_counts: dict[str, int] = {}
    rows: list[dict] = []

    for segment, frame in segments.items():
        candidate, raw_audit, retry_times = _simulate_candidate(frame)
        baseline, _ = _simulate_baseline(frame)
        candidate_stats[segment] = candidate
        baseline_stats[segment] = baseline
        annotated = _annotate_audit(raw_audit, frame, retry_times)
        candidate_audits[segment] = annotated
        retry_fallback_counts[segment] = int(annotated["retry_fallback_used"].sum())
        annotated.insert(0, "configuration", "opposite_retry_fallback_v167")
        annotated.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v167.csv",
            index=False,
            encoding="utf-8-sig",
        )
        rows.append(
            {
                "configuration": "opposite_retry_fallback_v167",
                "segment": segment,
                **_prefix("candidate", candidate),
                **_prefix("baseline", baseline),
                "retry_fallback_campaigns": retry_fallback_counts[segment],
            }
        )

    frontier = pd.DataFrame(rows)
    capacity_ok = all(
        float(candidate_stats[name]["initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for name in SEGMENT_NAMES
    )
    no_worse = all(
        int(candidate_stats[name]["failed_campaigns"])
        <= int(baseline_stats[name]["failed_campaigns"])
        and int(candidate_stats[name]["incomplete_campaigns"])
        <= int(baseline_stats[name]["incomplete_campaigns"])
        for name in SEGMENT_NAMES
    )
    strict_improvement = any(
        int(candidate_stats[name]["failed_campaigns"])
        < int(baseline_stats[name]["failed_campaigns"])
        for name in SEGMENT_NAMES
    )
    development_coverage = all(
        retry_fallback_counts[name] > 0 for name in DEVELOPMENT_SEGMENTS
    )
    guard = bool(capacity_ok and no_worse and strict_improvement and development_coverage)
    promoted = "opposite_retry_fallback_v167" if guard else "capacity_replenish_v166"
    frontier["capacity_ok"] = int(capacity_ok)
    frontier["no_worse"] = int(no_worse)
    frontier["strict_improvement"] = int(strict_improvement)
    frontier["development_coverage"] = int(development_coverage)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "opposite_retry_fallback_frontier_v167.csv",
        index=False,
        encoding="utf-8-sig",
    )
    summary = _accuracy_summary(candidate_audits)
    summary.to_csv(
        RESULTS_DIR / "signal_accuracy_summary_v167.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report = [
        "# 严格10m高置信度反向补仓回退 V167",
        "",
        "首单沿用V166的固定高置信度单资产容量修复；补仓先执行V93/V162当前方向，只有当前方向在结算后的下一10m槽位无候选时，才允许模型方向相反且 `p_correct >= 0.56` 的单资产候选。",
        f"四段容量：`{capacity_ok}`；五连错/未完成不变差：`{no_worse}`；存在严格失败改善：`{strict_improvement}`；开发段触发覆盖：`{development_coverage}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        summary.to_markdown(index=False, floatfmt=".4f"),
        "",
        "该规则仍不能把历史回测当成未来100%保证；若实际接入，应继续用新增时间窗口监控反向回退是否稳定，而不是继续细化阈值。",
    ]
    (RESULTS_DIR / "REPORT_V167.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v167.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_policy": "V166 frozen high-confidence fallback",
                "retry_primary_policy": "V93/V162 current direction",
                "retry_fallback": "opposite model direction, any exact BTCUSDT/ETHUSDT row",
                "opposite_retry_min_score": OPPOSITE_RETRY_MIN_SCORE,
                "capacity_ok": bool(capacity_ok),
                "no_worse": bool(no_worse),
                "strict_improvement": bool(strict_improvement),
                "development_coverage": bool(development_coverage),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "retry_fallback_campaigns": retry_fallback_counts,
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
                "capacity_ok": bool(capacity_ok),
                "no_worse": bool(no_worse),
                "strict_improvement": bool(strict_improvement),
                "development_coverage": bool(development_coverage),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "retry_fallback_campaigns": retry_fallback_counts,
                "segments": {
                    name: {
                        "candidate": candidate_stats[name],
                        "baseline": baseline_stats[name],
                    }
                    for name in SEGMENT_NAMES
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
