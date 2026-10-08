#!/usr/bin/env python3
"""V181: causal cross-asset conflict gate for retries only.

The initial V167 selector is unchanged, so the initial-signal capacity floor
is not bought by silently removing entries.  After a settled loss, a retry is
allowed only when the current model direction is not in the lower tail of the
recent 14-day, same-symbol distribution of signed six-bar cross-asset return
difference.  The signed feature is multiplied by the model direction, so a
negative value means recent cross-asset movement conflicts with the model.

The gate is deliberately small: three predeclared lower-tail quantiles.  The
V167 current-direction retry and strongest-opposite fallback are otherwise
kept unchanged, including one order per 10m slot and five total attempts.
Selection is nested on the earliest half of validation_first; all other
windows are holdouts.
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
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v181"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_THRESHOLD = 0.54
OPPOSITE_FALLBACK_MIN = 0.56
TAIL_QUANTILES = (0.05, 0.10, 0.20)
HOLDOUT_NAMES = (
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)


def _base_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (validation, old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    early, late = v92._split_validation(validation_first)
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": validation_second,
        "old_oos": old,
        "recent": recent,
    }


def _rolling_conflict_thresholds(
    segments: dict[str, pd.DataFrame], quantile: float
) -> dict[str, pd.DataFrame]:
    """Build an expanding, past-only 14-day threshold for each segment."""
    prediction = pd.concat(
        [frame[["event_time", "symbol", "p_up__blend_candidate"]] for frame in segments.values()],
        ignore_index=True,
    ).drop_duplicates(["event_time", "symbol"]).sort_values(["symbol", "event_time"])
    raw = v94._build_events()[
        ["event_time", "symbol", "cross_return_diff_6"]
    ].copy()
    raw["event_time"] = pd.to_datetime(raw["event_time"], utc=True)
    prediction["event_time"] = pd.to_datetime(prediction["event_time"], utc=True)
    merged = prediction.merge(
        raw, on=["event_time", "symbol"], how="left", validate="one_to_one"
    )
    direction = (merged["p_up__blend_candidate"].astype(float) >= 0.5).astype(int)
    direction = direction * 2.0 - 1.0
    merged["signed_cross_diff_6_v181"] = direction * merged[
        "cross_return_diff_6"
    ].astype(float)
    parts: list[pd.DataFrame] = []
    for symbol, group in merged.groupby("symbol", sort=False):
        group = group.sort_values("event_time").copy()
        series = group.set_index("event_time")["signed_cross_diff_6_v181"]
        threshold = series.rolling(
            "14D", closed="left", min_periods=100
        ).quantile(float(quantile))
        group["threshold_v181"] = threshold.to_numpy()
        parts.append(group[["event_time", "symbol", "signed_cross_diff_6_v181", "threshold_v181"]])
    risk = pd.concat(parts, ignore_index=True)
    risk["retry_risk_ok_v181"] = (
        risk["threshold_v181"].isna()
        | risk["signed_cross_diff_6_v181"].ge(risk["threshold_v181"])
    )
    output: dict[str, pd.DataFrame] = {}
    for name, frame in segments.items():
        output[name] = frame.merge(
            risk,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        ).sort_values(["event_time", "symbol"]).reset_index(drop=True)
        output[name]["retry_risk_ok_v181"] = output[name][
            "retry_risk_ok_v181"
        ].fillna(True)
    return output


def _choose_retry(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    threshold: float,
) -> int:
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    risk_ok = prepared["risk_ok"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    values = scores[lo:hi]
    gate = context.gate_mask(v162.MODEL_NAME, v162.GATE)[lo:hi]
    safe = risk_ok[lo:hi]
    eligible = gate & safe & np.isfinite(values) & (values >= float(threshold))
    choices = np.flatnonzero(eligible)
    if len(choices):
        return lo + int(choices[np.argmax(values[choices])])

    # Match V167's fallback semantics: after no current-direction candidate,
    # only the globally strongest safe row can be used if it is opposite.
    eligible = safe & np.isfinite(values)
    finite = np.flatnonzero(eligible)
    if len(finite):
        ordered = finite[np.argsort(values[finite])[::-1]]
        best = int(ordered[0])
        if (
            float(values[best]) >= OPPOSITE_FALLBACK_MIN
            and int(base_preds[lo + best]) != int(previous_direction)
        ):
            return lo + best
    return -1


def _simulate_gate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    prepared["risk_ok"] = prepared["context"].frame[
        "retry_risk_ok_v181"
    ].astype(bool).to_numpy()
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
            row_index = _choose_retry(
                prepared,
                time_index,
                int(attempts[-1]["executed"]),
                RETRY_THRESHOLD,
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
    return (
        {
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
        },
        pd.DataFrame(routes),
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = _base_segments()
    all_frontiers: list[pd.DataFrame] = []
    stats: dict[tuple[str, str], dict] = {}
    audits: dict[tuple[str, str], pd.DataFrame] = {}

    baseline_frames = {name: frame.copy() for name, frame in base.items()}
    for name, frame in baseline_frames.items():
        baseline, audit, _ = v167._simulate_candidate(frame)
        stats[(name, "baseline_v167")] = baseline
        audits[(name, "baseline_v167")] = audit

    for q in TAIL_QUANTILES:
        label = f"conflict_lower_q{q:.2f}"
        gated = _rolling_conflict_thresholds(base, q)
        rows: list[dict] = []
        for name, frame in gated.items():
            candidate, audit = _simulate_gate(frame)
            stats[(name, label)] = candidate
            audits[(name, label)] = audit
            rows.append({"segment": name, "variant": label, **candidate})
        all_frontiers.append(pd.DataFrame(rows))

    baseline_rows = [
        {"segment": name, "variant": "baseline_v167", **stats[(name, "baseline_v167")]}
        for name in base
    ]
    frontier = pd.concat([pd.DataFrame(baseline_rows), *all_frontiers], ignore_index=True)
    selection = frontier[
        (frontier["segment"] == "validation_first_early")
        & frontier["variant"].ne("baseline_v167")
    ].copy()
    eligible = selection[
        selection["initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else selection
    selected = pool.sort_values(
        ["failed_campaigns", "incomplete_campaigns", "first_accuracy", "initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_variant = str(selected["variant"])
    capacity_ok = all(
        stats[(name, selected_variant)]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for name in HOLDOUT_NAMES
    )
    no_worse = all(
        stats[(name, selected_variant)]["failed_campaigns"]
        <= stats[(name, "baseline_v167")]["failed_campaigns"]
        and stats[(name, selected_variant)]["incomplete_campaigns"]
        <= stats[(name, "baseline_v167")]["incomplete_campaigns"]
        for name in HOLDOUT_NAMES
    )
    strict = any(
        stats[(name, selected_variant)]["failed_campaigns"]
        < stats[(name, "baseline_v167")]["failed_campaigns"]
        or stats[(name, selected_variant)]["incomplete_campaigns"]
        < stats[(name, "baseline_v167")]["incomplete_campaigns"]
        for name in HOLDOUT_NAMES
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = selected_variant if guard else "baseline_v167"
    frontier["selected_on_nested_early"] = (
        (frontier["segment"] == "validation_first_early")
        & frontier["variant"].eq(selected_variant)
    ).astype(int)
    frontier["capacity_ok_holdout"] = int(capacity_ok)
    frontier["no_worse_holdout"] = int(no_worse)
    frontier["strict_improvement_holdout"] = int(strict)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_cross_conflict_frontier_v181.csv", index=False, encoding="utf-8-sig")
    for name in base:
        audit = audits[(name, promoted)].copy()
        audit.insert(0, "configuration", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v181.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m失败后横截面冲突过滤 V181",
        "",
        "首单完全沿用V167；只有上一笔10m结算错误后，才过滤模型方向与过去14天同资产 signed cross_return_diff_6 下尾冲突的补仓候选。没有合格候选时等待下一槽，仍是一槽一单、最多5笔。",
        f"嵌套选择：`{selected_variant}`；容量={capacity_ok}；失败/未完成不增加={no_worse}；严格改善={strict}；外层保护={'PASS' if guard else 'FAIL'}；实际保留=`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "分位点只在最早验证子段选择，其他窗口全部留出；结果不能解释为未来五笔内100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V181.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v181.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "feature": "signed cross_return_diff_6",
                "rolling_window_days": 14,
                "tail_quantiles": list(TAIL_QUANTILES),
                "selected_variant": selected_variant,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict),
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
                "selected_variant": selected_variant,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "holdout": {
                    name: {
                        "candidate": stats[(name, selected_variant)],
                        "baseline": stats[(name, "baseline_v167")],
                    }
                    for name in HOLDOUT_NAMES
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
