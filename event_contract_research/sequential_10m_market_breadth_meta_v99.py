#!/usr/bin/env python3
"""V99: market-breadth meta selection for the strict 10m route.

Only BTCUSDT/ETHUSDT can be selected and the retry route remains the frozen
V93 current-direction route.  A fixed, predeclared set of liquid non-BTC/ETH
symbols from kline_6mos supplies causal cross-sectional features (returns and
breadth at 10/30/60 minutes) to an initial-candidate meta model.  The model is
trained chronologically on earlier initial candidates, so no future label is
used.  This is a candidate-selection experiment, not an order on altcoins.
"""

from __future__ import annotations

import json
import math
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v99"
ALT_DATA_DIR = WORKSPACE_DIR / "kline_6mos" / "1m"
MAX_ATTEMPTS = 5
ODDS = float(v3.base.ODDS[10])
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# Declared before evaluating the target windows.  These are liquid, established
# non-BTC/ETH symbols present in the frozen kline_6mos universe.  Missing files
# are skipped and recorded rather than silently replaced by a future-selected
# universe.
ALT_SYMBOLS = (
    "ADAUSDT", "AAVEUSDT", "ALGOUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT",
    "AVAXUSDT", "BCHUSDT", "DOGEUSDT", "DOTUSDT", "ENAUSDT", "ETCUSDT",
    "FETUSDT", "FILUSDT", "GRTUSDT", "HBARUSDT", "ICPUSDT", "IMXUSDT",
    "INJUSDT", "JUPUSDT", "LINKUSDT", "LTCUSDT", "NEARUSDT", "OPUSDT",
    "RUNEUSDT", "SEIUSDT", "SUIUSDT", "TAOUSDT", "TIAUSDT", "UNIUSDT",
    "WIFUSDT", "WLDUSDT", "XLMUSDT", "XMRUSDT", "1000PEPEUSDT", "1000SHIBUSDT",
)

BREADTH_COLUMNS = tuple(
    f"breadth_{stat}_{h}"
    for h in (1, 3, 6)
    for stat in ("mean_ret", "median_ret", "pos_rate", "dispersion")
)
META_FEATURES = (
    "p_up__blend_candidate",
    "p_correct__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "symbol_code",
    "hour_sin",
    "hour_cos",
) + BREADTH_COLUMNS
META_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)
META_MODELS = ("hist", "lgbm", "logistic")
EXECUTION_MODES = ("base_direction", "meta_direction")


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_alt_returns() -> tuple[pd.DataFrame, dict]:
    """Read the fixed altcoin set one file at a time and aggregate breadth."""
    return_frames: dict[int, list[pd.Series]] = {1: [], 3: [], 6: []}
    used: list[str] = []
    missing: list[str] = []
    for symbol in ALT_SYMBOLS:
        path = ALT_DATA_DIR / f"{symbol}_1m.csv"
        if not path.exists():
            missing.append(symbol)
            continue
        raw = pd.read_csv(path, usecols=["open_time", "close"])
        raw["event_time"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True) + pd.Timedelta(minutes=1)
        raw["close"] = pd.to_numeric(raw["close"], errors="coerce")
        raw = raw.dropna(subset=["event_time", "close"]).drop_duplicates("event_time").set_index("event_time").sort_index()
        bars = raw["close"].resample("10min", origin="epoch", label="right", closed="right").last()
        log_close = np.log(bars.replace(0.0, np.nan))
        for horizon_bars in (1, 3, 6):
            return_frames[horizon_bars].append(log_close.diff(horizon_bars).rename(symbol))
        used.append(symbol)
        print(json.dumps({"status": "breadth_symbol", "symbol": symbol, "rows": len(raw)}), flush=True)
    if len(used) < 10:
        raise RuntimeError(f"too few breadth symbols: {len(used)}")

    output = pd.DataFrame(index=return_frames[1][0].index)
    for horizon_bars in (1, 3, 6):
        cross = pd.concat(return_frames[horizon_bars], axis=1).sort_index()
        output[f"breadth_mean_ret_{horizon_bars}"] = cross.mean(axis=1)
        output[f"breadth_median_ret_{horizon_bars}"] = cross.median(axis=1)
        output[f"breadth_pos_rate_{horizon_bars}"] = (cross > 0.0).mean(axis=1)
        output[f"breadth_dispersion_{horizon_bars}"] = cross.std(axis=1, ddof=0)
    output = output.reset_index().rename(columns={"index": "event_time"})
    meta = {"used_symbols": used, "missing_symbols": missing, "used_count": len(used)}
    return output, meta


def _attach(frame: pd.DataFrame, breadth: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.merge(breadth, on="event_time", how="left", validate="many_to_one")
    output = output.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    output["symbol_code"] = output["symbol"].eq("BTCUSDT").astype(int)
    hour = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    phase = 2.0 * np.pi * hour / 24.0
    output["hour_sin"] = np.sin(phase)
    output["hour_cos"] = np.cos(phase)
    return output


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _base_eligible_mask(prepared: dict) -> np.ndarray:
    context = prepared["context"]
    score = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    mask = np.zeros(len(context.frame), dtype=bool)
    adjustments = tuple(POLICY["adjustments"])
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = POLICY["initial_thresholds"]
    for t in range(context.n_times):
        lo, hi = int(context.starts[t]), int(context.ends[t])
        row_thresholds = np.asarray([float(thresholds[str(s)]) for s in symbols[lo:hi]], dtype=float)
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) == int(blocks[t]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        mask[lo:hi] = (
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
    return mask


def _candidate_training_rows(prepared: dict) -> pd.DataFrame:
    frame = prepared["frame"].copy()
    mask = _base_eligible_mask(prepared)
    rows = frame.loc[mask, list(META_FEATURES) + ["label"]].copy()
    rows["label"] = rows["label"].astype(int)
    return rows


def _make_model(kind: str):
    if kind == "hist":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=160,
                        learning_rate=0.035,
                        max_leaf_nodes=15,
                        min_samples_leaf=50,
                        l2_regularization=5.0,
                        random_state=211,
                    ),
                ),
            ]
        )
    if kind == "lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=150,
                        learning_rate=0.035,
                        num_leaves=15,
                        min_child_samples=50,
                        reg_alpha=0.2,
                        reg_lambda=5.0,
                        random_state=213,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("classifier", LogisticRegression(C=0.25, max_iter=1200, random_state=217)),
        ]
    )


def _fit_predict(train_frame: dict, test_frame: dict, kind: str) -> tuple[np.ndarray, dict]:
    train_rows = _candidate_training_rows(train_frame)
    if train_rows["label"].nunique() < 2:
        raise RuntimeError("meta training has one label class")
    model = _make_model(kind)
    model.fit(train_rows[list(META_FEATURES)], train_rows["label"])
    work = test_frame["frame"].copy()
    p_up = model.predict_proba(work[list(META_FEATURES)])[:, 1]
    return p_up, {"train_rows": len(train_rows), "train_mean": float(train_rows["label"].mean())}


def _initial_candidates(prepared: dict, p_up: np.ndarray, threshold: float) -> np.ndarray:
    context = prepared["context"]
    score = np.maximum(p_up, 1.0 - p_up)
    base_mask = _base_eligible_mask(prepared)
    output = np.full(context.n_times, -1, dtype=np.int32)
    for t in range(context.n_times):
        lo, hi = int(context.starts[t]), int(context.ends[t])
        eligible = np.flatnonzero(
            base_mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= float(threshold))
        )
        if len(eligible):
            output[t] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return output


def _simulate(prepared: dict, p_up: np.ndarray, threshold: float, execution: str, with_routes: bool = False):
    context = prepared["context"]
    labels = prepared["labels"]
    base_preds = prepared["base_preds"]
    base_p_up = prepared["p_up"]
    base_scores = prepared["scores"]
    initial_candidates = _initial_candidates(prepared, p_up, threshold)
    retry_candidates = prepared["retry_candidates"]
    meta_scores = np.maximum(p_up, 1.0 - p_up)
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    complete = 0
    successes = 0
    failures = 0
    first_correct = 0
    attempts_total = 0
    pnl = 0.0
    incomplete = 0
    max_attempts = 0
    max_topups = 0

    for t in range(context.n_times):
        row_index = int(initial_candidates[t] if active is None else retry_candidates[t])
        if row_index < 0:
            continue
        if active is None:
            p_value = float(p_up[row_index])
            score = float(meta_scores[row_index])
            executed = int(p_value >= 0.5) if execution == "meta_direction" else int(base_preds[row_index])
            active = {
                "initial_time": context.times[t],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": score,
                "initial_base": int(base_preds[row_index]),
                "initial_direction": executed,
                "attempts": [],
            }
        else:
            p_value = float(base_p_up[row_index])
            score = float(base_scores[row_index])
            executed = int(base_preds[row_index])
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / ODDS
        label = int(labels[row_index])
        attempts.append(
            {
                "time": context.times[t],
                "symbol": str(context.symbols[row_index]),
                "base": int(base_preds[row_index]),
                "executed": int(executed),
                "label": label,
                "score": score,
                "p_up": p_value,
                "stake": stake,
                "correct": int(executed == label),
            }
        )
        orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
                routes.append(v70._route_record(active, bool(attempts[-1]["correct"]), True))
            complete += 1
            successes += int(bool(attempts[-1]["correct"]))
            failures += int(not bool(attempts[-1]["correct"]))
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if attempts[-1]["correct"] else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None
    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = _days(context.frame)
    audit = pd.DataFrame(routes) if with_routes else pd.DataFrame()
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / days),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
    }
    return stats, audit


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    breadth, breadth_meta = _load_alt_returns()
    validation_raw, oos_raw = v92._load_frames()
    validation_raw, oos_raw = _attach(validation_raw, breadth), _attach(oos_raw, breadth)
    validation_first, validation_second = _split(validation_raw)
    prepared_first = _prepare(validation_first)
    prepared_second = _prepare(validation_second)
    prepared_validation = _prepare(validation_raw)
    prepared_oos = _prepare(oos_raw)

    rows: list[dict] = []
    fitted: dict[tuple[str, str], tuple[np.ndarray, np.ndarray, dict, dict]] = {}
    for kind in META_MODELS:
        p_second, train_second = _fit_predict(prepared_first, prepared_second, kind)
        p_oos, train_oos = _fit_predict(prepared_validation, prepared_oos, kind)
        fitted[(kind, "second")] = (p_second, np.array([]), train_second, train_oos)
        for threshold in META_THRESHOLDS:
            for execution in EXECUTION_MODES:
                second_stats, _ = _simulate(prepared_second, p_second, threshold, execution)
                oos_stats, _ = _simulate(prepared_oos, p_oos, threshold, execution)
                rows.append(
                    {
                        "model": kind,
                        "meta_threshold": threshold,
                        "execution": execution,
                        **_prefix("validation_second", second_stats),
                        **_prefix("old_oos", oos_stats),
                        "training_rows_second": train_second["train_rows"],
                        "training_rows_oos": train_oos["train_rows"],
                    }
                )

    baseline_rows = []
    for name, prepared_frame in (("validation_second", prepared_second), ("old_oos", prepared_oos)):
        stats, _ = v70._simulate(prepared_frame, ("current",) * 4)
        baseline_rows.append(_prefix(name, stats))
    baseline_row = {
        "model": "baseline_v93",
        "meta_threshold": np.nan,
        "execution": "base_direction",
        **baseline_rows[0],
        **baseline_rows[1],
    }
    frontier = pd.concat([pd.DataFrame(rows), pd.DataFrame([baseline_row])], ignore_index=True)
    candidates = frontier[frontier["model"].ne("baseline_v93")].copy()
    eligible = candidates[candidates["validation_second_initial_signals_per_day"].ge(40.0)]
    pool = eligible if not eligible.empty else candidates
    chosen = pool.sort_values(
        ["validation_second_failed_campaigns", "validation_second_first_accuracy", "validation_second_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    selected_kind = str(chosen["model"])
    selected_threshold = float(chosen["meta_threshold"])
    selected_execution = str(chosen["execution"])
    selected_p_oos, _ = _fit_predict(prepared_validation, prepared_oos, selected_kind)
    _, selected_audit = _simulate(prepared_oos, selected_p_oos, selected_threshold, selected_execution, with_routes=True)
    selected_audit.insert(0, "policy", f"v99_{selected_kind}_m{selected_threshold:.2f}_{selected_execution}")
    selected_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v99_old_oos.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation_second"] = (
        frontier["model"].eq(selected_kind)
        & frontier["meta_threshold"].eq(selected_threshold)
        & frontier["execution"].eq(selected_execution)
    ).astype(int)
    frontier["baseline_v93"] = frontier["model"].eq("baseline_v93").astype(int)
    frontier.to_csv(RESULTS_DIR / "market_breadth_meta_frontier_v99.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "breadth_features.csv").write_text(breadth.to_csv(index=False), encoding="utf-8")
    (RESULTS_DIR / "REPORT_V99.md").write_text(
        "\n".join(
            [
                "# 严格10m市场广度元模型 V99",
                "",
                "只允许BTCUSDT/ETHUSDT下10m单；市场广度只作为初始候选的因果元特征，补仓仍等待上一笔结算后沿用V93当前方向。",
                "",
                f"使用固定非BTC/ETH集合 {breadth_meta['used_count']} 个；缺失 {len(breadth_meta['missing_symbols'])} 个。",
                f"validation后半段选择：`v99_{selected_kind}_m{selected_threshold:.2f}_{selected_execution}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "基线为V93当前方向路由；完整前沿见 `market_breadth_meta_frontier_v99.csv`。",
                "",
                "V99只使用历史冻结区间，不能把任何零失败结果解释为未来保证；最新独立窗口需要另行下载同一广度集合后再审计。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v99.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "candidate_policy": POLICY,
                "breadth_symbols": breadth_meta,
                "meta_models": list(META_MODELS),
                "meta_thresholds": list(META_THRESHOLDS),
                "execution_modes": list(EXECUTION_MODES),
                "selection_set": "frozen validation second half after fitting on validation first half",
                "audit_set": "historical OOS fit on full validation",
                "selected_policy": f"v99_{selected_kind}_m{selected_threshold:.2f}_{selected_execution}",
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
                "selected_policy": f"v99_{selected_kind}_m{selected_threshold:.2f}_{selected_execution}",
                "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "validation_second_initial_per_day": float(chosen["validation_second_initial_signals_per_day"]),
                "old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "old_oos_initial_per_day": float(chosen["old_oos_initial_signals_per_day"]),
                "old_oos_first_accuracy": float(chosen["old_oos_first_accuracy"]),
                "breadth_symbols": breadth_meta["used_count"],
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
