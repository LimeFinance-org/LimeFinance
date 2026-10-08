#!/usr/bin/env python3
"""V102: jointly scan initial confidence level and causal retry actions.

This is a finite extension of V97.  The retry action class is fixed before
the audit; only the initial threshold level is added as a low-dimensional
capacity/quality control.  V93's four-hour adjustments and the strict one
10m-order state machine remain unchanged.
"""

from __future__ import annotations

import json
import itertools
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_score_conditioned_retry_v97 as v97  # noqa: E402
import sequential_10m_campaign_risk_v101 as v101  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v102"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
INITIAL_LEVELS = (0.50, 0.52, 0.54, 0.56, 0.58)
SCORE_CUTOFFS = (0.58, 0.60, 0.62, 0.64, 0.66)
ACTION_KINDS = ("current", "same_initial", "same_previous")


def _prepare(frame: pd.DataFrame, level: float) -> dict:
    prepared = v101._prepare(frame, level)
    prepared["days"] = v97._prepare(frame)["days"]
    return prepared


def _policy_name(level: float, cutoff: float, kinds: tuple[str, str, str, str]) -> str:
    suffix = "_".join(f"{kind}_ge_{cutoff:.2f}" for kind in kinds)
    return f"level{level:.2f}_a2_{suffix}"


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _selection_key(row: dict) -> tuple:
    return (
        int(max(row["validation_first_failed_campaigns"], row["validation_second_failed_campaigns"])),
        int(row["validation_first_failed_campaigns"] + row["validation_second_failed_campaigns"]),
        -float(row["validation_full_first_accuracy"]),
        -float(row["validation_full_initial_signals_per_day"]),
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v97.v92._load_frames()
    validation_first, validation_second = v97._split(validation)
    recent = v97._load_recent()
    rows: list[dict] = []
    prepared_cache: dict[tuple[str, float], dict] = {}
    for name, frame in (
        ("validation_first", validation_first),
        ("validation_second", validation_second),
        ("validation_full", validation),
        ("old_oos", old_oos),
        ("recent_full", recent),
    ):
        for level in INITIAL_LEVELS:
            prepared_cache[(name, level)] = _prepare(frame, level)

    for level in INITIAL_LEVELS:
        for cutoff in SCORE_CUTOFFS:
            for kinds in itertools.product(ACTION_KINDS, repeat=4):
                action_policy = tuple(f"{kind}_ge_{cutoff:.2f}" for kind in kinds)
                row = {
                    "initial_level": level,
                    "cutoff": cutoff,
                    "policy": _policy_name(level, cutoff, kinds),
                    "action_attempt_2": action_policy[0],
                    "action_attempt_3": action_policy[1],
                    "action_attempt_4": action_policy[2],
                    "action_attempt_5": action_policy[3],
                }
                for name in ("validation_first", "validation_second", "validation_full", "old_oos", "recent_full"):
                    stats, _ = v97._simulate(
                        prepared_cache[(name, level)], kinds, cutoff
                    )
                    row.update(_prefix(name, stats))
                rows.append(row)

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = min(pool.to_dict(orient="records"), key=_selection_key)
    chosen_level = float(chosen["initial_level"])
    chosen_cutoff = float(chosen["cutoff"])
    chosen_kinds = tuple(
        str(chosen[f"action_attempt_{index}"]).rsplit("_ge_", 1)[0]
        for index in range(2, 6)
    )
    _, recent_audit = v97._simulate(
        prepared_cache[("recent_full", chosen_level)],
        chosen_kinds,
        chosen_cutoff,
        with_routes=True,
    )
    recent_audit.insert(0, "policy", str(chosen["policy"]))
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v102_recent.csv", index=False, encoding="utf-8-sig")
    _, old_audit = v97._simulate(
        prepared_cache[("old_oos", chosen_level)],
        chosen_kinds,
        chosen_cutoff,
        with_routes=True,
    )
    old_audit.insert(0, "policy", str(chosen["policy"]))
    old_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v102_old_oos.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["policy"].eq(str(chosen["policy"])).astype(int)
    frontier.to_csv(RESULTS_DIR / "initial_level_retry_frontier_v102.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V102.md").write_text(
        "\n".join(
            [
                "# 初始门槛与条件补仓联合前沿 V102",
                "",
                "只允许BTCUSDT/ETHUSDT的10m合约；初始门槛按V93的四小时调整规则整体扫描，补仓只在上一笔错误结算后按预先限定的条件反转动作执行。每个10m槽最多一单，最多5笔总尝试。",
                "",
                f"按验证前后两段共同选择：`{chosen['policy']}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `initial_level_retry_frontier_v102.csv`；旧OOS和近期逐战役见对应audit文件。",
                "",
                "结果仍是历史/近期样本审计，不能承诺未来每场五笔内100%命中。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v102.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_levels": list(INITIAL_LEVELS),
                "score_cutoffs": list(SCORE_CUTOFFS),
                "action_kinds": list(ACTION_KINDS),
                "selection_set": "validation first and second halves",
                "selected_policy": str(chosen["policy"]),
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
                "selected_policy": str(chosen["policy"]),
                "validation_first_failures": int(chosen["validation_first_failed_campaigns"]),
                "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "recent_failures": int(chosen["recent_full_failed_campaigns"]),
                "recent_initial_per_day": float(chosen["recent_full_initial_signals_per_day"]),
                "recent_recovery_accuracy": float(chosen["recent_full_recovery_accuracy"]),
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
