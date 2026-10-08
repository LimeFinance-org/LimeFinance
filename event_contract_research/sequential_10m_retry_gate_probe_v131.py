#!/usr/bin/env python3
"""V131: retry-gate probe for direction-aware candidate selection.

This is a narrow continuation of V130.  The V93 initial candidate and every
model score are frozen.  Only the retry candidate pool is compared under the
same-direction gate and no gate.  The no-gate branch is allowed only after a
loss, so it cannot increase the initial signal count or weaken initial
consensus.  V130's small direction-aware route family remains fixed.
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

import sequential_10m_direction_aware_retry_v130 as v130  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v131"
TARGET_INITIAL_PER_DAY = v130.TARGET_INITIAL_PER_DAY
RETRY_GATES = ("symbol_same_direction", "none")
RETRY_THRESHOLDS = v130.RETRY_THRESHOLDS
ROUTES = v130.ROUTES


def _prepare(frame: pd.DataFrame, retry_threshold: float, retry_gate: str) -> dict:
    prepared = v130._prepare(frame, retry_threshold)
    context = prepared["context"]
    score = prepared["scores"]
    prepared["retry_gate"] = retry_gate
    prepared["retry_eligible"] = (
        context.gate_mask(v130.MODEL_NAME, retry_gate)
        & np.isfinite(score)
        & (score >= float(retry_threshold))
    )
    return prepared


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _route_name(route: tuple[str, ...]) -> str:
    return "/".join(route)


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
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent = v130._load_frames()
    validation_first, validation_second = v130._split_validation(validation)
    rows: list[dict] = []
    routes = {_route_name(route): route for route in ROUTES}
    for retry_gate in RETRY_GATES:
        for retry_threshold in RETRY_THRESHOLDS:
            for route in ROUTES:
                route_name = _route_name(route)
                first, _ = v130._simulate(_prepare(validation_first, retry_threshold, retry_gate), route)
                second, _ = v130._simulate(_prepare(validation_second, retry_threshold, retry_gate), route)
                full, _ = v130._simulate(_prepare(validation, retry_threshold, retry_gate), route)
                old, _ = v130._simulate(_prepare(old_oos, retry_threshold, retry_gate), route)
                recent_stats, _ = v130._simulate(_prepare(recent, retry_threshold, retry_gate), route)
                rows.append(
                    {
                        "retry_gate": retry_gate,
                        "retry_threshold": float(retry_threshold),
                        "route": route_name,
                        **_prefix("validation_first", first),
                        **_prefix("validation_second", second),
                        **_prefix("validation_full", full),
                        **_prefix("old_oos", old),
                        **_prefix("recent", recent_stats),
                    }
                )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[
        frontier["retry_gate"].eq("symbol_same_direction")
        & frontier["retry_threshold"].eq(0.54)
        & frontier["route"].eq(_route_name(ROUTES[0]))
    ].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    promoted = chosen if guard else baseline
    promoted_route = routes[str(promoted["route"])]
    old_audit = v130._simulate(_prepare(old_oos, float(promoted["retry_threshold"]), str(promoted["retry_gate"])), promoted_route, True)[1]
    recent_audit = v130._simulate(_prepare(recent, float(promoted["retry_threshold"]), str(promoted["retry_gate"])), promoted_route, True)[1]
    old_audit.insert(0, "policy", f"v131_{promoted['retry_gate']}_r{float(promoted['retry_threshold']):.2f}_{promoted['route']}")
    recent_audit.insert(0, "policy", f"v131_{promoted['retry_gate']}_r{float(promoted['retry_threshold']):.2f}_{promoted['route']}")
    old_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_old_oos_v131.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_recent_v131.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["retry_gate"].eq(chosen["retry_gate"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["route"].eq(chosen["route"])
    ).astype(int)
    frontier["promoted"] = (
        frontier["retry_gate"].eq(promoted["retry_gate"])
        & frontier["retry_threshold"].eq(promoted["retry_threshold"])
        & frontier["route"].eq(promoted["route"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_gate_frontier_v131.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m补仓候选门控探针 V131",
        "",
        "V131冻结V93初始信号、因果模型和最多5笔状态机；仅在首单错误后，对V130方向感知候选比较同向门控与无门控。初始信号仍必须通过BTC/ETH同向门控。",
        "选择只使用validation前后两段；旧OOS和最新窗口仅用于保护。",
        "",
        f"validation选择：retry_gate=`{chosen['retry_gate']}`，retry=`{float(chosen['retry_threshold']):.2f}`，route=`{chosen['route']}`；独立保护：`{'PASS' if guard else 'FAIL'}`；实际保留：retry_gate=`{promoted['retry_gate']}`，retry=`{float(promoted['retry_threshold']):.2f}`，route=`{promoted['route']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `retry_gate_frontier_v131.csv`；逐战役审计见 `signal_audit_promoted_old_oos_v131.csv` 和 `signal_audit_promoted_recent_v131.csv`。",
        "",
        "若无门控补仓没有同时改善历史与近期保护，则不改变V93。",
    ]
    (RESULTS_DIR / "REPORT_V131.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v131.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": v130.MAX_ATTEMPTS,
                "max_topups": v130.MAX_ATTEMPTS - 1,
                "initial_policy": v130.POLICY,
                "retry_gates": list(RETRY_GATES),
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "routes": [list(route) for route in ROUTES],
                "validation_selected_retry_gate": str(chosen["retry_gate"]),
                "validation_selected_retry_threshold": float(chosen["retry_threshold"]),
                "validation_selected_route": str(chosen["route"]),
                "independent_guard": guard,
                "promoted_retry_gate": str(promoted["retry_gate"]),
                "promoted_retry_threshold": float(promoted["retry_threshold"]),
                "promoted_route": str(promoted["route"]),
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
                "validation_selected_retry_gate": str(chosen["retry_gate"]),
                "validation_selected_retry_threshold": float(chosen["retry_threshold"]),
                "validation_selected_route": str(chosen["route"]),
                "independent_guard": guard,
                "promoted_retry_gate": str(promoted["retry_gate"]),
                "promoted_retry_threshold": float(promoted["retry_threshold"]),
                "promoted_route": str(promoted["route"]),
                "old_oos_failed_campaigns": int(promoted["old_oos_failed_campaigns"]),
                "old_oos_initial_signals_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "recent_failed_campaigns": int(promoted["recent_failed_campaigns"]),
                "recent_initial_signals_per_day": float(promoted["recent_initial_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
