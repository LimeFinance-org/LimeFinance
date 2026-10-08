#!/usr/bin/env python3
"""Strict causal development selection for the auxiliary-rich ranker.

Every fold fits on rows before the purge boundary, calibrates the execution
threshold on the same-universe historical rows only, and then processes the
validation rows in signal-time order.  No complete-day ranking is used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base

from aux_rich_ranker import FEATURES, load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_causal"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000
CONFIGS_TO_TEST = (6, 9, 11, 12)

PARAMS = {
    "top_lambdarank": dict(
        objective="lambdarank", n_estimators=400, learning_rate=0.03,
        num_leaves=31, max_depth=6, min_child_samples=500,
        reg_alpha=0.5, reg_lambda=5.0, lambdarank_truncation_level=50,
    ),
    "xendcg": dict(
        objective="rank_xendcg", n_estimators=400, learning_rate=0.03,
        num_leaves=31, max_depth=6, min_child_samples=500,
        reg_alpha=0.5, reg_lambda=5.0,
    ),
    "deeper_regularized": dict(
        objective="lambdarank", n_estimators=350, learning_rate=0.025,
        num_leaves=63, max_depth=7, min_child_samples=1000,
        reg_alpha=1.0, reg_lambda=10.0, lambdarank_truncation_level=100,
    ),
}


def train_models(train: pd.DataFrame, y: np.ndarray, variant: str) -> list[tuple[object | None, float]]:
    models: list[tuple[object | None, float]] = []
    for side in (-1, 1):
        mask = train.side.to_numpy() == side
        part = train.loc[mask].copy()
        target = y[mask]
        if len(part) < 100 or len(np.unique(target)) < 2:
            models.append((None, float(target.mean()) if len(target) else 0.0))
            continue
        part["_label"] = target
        part["_group"] = pd.to_datetime(part.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d-%H")
        part = part.sort_values(["_group", "signal_time", "symbol"], kind="stable")
        ordered_y = part["_label"].to_numpy(dtype=np.int8)
        groups = part.groupby("_group", sort=False).size().to_numpy(dtype=np.int32)
        model = lgb.LGBMRanker(
            metric="ndcg", label_gain=[0, 1], **PARAMS[variant],
            random_state=20260811, n_jobs=-1, verbosity=-1,
        )
        model.fit(
            part[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0),
            ordered_y.astype(np.int8), group=groups,
        )
        models.append((model, float(target.mean())))
    return models


def score_models(models: list[tuple[object | None, float]], frame: pd.DataFrame) -> np.ndarray:
    output = np.zeros(len(frame), dtype=float)
    for side, (model, fallback) in zip((-1, 1), models):
        mask = frame.side.to_numpy() == side
        if not mask.any():
            continue
        x = frame.loc[mask, FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        values = np.full(len(x), fallback, dtype=float) if model is None else model.predict(x)
        output[np.flatnonzero(mask)] = values
    return output


def group_key(frame: pd.DataFrame, mode: str) -> pd.Series:
    hour = pd.to_datetime(frame.signal_time, unit="ms", utc=True).dt.hour.astype(int)
    if mode == "global":
        return pd.Series(["all"] * len(frame), index=frame.index)
    if mode == "hour":
        return hour.astype(str)
    if mode == "side":
        return frame.side.astype(int).astype(str)
    if mode == "hour_side":
        return hour.astype(str) + ":" + frame.side.astype(int).astype(str)
    raise ValueError(mode)


def calibrate_thresholds(history: pd.DataFrame, scores: np.ndarray, raw_per_day: int, mode: str) -> dict[str, float]:
    if history.empty:
        return {"all": float("inf")}
    days = max(1, pd.to_datetime(history.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").nunique())
    keys = group_key(history, mode)
    group_count = {"global": 1, "hour": 24, "side": 2, "hour_side": 48}[mode]
    desired = max(1, int(np.ceil(raw_per_day * days / group_count)))
    thresholds: dict[str, float] = {}
    for key, part in history.assign(_key=keys).groupby("_key", sort=False):
        positions = part["_score_pos"].to_numpy("int64") if "_score_pos" in part else part.index.to_numpy("int64")
        values = scores[positions]
        take = min(len(values), desired)
        thresholds[str(key)] = float(np.partition(values, len(values) - take)[len(values) - take])
    return thresholds


def select_causal(
    frame: pd.DataFrame,
    scores: np.ndarray,
    labels: np.ndarray,
    exits: np.ndarray,
    start_ms: int,
    end_ms: int,
    thresholds: dict[str, float],
    mode: str,
    max_per_day: int = 50,
) -> dict[str, object]:
    current = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    current["_key"] = group_key(current, mode).to_numpy()
    current = current.sort_values(["signal_time", "score", "symbol"], ascending=[True, False, True], kind="stable")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily_count: dict[str, int] = {}
    for idx, row in current.iterrows():
        day = str(row.day)
        if daily_count.get(day, 0) >= max_per_day:
            continue
        if float(row.score) < thresholds.get(str(row["_key"]), float("inf")):
            continue
        symbol = str(row.symbol)
        entry_idx = int(row.entry_idx)
        if entry_idx <= next_free.get(symbol, -1):
            continue
        accepted.append(idx)
        next_free[symbol] = int(row.exit_idx)
        daily_count[day] = daily_count.get(day, 0) + 1
    picked = current.loc[accepted]
    daily = picked.groupby("day").size()
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    wins = int((picked.label > 0).sum())
    return {
        "trades": int(len(picked)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(picked)) if len(picked) else 0.0,
        "net_sum_pct": float(picked.label.sum() * 100.0),
        "signals_per_day": float(daily.mean()), "signals_min_day": int(daily.min()),
        "signals_max_day": int(daily.max()), "daily_ge_50": int((daily >= max_per_day).sum()),
    }


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    aux_events = load_events()
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    policies = [(mode, raw) for mode in ("global", "hour", "side", "hour_side") for raw in (200, 300, 400)]
    rows: list[dict[str, object]] = []
    for variant in PARAMS:
        for config_index in CONFIGS_TO_TEST:
            _, hold = configs[config_index]
            purge = (hold + 1) * STEP
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge
                aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
                eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)].copy()
                eval_train["_score_pos"] = np.arange(len(eval_train), dtype=np.int64)
                train = pd.concat([aux_train, eval_train], ignore_index=True)
                train_y = np.concatenate([
                    aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0,
                    eval_labels[eval_train.index, config_index] > 0,
                ]).astype(np.int8)
                models = train_models(train, train_y, variant)
                history_scores = score_models(models, eval_train)
                validation_scores = score_models(models, eval_events)
                for mode, raw in policies:
                    thresholds = calibrate_thresholds(eval_train, history_scores, raw, mode)
                    metric = select_causal(
                        eval_events, validation_scores, eval_labels[:, config_index], eval_exits[:, config_index],
                        train_end, val_end, thresholds, mode,
                    )
                    rows.append({
                        "variant": variant, "config_index": config_index,
                        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": hold,
                        "mode": mode, "raw_per_day": raw, "fold": fold_index,
                        **metric,
                    })
                print(f"finished {variant} config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "causal_development_folds.csv", index=False)
    summary = frame.groupby(
        ["variant", "config_index", "risk_pct", "hold_3m_bars", "mode", "raw_per_day"], as_index=False,
    ).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency].copy()
    if eligible.empty:
        selected = summary.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
        status = "NO_FREQUENCY_PASS"
    else:
        selected = eligible.sort_values(
            ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct"],
            ascending=[False, False, False], kind="stable",
        ).iloc[0]
        status = "PASS"
    summary["selected_for_oos"] = (
        (summary.variant == selected.variant) & (summary.config_index == selected.config_index) &
        (summary.mode == selected.mode) & (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "causal_development_summary.csv", index=False)
    output = {
        "status": status,
        "selected_variant": str(selected.variant), "selected_config_index": int(selected.config_index),
        "risk_pct": float(selected.risk_pct), "hold_3m_bars": int(selected.hold_3m_bars),
        "selected_mode": str(selected["mode"]), "selected_raw_per_day": int(selected["raw_per_day"]),
        "selection_rule": "three purged chronological development folds; historical 100-symbol threshold calibration only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "causal_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
