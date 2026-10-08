#!/usr/bin/env python3
"""V147: two-fold rolling selection for the causal retry-flip classifier.

This is a stricter follow-up to V146.  It selects a small V104 classifier
frontier on two chronological folds inside validation's first half, requiring
both folds to retain the 40/day capacity floor.  The selected configuration is
then refit on the complete validation first half and audited on the untouched
outer validation second half, old OOS, and recent extension.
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


RESULTS_DIR = MODULE_DIR / "results_v147"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_KINDS = ("hist", "lgbm", "logistic")
FLIP_THRESHOLDS = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
SCORE_CUTOFFS = (0.50, 0.54, 0.58, 0.62, 0.64, 0.66)


def _split_three(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut1 = times[len(times) // 3]
    cut2 = times[(2 * len(times)) // 3]
    return (
        frame[frame["event_time"] < cut1].reset_index(drop=True),
        frame[(frame["event_time"] >= cut1) & (frame["event_time"] < cut2)].reset_index(drop=True),
        frame[frame["event_time"] >= cut2].reset_index(drop=True),
    )


def _load_segments() -> dict[str, pd.DataFrame]:
    validation_raw, old_raw = v92._load_frames()
    recent_raw = v104._load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = v92._split_validation(validation_all)
    fold_train_1, fold_test_1, fold_test_2 = _split_three(validation_first)
    development_raw = pd.concat([validation_raw, old_raw], ignore_index=True).sort_values(
        ["event_time", "symbol"]
    )
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(
        pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(
            ["event_time", "symbol"]
        )
    )
    old_test = development_all[development_all["event_time"] >= old_raw["event_time"].min()].copy()
    recent_test = recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy()
    return {
        "fold_train_1": fold_train_1,
        "fold_test_1": fold_test_1,
        "fold_train_2": pd.concat([fold_train_1, fold_test_1], ignore_index=True),
        "fold_test_2": fold_test_2,
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_test": old_test,
        "development_all": development_all,
        "recent_test": recent_test,
    }


def _stats(frame: pd.DataFrame, model, flip_threshold: float, score_cutoff: float) -> tuple[dict, pd.DataFrame]:
    oracle = v104.FlipOracle(v104._state_prepare(frame), model)
    return v104._simulate(oracle, flip_threshold, score_cutoff, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _baseline(frame: pd.DataFrame) -> dict:
    return v92._simulate(frame, v104.POLICY)[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    models: dict[tuple[str, str], object] = {}
    for kind in MODEL_KINDS:
        models[("fold1", kind)], _ = v104._fit_flip_model(segments["fold_train_1"], kind)
        models[("fold2", kind)], _ = v104._fit_flip_model(segments["fold_train_2"], kind)
        models[("outer", kind)], _ = v104._fit_flip_model(segments["validation_first"], kind)

    rows: list[dict] = []
    for kind in MODEL_KINDS:
        for flip_threshold in FLIP_THRESHOLDS:
            for score_cutoff in SCORE_CUTOFFS:
                stats_1, _ = _stats(
                    segments["fold_test_1"], models[("fold1", kind)], flip_threshold, score_cutoff
                )
                stats_2, _ = _stats(
                    segments["fold_test_2"], models[("fold2", kind)], flip_threshold, score_cutoff
                )
                rows.append(
                    {
                        "model": kind,
                        "flip_threshold": flip_threshold,
                        "score_cutoff": score_cutoff,
                        **_prefix("fold1", stats_1),
                        **_prefix("fold2", stats_2),
                        "worst_fold_failures": max(
                            stats_1["failed_campaigns"], stats_2["failed_campaigns"]
                        ),
                        "sum_fold_failures": stats_1["failed_campaigns"] + stats_2["failed_campaigns"],
                    }
                )
    rolling_frontier = pd.DataFrame(rows)
    eligible = rolling_frontier[
        rolling_frontier["fold1_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & rolling_frontier["fold2_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else rolling_frontier.copy()
    chosen = pool.sort_values(
        [
            "worst_fold_failures",
            "sum_fold_failures",
            "fold1_incomplete_campaigns",
            "fold2_incomplete_campaigns",
            "fold1_first_accuracy",
            "fold2_first_accuracy",
            "fold1_initial_signals_per_day",
            "model",
            "flip_threshold",
            "score_cutoff",
        ],
        ascending=[True, True, True, True, False, False, False, True, True, True],
    ).iloc[0]
    selected_key = (
        str(chosen["model"]),
        float(chosen["flip_threshold"]),
        float(chosen["score_cutoff"]),
    )

    outer_model = models[("outer", selected_key[0])]
    outer_frames = {
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_test"],
        "recent": segments["recent_test"],
    }
    outer_rows: dict[str, dict] = {}
    audits: dict[str, pd.DataFrame] = {}
    for name, frame in outer_frames.items():
        outer_rows[name], audits[name] = _stats(
            frame, outer_model, selected_key[1], selected_key[2]
        )
    baseline_rows = {name: _baseline(frame) for name, frame in outer_frames.items()}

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
    promoted = "rolling_flip_v147" if guard else "baseline_v93"

    selected_row = {"configuration": "rolling_flip_v147", "selected_inner": 1}
    baseline_row = {"configuration": "baseline_v93", "selected_inner": 0}
    for name, stats in outer_rows.items():
        selected_row.update(_prefix(name, stats))
        baseline_row.update(_prefix(name, baseline_rows[name]))
    frontier = pd.DataFrame([selected_row, baseline_row])
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "rolling_flip_frontier_v147.csv", index=False, encoding="utf-8-sig")
    rolling_frontier["selected_on_rolling_validation"] = (
        rolling_frontier["model"].eq(selected_key[0])
        & rolling_frontier["flip_threshold"].eq(selected_key[1])
        & rolling_frontier["score_cutoff"].eq(selected_key[2])
    ).astype(int)
    rolling_frontier.to_csv(RESULTS_DIR / "rolling_flip_inner_frontier_v147.csv", index=False, encoding="utf-8-sig")
    for name, audit in audits.items():
        audit.insert(0, "configuration", "rolling_flip_v147")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v147.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 两折滚动选择的补仓反转分类器 V147",
        "",
        "V147 在 validation 前半段建立两个只向前扩展的训练/测试折，要求两个折均达到40/天后才参加选择；外层验证后半段、旧 OOS 和最新窗口完全留出。V93首单与五笔状态机冻结。",
        "",
        f"两折选择：`{selected_key[0]} / flip{selected_key[1]:.2f} / score{selected_key[2]:.2f}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([selected_row if promoted == "rolling_flip_v147" else baseline_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "滚动内层前沿：`rolling_flip_inner_frontier_v147.csv`；外层前沿：`rolling_flip_frontier_v147.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V147.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v147.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "model_kinds": list(MODEL_KINDS),
                "flip_thresholds": list(FLIP_THRESHOLDS),
                "score_cutoffs": list(SCORE_CUTOFFS),
                "selection": "two rolling folds inside validation first half",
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
