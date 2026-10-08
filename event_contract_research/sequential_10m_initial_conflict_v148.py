"""V148: nested initial-direction conflict flip probe.

This is a deliberately small, causal probe.  It keeps the V93 candidate,
retry candidate and five-attempt state machine fixed, and only tests a
predeclared initial-direction flip based on the already-visible
cross_return_diff_48 feature.  The cutoff is selected from quantiles of the
inner validation history; the outer validation, old OOS and recent windows
are not used for selection.

The probe is expected to be rejected unless every outer segment keeps the
40/day capacity floor and does not worsen five-wrong or incomplete campaigns.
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

import sequential_10m_route_selective_v144 as v144  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v148"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
CONFLICT_QUANTILES = (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50)
P_CAPS = (0.58, 0.60, 0.62, 0.64, 0.66, 0.68)
SCOPES = ("up", "all")
POLICY = v144.POLICY


def _simulate(frame: pd.DataFrame, cutoff: float, p_cap: float, scope: str) -> dict:
    prepared = v92._prepare(frame, POLICY)
    context = prepared["context"]
    cross = pd.to_numeric(context.frame["cross_return_diff_48"], errors="coerce").to_numpy(float)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0

    for time_index in range(context.n_times):
        source = prepared["retry_candidates"] if active is not None else prepared["initial_candidates"]
        row_index = int(source[time_index])
        if row_index < 0:
            continue
        current = int(prepared["base_preds"][row_index])
        attempt_index = 0 if active is None else len(active["attempts"])
        executed = current
        if active is None:
            conflict = (2.0 * current - 1.0) * cross[row_index]
            allowed = current == 1 if scope == "up" else True
            if (
                allowed
                and np.isfinite(conflict)
                and conflict <= float(cutoff)
                and float(prepared["scores"][row_index]) <= float(p_cap)
            ):
                executed = 1 - current
            active = {"initial_time": context.times[time_index], "initial_symbol": str(context.symbols[row_index]), "attempts": []}

        cumulative_loss = sum(float(item["stake"]) for item in active["attempts"])
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        label = int(prepared["labels"][row_index])
        correct = int(executed == label)
        active["attempts"].append({"correct": correct, "stake": stake})
        orders += 1
        if correct or len(active["attempts"]) >= MAX_ATTEMPTS:
            complete += 1
            successes += correct
            failures += int(not correct)
            first_correct += int(active["attempts"][0]["correct"])
            attempts_total += len(active["attempts"])
            routes.append({
                "initial_time": active["initial_time"],
                "initial_symbol": active["initial_symbol"],
                "success": bool(correct),
                "failure_after_5": int(not correct),
                "attempts_used": len(active["attempts"]),
            })
            active = None

    if active is not None:
        routes.append({
            "initial_time": active["initial_time"],
            "initial_symbol": active["initial_symbol"],
            "success": None,
            "failure_after_5": np.nan,
            "attempts_used": len(active["attempts"]),
        })

    days = v70._days(frame)
    return {
        "initial_signals": int(len(routes)),
        "initial_signals_per_day": float(len(routes) / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "incomplete_campaigns": int(sum(pd.isna(item["success"]) for item in routes)),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / max(complete, 1)),
        "average_attempts": float(attempts_total / max(complete, 1)),
        "max_attempts": int(max((item["attempts_used"] for item in routes), default=0)),
        "max_topups": int(max((item["attempts_used"] - 1 for item in routes), default=0)),
        "audit": routes,
    }


def _public_stats(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v144._load_segments()
    states = v144._state_segments(segments)
    inner_frame = states["inner_first"]
    inner_prepared = v92._prepare(inner_frame, POLICY)
    conflict = pd.to_numeric(inner_prepared["context"].frame["cross_return_diff_48"], errors="coerce").dropna()
    cutoffs = tuple(float(conflict.quantile(q)) for q in CONFLICT_QUANTILES)

    inner_rows: list[dict] = []
    for scope in SCOPES:
        for cutoff in cutoffs:
            for p_cap in P_CAPS:
                first = _simulate(states["inner_first"], cutoff, p_cap, scope)
                second = _simulate(states["inner_second"], cutoff, p_cap, scope)
                inner_rows.append({
                    "scope": scope,
                    "cutoff": cutoff,
                    "p_cap": p_cap,
                    "inner_first_initial_signals_per_day": first["initial_signals_per_day"],
                    "inner_second_initial_signals_per_day": second["initial_signals_per_day"],
                    "inner_first_failed_campaigns": first["failed_campaigns"],
                    "inner_second_failed_campaigns": second["failed_campaigns"],
                    "inner_first_incomplete_campaigns": first["incomplete_campaigns"],
                    "inner_second_incomplete_campaigns": second["incomplete_campaigns"],
                    "inner_first_accuracy": first["first_accuracy"],
                    "inner_second_accuracy": second["first_accuracy"],
                })
    inner = pd.DataFrame(inner_rows)
    inner["inner_worst_failures"] = inner[["inner_first_failed_campaigns", "inner_second_failed_campaigns"]].max(axis=1)
    inner["inner_sum_failures"] = inner[["inner_first_failed_campaigns", "inner_second_failed_campaigns"]].sum(axis=1)
    inner["inner_min_capacity"] = inner[["inner_first_initial_signals_per_day", "inner_second_initial_signals_per_day"]].min(axis=1)
    inner["inner_mean_first_accuracy"] = inner[["inner_first_accuracy", "inner_second_accuracy"]].mean(axis=1)
    eligible = inner[inner["inner_min_capacity"] >= TARGET_INITIAL_PER_DAY].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["inner_worst_failures", "inner_sum_failures", "inner_mean_first_accuracy", "inner_min_capacity"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_scope = str(selected["scope"])
    selected_cutoff = float(selected["cutoff"])
    selected_p_cap = float(selected["p_cap"])

    outer: dict[str, dict] = {}
    for name in ("validation_second", "old", "recent"):
        outer[name] = _simulate(states[name], selected_cutoff, selected_p_cap, selected_scope)
    baseline: dict[str, dict] = {}
    for name in ("validation_second", "old", "recent"):
        baseline[name] = v92._simulate(states[name], POLICY)[0]

    capacity_ok = all(outer[name]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY for name in outer)
    no_worse = all(
        outer[name][key] <= baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        outer[name][key] < baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "initial_conflict_v148" if guard else "baseline_v93"

    for name in outer:
        pd.DataFrame(outer[name]["audit"]).to_csv(RESULTS_DIR / f"signal_audit_{name}_v148.csv", index=False, encoding="utf-8-sig")
    inner["selected_on_inner"] = (
        inner["scope"].eq(selected_scope)
        & inner["cutoff"].eq(selected_cutoff)
        & inner["p_cap"].eq(selected_p_cap)
    ).astype(int)
    inner.to_csv(RESULTS_DIR / "initial_conflict_inner_frontier_v148.csv", index=False, encoding="utf-8-sig")

    rows = []
    for configuration, values in (("initial_conflict_v148", outer), ("baseline_v93", baseline)):
        row = {"configuration": configuration, "selected_on_inner": int(configuration == "initial_conflict_v148")}
        for name, stats in values.items():
            row.update({f"{name}_{key}": value for key, value in _public_stats(stats).items()})
        rows.append(row)
    frontier = pd.DataFrame(rows)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "initial_conflict_frontier_v148.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 初始方向冲突保护 V148",
        "",
        "只测试 V93 首单候选的初始方向翻转；补仓候选、当前方向路由和最多5笔总尝试均冻结。冲突阈值从 inner validation 的预先声明分位数产生，外层窗口只审计。",
        "",
        f"内层选择：`{selected_scope} / cutoff={selected_cutoff:.8f} / p_cap={selected_p_cap:.2f}`；内层可行组合数：`{len(eligible)}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿：`initial_conflict_inner_frontier_v148.csv`；外层逐战役审计保存在 `signal_audit_validation_second_v148.csv`、`signal_audit_old_v148.csv`、`signal_audit_recent_v148.csv`。",
        "",
        "本探针即使在内层出现较低失败数，也不能把样本外五笔内成功解释为未来100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V148.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v148.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "conflict_quantiles": CONFLICT_QUANTILES,
                "derived_cutoffs": cutoffs,
                "p_caps": P_CAPS,
                "scopes": SCOPES,
                "nested_selection": "inner validation first/second halves",
                "selected_scope": selected_scope,
                "selected_cutoff": selected_cutoff,
                "selected_p_cap": selected_p_cap,
                "promoted": promoted,
                "inner_eligible_count": int(len(eligible)),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "status": "PASS",
        "selected_scope": selected_scope,
        "selected_cutoff": selected_cutoff,
        "selected_p_cap": selected_p_cap,
        "inner_eligible_count": int(len(eligible)),
        "validation_second_failures": int(outer["validation_second"]["failed_campaigns"]),
        "old_oos_failures": int(outer["old"]["failed_campaigns"]),
        "recent_failures": int(outer["recent"]["failed_campaigns"]),
        "promoted": promoted,
        "results_dir": str(RESULTS_DIR),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
