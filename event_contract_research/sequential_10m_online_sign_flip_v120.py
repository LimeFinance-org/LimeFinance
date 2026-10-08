#!/usr/bin/env python3
"""V120: causal online model-sign flip probe for strict 10m campaigns.

The frozen V93 probabilities and thresholds are kept.  A small, predeclared
rule may reverse the current model direction only when the trailing hit rate
of already-settled model predictions falls below a threshold.  The trailing
window is shifted by one 10m slot, so the current label is never included.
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
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v120"
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(p for p in v92.POLICIES if p["name"] == "v92_eth_04_08_raise_btc_12_16_comp")
WINDOWS = (6, 12, 24, 48, 96)
THRESHOLDS = (0.45, 0.48, 0.50)
MODES = ("global", "asset")


def _base(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    p = output["p_up__blend_candidate"].astype(float)
    output["p_up__blend_candidate"] = p
    output["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
    output["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
    return output[
        [
            "event_time", "symbol", "label", "future_return", "cross_return_diff_48",
            "p_up__blend_candidate", "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _trailing_hit_rate(work: pd.DataFrame, mode: str, window: int) -> pd.Series:
    pred = work["predicted_label__blend_candidate"].astype(int)
    correct = (pred.to_numpy() == work["label"].astype(int).to_numpy()).astype(float)
    work = work.copy()
    work["_correct"] = correct
    min_periods = max(3, int(window // 3))
    if mode == "global":
        by_time = work.groupby("event_time", sort=True)["_correct"].mean()
        rolling = by_time.shift(1).rolling(window, min_periods=min_periods).mean()
        return work["event_time"].map(rolling)
    if mode == "asset":
        return work.groupby("symbol", sort=False)["_correct"].transform(
            lambda values: values.shift(1).rolling(window, min_periods=min_periods).mean()
        )
    raise ValueError(mode)


def _flip(frame: pd.DataFrame, mode: str | None, window: int | None, threshold: float | None) -> pd.DataFrame:
    work = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True).copy()
    if mode is None:
        return work
    rate = _trailing_hit_rate(work, mode, int(window))
    flip = rate.notna() & (rate < float(threshold))
    p = work["p_up__blend_candidate"].astype(float).to_numpy(copy=True)
    p[flip.to_numpy()] = 1.0 - p[flip.to_numpy()]
    work["p_up__blend_candidate"] = p
    work["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
    work["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
    work["online_flip_applied"] = flip.astype(int).to_numpy()
    work["online_hit_rate"] = rate.to_numpy(dtype=float)
    return work


def _simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v70._simulate(v92._prepare(frame, POLICY), ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])
    validation_components, old_components = v77._load()
    validation = _base(v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    old_oos = _base(v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    recent = _base(pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]))
    val_start, old_start, old_end = validation["event_time"].min(), old_oos["event_time"].min(), old_oos["event_time"].max()
    validation_first, validation_second = v92._split_validation(validation)

    # Construct each segment with its full past available, then cut out the
    # reporting segment.  This preserves the same causal state at boundaries.
    old_context = pd.concat([validation, old_oos], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    recent_context = pd.concat([validation, old_oos, recent], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    contexts = {
        "validation": validation,
        "old_oos": old_context,
        "recent": recent_context,
    }
    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    variants: list[tuple[str, str | None, int | None, float | None]] = [("fixed_hist075", None, None, None)]
    for mode in MODES:
        for window in WINDOWS:
            for threshold in THRESHOLDS:
                variants.append((f"flip_{mode}_w{window}_t{threshold:.2f}", mode, window, threshold))

    for index, (name, mode, window, threshold) in enumerate(variants, start=1):
        transformed = {set_name: _flip(frame, mode, window, threshold) for set_name, frame in contexts.items()}
        # The validation context is already the validation-only segment.  Its
        # first/second halves are cut after the causal transformation.
        transformed["validation_first"] = transformed["validation"][transformed["validation"]["event_time"].isin(validation_first["event_time"])].reset_index(drop=True)
        transformed["validation_second"] = transformed["validation"][transformed["validation"]["event_time"].isin(validation_second["event_time"])].reset_index(drop=True)
        transformed["old_oos"] = transformed["old_oos"][transformed["old_oos"]["event_time"] >= old_start].reset_index(drop=True)
        transformed["recent"] = transformed["recent"][transformed["recent"]["event_time"] >= recent_start].reset_index(drop=True)
        row = {"variant": name, "mode": mode, "window": window, "threshold": threshold}
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _simulate(transformed[set_name])
            row.update(_prefix(set_name, stats))
            audits[(name, set_name)] = audit
        rows.append(row)
        print(json.dumps({"status": "variant", "index": index, "total": len(variants), "variant": name}), flush=True)

    frontier = pd.DataFrame(rows)
    base_row = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]
    eligible = frontier[frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    eligible["val_worst"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].max(axis=1)
    eligible["val_sum"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].sum(axis=1)
    chosen = eligible.sort_values(["val_worst", "val_sum", "validation_first_first_accuracy"], ascending=[True, True, False]).iloc[0] if not eligible.empty else base_row
    guard = frontier[frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["old_oos_failed_campaigns"].le(float(base_row["old_oos_failed_campaigns"])) & frontier["recent_failed_campaigns"].le(float(base_row["recent_failed_campaigns"]))]
    promoted = str(chosen["variant"]) if str(chosen["variant"]) in set(guard["variant"]) else "fixed_hist075"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "online_sign_flip_frontier_v120.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v120.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m在线命中率反转探针 V120",
        "",
        "固定V93概率、阈值、同向门控和五笔状态机；只根据已结算历史模型命中率，在低于预设阈值时反转当前方向。滚动命中率显式向后移一格，当前标签不会进入当前决策。",
        "",
        f"validation选择：`{chosen['variant']}`；旧OOS/最新窗口保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(base_row['old_oos_failed_campaigns'])}，近期五连错 {int(base_row['recent_failed_campaigns'])}。",
    ]
    (RESULTS_DIR / "REPORT_V120.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v120.json").write_text(json.dumps({"policy": POLICY, "windows": WINDOWS, "thresholds": THRESHOLDS, "modes": MODES, "chosen": str(chosen["variant"]), "promoted": promoted, "guard_count": int(len(guard))}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "promoted": promoted}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
