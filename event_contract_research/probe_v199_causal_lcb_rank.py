#!/usr/bin/env python3
"""V199: conservative causal lower-confidence-bound asset ranking.

This is a model-free robustness probe after V196--V198 found no stable
increment from learned ranking.  For each already-qualified V189 candidate,
estimate historical correctness by fixed symbol/direction/confidence bins and
rank with a one-sided Wilson lower confidence bound.  Groups with too little
history back off to symbol/direction and then the pooled prior.

No threshold, direction, signal slot, retry route, or attempt limit changes.
The estimates for each holdout use only earlier complete rows.  The only
non-control candidate is the fixed lower-bound rank; it is not tuned to the
failure timestamps.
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

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v196_meta_correct_rank as v196  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v199"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MAX_ATTEMPTS = 5
SELECTION_SEGMENT = "validation_first_late"
HOLDOUTS = ("validation_second", "old_oos", "recent")

# Fixed broad bins, declared before any holdout result is inspected.
SCORE_EDGES = (0.54, 0.56, 0.58, 0.60)
MIN_BIN_HISTORY = 50
MIN_ASSET_DIRECTION_HISTORY = 200
WILSON_Z = 1.645  # one-sided 90% lower bound


def _frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


def _bin(values: pd.Series) -> np.ndarray:
    return np.digitize(values.astype(float).to_numpy(), np.asarray(SCORE_EDGES), right=False)


def _wilson_lower(successes: np.ndarray, counts: np.ndarray) -> np.ndarray:
    counts = np.asarray(counts, dtype=float)
    successes = np.asarray(successes, dtype=float)
    phat = successes / np.maximum(counts, 1.0)
    z2 = WILSON_Z * WILSON_Z
    denom = 1.0 + z2 / np.maximum(counts, 1.0)
    center = phat + z2 / (2.0 * np.maximum(counts, 1.0))
    spread = WILSON_Z * np.sqrt(
        phat * (1.0 - phat) / np.maximum(counts, 1.0)
        + z2 / (4.0 * np.maximum(counts, 1.0) ** 2)
    )
    return (center - spread) / denom


def _lcb_predict(train_frames: list[pd.DataFrame], evaluation: pd.DataFrame) -> pd.DataFrame:
    target_start = pd.Timestamp(evaluation["event_time"].min())
    train = pd.concat(train_frames, ignore_index=True).copy()
    train["event_time"] = pd.to_datetime(train["event_time"], utc=True)
    train = train[
        train["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= target_start
    ].copy()
    train["correct"] = (
        train["predicted_label__blend_candidate"].astype(int)
        == train["label"].astype(int)
    ).astype(int)
    train["score_bin"] = _bin(train["p_correct__blend_candidate"])
    train["direction"] = train["predicted_label__blend_candidate"].astype(int)

    global_success = float(train["correct"].sum())
    global_count = float(len(train))
    global_lcb = float(_wilson_lower(np.asarray([global_success]), np.asarray([global_count]))[0])

    fine = (
        train.groupby(["symbol", "direction", "score_bin"], sort=False)["correct"]
        .agg(["sum", "count"])
        .reset_index()
    )
    coarse = (
        train.groupby(["symbol", "direction"], sort=False)["correct"]
        .agg(["sum", "count"])
        .reset_index()
    )
    fine["lcb"] = _wilson_lower(fine["sum"].to_numpy(), fine["count"].to_numpy())
    coarse["lcb"] = _wilson_lower(coarse["sum"].to_numpy(), coarse["count"].to_numpy())
    fine_map = {
        (str(row.symbol), int(row.direction), int(row.score_bin)): (int(row.count), float(row.lcb))
        for row in fine.itertuples(index=False)
    }
    coarse_map = {
        (str(row.symbol), int(row.direction)): (int(row.count), float(row.lcb))
        for row in coarse.itertuples(index=False)
    }

    result = evaluation.copy()
    result["score_bin"] = _bin(result["p_correct__blend_candidate"])
    values: list[float] = []
    source: list[str] = []
    for row in result.itertuples(index=False):
        key = (str(row.symbol), int(row.predicted_label__blend_candidate), int(row.score_bin))
        fine_value = fine_map.get(key)
        if fine_value is not None and fine_value[0] >= MIN_BIN_HISTORY:
            values.append(fine_value[1])
            source.append("symbol_direction_score_bin")
            continue
        coarse_value = coarse_map.get((str(row.symbol), int(row.predicted_label__blend_candidate)))
        if coarse_value is not None and coarse_value[0] >= MIN_ASSET_DIRECTION_HISTORY:
            values.append(coarse_value[1])
            source.append("symbol_direction")
            continue
        values.append(global_lcb)
        source.append("pooled")
    result["meta_p_correct"] = np.asarray(values, dtype=float)
    result["lcb_source"] = source
    return result


def _simulate(frame: pd.DataFrame, use_lcb: bool) -> dict:
    if not use_lcb:
        stats, _ = v189._simulate(
            frame,
            next(item for item in v189.CONFIGS if item["name"] == "any_after2"),
            0.06,
        )
        return stats
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: v196._ranked_prepare(current, 1.0)
    try:
        stats, _ = v189._simulate(
            frame,
            next(item for item in v189.CONFIGS if item["name"] == "any_after2"),
            0.06,
        )
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _frames()
    train_before = {
        "validation_first_late": [frames["validation_first_early"]],
        "validation_second": [frames["validation_first_early"], frames["validation_first_late"]],
        "old_oos": [frames["validation_first_early"], frames["validation_first_late"], frames["validation_second"]],
        "recent": [frames["validation_first_early"], frames["validation_first_late"], frames["validation_second"], frames["old_oos"]],
    }
    scored: dict[str, pd.DataFrame] = {}
    for target, train_frames in train_before.items():
        scored[target] = _lcb_predict(train_frames, frames[target])
        print(
            json.dumps(
                {
                    "status": "lcb_fit",
                    "target": target,
                    "train_rows": int(sum(len(item) for item in train_frames)),
                    "evaluation_rows": int(len(scored[target])),
                    "source_counts": scored[target]["lcb_source"].value_counts().to_dict(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    inner_rows = []
    for use_lcb in (False, True):
        stats = _simulate(scored[SELECTION_SEGMENT] if use_lcb else frames[SELECTION_SEGMENT], use_lcb)
        inner_rows.append(
            {
                "candidate": "lcb_rank" if use_lcb else "baseline_v189",
                "use_lcb": int(use_lcb),
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    use_lcb = bool(int(selected["use_lcb"]))

    rows = []
    for holdout in HOLDOUTS:
        candidate = _simulate(scored[holdout], use_lcb)
        baseline = _simulate(frames[holdout], False)
        rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
            }
        )
    outer = pd.DataFrame(rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())
    inner["selected_on_late_validation"] = inner["candidate"].eq(selected_name).astype(int)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v199.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v199.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "training_is_strictly_prior": True,
        "score_edges": list(SCORE_EDGES),
        "min_bin_history": MIN_BIN_HISTORY,
        "min_asset_direction_history": MIN_ASSET_DIRECTION_HISTORY,
        "wilson_z": WILSON_Z,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v199.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = [
        "# 严格10m因果统计下置信界排序探针 V199",
        "",
        "V199不再训练高维方向模型，而是用严格滞后的symbol/direction/固定p_correct分档正确率的Wilson单侧90%下置信界排序。初始资格、V189补仓路由、单槽一单和最多5次总尝试全部冻结。",
        f"留出选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"五笔全错外层硬门槛：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择前沿见 `nested_selection_frontier_v199.csv`；外层比较见 `nested_outer_comparison_v199.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V199.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189",
                "outer": outer.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
