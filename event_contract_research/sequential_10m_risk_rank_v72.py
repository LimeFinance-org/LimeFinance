#!/usr/bin/env python3
"""V72: rank BTC/ETH candidates by causal five-loss risk.

V69 trained a campaign-level risk model but only used it as a hard filter.
The RiskContext implementation already supports ``base_score - beta*risk``;
V72 exposes that branch and scans it with the corrected V69 historical target.
The route remains the strict one-order, wait-for-result, maximum-five state
machine.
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

import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v72"
TARGET_PER_DAY = 40.0
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)
GATES = ("none", "symbol_same_direction", "model_agree", "both")
BETA_VALUES = (0.0, 0.10, 0.25, 0.50, 1.0, 2.0, 5.0, 10.0)


def _rank_prepared(
    frame: pd.DataFrame,
    gate: str,
    initial: float,
    retry: float,
    beta: float,
    contexts: dict[int, object],
) -> dict:
    """Build v70's NumPy simulator inputs with a risk-adjusted candidate rank."""
    # Caller sorts each scored frame once; keeping the same object identity
    # allows the FastContext and gate masks to be reused across beta values.
    key = id(frame)
    context = contexts.get(key)
    if context is None:
        context_frame = frame.assign(
            **{
                "p_up__risk_base": frame["p_up"],
                "p_correct__risk_base": frame["p_correct"],
                "predicted_label__risk_base": frame["predicted_label"],
            }
        )
        context = v69.v58.FastContext(context_frame)
        contexts[key] = context
    base_score = frame["p_correct"].astype(float).to_numpy()
    risk = frame["risk_fail_prob"].astype(float).to_numpy()
    adjusted = base_score - float(beta) * risk
    gate_ok = context.gate_mask("risk_base", gate)

    def candidates(threshold: float) -> np.ndarray:
        widths = context.ends - context.starts
        # BTCUSDT and ETHUSDT are both present at every event time in the
        # saved walk-forward frames, so the common case is exactly two rows
        # per slot.  Vectorize that comparison; retain a general fallback for
        # any future sparse frame.
        if len(widths) and np.all(widths == 2) and len(frame) == context.n_times * 2:
            eligible = (
                gate_ok
                & np.isfinite(base_score)
                & (base_score >= float(threshold))
            ).reshape(context.n_times, 2)
            adjusted_2d = adjusted.reshape(context.n_times, 2)
            masked = np.where(eligible, adjusted_2d, -np.inf)
            choice = np.argmax(masked, axis=1)
            output = np.full(context.n_times, -1, dtype=np.int32)
            valid = eligible.any(axis=1)
            output[valid] = context.starts[valid] + choice[valid]
            return output
        output = np.full(context.n_times, -1, dtype=np.int32)
        for time_index in range(context.n_times):
            lo, hi = context.starts[time_index], context.ends[time_index]
            eligible = np.flatnonzero(
                gate_ok[lo:hi]
                & np.isfinite(base_score[lo:hi])
                & (base_score[lo:hi] >= float(threshold))
            )
            if len(eligible):
                output[time_index] = lo + int(eligible[np.argmax(adjusted[lo:hi][eligible])])
        return output

    return {
        "frame": frame,
        "context": context,
        "scores": base_score,
        "base_preds": frame["predicted_label"].astype(int).to_numpy(),
        "labels": frame["label"].astype(int).to_numpy(),
        "p_up": frame["p_up"].astype(float).to_numpy(),
        "initial_candidates": candidates(initial),
        "retry_candidates": candidates(retry),
        "days": int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    historical = pd.read_pickle(v69.RESULTS_DIR / "campaign_risk_historical_v69.pkl")
    validation = pd.read_pickle(v69.RESULTS_DIR / "campaign_risk_validation_v69.pkl")
    oos = pd.read_pickle(v69.RESULTS_DIR / "campaign_risk_oos_v69.pkl")
    val_days = v69._days(validation) if hasattr(v69, "_days") else int((validation.event_time.max().normalize() - validation.event_time.min().normalize()).days + 1)
    oos_days = v69._days(oos) if hasattr(v69, "_days") else int((oos.event_time.max().normalize() - oos.event_time.min().normalize()).days + 1)
    contexts: dict[int, object] = {}
    rows: list[dict] = []
    selected: list[dict] = []
    for risk_model in ("histgb", "lgbm"):
        val_scored, oos_scored, meta = v69._fit_score(historical, validation, oos, risk_model)
        val_scored = val_scored.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        oos_scored = oos_scored.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    for beta in BETA_VALUES:
                        mode = "rank"
                        val_context = _rank_prepared(val_scored, gate, initial, retry, beta, contexts)
                        oos_context = _rank_prepared(oos_scored, gate, initial, retry, beta, contexts)
                        val_stats, _ = v70._simulate(val_context, ("current", "current", "current", "current"))
                        oos_stats, _ = v70._simulate(oos_context, ("current", "current", "current", "current"))
                        rows.append({
                            "model": f"v72_{risk_model}_{gate}_i{initial:.2f}_r{retry:.2f}_rank_b{beta:.3g}",
                            "risk_model": risk_model,
                            "gate": gate,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            "risk_mode": mode,
                            "risk_value": beta,
                            **meta,
                            **{f"validation_{key}": value for key, value in val_stats.items()},
                            **{f"oos_{key}": value for key, value in oos_stats.items()},
                        })
        local = pd.DataFrame([row for row in rows if row["risk_model"] == risk_model])
        target = local[local["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
        pool = target if not target.empty else local
        zero = pool[pool["validation_failed_campaigns"].eq(0)]
        pool = zero if not zero.empty else pool
        chosen = pool.sort_values(
            ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
            ascending=[True, False, False],
        ).iloc[0]
        selected.append(chosen.to_dict())
        print(json.dumps({
            "status": "selected",
            "risk_model": risk_model,
            "validation_failures": int(chosen["validation_failed_campaigns"]),
            "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
            "oos_failures": int(chosen["oos_failed_campaigns"]),
            "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        }, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    selected_frame = pd.DataFrame(selected)
    selected_keys = set(selected_frame["model"].astype(str))
    frontier["selected_on_validation"] = frontier["model"].astype(str).isin(selected_keys).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_risk_rank_feasibility_v72.csv", index=False, encoding="utf-8-sig")
    selected_frame.to_csv(RESULTS_DIR / "sequential_10m_risk_rank_selected_v72.csv", index=False, encoding="utf-8-sig")

    best = selected_frame.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    # Re-score only the validation-selected global row for an OOS audit.
    _, oos_scored, _ = v69._fit_score(historical, validation, oos, str(best["risk_model"]))
    oos_scored = oos_scored.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    context = _rank_prepared(
        oos_scored,
        str(best["gate"]),
        float(best["initial_threshold"]),
        float(best["retry_threshold"]),
        float(best["risk_value"]),
        contexts,
    )
    _, audit = v70._simulate(context, ("current", "current", "current", "current"), with_routes=True)
    audit.insert(0, "policy", str(best["model"]))
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v72.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m战役风险排序 V72",
        "",
        "在V69修正后的战役级五笔全错标签上，按 `p_correct - beta * campaign_fail_risk` 重新排序每个10m时段的BTC/ETH候选；不改变单线程、等结果、最多5笔规则。",
        "",
        selected_frame.to_markdown(index=False, floatfmt=".4f"),
        "",
        "全量前沿在 sequential_10m_risk_rank_feasibility_v72.csv；逐战役OOS审计在 signal_audit_selected_v72.csv。",
    ]
    (RESULTS_DIR / "REPORT_V72.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "risk_mode": "rank",
        "selection_set": "validation only",
        "selected": selected,
    }
    (RESULTS_DIR / "run_metadata_v72.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": str(best["model"]),
        "validation_failures": int(best["validation_failed_campaigns"]),
        "oos_failures": int(best["oos_failed_campaigns"]),
        "oos_initial_per_day": float(best["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(best["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
