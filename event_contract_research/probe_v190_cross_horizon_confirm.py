#!/usr/bin/env python3
"""V190: frozen V189 plus a small 30m/60m retry-direction audit.

The V189 asset route is frozen.  V190 only asks whether an already-built
causal 30m or 60m direction can replace the executed direction on a
predeclared retry position after the previous 10m attempt has settled.

This is intentionally not a new model search.  The horizon predictions come
from V156's walk-forward files, the candidate family is fixed before the
outer windows are inspected, and promotion requires zero five-loss campaigns
on every outer holdout while retaining at least 40 initial campaigns/day.
If that hard guard fails, V189 remains the executable baseline.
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
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v190"
V156_DIR = MODULE_DIR / "results_v156"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
BASE_CONFIG = v189.CONFIGS[2]  # any_after2
BASE_MARGIN = 0.06
ASSET_SWITCH_RETRY_POSITIONS = (1, 2, 3)
HORIZONS = (30, 60)
THRESHOLDS = (0.54, 0.56, 0.58, 0.60)
POSITION_SPECS = {
    "retry2": (0,),
    "retry3": (1,),
    "retry4": (2,),
    "retry5": (3,),
    "retry2_3": (0, 1),
    "retry3_4": (1, 2),
    "retry4_5": (2, 3),
    "all_retries": (0, 1, 2, 3),
}
SEGMENTS = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
HOLDOUTS = SEGMENTS[1:]


def _load_segments() -> dict[str, pd.DataFrame]:
    base = v173._load_segments()
    early, late = v92._split_validation(base["validation_first"])
    frames = {
        "validation_first_early": early.reset_index(drop=True),
        "validation_first_late": late.reset_index(drop=True),
        "validation_second": base["validation_second"].reset_index(drop=True),
        "old_oos": base["old_oos"].reset_index(drop=True),
        "recent": base["recent"].reset_index(drop=True),
    }

    for segment, frame in list(frames.items()):
        source = "recent" if segment == "recent" else "old"
        output = frame.copy()
        for horizon in HORIZONS:
            path = V156_DIR / f"predictions_{source}_{horizon}m_v156.csv"
            prediction = pd.read_csv(path, parse_dates=["event_time"])
            prediction["event_time"] = pd.to_datetime(
                prediction["event_time"], utc=True
            )
            prediction = prediction.rename(
                columns={
                    "p_correct": f"h{horizon}_p_correct",
                    "predicted_label": f"h{horizon}_direction",
                }
            )
            keep = [
                "event_time",
                "symbol",
                f"h{horizon}_p_correct",
                f"h{horizon}_direction",
            ]
            output = output.merge(
                prediction[keep],
                on=["event_time", "symbol"],
                how="left",
                validate="one_to_one",
            )
        frames[segment] = output
    return frames


def _route_record(active: dict, success: bool | None, complete: bool) -> dict:
    attempts = active["attempts"]
    return {
        "initial_time": active["initial_time"],
        "initial_symbol": active["initial_symbol"],
        "initial_p_correct": active["initial_score"],
        "initial_base_direction": "UP" if active["initial_base"] else "DOWN",
        "initial_direction": "UP" if active["initial_direction"] else "DOWN",
        "first_correct": attempts[0]["correct"],
        "success": success,
        "failure_after_5": int(not success) if success is not None else np.nan,
        "attempts_used": len(attempts),
        "topups_used": len(attempts) - 1,
        "route_complete": int(complete),
        "route_times": ";".join(str(item["time"]) for item in attempts),
        "route_symbols": ";".join(item["symbol"] for item in attempts),
        "route_base_directions": ";".join(
            "UP" if item["base"] else "DOWN" for item in attempts
        ),
        "route_directions": ";".join(
            "UP" if item["executed"] else "DOWN" for item in attempts
        ),
        "route_labels": ";".join(
            "UP" if item["label"] else "DOWN" for item in attempts
        ),
        "route_p_corrects": ";".join(
            f"{item['score']:.6f}" for item in attempts
        ),
        "route_horizon_overrides": ";".join(
            item["override"] or "current" for item in attempts
        ),
        "route_stakes": ";".join(
            f"{item['stake']:.6f}" for item in attempts
        ),
        "recovery_stake_pnl": (
            (1.0 if success else -sum(item["stake"] for item in attempts))
            if complete
            else np.nan
        ),
    }


def _simulate_prepared(
    prepared: dict,
    horizon: int | None,
    positions: tuple[int, ...],
    threshold: float | None,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Replay one candidate against a cached V189-prepared context."""

    context = prepared["context"]
    chooser = v189._chooser(BASE_CONFIG, BASE_MARGIN)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    position_set = set(int(item) for item in positions)

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
        else:
            retry_position = len(active["attempts"]) - 1
            action = (
                "alternate_margin"
                if retry_position in ASSET_SWITCH_RETRY_POSITIONS
                else "current"
            )
            previous = active["attempts"][-1]
            row_index = chooser(
                prepared,
                time_index,
                action,
                int(previous["executed"]),
                str(previous["symbol"]),
            )
        if row_index < 0:
            continue

        base_direction = int(prepared["base_preds"][row_index])
        executed = base_direction
        override = None
        retry_position = len(active["attempts"]) - 1 if active is not None else -1
        if (
            active is not None
            and horizon is not None
            and retry_position in position_set
        ):
            row = context.frame.iloc[row_index]
            score = pd.to_numeric(
                row.get(f"h{horizon}_p_correct"), errors="coerce"
            )
            direction = pd.to_numeric(
                row.get(f"h{horizon}_direction"), errors="coerce"
            )
            if pd.notna(score) and pd.notna(direction) and float(score) >= float(threshold):
                executed = int(direction)
                override = f"{horizon}m"

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": base_direction,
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
                "base": base_direction,
                "executed": executed,
                "label": label,
                "score": float(prepared["scores"][row_index]),
                "stake": float(stake),
                "correct": correct,
                "override": override,
            }
        )
        orders += 1

        if correct or len(attempts) >= MAX_ATTEMPTS:
            success = bool(correct)
            if with_routes:
                routes.append(_route_record(active, success, True))
            complete += 1
            successes += int(success)
            failures += int(not success)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if success else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(_route_record(active, None, False))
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
    }
    return stats, pd.DataFrame(routes)


def _candidate_specs() -> list[tuple[str, int | None, tuple[int, ...], float | None]]:
    specs = [("baseline_v189", None, (), None)]
    for horizon in HORIZONS:
        for name, positions in POSITION_SPECS.items():
            for threshold in THRESHOLDS:
                specs.append(
                    (
                        f"h{horizon}_{name}_t{threshold:.2f}",
                        horizon,
                        positions,
                        threshold,
                    )
                )
    return specs


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _integrity(audit: pd.DataFrame) -> dict:
    max_attempts = int(audit["attempts_used"].max()) if not audit.empty else 0
    max_topups = int(audit["topups_used"].max()) if not audit.empty else 0
    monotone = True
    for value in audit.get("route_times", pd.Series(dtype=str)).dropna():
        times = [pd.Timestamp(item) for item in str(value).split(";") if item]
        if any(right <= left for left, right in zip(times, times[1:])):
            monotone = False
        if any((right - left) % pd.Timedelta(minutes=10) != pd.Timedelta(0) for left, right in zip(times, times[1:])):
            monotone = False
    all_times = [
        item
        for value in audit.get("route_times", pd.Series(dtype=str)).dropna()
        for item in str(value).split(";")
        if item
    ]
    one_order_per_slot = len(all_times) == len(set(all_times))
    return {
        "max_attempts": max_attempts,
        "max_topups": max_topups,
        "attempt_count_limits_ok": bool(max_attempts <= MAX_ATTEMPTS and max_topups <= MAX_ATTEMPTS - 1),
        "route_times_monotone_10m": bool(monotone),
        "one_order_per_10m_slot": bool(one_order_per_slot),
        "integrity_pass": bool(
            max_attempts <= MAX_ATTEMPTS
            and max_topups <= MAX_ATTEMPTS - 1
            and monotone
            and one_order_per_slot
        ),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_segments()
    prepared = {
        name: v166._prepare_with_fallback(frame)
        for name, frame in frames.items()
    }

    rows: list[dict] = []
    specs = _candidate_specs()
    for index, (name, horizon, positions, threshold) in enumerate(specs, start=1):
        row = {
            "candidate": name,
            "horizon_minutes": horizon,
            "positions": "/".join(str(item + 2) for item in positions) or "none",
            "threshold": threshold,
        }
        for segment in SEGMENTS:
            stats, _ = _simulate_prepared(
                prepared[segment], horizon, positions, threshold, with_routes=False
            )
            row.update(_prefix(segment, stats))
        rows.append(row)
        if index % 16 == 0:
            print(json.dumps({"status": "scan", "candidates": index}), flush=True)

    frontier = pd.DataFrame(rows)
    base_row = frontier.loc[frontier["candidate"].eq("baseline_v189")].iloc[0]
    early_eligible = frontier[
        frontier["validation_first_early_initial_signals_per_day"].ge(
            TARGET_INITIAL_PER_DAY
        )
    ].copy()
    pool = early_eligible if not early_eligible.empty else frontier.copy()
    selected = pool.sort_values(
        [
            "validation_first_early_failed_campaigns",
            "validation_first_early_incomplete_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_name = str(selected["candidate"])

    outer = frontier[frontier["candidate"].eq(selected_name)].iloc[0]
    capacity_ok = bool(
        all(
            float(outer[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
            for segment in HOLDOUTS
        )
    )
    no_worse = bool(
        all(
            float(outer[f"{segment}_failed_campaigns"])
            <= float(base_row[f"{segment}_failed_campaigns"])
            and float(outer[f"{segment}_incomplete_campaigns"])
            <= float(base_row[f"{segment}_incomplete_campaigns"])
            for segment in HOLDOUTS
        )
    )
    strict_improvement = bool(
        any(
            float(outer[f"{segment}_failed_campaigns"])
            < float(base_row[f"{segment}_failed_campaigns"])
            for segment in HOLDOUTS
        )
    )
    zero_failure_holdout = bool(
        all(float(outer[f"{segment}_failed_campaigns"]) == 0 for segment in HOLDOUTS)
    )
    guard = bool(capacity_ok and zero_failure_holdout)
    promoted = selected_name if guard else "baseline_v189"

    frontier["selected_on_validation_first_early"] = frontier["candidate"].eq(
        selected_name
    ).astype(int)
    frontier["outer_capacity_ok"] = int(capacity_ok)
    frontier["outer_no_worse_than_v189"] = int(no_worse)
    frontier["outer_strict_improvement"] = int(strict_improvement)
    frontier["outer_zero_failure_holdout"] = int(zero_failure_holdout)
    frontier["promoted"] = frontier["candidate"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "cross_horizon_frontier_v190.csv",
        index=False,
        encoding="utf-8-sig",
    )

    audits: dict[str, pd.DataFrame] = {}
    spec_by_name = {name: (horizon, positions, threshold) for name, horizon, positions, threshold in specs}
    for name in ("baseline_v189", selected_name, promoted):
        if name in audits:
            continue
        horizon, positions, threshold = spec_by_name[name]
        for segment in SEGMENTS:
            _, audit = _simulate_prepared(
                prepared[segment], horizon, positions, threshold, with_routes=True
            )
            audit.insert(0, "candidate", name)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{name}_{segment}_v190.csv",
                index=False,
                encoding="utf-8-sig",
            )
            audits[f"{name}:{segment}"] = audit

    selected_audit = audits[f"{promoted}:recent"]
    integrity = _integrity(selected_audit)
    metadata = {
        "baseline": "V189 any_after2_m0.06",
        "candidate_count": len(specs),
        "horizons": list(HORIZONS),
        "thresholds": list(THRESHOLDS),
        "position_specs": {name: list(values) for name, values in POSITION_SPECS.items()},
        "selected_on": "validation_first_early",
        "selected_candidate": selected_name,
        "promoted_candidate": promoted,
        "outer_guard": {
            "capacity_ok": capacity_ok,
            "no_worse_than_v189": no_worse,
            "strict_improvement": strict_improvement,
            "zero_failure_holdout": zero_failure_holdout,
            "promoted": guard,
        },
        "integrity": integrity,
    }
    (RESULTS_DIR / "run_metadata_v190.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    report = [
        "# V190 跨周期补仓方向确认审计",
        "",
        "首单和 V189 的跨资产路由冻结；只在结算后的预声明补仓位置，用 V156 因果 30m/60m 方向替换执行方向。参数只在 validation_first 的前半段选择，后半段、validation_second、old_oos、recent 均为留出窗口。",
        "",
        f"候选数：`{len(specs)}`；validation_first_early 选择：`{selected_name}`；实际保留：`{promoted}`。",
        f"硬门槛：容量={capacity_ok}，不高于 V189={no_worse}，严格改善={strict_improvement}，全部留出窗口五连错为零={zero_failure_holdout}；升级={guard}。",
        "",
        frontier[frontier["candidate"].isin(["baseline_v189", selected_name])][
            [
                "candidate",
                "validation_first_early_initial_signals_per_day",
                "validation_first_early_failed_campaigns",
                "validation_first_late_initial_signals_per_day",
                "validation_first_late_failed_campaigns",
                "validation_second_initial_signals_per_day",
                "validation_second_failed_campaigns",
                "old_oos_initial_signals_per_day",
                "old_oos_failed_campaigns",
                "recent_initial_signals_per_day",
                "recent_failed_campaigns",
            ]
        ].to_markdown(index=False, floatfmt=".4f"),
        "",
        "执行约束机器校验：" + ("PASS" if integrity["integrity_pass"] else "FAIL") + "。",
        "",
        "即使 V190 选中的候选在某个窗口减少五连错，只要不能在全部留出窗口达到零五连错，就不替换 V189；这避免把近期窗口的偶然改善误当成未来保证。",
    ]
    (RESULTS_DIR / "REPORT_V190.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
