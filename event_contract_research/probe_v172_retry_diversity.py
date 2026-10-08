#!/usr/bin/env python3
"""V172: fixed independent retry-direction diversity probe.

The initial V167 signal is frozen. After a settled loss, the normal V167
candidate is still selected first (including its opposite fallback). A fixed
causal direction derived from a completed short return is optionally used as
the executed retry direction. This tests whether an independent, simple
price-path signal can break the model's repeated wrong-direction clusters.

No threshold is fitted. The small predeclared set is audited on both
validation halves, old OOS and the recent independent window.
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


RESULTS_DIR = MODULE_DIR / "results_v172"
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

# Fixed before the audit. Positive sign is momentum; negative sign is
# mean-reversion. All values are already-completed returns at decision time.
VARIANTS = (
    ("baseline_v167", None, 1),
    ("retry_momentum_ret_3", "ret_3", 1),
    ("retry_meanrev_ret_3", "ret_3", -1),
    ("retry_momentum_path_3", "path_ret_3", 1),
    ("retry_meanrev_path_3", "path_ret_3", -1),
    ("retry_momentum_ret_1", "ret_1", 1),
)


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output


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


def _add_features(segments: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    names = ["ret_1", "ret_3", "path_ret_3"]
    extra = events[["event_time", "symbol", *names]].copy()
    extra["event_time"] = pd.to_datetime(extra["event_time"], utc=True)
    return {
        name: frame.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        for name, frame in segments.items()
    }


def _independent_direction(
    row: pd.Series, feature: str | None, sign: int
) -> int | None:
    if feature is None:
        return None
    value = float(row[feature])
    if not np.isfinite(value) or value == 0.0:
        return None
    return int((value > 0.0) if sign > 0 else (value < 0.0))


def _simulate(
    frame: pd.DataFrame,
    feature: str | None,
    sign: int,
) -> tuple[dict, pd.DataFrame, int]:
    prepared = v166._prepare_with_fallback(frame)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    overrides = 0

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
            executed = int(prepared["base_preds"][row_index])
            independent = _independent_direction(
                context.frame.iloc[row_index], feature, sign
            )
            if independent is not None and independent != executed:
                executed = independent
                overrides += 1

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
                "executed": int(executed),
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
        "retry_overrides": int(overrides),
    }
    return stats, pd.DataFrame(routes), overrides


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _add_features(_load_segments())
    all_rows: list[dict] = []
    variant_stats: dict[str, dict[str, dict]] = {}
    for variant, feature, sign in VARIANTS:
        values: dict[str, dict] = {}
        for segment in SEGMENTS:
            stats, audit, _ = _simulate(segments[segment], feature, sign)
            values[segment] = stats
            audit.insert(0, "configuration", variant)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{variant}_{segment}_v172.csv",
                index=False,
                encoding="utf-8-sig",
            )
        variant_stats[variant] = values
        row = {"configuration": variant}
        for segment in SEGMENTS:
            row.update(_prefix(segment, values[segment]))
        all_rows.append(row)

    frontier = pd.DataFrame(all_rows)
    baseline = variant_stats["baseline_v167"]
    frontier["capacity_ok"] = frontier.apply(
        lambda row: int(
            all(
                float(row[f"{segment}_initial_signals_per_day"])
                >= TARGET_INITIAL_PER_DAY
                for segment in SEGMENTS
            )
        ),
        axis=1,
    )
    frontier["no_worse"] = frontier.apply(
        lambda row: int(
            all(
                float(row[f"{segment}_{metric}"])
                <= float(baseline[segment][metric])
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    frontier["strict_improvement"] = frontier.apply(
        lambda row: int(
            any(
                float(row[f"{segment}_{metric}"])
                < float(baseline[segment][metric])
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    frontier["promoted"] = 0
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
    frontier.loc[frontier["configuration"].eq(promoted), "promoted"] = 1
    frontier.to_csv(
        RESULTS_DIR / "retry_diversity_frontier_v172.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 独立短路径补仓方向探针 V172",
        "",
        "首单完全冻结V167。每次结算错误后仍先使用V167的当前候选/固定反向回退；只有补仓执行方向可选时，才按预先固定的已完成短收益符号使用动量或均值回归方向。未增加订单、未绕过结算、未超过5次总尝试。",
        f"通过组合数：`{len(candidates)}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "短收益方向只作低维负/正对照；若四段容量和失败保护不能同时通过，不替换V167。",
    ]
    (RESULTS_DIR / "REPORT_V172.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
