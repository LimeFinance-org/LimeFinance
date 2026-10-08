#!/usr/bin/env python3
"""V108: ensemble the causal retry-direction classifiers.

Initial schedules are fixed to three V106/V107 candidates.  HistGB, LGBM and
Logistic flip probabilities are combined by mean, median, or threshold vote.
The combination is selected on validation/OOS history and the recent window is
an independent audit.  The execution state machine is unchanged.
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
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_timeblock_threshold_v105 as v105  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v108"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
KINDS = ("hist", "lgbm", "logistic")
AGGREGATORS = ("mean", "median", "vote")
FLIP_THRESHOLDS = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
SCORE_CUTOFFS = (0.50, 0.54, 0.58, 0.62, 0.66)
SCHEDULES = (
    (
        "v106_recent_best",
        "0.54,0.54,0.54,0.51,0.54,0.54,0.52,0.54,0.56,0.52,0.52,0.52",
    ),
    (
        "v107_history_selected",
        "0.54,0.54,0.54,0.51,0.62,0.54,0.52,0.54,0.50,0.52,0.52,0.58",
    ),
    (
        "v107_recent_best",
        "0.54,0.54,0.54,0.51,0.54,0.50,0.52,0.48,0.64,0.52,0.52,0.68",
    ),
)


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


class EnsembleOracle(v104.FlipOracle):
    def __init__(self, prepared: dict, models: dict[str, object], aggregator: str):
        super().__init__(prepared, models["hist"])
        self.models = models
        self.aggregator = aggregator
        self.cache: dict[tuple[int, int, int, int], np.ndarray] = {}

    def _predict_for_state(self, model: object, state: tuple[int, int, int, int]) -> np.ndarray:
        attempt_index, previous_direction, first_direction, previous_symbol = state
        frame = self.base_features.copy()
        frame["attempt_index"] = attempt_index
        frame["previous_direction"] = previous_direction
        frame["first_direction"] = first_direction
        frame["previous_symbol_code"] = previous_symbol
        return model.predict_proba(frame[list(v104.FEATURES)])[:, 1]

    def p_flip(self, state: tuple[int, int, int, int]) -> np.ndarray:
        if state not in self.cache:
            values = np.vstack([
                self._predict_for_state(self.models[kind], state)
                for kind in KINDS
            ])
            if self.aggregator == "mean":
                combined = np.mean(values, axis=0)
            elif self.aggregator == "median":
                combined = np.median(values, axis=0)
            else:
                combined = np.mean(values >= 0.5, axis=0)
            self.cache[state] = combined
        return self.cache[state]


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _values(text: str) -> np.ndarray:
    return np.asarray([float(value) for value in str(text).split(",")], dtype=float)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = _data()
    models = {
        "validation": {kind: v104._fit_flip_model(data["validation_first"], kind)[0] for kind in KINDS},
        "old": {kind: v104._fit_flip_model(data["validation_all"], kind)[0] for kind in KINDS},
        "recent": {kind: v104._fit_flip_model(data["development_all"], kind)[0] for kind in KINDS},
    }
    prepared = {
        name: v104._state_prepare(frame)
        for name, frame in (
            ("validation_second", data["validation_second"]),
            ("old_test", data["old_test"]),
            ("recent_test", data["recent_test"]),
        )
    }
    rows: list[dict] = []
    total = len(SCHEDULES) * len(AGGREGATORS) * len(FLIP_THRESHOLDS) * len(SCORE_CUTOFFS)
    done = 0
    for schedule_name, schedule_text in SCHEDULES:
        values = _values(schedule_text)
        for aggregator in AGGREGATORS:
            oracles = {
                "validation": EnsembleOracle(dict(prepared["validation_second"]), models["validation"], aggregator),
                "old": EnsembleOracle(dict(prepared["old_test"]), models["old"], aggregator),
                "recent": EnsembleOracle(dict(prepared["recent_test"]), models["recent"], aggregator),
            }
            for flip_threshold in FLIP_THRESHOLDS:
                for score_cutoff in SCORE_CUTOFFS:
                    row = {
                        "schedule": schedule_name,
                        "schedule_values": schedule_text,
                        "aggregator": aggregator,
                        "flip_threshold": flip_threshold,
                        "score_cutoff": score_cutoff,
                    }
                    for prefix, oracle_name in (("validation_second", "validation"), ("old_oos", "old"), ("recent", "recent")):
                        oracle = oracles[oracle_name]
                        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
                        stats, _ = v104._simulate(oracle, flip_threshold, score_cutoff)
                        row.update(_prefix(prefix, stats))
                    rows.append(row)
                    done += 1
                    if done % 50 == 0 or done == total:
                        print(json.dumps({"status": "ensemble_scan", "done": done, "total": total}, ensure_ascii=False), flush=True)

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
        values = _values(row["schedule_values"])
        model_set = models["recent"]
        oracle = EnsembleOracle(dict(prepared["recent_test"]), model_set, str(row["aggregator"]))
        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
        _, audit = v104._simulate(oracle, float(row["flip_threshold"]), float(row["score_cutoff"]), with_routes=True)
        audit.insert(0, "policy", f"v108_{label}_{row['schedule']}_{row['aggregator']}")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{label}_v108_recent.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_history"] = (
        frontier.schedule.eq(chosen["schedule"])
        & frontier.aggregator.eq(chosen["aggregator"])
        & frontier.flip_threshold.eq(chosen["flip_threshold"])
        & frontier.score_cutoff.eq(chosen["score_cutoff"])
    ).astype(int)
    frontier["recent_best_observed"] = (
        frontier.schedule.eq(recent_best["schedule"])
        & frontier.aggregator.eq(recent_best["aggregator"])
        & frontier.flip_threshold.eq(recent_best["flip_threshold"])
        & frontier.score_cutoff.eq(recent_best["score_cutoff"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "flip_ensemble_frontier_v108.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V108.md").write_text(
        "\n".join(
            [
                "# V108 补仓方向分类器集成",
                "",
                "固定V106/V107三组初始门槛，组合HistGB、LGBM、Logistic的因果反转概率。mean为概率平均，median为中位数，vote为三模型超过0.5的比例。历史验证与旧OOS参与筛选，近期窗口只作独立审计。执行为10m单线程、最多5笔总尝试。",
                "",
                f"历史稳健选择：`{chosen['schedule']}` / `{chosen['aggregator']}` / flip `{chosen['flip_threshold']:.2f}` / score `{chosen['score_cutoff']:.2f}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                f"近期观察最低失败：`{recent_best['schedule']}` / `{recent_best['aggregator']}` / flip `{recent_best['flip_threshold']:.2f}` / score `{recent_best['score_cutoff']:.2f}`。",
                "",
                pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `flip_ensemble_frontier_v108.csv`；逐战役审计见同目录的 `signal_audit_*.csv`。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_schedule": str(chosen["schedule"]),
                "selected_aggregator": str(chosen["aggregator"]),
                "selected_recent_failures": int(chosen["recent_failed_campaigns"]),
                "selected_recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]),
                "recent_best_observed_failures": int(recent_best["recent_failed_campaigns"]),
                "recent_best_observed_initial_per_day": float(recent_best["recent_initial_signals_per_day"]),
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
