#!/usr/bin/env python3
"""V238: causal 30m/60m confirmation overlay for the frozen 10m route.

The executable contract remains a 10-minute BTCUSDT/ETHUSDT contract.  This
probe only tests whether already-available causal 30m/60m model directions can
improve the *initial 10m direction*.  V189's initial eligibility, asset
selection, retry chooser, settlement order and five-total-attempt controller
are frozen.  A candidate may override the first direction only when its
predeclared confirmation rule is satisfied; all retries keep the V189 route.

The auxiliary predictions are V156 walk-forward predictions.  They are joined
by event_time + symbol and are never read from the current row's label.  The
candidate family is intentionally small and selected only on the earliest
validation segment.  All later segments are holdouts; zero five-loss
campaigns on every holdout is a hard promotion guard.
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
import probe_v190_cross_horizon_confirm as v190  # noqa: E402
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v238"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
BASE_CONFIG = v189.CONFIGS[2]  # any_after2
BASE_MARGIN = 0.06

# These are fixed before inspecting the outer windows.  They represent one
# hypothesis (horizon confirmation) rather than a broad threshold sweep.
CANDIDATES = (
    {"name": "control_v189", "kind": "control"},
    {"name": "both_agree_t054", "kind": "both_agree", "threshold": 0.54},
    {"name": "both_agree_t056", "kind": "both_agree", "threshold": 0.56},
    {"name": "both_agree_t058", "kind": "both_agree", "threshold": 0.58},
    {"name": "both_agree_t060", "kind": "both_agree", "threshold": 0.60},
    {
        "name": "both_agree_low_base_t054",
        "kind": "both_agree_low_base",
        "threshold": 0.54,
        "base_max": 0.56,
    },
    {
        "name": "both_agree_low_base_t056",
        "kind": "both_agree_low_base",
        "threshold": 0.56,
        "base_max": 0.56,
    },
    {"name": "h30_low_base_t056", "kind": "single_low_base", "horizon": 30, "threshold": 0.56, "base_max": 0.56},
    {"name": "h60_low_base_t056", "kind": "single_low_base", "horizon": 60, "threshold": 0.56, "base_max": 0.56},
)
SEGMENTS = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
HOLDOUTS = SEGMENTS[1:]


def _aux_value(row: pd.Series, horizon: int, field: str) -> float | int | None:
    value = pd.to_numeric(row.get(f"h{horizon}_{field}"), errors="coerce")
    if pd.isna(value):
        return None
    return float(value)


def _initial_override(
    frame: pd.DataFrame,
    row_index: int,
    base_direction: int,
    base_score: float,
    spec: dict,
) -> tuple[int, str | None]:
    """Return (executed direction, audit label) for the initial 10m order."""

    if spec["kind"] == "control":
        return int(base_direction), None
    row = frame.iloc[int(row_index)]
    h30_score = _aux_value(row, 30, "p_correct")
    h60_score = _aux_value(row, 60, "p_correct")
    h30_direction = _aux_value(row, 30, "direction")
    h60_direction = _aux_value(row, 60, "direction")

    kind = str(spec["kind"])
    threshold = float(spec["threshold"])
    if kind == "both_agree" or kind == "both_agree_low_base":
        eligible = (
            h30_score is not None
            and h60_score is not None
            and h30_direction is not None
            and h60_direction is not None
            and h30_score >= threshold
            and h60_score >= threshold
            and int(h30_direction) == int(h60_direction)
        )
        if kind == "both_agree_low_base":
            eligible = eligible and float(base_score) <= float(spec["base_max"])
        if eligible:
            direction = int(h30_direction)
            if direction != int(base_direction):
                return direction, "h30+h60"
        return int(base_direction), None

    if kind == "single_low_base":
        horizon = int(spec["horizon"])
        score = _aux_value(row, horizon, "p_correct")
        direction = _aux_value(row, horizon, "direction")
        if (
            score is not None
            and direction is not None
            and score >= threshold
            and float(base_score) <= float(spec["base_max"])
            and int(direction) != int(base_direction)
        ):
            return int(direction), f"h{horizon}"
    return int(base_direction), None


def _simulate_prepared(
    prepared: dict,
    frame: pd.DataFrame,
    spec: dict,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Replay one candidate against one cached V189-prepared context."""

    context = prepared["context"]
    chooser = v189._chooser(BASE_CONFIG, BASE_MARGIN)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    initial_overrides = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
        else:
            previous = active["attempts"][-1]
            retry_position = len(active["attempts"]) - 1
            action = "alternate_margin" if retry_position in (1, 2, 3) else "current"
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
        base_score = float(prepared["scores"][row_index])
        executed = base_direction
        override = None
        if active is None:
            executed, override = _initial_override(
                context.frame, row_index, base_direction, base_score, spec
            )
            initial_time = context.times[time_index]
            initial_symbol = str(context.symbols[row_index])
            if override is not None:
                initial_overrides += 1

            active = {
                "initial_time": initial_time,
                "initial_symbol": initial_symbol,
                "initial_score": base_score,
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
                "score": base_score,
                "stake": float(stake),
                "correct": correct,
                "override": override,
            }
        )
        orders += 1

        if correct or len(attempts) >= MAX_ATTEMPTS:
            success = bool(correct)
            if with_routes:
                routes.append(v190._route_record(active, success, True))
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
            routes.append(v190._route_record(active, None, False))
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
        "initial_overrides": int(initial_overrides),
        "initial_override_rate": float(initial_overrides / max(complete + incomplete, 1)),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _integrity(audit: pd.DataFrame) -> dict:
    if audit.empty:
        return {"integrity_pass": False, "reason": "empty audit"}
    max_attempts = int(audit["attempts_used"].max())
    max_topups = int(audit["topups_used"].max())
    monotone = True
    for value in audit["route_times"].dropna():
        times = [pd.Timestamp(item) for item in str(value).split(";") if item]
        if any(right <= left for left, right in zip(times, times[1:])):
            monotone = False
        if any(
            (right - left) % pd.Timedelta(minutes=10) != pd.Timedelta(0)
            for left, right in zip(times, times[1:])
        ):
            monotone = False
    all_times = [
        item
        for value in audit["route_times"].dropna()
        for item in str(value).split(";")
        if item
    ]
    one_order_per_slot = len(all_times) == len(set(all_times))
    return {
        "max_attempts": max_attempts,
        "max_topups": max_topups,
        "attempt_count_limits_ok": bool(max_attempts <= MAX_ATTEMPTS and max_topups <= 4),
        "route_times_monotone_10m": bool(monotone),
        "one_order_per_10m_slot": bool(one_order_per_slot),
        "integrity_pass": bool(
            max_attempts <= MAX_ATTEMPTS
            and max_topups <= 4
            and monotone
            and one_order_per_slot
        ),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v190._load_segments()
    prepared = {
        name: v166._prepare_with_fallback(frame)
        for name, frame in frames.items()
    }

    rows: list[dict] = []
    for spec in CANDIDATES:
        row = {"candidate": spec["name"], **{k: v for k, v in spec.items() if k != "name"}}
        for segment in SEGMENTS:
            stats, _ = _simulate_prepared(prepared[segment], frames[segment], spec)
            row.update(_prefix(segment, stats))
        rows.append(row)

    frontier = pd.DataFrame(rows)
    base_row = frontier.loc[frontier["candidate"].eq("control_v189")].iloc[0]
    eligible = frontier[
        frontier["validation_first_early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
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
        all(float(outer[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY for segment in HOLDOUTS)
    )
    no_worse = bool(
        all(
            float(outer[f"{segment}_failed_campaigns"]) <= float(base_row[f"{segment}_failed_campaigns"])
            and float(outer[f"{segment}_incomplete_campaigns"]) <= float(base_row[f"{segment}_incomplete_campaigns"])
            for segment in HOLDOUTS
        )
    )
    strict = bool(
        any(float(outer[f"{segment}_failed_campaigns"]) < float(base_row[f"{segment}_failed_campaigns"]) for segment in HOLDOUTS)
    )
    zero_five_loss = bool(all(float(outer[f"{segment}_failed_campaigns"]) == 0 for segment in HOLDOUTS))
    guard = bool(capacity_ok and no_worse and strict and zero_five_loss)
    promoted = selected_name if guard else "control_v189"

    frontier["selected_on_validation_first_early"] = frontier["candidate"].eq(selected_name).astype(int)
    frontier["outer_capacity_ok"] = int(capacity_ok)
    frontier["outer_no_worse_than_v189"] = int(no_worse)
    frontier["outer_strict_improvement"] = int(strict)
    frontier["outer_zero_five_loss"] = int(zero_five_loss)
    frontier["promoted"] = frontier["candidate"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "initial_horizon_confirmation_frontier_v238.csv", index=False, encoding="utf-8-sig")

    spec_by_name = {str(item["name"]): item for item in CANDIDATES}
    audits: dict[str, pd.DataFrame] = {}
    for name in ("control_v189", selected_name, promoted):
        if name in audits:
            continue
        for segment in SEGMENTS:
            _, audit = _simulate_prepared(prepared[segment], frames[segment], spec_by_name[name], with_routes=True)
            audit.insert(0, "candidate", name)
            audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_{segment}_v238.csv", index=False, encoding="utf-8-sig")
            audits[f"{name}:{segment}"] = audit

    selected_audit = audits[f"{promoted}:recent"]
    integrity = _integrity(selected_audit)
    metadata = {
        "baseline": "V189 any_after2_m0.06",
        "candidate_count": len(CANDIDATES),
        "auxiliary_predictions": "V156 causal walk-forward 30m/60m; execution remains 10m",
        "selected_on": "validation_first_early",
        "selected_candidate": selected_name,
        "promoted_candidate": promoted,
        "outer_guard": {
            "capacity_ok": capacity_ok,
            "no_worse_than_v189": no_worse,
            "strict_improvement": strict,
            "zero_five_loss_holdouts": zero_five_loss,
            "promoted": guard,
        },
        "integrity": integrity,
        "address_identity_note": "native BTC has no EVM contract; ETH 0xEeee... is a catalog sentinel only; WETH/WBTC are proxy-only",
    }
    (RESULTS_DIR / "run_metadata_v238.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report = [
        "# V238 10m 首单跨周期确认审计",
        "",
        "只执行10m；V189 的首单候选、补仓路由、单槽等待结算和最多5笔总尝试冻结。V156 的30m/60m只作为同一时点的严格因果方向确认，不执行30m/60m合约。",
        f"候选数：`{len(CANDIDATES)}`；validation_first_early 选择：`{selected_name}`；实际保留：`{promoted}`。",
        f"硬门槛：容量={capacity_ok}，留出窗口失败不变差={no_worse}，严格改善={strict}，全部留出窗口五连错为零={zero_five_loss}；升级={guard}。",
        "",
        frontier[frontier["candidate"].isin(["control_v189", selected_name])][
            [
                "candidate",
                "validation_first_early_initial_signals_per_day",
                "validation_first_early_failed_campaigns",
                "validation_first_early_first_accuracy",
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
        "若不能在全部留出窗口达到零五连错，则不替换 V189；这不是对未来100%正确的承诺。",
    ]
    (RESULTS_DIR / "REPORT_V238.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
