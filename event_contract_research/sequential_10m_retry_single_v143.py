#!/usr/bin/env python3
"""Low-dimensional V143 probe for one-attempt-only retry flips.

V104 found one HistGB retry classifier row that looked better on the two
holdout windows, but it was worse on validation's second half.  V143 keeps
the same causal classifier and tests only whether enabling it at one retry
ordinal (rather than every retry) removes that conflict.  The initial
candidate, asset, thresholds, one-order state machine and five-total-attempt
limit remain frozen.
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

import sequential_10m_flip_classifier_v104 as v104  # noqa: E402
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v143"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
FLIP_THRESHOLDS = (0.60, 0.65)
SCORE_CUTOFFS = (0.58, 0.62)
MODEL_KINDS = ("hist", "lgbm", "logistic")


def _stats_template(prepared: dict) -> dict:
    return {
        "initial_signals": 0,
        "orders": 0,
        "complete_campaigns": 0,
        "successes_within_5": 0,
        "failed_campaigns": 0,
        "first_correct_total": 0,
        "attempts_total": 0,
        "recovery_stake_pnl": 0.0,
        "max_attempts": 0,
        "incomplete_campaigns": 0,
        "days": int(prepared["days"]),
    }


def _simulate(
    oracle: v104.FlipOracle,
    flip_threshold: float | None,
    score_cutoff: float | None,
    only_attempt: int | None,
    *,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Simulate one causal route; ``only_attempt`` is zero-based after entry."""

    prepared = oracle.prepared
    context = oracle.context
    active: dict | None = None
    routes: list[dict] = []
    stats = _stats_template(prepared)

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            flip_probability = np.nan
            score = float(prepared["scores"][row_index]) if row_index >= 0 else np.nan
            executed = int(prepared["base_preds"][row_index]) if row_index >= 0 else 0
            flipped = 0
        else:
            attempts = active["attempts"]
            row_index = int(prepared["retry_candidates"][time_index])
            if row_index < 0:
                continue
            attempt_index = len(attempts)
            state = (
                attempt_index,
                int(attempts[-1]["executed"]),
                int(active["initial_direction"]),
                int(attempts[-1]["symbol"] == "BTCUSDT"),
            )
            flip_probability = float(oracle.p_flip(state)[row_index])
            score = float(prepared["scores"][row_index])
            base_direction = int(prepared["base_preds"][row_index])
            flipped = int(
                only_attempt is not None
                and attempt_index == int(only_attempt)
                and flip_probability >= float(flip_threshold)
                and score >= float(score_cutoff)
            )
            executed = 1 - base_direction if flipped else base_direction

        if row_index < 0:
            continue
        row_index = int(row_index)
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": score,
                "initial_direction": executed,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        base_direction = int(prepared["base_preds"][row_index])
        label = int(prepared["labels"][row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": base_direction,
                "executed": int(executed),
                "label": label,
                "score": score,
                "flip": int(flipped),
                "flip_prob": float(flip_probability) if np.isfinite(flip_probability) else 0.0,
                "stake": float(stake),
                "correct": correct,
            }
        )
        stats["orders"] += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            stats["complete_campaigns"] += 1
            stats["successes_within_5"] += correct
            stats["failed_campaigns"] += 1 - correct
            stats["first_correct_total"] += int(attempts[0]["correct"])
            stats["attempts_total"] += len(attempts)
            stats["recovery_stake_pnl"] += (
                1.0 if correct else -sum(item["stake"] for item in attempts)
            )
            stats["max_attempts"] = max(stats["max_attempts"], len(attempts))
            if with_routes:
                routes.append(v104._route_record(active, bool(correct), True))
            active = None

    if active is not None and active["attempts"]:
        stats["incomplete_campaigns"] += 1
        stats["max_attempts"] = max(stats["max_attempts"], len(active["attempts"]))
        if with_routes:
            routes.append(v104._route_record(active, None, False))

    stats["initial_signals"] = stats["complete_campaigns"] + stats["incomplete_campaigns"]
    days = max(int(stats.pop("days")), 1)
    result = {
        "initial_signals": int(stats["initial_signals"]),
        "initial_signals_per_day": float(stats["initial_signals"] / days),
        "orders": int(stats["orders"]),
        "orders_per_day": float(stats["orders"] / days),
        "complete_campaigns": int(stats["complete_campaigns"]),
        "complete_campaigns_per_day": float(stats["complete_campaigns"] / days),
        "successes_within_5": int(stats["successes_within_5"]),
        "failed_campaigns": int(stats["failed_campaigns"]),
        "recovery_accuracy": float(
            stats["successes_within_5"] / max(stats["complete_campaigns"], 1)
        ),
        "first_accuracy": float(
            stats["first_correct_total"] / stats["complete_campaigns"]
        )
        if stats["complete_campaigns"]
        else np.nan,
        "average_attempts": float(
            stats["attempts_total"] / stats["complete_campaigns"]
        )
        if stats["complete_campaigns"]
        else np.nan,
        "recovery_stake_pnl": float(stats["recovery_stake_pnl"]),
        "max_attempts": int(stats["max_attempts"]),
        "max_topups": int(max(stats["max_attempts"] - 1, 0)),
        "incomplete_campaigns": int(stats["incomplete_campaigns"]),
        "cooldown_skipped_slots": 0,
    }
    return result, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _prepare_segments() -> tuple[dict[str, pd.DataFrame], dict[str, dict]]:
    validation_raw, old_raw = v92._load_frames()
    recent_raw = v104._load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = v92._split_validation(validation_all)
    development_raw = pd.concat([validation_raw, old_raw], ignore_index=True).sort_values(
        ["event_time", "symbol"]
    )
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(
        pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(
            ["event_time", "symbol"]
        )
    )
    segments = {
        "validation_second": validation_second,
        "old_oos": development_all[development_all["event_time"] >= old_raw["event_time"].min()].copy(),
        "recent": recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy(),
    }
    metadata = {
        "validation_first": validation_first,
        "validation_all": validation_all,
        "development_all": development_all,
        "validation_raw": validation_raw,
        "old_raw": old_raw,
        "recent_raw": recent_raw,
    }
    return segments, metadata


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments, metadata = _prepare_segments()
    oracles: dict[str, dict[str, v104.FlipOracle]] = {}
    for kind in MODEL_KINDS:
        model_val, _ = v104._fit_flip_model(metadata["validation_first"], kind)
        model_old, _ = v104._fit_flip_model(metadata["validation_all"], kind)
        model_recent, _ = v104._fit_flip_model(metadata["development_all"], kind)
        oracles[kind] = {
            "validation_second": v104.FlipOracle(
                v104._state_prepare(segments["validation_second"]), model_val
            ),
            "old_oos": v104.FlipOracle(v104._state_prepare(segments["old_oos"]), model_old),
            "recent": v104.FlipOracle(v104._state_prepare(segments["recent"]), model_recent),
        }

    baseline_policy = v104.POLICY
    baseline = {}
    for name, frame in (
        ("validation_second", segments["validation_second"]),
        ("old_oos", segments["old_oos"]),
        ("recent", segments["recent"]),
    ):
        baseline[name] = v92._simulate(frame, baseline_policy)[0]

    rows: list[dict] = []
    audit_cache: dict[tuple[str, str, int, float, float], pd.DataFrame] = {}
    for kind in MODEL_KINDS:
        for only_attempt in range(1, MAX_ATTEMPTS):
            for flip_threshold in FLIP_THRESHOLDS:
                for score_cutoff in SCORE_CUTOFFS:
                    row = {
                        "model": kind,
                        "only_attempt": only_attempt + 1,
                        "flip_threshold": flip_threshold,
                        "score_cutoff": score_cutoff,
                    }
                    for segment_name in ("validation_second", "old_oos", "recent"):
                        stats, audit = _simulate(
                            oracles[kind][segment_name],
                            flip_threshold,
                            score_cutoff,
                            only_attempt,
                            with_routes=True,
                        )
                        row.update(_prefix(segment_name, stats))
                        audit_cache[(kind, segment_name, only_attempt, flip_threshold, score_cutoff)] = audit
                    rows.append(row)

    baseline_row = {
        "model": "baseline_v93",
        "only_attempt": np.nan,
        "flip_threshold": np.nan,
        "score_cutoff": np.nan,
    }
    for segment_name, stats in baseline.items():
        baseline_row.update(_prefix(segment_name, stats))
    frontier = pd.DataFrame([baseline_row, *rows])
    candidates = frontier[frontier["model"].ne("baseline_v93")].copy()
    eligible = candidates[candidates["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else candidates
    chosen = pool.sort_values(
        [
            "validation_second_failed_campaigns",
            "validation_second_incomplete_campaigns",
            "validation_second_first_accuracy",
            "validation_second_recovery_stake_pnl",
            "validation_second_initial_signals_per_day",
            "model",
            "only_attempt",
            "flip_threshold",
            "score_cutoff",
        ],
        ascending=[True, True, False, False, False, True, True, True, True],
    ).iloc[0]
    comparisons = (
        ("validation_second", "failed_campaigns"),
        ("old_oos", "failed_campaigns"),
        ("recent", "failed_campaigns"),
        ("validation_second", "incomplete_campaigns"),
        ("old_oos", "incomplete_campaigns"),
        ("recent", "incomplete_campaigns"),
    )
    capacity_ok = all(
        float(chosen[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in ("validation_second", "old_oos", "recent")
    )
    guard = capacity_ok and all(
        float(chosen[f"{segment}_{metric}"]) <= float(baseline[segment][metric])
        for segment, metric in comparisons
    ) and any(
        float(chosen[f"{segment}_{metric}"]) < float(baseline[segment][metric])
        for segment, metric in comparisons
    )
    promoted = chosen if guard else baseline_row
    frontier["selected_on_validation"] = (
        frontier["model"].eq(chosen["model"])
        & frontier["only_attempt"].eq(chosen["only_attempt"])
        & frontier["flip_threshold"].eq(chosen["flip_threshold"])
        & frontier["score_cutoff"].eq(chosen["score_cutoff"])
    ).astype(int)
    frontier["promoted"] = (
        frontier["model"].eq(promoted["model"])
        & frontier["only_attempt"].eq(promoted["only_attempt"])
        & frontier["flip_threshold"].eq(promoted["flip_threshold"])
        & frontier["score_cutoff"].eq(promoted["score_cutoff"])
    ).astype(int)
    frontier = frontier.sort_values(
        ["promoted", "selected_on_validation", "old_oos_failed_campaigns", "recent_failed_campaigns"],
        ascending=[False, False, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "retry_single_frontier_v143.csv", index=False, encoding="utf-8-sig")

    if promoted["model"] == "baseline_v93":
        old_audit = v92._simulate(segments["old_oos"], baseline_policy, with_routes=True)[1]
        recent_audit = v92._simulate(segments["recent"], baseline_policy, with_routes=True)[1]
    else:
        key = (
            str(promoted["model"]),
            "old_oos",
            int(promoted["only_attempt"] - 1),
            float(promoted["flip_threshold"]),
            float(promoted["score_cutoff"]),
        )
        old_audit = audit_cache[key]
        recent_audit = audit_cache[(key[0], "recent", key[2], key[3], key[4])]
    old_audit.to_csv(RESULTS_DIR / "signal_audit_old_oos_v143.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_recent_v143.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m单次补仓反转 V143",
        "",
        "V143 复用 V104 的因果补仓反转分类器，但每个候选只在第2/3/4/5笔中的一个预先固定序号启用；首单、资产、阈值、同向门控和五笔状态机全部冻结。",
        "",
        f"validation后半段选择：`{chosen['model']}/attempt{int(chosen['only_attempt'])}/flip{float(chosen['flip_threshold']):.2f}/score{float(chosen['score_cutoff']):.2f}`。",
        f"三段容量与失败保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted['model']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`retry_single_frontier_v143.csv`；逐战役审计：`signal_audit_old_oos_v143.csv`、`signal_audit_recent_v143.csv`。",
        "",
        "V143 不改变首单信号数量；若三段中任一段失败或容量不足，则不替换 V93。",
    ]
    (RESULTS_DIR / "REPORT_V143.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v143.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "model_kinds": list(MODEL_KINDS),
                "flip_thresholds": list(FLIP_THRESHOLDS),
                "score_cutoffs": list(SCORE_CUTOFFS),
                "selection": "validation second half; old OOS and recent are independent audits",
                "holdout_guard": "all audited failure/incomplete counts not worse and at least one strict improvement; capacity >=40/day",
                "selected_model": str(chosen["model"]),
                "promoted_model": str(promoted["model"]),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_model": str(chosen["model"]),
                "selected_attempt": int(chosen["only_attempt"]),
                "selected_validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "selected_old_failures": int(chosen["old_oos_failed_campaigns"]),
                "selected_recent_failures": int(chosen["recent_failed_campaigns"]),
                "promoted_model": str(promoted["model"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
