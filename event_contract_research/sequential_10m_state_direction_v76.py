#!/usr/bin/env python3
"""V76: blend causal empirical state direction with the base model."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_empirical_risk_v74 as v74  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v76"
GATE = "symbol_same_direction"
RETRY_THRESHOLDS = (0.50, 0.52)
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)
STATE_LENGTHS = (2, 3, 4, 5, 6)
MIN_COUNTS = (20, 50)
STATE_WEIGHTS = (0.0, 0.10, 0.25, 0.50, 0.75, 1.0)


def _small(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[
        ["event_time", "symbol", "label", "cross_return_diff_48", "p_up", "p_correct", "predicted_label"]
    ].copy().sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _fit_state_prob(train: pd.DataFrame, length: int, min_count: int) -> tuple[dict, float]:
    state = v74._with_pattern(train, train, length)
    global_rate = float(state["label"].mean())
    alpha = 20.0
    levels = [["symbol", "state_pattern"], ["state_pattern"], ["symbol"]]
    maps: dict = {"global": global_rate, "min_count": int(min_count)}
    for level in levels:
        grouped = state.groupby(level, sort=False)["label"].agg(["count", "sum"])
        table = {}
        for key, row in grouped.iterrows():
            key = key if isinstance(key, tuple) else (key,)
            n = float(row["count"])
            table[key] = {
                "count": int(n),
                "p_up": float((float(row["sum"]) + alpha * global_rate) / (n + alpha)),
            }
        maps[tuple(level)] = table
    return maps, global_rate


def _score_state_prob(frame: pd.DataFrame, prefix: pd.DataFrame, length: int, maps: dict) -> pd.DataFrame:
    output = v74._with_pattern(frame, prefix, length)
    levels = [["symbol", "state_pattern"], ["state_pattern"], ["symbol"]]
    min_count = int(maps["min_count"])
    values = []
    for row in output[["symbol", "state_pattern"]].itertuples(index=False):
        p = None
        for level in levels:
            key = tuple(getattr(row, column) for column in level)
            value = maps[tuple(level)].get(key)
            if value is not None and int(value["count"]) >= min_count:
                p = float(value["p_up"])
                break
        values.append(float(maps["global"]) if p is None else p)
    output["state_p_up"] = np.asarray(values, dtype=float)
    return output


def _blend(frame: pd.DataFrame, weight: float) -> pd.DataFrame:
    output = frame.copy()
    p_up = (1.0 - float(weight)) * output["p_up"].astype(float) + float(weight) * output["state_p_up"].astype(float)
    output["p_up"] = p_up
    output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label"] = (p_up >= 0.5).astype(int)
    return output


def _as_model_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Expose the blended generic columns under V70's model-column contract."""
    output = frame.copy()
    output["p_up__state_blend"] = output["p_up"]
    output["p_correct__state_blend"] = output["p_correct"]
    output["predicted_label__state_blend"] = output["predicted_label"]
    return output


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    historical, validation, oos = v74._load()
    historical = _small(historical)
    validation = _small(validation)
    oos = _small(oos)
    rows: list[dict] = []
    for length in STATE_LENGTHS:
        for min_count in MIN_COUNTS:
            maps, global_rate = _fit_state_prob(historical, length, min_count)
            val_state = _score_state_prob(validation, pd.concat([historical, validation], ignore_index=True), length, maps)
            oos_state = _score_state_prob(oos, pd.concat([historical, validation, oos], ignore_index=True), length, maps)
            contexts: dict[tuple[int, str], object] = {}
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    for weight in STATE_WEIGHTS:
                        val_frame = _as_model_frame(_blend(val_state, weight))
                        oos_frame = _as_model_frame(_blend(oos_state, weight))
                        val_prepared = v70._prepare(val_frame, "state_blend", GATE, initial, retry)
                        oos_prepared = v70._prepare(oos_frame, "state_blend", GATE, initial, retry)
                        val_stats, _ = v70._simulate(val_prepared, ("current",) * 4)
                        oos_stats, _ = v70._simulate(oos_prepared, ("current",) * 4)
                        rows.append({
                            "gate": GATE,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            "state_length": length,
                            "min_count": min_count,
                            "state_weight": weight,
                            "historical_global_p_up": global_rate,
                            **{f"validation_{key}": value for key, value in val_stats.items()},
                            **{f"oos_{key}": value for key, value in oos_stats.items()},
                        })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(40.0)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = f"v76_L{int(chosen['state_length'])}_n{int(chosen['min_count'])}_w{float(chosen['state_weight']):.2f}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}"

    maps, _ = _fit_state_prob(historical, int(chosen["state_length"]), int(chosen["min_count"]))
    oos_state = _score_state_prob(oos, pd.concat([historical, validation, oos], ignore_index=True), int(chosen["state_length"]), maps)
    oos_frame = _as_model_frame(_blend(oos_state, float(chosen["state_weight"])))
    prepared = v70._prepare(oos_frame, "state_blend", GATE, float(chosen["initial_threshold"]), float(chosen["retry_threshold"]))
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v76.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["state_length"].eq(chosen["state_length"])
        & frontier["min_count"].eq(chosen["min_count"])
        & frontier["state_weight"].eq(chosen["state_weight"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_state_direction_feasibility_v76.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V76.md").write_text("\n".join([
        "# 严格10m状态条件方向融合 V76",
        "",
        "将模型的10m方向概率与只由历史已结算标签计算的状态条件概率融合，再按融合概率选方向和BTC/ETH候选；执行仍为单线程、最多5笔。",
        "",
        f"validation 选择策略：`{chosen_name}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_state_direction_feasibility_v76.csv；逐战役OOS审计在 signal_audit_selected_v76.csv。",
    ]) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v76.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation only",
        "selected_policy": chosen_name,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failed_campaigns"]),
        "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
