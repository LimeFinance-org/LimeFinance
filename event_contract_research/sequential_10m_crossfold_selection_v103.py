#!/usr/bin/env python3
"""V103: cross-fold selection of the finite V102 retry frontier.

V102 already evaluates a predeclared initial-level/conditional-retry class.
V103 uses two halves of the older OOS period as additional development folds,
selects only on four historical folds, and keeps the newest independent
window for final audit.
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

import sequential_10m_initial_level_retry_frontier_v102 as v102  # noqa: E402
import sequential_10m_score_conditioned_retry_v97 as v97  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v103"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    return v97._split(frame)


def _decode(row: pd.Series) -> tuple[str, float, tuple[str, str, str, str]]:
    level = float(row["initial_level"])
    cutoff = float(row["cutoff"])
    kinds = tuple(
        str(row[f"action_attempt_{index}"]).rsplit("_ge_", 1)[0]
        for index in range(2, 6)
    )
    return str(row["policy"]), cutoff, kinds


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frontier = pd.read_csv(MODULE_DIR / "results_v102" / "initial_level_retry_frontier_v102.csv")
    validation, old_oos = v97.v92._load_frames()
    old_first, old_second = _split(old_oos)
    recent = v97._load_recent()

    candidates = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    # A bounded shortlist keeps the cross-fold replay auditable while retaining
    # every policy near the best historical validation frontier.
    candidates["_hist_max_pre"] = candidates[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns", "old_oos_failed_campaigns"]
    ].max(axis=1)
    candidates["_hist_sum_pre"] = candidates[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns", "old_oos_failed_campaigns"]
    ].sum(axis=1)
    candidates = candidates.sort_values(
        ["_hist_max_pre", "_hist_sum_pre", "validation_full_first_accuracy"],
        ascending=[True, True, False],
    ).head(300).copy()

    prepared_cache: dict[tuple[str, float], dict] = {}
    for name, frame in (
        ("old_first", old_first),
        ("old_second", old_second),
        ("recent", recent),
    ):
        for level in sorted(candidates["initial_level"].unique()):
            prepared_cache[(name, float(level))] = v102._prepare(frame, float(level))

    rows: list[dict] = []
    for _, candidate in candidates.iterrows():
        policy, cutoff, kinds = _decode(candidate)
        level = float(candidate["initial_level"])
        row = candidate.to_dict()
        for name in ("old_first", "old_second"):
            stats, _ = v97._simulate(prepared_cache[(name, level)], kinds, cutoff)
            row.update(_prefix(name, stats))
        historical_failure_columns = [
            "validation_first_failed_campaigns",
            "validation_second_failed_campaigns",
            "old_first_failed_campaigns",
            "old_second_failed_campaigns",
        ]
        historical_capacity_columns = [
            "validation_first_initial_signals_per_day",
            "validation_second_initial_signals_per_day",
            "old_first_initial_signals_per_day",
            "old_second_initial_signals_per_day",
        ]
        row["historical_max_failures"] = max(int(row[column]) for column in historical_failure_columns)
        row["historical_sum_failures"] = sum(int(row[column]) for column in historical_failure_columns)
        row["historical_min_initial_signals_per_day"] = min(float(row[column]) for column in historical_capacity_columns)
        row["historical_min_first_accuracy"] = min(
            float(row[column])
            for column in [
                "validation_first_first_accuracy",
                "validation_second_first_accuracy",
                "old_first_first_accuracy",
                "old_second_first_accuracy",
            ]
        )
        rows.append(row)

    crossfrontier = pd.DataFrame(rows)
    eligible = crossfrontier[crossfrontier["historical_min_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else crossfrontier
    chosen = pool.sort_values(
        ["historical_max_failures", "historical_sum_failures", "historical_min_first_accuracy", "historical_min_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    policy, cutoff, kinds = _decode(chosen)
    level = float(chosen["initial_level"])
    recent_prepared = prepared_cache[("recent", level)]
    _, recent_audit = v97._simulate(recent_prepared, kinds, cutoff, with_routes=True)
    recent_audit.insert(0, "policy", policy)
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v103_recent.csv", index=False, encoding="utf-8-sig")
    old_audits = []
    for name in ("old_first", "old_second"):
        _, audit = v97._simulate(prepared_cache[(name, level)], kinds, cutoff, with_routes=True)
        audit.insert(0, "fold", name)
        old_audits.append(audit)
    pd.concat(old_audits, ignore_index=True).to_csv(RESULTS_DIR / "signal_audit_selected_v103_old_oos_folds.csv", index=False, encoding="utf-8-sig")
    crossfrontier["selected_on_four_historical_folds"] = crossfrontier["policy"].eq(policy).astype(int)
    crossfrontier.to_csv(RESULTS_DIR / "crossfold_frontier_v103.csv", index=False, encoding="utf-8-sig")

    (RESULTS_DIR / "REPORT_V103.md").write_text(
        "\n".join(
            [
                "# 四折历史选择的严格10m规则 V103",
                "",
                "V103从V102预先限定的初始门槛/条件补仓前沿中选择；选择只看验证前半、验证后半、旧OOS前半、旧OOS后半四个历史折，近期新增窗口只做最终审计。执行为BTCUSDT/ETHUSDT、10m、单线程、最多5笔总尝试。",
                "",
                f"四折历史选择：`{policy}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `crossfold_frontier_v103.csv`；近期逐战役见 `signal_audit_selected_v103_recent.csv`。",
                "",
                "四折选择仍不能证明未来五笔内100%命中；近期结果是独立审计而不是训练标签。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v103.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_folds": ["validation_first", "validation_second", "old_oos_first", "old_oos_second"],
                "shortlist_size": len(candidates),
                "selected_policy": policy,
                "selected_initial_level": level,
                "selected_cutoff": cutoff,
                "selected_actions": list(kinds),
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
                "selected_policy": policy,
                "historical_max_failures": int(chosen["historical_max_failures"]),
                "historical_sum_failures": int(chosen["historical_sum_failures"]),
                "old_oos_full_failures": int(chosen["old_oos_failed_campaigns"]),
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
