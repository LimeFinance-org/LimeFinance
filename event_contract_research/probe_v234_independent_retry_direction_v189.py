#!/usr/bin/env python3
"""V234: independent causal direction as a narrow V189 overlay.

V234 freezes V189's asset selector, score margin, one-order-per-slot rule and
five-total-attempt controller.  It adds one deliberately small hypothesis:
the frozen V189 row is still selected, but its executed direction may follow a
separate low-dimensional causal model after the campaign has already lost two
settled attempts.  A second scope tests the same direction override on the
initial signal only.  The independent model is retrained every 14 days using
only labels known before each prediction block.

This is a direction-diversification probe, not a signal-count expansion.  It
is promoted only when all four outer windows keep capacity and do not worsen
five-loss or incomplete campaigns, with a strict outer improvement in either
risk or first-signal accuracy.  The five-loss result is reported separately;
no finite backtest is treated as a guarantee of future zero five-loss events.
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
import probe_v193_low_dim_blend as v193  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v234"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
STEP_DAYS = 14
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")

RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06

# These are fixed before reading any holdout result.  The independent model is
# intentionally not allowed to alter asset choice or score eligibility.
SCOPES = {
    "initial_only": ("initial",),
    "after_two_losses": (1, 2, 3),
    "initial_and_after_two_losses": ("initial", 1, 2, 3),
}
CONFIDENCE_THRESHOLDS = (0.50, 0.54)
MODEL_KINDS = tuple(v193.MODEL_KINDS)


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


def _attach_independent(
    frame: pd.DataFrame,
    raw_predictions: pd.DataFrame,
) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.merge(
        raw_predictions,
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )
    missing = int(output["p_up__independent"].isna().sum())
    if missing:
        raise RuntimeError(f"independent model predictions missing for {missing} rows")
    return output


def _build_attached(frames: dict[str, pd.DataFrame]) -> dict[str, dict[str, pd.DataFrame]]:
    """Build segment-specific, strictly causal independent predictions."""
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    missing_features = [name for name in v193.RAW_FEATURES if name not in events.columns]
    if missing_features:
        raise RuntimeError(f"raw event features missing: {missing_features}")

    attached: dict[str, dict[str, pd.DataFrame]] = {}
    for segment_name, frame in frames.items():
        start = pd.Timestamp(frame["event_time"].min())
        end = pd.Timestamp(frame["event_time"].max()) + pd.Timedelta(minutes=HORIZON_MINUTES)
        attached[segment_name] = {}
        for kind in MODEL_KINDS:
            raw = v193._raw_predictions(events, start, end, kind)
            raw = raw.rename(columns={"p_up__raw_model": "p_up__independent"})
            attached[segment_name][kind] = _attach_independent(frame, raw)
    return attached


def _direction_override(
    raw_p_up: float,
    current: int,
    confidence_threshold: float,
) -> tuple[int, int]:
    if not np.isfinite(raw_p_up):
        return int(current), 0
    raw_direction = int(float(raw_p_up) >= 0.5)
    raw_confidence = max(float(raw_p_up), 1.0 - float(raw_p_up))
    if raw_confidence < float(confidence_threshold):
        return int(current), 0
    return raw_direction, int(raw_direction != int(current))


def _simulate(
    frame: pd.DataFrame,
    scope: tuple[object, ...],
    confidence_threshold: float,
) -> tuple[dict, pd.DataFrame]:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    if "p_up__independent" in context.frame:
        independent = pd.to_numeric(
            context.frame["p_up__independent"], errors="coerce"
        ).to_numpy(float)
    else:
        # The explicit control does not need an independent prediction.
        independent = np.full(len(context.frame), np.nan, dtype=float)
    scope_set = set(scope)
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    initial_overrides = retry_overrides = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            current = int(prepared["base_preds"][row_index])
            executed = current
            if "initial" in scope_set:
                executed, changed = _direction_override(
                    independent[row_index], current, confidence_threshold
                )
                initial_overrides += int(changed)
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
            current = int(prepared["base_preds"][row_index])
            executed = current
            if action_index in scope_set:
                executed, changed = _direction_override(
                    independent[row_index], current, confidence_threshold
                )
                retry_overrides += int(changed)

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
                "independent_p_up": float(independent[row_index]),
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
        "initial_direction_overrides": int(initial_overrides),
        "retry_direction_overrides": int(retry_overrides),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _name(kind: str, scope_name: str, confidence_threshold: float) -> str:
    return f"{kind}_{scope_name}_c{confidence_threshold:.2f}"


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    attached = _build_attached(frames)

    candidates = [("control_v189", "control", (), 0.50)]
    for kind in MODEL_KINDS:
        for scope_name, scope in SCOPES.items():
            for confidence_threshold in CONFIDENCE_THRESHOLDS:
                candidates.append(
                    (
                        _name(kind, scope_name, confidence_threshold),
                        kind,
                        tuple(scope),
                        float(confidence_threshold),
                    )
                )

    inner_rows: list[dict] = []
    for name, kind, scope, confidence_threshold in candidates:
        if kind == "control":
            candidate_frame = frames["validation_first_early"].copy()
        else:
            candidate_frame = attached["validation_first_early"][kind]
        stats, _ = _simulate(candidate_frame, scope, confidence_threshold)
        inner_rows.append(
            {
                "candidate": name,
                "kind": kind,
                "scope": "initial" if kind == "control" else next(
                    key for key, value in SCOPES.items() if tuple(value) == scope
                ),
                "confidence_threshold": float(confidence_threshold),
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
    selected_kind = str(selected["kind"])
    selected_scope = tuple() if selected_kind == "control" else tuple(
        SCOPES[str(selected["scope"])]
    )
    selected_threshold = float(selected["confidence_threshold"])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        candidate_frame = (
            frames[holdout]
            if selected_kind == "control"
            else attached[holdout][selected_kind]
        )
        candidate_stats, audit = _simulate(
            candidate_frame, selected_scope, selected_threshold
        )
        baseline_stats, _ = _simulate(frames[holdout], (), 0.50)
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

    capacity_ok = bool(
        outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    no_worse_risk = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (
            outer["candidate_incomplete_campaigns"]
            <= outer["baseline_v189_incomplete_campaigns"]
        ).all()
    )
    strict_risk = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (
            outer["candidate_incomplete_campaigns"]
            < outer["baseline_v189_incomplete_campaigns"]
        ).any()
    )
    strict_first_accuracy = bool(
        (
            outer["candidate_first_accuracy"]
            > outer["baseline_v189_first_accuracy"]
        ).any()
    )
    guard = bool(capacity_ok and no_worse_risk and (strict_risk or strict_first_accuracy))
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    inner["promoted"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse_risk"] = int(no_worse_risk)
    outer["strict_risk_improvement"] = int(strict_risk)
    outer["strict_first_accuracy_improvement"] = int(strict_first_accuracy)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v234.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v234.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v234.csv",
            index=False,
            encoding="utf-8-sig",
        )

    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "independent_features": list(v193.RAW_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "scopes": {key: list(value) for key, value in SCOPES.items()},
        "confidence_thresholds": list(CONFIDENCE_THRESHOLDS),
        "selection_segment": "earliest half of validation_first",
        "training_is_strictly_prior": True,
        "selected_candidate": selected_name,
        "selected_kind": selected_kind,
        "selected_scope": list(selected_scope),
        "selected_confidence_threshold": selected_threshold,
        "capacity_ok": capacity_ok,
        "no_worse_risk": no_worse_risk,
        "strict_risk_improvement": strict_risk,
        "strict_first_accuracy_improvement": strict_first_accuracy,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v234.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m独立因果方向分流探针 V234",
        "",
        "V234冻结V189的首单资产选择、any_after2/margin=0.06资产切换、单槽一单、等待结算和最多5次总尝试。独立低维模型每14天因果重训；只在预先声明的首单或已连续两次结算失败后的重试位置改变执行方向，不改变信号数量和候选资产。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层五次全错是否为零：`{'是' if zero_five_loss else '否'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v234.csv`；外层逐窗口比较见 `nested_outer_comparison_v234.csv`。",
        "该探针若外层保护失败，不把局部验证改善升级为执行规则；有限样本也不构成未来零五错保证。",
    ]
    (RESULTS_DIR / "REPORT_V234.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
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
