#!/usr/bin/env python3
"""V214: causal initial cross-asset conflict flip on the frozen V189 route.

V204/V205 tested unconditional and score-only retry flips.  V214 asks a
narrower question: can a completed 48-bar BTC-vs-ETH return spread identify a
strong conflict with the model direction at the *initial* signal?  If so, the
initial executed direction is flipped once; the V189 asset-switch retry route
then remains unchanged and sees the settled initial direction.

The feature is already available at decision time.  The cutoff and confidence
cap are a small predeclared frontier, selected only on the earliest validation
half.  Later validation, old OOS and recent data are untouched holdouts.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v214"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
FEATURE = "cross_return_diff_48"

# These values are fixed before the outer holdouts are replayed.  The feature
# is a signed BTC-vs-ETH return difference; negative signed conflict means the
# model direction and the spread disagree.  The 0.66 cap avoids overriding a
# very high-confidence model signal.
CUTOFFS = (-0.010, -0.007, -0.005, -0.003, 0.000)
P_CAPS = (0.60, 0.66)


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


def _attach_feature(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    extra = events[["event_time", "symbol", FEATURE]].copy()
    output: dict[str, pd.DataFrame] = {}
    for name, frame in frames.items():
        work = frame.copy()
        work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
        if FEATURE in work.columns:
            work = work.drop(columns=[FEATURE])
        work = work.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        missing = int(work[FEATURE].isna().sum())
        if missing:
            raise RuntimeError(f"missing {FEATURE} rows on {name}: {missing}")
        output[name] = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _should_flip(row_index: int, prepared: dict, cutoff: float, p_cap: float) -> bool:
    context = prepared["context"]
    row = context.frame.iloc[int(row_index)]
    value = float(row[FEATURE])
    score = float(prepared["scores"][row_index])
    direction = int(prepared["base_preds"][row_index])
    signed_conflict = (2.0 * direction - 1.0) * value
    return bool(
        np.isfinite(signed_conflict)
        and signed_conflict <= float(cutoff)
        and np.isfinite(score)
        and score <= float(p_cap)
    )


def _simulate(
    frame: pd.DataFrame,
    cutoff: float | None,
    p_cap: float,
) -> tuple[dict, pd.DataFrame]:
    """Replay V189 with one optional initial-direction override."""

    prepared = v173.v166._prepare_with_fallback(frame)
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = flips = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            base_direction = int(prepared["base_preds"][row_index])
            executed = base_direction
            if cutoff is not None and _should_flip(row_index, prepared, cutoff, p_cap):
                executed = 1 - base_direction
                flips += 1
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            action = (
                "alternate_margin"
                if action_index in set(RETRY_CONFIG["positions"])
                else "current"
            )
            row_index = chooser(
                prepared,
                time_index,
                action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            base_direction = int(prepared["base_preds"][row_index])
            executed = base_direction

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
        "initial_flips": int(flips),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _attach_feature(_load_frames())

    candidates = [("control_v189", None, 0.66)]
    candidates.extend(
        (f"cross48_cut{cutoff:.3f}_cap{p_cap:.2f}", cutoff, p_cap)
        for cutoff in CUTOFFS
        for p_cap in P_CAPS
    )

    inner_rows: list[dict] = []
    for name, cutoff, p_cap in candidates:
        stats, _ = _simulate(frames["validation_first_early"], cutoff, p_cap)
        inner_rows.append(
            {
                "candidate": name,
                "cutoff": cutoff,
                "p_cap": p_cap,
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_cutoff = None if pd.isna(selected["cutoff"]) else float(selected["cutoff"])
    selected_cap = float(selected["p_cap"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate_stats, candidate_audit = _simulate(
            frames[holdout], selected_cutoff, selected_cap
        )
        baseline_stats, baseline_audit = _simulate(frames[holdout], None, 0.66)
        candidate_audit.insert(0, "configuration", selected_name)
        candidate_audit.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v214.csv",
            index=False,
            encoding="utf-8-sig",
        )
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate_stats),
                **_prefix("baseline_v189", baseline_stats),
            }
        )
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v214.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v214.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "feature": FEATURE,
        "cutoffs": list(CUTOFFS),
        "p_caps": list(P_CAPS),
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_cutoff": selected_cutoff,
        "selected_p_cap": selected_cap,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v214.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m初始跨资产冲突翻转探针 V214",
        "",
        "V214冻结V189首单候选、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只在初始信号处用已完成的BTC/ETH 48根收益差做一次方向冲突翻转。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v214.csv`；外层逐战役统计见 `nested_outer_comparison_v214.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V214.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189",
                "outer": outer.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
