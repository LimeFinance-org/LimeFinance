#!/usr/bin/env python3
"""V200: strict full-feature correctness meta-rank for V189.

V196 used a compact residual model.  V200 tests one fixed, higher-capacity
alternative using the complete predeclared causal feature vector from the
10m feature builder.  It still predicts correctness of the frozen V189 base
direction, changes only the initial same-slot BTC/ETH ranking, and is trained
strictly on earlier segments.  There is no threshold/model/weight scan: the
single full-feature candidate is compared with the exact V189 control on
chronological holdouts.

This is an audit of whether the missing signal is simply outside the compact
feature set; it is not promoted unless all outer capacity and failure guards
pass.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v196_meta_correct_rank as v196  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v200"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MAX_ATTEMPTS = 5
SELECTION_SEGMENT = "validation_first_late"
HOLDOUTS = ("validation_second", "old_oos", "recent")

BASE_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
)
META_FEATURES = tuple(dict.fromkeys([*BASE_FEATURES, *v21.FEATURE_COLUMNS, "symbol_is_eth"]))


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


def _attach(frame: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output["symbol_is_eth"] = output["symbol"].eq("ETHUSDT").astype(float)
    source_names = [name for name in v21.FEATURE_COLUMNS if name not in output.columns]
    raw = events[["event_time", "symbol", *source_names]].copy()
    raw["event_time"] = pd.to_datetime(raw["event_time"], utc=True)
    output = output.merge(raw, on=["event_time", "symbol"], how="left", validate="one_to_one")
    missing = [name for name in META_FEATURES if name not in output.columns]
    if missing:
        raise RuntimeError(f"full meta features missing: {missing[:10]}")
    output["meta_target_correct"] = (
        output["predicted_label__blend_candidate"].astype(int)
        == output["label"].astype(int)
    ).astype(int)
    return output


def _model():
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median", add_indicator=True)),
            (
                "classifier",
                LGBMClassifier(
                    objective="binary",
                    n_estimators=180,
                    learning_rate=0.03,
                    num_leaves=15,
                    max_depth=-1,
                    min_child_samples=100,
                    subsample=0.9,
                    colsample_bytree=0.80,
                    reg_alpha=0.25,
                    reg_lambda=6.0,
                    random_state=200,
                    n_jobs=1,
                    verbosity=-1,
                ),
            ),
        ]
    )


def _fit_predict(train_frames: list[pd.DataFrame], evaluation: pd.DataFrame) -> pd.DataFrame:
    target_start = pd.Timestamp(evaluation["event_time"].min())
    train = pd.concat(train_frames, ignore_index=True).copy()
    train["event_time"] = pd.to_datetime(train["event_time"], utc=True)
    train = train[train["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= target_start].copy()
    if train.empty or train["meta_target_correct"].nunique() < 2:
        raise RuntimeError("full meta training set is empty or one-class")
    model = _model()
    model.fit(train[list(META_FEATURES)], train["meta_target_correct"].astype(int))
    output = evaluation.copy()
    output["meta_p_correct"] = model.predict_proba(output[list(META_FEATURES)])[:, 1]
    return output


def _simulate(frame: pd.DataFrame, use_meta: bool) -> dict:
    config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    if not use_meta:
        stats, _ = v189._simulate(frame, config, 0.06)
        return stats
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: v196._ranked_prepare(current, 1.0)
    try:
        stats, _ = v189._simulate(frame, config, 0.06)
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _frames()
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    missing = [name for name in v21.FEATURE_COLUMNS if name not in events.columns]
    if missing:
        raise RuntimeError(f"causal source features missing: {missing[:10]}")
    attached = {name: _attach(frame, events) for name, frame in frames.items()}
    train_before = {
        "validation_first_late": [attached["validation_first_early"]],
        "validation_second": [attached["validation_first_early"], attached["validation_first_late"]],
        "old_oos": [attached["validation_first_early"], attached["validation_first_late"], attached["validation_second"]],
        "recent": [attached["validation_first_early"], attached["validation_first_late"], attached["validation_second"], attached["old_oos"]],
    }

    scored: dict[str, pd.DataFrame] = {}
    for target, train_frames in train_before.items():
        scored[target] = _fit_predict(train_frames, attached[target])
        print(
            json.dumps(
                {
                    "status": "full_meta_fit",
                    "target": target,
                    "train_rows": int(sum(len(item) for item in train_frames)),
                    "evaluation_rows": int(len(scored[target])),
                    "train_correct_rate": float(pd.concat(train_frames)["meta_target_correct"].mean()),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    inner_meta = _simulate(scored[SELECTION_SEGMENT], True)
    inner_base = _simulate(frames[SELECTION_SEGMENT], False)
    inner = pd.DataFrame(
        [
            {"candidate": "full_meta_rank", "use_meta": 1, **_prefix("stats", inner_meta)},
            {"candidate": "baseline_v189", "use_meta": 0, **_prefix("stats", inner_base)},
        ]
    )
    # The full model is a predeclared single hypothesis.  It is selected only
    # if it is no worse on the chronological development segment; otherwise
    # the exact control is carried forward.
    selected_name = "full_meta_rank" if (
        inner_meta["failed_campaigns"] <= inner_base["failed_campaigns"]
        and inner_meta["incomplete_campaigns"] <= inner_base["incomplete_campaigns"]
        and inner_meta["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
    ) else "baseline_v189"
    use_meta = selected_name == "full_meta_rank"

    rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(scored[holdout], use_meta) if use_meta else _simulate(frames[holdout], False)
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
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v200.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v200.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "feature_count": len(META_FEATURES),
        "model": "fixed_lgbm_correctness_meta",
        "training_is_strictly_prior": True,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v200.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = [
        "# 严格10m完整特征正确性元模型排序探针 V200",
        "",
        "V200使用完整的预先定义10m已完成K线特征训练基准方向正确性元模型；不改变V189初始资格、方向、补仓路由、单槽一单或最多5次总尝试。只在同槽已合格BTC/ETH之间排序，训练严格早于评估窗口。",
        f"留出选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"五笔全错外层硬门槛：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择前沿见 `nested_selection_frontier_v200.csv`；外层比较见 `nested_outer_comparison_v200.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V200.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
