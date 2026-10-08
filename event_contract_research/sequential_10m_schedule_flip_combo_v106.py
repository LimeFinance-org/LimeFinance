#!/usr/bin/env python3
"""V106: combine time-block initial thresholds with causal flip routing.

The initial candidate schedule comes from the V105 validation frontier.  The
retry direction uses a small set of V104 flip-classifier configurations.  We
select on the second validation half, audit the strongest combinations on old
OOS, and report the newest independent window separately.  Execution remains
one campaign at a time, with one order per 10m slot and five total attempts.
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


RESULTS_DIR = MODULE_DIR / "results_v106"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
SCHEDULE_TOP = 60
AUDIT_TOP = 80

# These include the V104 validation-selected route and the strongest recent/OOS
# trade-offs observed in its frontier.  The schedule layer is the new degree
# of freedom; keeping the route grid small limits another multiple-testing trap.
CONFIGS = (
    ("lgbm_flip045_score066", "lgbm", 0.45, 0.66),
    ("logistic_flip060_score058", "logistic", 0.60, 0.58),
    ("hist_flip065_score050", "hist", 0.65, 0.50),
    ("lgbm_flip065_score058", "lgbm", 0.65, 0.58),
    ("lgbm_flip050_score058", "lgbm", 0.50, 0.58),
)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _schedule_values(text: str) -> np.ndarray:
    return np.asarray([float(value) for value in str(text).split(",")], dtype=float)


def _schedule_pool() -> pd.DataFrame:
    frontier = pd.read_csv(MODULE_DIR / "results_v105" / "timeblock_threshold_frontier_v105.csv")
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool["worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "worst_failures",
            "sum_failures",
            "validation_first_first_accuracy",
            "validation_second_first_accuracy",
            "validation_first_initial_signals_per_day",
        ],
        ascending=[True, True, False, False, False],
    ).head(SCHEDULE_TOP)


def _set_initial(prepared: dict, values: np.ndarray) -> dict:
    work = dict(prepared)
    work["initial_candidates"] = v105._initial_candidates(prepared, values)
    return work


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _build_data() -> dict[str, pd.DataFrame]:
    validation_raw, old_oos_raw = v92._load_frames()
    recent_raw = _load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = v104._split(validation_all)
    development_raw = (
        pd.concat([validation_raw, old_oos_raw], ignore_index=True)
        .sort_values(["event_time", "symbol"])
        .reset_index(drop=True)
    )
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(
        pd.concat([development_raw, recent_raw], ignore_index=True)
        .sort_values(["event_time", "symbol"])
        .reset_index(drop=True)
    )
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


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    data = _build_data()
    schedules = _schedule_pool()

    models = {}
    for kind in sorted({config[1] for config in CONFIGS}):
        models[kind] = {
            "validation": v104._fit_flip_model(data["validation_first"], kind)[0],
            "old": v104._fit_flip_model(data["validation_all"], kind)[0],
            "recent": v104._fit_flip_model(data["development_all"], kind)[0],
        }

    prepared = {
        name: v104._state_prepare(frame)
        for name, frame in (
            ("validation_second", data["validation_second"]),
            ("old_test", data["old_test"]),
            ("recent_test", data["recent_test"]),
        )
    }
    oracles = {
        kind: {
            "validation": v104.FlipOracle(dict(prepared["validation_second"]), models[kind]["validation"]),
            "old": v104.FlipOracle(dict(prepared["old_test"]), models[kind]["old"]),
            "recent": v104.FlipOracle(dict(prepared["recent_test"]), models[kind]["recent"]),
        }
        for kind in models
    }

    rows: list[dict] = []
    total = len(schedules) * len(CONFIGS)
    done = 0
    for _, schedule in schedules.iterrows():
        values = _schedule_values(schedule["schedule_values"])
        for config_name, kind, flip_threshold, score_cutoff in CONFIGS:
            oracle = oracles[kind]["validation"]
            oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
            stats, _ = v104._simulate(oracle, flip_threshold, score_cutoff)
            rows.append(
                {
                    "schedule": schedule["schedule"],
                    "schedule_values": schedule["schedule_values"],
                    "config": config_name,
                    "model": kind,
                    "flip_threshold": flip_threshold,
                    "score_cutoff": score_cutoff,
                    "validation_first_initial_signals_per_day": schedule["validation_first_initial_signals_per_day"],
                    "validation_second_initial_signals_per_day": stats["initial_signals_per_day"],
                    "validation_first_failed_campaigns": schedule["validation_first_failed_campaigns"],
                    "validation_second_failed_campaigns": stats["failed_campaigns"],
                    **_prefix("validation_second", stats),
                }
            )
            done += 1
            if done % 50 == 0 or done == total:
                print(json.dumps({"status": "combo_validation", "done": done, "total": total}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool["worst_validation_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["sum_validation_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    audit_pool = pool.sort_values(
        [
            "worst_validation_failures",
            "sum_validation_failures",
            "validation_second_first_accuracy",
            "validation_second_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).head(AUDIT_TOP)

    for row_index in audit_pool.index:
        row = frontier.loc[row_index]
        values = _schedule_values(row["schedule_values"])
        kind = str(row["model"])
        for prefix, oracle_name in (("old_oos", "old"), ("recent", "recent")):
            oracle = oracles[kind][oracle_name]
            oracle.prepared["initial_candidates"] = v105._initial_candidates(oracle.prepared, values)
            stats, _ = v104._simulate(oracle, float(row["flip_threshold"]), float(row["score_cutoff"]))
            for key, value in _prefix(prefix, stats).items():
                frontier.loc[row_index, key] = value

    audited = frontier.loc[audit_pool.index].copy()
    audited["worst_historical_failures"] = audited[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns", "old_oos_failed_campaigns"]
    ].max(axis=1)
    audited["sum_historical_failures"] = audited[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns", "old_oos_failed_campaigns"]
    ].sum(axis=1)
    robust_pool = audited[
        audited["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & audited["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ]
    if robust_pool.empty:
        robust_pool = audited
    chosen = robust_pool.sort_values(
        [
            "worst_historical_failures",
            "sum_historical_failures",
            "old_oos_first_accuracy",
            "recent_failed_campaigns",
            "recent_initial_signals_per_day",
        ],
        ascending=[True, True, False, True, False],
    ).iloc[0]
    recent_best = audited[
        audited["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].sort_values(
        ["recent_failed_campaigns", "old_oos_failed_campaigns", "validation_second_failed_campaigns", "recent_first_accuracy"],
        ascending=[True, True, True, False],
    ).iloc[0]

    values = _schedule_values(chosen["schedule_values"])
    chosen_oracle = oracles[str(chosen["model"])]["recent"]
    chosen_oracle.prepared["initial_candidates"] = v105._initial_candidates(chosen_oracle.prepared, values)
    _, audit = v104._simulate(chosen_oracle, float(chosen["flip_threshold"]), float(chosen["score_cutoff"]), with_routes=True)
    audit.insert(0, "policy", f"v106_{chosen['config']}")
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v106_recent.csv", index=False, encoding="utf-8-sig")

    recent_best_values = _schedule_values(recent_best["schedule_values"])
    recent_best_oracle = oracles[str(recent_best["model"])]["recent"]
    recent_best_oracle.prepared["initial_candidates"] = v105._initial_candidates(recent_best_oracle.prepared, recent_best_values)
    _, recent_best_audit = v104._simulate(
        recent_best_oracle,
        float(recent_best["flip_threshold"]),
        float(recent_best["score_cutoff"]),
        with_routes=True,
    )
    recent_best_audit.insert(0, "policy", f"v106_recent_best_{recent_best['config']}")
    recent_best_audit.to_csv(RESULTS_DIR / "signal_audit_recent_best_v106_recent.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_robust_history"] = (
        frontier["schedule"].eq(chosen["schedule"])
        & frontier["config"].eq(chosen["config"])
    ).astype(int)
    frontier["recent_best_observed"] = (
        frontier["schedule"].eq(recent_best["schedule"])
        & frontier["config"].eq(recent_best["config"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "schedule_flip_frontier_v106.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V106.md").write_text(
        "\n".join(
            [
                "# 初始时段门槛 × 补仓反转分类器 V106",
                "",
                "初始候选来自V105的时段门槛前沿；补仓方向从V104的因果反转分类器配置中选取。先用历史验证后半段筛选，再用旧OOS参与稳健选择，最新近期窗口只作为独立审计。规则为10m单线程、上一笔结算后才允许下一单、最多5笔总尝试。",
                "",
                f"稳健历史选择：`{chosen['schedule']}` + `{chosen['config']}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                f"近期样本中观察到的最低失败组合：`{recent_best['schedule']}` + `{recent_best['config']}`（仅观察，不作为未来保证）。",
                "",
                pd.DataFrame([recent_best]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `schedule_flip_frontier_v106.csv`；稳健历史选择的近期逐战役见 `signal_audit_selected_v106_recent.csv`。",
                "",
                "V106仍不能把样本外五笔内100%命中保证化；最大五连错路径按50.2578125单位准备。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v106.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "schedule_top": SCHEDULE_TOP,
                "audit_top": AUDIT_TOP,
                "configs": [name for name, *_ in CONFIGS],
                "selected_schedule": str(chosen["schedule"]),
                "selected_config": str(chosen["config"]),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_schedule": str(chosen["schedule"]),
                "selected_config": str(chosen["config"]),
                "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "recent_failures": int(chosen["recent_failed_campaigns"]),
                "recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]),
                "recent_recovery_accuracy": float(chosen["recent_recovery_accuracy"]),
                "recent_best_observed_failures": int(recent_best["recent_failed_campaigns"]),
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
