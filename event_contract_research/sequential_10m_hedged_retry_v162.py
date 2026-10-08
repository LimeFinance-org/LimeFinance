#!/usr/bin/env python3
"""V162: strictly test a cross-asset + opposite-direction retry hedge.

The V93 initial candidate is frozen.  This probe only changes the candidate
after a settled 10m loss.  The new hypothesis is deliberately narrow: a
retry may use the other asset and, for the hedge route, the other asset's
causal model direction must oppose the previous executed direction.  A
single-order 10m slot and the five-total-attempt limit remain authoritative.

No route is selected from the old OOS or the recent window.  The small route
set is declared here before those segments are evaluated; validation's two
chronological halves choose the route and the other segments are guards.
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

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v162"
TARGET_INITIAL_PER_DAY = 40.0
RETRY_THRESHOLD = 0.54
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"

POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# This is a fixed, tiny route set.  `current` is the frozen V93 route;
# `other_same` isolates the old V66 idea; `other_opposite` tests the new
# cross-asset hedge; the two mixed routes check whether the hedge is useful
# only after the first retry rather than after every loss.
ROUTES = (
    ("current", "current", "current", "current"),
    ("other_same", "other_same", "other_same", "other_same"),
    ("other_opposite", "other_opposite", "other_opposite", "other_opposite"),
    ("hedge_or_current", "hedge_or_current", "hedge_or_current", "hedge_or_current"),
    ("current", "other_opposite", "current", "other_opposite"),
    ("current", "current", "other_opposite", "other_opposite"),
    ("other_opposite", "current", "other_opposite", "current"),
)


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _choose(prepared: dict, time_index: int, action: str, previous_direction: int, previous_symbol: str) -> int:
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    base_preds = prepared["base_preds"][lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask(MODEL_NAME, GATE)[lo:hi]
    eligible = gate & np.isfinite(scores) & (scores >= RETRY_THRESHOLD)

    if action in {"other_same", "other_opposite", "hedge_or_current"}:
        eligible &= symbols != previous_symbol
    if action in {"other_opposite", "hedge_or_current"}:
        eligible &= base_preds == (1 - int(previous_direction))
    if action in {"current", "other_same", "other_opposite"}:
        pass
    elif action == "hedge_or_current":
        choices = np.flatnonzero(eligible)
        if len(choices):
            return lo + int(choices[np.argmax(scores[choices])])
        # The fallback is evaluated at the same slot and uses exactly the
        # frozen V93 retry candidate rule, so the hedge never increases the
        # number of orders or bypasses the one-slot controller.
        eligible = context.gate_mask(MODEL_NAME, GATE)[lo:hi]
        eligible &= np.isfinite(scores) & (scores >= RETRY_THRESHOLD)
    else:
        raise ValueError(action)

    choices = np.flatnonzero(eligible)
    if len(choices) == 0:
        return -1
    return lo + int(choices[np.argmax(scores[choices])])


def _simulate(frame: pd.DataFrame, route: tuple[str, str, str, str], with_routes: bool = False):
    prepared = _prepare(frame)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action = route[len(attempts) - 1]
            row_index = _choose(
                prepared,
                time_index,
                action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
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
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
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
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = prepared["days"]
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / max(days, 1)),
        "orders": int(orders),
        "orders_per_day": float(orders / max(days, 1)),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(days, 1)),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
    old_oos["event_time"] = pd.to_datetime(old_oos["event_time"], utc=True)
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old_oos,
        "recent": recent,
    }

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for route in ROUTES:
        name = "/".join(route)
        row = {"route": name}
        for segment, frame in segments.items():
            stats, audit = _simulate(frame, route, with_routes=True)
            row.update(_prefix(segment, stats))
            audits[(name, segment)] = audit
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
        ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
        ascending=[True, True, False],
    ).iloc[0]
    baseline = frontier[frontier["route"].eq("/".join(ROUTES[0]))].iloc[0]
    guard = (
        chosen["old_oos_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and chosen["recent_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and chosen["old_oos_failed_campaigns"] <= baseline["old_oos_failed_campaigns"]
        and chosen["recent_failed_campaigns"] <= baseline["recent_failed_campaigns"]
        and chosen["old_oos_incomplete_campaigns"] <= baseline["old_oos_incomplete_campaigns"]
        and chosen["recent_incomplete_campaigns"] <= baseline["recent_incomplete_campaigns"]
    )
    promoted = str(chosen["route"]) if guard else str(baseline["route"])
    frontier["selected_on_validation"] = frontier["route"].eq(str(chosen["route"])).astype(int)
    frontier["promoted"] = frontier["route"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "hedged_retry_frontier_v162.csv", index=False, encoding="utf-8-sig")
    for segment in segments:
        audit = audits[(promoted, segment)].copy()
        audit.insert(0, "route", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v162.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m跨资产反向补仓探针 V162",
        "",
        "初始信号完全冻结V93；只在上一笔10m结算错误后测试固定的跨资产/反向补仓路线。",
        f"validation选择：`{chosen['route']}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "执行仍是一槽一单、等待结算、初始1笔+最多4笔补仓；未通过保护的路线不进入推荐。",
    ]
    (RESULTS_DIR / "REPORT_V162.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v162.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "retry_threshold": RETRY_THRESHOLD,
                "routes": [list(route) for route in ROUTES],
                "validation_selected_route": str(chosen["route"]),
                "outer_guard": bool(guard),
                "promoted_route": promoted,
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
                "selected_route": str(chosen["route"]),
                "outer_guard": bool(guard),
                "promoted_route": promoted,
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
