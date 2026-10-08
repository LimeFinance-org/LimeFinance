#!/usr/bin/env python3
"""V245: small direction/asset-scope extension of the V214 conflict probe.

V214 already rejected a symmetric initial flip based on the causal
``cross_return_diff_48`` feature.  V245 asks one narrower, predeclared
question: was the symmetric rule too broad?  It keeps the same feature,
cutoffs, confidence caps, V189 retry route and strict five-total-attempt
controller, and only varies a small scope family (direction and asset).

Selection is made on the earliest validation segment only.  Later validation,
old OOS and recent data are untouched holdouts.  This file is an audit probe;
it promotes nothing unless every outer guard passes.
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
import probe_v214_initial_cross_conflict_flip_v189 as v214  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v245"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
FEATURE = "cross_return_diff_48"

# Fixed before any outer replay.  These are the central values from the
# already audited V214 probe, deliberately not a new broad quantile search.
CUTOFFS = (-0.010, -0.007, -0.005)
P_CAPS = (0.60, 0.66)
SCOPES = ("all", "up_only", "down_only", "btc_only", "eth_only", "up_or_btc", "up_or_eth")


def _load_frames() -> dict[str, pd.DataFrame]:
    return v214._attach_feature(v214._load_frames())


def _scope_allows(scope: str, row: pd.Series, direction: int) -> bool:
    symbol = str(row["symbol"])
    if scope == "all":
        return True
    if scope == "up_only":
        return direction == 1
    if scope == "down_only":
        return direction == 0
    if scope == "btc_only":
        return symbol == "BTCUSDT"
    if scope == "eth_only":
        return symbol == "ETHUSDT"
    if scope == "up_or_btc":
        return direction == 1 or symbol == "BTCUSDT"
    if scope == "up_or_eth":
        return direction == 1 or symbol == "ETHUSDT"
    raise ValueError(scope)


def _should_flip(
    row_index: int,
    prepared: dict,
    cutoff: float,
    p_cap: float,
    scope: str,
) -> bool:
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
        and _scope_allows(scope, row, direction)
    )


def _simulate(
    frame: pd.DataFrame,
    cutoff: float | None,
    p_cap: float,
    scope: str,
) -> tuple[dict, pd.DataFrame]:
    """Replay the exact V189 route with one optional initial scope flip."""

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
            if cutoff is not None and _should_flip(
                row_index, prepared, cutoff, p_cap, scope
            ):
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
    frames = _load_frames()

    candidates = [("control_v189", None, 0.66, "none")]
    candidates.extend(
        (
            f"cross48_{scope}_cut{cutoff:.3f}_cap{p_cap:.2f}",
            cutoff,
            p_cap,
            scope,
        )
        for scope in SCOPES
        for cutoff in CUTOFFS
        for p_cap in P_CAPS
    )

    inner_rows: list[dict] = []
    for name, cutoff, p_cap, scope in candidates:
        stats, _ = _simulate(frames["validation_first_early"], cutoff, p_cap, scope)
        inner_rows.append(
            {
                "candidate": name,
                "cutoff": cutoff,
                "p_cap": p_cap,
                "scope": scope,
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
            "stats_initial_flips",
            "candidate",
        ],
        ascending=[True, True, False, False, True, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_cutoff = None if pd.isna(selected["cutoff"]) else float(selected["cutoff"])
    selected_cap = float(selected["p_cap"])
    selected_scope = str(selected["scope"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate_stats, candidate_audit = _simulate(
            frames[holdout], selected_cutoff, selected_cap, selected_scope
        )
        baseline_stats, baseline_audit = _simulate(frames[holdout], None, 0.66, "none")
        candidate_audit.insert(0, "configuration", selected_name)
        candidate_audit.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v245.csv",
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
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v245.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v245.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "feature": FEATURE,
        "cutoffs": list(CUTOFFS),
        "p_caps": list(P_CAPS),
        "scopes": list(SCOPES),
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_cutoff": selected_cutoff,
        "selected_p_cap": selected_cap,
        "selected_scope": selected_scope,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v245.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m初始跨资产冲突范围复核 V245",
        "",
        "V245冻结V189首单资格、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只复核V214已用特征在有限方向/资产范围内是否过宽。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v245.csv`；外层逐战役统计见 `nested_outer_comparison_v245.csv`。",
        "该探针只作范围诊断；外层失败时不升级为执行规则。",
    ]
    (RESULTS_DIR / "REPORT_V245.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
