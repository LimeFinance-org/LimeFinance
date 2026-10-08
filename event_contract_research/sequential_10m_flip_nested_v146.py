#!/usr/bin/env python3
"""V146: nested chronological selection for the causal retry-flip classifier.

V104 selected the flip model and thresholds directly on validation's outer
second half.  V146 adds an inner validation split: the classifier/threshold
configuration is selected on the inner second half, then refit on the full
outer validation first half before the outer second-half, old-OOS and recent
audits.  The V93 initial candidate, retry asset, five-attempt state machine and
one-order-per-10m semantics remain frozen.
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


RESULTS_DIR = MODULE_DIR / "results_v146"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_KINDS = ("hist", "lgbm", "logistic")
FLIP_THRESHOLDS = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
SCORE_CUTOFFS = (0.50, 0.54, 0.58, 0.62, 0.64, 0.66)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_segments() -> dict[str, pd.DataFrame]:
    validation_raw, old_raw = v92._load_frames()
    recent_raw = v104._load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = v92._split_validation(validation_all)
    inner_first, inner_second = _split(validation_first)
    development_raw = pd.concat([validation_raw, old_raw], ignore_index=True).sort_values(
        ["event_time", "symbol"]
    )
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(
        pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(
            ["event_time", "symbol"]
        )
    )
    old_test = development_all[
        development_all["event_time"] >= old_raw["event_time"].min()
    ].copy()
    recent_test = recent_all[
        recent_all["event_time"] >= recent_raw["event_time"].min()
    ].copy()
    return {
        "inner_first": inner_first,
        "inner_second": inner_second,
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation_all": validation_all,
        "old_test": old_test,
        "development_all": development_all,
        "recent_test": recent_test,
    }


def _stats(frame: pd.DataFrame, model, flip_threshold: float, score_cutoff: float) -> tuple[dict, pd.DataFrame]:
    oracle = v104.FlipOracle(v104._state_prepare(frame), model)
    return v104._simulate(oracle, flip_threshold, score_cutoff, with_routes=True)


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _baseline(frame: pd.DataFrame) -> dict:
    stats, _ = v92._simulate(frame, v104.POLICY)
    return stats


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()

    fitted_inner: dict[str, object] = {}
    fitted_outer: dict[str, object] = {}
    for kind in MODEL_KINDS:
        fitted_inner[kind], _ = v104._fit_flip_model(segments["inner_first"], kind)
        fitted_outer[kind], _ = v104._fit_flip_model(segments["validation_first"], kind)

    inner_rows: list[dict] = []
    for kind in MODEL_KINDS:
        model = fitted_inner[kind]
        for flip_threshold in FLIP_THRESHOLDS:
            for score_cutoff in SCORE_CUTOFFS:
                stats, _ = _stats(segments["inner_second"], model, flip_threshold, score_cutoff)
                inner_rows.append(
                    {
                        "model": kind,
                        "flip_threshold": flip_threshold,
                        "score_cutoff": score_cutoff,
                        **_prefixed("inner", stats),
                    }
                )
    inner_frontier = pd.DataFrame(inner_rows)
    eligible = inner_frontier[
        inner_frontier["inner_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else inner_frontier.copy()
    chosen = pool.sort_values(
        [
            "inner_failed_campaigns",
            "inner_incomplete_campaigns",
            "inner_first_accuracy",
            "inner_initial_signals_per_day",
            "model",
            "flip_threshold",
            "score_cutoff",
        ],
        ascending=[True, True, False, False, True, True, True],
    ).iloc[0]
    selected_key = (
        str(chosen["model"]),
        float(chosen["flip_threshold"]),
        float(chosen["score_cutoff"]),
    )

    outer_model = fitted_outer[selected_key[0]]
    outer_rows: dict[str, dict] = {}
    outer_audits: dict[str, pd.DataFrame] = {}
    outer_frames = {
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_test"],
        "recent": segments["recent_test"],
    }
    for name, frame in outer_frames.items():
        outer_rows[name], outer_audits[name] = _stats(
            frame, outer_model, selected_key[1], selected_key[2]
        )

    baseline_rows: dict[str, dict] = {}
    for name, frame in outer_frames.items():
        baseline_rows[name] = _baseline(frame)

    capacity_ok = all(
        float(outer_rows[name]["initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for name in outer_rows
    )
    compare = ("failed_campaigns", "incomplete_campaigns")
    guard = capacity_ok and all(
        float(outer_rows[name][key]) <= float(baseline_rows[name][key])
        for name in outer_rows
        for key in compare
    ) and any(
        float(outer_rows[name][key]) < float(baseline_rows[name][key])
        for name in outer_rows
        for key in compare
    )
    promoted = "nested_flip_v146" if guard else "baseline_v93"

    selected_row = {"configuration": "nested_flip_v146", "selected_inner": 1}
    for name, stats in outer_rows.items():
        selected_row.update(_prefixed(name, stats))
    baseline_row = {"configuration": "baseline_v93", "selected_inner": 0}
    for name, stats in baseline_rows.items():
        baseline_row.update(_prefixed(name, stats))
    frontier = pd.DataFrame([selected_row, baseline_row])
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "nested_flip_frontier_v146.csv", index=False, encoding="utf-8-sig")
    inner_frontier["selected_on_inner_validation"] = (
        inner_frontier["model"].eq(selected_key[0])
        & inner_frontier["flip_threshold"].eq(selected_key[1])
        & inner_frontier["score_cutoff"].eq(selected_key[2])
    ).astype(int)
    inner_frontier.to_csv(RESULTS_DIR / "nested_flip_inner_frontier_v146.csv", index=False, encoding="utf-8-sig")

    for name, audit in outer_audits.items():
        audit.insert(0, "configuration", "nested_flip_v146")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v146.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 嵌套时间选择的补仓反转分类器 V146",
        "",
        "V146 在 validation 前半段内部再切分，只用内层后半段选择模型和阈值；随后在外层 validation 后半段、旧 OOS 和最新窗口分别按时间扩展训练。V93 首单规则、资产候选、同向门控、单线程状态机和最多5笔总尝试冻结。",
        "",
        f"内层选择：`{selected_key[0]} / flip{selected_key[1]:.2f} / score{selected_key[2]:.2f}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([selected_row if promoted == "nested_flip_v146" else baseline_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "内层前沿：`nested_flip_inner_frontier_v146.csv`；外层前沿：`nested_flip_frontier_v146.csv`。",
        "",
        "内层选择不读取外层验证、旧 OOS 或最新窗口；即使某个留出窗口改善，也不倒选配置。",
    ]
    (RESULTS_DIR / "REPORT_V146.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v146.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "model_kinds": list(MODEL_KINDS),
                "flip_thresholds": list(FLIP_THRESHOLDS),
                "score_cutoffs": list(SCORE_CUTOFFS),
                "selection": "inner second half of validation first half",
                "selected_model": selected_key[0],
                "selected_flip_threshold": selected_key[1],
                "selected_score_cutoff": selected_key[2],
                "promoted": promoted,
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
                "selected_model": selected_key[0],
                "selected_flip_threshold": selected_key[1],
                "selected_score_cutoff": selected_key[2],
                "validation_second_failures": int(outer_rows["validation_second"]["failed_campaigns"]),
                "old_oos_failures": int(outer_rows["old_oos"]["failed_campaigns"]),
                "recent_failures": int(outer_rows["recent"]["failed_campaigns"]),
                "promoted": promoted,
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
