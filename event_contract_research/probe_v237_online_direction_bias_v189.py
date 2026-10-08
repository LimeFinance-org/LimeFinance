#!/usr/bin/env python3
"""V237: strictly causal asset/direction online bias on the V189 route.

V237 freezes V189's initial eligibility, asset choice, retry chooser, one
order per 10-minute slot and five-total-attempt controller.  It tests one
small adaptive hypothesis: if the frozen model's previously settled
predictions for the same asset and same model direction have recently been
below a fixed hit-rate threshold, reverse the *executed* direction.  The
asset choice and score gate are never changed by this overlay.

The rolling statistic is computed from rows strictly earlier than the current
row.  Each asset has one row per event time, so no same-time cross-asset label
can leak into the decision.  Selection is on the earliest validation half;
the later validation, old OOS and recent windows are holdouts.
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
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v237"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
WINDOWS = (48, 96)
FLIP_THRESHOLDS = (0.48, 0.50)
MIN_COUNT = 24
SCOPES = {
    "initial_only": ("initial",),
    "after_two_losses": (1, 2, 3),
    "all_orders": ("initial", 0, 1, 2, 3),
}


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early.reset_index(drop=True),
        "validation_first_late": late.reset_index(drop=True),
        "validation_second": segments["validation_second"].reset_index(drop=True),
        "old_oos": segments["old_oos"].reset_index(drop=True),
        "recent": segments["recent"].reset_index(drop=True),
    }


def _history(frames: dict[str, pd.DataFrame], name: str) -> pd.DataFrame:
    order = (
        "validation_first_early",
        "validation_first_late",
        "validation_second",
        "old_oos",
        "recent",
    )
    index = order.index(name)
    if index == 0:
        return frames[name].iloc[0:0].copy()
    return pd.concat([frames[item] for item in order[:index]], ignore_index=True)


def _add_online_state(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    window: int,
    threshold: float,
) -> pd.DataFrame:
    """Attach a no-lookahead flip flag to one chronological segment."""
    current = frame.copy()
    current["event_time"] = pd.to_datetime(current["event_time"], utc=True)
    prior = history.copy()
    prior["event_time"] = pd.to_datetime(prior["event_time"], utc=True)
    prior["_is_history"] = 1
    current["_is_history"] = 0
    combined = pd.concat([prior, current], ignore_index=True)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    pred = combined["predicted_label__blend_candidate"].astype(int)
    label = combined["label"].astype(int)
    combined["_same_direction"] = pred
    combined["_correct"] = (pred == label).astype(float)
    combined["_prior_count"] = np.nan
    combined["_prior_hit_rate"] = np.nan

    # One row per asset per event time makes the shift strictly causal inside
    # each group.  The current row is excluded before the rolling window.
    for _, group in combined.groupby(["symbol", "_same_direction"], sort=False):
        ordered = group.sort_values("event_time")
        correct = ordered["_correct"].astype(float)
        prior_count = correct.shift(1).rolling(
            int(window), min_periods=1
        ).count()
        prior_hits = correct.shift(1).rolling(
            int(window), min_periods=1
        ).sum()
        combined.loc[ordered.index, "_prior_count"] = prior_count.to_numpy()
        combined.loc[ordered.index, "_prior_hit_rate"] = (
            prior_hits / prior_count.replace(0.0, np.nan)
        ).to_numpy()

    target = combined[combined["_is_history"].eq(0)].copy()
    target["online_prior_count"] = target["_prior_count"].astype(float)
    target["online_prior_hit_rate"] = target["_prior_hit_rate"].astype(float)
    target["online_flip"] = (
        target["_prior_count"].ge(MIN_COUNT)
        & target["_prior_hit_rate"].lt(float(threshold))
    ).astype(int)
    return target.drop(
        columns=[
            "_is_history",
            "_same_direction",
            "_correct",
            "_prior_count",
            "_prior_hit_rate",
        ],
        errors="ignore",
    ).sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _simulate(
    frame: pd.DataFrame,
    scope: tuple[object, ...],
) -> tuple[dict, pd.DataFrame]:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    flip = (
        context.frame["online_flip"].astype(int).to_numpy()
        if "online_flip" in context.frame
        else np.zeros(len(context.frame), dtype=int)
    )
    scope_set = set(scope)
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
            executed = int(prepared["base_preds"][row_index])
            if "initial" in scope_set and flip[row_index]:
                executed = 1 - executed
                flips += 1
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            route_action = (
                "alternate_margin"
                if action_index in set(RETRY_CONFIG["positions"])
                else "current"
            )
            row_index = chooser(
                prepared,
                time_index,
                route_action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
            if action_index in scope_set and flip[row_index]:
                executed = 1 - executed
                flips += 1

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": int(prepared["base_preds"][row_index]),
                "initial_direction": int(executed),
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
                "online_flip": int(flip[row_index]),
                "online_prior_hit_rate": float(
                    context.frame["online_prior_hit_rate"].iloc[row_index]
                )
                if "online_prior_hit_rate" in context.frame
                and pd.notna(context.frame["online_prior_hit_rate"].iloc[row_index])
                else np.nan,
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
        "online_flips": int(flips),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    specs = [
        (window, threshold, scope_name, tuple(scope))
        for window in WINDOWS
        for threshold in FLIP_THRESHOLDS
        for scope_name, scope in SCOPES.items()
    ]

    transformed: dict[tuple[int, float, str, str], pd.DataFrame] = {}
    for window, threshold, scope_name, _ in specs:
        for name, frame in frames.items():
            transformed[(window, threshold, scope_name, name)] = _add_online_state(
                frame, _history(frames, name), window, threshold
            )

    inner_rows: list[dict] = []
    control_stats, _ = v189._simulate(
        frames["validation_first_early"], RETRY_CONFIG, RETRY_MARGIN
    )
    inner_rows.append(
        {
            "candidate": "control_v189",
            "window": np.nan,
            "flip_threshold": np.nan,
            "scope": "none",
            **_prefix("stats", control_stats),
        }
    )
    for window, threshold, scope_name, scope in specs:
        stats, _ = _simulate(
            transformed[(window, threshold, scope_name, "validation_first_early")],
            scope,
        )
        inner_rows.append(
            {
                "candidate": f"online_{scope_name}_w{window}_t{threshold:.2f}",
                "window": int(window),
                "flip_threshold": float(threshold),
                "scope": scope_name,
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
    selected_window = None if pd.isna(selected["window"]) else int(selected["window"])
    selected_threshold = (
        None if pd.isna(selected["flip_threshold"]) else float(selected["flip_threshold"])
    )
    selected_scope_name = str(selected["scope"])
    selected_scope = () if selected_scope_name == "none" else tuple(SCOPES[selected_scope_name])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        if selected_window is None:
            candidate_stats, audit = v189._simulate(
                frames[holdout], RETRY_CONFIG, RETRY_MARGIN
            )
        else:
            candidate_stats, audit = _simulate(
                transformed[(selected_window, selected_threshold, selected_scope_name, holdout)],
                selected_scope,
            )
        baseline_stats, _ = v189._simulate(frames[holdout], RETRY_CONFIG, RETRY_MARGIN)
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
    strict_accuracy = bool(
        (outer["candidate_first_accuracy"] > outer["baseline_v189_first_accuracy"]).any()
    )
    guard = bool(capacity_ok and no_worse and (strict or strict_accuracy))
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_risk_improvement"] = int(strict)
    outer["strict_first_accuracy_improvement"] = int(strict_accuracy)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v237.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v237.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v237.csv",
            index=False,
            encoding="utf-8-sig",
        )

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "windows_rows_per_asset": list(WINDOWS),
        "flip_thresholds": list(FLIP_THRESHOLDS),
        "min_count": MIN_COUNT,
        "scopes": {key: list(value) for key, value in SCOPES.items()},
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_window": selected_window,
        "selected_flip_threshold": selected_threshold,
        "selected_scope": selected_scope_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v237.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m资产×方向在线偏差探针 V237",
        "",
        "V237冻结V189的资产选择、门槛、补仓路由、单槽一单、等待结算和最多5次总尝试；只用当前资产、当前模型方向在严格先前窗口内的已结算命中率决定是否反转执行方向。当前行及同槽另一资产的标签均不进入统计。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层五次全错是否为零：`{'是' if zero_five_loss else '否'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v237.csv`；外层逐窗口比较见 `nested_outer_comparison_v237.csv`。",
        "该探针只使用已结算历史，若外层失败不升级为执行规则。",
    ]
    (RESULTS_DIR / "REPORT_V237.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": metadata["promoted"],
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
