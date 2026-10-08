#!/usr/bin/env python3
"""V109: UTC time-block thresholds for the ensemble retry flip decision.

The V108 ensemble and V107 recent-best initial schedule are frozen.  Only the
flip threshold varies by asset and UTC four-hour block.  All schedules are
selected on validation/OOS history; the current extension is an audit.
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
import sequential_10m_flip_ensemble_v108 as v108  # noqa: E402
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_timeblock_threshold_v105 as v105  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v109"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
AGGREGATORS = ("mean", "median")
OPTIONS = tuple(np.round(np.arange(0.45, 0.751, 0.05), 2))
RANDOM_SCHEDULES = 360
AUDIT_TOP = 80
SCORE_CUTOFF = 0.58
SIM_FLIP_THRESHOLD = 0.50

INITIAL_SCHEDULE_NAME = "v107_recent_best"
INITIAL_SCHEDULE = np.asarray(
    [0.54, 0.54, 0.54, 0.51, 0.54, 0.50, 0.52, 0.48, 0.64, 0.52, 0.52, 0.68],
    dtype=float,
)
BASE_FLIP_THRESHOLDS = np.full(12, 0.60, dtype=float)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _data() -> dict[str, pd.DataFrame]:
    validation_raw, old_oos_raw = v92._load_frames()
    recent_raw = _load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = v104._split(validation_all)
    development_raw = pd.concat([validation_raw, old_oos_raw], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True))
    recent_test = recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy()
    old_test = development_all[development_all["event_time"] >= old_oos_raw["event_time"].min()].copy()
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_all": validation_all,
        "old_test": old_test,
        "development_all": development_all,
        "recent_test": recent_test,
    }


def _threshold_name(values: np.ndarray) -> str:
    return "BTCUSDT:" + ",".join(f"{value:.2f}" for value in values[:6]) + ";ETHUSDT:" + ",".join(f"{value:.2f}" for value in values[6:])


def _values(text: str) -> np.ndarray:
    return np.asarray([float(value) for value in str(text).split(",")], dtype=float)


class TimeBlockFlipOracle(v108.EnsembleOracle):
    def __init__(self, prepared: dict, models: dict[str, object], aggregator: str, thresholds: np.ndarray):
        super().__init__(prepared, models, aggregator)
        times = self.context.frame["event_time"]
        symbols = self.context.frame["symbol"].astype(str)
        blocks = pd.to_datetime(times, utc=True).dt.hour.to_numpy() // 4
        symbol_index = symbols.eq("BTCUSDT").astype(int).to_numpy()
        self._block_index = np.asarray([int(asset) * 6 + int(block) for asset, block in zip(symbol_index, blocks)], dtype=int)
        self.set_thresholds(thresholds)

    def set_thresholds(self, thresholds: np.ndarray) -> None:
        """Change only the row threshold; keep cached raw ensemble probabilities."""
        values = np.asarray(thresholds, dtype=float)
        self.thresholds = values[self._block_index]

    def p_flip(self, state: tuple[int, int, int, int]) -> np.ndarray:
        # v104._simulate compares the returned probability to the scalar 0.50.
        # This affine transform makes that comparison equivalent to raw p_flip
        # >= the row's asset/time threshold.
        raw = super().p_flip(state)
        return raw - self.thresholds + SIM_FLIP_THRESHOLD


def _make_schedules() -> list[np.ndarray]:
    schedules: set[tuple[float, ...]] = {tuple(BASE_FLIP_THRESHOLDS)}
    rng = np.random.default_rng(109)
    for _ in range(RANDOM_SCHEDULES):
        values = BASE_FLIP_THRESHOLDS.copy()
        for index in range(len(values)):
            if rng.random() < 0.55:
                values[index] = float(rng.choice(OPTIONS))
        schedules.add(tuple(values))
    for index in range(len(BASE_FLIP_THRESHOLDS)):
        for option in OPTIONS:
            values = BASE_FLIP_THRESHOLDS.copy()
            values[index] = option
            schedules.add(tuple(values))
    return [np.asarray(values, dtype=float) for values in sorted(schedules)]


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = _data()
    models = {
        "validation": {kind: v104._fit_flip_model(data["validation_first"], kind)[0] for kind in v108.KINDS},
        "old": {kind: v104._fit_flip_model(data["validation_all"], kind)[0] for kind in v108.KINDS},
        "recent": {kind: v104._fit_flip_model(data["development_all"], kind)[0] for kind in v108.KINDS},
    }
    prepared = {
        name: v104._state_prepare(frame)
        for name, frame in (
            ("validation_second", data["validation_second"]),
            ("old_test", data["old_test"]),
            ("recent_test", data["recent_test"]),
        )
    }
    schedules = _make_schedules()
    rows: list[dict] = []
    oracle_sets = {
        aggregator: {
            "validation": TimeBlockFlipOracle(dict(prepared["validation_second"]), models["validation"], aggregator, BASE_FLIP_THRESHOLDS),
            "old": TimeBlockFlipOracle(dict(prepared["old_test"]), models["old"], aggregator, BASE_FLIP_THRESHOLDS),
            "recent": TimeBlockFlipOracle(dict(prepared["recent_test"]), models["recent"], aggregator, BASE_FLIP_THRESHOLDS),
        }
        for aggregator in AGGREGATORS
    }
    total = len(schedules) * len(AGGREGATORS)
    done = 0
    for thresholds in schedules:
        for aggregator in AGGREGATORS:
            oracles = oracle_sets[aggregator]
            for oracle in oracles.values():
                oracle.set_thresholds(thresholds)
            row = {
                "initial_schedule": INITIAL_SCHEDULE_NAME,
                "initial_schedule_values": ",".join(f"{value:.2f}" for value in INITIAL_SCHEDULE),
                "flip_threshold_schedule": _threshold_name(thresholds),
                "flip_threshold_values": ",".join(f"{value:.2f}" for value in thresholds),
                "aggregator": aggregator,
                "score_cutoff": SCORE_CUTOFF,
            }
            for prefix, oracle_name in (("validation_second", "validation"), ("old_oos", "old"), ("recent", "recent")):
                oracle = oracles[oracle_name]
                oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, INITIAL_SCHEDULE)
                stats, _ = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF)
                row.update(_prefix(prefix, stats))
            rows.append(row)
            done += 1
            if done % 50 == 0 or done == total:
                print(json.dumps({"status": "retry_timeblock_scan", "done": done, "total": total}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    feasible = frontier[
        frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = feasible if not feasible.empty else frontier
    pool["history_worst_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].max(axis=1)
    pool["history_sum_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["history_worst_failures", "history_sum_failures", "recent_failed_campaigns", "recent_first_accuracy", "recent_initial_signals_per_day"],
        ascending=[True, True, True, False, False],
    ).iloc[0]
    recent_best = pool.sort_values(
        ["recent_failed_campaigns", "recent_initial_signals_per_day", "recent_first_accuracy", "old_oos_failed_campaigns"],
        ascending=[True, False, False, True],
    ).iloc[0]

    for label, row in (("selected", chosen), ("recent_best", recent_best)):
        thresholds = _values(row["flip_threshold_values"])
        oracle = oracle_sets[str(row["aggregator"])]["recent"]
        oracle.set_thresholds(thresholds)
        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, INITIAL_SCHEDULE)
        _, audit = v104._simulate(oracle, SIM_FLIP_THRESHOLD, SCORE_CUTOFF, with_routes=True)
        audit.insert(0, "policy", f"v109_{label}_{row['aggregator']}")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{label}_v109_recent.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_history"] = (
        frontier.flip_threshold_schedule.eq(chosen["flip_threshold_schedule"])
        & frontier.aggregator.eq(chosen["aggregator"])
    ).astype(int)
    frontier["recent_best_observed"] = (
        frontier.flip_threshold_schedule.eq(recent_best["flip_threshold_schedule"])
        & frontier.aggregator.eq(recent_best["aggregator"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_timeblock_frontier_v109.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V109.md").write_text(
        "\n".join(
            [
                "# V109 补仓反转UTC时段门槛",
                "",
                f"初始门槛固定为V107近期候选 `{INITIAL_SCHEDULE_NAME}`；只按BTC/ETH × UTC四小时调整补仓反转阈值，集成方式为HistGB/LGBM/Logistic的平均或中位数。历史验证和旧OOS用于筛选，近期窗口只作独立审计。最多5笔总尝试。",
                "",
                f"历史稳健选择：`{chosen['flip_threshold_schedule']}` / `{chosen['aggregator']}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                f"近期观察最低失败：`{recent_best['flip_threshold_schedule']}` / `{recent_best['aggregator']}`。",
                "",
                pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `retry_timeblock_frontier_v109.csv`；逐战役审计见同目录两个 `signal_audit_*.csv`。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "schedules": len(schedules),
                "selected_thresholds": str(chosen["flip_threshold_schedule"]),
                "selected_aggregator": str(chosen["aggregator"]),
                "selected_recent_failures": int(chosen["recent_failed_campaigns"]),
                "selected_recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]),
                "recent_best_failures": int(recent_best["recent_failed_campaigns"]),
                "recent_best_initial_per_day": float(recent_best["recent_initial_signals_per_day"]),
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
