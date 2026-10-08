#!/usr/bin/env python3
"""V173: capacity-preserving alternate-asset retry probe.

V167 is frozen for the initial campaign. After a settled loss, an alternate
asset with the same model direction is preferred when it is available in the
next 10m slot; if it is not available, the exact V167 current/opposite
fallback is used. This keeps one order per slot and does not add attempts.
"""

from __future__ import annotations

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
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v173"
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5

ROUTES = {
    "baseline_v167": ("current",) * 4,
    "current_then_alternate": ("current", "alternate", "alternate", "alternate"),
    "current_then_alternate_eth": ("current", "alternate_eth", "alternate_eth", "alternate_eth"),
    "current_then_alternate_btc": ("current", "alternate_btc", "alternate_btc", "alternate_btc"),
    "alternate_second_only": ("current", "alternate", "current", "current"),
    "alternate_third_only": ("current", "current", "alternate", "current"),
    "alternate_fourth_only": ("current", "current", "current", "alternate"),
    "alternate_second_third": ("current", "alternate", "alternate", "current"),
    "alternate_all": ("alternate",) * 4,
    "alternate_after_first": ("current", "alternate", "current", "alternate"),
}


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result["event_time"] = pd.to_datetime(result["event_time"], utc=True)
    return result


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation, old, recent = map(_utc, (validation, old, recent))
    first, second = v92._split_validation(validation)
    return {
        "validation_first": first.reset_index(drop=True),
        "validation_second": second.reset_index(drop=True),
        "old_oos": old.reset_index(drop=True),
        "recent": recent.reset_index(drop=True),
    }


def _choose(
    prepared: dict,
    time_index: int,
    action: str,
    previous_direction: int,
    previous_symbol: str,
) -> int:
    if action == "current":
        return v167._choose_with_opposite_fallback(
            prepared, time_index, action, previous_direction, previous_symbol
        )
    if action not in {"alternate", "alternate_eth", "alternate_btc"}:
        raise ValueError(action)
    if action == "alternate_eth" and previous_symbol != "ETHUSDT":
        return v167._choose_with_opposite_fallback(
            prepared, time_index, "current", previous_direction, previous_symbol
        )
    if action == "alternate_btc" and previous_symbol != "BTCUSDT":
        return v167._choose_with_opposite_fallback(
            prepared, time_index, "current", previous_direction, previous_symbol
        )
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    base_preds = prepared["base_preds"][lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    eligible = (
        gate
        & (symbols != previous_symbol)
        & (base_preds == int(previous_direction))
        & np.isfinite(scores)
        & (scores >= v162.RETRY_THRESHOLD)
    )
    choices = np.flatnonzero(eligible)
    if len(choices):
        return lo + int(choices[np.argmax(scores[choices])])
    return v167._choose_with_opposite_fallback(
        prepared, time_index, "current", previous_direction, previous_symbol
    )


def _simulate(
    frame: pd.DataFrame,
    route: tuple[str, str, str, str],
) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    alternate_orders = 0
    v167.LAST_RETRY_FALLBACK_TIMES = set()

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
                prepared, time_index, action,
                int(attempts[-1]["executed"]), str(attempts[-1]["symbol"])
            )
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
            if action.startswith("alternate"):
                alternate_orders += int(
                    str(context.symbols[row_index]) != str(attempts[-1]["symbol"])
                )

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
        "alternate_orders": int(alternate_orders),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    rows: list[dict] = []
    all_stats: dict[str, dict[str, dict]] = {}
    for name, route in ROUTES.items():
        values: dict[str, dict] = {}
        for segment in SEGMENTS:
            values[segment], audit = _simulate(segments[segment], route)
            audit.insert(0, "configuration", name)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{name}_{segment}_v173.csv",
                index=False,
                encoding="utf-8-sig",
            )
        all_stats[name] = values
        row = {"configuration": name, "route": "/".join(route)}
        for segment in SEGMENTS:
            row.update(_prefix(segment, values[segment]))
        rows.append(row)

    frontier = pd.DataFrame(rows)
    baseline = all_stats["baseline_v167"]
    frontier["capacity_ok"] = frontier.apply(
        lambda row: int(
            all(
                row[f"{segment}_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
                for segment in SEGMENTS
            )
        ),
        axis=1,
    )
    frontier["no_worse"] = frontier.apply(
        lambda row: int(
            all(
                row[f"{segment}_{metric}"] <= baseline[segment][metric]
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    frontier["strict_improvement"] = frontier.apply(
        lambda row: int(
            any(
                row[f"{segment}_{metric}"] < baseline[segment][metric]
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    candidates = frontier[
        frontier["configuration"].ne("baseline_v167")
        & frontier["capacity_ok"].eq(1)
        & frontier["no_worse"].eq(1)
        & frontier["strict_improvement"].eq(1)
    ]
    promoted = (
        str(candidates.iloc[0]["configuration"])
        if not candidates.empty
        else "baseline_v167"
    )
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "asset_diversity_frontier_v173.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 容量保持的跨资产补仓探针 V173",
        "",
        "首单冻结V167。补仓优先使用上一笔不同资产且同模型方向的候选；没有可用的不同资产时，回退V167当前方向和固定反向回退。每10m最多一单，等待结算，最多5次总尝试。",
        f"通过组合数：`{len(candidates)}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V173.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
