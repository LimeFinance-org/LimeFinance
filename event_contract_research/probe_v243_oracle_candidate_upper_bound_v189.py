#!/usr/bin/env python3
"""V243: future-label upper bounds for the frozen V189 candidate pool.

This is a diagnostic, not a deployable strategy.  It asks whether the
available V189-qualified rows contain a path to a five-attempt recovery at
all.  The oracle may inspect the current row's settled label when choosing
among candidates, but the audit still keeps one global order per 10m slot,
waits for each result, and stops at five total attempts.

Two increasingly generous bounds are measured:

* ``oracle_base_direction`` chooses a candidate whose existing model
  direction is correct whenever one is available in the pool;
* ``oracle_any_direction`` may execute the correct direction whenever any
  pooled row exists, which is deliberately stronger than the model can know.

Initial rows use the V189 initial threshold/gate and its fixed high-confidence
single-asset fallback.  Retry rows use the union of V189's ordinary retry
candidate pool and same-slot alternate candidates.  Results are not eligible
for promotion and are saved only to locate a hard candidate-pool bottleneck.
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
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v243"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
SEGMENTS = ("validation_first_early",) + HOLDOUTS
RETRY_THRESHOLD = float(v162.RETRY_THRESHOLD)


def _initial_pool(prepared: dict, time_index: int) -> np.ndarray:
    """All V189-qualified initial rows, plus the fixed V166 fallback."""

    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    hours = int(context.times[time_index].hour // 4)
    thresholds = np.asarray(
        [float(v162.POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols],
        dtype=float,
    )
    for adjustment in v162.POLICY["adjustments"]:
        if int(adjustment["hour_block_utc"]) == hours:
            thresholds[symbols == str(adjustment["symbol"])] += float(adjustment["delta"])
    ordinary = np.flatnonzero(
        gate
        & np.isfinite(scores)
        & (scores >= thresholds)
    ).astype(np.int32)
    if len(ordinary):
        return lo + ordinary

    # Keep the exact V166 fallback eligibility, but expose all rows only when
    # the ordinary consensus pool is empty (as the deployed route does).
    values = scores
    if len(values) >= 2 and np.all(np.isfinite(values)):
        order = np.argsort(values)[::-1]
        best, second = int(order[0]), int(order[1])
        if (
            float(values[best]) >= float(v173.v166.FALLBACK_MIN_SCORE)
            and float(values[best] - values[second]) >= float(v173.v166.FALLBACK_MIN_MARGIN)
        ):
            return np.asarray([lo + best], dtype=np.int32)
    return np.asarray([], dtype=np.int32)


def _retry_pool(prepared: dict, time_index: int) -> np.ndarray:
    """Union of ordinary current and V189 alternate retry candidates."""

    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    eligible = gate & np.isfinite(scores) & (scores >= RETRY_THRESHOLD)
    return (lo + np.flatnonzero(eligible)).astype(np.int32)


def _simulate(prepared: dict, mode: str) -> dict:
    context = prepared["context"]
    active: list[dict] | None = None
    initial_signals = orders = complete = successes = failures = first_correct = 0
    attempts_total = max_attempts = max_topups = incomplete = 0
    route_failures: list[dict] = []

    for time_index in range(context.n_times):
        pool = (
            _initial_pool(prepared, time_index)
            if active is None
            else _retry_pool(prepared, time_index)
        )
        if len(pool) == 0:
            continue

        labels = prepared["labels"][pool].astype(int)
        bases = prepared["base_preds"][pool].astype(int)
        scores = prepared["scores"][pool].astype(float)
        if mode == "oracle_any_direction":
            # Strongest possible directional bound: any available row gives
            # the oracle the correct direction.  This intentionally ignores
            # the model direction and is therefore not deployable.
            chosen_local = int(np.nanargmax(scores))
            executed = int(labels[chosen_local])
        elif mode == "oracle_base_direction":
            correct_base = np.flatnonzero(bases == labels)
            if len(correct_base):
                chosen_local = int(correct_base[np.nanargmax(scores[correct_base])])
            else:
                chosen_local = int(np.nanargmax(scores))
            executed = int(bases[chosen_local])
        else:
            raise ValueError(mode)

        row_index = int(pool[chosen_local])
        label = int(prepared["labels"][row_index])
        score = float(prepared["scores"][row_index])
        symbol = str(context.symbols[row_index])
        if active is None:
            active = []
            initial_signals += 1
        attempt_index = len(active)
        stake = 1.0 if attempt_index == 0 else (sum(item["stake"] for item in active) + 1.0) / 0.8
        correct = int(executed == label)
        active.append(
            {
                "time": context.times[time_index],
                "symbol": symbol,
                "executed": executed,
                "label": label,
                "score": score,
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(active) >= MAX_ATTEMPTS:
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(active[0]["correct"])
            attempts_total += len(active)
            if not correct:
                route_failures.append(
                    {
                        "initial_time": str(active[0]["time"]),
                        "route_times": ";".join(str(item["time"]) for item in active),
                        "route_symbols": ";".join(item["symbol"] for item in active),
                        "route_directions": ";".join("UP" if item["executed"] else "DOWN" for item in active),
                        "route_labels": ";".join("UP" if item["label"] else "DOWN" for item in active),
                    }
                )
            max_attempts = max(max_attempts, len(active))
            max_topups = max(max_topups, len(active) - 1)
            active = None

    if active:
        incomplete += 1
        max_attempts = max(max_attempts, len(active))
        max_topups = max(max_topups, len(active) - 1)

    days = max(int(prepared["days"]), 1)
    return {
        "initial_signals": int(initial_signals),
        "initial_signals_per_day": float(initial_signals / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / max(complete, 1)),
        "average_attempts": float(attempts_total / max(complete, 1)),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
        "failure_routes": route_failures,
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items() if key != "failure_routes"}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    prepared = {name: v173.v166._prepare_with_fallback(frame) for name, frame in frames.items()}

    rows: list[dict] = []
    failure_rows: list[dict] = []
    for mode in ("oracle_base_direction", "oracle_any_direction"):
        row = {"mode": mode}
        for segment in SEGMENTS:
            stats = _simulate(prepared[segment], mode)
            row.update(_prefix(segment, stats))
            failure_rows.extend(
                {"mode": mode, "segment": segment, **failure}
                for failure in stats["failure_routes"]
            )
        rows.append(row)

    frontier = pd.DataFrame(rows)
    capacity_columns = [f"{name}_initial_signals_per_day" for name in HOLDOUTS]
    failure_columns = [f"{name}_failed_campaigns" for name in HOLDOUTS]
    frontier["capacity_ok_all_holdouts"] = frontier[capacity_columns].ge(TARGET_INITIAL_PER_DAY).all(axis=1)
    frontier["zero_five_loss_all_holdouts"] = frontier[failure_columns].eq(0).all(axis=1)
    frontier["integrity_pass"] = (
        frontier[[f"{name}_max_attempts" for name in SEGMENTS]].max(axis=1).le(MAX_ATTEMPTS)
        & frontier[[f"{name}_max_topups" for name in SEGMENTS]].max(axis=1).le(MAX_ATTEMPTS - 1)
    )
    frontier.to_csv(RESULTS_DIR / "oracle_upper_bound_v243.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(failure_rows).to_csv(RESULTS_DIR / "oracle_failure_routes_v243.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "version": "V243",
        "diagnostic_only": True,
        "future_labels_used_for_choice": True,
        "initial_pool": "V189 initial threshold and same-direction gate plus exact V166 fallback",
        "retry_pool": "union of V189 ordinary retry and alternate candidate rows",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "capacity_ok_all_holdouts": frontier["capacity_ok_all_holdouts"].astype(bool).tolist(),
        "zero_five_loss_all_holdouts": frontier["zero_five_loss_all_holdouts"].astype(bool).tolist(),
    }
    (RESULTS_DIR / "run_metadata_v243.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    report = [
        "# V243 V189候选池未来标签上界审计",
        "",
        "这是诊断性上界，不是可执行规则。它允许使用当前标签从合格候选中挑选方向，但仍严格保持10m、一槽一单、上一笔结算后才能下下一笔和最多5次总尝试。",
        "",
        "初始候选使用V189门槛/同向门控及V166固定回退；补仓候选使用V189普通候选与跨资产候选的并集，因此上界已经比真实V189选择器更宽松。",
        "",
        frontier.drop(columns=[c for c in frontier.columns if c.endswith("_failure_routes")], errors="ignore").to_markdown(index=False, floatfmt=".4f"),
        "",
        "若 `oracle_base_direction` 仍有五连错，说明仅靠在现有模型候选中重新选边不能解决硬目标；若连 `oracle_any_direction` 仍有失败，则说明在当前候选槽位/时间边界下存在更强的结构性缺口。",
        "",
        "失败路线明细见 `oracle_failure_routes_v243.csv`；本上界不参与任何策略选择。",
    ]
    (RESULTS_DIR / "REPORT_V243.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(metadata, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
