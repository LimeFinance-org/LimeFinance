#!/usr/bin/env python3
"""V95: scan causal training windows on the fresh recent extension.

The V93 threshold schedule is frozen.  Only the rolling training window and
HistGB/LGBM blend weight are compared.  The first half of the recent sample
is a small development view; the second half is reported separately as a
fresh holdout, and the full recent window is only an audit.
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

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v95"
WINDOWS = (3, 7, 14, 30, 60, None)
WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)
POLICY_NAME = "v92_eth_04_08_raise_btc_12_16_comp"


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _blend(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, window: int | None, weight: float) -> pd.DataFrame:
    hist = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, start, end, "hist", window)
    lgbm = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, start, end, "lgbm", window)
    keys = ["event_time", "symbol"]
    output = hist[keys + ["label", "future_return", "cross_return_diff_48", "p_up"]].merge(
        lgbm[keys + ["p_up"]], on=keys, suffixes=("_hist", "_lgbm"), validate="one_to_one"
    )
    p_up = float(weight) * output.pop("p_up_hist") + (1.0 - float(weight)) * output.pop("p_up_lgbm")
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    metadata = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    start = pd.Timestamp(metadata["start_time_utc"])
    end = pd.Timestamp(metadata["end_time_utc"])
    events = v94._build_events()
    policy = next(item for item in v92.POLICIES if item["name"] == POLICY_NAME)
    rows: list[dict] = []
    best_frames: dict[tuple[int | None, float], pd.DataFrame] = {}
    for window in WINDOWS:
        for weight in WEIGHTS:
            frame = _blend(events, start, end, window, weight)
            first, second = _split(frame)
            first_stats, _ = v92._simulate(first, policy)
            second_stats, _ = v92._simulate(second, policy)
            full_stats, _ = v92._simulate(frame, policy)
            rows.append(
                {
                    "window_days": window if window is not None else "expanding",
                    "hist_weight": weight,
                    "validation_first_half": first_stats,
                    "validation_second_half": second_stats,
                    "recent_full": full_stats,
                    "first_failed": first_stats["failed_campaigns"],
                    "second_failed": second_stats["failed_campaigns"],
                    "full_failed": full_stats["failed_campaigns"],
                    "full_initial_per_day": full_stats["initial_signals_per_day"],
                    "full_first_accuracy": full_stats["first_accuracy"],
                }
            )
            best_frames[(window, weight)] = frame
    frontier = pd.DataFrame(rows)
    frontier.to_csv(RESULTS_DIR / "recent_window_frontier_v95.csv", index=False, encoding="utf-8-sig")

    # Development-only ranking: require >=40/day in the first half if any
    # candidate qualifies; otherwise retain the closest-capacity candidates.
    eligible = frontier[frontier["validation_first_half"].map(lambda x: x["initial_signals_per_day"] >= 40.0)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    chosen = pool.sort_values(
        ["first_failed", "full_first_accuracy", "full_initial_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    key_window = None if chosen["window_days"] == "expanding" else int(chosen["window_days"])
    key = (key_window, float(chosen["hist_weight"]))
    _, audit = v92._simulate(best_frames[key], policy, with_routes=True)
    audit.insert(0, "policy", POLICY_NAME)
    audit.insert(1, "window_days", chosen["window_days"])
    audit.insert(2, "hist_weight", chosen["hist_weight"])
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v95.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V95 近期窗口因果训练扫描",
        "",
        "V93门槛和单线程5笔状态机保持冻结，只比较3/7/14/30/60天及expanding训练窗口和HistGB/LGBM权重。",
        "",
        f"近期开发段选择：window={chosen['window_days']}，HistGB权重={float(chosen['hist_weight']):.2f}。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`recent_window_frontier_v95.csv`；选择组合逐战役审计：`signal_audit_selected_v95.csv`。",
        "",
        "近期窗口很短，结果用于检验适应性，不替代六个月双验证和独立OOS结论。",
    ]
    (RESULTS_DIR / "REPORT_V95.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v95.json").write_text(
        json.dumps(
            {
                "recent_manifest": str(v94.RECENT_MANIFEST),
                "start_time_utc": start.isoformat(),
                "end_time_utc": end.isoformat(),
                "frozen_policy": policy,
                "windows_days": list(WINDOWS),
                "weights": list(WEIGHTS),
                "selected_window_days": chosen["window_days"],
                "selected_hist_weight": float(chosen["hist_weight"]),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "selected": chosen.to_dict()}, ensure_ascii=False, indent=2, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
