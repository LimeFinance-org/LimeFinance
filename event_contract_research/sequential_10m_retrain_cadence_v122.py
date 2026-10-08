#!/usr/bin/env python3
"""V122: small causal retraining-cadence probe for strict 10m events.

V118--V121 tested model families, hyperparameters, online sign flips, and a
campaign-risk ranker.  This pass changes only how often a frozen estimator is
refit.  The execution policy remains V93: BTCUSDT/ETHUSDT 10m only, one global
order at a time, wait for settlement, and one initial attempt plus at most
four topups.

The cadence/window grid is declared before evaluation.  Validation is split
chronologically in two; the old OOS and the newest downloaded extension are
holdout guards and never choose a variant.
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
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v122"
HORIZON_MINUTES = 10
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# Predeclared small grid.  ``step_days`` controls refit cadence and
# ``window_days`` controls the causal training lookback.  The expanding
# baseline is kept separately because it is the reference used by V93.
MODEL_SPECS = {
    "hist_step3_w7": {"kind": "hist", "step_days": 3, "window_days": 7},
    "hist_step3_w14": {"kind": "hist", "step_days": 3, "window_days": 14},
}


def _predict(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    spec: dict,
    name: str,
) -> pd.DataFrame:
    """Generate walk-forward predictions without using labels after a cutoff."""
    parts: list[pd.DataFrame] = []
    cursor = start
    step = pd.Timedelta(days=int(spec["step_days"]))
    window = pd.Timedelta(days=int(spec["window_days"]))
    while cursor < end:
        block_end = min(cursor + step, end)
        label_end = events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES)
        train = events[
            (events["event_time"] < cursor)
            & label_end.le(cursor)
            & events["event_time"].ge(cursor - window)
        ].copy()
        evaluation = events[
            (events["event_time"] >= cursor)
            & label_end.le(block_end)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        estimator = v62._make_estimator(str(spec["kind"]))
        estimator.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        p_up = estimator.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        output = evaluation[
            ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
        ].copy()
        output["p_up"] = p_up
        output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
        output["predicted_label"] = (p_up >= 0.5).astype(int)
        output["model_name"] = name
        parts.append(output)
        print(
            json.dumps(
                {
                    "status": "rolling_fit",
                    "model": name,
                    "cutoff": cursor.isoformat(),
                    "train_rows": int(len(train)),
                    "evaluation_rows": int(len(evaluation)),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        cursor = block_end
    if not parts:
        raise RuntimeError(f"no predictions for {name}")
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _compact(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    output["p_base"] = output["p_up__blend_candidate"].astype(float)
    return output[
        ["event_time", "symbol", "label", "future_return", "cross_return_diff_48", "p_base"]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _candidate_frame(base: pd.DataFrame, model: pd.DataFrame, base_weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base.merge(
        model[keys + ["p_up"]].rename(columns={"p_up": "p_model"}),
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    p_up = float(base_weight) * output["p_base"] + (1.0 - float(base_weight)) * output["p_model"]
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _stats(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v92._simulate(frame, POLICY, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _set_frames(
    frame: pd.DataFrame,
    validation_start: pd.Timestamp,
    old_start: pd.Timestamp,
    old_end: pd.Timestamp,
    recent_start: pd.Timestamp,
    recent_end: pd.Timestamp,
) -> dict[str, pd.DataFrame]:
    return {
        "validation": frame[
            frame["event_time"].ge(validation_start)
            & frame["event_time"].lt(old_start)
        ].reset_index(drop=True),
        "old_oos": frame[
            frame["event_time"].ge(old_start)
            & frame["event_time"].le(old_end)
        ].reset_index(drop=True),
        "recent": frame[
            frame["event_time"].ge(recent_start)
            & frame["event_time"].le(recent_end)
        ].reset_index(drop=True),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])

    validation_components, old_components = v77._load()
    validation_base = _compact(
        v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    old_base = _compact(
        v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    recent_base = _compact(
        pd.read_csv(
            v94.RESULTS_DIR / "predictions_recent_v94.csv",
            parse_dates=["event_time"],
        )
    )
    validation_start = validation_base["event_time"].min()
    old_start = old_base["event_time"].min()
    old_end = old_base["event_time"].max()
    prediction_end = max(old_end, recent_end)

    print(
        json.dumps(
            {
                "status": "build_events",
                "validation_start": validation_start.isoformat(),
                "prediction_end": prediction_end.isoformat(),
                "model_specs": list(MODEL_SPECS),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    events = v94._build_events()

    prediction_frames: dict[str, dict[str, pd.DataFrame]] = {}
    for name, spec in MODEL_SPECS.items():
        cache = RESULTS_DIR / f"predictions_{name}_v122.csv"
        if cache.exists():
            prediction = pd.read_csv(cache, parse_dates=["event_time"])
            prediction["event_time"] = pd.to_datetime(prediction["event_time"], utc=True)
            print(json.dumps({"status": "load_cache", "model": name}), flush=True)
        else:
            prediction = _predict(events, validation_start, prediction_end, spec, name)
            prediction.to_csv(cache, index=False, encoding="utf-8-sig")
        prediction_frames[name] = _set_frames(
            prediction,
            validation_start,
            old_start,
            old_end,
            recent_start,
            recent_end,
        )

    bases = {
        "validation": validation_base,
        "old_oos": old_base,
        "recent": recent_base,
    }
    validation_first, validation_second = v92._split_validation(validation_base)
    validation_first_times = set(validation_first["event_time"])
    validation_second_times = set(validation_second["event_time"])

    # Include direct models and only one simple blend; this keeps the search
    # small enough that the holdout guard remains meaningful.
    variants: list[tuple[str, str | None, float]] = [("fixed_hist075", None, 1.0)]
    for name in MODEL_SPECS:
        variants.append((name, name, 0.0))
    variants.extend(
        [
            ("base075_hist_step3_w14_025", "hist_step3_w14", 0.75),
        ]
    )

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for variant, model_name, base_weight in variants:
        if model_name is None:
            candidate = {name: frame.copy() for name, frame in bases.items()}
            for frame in candidate.values():
                p = frame["p_base"].astype(float)
                frame["p_up__blend_candidate"] = p
                frame["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
                frame["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
        else:
            candidate = {
                name: _candidate_frame(
                    bases[name], prediction_frames[model_name][name], base_weight
                )
                for name in bases
            }
        candidate["validation_first"] = candidate["validation"][
            candidate["validation"]["event_time"].isin(validation_first_times)
        ].reset_index(drop=True)
        candidate["validation_second"] = candidate["validation"][
            candidate["validation"]["event_time"].isin(validation_second_times)
        ].reset_index(drop=True)

        row = {
            "variant": variant,
            "model": model_name or "frozen_v93",
            "base_weight": float(base_weight),
        }
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _stats(candidate[set_name])
            row.update(_prefix(set_name, stats))
            audits[(variant, set_name)] = audit
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "variant",
                    "variant": variant,
                    "old_failures": int(row["old_oos_failed_campaigns"]),
                    "recent_failures": int(row["recent_failed_campaigns"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    eligible["validation_worst_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    eligible["validation_sum_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    chosen = (
        eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
            ascending=[True, True, False],
        ).iloc[0]
        if not eligible.empty
        else baseline
    )
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
    ]
    promoted = (
        str(chosen["variant"])
        if str(chosen["variant"]) in set(guard["variant"])
        else "fixed_hist075"
    )
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "retrain_cadence_frontier_v122.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{set_name}_v122.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m重训频率探针 V122",
        "",
        "固定V93初始门槛、同向门控、当前方向补仓和五笔状态机；只测试预先限定的重训间隔/窗口。验证前后两段用于选择，旧OOS和最新独立窗口用于留出保护。",
        "",
        f"validation选择：`{chosen['variant']}`；保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(baseline['old_oos_failed_campaigns'])}，最新窗口五连错 {int(baseline['recent_failed_campaigns'])}。",
        "",
        "日内重训如果只在近期有效而恶化旧OOS，则不进入推荐；模型概率仍不是100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V122.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v122.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "model_specs": MODEL_SPECS,
                "selected_on_validation": str(chosen["variant"]),
                "promoted": promoted,
                "guard_count": int(len(guard)),
                "recent_manifest": str(v94.RECENT_MANIFEST),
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
                "promoted": promoted,
                "guard_count": int(len(guard)),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
