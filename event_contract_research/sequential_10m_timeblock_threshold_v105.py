#!/usr/bin/env python3
"""V105: expanded BTC/ETH x UTC-4h initial threshold schedule.

The retry route is frozen to V93 current-direction retries.  Only the
initial confidence threshold is varied by asset and UTC four-hour block.
Schedules are selected on two historical validation halves; old OOS and the
newest recent window are audits.  Execution remains strictly one 10m order
at a time and at most five attempts per campaign.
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

import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v105"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
BLOCKS = tuple(range(6))
SYMBOLS = ("BTCUSDT", "ETHUSDT")
OPTIONS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64, 0.66)
# Scan the two validation halves broadly, then replay only the strongest
# candidates on full/OOS/recent windows. This preserves the audit while
# avoiding an expensive holdout replay for every random schedule.
RANDOM_SCHEDULES = 300
AUDIT_TOP = 80
POLICY = next(
    item for item in v92.POLICIES if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _days(frame: pd.DataFrame) -> int:
    return v92.v70._days(frame)


def _base_schedule() -> np.ndarray:
    values = np.zeros((2, 6), dtype=float)
    values[0, :] = 0.54
    values[1, :] = 0.52
    # V93's two selected time adjustments expressed as absolute block values.
    values[1, 1] += 0.02
    values[0, 3] -= 0.03
    return values.reshape(-1)


def _schedule_name(values: np.ndarray) -> str:
    return ";".join(
        f"{symbol}:{','.join(f'{float(values[i * 6 + block]):.2f}' for block in BLOCKS)}"
        for i, symbol in enumerate(SYMBOLS)
    )


def _prepared(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _initial_candidates(prepared: dict, values: np.ndarray) -> np.ndarray:
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    output = np.full(context.n_times, -1, dtype=np.int32)
    for time_index, timestamp in enumerate(context.times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        threshold = np.asarray(
            [float(values[(0 if symbol == "BTCUSDT" else 1) * 6 + timestamp.hour // 4]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        eligible = np.flatnonzero(
            gate[lo:hi] & np.isfinite(scores[lo:hi]) & (scores[lo:hi] >= threshold)
        )
        if len(eligible):
            output[time_index] = lo + int(eligible[np.argmax(scores[lo:hi][eligible])])
    return output


def _evaluate(prepared: dict, values: np.ndarray, with_routes: bool = False):
    work = dict(prepared)
    work["initial_candidates"] = _initial_candidates(prepared, values)
    return v70._simulate(work, ("current",) * 4, with_routes=with_routes)


def _objective(first: dict, second: dict) -> tuple:
    feasible = (
        first["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and second["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
    )
    return (
        0 if feasible else 1,
        max(first["failed_campaigns"], second["failed_campaigns"]),
        first["failed_campaigns"] + second["failed_campaigns"],
        -min(first["first_accuracy"], second["first_accuracy"]),
        -min(first["initial_signals_per_day"], second["initial_signals_per_day"]),
    )


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    return v92._split_validation(frame)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = _split(validation)
    recent = _load_recent()
    frames = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_full": validation,
        "old_oos": old_oos,
        "recent": recent,
    }
    prepared = {name: _prepared(frame) for name, frame in frames.items()}

    schedules: set[tuple[float, ...]] = {tuple(_base_schedule())}
    rng = np.random.default_rng(105)
    for _ in range(RANDOM_SCHEDULES):
        values = _base_schedule().copy()
        # Keep the search centered near V93 while allowing quality-first
        # blocks to rise and capacity blocks to fall.
        for index in range(len(values)):
            if rng.random() < 0.70:
                values[index] = float(rng.choice(OPTIONS))
        schedules.add(tuple(values))
    base = _base_schedule()
    for index in range(len(base)):
        for option in OPTIONS:
            values = base.copy()
            values[index] = option
            schedules.add(tuple(values))

    rows: list[dict] = []
    for index, values_tuple in enumerate(sorted(schedules), start=1):
        values = np.asarray(values_tuple, dtype=float)
        first, _ = _evaluate(prepared["validation_first"], values)
        second, _ = _evaluate(prepared["validation_second"], values)
        rows.append(
            {
                "schedule": _schedule_name(values),
                "schedule_values": ",".join(f"{value:.2f}" for value in values),
                **{f"threshold_{symbol}_{block}": float(values[i * 6 + block]) for i, symbol in enumerate(SYMBOLS) for block in BLOCKS},
                **{f"validation_first_{key}": value for key, value in first.items()},
                **{f"validation_second_{key}": value for key, value in second.items()},
            }
        )
        if index % 25 == 0 or index == len(schedules):
            print(json.dumps({"status": "validation_scan", "done": index, "total": len(schedules)}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    frontier["selection_key"] = frontier.apply(
        lambda row: str(
            _objective(
                {"initial_signals_per_day": row["validation_first_initial_signals_per_day"], "failed_campaigns": row["validation_first_failed_campaigns"], "first_accuracy": row["validation_first_first_accuracy"]},
                {"initial_signals_per_day": row["validation_second_initial_signals_per_day"], "failed_campaigns": row["validation_second_failed_campaigns"], "first_accuracy": row["validation_second_first_accuracy"]},
            )
        ),
        axis=1,
    )
    eligible = frontier[
        frontier.validation_first_initial_signals_per_day.ge(TARGET_INITIAL_PER_DAY)
        & frontier.validation_second_initial_signals_per_day.ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool = pool.assign(
        worst_failures=pool[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].max(axis=1),
        sum_failures=pool[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].sum(axis=1),
    )
    chosen = pool.sort_values(
        ["worst_failures", "sum_failures", "validation_first_first_accuracy", "validation_second_first_accuracy", "validation_first_initial_signals_per_day"],
        ascending=[True, True, False, False, False],
    ).iloc[0]

    # Replay only the strongest validation candidates on the full historical,
    # old-OOS, and current independent windows. The chosen row is included.
    audit_pool = pool.sort_values(
        ["worst_failures", "sum_failures", "validation_first_first_accuracy", "validation_second_first_accuracy", "validation_first_initial_signals_per_day"],
        ascending=[True, True, False, False, False],
    ).head(AUDIT_TOP)
    for row_index in audit_pool.index:
        row = frontier.loc[row_index]
        values = np.asarray([float(value) for value in str(row["schedule_values"]).split(",")], dtype=float)
        for prefix, dataset in (("validation_full", "validation_full"), ("old_oos", "old_oos"), ("recent", "recent")):
            stats, _ = _evaluate(prepared[dataset], values)
            for key, value in stats.items():
                frontier.loc[row_index, f"{prefix}_{key}"] = value
    chosen = frontier.loc[chosen.name]
    chosen_values = np.asarray([float(value) for value in str(chosen["schedule_values"]).split(",")], dtype=float)
    _, recent_audit = _evaluate(prepared["recent"], chosen_values, with_routes=True)
    recent_audit.insert(0, "policy", str(chosen["schedule"]))
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v105_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier.schedule.eq(chosen.schedule).astype(int)
    frontier.to_csv(RESULTS_DIR / "timeblock_threshold_frontier_v105.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V105.md").write_text(
        "\n".join(
            [
                "# BTC/ETH × UTC四小时初始门槛 V105",
                "",
                "只优化初始候选的资产/UTC四小时门槛；补仓沿用V93当前方向。规则由两段历史验证共同选择，旧OOS与更新后的近期窗口只审计。执行为10m单线程、上一笔结算后才允许下一笔、最多5笔总尝试。",
                "",
                f"选择日程：`{chosen['schedule']}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `timeblock_threshold_frontier_v105.csv`；近期逐战役见 `signal_audit_selected_v105_recent.csv`。",
                "",
                "即使历史前沿出现低失败组合，也不能解释为未来五笔内100%保证。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v105.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "random_schedules": RANDOM_SCHEDULES,
                "options": list(OPTIONS),
                "selection_set": "validation first and second halves",
                "selected_schedule": str(chosen["schedule"]),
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
                "validation_first_failures": int(chosen.validation_first_failed_campaigns),
                "validation_second_failures": int(chosen.validation_second_failed_campaigns),
                "old_oos_failures": int(chosen.old_oos_failed_campaigns),
                "recent_failures": int(chosen.recent_failed_campaigns),
                "recent_initial_per_day": float(chosen.recent_initial_signals_per_day),
                "recent_recovery_accuracy": float(chosen.recent_recovery_accuracy),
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
