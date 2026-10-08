#!/usr/bin/env python3
"""V225: a small threshold + late-retry-delay frontier on the V189 route.

V211 showed that skipping one slot only after the fourth settled loss reduced
the earliest validation five-loss count, but it also reduced capacity and did
not transfer by itself.  V201 showed that the initial BTC/ETH thresholds have
a visible precision/capacity frontier.  V225 tests their predeclared
combination, rather than choosing a delay or threshold after inspecting the
outer windows.

The candidate class is intentionally small: the five-by-five threshold grid
from V201 crossed with only the frozen control route and the one-slot delay
after four settled losses.  V189's asset-switch margin, one-order-per-slot
controller, settlement ordering and five-total-attempt limit are unchanged.
Selection uses only the earliest validation sub-segment; the other four
windows are chronological holdouts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import probe_v211_delay_after_two_losses_v189 as v211  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v225"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58)
SCHEDULES = {
    "control": (0, 0, 0, 0),
    "delay_after_fourth": (0, 0, 0, 1),
}
BASE_BTC = 0.54
BASE_ETH = 0.52


def _prepare(frame: pd.DataFrame, btc: float, eth: float) -> dict:
    """Use V201's fixed threshold policy plus the unchanged V166 fallback."""

    return v201._prepare(frame, btc, eth)


def _simulate(
    frame: pd.DataFrame,
    btc: float,
    eth: float,
    delays: tuple[int, ...],
) -> dict:
    """Replay V211 with a temporary threshold preparation hook."""

    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda work: _prepare(work, btc, eth)
    try:
        return v211._simulate(frame, delays)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _name(btc: float, eth: float, schedule: str) -> str:
    return f"btc{btc:.2f}_eth{eth:.2f}_{schedule}"


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()

    specs = [
        (btc, eth, schedule)
        for btc in THRESHOLDS
        for eth in THRESHOLDS
        for schedule in SCHEDULES
    ]
    inner_rows: list[dict] = []
    for btc, eth, schedule in specs:
        stats = _simulate(
            frames["validation_first_early"],
            btc,
            eth,
            SCHEDULES[schedule],
        )
        inner_rows.append(
            {
                "candidate": _name(btc, eth, schedule),
                "btc_threshold": btc,
                "eth_threshold": eth,
                "schedule": schedule,
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(
            frames[holdout],
            float(selected["btc_threshold"]),
            float(selected["eth_threshold"]),
            SCHEDULES[str(selected["schedule"])],
        )
        baseline = _simulate(
            frames[holdout], BASE_BTC, BASE_ETH, SCHEDULES["control"]
        )
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
            }
        )
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(
        outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    no_worse = bool(
        (
            outer["candidate_failed_campaigns"]
            <= outer["baseline_v189_failed_campaigns"]
        ).all()
        and (
            outer["candidate_incomplete_campaigns"]
            <= outer["baseline_v189_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            outer["candidate_failed_campaigns"]
            < outer["baseline_v189_failed_campaigns"]
        ).any()
        or (
            outer["candidate_incomplete_campaigns"]
            < outer["baseline_v189_incomplete_campaigns"]
        ).any()
    )
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)
    promote = bool(guard and zero_five_loss)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(
        RESULTS_DIR / "nested_early_frontier_v225.csv",
        index=False,
        encoding="utf-8-sig",
    )
    outer.to_csv(
        RESULTS_DIR / "nested_outer_comparison_v225.csv",
        index=False,
        encoding="utf-8-sig",
    )

    top = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].sort_values(
        ["stats_failed_campaigns", "stats_first_accuracy", "candidate"],
        ascending=[True, False, True],
    ).head(12)
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "candidate_class": "V201 5x5 threshold grid crossed with control/delay_after_fourth",
        "thresholds": list(THRESHOLDS),
        "schedules": {key: list(value) for key, value in SCHEDULES.items()},
        "selection_segment": "validation_first_early",
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v225.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m门槛×末次补仓等待前沿 V225",
        "",
        "V225只测试预声明的5×5首单门槛网格，并与‘连续四次结算错误后跳过一个10m槽位’组合；V189跨资产margin补仓、单槽一单、等待结算和最多5次总尝试冻结。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五笔全错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        "容量合格内层前12条：",
        "",
        top.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v225.csv`；外层比较见 `nested_outer_comparison_v225.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V225.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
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
