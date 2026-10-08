#!/usr/bin/env python3
"""Causal Qlib tail-penalty experiment.

The first Qlib experiment ranked the raw post-cost event return.  This script
tests one predeclared extension: train the same Qlib LightGBM ranker on a
tail-penalized utility, then evaluate every selected event with the original
post-cost label.  The penalty grid and quantile grid are fixed before the
forward period is read.

This does not claim that a loss penalty is a stop-loss.  It only tests whether
the model can avoid a portion of the -15% catastrophe-stop outcomes while
retaining at least 50 complete-day signals.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import qlib_event_ranker as q  # noqa: E402


HERE = Path(__file__).resolve().parent
STRATEGY_DIR = HERE.parent
ROOT = STRATEGY_DIR.parent
HIST_EVENTS = STRATEGY_DIR / "results_cross_period" / "history_events.csv"
HIST_CACHE = STRATEGY_DIR / "results_cross_period" / "history_labels_and_exits.npz"
FORWARD_EVENTS = STRATEGY_DIR / "results_ranked" / "ranked_candidate_events.csv"
FORWARD_CACHE = STRATEGY_DIR / "results_ranked" / "ranked_labels_and_exits.npz"
OUT = HERE / "tail_guard_results"
OUT.mkdir(parents=True, exist_ok=True)

# Predeclared, compact grid.  The forward period is never used to choose one.
PENALTIES = (0.25, 0.50, 1.00, 1.50)
SCORE_QUANTILES = (0.40, 0.50, 0.60, 0.70)
TAIL_CUTOFF = -0.02


def transformed_labels(labels: np.ndarray, indices: np.ndarray, penalty: float) -> np.ndarray:
    """Return a label matrix with only the selected exit column transformed."""

    out = np.full_like(labels, np.nan, dtype=float)
    raw = labels[:, q.EXIT_INDEX].astype(float)
    utility = raw - float(penalty) * np.maximum(-raw + TAIL_CUTOFF, 0.0)
    out[:, q.EXIT_INDEX] = utility
    out[indices, q.EXIT_INDEX] = utility[indices]
    return out


def state_train_mask(events: pd.DataFrame, scores: np.ndarray, times: np.ndarray, start: int, end: int) -> np.ndarray:
    train = (times >= start) & (times < end) & (events.structure_id.to_numpy() == q.STRUCTURE_ID)
    return train & q.r.state_mask(events, q.STATE_MODE) & np.isfinite(scores)


def evaluate_folds(
    events: pd.DataFrame,
    labels: np.ndarray,
    exits: np.ndarray,
    fixed_indices: np.ndarray,
    start: int,
    end: int,
) -> pd.DataFrame:
    times = events.signal_time.to_numpy(np.int64)
    rows: list[dict[str, Any]] = []
    for penalty in PENALTIES:
        train_labels = transformed_labels(labels, fixed_indices, penalty)
        frame, lookup = q.qlib_frame(events, train_labels, fixed_indices)
        for fold in q.make_folds(start, end):
            train_end = fold["val_start"] - q.PURGE_MS
            train_mask = (times >= fold["train_start"]) & (times < train_end) & (events.structure_id.to_numpy() == q.STRUCTURE_ID)
            val_indices = np.flatnonzero((times >= fold["val_start"]) & (times < fold["val_end"]) & (events.structure_id.to_numpy() == q.STRUCTURE_ID))
            _, train_scores, val_scores = q.fit_qlib(
                events,
                train_labels,
                frame,
                lookup,
                fold["train_start"],
                train_end,
                fold["val_start"],
                fold["val_end"],
            )
            state_mask = state_train_mask(events, train_scores, times, fold["train_start"], train_end)
            if state_mask.sum() < 1000 or len(val_indices) < 100:
                raise RuntimeError(f"fold too small: penalty={penalty} fold={fold['fold']}")
            for quantile in SCORE_QUANTILES:
                threshold = q.threshold_for(train_scores, state_mask, quantile)
                mask = q.candidate_mask(events, val_scores, threshold, fold["val_start"], fold["val_end"])
                stats = q.r.metric_for_full_days(events, labels, exits, mask, q.EXIT_INDEX, fold["val_start"], fold["val_end"])
                rows.append(
                    {
                        "penalty": penalty,
                        "tail_cutoff": TAIL_CUTOFF,
                        "fold": fold["fold"],
                        "score_quantile": quantile,
                        "score_threshold": threshold,
                        **stats,
                    }
                )
        print(f"completed penalty={penalty}", flush=True)
    return pd.DataFrame(rows)


def summarize(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["penalty", "score_quantile"], as_index=False).agg(
        fold_count=("fold", "count"),
        mean_win_rate_pct=("win_rate_pct", "mean"),
        min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"),
        min_net_sum_pct=("net_sum_pct", "min"),
        mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"),
        mean_signals_per_day=("signals_per_day", "mean"),
        min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"),
        worst_trade_pct=("worst_trade_pct", "min"),
        p05_trade_pct=("p05_trade_pct", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_sum_pct > 0.0
    summary["risk_score"] = summary.min_net_sum_pct - 0.20 * summary.max_drawdown_pct
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"],
        ascending=[False, False, False, False],
        kind="stable",
    ).iloc[0]
    return summary, selected


def main() -> None:
    q.qlib_init()
    history_events, history_labels, history_exits = q.load_period(HIST_EVENTS, HIST_CACHE)
    forward_events, forward_labels, forward_exits = q.load_period(FORWARD_EVENTS, FORWARD_CACHE)
    _, history_indices = q.fixed_events(history_events, history_labels)
    _, forward_indices = q.fixed_events(forward_events, forward_labels)
    history_start, history_end = q.period_bounds(history_events)
    forward_start, forward_raw_end = q.period_bounds(forward_events)
    forward_end = forward_raw_end - int(q.r.EXIT_CONFIGS[q.EXIT_INDEX]["hold"]) * q.r.STEP_MS
    audit = json.loads(q.r.AUDIT.read_text(encoding="utf-8"))
    forward_start = max(forward_start, int(audit["study_start_ms"]))

    detail = evaluate_folds(history_events, history_labels, history_exits, history_indices, history_start, history_end)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary, selected = summarize(detail)
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development selected", selected.to_dict(), flush=True)

    # Fit each predeclared penalty once on June, then evaluate the whole fixed
    # quantile grid on the frozen forward period.  The selected row is marked
    # from June only; the other rows are diagnostic, not a second selection.
    forward_frame, forward_lookup = q.qlib_frame(forward_events, forward_labels, forward_indices)
    train_end = history_end - q.PURGE_MS
    train_times = history_events.signal_time.to_numpy(np.int64)
    train_mask = (train_times >= history_start) & (train_times < train_end) & (history_events.structure_id.to_numpy() == q.STRUCTURE_ID)
    forward_rows: list[dict[str, Any]] = []
    forward_models: dict[str, Any] = {}
    for penalty in PENALTIES:
        train_labels = transformed_labels(history_labels, history_indices, penalty)
        history_frame, history_lookup = q.qlib_frame(history_events, train_labels, history_indices)
        _, train_scores, forward_scores = q.fit_qlib_forward_only(
            history_events,
            train_labels,
            history_frame,
            history_lookup,
            forward_events,
            forward_frame,
            forward_lookup,
            history_start,
            train_end,
            forward_start,
            forward_end,
        )
        state_mask = state_train_mask(history_events, train_scores, train_times, history_start, train_end)
        grid: list[dict[str, Any]] = []
        for quantile in SCORE_QUANTILES:
            threshold = q.threshold_for(train_scores, state_mask, quantile)
            stats = q.metric(forward_events, forward_labels, forward_exits, forward_scores, threshold, forward_start, forward_end)
            row = {
                "penalty": penalty,
                "score_quantile": quantile,
                "score_threshold": threshold,
                "selected_on_development": bool(penalty == float(selected.penalty) and quantile == float(selected.score_quantile)),
                **stats,
            }
            forward_rows.append(row)
            grid.append(row)
        forward_models[str(penalty)] = grid

    forward = pd.DataFrame(forward_rows)
    forward.to_csv(OUT / "forward_comparison.csv", index=False)
    selected_forward_row = forward[(forward.penalty == float(selected.penalty)) & (forward.score_quantile == float(selected.score_quantile))].iloc[0]
    result = {
        "status": "PASS",
        "study": "qlib_tail_penalty_top_bottom",
        "fixed_structure": q.STRUCTURE_ID,
        "fixed_state": q.STATE_MODE,
        "fixed_exit": q.EXIT_NAME,
        "tail_cutoff": TAIL_CUTOFF,
        "penalties": PENALTIES,
        "score_quantiles": SCORE_QUANTILES,
        "history_fixed_events": int(len(history_indices)),
        "forward_fixed_events": int(len(forward_indices)),
        "development_selected": selected.to_dict(),
        "forward_selected": selected_forward_row.to_dict(),
        "forward_grid": forward_models,
        "target_met": bool(selected_forward_row.signals_min_day >= 50 and selected_forward_row.win_rate_pct >= 70.0 and selected_forward_row.net_sum_pct > 0.0),
        "real_orders_allowed": False,
        "notes": [
            "Penalty and quantile are selected only from the June rolling folds.",
            "Forward rows other than selected_on_development are diagnostic and were not used to choose the headline result.",
            "The actual execution label remains the original post-cost result with a 15% catastrophe stop and 48-hour cap.",
        ],
    }
    (OUT / "qlib_tail_guard_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# Qlib 尾部惩罚实验",
        "",
        f"固定结构：`{q.STRUCTURE_ID}`；状态：`{q.STATE_MODE}`；退出：`{q.EXIT_NAME}`；尾部阈值：`{TAIL_CUTOFF:.2%}`。",
        "",
        "模型在 6 月滚动折上只学习惩罚后的工具函数；前向期仍用原始净收益标签、下一根开盘、手续费/滑点和同币不重叠规则评估。",
        "",
        f"开发期选择：penalty={float(selected.penalty):.2f}, q={float(selected.score_quantile):.2f}。",
        f"冻结前向：胜率 {float(selected_forward_row.win_rate_pct):.2f}%，净收益和 {float(selected_forward_row.net_sum_pct):.2f}pp，最大回撤 {float(selected_forward_row.max_drawdown_pct):.2f}pp，日均信号 {float(selected_forward_row.signals_per_day):.2f}，最少完整日信号 {int(selected_forward_row.signals_min_day)}。",
        "",
        "如果 headline 前向净收益仍为负，尾部惩罚没有达到实盘候选标准；即使某个诊断分位在前向转正，也不能反向用它替代开发期选择。",
        "",
        "逐折结果：`development_folds.csv`；冻结期网格：`forward_comparison.csv`。",
    ]
    (OUT / "QLIB_TAIL_GUARD_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
