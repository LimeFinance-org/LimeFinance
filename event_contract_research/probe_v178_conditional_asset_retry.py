#!/usr/bin/env python3
"""V178: conditional cross-asset retry selection with nested time holdouts.

V167 is frozen for initial selection and its opposite-direction fallback.  On
 a settled loss, this probe may prefer the other asset only when both assets
 have a same-direction retry candidate and a predeclared score condition is
 met.  The condition is intentionally low-dimensional: score gap, alternate
 score floor, or current-score ceiling.  It never creates a second order in a
 10m slot and it never uses the settled label to choose the next row.

The candidate family is selected only on the early half of validation_first.
The late half, validation_second, old OOS and recent extension are holdouts.
No candidate is promoted unless all holdouts keep capacity and do not worsen
five-loss or incomplete-campaign counts relative to V167.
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
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v178"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_THRESHOLD = float(v162.RETRY_THRESHOLD)
SEGMENTS = ("validation_first_late", "validation_second", "old_oos", "recent")

# This is the complete predeclared family.  It is deliberately small and does
# not include asset-, date-, or failure-specific rules.
VARIANTS = (
    ("baseline_v167", "never", None),
    ("alternate_gap_le_0.00", "gap_le", 0.00),
    ("alternate_gap_le_0.01", "gap_le", 0.01),
    ("alternate_gap_le_0.02", "gap_le", 0.02),
    ("alternate_gap_le_0.04", "gap_le", 0.04),
    ("alternate_gap_le_0.06", "gap_le", 0.06),
    ("alternate_score_ge_0.54", "alternate_ge", 0.54),
    ("alternate_score_ge_0.56", "alternate_ge", 0.56),
    ("alternate_score_ge_0.58", "alternate_ge", 0.58),
    ("alternate_score_ge_0.60", "alternate_ge", 0.60),
    ("alternate_current_lt_0.56", "current_lt", 0.56),
    ("alternate_current_lt_0.58", "current_lt", 0.58),
    ("alternate_current_lt_0.60", "current_lt", 0.60),
    ("alternate_current_lt_0.62", "current_lt", 0.62),
)


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation = _utc(validation)
    old_oos = _utc(old_oos)
    recent = _utc(recent)
    first, second = v92._split_validation(validation)
    first = _utc(first)
    first_times = first["event_time"].drop_duplicates().sort_values().tolist()
    cut = first_times[len(first_times) // 2]
    first_early = first[first["event_time"] < cut]
    first_late = first[first["event_time"] >= cut]
    return {
        "validation_first_early": _utc(first_early),
        "validation_first_late": _utc(first_late),
        "validation_second": _utc(second),
        "old_oos": _utc(old_oos),
        "recent": _utc(recent),
    }


def _current_index(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    """Exact V167 current-direction route, including its fallback."""
    return int(
        v167._choose_with_opposite_fallback(
            prepared,
            time_index,
            "current",
            int(previous_direction),
            str(previous_symbol),
        )
    )


def _alternate_index(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    """Best different-asset same-direction retry candidate, or -1."""
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    base_preds = prepared["base_preds"][lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    eligible = (
        gate
        & (symbols != str(previous_symbol))
        & (base_preds == int(previous_direction))
        & np.isfinite(scores)
        & (scores >= RETRY_THRESHOLD)
    )
    choices = np.flatnonzero(eligible)
    if len(choices) == 0:
        return -1
    return int(lo + choices[np.argmax(scores[choices])])


def _use_alternate(
    mode: str,
    parameter: float | None,
    current_score: float,
    alternate_score: float,
) -> bool:
    if mode == "never" or parameter is None:
        return False
    if mode == "gap_le":
        return float(current_score - alternate_score) <= float(parameter)
    if mode == "alternate_ge":
        return float(alternate_score) >= float(parameter)
    if mode == "current_lt":
        return float(current_score) < float(parameter)
    raise ValueError(mode)


def _simulate(frame: pd.DataFrame, variant: tuple[str, str, float | None]) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    name, mode, parameter = variant
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = alternate_orders = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
            used_alternate = False
        else:
            attempts = active["attempts"]
            previous_direction = int(attempts[-1]["executed"])
            previous_symbol = str(attempts[-1]["symbol"])
            current_index = _current_index(
                prepared, time_index, previous_direction, previous_symbol
            )
            if current_index < 0:
                continue
            row_index = current_index
            used_alternate = False
            # Only compare like-for-like candidates.  If V167 has to use its
            # opposite fallback, leave it untouched rather than mixing two
            # different hypotheses in the conditional test.
            current_base = int(prepared["base_preds"][current_index])
            if current_base == previous_direction:
                alternate_index = _alternate_index(
                    prepared, time_index, previous_direction, previous_symbol
                )
                if alternate_index >= 0 and _use_alternate(
                    mode,
                    parameter,
                    float(prepared["scores"][current_index]),
                    float(prepared["scores"][alternate_index]),
                ):
                    row_index = alternate_index
                    used_alternate = True
            executed = int(prepared["base_preds"][row_index])

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": executed,
                "initial_direction": executed,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        label = int(prepared["labels"][row_index])
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": int(prepared["base_preds"][row_index]),
                "executed": executed,
                "label": label,
                "score": float(prepared["scores"][row_index]),
                "p_up": float(prepared["p_up"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        alternate_orders += int(used_alternate)
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v70._route_record(active, bool(correct), True))
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = max(int(prepared["days"]), 1)
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / days),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
        "alternate_orders": int(alternate_orders),
        "variant": name,
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select_early(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    if eligible.empty:
        eligible = frontier.copy()
    eligible["worst_failures"] = eligible["validation_first_early_failed_campaigns"]
    return eligible.sort_values(
        ["worst_failures", "validation_first_early_first_accuracy", "validation_first_early_initial_signals_per_day", "variant_order"],
        ascending=[True, False, False, True],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}

    for order, variant in enumerate(VARIANTS):
        row = {"variant": variant[0], "mode": variant[1], "parameter": variant[2], "variant_order": order}
        for segment_name, frame in segments.items():
            stats, audit = _simulate(frame, variant)
            row.update(_prefix(segment_name, stats))
            audits[(variant[0], segment_name)] = audit
        rows.append(row)

    frontier = pd.DataFrame(rows)
    chosen = _select_early(frontier)
    selected_name = str(chosen["variant"])
    baseline = frontier[frontier["variant"].eq("baseline_v167")].iloc[0]

    capacity_ok = all(
        float(chosen[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in SEGMENTS
    )
    no_worse = all(
        float(chosen[f"{segment}_{metric}"]) <= float(baseline[f"{segment}_{metric}"])
        for segment in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    strict_improvement = any(
        float(chosen[f"{segment}_{metric}"]) < float(baseline[f"{segment}_{metric}"])
        for segment in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict_improvement)
    promoted = selected_name if guard else "baseline_v167"

    frontier["selected_on_nested_early"] = frontier["variant"].eq(selected_name).astype(int)
    frontier["capacity_ok_holdout"] = int(capacity_ok)
    frontier["no_worse_holdout"] = int(no_worse)
    frontier["strict_improvement_holdout"] = int(strict_improvement)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "conditional_asset_frontier_v178.csv", index=False, encoding="utf-8-sig")

    holdout_rows = frontier[frontier["variant"].eq(selected_name)].copy()
    holdout_rows.insert(0, "selected_variant", selected_name)
    holdout_rows.to_csv(RESULTS_DIR / "nested_holdout_v178.csv", index=False, encoding="utf-8-sig")
    for segment in segments:
        audit = audits[(promoted, segment)].copy()
        audit.insert(0, "configuration", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v178.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 条件式跨资产补仓 V178",
        "",
        "首单和V167反向回退完全冻结；只有当前方向候选与另一资产同向候选同时存在时，才按预先声明的置信度条件考虑换资产。候选族只在validation_first早半段选择，后半段、validation_second、旧OOS和近期窗口完全留出。",
        f"嵌套选择：`{selected_name}`；容量保护：`{capacity_ok}`；失败/未完成不增加：`{no_worse}`；严格改善：`{strict_improvement}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "只执行10m合约；每个10m槽位最多一单；等待上一笔结算；最多5笔总尝试。",
    ]
    (RESULTS_DIR / "REPORT_V178.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v178.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection": "validation_first_early_only",
                "holdouts": list(SEGMENTS),
                "variants": [list(item) for item in VARIANTS],
                "selected_variant": selected_name,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict_improvement),
                "outer_guard": bool(guard),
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
                "selected_variant": selected_name,
                "outer_guard": guard,
                "promoted": promoted,
                "capacity_ok_holdout": capacity_ok,
                "no_worse_holdout": no_worse,
                "strict_improvement_holdout": strict_improvement,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
