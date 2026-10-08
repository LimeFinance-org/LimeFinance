#!/usr/bin/env python3
"""V235: independent causal asset ranking for the V189 initial order.

The V189 direction, eligibility gate, thresholds, retry asset route and
five-total-attempt controller are frozen.  When the frozen initial gate has
more than one eligible BTCUSDT/ETHUSDT row, V235 may choose the row with the
larger confidence from an independent compact causal model.  It never adds a
row that V189 would reject and never changes the executed direction.

The purpose is to test single-signal accuracy with a small, interpretable
asset-ranking overlay.  Selection is nested on the earliest validation half;
later validation, old OOS and recent data are outer holdouts.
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
import probe_v234_independent_retry_direction_v189 as v234  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v235"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
MODEL_KINDS = tuple(v193.MODEL_KINDS)


def _load_frames() -> dict[str, pd.DataFrame]:
    return v234._load_frames()


def _initial_eligible(prepared: dict) -> list[np.ndarray]:
    """Recreate V189's initial eligibility pool, including hour adjustments."""
    context = prepared["context"]
    policy = v173.v166.v162.POLICY
    score = prepared["scores"]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    pools: list[np.ndarray] = []
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        thresholds = np.asarray(
            [float(policy["initial_thresholds"][str(symbol)]) for symbol in context.symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in tuple(policy["adjustments"]):
            if int(adjustment["hour_block_utc"]) == int(hour_blocks[time_index]):
                thresholds[context.symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= thresholds)
        )
        pools.append((lo + eligible).astype(int))
    return pools


def _simulate(frame: pd.DataFrame, rank_kind: str | None) -> tuple[dict, pd.DataFrame]:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    independent = (
        pd.to_numeric(context.frame["p_up__independent"], errors="coerce").to_numpy(float)
        if "p_up__independent" in context.frame
        else np.full(len(context.frame), np.nan, dtype=float)
    )
    pools = _initial_eligible(prepared) if rank_kind is not None else []

    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = ranked_initials = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            pool = pools[time_index] if rank_kind is not None else np.asarray([], dtype=int)
            if rank_kind is not None and len(pool) >= 2:
                confidence = np.maximum(independent, 1.0 - independent)
                valid = pool[np.isfinite(confidence[pool])]
                if len(valid) >= 2:
                    # Independent p_correct ranks only the rows already
                    # admitted by V189.  Current score is the deterministic
                    # tie-break, so no label enters this choice.
                    row_index = int(
                        max(valid, key=lambda index: (float(confidence[index]), float(prepared["scores"][index])))
                    )
                    ranked_initials += 1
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
                "base": executed,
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
        "ranked_initial_signals": int(ranked_initials),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    attached = v234._build_attached(frames)

    candidates = [("control_v189", None)] + [(f"{kind}_initial_asset_rank", kind) for kind in MODEL_KINDS]
    inner_rows: list[dict] = []
    for name, kind in candidates:
        frame = frames["validation_first_early"] if kind is None else attached["validation_first_early"][kind]
        stats, _ = _simulate(frame, kind)
        inner_rows.append({"candidate": name, "kind": kind or "control", **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day", "candidate"],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_kind = None if str(selected["kind"]) == "control" else str(selected["kind"])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        frame = frames[holdout] if selected_kind is None else attached[holdout][selected_kind]
        candidate_stats, audit = _simulate(frame, selected_kind)
        baseline_stats, _ = v189._simulate(frames[holdout], RETRY_CONFIG, RETRY_MARGIN)
        audits[holdout] = audit
        outer_rows.append({"candidate": selected_name, "holdout": holdout, **_prefix("candidate", candidate_stats), **_prefix("baseline_v189", baseline_stats)})
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse_risk = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict_risk = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    strict_first_accuracy = bool((outer["candidate_first_accuracy"] > outer["baseline_v189_first_accuracy"]).any())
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
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v235.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v235.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v235.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "independent_features": list(v193.RAW_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "selection_segment": "earliest half of validation_first",
        "training_is_strictly_prior": True,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v235.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 严格10m独立因果首笔资产排序探针 V235",
        "",
        "V235冻结V189首笔方向、同向门控、阈值、any_after2/margin=0.06补仓资产切换、单槽一单、等待结算和最多5次总尝试。只有当V189原本已准入BTCUSDT与ETHUSDT两个候选时，才用独立低维因果模型的p_correct重新选首笔资产；不新增信号、不改方向。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层五次全错是否为零：`{'是' if zero_five_loss else '否'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v235.csv`；外层逐窗口比较见 `nested_outer_comparison_v235.csv`。",
        "外层保护失败时不采用局部改善；有限样本不能保证未来零五错。",
    ]
    (RESULTS_DIR / "REPORT_V235.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_candidate": selected_name, "outer_guard": guard, "zero_five_loss_on_outer": zero_five_loss, "promoted": metadata["promoted"], "outer": outer.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
