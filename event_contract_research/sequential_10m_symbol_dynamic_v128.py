#!/usr/bin/env python3
"""V128: pooled versus per-symbol causal rolling models.

V93's direction model is pooled across BTCUSDT and ETHUSDT.  Earlier work
tested some static grouped models, but did not isolate the structural choice
under the current 14-day walk-forward and V93 controller.  V128 fits the same
HistGB/LGBM estimators either separately for each asset or as one pooled model,
using identical features, windows, refit cadence, thresholds, gate, and
five-total-attempt semantics.

The variants are declared before the run: HistGB per-symbol, LGBM per-symbol,
and a 75/25 per-symbol blend.  Validation is split in time; old OOS and the
latest extension are holdout guards.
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
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v128"
HORIZON_MINUTES = 10
STEP_DAYS = 14
WINDOW_DAYS = 14
TARGET_INITIAL_PER_DAY = 40.0
SYMBOLS = ("BTCUSDT", "ETHUSDT")
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
VARIANTS = ("group_hist14", "group_lgbm14", "group_blend14")


def _base(frame: pd.DataFrame, p_up: str, p_correct: str, pred: str) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    output["p_up__blend_candidate"] = output[p_up].astype(float)
    output["p_correct__blend_candidate"] = output[p_correct].astype(float)
    output["predicted_label__blend_candidate"] = output[pred].astype(int)
    return output[
        [
            "event_time",
            "symbol",
            "label",
            "future_return",
            "cross_return_diff_48",
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_segments() -> tuple[dict[str, pd.DataFrame], pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp]:
    validation_components, old_components = v77._load()
    validation = _base(
        v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75),
        "p_up__blend_candidate",
        "p_correct__blend_candidate",
        "predicted_label__blend_candidate",
    )
    old_oos = _base(
        v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75),
        "p_up__blend_candidate",
        "p_correct__blend_candidate",
        "predicted_label__blend_candidate",
    )
    recent_raw = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    recent = _base(
        recent_raw,
        "p_up__blend_candidate",
        "p_correct__blend_candidate",
        "predicted_label__blend_candidate",
    )
    validation_start = validation["event_time"].min()
    old_start = old_oos["event_time"].min()
    old_end = old_oos["event_time"].max()
    recent_start = recent["event_time"].min()
    recent_end = recent["event_time"].max()
    validation_first, validation_second = v92._split_validation(validation)
    segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation": validation,
        "old_oos": old_oos,
        "recent": recent,
    }
    return segments, validation_start, old_start, old_end, recent_start, recent_end


def _build_events() -> pd.DataFrame:
    events = v94._build_events()
    return events[events["horizon_minutes"].eq(HORIZON_MINUTES)].copy()


def _predict_grouped(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, pd.DataFrame]:
    parts: dict[str, list[pd.DataFrame]] = {name: [] for name in VARIANTS}
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        label_end = events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES)
        evaluation = events[
            events["event_time"].ge(cursor) & label_end.le(block_end)
        ].copy()
        predictions: dict[str, dict[str, np.ndarray]] = {
            symbol: {} for symbol in SYMBOLS
        }
        for symbol in SYMBOLS:
            train = events[
                events["symbol"].eq(symbol)
                & events["event_time"].lt(cursor)
                & label_end.le(cursor)
                & events["event_time"].ge(cursor - pd.Timedelta(days=WINDOW_DAYS))
            ].copy()
            test = evaluation[evaluation["symbol"].eq(symbol)].copy()
            if train.empty or test.empty or train["label"].nunique() < 2:
                continue
            hist = v62._make_estimator("hist")
            lgbm = v62._make_estimator("lgbm")
            hist.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
            lgbm.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
            predictions[symbol]["p_hist"] = hist.predict_proba(test[v21.FEATURE_COLUMNS])[:, 1]
            predictions[symbol]["p_lgbm"] = lgbm.predict_proba(test[v21.FEATURE_COLUMNS])[:, 1]
            predictions[symbol]["index"] = test.index.to_numpy()

        if not evaluation.empty:
            output = evaluation[
                ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
            ].copy()
            output["p_hist"] = np.nan
            output["p_lgbm"] = np.nan
            for symbol in SYMBOLS:
                if "index" not in predictions[symbol]:
                    continue
                index = predictions[symbol]["index"]
                output.loc[index, "p_hist"] = predictions[symbol]["p_hist"]
                output.loc[index, "p_lgbm"] = predictions[symbol]["p_lgbm"]
            for name in VARIANTS:
                current = output.copy()
                if name == "group_hist14":
                    p_up = current["p_hist"]
                elif name == "group_lgbm14":
                    p_up = current["p_lgbm"]
                else:
                    p_up = 0.75 * current["p_hist"] + 0.25 * current["p_lgbm"]
                current["p_up__blend_candidate"] = p_up
                current["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
                current["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
                parts[name].append(current.dropna(subset=["p_up__blend_candidate"]))
        print(
            json.dumps(
                {
                    "status": "group_fit",
                    "cutoff": cursor.isoformat(),
                    "evaluation_rows": len(evaluation),
                    "train_window_days": WINDOW_DAYS,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        cursor = block_end
    return {
        name: pd.concat(values, ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
        for name, values in parts.items()
    }


def _segment_predictions(
    frame: pd.DataFrame,
    validation_start: pd.Timestamp,
    old_start: pd.Timestamp,
    old_end: pd.Timestamp,
    recent_start: pd.Timestamp,
    recent_end: pd.Timestamp,
) -> dict[str, pd.DataFrame]:
    validation = frame[
        frame["event_time"].ge(validation_start) & frame["event_time"].lt(old_start)
    ].reset_index(drop=True)
    first, second = v92._split_validation(validation)
    return {
        "validation_first": first,
        "validation_second": second,
        "validation": validation,
        "old_oos": frame[
            frame["event_time"].ge(old_start) & frame["event_time"].le(old_end)
        ].reset_index(drop=True),
        "recent": frame[
            frame["event_time"].ge(recent_start) & frame["event_time"].le(recent_end)
        ].reset_index(drop=True),
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    baseline_segments, validation_start, old_start, old_end, recent_start, recent_end = _load_segments()
    prediction_end = max(old_end, recent_end) + pd.Timedelta(minutes=1)
    events = _build_events()
    prediction_frames: dict[str, dict[str, pd.DataFrame]] = {}
    cache_by_variant = {name: RESULTS_DIR / f"predictions_{name}.csv" for name in VARIANTS}
    if all(path.exists() for path in cache_by_variant.values()):
        for name, path in cache_by_variant.items():
            frame = pd.read_csv(path, parse_dates=["event_time"])
            frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
            prediction_frames[name] = _segment_predictions(
                frame, validation_start, old_start, old_end, recent_start, recent_end
            )
    else:
        raw_predictions = _predict_grouped(events, validation_start, prediction_end)
        for name, frame in raw_predictions.items():
            frame.to_csv(cache_by_variant[name], index=False, encoding="utf-8-sig")
            prediction_frames[name] = _segment_predictions(
                frame, validation_start, old_start, old_end, recent_start, recent_end
            )

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    all_frames = {"baseline_v93": baseline_segments}
    all_frames.update(prediction_frames)
    for variant, segments in all_frames.items():
        row = {"variant": variant}
        for segment in ("validation_first", "validation_second", "validation", "old_oos", "recent"):
            stats, audit = v92._simulate(segments[segment], POLICY, with_routes=True)
            row.update(_prefix(segment, stats))
            audits[(variant, segment)] = audit
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "variant",
                    "variant": variant,
                    "old_failures": int(row["old_oos_failed_campaigns"]),
                    "recent_failures": int(row["recent_failed_campaigns"]),
                    "old_per_day": float(row["old_oos_initial_signals_per_day"]),
                    "recent_per_day": float(row["recent_initial_signals_per_day"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["variant"].eq("baseline_v93")].iloc[0]
    candidates = frontier[frontier["variant"].ne("baseline_v93")].copy()
    candidates["validation_worst_failures"] = candidates[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    candidates["validation_sum_failures"] = candidates[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    eligible = candidates[
        candidates["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & candidates["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ]
    chosen = (
        eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
            ascending=[True, True, False],
        ).iloc[0]
        if not eligible.empty
        else baseline
    )
    guard = candidates[
        candidates["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & candidates["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & candidates["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & candidates["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
        & candidates["old_oos_incomplete_campaigns"].eq(0)
        & candidates["recent_incomplete_campaigns"].eq(0)
    ]
    guard_pass = bool(chosen["variant"] != "baseline_v93" and guard["variant"].eq(chosen["variant"]).any())
    promoted = str(chosen["variant"]) if guard_pass else "baseline_v93"
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen["variant"]).astype(int)
    frontier["guard_pass"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "symbol_dynamic_frontier_v128.csv", index=False, encoding="utf-8-sig")
    for segment in ("old_oos", "recent"):
        audit = audits[(promoted, segment)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v128.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m分资产动态模型探针 V128",
        "",
        "V128只测试池化训练与BTCUSDT/ETHUSDT分别训练这一结构选择；特征、14天窗口、14天重训、V93门槛、同向门控、补仓方向和最多5笔控制器保持不变。",
        "",
        f"验证选择：`{chosen['variant']}`；留出守门：`{'通过' if guard_pass else '未通过'}`；最终保留：`{promoted}`。",
        "",
        pd.DataFrame([baseline, chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`symbol_dynamic_frontier_v128.csv`；逐战役审计：`signal_audit_old_oos_v128.csv`、`signal_audit_recent_v128.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V128.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v128.json").write_text(
        json.dumps(
            {
                "variants": VARIANTS,
                "horizon_minutes": HORIZON_MINUTES,
                "step_days": STEP_DAYS,
                "window_days": WINDOW_DAYS,
                "policy": POLICY,
                "validation_selected": str(chosen["variant"]),
                "guard_pass": guard_pass,
                "promoted": promoted,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected": str(chosen["variant"]),
                "guard_pass": guard_pass,
                "promoted": promoted,
                "old_failures": int(chosen["old_oos_failed_campaigns"]),
                "recent_failures": int(chosen["recent_failed_campaigns"]),
                "old_per_day": float(chosen["old_oos_initial_signals_per_day"]),
                "recent_per_day": float(chosen["recent_initial_signals_per_day"]),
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
