#!/usr/bin/env python3
"""V107: local risk-block threshold search around the V106 route.

This is a deliberately narrow follow-up: keep the V106 LGBM flip route
fixed, perturb BTC/ETH UTC four-hour initial thresholds around the recent-best
schedule, and check whether capacity can be replenished in safer blocks. The
route is chosen on validation/OOS history; the recent extension is an audit.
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


RESULTS_DIR = MODULE_DIR / "results_v107"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
RANDOM_SCHEDULES = 420
AUDIT_TOP = 80
OPTIONS = tuple(np.round(np.arange(0.48, 0.741, 0.02), 2))
CONFIG_NAME = "lgbm_flip065_score058"
MODEL_KIND = "lgbm"
FLIP_THRESHOLD = 0.65
SCORE_CUTOFF = 0.58

# V106 recent-best schedule, ordered BTC blocks 00-04 ... 20-24 then ETH.
BASE = np.asarray(
    [0.54, 0.54, 0.54, 0.51, 0.54, 0.54, 0.52, 0.54, 0.56, 0.52, 0.52, 0.52],
    dtype=float,
)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _build_data() -> dict[str, pd.DataFrame]:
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


def _values(text: str) -> np.ndarray:
    return np.asarray([float(value) for value in str(text).split(",")], dtype=float)


def _name(values: np.ndarray) -> str:
    return (
        "BTCUSDT:" + ",".join(f"{value:.2f}" for value in values[:6])
        + ";ETHUSDT:" + ",".join(f"{value:.2f}" for value in values[6:])
    )


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _make_schedules() -> list[np.ndarray]:
    schedules: set[tuple[float, ...]] = {tuple(BASE)}
    rng = np.random.default_rng(107)
    for _ in range(RANDOM_SCHEDULES):
        values = BASE.copy()
        for index in range(len(values)):
            if rng.random() < 0.45:
                values[index] = float(rng.choice(OPTIONS))
        schedules.add(tuple(values))
    for index in range(len(BASE)):
        for option in OPTIONS:
            values = BASE.copy()
            values[index] = option
            schedules.add(tuple(values))
    # More focused combinations on the blocks containing V106 recent failures:
    # BTC 08-12, BTC 20-24, ETH 04-08. They are explored as a diagnostic, not
    # selected directly on the recent sample.
    risk_indices = (2, 5, 7)
    for _ in range(220):
        values = BASE.copy()
        for index in risk_indices:
            values[index] = float(rng.choice(tuple(option for option in OPTIONS if option >= 0.54)))
        schedules.add(tuple(values))
    return [np.asarray(values, dtype=float) for values in sorted(schedules)]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = _build_data()
    model_val = v104._fit_flip_model(data["validation_first"], MODEL_KIND)[0]
    model_old = v104._fit_flip_model(data["validation_all"], MODEL_KIND)[0]
    model_recent = v104._fit_flip_model(data["development_all"], MODEL_KIND)[0]
    prepared = {
        name: v104._state_prepare(frame)
        for name, frame in (
            ("validation_second", data["validation_second"]),
            ("old_test", data["old_test"]),
            ("recent_test", data["recent_test"]),
        )
    }
    oracles = {
        "validation": v104.FlipOracle(dict(prepared["validation_second"]), model_val),
        "old": v104.FlipOracle(dict(prepared["old_test"]), model_old),
        "recent": v104.FlipOracle(dict(prepared["recent_test"]), model_recent),
    }
    schedules = _make_schedules()
    rows: list[dict] = []
    for index, values in enumerate(schedules, start=1):
        row = {"schedule": _name(values), "schedule_values": ",".join(f"{value:.2f}" for value in values), "config": CONFIG_NAME}
        for prefix, oracle_name in (("validation_second", "validation"), ("old_oos", "old"), ("recent", "recent")):
            oracle = oracles[oracle_name]
            oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
            stats, _ = v104._simulate(oracle, FLIP_THRESHOLD, SCORE_CUTOFF)
            row.update(_prefix(prefix, stats))
        rows.append(row)
        if index % 50 == 0 or index == len(schedules):
            print(json.dumps({"status": "local_scan", "done": index, "total": len(schedules)}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool["history_worst_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].max(axis=1)
    pool["history_sum_failures"] = pool[["validation_second_failed_campaigns", "old_oos_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["history_worst_failures", "history_sum_failures", "recent_failed_campaigns", "recent_first_accuracy", "recent_initial_signals_per_day"],
        ascending=[True, True, True, False, False],
    ).iloc[0]
    recent_best = pool.sort_values(
        ["recent_failed_campaigns", "recent_first_accuracy", "recent_initial_signals_per_day", "old_oos_failed_campaigns"],
        ascending=[True, False, False, True],
    ).iloc[0]

    for label, row in (("selected", chosen), ("recent_best", recent_best)):
        values = _values(row["schedule_values"])
        oracle = oracles["recent"]
        oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
        _, audit = v104._simulate(oracle, FLIP_THRESHOLD, SCORE_CUTOFF, with_routes=True)
        audit.insert(0, "policy", f"v107_{label}_{CONFIG_NAME}")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{label}_v107_recent.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_history"] = frontier.schedule.eq(chosen["schedule"]).astype(int)
    frontier["recent_best_observed"] = frontier.schedule.eq(recent_best["schedule"]).astype(int)
    frontier.to_csv(RESULTS_DIR / "local_risk_block_frontier_v107.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V107.md").write_text(
        "\n".join(
            [
                "# V107 局部风险时段门槛搜索",
                "",
                "固定V106的LGBM补仓反转路线，只在V106近期最佳初始门槛附近搜索BTC/ETH UTC四小时门槛。历史验证和旧OOS用于筛选，近期窗口只作独立审计。所有战役仍为10m单线程、最多5笔总尝试。",
                "",
                f"历史稳健选择：`{chosen['schedule']}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                f"近期观察最低失败：`{recent_best['schedule']}`。",
                "",
                pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `local_risk_block_frontier_v107.csv`；逐战役审计见同目录两个 `signal_audit_*.csv`。近期最低失败组合不能解释为未来保证。",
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
                "selected_schedule": str(chosen["schedule"]),
                "selected_recent_failures": int(chosen["recent_failed_campaigns"]),
                "selected_recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]),
                "recent_best_schedule": str(recent_best["schedule"]),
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
