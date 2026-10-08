#!/usr/bin/env python3
"""V249: small causal 30m/60m direction-override audit on V189.

V238 only allowed a long-horizon override when both auxiliary horizons agreed.
V249 tests the remaining narrow question: can one high-confidence causal 30m
or 60m direction safely override the 10m model when it disagrees?  The
contract remains a 10m BTCUSDT/ETHUSDT order; the auxiliary horizons are
information only.  V189's initial asset gate, retry chooser, settlement
ordering and five-total-attempt limit are frozen.

The candidate family is declared before the outer audit.  Selection uses only
the earliest chronological validation segment; all later segments are blind
holdouts.  Any candidate that increases a five-loss campaign on an outer
window is rejected.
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

import probe_v190_cross_horizon_confirm as v190  # noqa: E402
import probe_v238_initial_horizon_confirmation_v189 as v238  # noqa: E402
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v249"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
SEGMENTS = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
HOLDOUTS = SEGMENTS[1:]

# Predeclared small family.  The both-horizon variants were already audited
# in V238; they are included as a control reference, while h30/h60 are the
# new hypothesis under test.
CANDIDATES = (
    {"name": "control_v189", "kind": "control"},
    {"name": "both_agree_t056", "kind": "both_agree", "threshold": 0.56},
    {"name": "h30_override_t054", "kind": "single", "horizon": 30, "threshold": 0.54},
    {"name": "h30_override_t056", "kind": "single", "horizon": 30, "threshold": 0.56},
    {"name": "h30_override_t058", "kind": "single", "horizon": 30, "threshold": 0.58},
    {"name": "h60_override_t054", "kind": "single", "horizon": 60, "threshold": 0.54},
    {"name": "h60_override_t056", "kind": "single", "horizon": 60, "threshold": 0.56},
    {"name": "h60_override_t058", "kind": "single", "horizon": 60, "threshold": 0.58},
)


def _number(row: pd.Series, key: str) -> float | None:
    value = pd.to_numeric(row.get(key), errors="coerce")
    return None if pd.isna(value) else float(value)


def _override(
    frame: pd.DataFrame,
    row_index: int,
    base_direction: int,
    base_score: float,
    spec: dict,
) -> tuple[int, str | None]:
    if spec["kind"] == "control":
        return int(base_direction), None

    row = frame.iloc[int(row_index)]
    h30_score = _number(row, "h30_p_correct")
    h60_score = _number(row, "h60_p_correct")
    h30_direction = _number(row, "h30_direction")
    h60_direction = _number(row, "h60_direction")
    threshold = float(spec["threshold"])

    if spec["kind"] == "both_agree":
        eligible = (
            h30_score is not None
            and h60_score is not None
            and h30_direction is not None
            and h60_direction is not None
            and h30_score >= threshold
            and h60_score >= threshold
            and int(h30_direction) == int(h60_direction)
        )
        if eligible and int(h30_direction) != int(base_direction):
            return int(h30_direction), "h30+h60"
        return int(base_direction), None

    horizon = int(spec["horizon"])
    score = h30_score if horizon == 30 else h60_score
    direction = h30_direction if horizon == 30 else h60_direction
    if (
        score is not None
        and direction is not None
        and score >= threshold
        and int(direction) != int(base_direction)
    ):
        return int(direction), f"h{horizon}"
    return int(base_direction), None


def _simulate(prepared: dict, frame: pd.DataFrame, spec: dict, with_routes: bool = False):
    old_override = v238._initial_override
    v238._initial_override = _override
    try:
        return v238._simulate_prepared(prepared, frame, spec, with_routes=with_routes)
    finally:
        v238._initial_override = old_override


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v190._load_segments()
    prepared = {name: v166._prepare_with_fallback(frame) for name, frame in frames.items()}
    spec_by_name = {str(item["name"]): item for item in CANDIDATES}

    rows: list[dict] = []
    for spec in CANDIDATES:
        row = {"candidate": spec["name"], **{key: value for key, value in spec.items() if key != "name"}}
        for segment in SEGMENTS:
            stats, _ = _simulate(prepared[segment], frames[segment], spec)
            row.update(_prefix(segment, stats))
        rows.append(row)
    frontier = pd.DataFrame(rows)

    eligible = frontier[frontier["validation_first_early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    selected = pool.sort_values(
        [
            "validation_first_early_failed_campaigns",
            "validation_first_early_incomplete_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_spec = spec_by_name[selected_name]
    baseline = frontier[frontier["candidate"].eq("control_v189")].iloc[0]
    candidate_row = frontier[frontier["candidate"].eq(selected_name)].iloc[0]

    capacity_ok = bool(all(float(candidate_row[f"{seg}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY for seg in HOLDOUTS))
    no_worse = bool(
        all(
            float(candidate_row[f"{seg}_failed_campaigns"]) <= float(baseline[f"{seg}_failed_campaigns"])
            and float(candidate_row[f"{seg}_incomplete_campaigns"]) <= float(baseline[f"{seg}_incomplete_campaigns"])
            for seg in HOLDOUTS
        )
    )
    strict = bool(
        any(float(candidate_row[f"{seg}_failed_campaigns"]) < float(baseline[f"{seg}_failed_campaigns"]) for seg in HOLDOUTS)
    )
    zero_five_loss = bool(all(float(candidate_row[f"{seg}_failed_campaigns"]) == 0 for seg in HOLDOUTS))
    outer_guard = bool(capacity_ok and no_worse and strict and zero_five_loss)

    frontier["selected_on_validation_first_early"] = frontier["candidate"].eq(selected_name).astype(int)
    frontier["outer_capacity_ok"] = int(capacity_ok)
    frontier["outer_no_worse_than_v189"] = int(no_worse)
    frontier["outer_strict_improvement"] = int(strict)
    frontier["outer_zero_five_loss"] = int(zero_five_loss)
    frontier["outer_guard"] = int(outer_guard)
    frontier.to_csv(RESULTS_DIR / "horizon_direction_frontier_v249.csv", index=False, encoding="utf-8-sig")

    comparison = frontier[frontier["candidate"].isin(["control_v189", selected_name])].copy()
    comparison.to_csv(RESULTS_DIR / "nested_outer_comparison_v249.csv", index=False, encoding="utf-8-sig")

    audits: dict[str, pd.DataFrame] = {}
    for segment in SEGMENTS:
        _, audit = _simulate(prepared[segment], frames[segment], selected_spec, with_routes=True)
        audit.insert(0, "candidate", selected_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v249.csv", index=False, encoding="utf-8-sig")
        audits[segment] = audit

    metadata = {
        "baseline": "V189 any_after2 margin 0.06",
        "candidate_family": list(CANDIDATES),
        "selection_segment": "validation_first_early",
        "auxiliary_data": "V156 causal walk-forward 30m/60m predictions",
        "execution_horizon_minutes": 10,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": outer_guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if outer_guard else "control_v189",
    }
    (RESULTS_DIR / "run_metadata_v249.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m跨周期单方向覆盖审计 V249",
        "",
        "V249只测试一个窄假设：当因果30m或60m辅助模型以固定置信度给出与10m相反方向时，是否覆盖首笔执行方向。合约仍只执行10m；V189资产门、补仓、结算等待和最多5次总尝试冻结。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if outer_guard else 'FAIL'}`；外层五连错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if outer_guard else 'control_v189'}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整候选前沿见 `horizon_direction_frontier_v249.csv`；逐战役审计见 `signal_audit_*_v249.csv`。",
        "",
        "辅助30m/60m只作信息，不计入执行合约数量；任何外层五连错恶化均不允许升级。",
    ]
    (RESULTS_DIR / "REPORT_V249.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": outer_guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "outer": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
