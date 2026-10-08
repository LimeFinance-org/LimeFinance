#!/usr/bin/env python3
"""V170 probe: causal online choice between 14-day and 7-day forecasts.

This is a deliberately small, predeclared probe.  At each 10m decision time,
for each symbol independently, it compares the already-settled directional
accuracy of the frozen 14-day model and a 7-day-window model over the last
one day (144 ten-minute observations).  The 7-day forecast is used only when
there are at least 24 settled observations and its trailing accuracy is
strictly higher; otherwise the 14-day forecast is retained.

No future labels are used: a forecast at time t is only admitted to the
history at t+10m.  The selected forecasts are then passed through the frozen
V167 single-order/five-attempt controller.  This file is an out-of-sample
probe, not an automatic promotion.
"""

from __future__ import annotations

import sys
import warnings
from collections import deque
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v170"
P7_PATHS = {
    "histgb": MODULE_DIR / "results_v169_predictions_hist_7d.csv",
    "lgbm": MODULE_DIR / "results_v169_predictions_lgbm_7d.csv",
}
WINDOW_SLOTS = 144  # one UTC day at 10m cadence
MIN_SETTLED = 24
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result["event_time"] = pd.to_datetime(result["event_time"], utc=True)
    return result


def _load_base_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation = _utc(validation)
    old = _utc(old)
    recent = _utc(recent)
    first, second = v92._split_validation(validation)
    return {
        "validation_first": first.reset_index(drop=True),
        "validation_second": second.reset_index(drop=True),
        "old_oos": old.reset_index(drop=True),
        "recent": recent.reset_index(drop=True),
    }


def _attach_p7(frame: pd.DataFrame, p7: pd.DataFrame) -> pd.DataFrame:
    key = ["event_time", "symbol"]
    extra = p7[
        key + ["p_up", "p_correct", "predicted_label"]
    ].rename(
        columns={
            "p_up": "p7_p_up",
            "p_correct": "p7_p_correct",
            "predicted_label": "p7_predicted_label",
        }
    )
    result = frame.merge(extra, on=key, how="left", validate="one_to_one")
    for target, fallback in (
        ("p7_p_up", "p_up__blend_candidate"),
        ("p7_p_correct", "p_correct__blend_candidate"),
        ("p7_predicted_label", "predicted_label__blend_candidate"),
    ):
        result[target] = result[target].fillna(result[fallback])
    return result


def _online_select(
    segments: dict[str, pd.DataFrame],
    p7: pd.DataFrame,
) -> dict[str, pd.DataFrame]:
    pieces: list[pd.DataFrame] = []
    for name in SEGMENTS:
        part = _attach_p7(segments[name], p7)
        part["segment"] = name
        pieces.append(part)
    combined = pd.concat(pieces, ignore_index=True)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)

    histories: dict[str, dict[str, deque[int]]] = {}
    for symbol in combined["symbol"].astype(str).unique():
        histories[symbol] = {
            "p14": deque(maxlen=WINDOW_SLOTS),
            "p7": deque(maxlen=WINDOW_SLOTS),
        }

    all_times = combined["event_time"].drop_duplicates().sort_values().tolist()
    pending = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    pending_times = pending["event_time"].to_numpy()
    pointer = 0
    selected_model: np.ndarray = np.empty(len(combined), dtype=object)

    for timestamp in all_times:
        cutoff = pd.Timestamp(timestamp) - pd.Timedelta(minutes=10)
        while pointer < len(pending) and pd.Timestamp(pending_times[pointer]) <= cutoff:
            row = pending.iloc[pointer]
            symbol = str(row["symbol"])
            histories[symbol]["p14"].append(
                int(int(row["predicted_label__blend_candidate"]) == int(row["label"]))
            )
            histories[symbol]["p7"].append(
                int(int(row["p7_predicted_label"]) == int(row["label"]))
            )
            pointer += 1

        current = combined.index[combined["event_time"].eq(timestamp)]
        for index in current:
            row = combined.loc[index]
            symbol = str(row["symbol"])
            history = histories[symbol]
            use_p7 = False
            if len(history["p14"]) >= MIN_SETTLED:
                p14_accuracy = float(np.mean(history["p14"]))
                p7_accuracy = float(np.mean(history["p7"]))
                use_p7 = p7_accuracy > p14_accuracy
            selected_model[index] = "7d" if use_p7 else "14d"

            if use_p7:
                combined.at[index, "p_up__blend_candidate"] = float(row["p7_p_up"])
                combined.at[index, "p_correct__blend_candidate"] = float(
                    row["p7_p_correct"]
                )
                combined.at[index, "predicted_label__blend_candidate"] = int(
                    row["p7_predicted_label"]
                )

    combined["online_model"] = selected_model
    return {
        name: combined[combined["segment"].eq(name)]
        .drop(columns=["segment"])
        .sort_values(["event_time", "symbol"])
        .reset_index(drop=True)
        for name in SEGMENTS
    }


def _run(frames: dict[str, pd.DataFrame]) -> dict[str, dict]:
    return {
        name: v167._simulate_candidate(frames[name])[0]
        for name in SEGMENTS
    }


def _summary_row(name: str, stats: dict[str, dict], baseline: dict[str, dict]) -> dict:
    row: dict[str, object] = {"configuration": name}
    for segment in SEGMENTS:
        current = stats[segment]
        frozen = baseline[segment]
        row[f"{segment}_signals_per_day"] = current["initial_signals_per_day"]
        row[f"{segment}_failed_campaigns"] = current["failed_campaigns"]
        row[f"{segment}_incomplete_campaigns"] = current["incomplete_campaigns"]
        row[f"{segment}_first_accuracy"] = current["first_accuracy"]
        row[f"{segment}_recovery_accuracy"] = current["recovery_accuracy"]
        row[f"{segment}_delta_failures"] = (
            current["failed_campaigns"] - frozen["failed_campaigns"]
        )
    return row


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = _load_base_segments()
    baseline = _run(base)
    rows: list[dict] = []

    for model_name, path in P7_PATHS.items():
        p7 = pd.read_csv(path, parse_dates=["event_time"])
        p7 = _utc(p7)
        frames = _online_select(base, p7)
        stats = _run(frames)
        row = _summary_row(f"online_{model_name}_7d_vs_14d", stats, baseline)
        row["selected_7d_rows"] = int(
            sum(int(frame["online_model"].eq("7d").sum()) for frame in frames.values())
        )
        rows.append(row)

        for segment, frame in frames.items():
            frame.to_csv(
                RESULTS_DIR / f"selected_frame_{model_name}_{segment}_v170.csv",
                index=False,
                encoding="utf-8-sig",
            )

    frontier = pd.DataFrame(rows)
    frontier.to_csv(
        RESULTS_DIR / "online_window_selector_frontier_v170.csv",
        index=False,
        encoding="utf-8-sig",
    )
    baseline_row = _summary_row("v167_frozen_baseline", baseline, baseline)
    baseline_row["selected_7d_rows"] = 0
    report = [
        "# 因果在线窗口选择器探针 V170",
        "",
        "固定规则：每个资产只使用已经结算的最近144个10m样本；至少24个样本后，只有7天窗口模型的方向准确率严格高于14天窗口模型时才切换到7天模型，否则继续使用14天模型。预测在事件时间后10分钟才进入历史，未使用未来标签。",
        "下游仍是V167：每个10m槽位最多一单、上一单结算后才补仓、最多5次总尝试。",
        "",
        pd.DataFrame([baseline_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "结论：该探针只作因果压力测试；不能因为某一段改善就升级规则，必须同时满足四段容量、失败数不增加并有稳定严格改善。",
    ]
    (RESULTS_DIR / "REPORT_V170.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
