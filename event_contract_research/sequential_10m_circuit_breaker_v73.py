#!/usr/bin/env python3
"""V73: causal cooldown after a completed five-loss campaign."""

from __future__ import annotations

import itertools
import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_consensus_v71 as v71  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v73"
TARGET_PER_DAY = 40.0
THRESHOLDS = ((0.50, 0.50), (0.50, 0.52), (0.52, 0.50), (0.52, 0.52), (0.54, 0.50), (0.54, 0.52), (0.54, 0.54), (0.56, 0.52), (0.56, 0.54), (0.58, 0.54), (0.60, 0.56))
COOLDOWN_SLOTS = (0, 1, 2, 3, 6, 12, 24)
CURRENT_POLICY = ("current", "current", "current", "current")


def _load_frames() -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], list[tuple[str, str]]]:
    static_val, static_oos = v71._load()
    models: dict[str, tuple[pd.DataFrame, pd.DataFrame, tuple[str, ...]]] = {
        "blend_all_static": (static_val, static_oos, ("none", "symbol_same_direction", "model_agree", "both")),
        "lgbm_pooled": (static_val, static_oos, ("none", "symbol_same_direction", "model_agree", "both")),
        "blend_lgbm": (static_val, static_oos, ("none", "symbol_same_direction", "model_agree", "both")),
    }
    for name in ("dyn_hist_exp14", "dyn_lgbm_exp14"):
        val = pd.read_csv(MODULE_DIR / "results_v62" / f"predictions_validation_{name}.csv", parse_dates=["event_time"])
        oos = pd.read_csv(MODULE_DIR / "results_v62" / f"predictions_oos_{name}.csv", parse_dates=["event_time"])
        val["event_time"] = pd.to_datetime(val["event_time"], utc=True)
        oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)
        models[name] = (val, oos, ("none", "symbol_same_direction"))
    validations = {name: item[0] for name, item in models.items()}
    ooss = {name: item[1] for name, item in models.items()}
    spec_keys = [(name, gate) for name, (_, _, gates) in models.items() for gate in gates]
    return validations, ooss, spec_keys


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validations, ooss, spec_keys = _load_frames()
    contexts: dict[tuple[int, str], object] = {}
    rows: list[dict] = []
    for model_name, gate in spec_keys:
        for initial, retry in THRESHOLDS:
            val_prepared = v71._prepare_cached(validations[model_name], model_name, gate, initial, retry, contexts)
            oos_prepared = v71._prepare_cached(ooss[model_name], model_name, gate, initial, retry, contexts)
            for cooldown in COOLDOWN_SLOTS:
                val_stats, _ = v70._simulate(val_prepared, CURRENT_POLICY, cooldown_slots=cooldown)
                oos_stats, _ = v70._simulate(oos_prepared, CURRENT_POLICY, cooldown_slots=cooldown)
                rows.append({
                    "model": model_name,
                    "gate": gate,
                    "initial_threshold": initial,
                    "retry_threshold": retry,
                    "cooldown_slots": cooldown,
                    "cooldown_minutes": cooldown * 10,
                    **{f"validation_{key}": value for key, value in val_stats.items()},
                    **{f"oos_{key}": value for key, value in oos_stats.items()},
                })

    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = f"v73_{chosen['model']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_cool{int(chosen['cooldown_slots'])}"
    chosen_val = v71._prepare_cached(
        validations[str(chosen["model"])], str(chosen["model"]), str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), contexts
    )
    chosen_oos = v71._prepare_cached(
        ooss[str(chosen["model"])], str(chosen["model"]), str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), contexts
    )
    _, audit = v70._simulate(chosen_oos, CURRENT_POLICY, with_routes=True, cooldown_slots=int(chosen["cooldown_slots"]))
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v73.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["model"].eq(chosen["model"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["cooldown_slots"].eq(chosen["cooldown_slots"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_circuit_breaker_feasibility_v73.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m五连错后冷却 V73",
        "",
        "战役五笔全部错误后，暂停指定数量的未来10m槽位再允许新战役；没有改变单线程、上一笔结算后才下下一笔、每战役最多5笔的规则。",
        "",
        f"validation 选择策略：`{chosen_name}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_circuit_breaker_feasibility_v73.csv；逐战役OOS审计在 signal_audit_selected_v73.csv。",
    ]
    (RESULTS_DIR / "REPORT_V73.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v73.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "cooldown_slots": list(COOLDOWN_SLOTS),
        "selection_set": "validation only",
        "selected_policy": chosen_name,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failed_campaigns"]),
        "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
        "oos_cooldown_skipped_slots": int(chosen["oos_cooldown_skipped_slots"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
