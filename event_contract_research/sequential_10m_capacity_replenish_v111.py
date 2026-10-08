#!/usr/bin/env python3
"""V111: replenish capacity after a high-risk BTC 08-12 initial gate.

V109 retry thresholds and the median ensemble are frozen.  BTC 08-12 UTC is
kept selective (0.58/0.60); the remaining initial thresholds are locally
searched to restore capacity.  History and the current extension are all
reported so a recent-only zero is not promoted as a final rule.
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


RESULTS_DIR = MODULE_DIR / "results_v111"
TARGET_INITIAL_PER_DAY = 40.0
RANDOM_SCHEDULES = 520
OPTIONS = tuple(np.round(np.arange(0.46, 0.681, 0.02), 2))
RETRY_THRESHOLDS = np.asarray([0.60, 0.45, 0.75, 0.60, 0.65, 0.45, 0.65, 0.55, 0.45, 0.50, 0.60, 0.60], dtype=float)
RETRY_AGGREGATOR = "median"
SCORE_CUTOFF = 0.58
SIM_FLIP_THRESHOLD = 0.50
BASE_INITIAL = np.asarray([0.54, 0.54, 0.58, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68], dtype=float)
FIXED_INDEX = 2  # BTC 08-12 UTC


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


def _name(values: np.ndarray) -> str:
    return "BTCUSDT:" + ",".join(f"{value:.2f}" for value in values[:6]) + ";ETHUSDT:" + ",".join(f"{value:.2f}" for value in values[6:])


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _schedules() -> list[np.ndarray]:
    schedules: set[tuple[float, ...]] = {tuple(BASE_INITIAL)}
    rng = np.random.default_rng(111)
    for _ in range(RANDOM_SCHEDULES):
        values = BASE_INITIAL.copy()
        values[FIXED_INDEX] = float(rng.choice((0.58, 0.60, 0.62)))
        for index in range(len(values)):
            if index == FIXED_INDEX:
                continue
            if rng.random() < 0.45:
                values[index] = float(rng.choice(OPTIONS))
        schedules.add(tuple(values))
    for index in range(len(BASE_INITIAL)):
        if index == FIXED_INDEX:
            continue
        for option in OPTIONS:
            values = BASE_INITIAL.copy()
            values[index] = option
            schedules.add(tuple(values))
    return [np.asarray(values, dtype=float) for values in sorted(schedules)]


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
    oracles = {
        "validation": v109.TimeBlockFlipOracle(dict(prepared["validation_second"]), models["validation"], RETRY_AGGREGATOR, RETRY_THRESHOLDS),
        "old": v109.TimeBlockFlipOracle(dict(prepared["old_test"]), models["old"], RETRY_AGGREGATOR, RETRY_THRESHOLDS),
        "recent": v109.TimeBlockFlipOracle(dict(prepared["recent_test"]), models["recent"], RETRY_AGGREGATOR, RETRY_THRESHOLDS),
    }
    rows: list[dict] = []
    schedules = _schedules()
    for index, initial_values in enumerate(schedules, start=1):
        row = {"initial_schedule": _name(initial_values), "initial_values": ",".join(f"{value:.2f}" for value in initial_values), "fixed_btc_block2": float(initial_values[FIXED_INDEX]), "retry_schedule": "v109_recent_median"}
        for prefix, oracle_name in (("validation_second", "validation"), ("old_oos", "old"), ("recent", "recent")):
            oracle = oracles[oracle_name]
            oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, initial_values)
            stats, _ = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF)
            row.update(_prefix(prefix, stats))
        rows.append(row)
        if index % 50 == 0 or index == len(schedules):
            print(json.dumps({"status": "capacity_replenish_scan", "done": index, "total": len(schedules)}, ensure_ascii=False), flush=True)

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
        oracle = oracles["recent"]
        initial_values = np.asarray([float(value) for value in str(row["initial_values"]).split(",")], dtype=float)
        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, initial_values)
        _, audit = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF, with_routes=True)
        audit.insert(0, "policy", f"v111_{label}")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{label}_v111_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_history"] = frontier.initial_schedule.eq(chosen["initial_schedule"]).astype(int)
    frontier["recent_best_observed"] = frontier.initial_schedule.eq(recent_best["initial_schedule"]).astype(int)
    frontier.to_csv(RESULTS_DIR / "capacity_replenish_frontier_v111.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V111.md").write_text(
        "\n".join([
            "# V111 高风险初始门槛后的产能补回",
            "",
            "固定V109补仓时段阈值和中位数集成，只固定BTC 08-12 UTC初始门槛至少0.58，再从其他BTC/ETH时段补回产能。三段数据均输出，最多5笔总尝试。",
            "",
            f"历史稳健选择：`{chosen['initial_schedule']}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            f"近期观察最低失败：`{recent_best['initial_schedule']}`。",
            "",
            pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿见 `capacity_replenish_frontier_v111.csv`；逐战役审计见同目录两个 `signal_audit_*.csv`。",
        ]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "schedules": len(schedules), "selected_schedule": str(chosen["initial_schedule"]), "selected_recent_failures": int(chosen["recent_failed_campaigns"]), "selected_recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]), "recent_best_schedule": str(recent_best["initial_schedule"]), "recent_best_failures": int(recent_best["recent_failed_campaigns"]), "recent_best_initial_per_day": float(recent_best["recent_initial_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
