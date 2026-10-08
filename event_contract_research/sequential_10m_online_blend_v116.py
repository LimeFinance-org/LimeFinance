#!/usr/bin/env python3
"""V116: causal online weighting of two already-walk-forward 10m models.

The older V93 rule uses a fixed 75/25 HistGB/LGBM blend.  V116 tests a small,
predeclared adaptive alternative: at each event time, model weights are based
only on the models' settled Brier losses in a trailing window.  Current and
future labels are excluded with a left-closed rolling window.  The V93
candidate schedule, consensus gate, retry threshold, route, and five-total-
attempt execution are otherwise frozen.

Selection uses the two chronological validation halves.  The historical OOS
and newest independently downloaded extension are audits/holdout guards only.
The newest extension is rebuilt from the current data_recent files so the
audit remains independent of selection.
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
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v116"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MAX_ATTEMPTS = 5
MODEL_HIST = "dyn_hist_exp14"
MODEL_LGBM = "dyn_lgbm_exp14"

# Fixed before looking at the OOS/extension.  This is intentionally a small
# class, not an adaptive search over dozens of features or time blocks.
WINDOW_DAYS = (7, 14, 28, 56)
TEMPERATURES = (0.01, 0.02, 0.04)
WEIGHT_MODES = ("global", "asset")
MIN_PERIODS = {"global": 20, "asset": 10}
DEFAULT_HIST_WEIGHT = 0.75
WEIGHT_FLOOR = 0.10
WEIGHT_CEILING = 0.90

POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _read_component(split: str, model: str) -> pd.DataFrame:
    path = v62.RESULTS_DIR / f"predictions_{split}_{model}.csv"
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    p_column = f"p_up__{model}"
    return frame[
        ["event_time", "symbol", "label", "future_return", "cross_return_diff_48", p_column]
    ].copy()


def _merge_components(hist: pd.DataFrame, lgbm: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    left = hist.rename(columns={f"p_up__{MODEL_HIST}": "p_hist"})
    right = lgbm.rename(columns={f"p_up__{MODEL_LGBM}": "p_lgbm"})
    output = left.merge(
        right[keys + ["p_lgbm"]],
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    return output.sort_values(keys).reset_index(drop=True)


def _load_recent_components() -> pd.DataFrame:
    """Rebuild recent component probabilities using only data available then."""

    metadata = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    start = pd.Timestamp(metadata["start_time_utc"])
    end = pd.Timestamp(metadata["end_time_utc"])
    events = v94._build_events()
    hist = v62._dynamic_predictions(
        events,
        v21.FEATURE_COLUMNS,
        start,
        end,
        "hist",
        14,
    ).rename(columns={"p_up": "p_hist"})
    lgbm = v62._dynamic_predictions(
        events,
        v21.FEATURE_COLUMNS,
        start,
        end,
        "lgbm",
        14,
    ).rename(columns={"p_up": "p_lgbm"})
    keys = ["event_time", "symbol"]
    output = hist[
        keys + ["label", "future_return", "cross_return_diff_48", "p_hist"]
    ].merge(
        lgbm[keys + ["p_lgbm"]],
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    return output.sort_values(keys).reset_index(drop=True)


def _causal_weights(
    frame: pd.DataFrame,
    window_days: int | None,
    temperature: float | None,
    mode: str,
) -> np.ndarray:
    """Return HistGB weights; every rolling statistic excludes current time."""

    if window_days is None:
        return np.full(len(frame), DEFAULT_HIST_WEIGHT, dtype=float)

    work = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True).copy()
    work["hist_loss"] = (work["p_hist"].astype(float) - work["label"].astype(float)) ** 2
    work["lgbm_loss"] = (work["p_lgbm"].astype(float) - work["label"].astype(float)) ** 2
    window = f"{int(window_days)}D"
    min_periods = MIN_PERIODS[mode]
    rolling_hist = np.full(len(work), np.nan, dtype=float)
    rolling_lgbm = np.full(len(work), np.nan, dtype=float)

    if mode == "global":
        grouped = work.groupby("event_time", sort=True)[["hist_loss", "lgbm_loss"]].mean()
        rolling = grouped.rolling(window, closed="left", min_periods=min_periods).mean()
        lookup = rolling.reindex(work["event_time"])
        rolling_hist = lookup["hist_loss"].to_numpy(dtype=float)
        rolling_lgbm = lookup["lgbm_loss"].to_numpy(dtype=float)
    elif mode == "asset":
        for symbol, group in work.groupby("symbol", sort=False):
            indexed = group.set_index("event_time")[["hist_loss", "lgbm_loss"]]
            rolling = indexed.rolling(window, closed="left", min_periods=min_periods).mean()
            lookup = rolling.reindex(group["event_time"])
            positions = group.index.to_numpy()
            rolling_hist[positions] = lookup["hist_loss"].to_numpy(dtype=float)
            rolling_lgbm[positions] = lookup["lgbm_loss"].to_numpy(dtype=float)
    else:
        raise ValueError(mode)

    valid = np.isfinite(rolling_hist) & np.isfinite(rolling_lgbm)
    weights = np.full(len(work), DEFAULT_HIST_WEIGHT, dtype=float)
    if temperature is not None:
        # Positive loss difference means LGBM is worse, so increase HistGB.
        difference = rolling_lgbm - rolling_hist
        scaled = np.clip(difference / float(temperature), -30.0, 30.0)
        weights[valid] = 1.0 / (1.0 + np.exp(-scaled[valid]))
        weights[valid] = np.clip(weights[valid], WEIGHT_FLOOR, WEIGHT_CEILING)

    # Return in the original sorted order (work is the canonical order).
    return weights


def _blend(frame: pd.DataFrame, window_days: int | None, temperature: float | None, mode: str) -> pd.DataFrame:
    work = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True).copy()
    weights = _causal_weights(work, window_days, temperature, mode)
    p_hist = work["p_hist"].astype(float).to_numpy()
    p_lgbm = work["p_lgbm"].astype(float).to_numpy()
    p_up = weights * p_hist + (1.0 - weights) * p_lgbm
    work["p_up__blend_candidate"] = p_up
    work["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    work["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    work["hist_weight"] = weights
    return work


def _simulate(frame: pd.DataFrame, variant: dict) -> tuple[dict, pd.DataFrame]:
    blended = _blend(
        frame,
        variant.get("window_days"),
        variant.get("temperature"),
        str(variant["weight_mode"]),
    )
    prepared = v92._prepare(blended, POLICY)
    return v70._simulate(
        prepared,
        ("current",) * (MAX_ATTEMPTS - 1),
        with_routes=True,
    )


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _variant_name(variant: dict) -> str:
    if variant.get("window_days") is None:
        return "fixed_hist075"
    return (
        f"online_{variant['weight_mode']}_w{int(variant['window_days'])}"
        f"_t{float(variant['temperature']):.2f}"
    )


def _accuracy_buckets(audit: pd.DataFrame, prefix: str) -> pd.DataFrame:
    frame = audit[audit["route_complete"].eq(1)].copy()
    bins = [0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.65, 1.01]
    labels = ["50-52%", "52-54%", "54-56%", "56-58%", "58-60%", "60-65%", "65%+"]
    frame["probability_bucket"] = pd.cut(
        frame["initial_p_correct"].astype(float),
        bins=bins,
        labels=labels,
        right=False,
        include_lowest=True,
    )
    output = (
        frame.groupby("probability_bucket", observed=False)
        .agg(
            signals=("success", "size"),
            first_accuracy=("first_correct", "mean"),
            five_attempt_accuracy=("success", "mean"),
            mean_initial_p_correct=("initial_p_correct", "mean"),
            failed_campaigns=("failure_after_5", "sum"),
        )
        .reset_index()
    )
    output.insert(0, "set", prefix)
    return output


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    validation = _merge_components(
        _read_component("validation", MODEL_HIST),
        _read_component("validation", MODEL_LGBM),
    )
    old_oos = _merge_components(
        _read_component("oos", MODEL_HIST),
        _read_component("oos", MODEL_LGBM),
    )
    recent = _load_recent_components()
    validation_first, validation_second = v92._split_validation(validation)

    variants: list[dict] = [
        {"weight_mode": "global", "window_days": None, "temperature": None},
    ]
    for mode in WEIGHT_MODES:
        for window_days in WINDOW_DAYS:
            for temperature in TEMPERATURES:
                variants.append(
                    {
                        "weight_mode": mode,
                        "window_days": window_days,
                        "temperature": temperature,
                    }
                )

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    frames = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old_oos,
        "recent": recent,
    }
    for index, variant in enumerate(variants, start=1):
        name = _variant_name(variant)
        row = {"variant": name, **variant}
        for set_name, frame in frames.items():
            stats, audit = _simulate(frame, variant)
            row.update(_prefix(set_name, stats))
            audits[(name, set_name)] = audit
        rows.append(row)
        print(json.dumps({"status": "variant", "index": index, "total": len(variants), "variant": name}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    chosen = pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_first_first_accuracy",
            "validation_second_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    chosen_name = str(chosen["variant"])
    baseline = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]

    # Holdout guard: an adaptive variant may be promoted only if it does not
    # worsen either holdout failure count and retains at least 40/day.  If no
    # variant passes, the fixed baseline remains the declared result.
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
    ].copy()
    promoted_name = chosen_name if chosen_name in set(guard["variant"]) else "fixed_hist075"
    promoted = frontier[frontier["variant"].eq(promoted_name)].iloc[0]
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen_name).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted_name).astype(int)
    frontier = frontier.sort_values(
        ["promoted", "selected_on_validation", "old_oos_failed_campaigns", "recent_failed_campaigns"],
        ascending=[False, False, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "online_blend_frontier_v116.csv", index=False, encoding="utf-8-sig")

    for set_name in frames:
        audit = audits[(promoted_name, set_name)].copy()
        audit.insert(0, "variant", promoted_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v116.csv", index=False, encoding="utf-8-sig")

    buckets = pd.concat(
        [
            _accuracy_buckets(audits[(promoted_name, "old_oos")], "old_oos"),
            _accuracy_buckets(audits[(promoted_name, "recent")], "recent"),
        ],
        ignore_index=True,
    )
    buckets.to_csv(RESULTS_DIR / "signal_accuracy_buckets_v116.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m在线模型加权检验 V116",
        "",
        "固定V93初始门槛、同向门控、当前模型方向补仓和单线程5笔状态机；只测试HistGB/LGBM两套已有因果预测的滚动Brier损失加权。滚动窗口使用closed=left，当前与未来标签不会进入当前权重。",
        "",
        f"validation选择：`{chosen_name}`；旧OOS/最新窗口保护后实际保留：`{promoted_name}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护的在线候选数：{len(guard)}；固定基线旧OOS五连错：{int(baseline['old_oos_failed_campaigns'])}，最新窗口五连错：{int(baseline['recent_failed_campaigns'])}。",
        "",
        "逐战役审计保存在 signal_audit_*_v116.csv；初始信号准确率分档保存在 signal_accuracy_buckets_v116.csv。未通过保护的候选不进入推荐。",
    ]
    (RESULTS_DIR / "REPORT_V116.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v116.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON_MINUTES,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation first and second halves",
                "holdout_guard": "old OOS and current independent extension; no worse failures and >=40 initial/day",
                "model_inputs": [MODEL_HIST, MODEL_LGBM],
                "window_days": list(WINDOW_DAYS),
                "temperatures": list(TEMPERATURES),
                "weight_modes": list(WEIGHT_MODES),
                "selected_variant": chosen_name,
                "promoted_variant": promoted_name,
                "baseline": baseline.to_dict(),
                "promoted": promoted.to_dict(),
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
                "validation_selected": chosen_name,
                "promoted_variant": promoted_name,
                "baseline_old_oos_failures": int(baseline["old_oos_failed_campaigns"]),
                "promoted_old_oos_failures": int(promoted["old_oos_failed_campaigns"]),
                "baseline_recent_failures": int(baseline["recent_failed_campaigns"]),
                "promoted_recent_failures": int(promoted["recent_failed_campaigns"]),
                "promoted_old_oos_initial_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "promoted_recent_initial_per_day": float(promoted["recent_initial_signals_per_day"]),
                "holdout_guard_candidates": int(len(guard)),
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
