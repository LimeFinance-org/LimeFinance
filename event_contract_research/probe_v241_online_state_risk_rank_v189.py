#!/usr/bin/env python3
"""V241: strictly causal campaign-state risk ranking on V189.

When both BTCUSDT and ETHUSDT pass the frozen V189 initial gate in the same
10-minute slot, V241 may choose the asset whose *previously completed* campaign
state has the lower observed five-loss rate.  The state is a small fixed key:
asset, model direction, whether the model direction changed from the prior row
for that asset, and a fixed confidence bucket.  The Bayesian estimate uses
Laplace smoothing and is only used after a fixed minimum prior count exists.

This is an asset-choice overlay, not a label filter: it does not remove a
signal, change the direction, change retry positions, or add attempts.  Every
state update is made only after a campaign has settled, so the rule is causal
and the signal count should remain close to V189.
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
import probe_v235_independent_initial_asset_rank_v189 as v235  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v241"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
MIN_PRIOR_COUNT = 12
HIGH_CONFIDENCE_CUTOFF = 0.58


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    raw = {
        "validation_first_early": early.reset_index(drop=True),
        "validation_first_late": late.reset_index(drop=True),
        "validation_second": segments["validation_second"].reset_index(drop=True),
        "old_oos": segments["old_oos"].reset_index(drop=True),
        "recent": segments["recent"].reset_index(drop=True),
    }
    # Build direction-change state once over the complete chronological
    # sequence.  This preserves the prior prediction across segment
    # boundaries instead of silently resetting the state at each holdout.
    pieces = [frame.assign(_segment=name) for name, frame in raw.items()]
    combined = _attach_state(pd.concat(pieces, ignore_index=True, sort=False))
    return {
        name: combined[combined["_segment"].eq(name)]
        .drop(columns=["_segment"], errors="ignore")
        .reset_index(drop=True)
        for name in raw
    }


def _attach_state(frame: pd.DataFrame) -> pd.DataFrame:
    work = frame.copy()
    work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
    work = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    prediction = pd.to_numeric(work["predicted_label__blend_candidate"], errors="coerce")
    previous = prediction.groupby(work["symbol"]).shift(1)
    changed = previous.notna() & prediction.ne(previous)
    high = pd.to_numeric(work["p_correct__blend_candidate"], errors="coerce").ge(
        HIGH_CONFIDENCE_CUTOFF
    )
    work["risk_state"] = (
        work["symbol"].astype(str)
        + "|d="
        + prediction.fillna(-1).astype(int).astype(str)
        + "|flip="
        + changed.astype(int).astype(str)
        + "|high="
        + high.astype(int).astype(str)
    )
    return work


def _state_counts_copy(value: dict[str, list[int]] | None) -> dict[str, list[int]]:
    return {str(key): [int(pair[0]), int(pair[1])] for key, pair in (value or {}).items()}


def _risk_value(state: str, counts: dict[str, list[int]]) -> float | None:
    pair = counts.get(str(state))
    if pair is None or int(pair[0]) < MIN_PRIOR_COUNT:
        return None
    n, failures = int(pair[0]), int(pair[1])
    return float((failures + 1.0) / (n + 2.0))


def _initial_row_pools(prepared: dict) -> list[np.ndarray]:
    # Only the ordinary V189 initial gate is re-ranked.  V166's capacity
    # fallback remains exactly where V189 used it.
    return v235._initial_eligible(prepared)


def _select_initial(
    prepared: dict,
    time_index: int,
    counts: dict[str, list[int]],
    pools: list[np.ndarray],
) -> tuple[int, bool, float | None, float | None]:
    baseline = int(prepared["initial_candidates"][time_index])
    if baseline < 0:
        return -1, False, None, None
    pool = pools[time_index]
    if len(pool) < 2:
        return baseline, False, None, None

    frame = prepared["context"].frame
    states = frame["risk_state"].astype(str).to_numpy()
    risks = [_risk_value(states[int(index)], counts) for index in pool]
    # Require a real prior estimate for every competing candidate.  This
    # avoids using a small-sample state as if it were a stable edge.
    if any(value is None for value in risks):
        return baseline, False, None, None
    scores = prepared["scores"]
    order = sorted(
        range(len(pool)),
        key=lambda position: (
            float(risks[position]),
            -float(scores[int(pool[position])]),
            int(pool[position]),
        ),
    )
    chosen = int(pool[order[0]])
    baseline_risk = _risk_value(states[baseline], counts)
    chosen_risk = float(risks[order[0]])
    if baseline_risk is None:
        baseline_risk = chosen_risk
    return chosen, bool(chosen != baseline), float(baseline_risk), chosen_risk


def _simulate(
    frame: pd.DataFrame,
    use_rank: bool,
    initial_counts: dict[str, list[int]] | None = None,
) -> tuple[dict, pd.DataFrame, dict[str, list[int]]]:
    work = _attach_state(frame)
    prepared = v173.v166._prepare_with_fallback(work)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    pools = _initial_row_pools(prepared) if use_rank else []
    counts = _state_counts_copy(initial_counts)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = ranked_initials = 0
    rank_changes = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            if use_rank:
                row_index, changed, baseline_risk, chosen_risk = _select_initial(
                    prepared, time_index, counts, pools
                )
            else:
                row_index = int(prepared["initial_candidates"][time_index])
                changed = False
                baseline_risk = chosen_risk = None
            if row_index < 0:
                continue
            ranked_initials += int(use_rank and len(pools[time_index]) >= 2)
            rank_changes += int(changed)
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            route_action = "alternate_margin" if action_index in set(RETRY_CONFIG["positions"]) else "current"
            row_index = chooser(
                prepared,
                time_index,
                route_action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            changed = False
            baseline_risk = chosen_risk = None
            executed = int(prepared["base_preds"][row_index])

        row = context.frame.iloc[row_index]
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": executed,
                "initial_direction": executed,
                "initial_state": str(row["risk_state"]),
                "initial_rank_changed": int(changed),
                "initial_baseline_risk": baseline_risk,
                "initial_chosen_risk": chosen_risk,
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
            record = v173.v70._route_record(active, bool(correct), True)
            record["initial_risk_state"] = str(active["initial_state"])
            record["initial_rank_changed"] = int(active["initial_rank_changed"])
            record["initial_baseline_risk"] = active["initial_baseline_risk"]
            record["initial_chosen_risk"] = active["initial_chosen_risk"]
            routes.append(record)
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            state = str(active["initial_state"])
            pair = counts.setdefault(state, [0, 0])
            pair[0] += 1
            pair[1] += int(not correct)
            active = None

    if active is not None and active["attempts"]:
        record = v173.v70._route_record(active, None, False)
        record["initial_risk_state"] = str(active["initial_state"])
        record["initial_rank_changed"] = int(active["initial_rank_changed"])
        record["initial_baseline_risk"] = active["initial_baseline_risk"]
        record["initial_chosen_risk"] = active["initial_chosen_risk"]
        routes.append(record)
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
        "ranked_initials": int(ranked_initials),
        "rank_changes": int(rank_changes),
    }
    return stats, pd.DataFrame(routes), counts


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _run_chain(
    frames: dict[str, pd.DataFrame],
    names: list[str],
    use_rank: bool,
) -> tuple[dict[str, dict], dict[str, pd.DataFrame], dict[str, list[int]]]:
    stats: dict[str, dict] = {}
    audits: dict[str, pd.DataFrame] = {}
    counts: dict[str, list[int]] = {}
    for name in names:
        stats[name], audits[name], counts = _simulate(frames[name], use_rank, counts)
    return stats, audits, counts


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()

    candidates = [("control_v189", False), ("online_state_risk_rank", True)]
    inner_rows: list[dict] = []
    for name, use_rank in candidates:
        stats, _, _ = _simulate(frames["validation_first_early"], use_rank)
        inner_rows.append({"candidate": name, **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else inner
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
    selected_rank = selected_name == "online_state_risk_rank"

    order = [
        "validation_first_early",
        "validation_first_late",
        "validation_second",
        "old_oos",
        "recent",
    ]
    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        index = order.index(holdout)
        prior_names = order[:index]
        candidate_stats, candidate_audits, _ = _run_chain(
            frames, prior_names + [holdout], selected_rank
        )
        baseline_stats, _, _ = _run_chain(
            frames, [holdout], False
        )
        candidate = candidate_stats[holdout]
        audits[holdout] = candidate_audits[holdout]
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline_stats[holdout]),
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
    promoted = selected_name if guard and zero_five_loss else "baseline_v189"
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    # Save both candidates on every outer window.  The nested selected table
    # above is the promotion decision; this table makes the rejected rule's
    # capacity/failure trade-off auditable without selecting on holdout data.
    frontier_rows: list[dict] = []
    for name, use_rank in candidates:
        for holdout in HOLDOUTS:
            index = order.index(holdout)
            stats_chain, _, _ = _run_chain(frames, order[: index + 1], use_rank)
            baseline_chain, _, _ = _run_chain(frames, [holdout], False)
            frontier_rows.append(
                {
                    "candidate": name,
                    "holdout": holdout,
                    **_prefix("candidate", stats_chain[holdout]),
                    "baseline_failed_campaigns": baseline_chain[holdout]["failed_campaigns"],
                    "baseline_initial_signals_per_day": baseline_chain[holdout]["initial_signals_per_day"],
                }
            )
    pd.DataFrame(frontier_rows).to_csv(
        RESULTS_DIR / "outer_candidate_frontier_v241.csv", index=False, encoding="utf-8-sig"
    )
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v241.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v241.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v241.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "state_key": "asset + model_direction + direction_change_from_prior_asset_row + p_correct>=0.58",
        "min_prior_count": MIN_PRIOR_COUNT,
        "laplace_smoothing": "(failures+1)/(completed+2)",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": promoted,
    }
    (RESULTS_DIR / "run_metadata_v241.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m历史战役状态风险排序探针 V241",
        "",
        "V241不删信号，只在同一10m槽已有两个V189合格初始候选时，用此前已完成战役的状态条件五连错率排序资产。状态固定为：资产、模型方向、相对该资产上一行模型方向是否翻转、p_correct是否达到0.58；至少12个历史完成战役后才启用，并使用Laplace平滑。",
        "所有统计均按时间顺序更新：当前战役未结算前不进入历史，当前槽标签不进入排序；V189的补仓、结算等待、单槽一单和最多5次总尝试不变。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v241.csv`；外层逐战役比较见 `nested_outer_comparison_v241.csv`；全部候选外层结果见 `outer_candidate_frontier_v241.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V241.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": promoted,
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
