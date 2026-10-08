#!/usr/bin/env python3
"""V110: small joint initial/retry time-block cross-check.

V109's retry threshold schedules are fixed.  Only a few initial BTC 08-12 UTC
threshold variants are tested, with history/OOS and the current extension all
reported.  This is a targeted diagnostic, not a recent-window-only selection.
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

import sequential_10m_flip_classifier_v104 as v104  # noqa: E402
import sequential_10m_retry_timeblock_v109 as v109  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_timeblock_threshold_v105 as v105  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v110"
TARGET_INITIAL_PER_DAY = 40.0
SCORE_CUTOFF = 0.58
SIM_FLIP_THRESHOLD = 0.50

INITIALS = {
    "v107_recent": np.asarray([0.54, 0.54, 0.54, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68], dtype=float),
    "btc_block2_056": np.asarray([0.54, 0.54, 0.56, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68], dtype=float),
    "btc_block2_058": np.asarray([0.54, 0.54, 0.58, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68], dtype=float),
    "btc_block2_060": np.asarray([0.54, 0.54, 0.60, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68], dtype=float),
    "v107_history": np.asarray([0.54, 0.54, 0.54, 0.51, 0.62, 0.54, 0.52, 0.54, 0.50, 0.52, 0.52, 0.58], dtype=float),
}
FLIP_SCHEDULES = {
    "v109_recent": np.asarray([0.60, 0.45, 0.75, 0.60, 0.65, 0.45, 0.65, 0.55, 0.45, 0.50, 0.60, 0.60], dtype=float),
    "v109_history": np.asarray([0.60, 0.60, 0.60, 0.60, 0.60, 0.60, 0.60, 0.60, 0.60, 0.60, 0.75, 0.60], dtype=float),
}
AGGREGATORS = ("mean", "median")


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _data() -> dict[str, pd.DataFrame]:
    validation_raw, old_oos_raw = v92._load_frames()
    recent_raw = _load_recent()
    validation_all = v109.v100._state_features(validation_raw)
    validation_first, validation_second = v104._split(validation_all)
    development_raw = pd.concat([validation_raw, old_oos_raw], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    development_all = v109.v100._state_features(development_raw)
    recent_all = v109.v100._state_features(pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True))
    recent_test = recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy()
    old_test = development_all[development_all["event_time"] >= old_oos_raw["event_time"].min()].copy()
    return {"validation_first": validation_first, "validation_second": validation_second, "validation_all": validation_all, "old_test": old_test, "recent_test": recent_test, "development_all": development_all}


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = _data()
    models = {
        "validation": {kind: v104._fit_flip_model(data["validation_first"], kind)[0] for kind in v109.v108.KINDS},
        "old": {kind: v104._fit_flip_model(data["validation_all"], kind)[0] for kind in v109.v108.KINDS},
        "recent": {kind: v104._fit_flip_model(data["development_all"], kind)[0] for kind in v109.v108.KINDS},
    }
    prepared = {name: v104._state_prepare(frame) for name, frame in (("validation_second", data["validation_second"]), ("old_test", data["old_test"]), ("recent_test", data["recent_test"]))}
    oracle_sets = {
        (flip_name, aggregator): {
            "validation": v109.TimeBlockFlipOracle(dict(prepared["validation_second"]), models["validation"], aggregator, flip_values),
            "old": v109.TimeBlockFlipOracle(dict(prepared["old_test"]), models["old"], aggregator, flip_values),
            "recent": v109.TimeBlockFlipOracle(dict(prepared["recent_test"]), models["recent"], aggregator, flip_values),
        }
        for flip_name, flip_values in FLIP_SCHEDULES.items()
        for aggregator in AGGREGATORS
    }
    rows: list[dict] = []
    for initial_name, initial_values in INITIALS.items():
        for flip_name in FLIP_SCHEDULES:
            for aggregator in AGGREGATORS:
                row = {"initial_schedule": initial_name, "initial_values": ",".join(f"{v:.2f}" for v in initial_values), "flip_schedule": flip_name, "aggregator": aggregator, "score_cutoff": SCORE_CUTOFF}
                oracles = oracle_sets[(flip_name, aggregator)]
                for prefix, oracle_name in (("validation_second", "validation"), ("old_oos", "old"), ("recent", "recent")):
                    oracle = oracles[oracle_name]
                    oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, initial_values)
                    stats, _ = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF)
                    row.update(_prefix(prefix, stats))
                rows.append(row)

    frontier = pd.DataFrame(rows)
    feasible = frontier[
        frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = feasible if not feasible.empty else frontier
    pool["history_worst_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].max(axis=1)
    pool["history_sum_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(["history_worst_failures", "history_sum_failures", "recent_failed_campaigns", "recent_first_accuracy"], ascending=[True, True, True, False]).iloc[0]
    recent_best = pool.sort_values(["recent_failed_campaigns", "recent_initial_signals_per_day", "recent_first_accuracy", "old_oos_failed_campaigns"], ascending=[True, False, False, True]).iloc[0]
    for label, row in (("selected", chosen), ("recent_best", recent_best)):
        oracle = oracle_sets[(str(row["flip_schedule"]), str(row["aggregator"]))]["recent"]
        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, INITIALS[str(row["initial_schedule"])])
        _, audit = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF, with_routes=True)
        audit.insert(0, "policy", f"v110_{label}")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{label}_v110_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_history"] = (
        frontier.initial_schedule.eq(chosen["initial_schedule"]) & frontier.flip_schedule.eq(chosen["flip_schedule"]) & frontier.aggregator.eq(chosen["aggregator"])
    ).astype(int)
    frontier["recent_best_observed"] = (
        frontier.initial_schedule.eq(recent_best["initial_schedule"]) & frontier.flip_schedule.eq(recent_best["flip_schedule"]) & frontier.aggregator.eq(recent_best["aggregator"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "joint_local_frontier_v110.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V110.md").write_text(
        "\n".join([
            "# V110 初始BTC时段 × 补仓时段联合局部复核",
            "",
            "固定V109的补仓时段阈值，只提高BTC 08-12 UTC初始门槛做小范围交叉复核；历史验证、旧OOS和最新窗口全部输出，最多5笔总尝试。",
            "",
            f"历史稳健选择：`{chosen['initial_schedule']}` / `{chosen['flip_schedule']}` / `{chosen['aggregator']}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            f"近期观察最低失败：`{recent_best['initial_schedule']}` / `{recent_best['flip_schedule']}` / `{recent_best['aggregator']}`。",
            "",
            pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿见 `joint_local_frontier_v110.csv`；逐战役审计见同目录两个 `signal_audit_*.csv`。",
        ]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": {"initial": str(chosen["initial_schedule"]), "flip": str(chosen["flip_schedule"]), "aggregator": str(chosen["aggregator"]), "recent_failures": int(chosen["recent_failed_campaigns"]), "recent_initial_per_day": float(chosen["recent_initial_signals_per_day"])}, "recent_best": {"initial": str(recent_best["initial_schedule"]), "flip": str(recent_best["flip_schedule"]), "aggregator": str(recent_best["aggregator"]), "recent_failures": int(recent_best["recent_failed_campaigns"]), "recent_initial_per_day": float(recent_best["recent_initial_signals_per_day"])}, "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
