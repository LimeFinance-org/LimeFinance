#!/usr/bin/env python3
"""V206: re-audit the frozen V92 threshold schedules under V189.

V189 changed only the retry route, so this probe checks whether the small
predeclared V92 initial-policy set should be reselected for that route.  No
new feature, hour block, threshold value or failure timestamp is introduced;
the earliest validation sub-segment selects one policy and all four later
windows are holdouts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v206"
TARGET_INITIAL_PER_DAY = 40.0
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = v201.HOLDOUTS
POLICIES = tuple(v92.POLICIES)


def _prepare(frame: pd.DataFrame, policy: dict) -> dict:
    prepared = v92._prepare(frame, policy)
    initial, fallback_times = v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, policy: dict) -> dict:
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _prepare(current, policy)
    try:
        stats, _ = v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()

    inner_rows: list[dict] = []
    for policy in POLICIES:
        stats = _simulate(frames["validation_first_early"], policy)
        inner_rows.append({"candidate": policy["name"], **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    policy_by_name = {str(policy["name"]): policy for policy in POLICIES}

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(frames[holdout], policy_by_name[selected_name])
        baseline = _simulate(
            frames[holdout],
            policy_by_name["v92_eth_04_08_raise_btc_12_16_comp"],
        )
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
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
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_policy_frontier_v206.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v206.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "policy_set": "frozen V92 POLICIES",
        "policy_count": len(POLICIES),
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v206.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m V92初始门槛策略在V189下复核 V206",
        "",
        "V206只在V92原有6个初始门槛/4小时调整策略中选择；V189补仓、单槽一单、等待结算和最多5次总尝试冻结，选择只用validation_first_early。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"外层四段容量≥40/天：`{'PASS' if capacity_ok else 'FAIL'}`；外层五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        inner.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整选择与外层结果见 `nested_policy_frontier_v206.csv` 和 `nested_outer_comparison_v206.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V206.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
