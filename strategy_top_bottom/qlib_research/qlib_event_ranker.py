#!/usr/bin/env python3
"""Qlib event-level ranker for the top/bottom reversal research.

This is deliberately not a qrun portfolio example.  The trading object in
this project is a candidate event (symbol, completed signal candle, side),
and the execution simulator owns next-open fills, costs, same-symbol
non-overlap, stop-before-target and gap handling.  Qlib is used only for a
causal feature/label data handler and a LightGBM ranker.

Protocol
--------
* The fixed event structure, state filter and exit are chosen before the
  forward period is inspected: same_reclaim_w60 + range_or_aligned +
  mid_cat15_48h.
* June is the model-selection/development period.  Each June validation fold
  is trained only on earlier events, with a 480-bar purge.
* The July-August round6 period is frozen forward test data.  No forward
  outcome is used to choose the model, quantile or threshold.
* Qlib's DataHandlerLP.from_df and DatasetH are used for the event table;
  Qlib's LGBModel is used with fixed conservative parameters.

It is research code only and never places live orders.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


HERE = Path(__file__).resolve().parent
STRATEGY_DIR = HERE.parent
ROOT = STRATEGY_DIR.parent
sys.path.insert(0, str(STRATEGY_DIR))

import ranked_top_bottom_research as r  # noqa: E402


try:
    import qlib  # noqa: E402
    from qlib.contrib.model.gbdt import LGBModel  # noqa: E402
    from qlib.data.dataset import DataHandlerLP, DatasetH  # noqa: E402
    from qlib.data.dataset.handler import DataHandlerLP as DataHandlerLPBase  # noqa: E402
    from qlib.workflow import R  # noqa: E402
except ImportError as exc:  # pragma: no cover - exercised by the user environment
    raise SystemExit(
        "Qlib is not installed in this Python environment. Run "
        ".venv_qlib\\Scripts\\python.exe -m pip install pyqlib and rerun."
    ) from exc


HIST_DATA = ROOT / "kline_pretest_2026_06"
FORWARD_DATA = ROOT / "kline_rolling_round6_day1"
HIST_EVENTS = STRATEGY_DIR / "results_cross_period" / "history_events.csv"
HIST_CACHE = STRATEGY_DIR / "results_cross_period" / "history_labels_and_exits.npz"
FORWARD_EVENTS = STRATEGY_DIR / "results_ranked" / "ranked_candidate_events.csv"
FORWARD_CACHE = STRATEGY_DIR / "results_ranked" / "ranked_labels_and_exits.npz"
OUT = HERE / "results"
OUT.mkdir(parents=True, exist_ok=True)
QLIB_PROVIDER = OUT / "qlib_provider"
QLIB_PROVIDER.mkdir(parents=True, exist_ok=True)

# These are frozen before reading any forward outcomes.
STRUCTURE_ID = "same_reclaim_w60"
STATE_MODE = "range_or_aligned"
EXIT_NAME = "mid_cat15_48h"
EXIT_INDEX = next(i for i, item in enumerate(r.EXIT_CONFIGS) if item["name"] == EXIT_NAME)
SCORE_QUANTILES = (0.20, 0.40, 0.50, 0.60, 0.70, 0.80)
MODEL_NAMES = ("qlib_lgbm", "ridge")
PURGE_MS = r.PURGE_BARS * r.STEP_MS

# Fixed before the run.  There is no forward-period hyperparameter search.
QLIB_PARAMS: dict[str, Any] = {
    "loss": "mse",
    "num_boost_round": 160,
    "early_stopping_rounds": 0,
    "learning_rate": 0.03,
    "num_leaves": 15,
    "max_depth": 5,
    "min_child_samples": 100,
    "feature_fraction": 0.80,
    "bagging_fraction": 0.80,
    "bagging_freq": 1,
    "reg_alpha": 0.20,
    "reg_lambda": 1.00,
    "num_threads": 4,
    "seed": 20260812,
    "feature_fraction_seed": 20260812,
    "bagging_seed": 20260812,
    "verbosity": -1,
}


def qlib_init() -> None:
    """Initialize Qlib without creating an MLflow experiment.

    Qlib's LGBModel logs every LightGBM metric through its workflow recorder.
    That recorder is unnecessary for this deterministic batch test and recent
    MLflow versions reject the legacy local file store.  A no-op logger keeps
    the model/data APIs intact while keeping the run self-contained.
    """

    qlib.init(provider_uri=str(QLIB_PROVIDER), logging_level=50)
    R.log_metrics = lambda *args, **kwargs: None


def load_period(event_path: Path, cache_path: Path) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    events = pd.read_csv(event_path)
    cache = np.load(cache_path)
    labels = cache["labels"]
    exits = cache["exits"]
    if len(events) != len(labels) or labels.shape != exits.shape:
        raise RuntimeError(f"cache mismatch: {event_path}")
    return events, labels, exits


def period_bounds(events: pd.DataFrame) -> tuple[int, int]:
    times = events.signal_time.to_numpy(np.int64)
    return int(times.min()), int(times.max()) + r.STEP_MS


def fixed_events(events: pd.DataFrame, labels: np.ndarray) -> tuple[pd.DataFrame, np.ndarray]:
    """Keep the predeclared structure and rows with a complete label."""

    mask = (events.structure_id.to_numpy() == STRUCTURE_ID) & np.isfinite(labels[:, EXIT_INDEX])
    indices = np.flatnonzero(mask)
    if len(indices) < 1000:
        raise RuntimeError(f"too few fixed events: {len(indices)}")
    return events, indices


def qlib_frame(events: pd.DataFrame, labels: np.ndarray, indices: np.ndarray) -> tuple[pd.DataFrame, dict[tuple[pd.Timestamp, str], int]]:
    """Build Qlib's feature/label frame and a lossless row lookup."""

    subset = events.iloc[indices]
    x = subset.loc[:, list(r.FEATURES)].to_numpy(float)
    y = labels[indices, EXIT_INDEX].astype(float)
    finite = np.isfinite(x).all(axis=1) & np.isfinite(y)
    indices = indices[finite]
    subset = events.iloc[indices]
    x = subset.loc[:, list(r.FEATURES)].to_numpy(float)
    y = labels[indices, EXIT_INDEX].astype(float)

    dt = pd.to_datetime(subset.signal_time.to_numpy(np.int64), unit="ms", utc=True).tz_localize(None)
    instrument = subset.symbol.astype(str).to_numpy()
    index = pd.MultiIndex.from_arrays([dt, instrument], names=["datetime", "instrument"])
    if index.has_duplicates:
        duplicate_count = int(index.duplicated(keep="first").sum())
        raise RuntimeError(f"fixed event table has {duplicate_count} duplicate datetime/instrument rows")
    columns = pd.MultiIndex.from_tuples(
        [("feature", name) for name in r.FEATURES] + [("label", "target")]
    )
    frame = pd.DataFrame(np.column_stack([x, y]), index=index, columns=columns).sort_index()
    lookup = {(key[0], str(key[1])): int(row) for key, row in zip(index, indices, strict=True)}
    return frame, lookup


def qlib_dataset(frame: pd.DataFrame, train_start: int, train_end: int, predict_start: int, predict_end: int) -> DatasetH:
    """Create a causal Qlib DatasetH with an exclusive train boundary."""

    train_begin = pd.to_datetime(train_start, unit="ms", utc=True).tz_localize(None)
    train_finish = pd.to_datetime(train_end, unit="ms", utc=True).tz_localize(None) - pd.Timedelta(1, unit="ns")
    predict_begin = pd.to_datetime(predict_start, unit="ms", utc=True).tz_localize(None)
    predict_finish = pd.to_datetime(predict_end, unit="ms", utc=True).tz_localize(None) - pd.Timedelta(1, unit="ns")
    handler = DataHandlerLP.from_df(frame)
    return DatasetH(
        handler=handler,
        segments={
            "train": (train_begin, train_finish),
            "predict": (predict_begin, predict_finish),
        },
    )


def series_to_scores(series: pd.Series, events: pd.DataFrame, lookup: dict[tuple[pd.Timestamp, str], int]) -> np.ndarray:
    scores = np.full(len(events), np.nan, dtype=float)
    for key, value in series.items():
        row = lookup.get((pd.Timestamp(key[0]), str(key[1])))
        if row is not None:
            scores[row] = float(value)
    return scores


def fit_qlib(
    events: pd.DataFrame,
    labels: np.ndarray,
    frame: pd.DataFrame,
    lookup: dict[tuple[pd.Timestamp, str], int],
    train_start: int,
    train_end: int,
    predict_start: int,
    predict_end: int,
) -> tuple[Any, np.ndarray, np.ndarray]:
    dataset = qlib_dataset(frame, train_start, train_end, predict_start, predict_end)
    train_df = dataset.prepare("train", col_set=["feature", "label"], data_key=DataHandlerLPBase.DK_L)
    if len(train_df) < 1000:
        raise RuntimeError(f"Qlib train segment too small: {len(train_df)}")
    model = LGBModel(**QLIB_PARAMS)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(dataset, verbose_eval=False)
    train_pred = model.predict(dataset, segment="train")
    predict_pred = model.predict(dataset, segment="predict")
    return model, series_to_scores(train_pred, events, lookup), series_to_scores(predict_pred, events, lookup)


def fit_ridge(
    events: pd.DataFrame,
    labels: np.ndarray,
    train_indices: np.ndarray,
    predict_indices: np.ndarray,
) -> tuple[Any, np.ndarray, np.ndarray]:
    valid = np.isfinite(labels[train_indices, EXIT_INDEX])
    train_indices = train_indices[valid]
    x_train = events.loc[train_indices, list(r.FEATURES)].to_numpy(float)
    y_train = np.clip(labels[train_indices, EXIT_INDEX].astype(float), -0.12, 0.08)
    finite = np.isfinite(x_train).all(axis=1) & np.isfinite(y_train)
    train_indices = train_indices[finite]
    x_train = x_train[finite]
    y_train = y_train[finite]
    if len(train_indices) < 1000:
        raise RuntimeError(f"Ridge train segment too small: {len(train_indices)}")
    model = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(x_train, y_train)
    train_scores = np.full(len(events), np.nan, dtype=float)
    train_scores[train_indices] = model.predict(x_train)
    predict_scores = np.full(len(events), np.nan, dtype=float)
    if len(predict_indices):
        x_pred = events.loc[predict_indices, list(r.FEATURES)].to_numpy(float)
        finite_pred = np.isfinite(x_pred).all(axis=1)
        predict_scores[predict_indices[finite_pred]] = model.predict(x_pred[finite_pred])
    return model, train_scores, predict_scores


def train_state_mask(events: pd.DataFrame, scores: np.ndarray, train_mask: np.ndarray) -> np.ndarray:
    state = r.state_mask(events, STATE_MODE)
    return train_mask & (events.structure_id.to_numpy() == STRUCTURE_ID) & state & np.isfinite(scores)


def threshold_for(scores: np.ndarray, mask: np.ndarray, quantile: float) -> float:
    values = scores[mask]
    if len(values) < 100:
        raise RuntimeError(f"too few score calibration rows: {len(values)}")
    return float(np.quantile(values, quantile))


def candidate_mask(events: pd.DataFrame, scores: np.ndarray, threshold: float, start: int, end: int) -> np.ndarray:
    return (
        (events.structure_id.to_numpy() == STRUCTURE_ID)
        & r.state_mask(events, STATE_MODE)
        & (events.signal_time.to_numpy(np.int64) >= start)
        & (events.signal_time.to_numpy(np.int64) < end)
        & np.isfinite(scores)
        & (scores >= threshold)
    )


def metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, scores: np.ndarray, threshold: float, start: int, end: int) -> dict[str, Any]:
    mask = candidate_mask(events, scores, threshold, start, end)
    return r.metric_for_full_days(events, labels, exits, mask, EXIT_INDEX, start, end)


def make_folds(start: int, end: int) -> list[dict[str, int]]:
    span = end - start
    return [
        {"fold": 1, "train_start": start, "val_start": start + span * 2 // 10 + PURGE_MS, "val_end": start + span * 4 // 10},
        {"fold": 2, "train_start": start, "val_start": start + span * 4 // 10 + PURGE_MS, "val_end": start + span * 6 // 10},
        {"fold": 3, "train_start": start, "val_start": start + span * 6 // 10 + PURGE_MS, "val_end": start + span * 8 // 10},
    ]


def fold_table(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, frame: pd.DataFrame, lookup: dict[tuple[pd.Timestamp, str], int], start: int, end: int) -> pd.DataFrame:
    times = events.signal_time.to_numpy(np.int64)
    rows: list[dict[str, Any]] = []
    for fold in make_folds(start, end):
        train_mask = (times >= fold["train_start"]) & (times < fold["val_start"] - PURGE_MS)
        val_mask = (times >= fold["val_start"]) & (times < fold["val_end"])
        train_indices = np.flatnonzero(train_mask & (events.structure_id.to_numpy() == STRUCTURE_ID))
        val_indices = np.flatnonzero(val_mask & (events.structure_id.to_numpy() == STRUCTURE_ID))
        if len(train_indices) < 1000 or len(val_indices) < 100:
            raise RuntimeError(f"fold {fold['fold']} too small: train={len(train_indices)} val={len(val_indices)}")
        models = {}
        models["qlib_lgbm"] = fit_qlib(events, labels, frame, lookup, fold["train_start"], fold["val_start"] - PURGE_MS, fold["val_start"], fold["val_end"])
        models["ridge"] = fit_ridge(events, labels, train_indices, val_indices)
        for model_name, (_, train_scores, val_scores) in models.items():
            state_train = train_state_mask(events, train_scores, train_mask)
            for quantile in SCORE_QUANTILES:
                threshold = threshold_for(train_scores, state_train, quantile)
                stats = metric(events, labels, exits, val_scores, threshold, fold["val_start"], fold["val_end"])
                rows.append(
                    {
                        "model": model_name,
                        "fold": fold["fold"],
                        "structure_id": STRUCTURE_ID,
                        "state_mode": STATE_MODE,
                        "exit_name": EXIT_NAME,
                        "score_quantile": quantile,
                        "score_threshold": threshold,
                        **stats,
                    }
                )
        print(f"completed fold {fold['fold']} train={len(train_indices)} val={len(val_indices)}", flush=True)
    return pd.DataFrame(rows)


def choose_model(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["model", "score_quantile"], as_index=False).agg(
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


CURRENT_SELECTIONS: dict[str, pd.Series]


def write_report(result: dict[str, Any]) -> None:
    selected = result["selected"]
    lines = [
        "# Qlib 事件级研究结果",
        "",
        "本实验把 Qlib 限定为事件级特征/标签处理和 LightGBM 排序器；成交、成本、同币不重叠和止损优先仍由原有模拟器执行。没有使用 Qlib 默认的股票组合回测。",
        "",
        f"固定结构：`{STRUCTURE_ID}`；状态过滤：`{STATE_MODE}`；退出：`{EXIT_NAME}`。这些在查看前向结果前已经固定。",
        "",
        "## 严格协议",
        "",
        "- 训练/选择期：2026 年 6 月；前向冻结期：round6 的 2026-07-05 至 2026-08-09（完整持仓窗口）。",
        "- 每个开发折只使用过去数据，并留出 480 根 3 分钟 K 线 purge；前向模型只用 6 月数据拟合。",
        "- 报表中的净利润是逐笔净收益百分点之和，不是账户复利收益；真实账户还要考虑杠杆、资金费、保证金和强平。",
        "",
        "## 结论",
        "",
        f"开发期选中的模型：`{selected['model']}`，分位阈值：`q={selected['score_quantile']}`。",
        f"严格开发选择的 headline 前向胜率：{result['forward_selected']['win_rate_pct']:.2f}%；净收益和：{result['forward_selected']['net_sum_pct']:.2f}pp；最大回撤：{result['forward_selected']['max_drawdown_pct']:.2f}pp；日均信号：{result['forward_selected']['signals_per_day']:.2f}；最少完整日信号：{result['forward_selected']['signals_min_day']}。",
        f"Qlib-LGBM 自己在开发期选中的分位前向胜率：{result['forward_all_models']['qlib_lgbm']['selected']['stats']['win_rate_pct']:.2f}%；净收益和：{result['forward_all_models']['qlib_lgbm']['selected']['stats']['net_sum_pct']:.2f}pp；最大回撤：{result['forward_all_models']['qlib_lgbm']['selected']['stats']['max_drawdown_pct']:.2f}pp；日均信号：{result['forward_all_models']['qlib_lgbm']['selected']['stats']['signals_per_day']:.2f}。",
        "",
        "如果前向净收益为负，Qlib 不能被视为已经改善策略，也不能直接用于实盘。这里的价值是提供可复现的非线性排序实验接口；下一步应继续扩大独立市场阶段，并将尾部损失、资金费和账户级保证金纳入标签/模拟器。",
        "",
        "完整逐折结果见 `folds.csv`，前向逐模型/阈值结果见 `forward_comparison.csv`。",
    ]
    (OUT / "QLIB_RESEARCH_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    global CURRENT_SELECTIONS
    qlib_init()
    history_events, history_labels, history_exits = load_period(HIST_EVENTS, HIST_CACHE)
    forward_events, forward_labels, forward_exits = load_period(FORWARD_EVENTS, FORWARD_CACHE)
    _, history_indices = fixed_events(history_events, history_labels)
    _, forward_indices = fixed_events(forward_events, forward_labels)
    history_start, history_end = period_bounds(history_events)
    forward_start, forward_raw_end = period_bounds(forward_events)
    forward_end = forward_raw_end - int(r.EXIT_CONFIGS[EXIT_INDEX]["hold"]) * r.STEP_MS
    audit = json.loads(r.AUDIT.read_text(encoding="utf-8"))
    forward_start = max(forward_start, int(audit["study_start_ms"]))

    print(f"history fixed events={len(history_indices)} forward fixed events={len(forward_indices)}", flush=True)
    history_frame, history_lookup = qlib_frame(history_events, history_labels, history_indices)
    folds = fold_table(history_events, history_labels, history_exits, history_frame, history_lookup, history_start, history_end)
    folds.to_csv(OUT / "folds.csv", index=False)
    summary, selected = choose_model(folds)
    summary.to_csv(OUT / "development_summary.csv", index=False)
    # Select one development configuration per model so the comparison remains
    # visible even if only one model is feasible.
    CURRENT_SELECTIONS = {}
    for model_name in MODEL_NAMES:
        pool = summary[summary.model == model_name]
        feasible = pool[pool.frequency_ok & pool.win_rate_ok & pool.positive_ok]
        pool = feasible if not feasible.empty else pool[pool.frequency_ok & pool.win_rate_ok]
        if pool.empty:
            pool = summary[summary.model == model_name]
        CURRENT_SELECTIONS[model_name] = pool.sort_values(
            ["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"],
            ascending=[False, False, False, False],
            kind="stable",
        ).iloc[0]
    # The model that wins the predeclared development ranking is used for the
    # headline forward result.  No forward metric participates in this choice.
    selected_model_name = str(selected.model)
    selected_for_forward = CURRENT_SELECTIONS[selected_model_name]

    forward_frame, forward_lookup = qlib_frame(forward_events, forward_labels, forward_indices)
    forward_rows: list[dict[str, Any]] = []
    model_outputs: dict[str, dict[str, Any]] = {}
    for model_name in MODEL_NAMES:
        train_end = history_end - PURGE_MS
        train_mask = (history_events.signal_time.to_numpy(np.int64) >= history_start) & (history_events.signal_time.to_numpy(np.int64) < train_end) & (history_events.structure_id.to_numpy() == STRUCTURE_ID)
        train_indices = np.flatnonzero(train_mask)
        if model_name == "qlib_lgbm":
            _, hist_train_scores, current_scores = fit_qlib_forward_only(
                history_events, history_labels, history_frame, history_lookup,
                forward_events, forward_frame, forward_lookup,
                history_start, train_end, forward_start, forward_end,
            )
        else:
            model, hist_train_scores, _ = fit_ridge(history_events, history_labels, train_indices, np.array([], dtype=np.int64))
            current_indices = np.flatnonzero((forward_events.signal_time.to_numpy(np.int64) >= forward_start) & (forward_events.signal_time.to_numpy(np.int64) < forward_end) & (forward_events.structure_id.to_numpy() == STRUCTURE_ID))
            x_current = forward_events.loc[current_indices, list(r.FEATURES)].to_numpy(float)
            finite_current = np.isfinite(x_current).all(axis=1)
            current_scores = np.full(len(forward_events), np.nan, dtype=float)
            current_scores[current_indices[finite_current]] = model.predict(x_current[finite_current])
        state_train = train_state_mask(history_events, hist_train_scores, train_mask)
        selected_quantile = float(CURRENT_SELECTIONS[model_name].score_quantile)
        grid_rows: list[dict[str, Any]] = []
        for quantile in SCORE_QUANTILES:
            threshold = threshold_for(hist_train_scores, state_train, quantile)
            stats = metric(forward_events, forward_labels, forward_exits, current_scores, threshold, forward_start, forward_end)
            row = {
                "model": model_name,
                "score_quantile": quantile,
                "score_threshold": threshold,
                "selected_on_development": bool(quantile == selected_quantile),
                **stats,
            }
            forward_rows.append(row)
            grid_rows.append({"score_quantile": quantile, "score_threshold": threshold, "stats": stats})
        selected_row = next(row for row in grid_rows if row["score_quantile"] == selected_quantile)
        model_outputs[model_name] = {"selected": selected_row, "grid": grid_rows}

    forward_comparison = pd.DataFrame(forward_rows)
    forward_comparison.to_csv(OUT / "forward_comparison.csv", index=False)
    selected_stats = model_outputs[selected_model_name]["selected"]["stats"]
    result = {
        "status": "PASS",
        "study": "qlib_event_ranker_top_bottom",
        "fixed_structure": STRUCTURE_ID,
        "fixed_state": STATE_MODE,
        "fixed_exit": EXIT_NAME,
        "history_data": str(HIST_DATA),
        "forward_data": str(FORWARD_DATA),
        "history_fixed_events": int(len(history_indices)),
        "forward_fixed_events": int(len(forward_indices)),
        "history_start": pd.to_datetime(history_start, unit="ms", utc=True).isoformat(),
        "history_end": pd.to_datetime(history_end, unit="ms", utc=True).isoformat(),
        "forward_start": pd.to_datetime(forward_start, unit="ms", utc=True).isoformat(),
        "forward_complete_end": pd.to_datetime(forward_end, unit="ms", utc=True).isoformat(),
        "development_selected": selected.to_dict(),
        "selected": {"model": selected_model_name, "score_quantile": float(selected_for_forward.score_quantile)},
        "forward_selected": selected_stats,
        "forward_all_models": model_outputs,
        "target_met": bool(selected_stats["signals_min_day"] >= 50 and selected_stats["win_rate_pct"] >= 70.0 and selected_stats["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
        "qlib_version": getattr(qlib, "__version__", "unknown"),
        "qlib_params": QLIB_PARAMS,
        "notes": [
            "Qlib is used for DataHandlerLP/DatasetH and LGBModel only; the execution simulator remains unchanged.",
            "No forward labels are used for model, quantile or threshold selection.",
            "The headline result is a research result, not authorization for live orders.",
        ],
    }
    (OUT / "qlib_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    write_report(result)
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


def fit_qlib_forward_only(
    history_events: pd.DataFrame,
    history_labels: np.ndarray,
    history_frame: pd.DataFrame,
    history_lookup: dict[tuple[pd.Timestamp, str], int],
    forward_events: pd.DataFrame,
    forward_frame: pd.DataFrame,
    forward_lookup: dict[tuple[pd.Timestamp, str], int],
    train_start: int,
    train_end: int,
    forward_start: int,
    forward_end: int,
) -> tuple[Any, np.ndarray, np.ndarray]:
    """Fit on history and predict a separate forward DataHandler frame."""

    train_dataset = qlib_dataset(history_frame, train_start, train_end, train_start, train_end)
    model = LGBModel(**QLIB_PARAMS)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(train_dataset, verbose_eval=False)
    hist_train = model.predict(train_dataset, segment="predict")
    forward_handler = DataHandlerLP.from_df(forward_frame)
    forward_dataset = DatasetH(
        handler=forward_handler,
        segments={
            "predict": (
                pd.to_datetime(forward_start, unit="ms", utc=True).tz_localize(None),
                pd.to_datetime(forward_end, unit="ms", utc=True).tz_localize(None) - pd.Timedelta(1, unit="ns"),
            )
        },
    )
    forward_pred = model.predict(forward_dataset, segment="predict")
    return model, series_to_scores(hist_train, history_events, history_lookup), series_to_scores(forward_pred, forward_events, forward_lookup)


if __name__ == "__main__":
    main()
