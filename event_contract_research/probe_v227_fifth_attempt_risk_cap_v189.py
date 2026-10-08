#!/usr/bin/env python3
"""V227: quantify a fifth-attempt risk cap on the frozen V189 route.

This is a risk-management audit, not a new signal search.  V189's initial
selector, asset-switch margin, candidate direction, one-order-per-slot rule
and settlement ordering are frozen.  The comparison is deliberately
predeclared:

* keep the current five-total-attempt rule;
* stop after three or four total attempts; or
* before placing attempt five, stop if its causal p_correct is below a fixed
  cap.

Stopping is recorded as a campaign loss, so it cannot falsely improve the
  five-attempt accuracy metric.  The purpose is to quantify the trade-off
  between recovery rate and the maximum cumulative stake (the 80% payout
  schedule makes the unbounded fifth attempt the expensive one).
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
import probe_v201_v189_threshold_frontier as v201  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v227"
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
BASELINE = "max_total_5"
SPECS = (
    {"name": "max_total_3", "max_total_attempts": 3, "fifth_score_cap": None},
    {"name": "max_total_4", "max_total_attempts": 4, "fifth_score_cap": None},
    {"name": "max_total_5", "max_total_attempts": 5, "fifth_score_cap": None},
    {"name": "stop_fifth_below_0.56", "max_total_attempts": 5, "fifth_score_cap": 0.56},
    {"name": "stop_fifth_below_0.58", "max_total_attempts": 5, "fifth_score_cap": 0.58},
    {"name": "stop_fifth_below_0.60", "max_total_attempts": 5, "fifth_score_cap": 0.60},
)


def _simulate(prepared: dict, spec: dict) -> dict:
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    max_total = int(spec["max_total_attempts"])
    fifth_cap = spec["fifth_score_cap"]
    retry_actions = tuple(
        "alternate_margin"
        if index in set(RETRY_CONFIG["positions"])
        else "current"
        for index in range(4)
    )
    active: dict | None = None
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = risk_stops = 0
    max_campaign_loss = 0.0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            position = len(attempts) - 1
            previous = attempts[-1]
            row_index = chooser(
                prepared,
                time_index,
                retry_actions[position],
                int(previous["executed"]),
                str(previous["symbol"]),
            )
            if row_index < 0:
                continue
            if (
                fifth_cap is not None
                and len(attempts) == 4
                and float(prepared["scores"][row_index]) < float(fifth_cap)
            ):
                loss = float(sum(item["stake"] for item in attempts))
                complete += 1
                failures += 1
                first_correct += int(attempts[0]["correct"])
                attempts_total += len(attempts)
                pnl -= loss
                max_attempts = max(max_attempts, len(attempts))
                max_topups = max(max_topups, len(attempts) - 1)
                max_campaign_loss = max(max_campaign_loss, loss)
                risk_stops += 1
                active = None
                continue
            executed = int(prepared["base_preds"][row_index])

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": int(prepared["base_preds"][row_index]),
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
                "executed": executed,
                "label": label,
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1

        if correct or len(attempts) >= max_total:
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            loss = float(sum(item["stake"] for item in attempts))
            pnl += 1.0 if correct else -loss
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            max_campaign_loss = max(max_campaign_loss, loss)
            active = None

    if active is not None and active["attempts"]:
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)
        max_campaign_loss = max(
            max_campaign_loss,
            float(sum(item["stake"] for item in active["attempts"])),
        )

    days = max(int(prepared["days"]), 1)
    return {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / days),
        "successes_within_limit": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
        "risk_stopped_campaigns": int(risk_stops),
        "max_campaign_loss": float(max_campaign_loss),
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    prepared = {
        name: v173.v166._prepare_with_fallback(frame)
        for name, frame in frames.items()
    }
    rows: list[dict] = []
    for spec in SPECS:
        for segment, current in prepared.items():
            stats = _simulate(current, spec)
            rows.append(
                {
                    "configuration": spec["name"],
                    "segment": segment,
                    "max_total_attempts": spec["max_total_attempts"],
                    "fifth_score_cap": spec["fifth_score_cap"],
                    **stats,
                }
            )
    table = pd.DataFrame(rows)
    table.to_csv(RESULTS_DIR / "risk_cap_comparison_v227.csv", index=False, encoding="utf-8-sig")

    selected = table[table["configuration"].eq(BASELINE)].copy()
    baseline_by_segment = selected.set_index("segment")
    table["baseline_failed_campaigns"] = table["segment"].map(baseline_by_segment["failed_campaigns"])
    table["baseline_recovery_accuracy"] = table["segment"].map(baseline_by_segment["recovery_accuracy"])
    table["baseline_max_campaign_loss"] = table["segment"].map(baseline_by_segment["max_campaign_loss"])
    table["failed_campaign_delta"] = table["failed_campaigns"] - table["baseline_failed_campaigns"]
    table["max_loss_reduction"] = table["baseline_max_campaign_loss"] - table["max_campaign_loss"]
    table.to_csv(RESULTS_DIR / "risk_cap_comparison_v227.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "specs": list(SPECS),
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "baseline": BASELINE,
        "payout_rate": 0.80,
        "five_total_stake_schedule": [1.0, 2.5, 5.625, 12.65625, 28.4765625],
        "five_total_max_cumulative_loss": 50.2578125,
        "four_total_max_cumulative_loss": 21.78125,
    }
    (RESULTS_DIR / "run_metadata_v227.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    report = [
        "# 严格10m第五笔风险开关审计 V227",
        "",
        "V227不改变V189信号和补仓方向，只量化提前停止的代价；提前停止统一计作亏损，不能把准确率人为做高。",
        "80%赔率下，1/2.5/5.625/12.65625/28.4765625 的五笔累计最大暴露为50.2578125单位；只做到四笔时为21.78125单位。",
        "",
        table.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整表格见 `risk_cap_comparison_v227.csv`。该实验用于风险预算，不自动替换V189。",
    ]
    (RESULTS_DIR / "REPORT_V227.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "results_dir": str(RESULTS_DIR),
                "baseline": BASELINE,
                "five_total_max_cumulative_loss": 50.2578125,
                "four_total_max_cumulative_loss": 21.78125,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
