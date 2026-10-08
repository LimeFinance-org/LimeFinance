#!/usr/bin/env python3
"""V165: small predeclared retry-route/threshold frontier.

The V93 initial policy is frozen.  This probe only varies the next 10m order
after a settled loss: keep the current asset, prefer the other asset in the
same direction, or prefer the other asset in the opposite direction.  The
two latter actions have an explicit fallback to the frozen current-asset
candidate so that a hedge cannot silently reduce the order rate.

All candidates use the strict V162 10m controller: one global order at a time,
the next decision only after the previous 10m result, and five total attempts.
The route and retry threshold are selected from the two chronological
validation halves; old OOS and the recent extension are guards only.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v165"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5

# Declared before any segment is evaluated.  The values are intentionally
# coarse; a finer grid would add selection degrees of freedom without a clear
# causal hypothesis.
RETRY_THRESHOLDS = (0.52, 0.53, 0.54, 0.55, 0.56)
ROUTES: dict[str, tuple[str, str, str, str]] = {
    "baseline_current": ("current",) * 4,
    "hedge_all": ("hedge_or_current",) * 4,
    "hedge_late": ("current", "current", "hedge_or_current", "hedge_or_current"),
    "hedge_alternating": (
        "current",
        "hedge_or_current",
        "current",
        "hedge_or_current",
    ),
    "other_same_fallback": ("other_same_or_current",) * 4,
    "other_opposite_fallback": ("other_opposite_or_current",) * 4,
}

ORIGINAL_CHOOSE = v162._choose


def _extended_choose(
    prepared: dict,
    time_index: int,
    action: str,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    """Add explicit fallback actions without changing V162's base rules."""
    if action in {"other_same_or_current", "other_opposite_or_current"}:
        base_action = action.removesuffix("_or_current")
        selected = ORIGINAL_CHOOSE(
            prepared,
            time_index,
            base_action,
            previous_direction,
            previous_symbol,
        )
        if selected >= 0:
            return selected
        return ORIGINAL_CHOOSE(
            prepared,
            time_index,
            "current",
            previous_direction,
            previous_symbol,
        )
    return ORIGINAL_CHOOSE(
        prepared,
        time_index,
        action,
        previous_direction,
        previous_symbol,
    )


def _simulate(
    frame: pd.DataFrame,
    route: tuple[str, str, str, str],
    retry_threshold: float,
    *,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Run V162 with one declared threshold and one declared route."""
    old_threshold = v162.RETRY_THRESHOLD
    old_choose = v162._choose
    v162.RETRY_THRESHOLD = float(retry_threshold)
    v162._choose = _extended_choose
    try:
        return v162._simulate(frame, route, with_routes=with_routes)
    finally:
        v162.RETRY_THRESHOLD = old_threshold
        v162._choose = old_choose


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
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


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    rows: list[dict] = []
    audits: dict[tuple[str, float, str], pd.DataFrame] = {}

    for route_name, route in ROUTES.items():
        for threshold in RETRY_THRESHOLDS:
            row: dict = {
                "route": route_name,
                "route_actions": "/".join(route),
                "retry_threshold": threshold,
            }
            for segment, frame in segments.items():
                stats, audit = _simulate(frame, route, threshold, with_routes=True)
                row.update(_prefix(segment, stats))
                audits[(route_name, threshold, segment)] = audit
            rows.append(row)

    frontier = pd.DataFrame(rows)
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
    chosen = pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_first_first_accuracy",
            "validation_first_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]

    baseline = frontier[
        frontier["route"].eq("baseline_current")
        & frontier["retry_threshold"].eq(0.54)
    ].iloc[0]
    segment_names = ("validation_first", "validation_second", "old_oos", "recent")
    capacity_ok = all(
        float(chosen[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in segment_names
    )
    no_worse = all(
        int(chosen[f"{segment}_failed_campaigns"])
        <= int(baseline[f"{segment}_failed_campaigns"])
        and int(chosen[f"{segment}_incomplete_campaigns"])
        <= int(baseline[f"{segment}_incomplete_campaigns"])
        for segment in segment_names
    )
    strict_improvement = any(
        int(chosen[f"{segment}_failed_campaigns"])
        < int(baseline[f"{segment}_failed_campaigns"])
        for segment in segment_names
    )
    guard = bool(capacity_ok and no_worse and strict_improvement)
    promoted_route = str(chosen["route"] if guard else "baseline_current")
    promoted_threshold = float(chosen["retry_threshold"] if guard else 0.54)

    frontier["selected_on_validation"] = (
        frontier["route"].eq(str(chosen["route"]))
        & frontier["retry_threshold"].eq(float(chosen["retry_threshold"]))
    ).astype(int)
    frontier["promoted"] = (
        frontier["route"].eq(promoted_route)
        & frontier["retry_threshold"].eq(promoted_threshold)
    ).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "retry_route_threshold_frontier_v165.csv",
        index=False,
        encoding="utf-8-sig",
    )

    for segment in segments:
        audit = audits[(promoted_route, promoted_threshold, segment)].copy()
        audit.insert(0, "route", promoted_route)
        audit.insert(1, "retry_threshold", promoted_threshold)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v165.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m补仓路线/门槛小前沿 V165",
        "",
        "首单完全冻结V93；只在上一笔10m结算错误后，测试预先固定的跨资产同向/反向路线与0.52--0.56补仓门槛。所有路线仍一槽一单、等待结果、最多5笔。",
        f"validation选择：`{chosen['route']} @ {float(chosen['retry_threshold']):.2f}`；容量：`{capacity_ok}`；不变差：`{no_worse}`；严格改善：`{strict_improvement}`；实际保留：`{promoted_route} @ {promoted_threshold:.2f}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "旧OOS和最新窗口只作外层保护，不参与选择；未通过保护的组合不进入推荐。",
    ]
    (RESULTS_DIR / "REPORT_V165.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v165.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "routes": {key: list(value) for key, value in ROUTES.items()},
                "validation_selected_route": str(chosen["route"]),
                "validation_selected_retry_threshold": float(chosen["retry_threshold"]),
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "promoted_route": promoted_route,
                "promoted_retry_threshold": promoted_threshold,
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
                "selected": {
                    "route": str(chosen["route"]),
                    "retry_threshold": float(chosen["retry_threshold"]),
                },
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "promoted": {
                    "route": promoted_route,
                    "retry_threshold": promoted_threshold,
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
