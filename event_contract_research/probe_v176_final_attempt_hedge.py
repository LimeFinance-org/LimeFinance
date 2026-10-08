#!/usr/bin/env python3
"""V176: final-attempt causal direction hedge.

The fifth order is the last allowed attempt. This probe tests whether a
predeclared final-direction rule improves the completed campaign outcome:
always reverse the current model direction, reverse only when it repeats the
previous base direction, or reverse only when all four earlier base
directions were identical. The rule uses no current/future labels.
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


RESULTS_DIR = MODULE_DIR / "results_v176"
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
VARIANTS = (
    ("baseline_v167", "none"),
    ("final_flip_always", "always"),
    ("final_flip_if_repeat", "repeat"),
    ("final_flip_if_all_four_same", "all_four_same"),
    ("final_flip_if_score_lt_056", "score_lt_056"),
    ("final_flip_if_score_lt_058", "score_lt_058"),
    ("final_flip_if_score_lt_060", "score_lt_060"),
    ("final_flip_if_repeat_score_lt_058", "repeat_score_lt_058"),
)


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


def _should_flip(
    mode: str, attempts: list[dict], current_base: int, current_score: float
) -> bool:
    if len(attempts) != 4:
        return False
    if mode == "always":
        return True
    if mode == "repeat":
        return int(attempts[-1]["base"]) == int(current_base)
    if mode == "all_four_same":
        return all(int(item["base"]) == int(current_base) for item in attempts)
    if mode == "score_lt_056":
        return current_score < 0.56
    if mode == "score_lt_058":
        return current_score < 0.58
    if mode == "score_lt_060":
        return current_score < 0.60
    if mode == "repeat_score_lt_058":
        return (
            int(attempts[-1]["base"]) == int(current_base)
            and current_score < 0.58
        )
    return False


def _simulate(frame: pd.DataFrame, mode: str) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = flips = 0
    v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            row_index = v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                "current",
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            current_base = int(prepared["base_preds"][row_index])
            current_score = float(prepared["scores"][row_index])
            executed = (
                1 - current_base
                if _should_flip(mode, attempts, current_base, current_score)
                else current_base
            )
            flips += int(executed != current_base)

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
        "final_flips": int(flips),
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
    for name, mode in VARIANTS:
        values: dict[str, dict] = {}
        for segment in SEGMENTS:
            values[segment], audit = _simulate(segments[segment], mode)
            audit.insert(0, "configuration", name)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{name}_{segment}_v176.csv",
                index=False,
                encoding="utf-8-sig",
            )
        all_stats[name] = values
        row = {"configuration": name, "mode": mode}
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
    frontier["promoted"] = (
        frontier["configuration"].ne("baseline_v167")
        & frontier["capacity_ok"].eq(1)
        & frontier["no_worse"].eq(1)
        & frontier["strict_improvement"].eq(1)
    ).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "final_attempt_hedge_frontier_v176.csv",
        index=False,
        encoding="utf-8-sig",
    )
    promoted = frontier[frontier["promoted"].eq(1)]
    report = [
        "# 第五笔最终反向保护探针 V176",
        "",
        "首单、候选、补仓资产和V167反向回退均冻结；只有已经连续使用到第五笔时，按预先声明规则改变第五笔执行方向。所有规则均只使用当前模型方向和前四笔已结算状态。",
        f"通过四段容量、失败保护且有严格改善的组合数：`{len(promoted)}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "第五笔反向不能被解释成未来保证；它只是一个必须用完整样本和独立窗口验证的执行消融。",
    ]
    (RESULTS_DIR / "REPORT_V176.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
