#!/usr/bin/env python3
"""V166: high-confidence non-consensus capacity replenishment.

V93 remains the primary policy.  It opens only when BTCUSDT and ETHUSDT have
the same 10m model direction and the frozen V93 score threshold is met.  If
that consensus candidate is absent, V166 may use one predeclared fallback:
the stronger single-asset 10m candidate must have p_correct >= 0.62 and must
lead the other asset by at least 0.08.  The fallback is therefore a capacity
repair, not a change to an already selected V93 campaign.

The retry route, one-global-order controller, settlement ordering and five
total-attempt limit are frozen to V162/V93.  The candidate is audited on the
two chronological validation halves, the old OOS window and the independent
recent window.  It is not allowed to replace V93 if it increases a five-loss
campaign or an incomplete campaign.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v166"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
FALLBACK_MIN_SCORE = 0.62
FALLBACK_MIN_MARGIN = 0.08
ROUTE = ("current",) * (MAX_ATTEMPTS - 1)
SEGMENT_NAMES = ("validation_first", "validation_second", "old_oos", "recent")

ORIGINAL_PREPARE = v162._prepare


def _fallback_candidates(prepared: dict) -> tuple[np.ndarray, set[pd.Timestamp]]:
    """Return V93 candidates plus a fixed high-confidence fallback."""
    context = prepared["context"]
    scores = prepared["scores"]
    initial = prepared["initial_candidates"].copy()
    fallback_times: set[pd.Timestamp] = set()
    for time_index in range(context.n_times):
        if int(initial[time_index]) >= 0:
            continue
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        values = scores[lo:hi]
        if len(values) < 2 or not np.all(np.isfinite(values)):
            continue
        order = np.argsort(values)[::-1]
        best = int(order[0])
        second = int(order[1])
        if (
            float(values[best]) >= FALLBACK_MIN_SCORE
            and float(values[best] - values[second]) >= FALLBACK_MIN_MARGIN
        ):
            initial[time_index] = lo + best
            fallback_times.add(pd.Timestamp(context.times[time_index]))
    return initial, fallback_times


def _prepare_with_fallback(frame: pd.DataFrame) -> dict:
    prepared = v92._prepare(frame, v162.POLICY)
    initial, fallback_times = _fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate_candidate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    old_prepare = v162._prepare
    v162._prepare = _prepare_with_fallback
    try:
        return v162._simulate(frame, ROUTE, with_routes=True)
    finally:
        v162._prepare = old_prepare


def _simulate_baseline(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    v162._prepare = ORIGINAL_PREPARE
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


def _annotate_fallback(audit: pd.DataFrame, frame: pd.DataFrame) -> pd.DataFrame:
    prepared = _prepare_with_fallback(frame)
    fallback_times = prepared["fallback_times"]
    output = audit.copy()
    output.insert(
        1,
        "initial_selection",
        np.where(
            pd.to_datetime(output["initial_time"], utc=True).isin(fallback_times),
            "high_confidence_single_asset_fallback",
            "v93_consensus",
        ),
    )
    return output


def _accuracy_buckets(audits: dict[str, pd.DataFrame]) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    edges = [0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.65, 0.70, 1.01]
    labels = [
        "0.50-0.52",
        "0.52-0.54",
        "0.54-0.56",
        "0.56-0.58",
        "0.58-0.60",
        "0.60-0.62",
        "0.62-0.65",
        "0.65-0.70",
        "0.70+",
    ]
    for segment, audit in audits.items():
        if audit.empty:
            continue
        work = audit.copy()
        work["score_bucket"] = pd.cut(
            work["initial_p_correct"].astype(float),
            bins=edges,
            labels=labels,
            right=False,
            include_lowest=True,
        )
        grouped = work.groupby(
            ["initial_selection", "score_bucket"], observed=False, dropna=False
        ).agg(
            signals=("initial_time", "size"),
            first_correct=("first_correct", "sum"),
            first_accuracy=("first_correct", "mean"),
            five_loss_campaigns=("failure_after_5", "sum"),
        ).reset_index()
        grouped.insert(0, "segment", segment)
        pieces.append(grouped)
    return pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame()


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    candidate_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    candidate_audits: dict[str, pd.DataFrame] = {}
    fallback_counts: dict[str, int] = {}

    rows: list[dict] = []
    for segment, frame in segments.items():
        candidate, candidate_audit = _simulate_candidate(frame)
        baseline, _ = _simulate_baseline(frame)
        candidate_stats[segment] = candidate
        baseline_stats[segment] = baseline
        annotated = _annotate_fallback(candidate_audit, frame)
        candidate_audits[segment] = annotated
        fallback_counts[segment] = int(
            annotated["initial_selection"].eq(
                "high_confidence_single_asset_fallback"
            ).sum()
        )
        annotated.insert(0, "configuration", "capacity_replenish_v166")
        annotated.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v166.csv",
            index=False,
            encoding="utf-8-sig",
        )
        rows.append(
            {
                "configuration": "capacity_replenish_v166",
                "segment": segment,
                **_prefix("candidate", candidate),
                **_prefix("baseline", baseline),
                "fallback_initial_signals": fallback_counts[segment],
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
    # This is deliberately a capacity repair.  It is not allowed to claim a
    # risk upgrade merely because the extra high-confidence signals increase
    # the count; five-loss protection remains a separate hard gate.
    promoted = "capacity_replenish_v166" if capacity_ok and no_worse else "baseline_v93"
    frontier["capacity_ok"] = int(capacity_ok)
    frontier["no_worse"] = int(no_worse)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "capacity_replenish_frontier_v166.csv",
        index=False,
        encoding="utf-8-sig",
    )
    buckets = _accuracy_buckets(candidate_audits)
    buckets.to_csv(
        RESULTS_DIR / "signal_accuracy_buckets_v166.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report = [
        "# 严格10m高置信度单资产容量修复 V166",
        "",
        "V93同向共识首单、当前资产补仓路线、单线程结算和最多5笔总尝试全部冻结。仅当V93共识首单在该10m槽位不存在时，才启用一个固定的单资产高置信度候选。",
        f"固定回退条件：`p_correct >= {FALLBACK_MIN_SCORE:.2f}` 且两资产置信度差 `>= {FALLBACK_MIN_MARGIN:.2f}`。",
        f"容量保护：`{capacity_ok}`；五连错/未完成不变差：`{no_worse}`；实际用途：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "该规则是容量修复，不把五笔100%当作已证明；旧OOS与最新窗口仅用于外层审计，不能据此保证未来零五连错。",
    ]
    (RESULTS_DIR / "REPORT_V166.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v166.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "primary_policy": "V93 frozen consensus initial candidate",
                "retry_route": list(ROUTE),
                "fallback_min_score": FALLBACK_MIN_SCORE,
                "fallback_min_margin": FALLBACK_MIN_MARGIN,
                "capacity_ok": bool(capacity_ok),
                "no_worse": bool(no_worse),
                "promoted": promoted,
                "fallback_initial_signals": fallback_counts,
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
                "promoted": promoted,
                "fallback_initial_signals": fallback_counts,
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
