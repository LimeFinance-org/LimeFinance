#!/usr/bin/env python3
"""V75: targeted high-capacity continuation of V74 state-risk ranking."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_empirical_risk_v74 as v74  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v75"
GATE = "symbol_same_direction"
RETRY = 0.52
INITIALS = (0.50, 0.52, 0.54, 0.56)
LENGTHS = (2, 3, 4, 5, 6)
MIN_COUNTS = (20, 50)
BETAS = (0.0, 0.25, 0.50, 1.0, 2.0, 5.0)


def _small(frame: pd.DataFrame, target: bool = False) -> pd.DataFrame:
    columns = ["event_time", "symbol", "label", "cross_return_diff_48", "p_up", "p_correct", "predicted_label"]
    if target:
        columns += ["campaign_target_complete", "campaign_failure_5"]
    return frame[columns].copy().sort_values(["event_time", "symbol"]).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    historical, validation, oos = v74._load()
    historical = _small(historical, True)
    validation = _small(validation)
    oos = _small(oos)
    rows: list[dict] = []
    for length in LENGTHS:
        # Exact route target is trained once for this gate/retry route.
        target = v69._route_failure_targets(historical, gate=GATE, retry_threshold=RETRY)
        target = v74._with_pattern(target, historical, length)
        for min_count in MIN_COUNTS:
            maps, global_rate = v74._fit_state_risk(target, length, min_count)
            val_state = v74._score_state_risk(
                v74._with_pattern(validation, pd.concat([historical, validation], ignore_index=True), length), maps
            )
            oos_state = v74._score_state_risk(
                v74._with_pattern(oos, pd.concat([historical, validation, oos], ignore_index=True), length), maps
            )
            contexts: dict[int, tuple[pd.DataFrame, object]] = {}
            for initial in INITIALS:
                for beta in BETAS:
                    val_prepared = v74._prepared(val_state, GATE, initial, RETRY, "rank", beta, contexts)
                    oos_prepared = v74._prepared(oos_state, GATE, initial, RETRY, "rank", beta, contexts)
                    val_stats, _ = v70._simulate(val_prepared, ("current",) * 4)
                    oos_stats, _ = v70._simulate(oos_prepared, ("current",) * 4)
                    rows.append({
                        "gate": GATE,
                        "initial_threshold": initial,
                        "retry_threshold": RETRY,
                        "state_length": length,
                        "min_count": min_count,
                        "risk_mode": "rank",
                        "beta": beta,
                        "historical_global_risk": global_rate,
                        **{f"validation_{key}": value for key, value in val_stats.items()},
                        **{f"oos_{key}": value for key, value in oos_stats.items()},
                    })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(40.0)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = f"v75_L{int(chosen['state_length'])}_n{int(chosen['min_count'])}_i{float(chosen['initial_threshold']):.2f}_r{RETRY:.2f}_b{float(chosen['beta']):.3g}"

    target = v69._route_failure_targets(historical, gate=GATE, retry_threshold=RETRY)
    target = v74._with_pattern(target, historical, int(chosen["state_length"]))
    maps, _ = v74._fit_state_risk(target, int(chosen["state_length"]), int(chosen["min_count"]))
    oos_state = v74._score_state_risk(
        v74._with_pattern(oos, pd.concat([historical, validation, oos], ignore_index=True), int(chosen["state_length"])), maps
    )
    contexts: dict[int, tuple[pd.DataFrame, object]] = {}
    prepared = v74._prepared(oos_state, GATE, float(chosen["initial_threshold"]), RETRY, "rank", float(chosen["beta"]), contexts)
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v75.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["state_length"].eq(chosen["state_length"])
        & frontier["min_count"].eq(chosen["min_count"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["beta"].eq(chosen["beta"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_empirical_rank_feasibility_v75.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V75.md").write_text("\n".join([
        "# 严格10m高容量序列状态风险排序 V75",
        "",
        "固定同向门控和补仓门槛，扩展初始信号门槛；用历史精确五笔全错目标训练最近标签状态风险，并以 `p_correct - beta*risk` 排序BTC/ETH候选。",
        "",
        f"validation 选择策略：`{chosen_name}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_empirical_rank_feasibility_v75.csv；逐战役OOS审计在 signal_audit_selected_v75.csv。",
    ]) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v75.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation only",
        "selected_policy": chosen_name,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failed_campaigns"]),
        "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
