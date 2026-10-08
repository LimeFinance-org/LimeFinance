#!/usr/bin/env python3
"""V189: nested score-margin guard for cross-asset retries.

V189 keeps V167's initial selector, opposite fallback, settlement ordering and
five-total-attempt controller.  After a settled loss it considers the other
asset only when that asset has the same model direction and its score is not
materially below the ordinary current-direction candidate.  The margin and a
small set of retry positions/asset scopes are selected only on the earliest
validation sub-segment; later validation, old OOS and recent data are
holdouts.

This is deliberately a low-dimensional robustness check, not a search over
symbols, indicators or hindsight-selected failure timestamps.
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


RESULTS_DIR = MODULE_DIR / "results_v189"
TARGET_INITIAL_PER_DAY = 40.0
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")

# A route position is the zero-based action slot for attempts 2--5.
CONFIGS = (
    {"name": "baseline_v167", "mode": "none", "positions": ()},
    {"name": "any_after1", "mode": "any", "positions": (0, 1, 2, 3)},
    {"name": "any_after2", "mode": "any", "positions": (1, 2, 3)},
    {"name": "eth_after1", "mode": "eth", "positions": (0, 1, 2, 3)},
    {"name": "btc_after1", "mode": "btc", "positions": (0, 1, 2, 3)},
    {"name": "eth_after2", "mode": "eth", "positions": (1, 2, 3)},
    {"name": "eth_fourth", "mode": "eth", "positions": (2,)},
)
MARGINS = (0.00, 0.01, 0.02, 0.04, 0.06, 0.08)


def _config_name(config: dict, margin: float) -> str:
    return f"{config['name']}_m{margin:.2f}"


def _chooser(config: dict, margin: float):
    """Return a causal retry chooser for one fixed predeclared candidate."""

    mode = str(config["mode"])
    positions = set(int(item) for item in config["positions"])

    def choose(prepared, time_index, action, previous_direction, previous_symbol):
        # Keep the frozen V167 path for all positions not explicitly changed.
        if action == "current" or mode == "none":
            return v173.v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                "current",
                previous_direction,
                previous_symbol,
            )

        context = prepared["context"]
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        symbols = context.symbols[lo:hi]
        base_preds = prepared["base_preds"][lo:hi]
        scores = prepared["scores"][lo:hi]
        gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
        current = v173.v162._choose(
            prepared,
            time_index,
            "current",
            previous_direction,
            previous_symbol,
        )

        # The scope condition is fixed before any holdout is evaluated.
        scope_ok = (
            mode == "any"
            or (mode == "eth" and previous_symbol == "ETHUSDT")
            or (mode == "btc" and previous_symbol == "BTCUSDT")
        )
        if not scope_ok:
            return v173.v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                "current",
                previous_direction,
                previous_symbol,
            )

        alternate = (
            gate
            & (symbols != previous_symbol)
            & (base_preds == int(previous_direction))
            & pd.notna(pd.Series(scores)).to_numpy()
            & (scores >= v173.v162.RETRY_THRESHOLD)
        )
        choices = pd.Series(alternate).to_numpy().nonzero()[0]
        if len(choices) == 0:
            return v173.v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                "current",
                previous_direction,
                previous_symbol,
            )

        alternate_local = int(choices[scores[choices].argmax()])
        alternate_index = lo + alternate_local
        alternate_score = float(scores[alternate_local])
        current_score = (
            float(scores[current - lo]) if current >= lo and current < hi else float("-inf")
        )
        if alternate_score + float(margin) >= current_score:
            return alternate_index
        return v173.v167._choose_with_opposite_fallback(
            prepared,
            time_index,
            "current",
            previous_direction,
            previous_symbol,
        )

    return choose


def _simulate(frame: pd.DataFrame, config: dict, margin: float):
    """Replay V173 with one temporary, causal chooser."""

    old_choose = v173._choose
    v173._choose = _chooser(config, margin)
    try:
        route = tuple(
            "alternate_margin" if index in set(config["positions"]) else "current"
            for index in range(4)
        )
        # The temporary action name is interpreted by the closure above; the
        # route itself remains exactly four retry decisions.
        return v173._simulate(frame, route)
    finally:
        v173._choose = old_choose


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _row(name: str, config: dict, margin: float, frame: pd.DataFrame) -> dict:
    stats, _ = _simulate(frame, config, margin)
    return {
        "candidate": name,
        "mode": config["mode"],
        "positions": "/".join(str(int(item) + 2) for item in config["positions"]) or "none",
        "margin": float(margin),
        **_prefix("stats", stats),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v173._load_segments()
    validation_early, validation_late = v173.v92._split_validation(
        segments["validation_first"]
    )
    holdout_frames = {
        "validation_first_late": validation_late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }

    config_by_name = {str(item["name"]): item for item in CONFIGS}
    inner_rows = []
    for config in CONFIGS:
        for margin in MARGINS:
            name = _config_name(config, margin)
            inner_rows.append(_row(name, config, margin, validation_early))
    inner = pd.DataFrame(inner_rows)

    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "margin",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_config_name = selected_name.rsplit("_m", 1)[0]
    selected_margin = float(selected["margin"])
    selected_config = config_by_name[selected_config_name]

    outer_rows = []
    for holdout, frame in holdout_frames.items():
        baseline_stats, _ = _simulate(frame, config_by_name["baseline_v167"], 0.0)
        candidate_stats, _ = _simulate(frame, selected_config, selected_margin)
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate_stats),
                **_prefix("baseline", baseline_stats),
            }
        )
    outer = pd.DataFrame(outer_rows)

    capacity_ok = bool(
        outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    no_worse = bool(
        (
            outer["candidate_failed_campaigns"]
            <= outer["baseline_failed_campaigns"]
        ).all()
        and (
            outer["candidate_incomplete_campaigns"]
            <= outer["baseline_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            outer["candidate_failed_campaigns"]
            < outer["baseline_failed_campaigns"]
        ).any()
        or (
            outer["candidate_incomplete_campaigns"]
            < outer["baseline_incomplete_campaigns"]
        ).any()
    )
    guard = bool(capacity_ok and no_worse and strict)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    inner["promoted"] = inner["candidate"].eq(
        selected_name if guard else "baseline_v167_m0.00"
    ).astype(int)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["outer_guard"] = int(guard)

    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v189.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_holdout_comparison_v189.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_segment": "earliest half of validation_first",
        "holdouts": list(HOLDOUTS),
        "configs": list(CONFIGS),
        "margins": list(MARGINS),
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "promoted": selected_name if guard else "baseline_v167",
    }
    (RESULTS_DIR / "run_metadata_v189.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m补仓跨资产分数差保护探针 V189",
        "",
        "V189只在补仓时比较另一资产的同向候选与普通当前方向候选；另一资产分数低于当前候选超过固定 margin 时不切换。首单、V167反向回退、结算等待、单槽一单和最多5次总尝试全部冻结。",
        f"最早验证子段选择：`{selected_name}`；候选数：`{len(inner)}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v167'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整的最早验证前沿见 `nested_early_frontier_v189.csv`；留出比较见 `nested_holdout_comparison_v189.csv`。",
        "该探针若外层失败，不把最早验证段的局部改善升级为执行规则。",
    ]
    (RESULTS_DIR / "REPORT_V189.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "promoted": selected_name if guard else "baseline_v167",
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
