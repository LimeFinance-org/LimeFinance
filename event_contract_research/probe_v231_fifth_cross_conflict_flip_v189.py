#!/usr/bin/env python3
"""V231: causal fifth-attempt cross-return conflict flip on V189.

The fifth order is the last allowed attempt and therefore the only action
changed by this probe.  After four settled losses, the frozen V189 chooser
selects the next candidate as usual.  If that candidate's model direction is
in conflict with a strong, already-completed BTC-vs-ETH relative return and
its confidence is below a fixed cap, V231 reverses only the fifth execution
direction.  The no-flip control and a small period/cutoff/cap frontier are
selected on the earliest validation sub-segment.

No future label enters the rule.  The one-order-per-slot, settlement wait and
five-total-attempt controller remain unchanged.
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
import probe_v230_retry_cross_return_switch_v189 as v230  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v231"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
PERIODS = (1, 3, 6, 24, 48)
CUTOFFS = (0.0, -0.003)
P_CAPS = (0.58, 0.62)


def _simulate(
    frame: pd.DataFrame,
    period: int | None,
    cutoff: float | None,
    p_cap: float | None,
) -> tuple[dict, pd.DataFrame]:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    feature = f"cross_return_diff_{int(period)}" if period is not None else None
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = flips = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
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
        if active is not None and len(active["attempts"]) == 4 and feature is not None:
            row = context.frame.iloc[row_index]
            cross_value = pd.to_numeric(row[feature], errors="coerce")
            score = float(prepared["scores"][row_index])
            signed_conflict = (2.0 * base_direction - 1.0) * float(cross_value)
            if (
                np.isfinite(signed_conflict)
                and signed_conflict <= float(cutoff)
                and np.isfinite(score)
                and score <= float(p_cap)
            ):
                executed = 1 - base_direction
                flips += 1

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
            routes.append(v173.v70._route_record(active, bool(correct), True))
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
        routes.append(v173.v70._route_record(active, None, False))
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
        "fifth_flips": int(flips),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v230._attach_features(v230._load_frames())
    candidates = [("control_v189", None, None, None)] + [
        (
            f"flip_fifth_cross{period}_cut{cutoff:.3f}_cap{p_cap:.2f}",
            int(period),
            float(cutoff),
            float(p_cap),
        )
        for period in PERIODS
        for cutoff in CUTOFFS
        for p_cap in P_CAPS
    ]

    inner_rows: list[dict] = []
    for name, period, cutoff, p_cap in candidates:
        stats, _ = _simulate(frames["validation_first_early"], period, cutoff, p_cap)
        inner_rows.append(
            {
                "candidate": name,
                "period": period if period is not None else "none",
                "cutoff": cutoff if cutoff is not None else "none",
                "p_cap": p_cap if p_cap is not None else "none",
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
    selected_period = None if selected["period"] == "none" else int(selected["period"])
    selected_cutoff = None if selected["cutoff"] == "none" else float(selected["cutoff"])
    selected_cap = None if selected["p_cap"] == "none" else float(selected["p_cap"])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        candidate_stats, audit = _simulate(
            frames[holdout], selected_period, selected_cutoff, selected_cap
        )
        baseline_stats, _ = _simulate(frames[holdout], None, None, None)
        audits[holdout] = audit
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
    promote = bool(guard and zero_five_loss)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v231.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v231.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v231.csv",
            index=False,
            encoding="utf-8-sig",
        )

    metadata = {
        "features": [f"cross_return_diff_{period}" for period in PERIODS],
        "cutoffs": list(CUTOFFS),
        "p_caps": list(P_CAPS),
        "base_route": "V189 any_after2 margin 0.06",
        "rule_scope": "fifth attempt only after four settled losses",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_period": selected_period,
        "selected_cutoff": selected_cutoff,
        "selected_p_cap": selected_cap,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v231.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m第5笔相对收益冲突反向探针 V231",
        "",
        "V231冻结V189首单、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只有前四笔都结算错误、进入第5笔时，才用当时已完成的BTC–ETH相对收益冲突和低置信度上限决定是否反向。没有触发条件时完全沿用V189。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_selection_frontier_v231.csv`；外层逐战役比较见 `nested_outer_comparison_v231.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V231.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_period": selected_period,
                "selected_cutoff": selected_cutoff,
                "selected_p_cap": selected_cap,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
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
