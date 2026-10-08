#!/usr/bin/env python3
"""V140: use a frozen component direction only on retry disagreements.

V93's 75/25 HistGB/LGBM blend, candidate eligibility, same-direction gate,
UTC schedule, retry candidate asset, and five-attempt controller are frozen.
When a retry candidate's two already-causal component directions disagree, a
small predeclared route can execute either the HistGB or LGBM direction.  The
route is evaluated only after a settled loss and does not change initial signal
count or candidate asset selection.

This isolates a retry-only component-diversity question; V77's static blend
frontier does not answer whether a component is useful after the blend has just
lost.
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

import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_online_blend_v116 as v116  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v140"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

VARIANTS = (
    {"name": "baseline_current", "component": None, "min_attempt_index": None},
    {"name": "hist_on_disagree_all_retry", "component": "hist", "min_attempt_index": 1},
    {"name": "lgbm_on_disagree_all_retry", "component": "lgbm", "min_attempt_index": 1},
    {"name": "hist_on_disagree_late_retry", "component": "hist", "min_attempt_index": 2},
    {"name": "lgbm_on_disagree_late_retry", "component": "lgbm", "min_attempt_index": 2},
)


def _base_with_components(
    components: dict[str, pd.DataFrame],
    left: str = "dyn_hist_exp14",
    right: str = "dyn_lgbm_exp14",
) -> pd.DataFrame:
    base = v77._blend(components, left, right, 0.75)
    keys = ["event_time", "symbol"]
    component = components[left][keys + [f"p_up__{left}"]].rename(
        columns={f"p_up__{left}": "p_up__hist_component"}
    ).merge(
        components[right][keys + [f"p_up__{right}"]].rename(
            columns={f"p_up__{right}": "p_up__lgbm_component"}
        ),
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    return base.merge(component, on=keys, how="inner", validate="one_to_one").sort_values(keys).reset_index(drop=True)


def _recent_with_components() -> pd.DataFrame:
    raw = v116._load_recent_components()
    output = raw.copy()
    p_hist = output.pop("p_hist").astype(float)
    p_lgbm = output.pop("p_lgbm").astype(float)
    p_blend = 0.75 * p_hist + 0.25 * p_lgbm
    output["p_up__blend_candidate"] = p_blend
    output["p_correct__blend_candidate"] = np.maximum(p_blend, 1.0 - p_blend)
    output["predicted_label__blend_candidate"] = (p_blend >= 0.5).astype(int)
    output["p_up__hist_component"] = p_hist
    output["p_up__lgbm_component"] = p_lgbm
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation_components, old_components = v77._load()
    validation = _base_with_components(validation_components)
    old_oos = _base_with_components(old_components)
    recent = _recent_with_components()
    return validation, old_oos, recent


def _simulate(prepared: dict, variant: dict, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    labels = prepared["labels"]
    p_up = prepared["p_up"]
    hist = context.frame["p_up__hist_component"].astype(float).to_numpy()
    lgbm = context.frame["p_up__lgbm_component"].astype(float).to_numpy()
    initial_candidates = prepared["initial_candidates"]
    retry_candidates = prepared["retry_candidates"]

    active: dict | None = None
    routes: list[dict] = []
    orders = complete_count = successes = failures = 0
    first_correct_total = attempts_total = 0
    recovery_stake_pnl = 0.0
    max_attempts = max_topups = incomplete_count = 0

    for time_index in range(context.n_times):
        row_index = retry_candidates[time_index] if active is not None else initial_candidates[time_index]
        if row_index < 0:
            continue
        row_index = int(row_index)
        current_base = int(base_preds[row_index])
        attempt_index = len(active["attempts"]) if active is not None else 0
        hist_direction = int(hist[row_index] >= 0.5)
        lgbm_direction = int(lgbm[row_index] >= 0.5)
        component_disagree = hist_direction != lgbm_direction
        execute_component = variant["component"]
        use_component = (
            active is not None
            and execute_component is not None
            and attempt_index >= int(variant["min_attempt_index"])
            and component_disagree
        )
        if use_component:
            executed = hist_direction if execute_component == "hist" else lgbm_direction
        else:
            executed = current_base

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(scores[row_index]),
                "initial_base": current_base,
                "initial_direction": executed,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        label = int(labels[row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(v70.base.ODDS[10])
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": current_base,
                "executed": executed,
                "label": label,
                "score": float(scores[row_index]),
                "p_up": float(p_up[row_index]),
                "stake": float(stake),
                "correct": correct,
                "component_disagree": int(component_disagree),
                "component_route": execute_component if use_component else "blend",
                "p_hist_component": float(hist[row_index]),
                "p_lgbm_component": float(lgbm[row_index]),
            }
        )
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
                routes.append(v70._route_record(active, bool(correct), True))
            complete_count += 1
            successes += int(bool(correct))
            failures += int(not bool(correct))
            first_correct_total += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            recovery_stake_pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete_count += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    stats = {
        "initial_signals": int(complete_count + incomplete_count),
        "initial_signals_per_day": float((complete_count + incomplete_count) / prepared["days"]),
        "orders": int(orders),
        "orders_per_day": float(orders / prepared["days"]),
        "complete_campaigns": int(complete_count),
        "complete_campaigns_per_day": float(complete_count / prepared["days"]),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete_count, 1)),
        "first_accuracy": float(first_correct_total / complete_count) if complete_count else np.nan,
        "average_attempts": float(attempts_total / complete_count) if complete_count else np.nan,
        "recovery_stake_pnl": float(recovery_stake_pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete_count),
        "cooldown_skipped_slots": 0,
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prepare(frame: pd.DataFrame) -> dict:
    prepared = v92._prepare(frame, POLICY)
    # v92's candidate arrays are precisely the frozen V93 initial/retry
    # candidates; only executed retry direction is replaced below.
    return prepared


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_recovery_stake_pnl",
            "variant_order",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent = _load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    frames = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_full": validation,
        "old_oos": old_oos,
        "recent": recent,
    }
    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}
    for order, variant in enumerate(VARIANTS):
        row = {
            "variant": variant["name"],
            "component": variant["component"],
            "min_attempt_index": variant["min_attempt_index"],
            "variant_order": order,
        }
        variant_audits: dict[str, pd.DataFrame] = {}
        for set_name, frame in frames.items():
            stats, audit = _simulate(_prepare(frame), variant, with_routes=True)
            row.update(_prefix(set_name, stats))
            if set_name != "validation_full":
                variant_audits[set_name] = audit
        rows.append(row)
        audits[variant["name"]] = variant_audits
        print(json.dumps({"variant": variant["name"], "old_per_day": row["old_oos_initial_signals_per_day"], "old_failures": row["old_oos_failed_campaigns"], "recent_per_day": row["recent_initial_signals_per_day"], "recent_failures": row["recent_failed_campaigns"]}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("baseline_current")].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
        and (
            int(chosen["old_oos_failed_campaigns"]) < int(baseline["old_oos_failed_campaigns"])
            or int(chosen["recent_failed_campaigns"]) < int(baseline["recent_failed_campaigns"])
        )
    )
    promoted = str(chosen["variant"]) if guard else "baseline_current"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].eq(promoted).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "component_retry_frontier_v140.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v140.csv", index=False, encoding="utf-8-sig")

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m补仓组件方向分歧路由 V140",
        "",
        "V140冻结V93融合候选、初始门槛、同向门控、UTC门槛和补仓资产；仅在补仓时HistGB与LGBM基础方向分歧的情况下，测试使用单一组件方向。",
        "",
        f"验证选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "所有路径保持一槽一单、等待结算、最多5笔总尝试；只有候选方向执行规则变化，信号数量不由组件路由制造。",
        "",
        "完整前沿：`component_retry_frontier_v140.csv`；逐战役审计：`signal_audit_old_oos_v140.csv`、`signal_audit_recent_v140.csv`。",
        "",
        "只有两段容量均不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。",
    ]
    (RESULTS_DIR / "REPORT_V140.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v140.json").write_text(json.dumps({"policy": POLICY, "variants": list(VARIANTS), "selected_on_validation": str(chosen["variant"]), "passed_holdout_guard": guard, "promoted": promoted}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "guard_pass": guard, "promoted": promoted, "old_failures": int(promoted_row["old_oos_failed_campaigns"]), "recent_failures": int(promoted_row["recent_failed_campaigns"])}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
