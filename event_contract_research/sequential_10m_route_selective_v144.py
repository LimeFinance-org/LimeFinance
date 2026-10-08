#!/usr/bin/env python3
"""V144: causal route-risk selective prediction under a capacity floor.

V121 only re-ranked the two V93-eligible assets.  That cannot recover a
signal if V93 has no eligible candidate in a slot.  V144 creates a small,
predeclared lower-threshold candidate pool, labels each candidate by the
future outcome of its exact current-direction five-attempt route, and fits a
low-dimensional risk model using only completed candidates before the test
segment.  At runtime it keeps a candidate only when its predicted route-risk
is below a fixed cutoff.

The nested chronology is deliberate:

* the first half of validation is split again; the inner second half selects
  the pool/model/cutoff;
* the outer validation second half is then evaluated after refitting on the
  full validation first half;
* old OOS is evaluated after refitting on all validation;
* recent is evaluated after refitting on validation + old OOS.

The global one-order state machine, V93 retry candidate, current-direction
route, and five-total-attempt limit remain unchanged.  This is a probe, not a
claim that a route-risk estimate guarantees five-attempt success.
"""

from __future__ import annotations

import json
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
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v144"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
MODEL_KINDS = ("logistic", "hist")
RISK_CUTOFFS = (
    0.010,
    0.015,
    0.020,
    0.030,
    0.050,
    0.080,
    0.100,
    0.150,
    0.200,
    0.300,
    0.500,
    1.000,
)

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# The pool is fixed before the nested selection.  The first entry is an
# untouched V93 comparator; the other entries only lower both base thresholds
# by a small amount and retain the V93 UTC adjustments and direction gate.
POOL_SPECS = (
    {
        "name": "pool_v93",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
    },
    {
        "name": "pool_loose_02",
        "initial_thresholds": {"BTCUSDT": 0.52, "ETHUSDT": 0.50},
    },
    {
        "name": "pool_loose_04",
        "initial_thresholds": {"BTCUSDT": 0.50, "ETHUSDT": 0.50},
    },
)

RISK_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "symbol_code",
    "hour_sin",
    "hour_cos",
    "state_symbol_correct_6",
    "state_symbol_correct_24",
    "state_symbol_correct_96",
    "state_global_correct_6",
    "state_global_correct_24",
    "state_global_correct_96",
    "state_symbol_error_24",
    "state_global_error_24",
    "state_symbol_direction_run",
    "state_global_direction_run",
)


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return max(
        int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days)
        + 1,
        1,
    )


def _normalise(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    if "p_up__blend_candidate" not in output.columns:
        raise RuntimeError("missing p_up__blend_candidate")
    p_up = pd.to_numeric(output["p_up__blend_candidate"], errors="coerce")
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output


def _pool_thresholds(pool: dict, timestamp: pd.Timestamp) -> np.ndarray:
    values = np.asarray(
        [float(pool["initial_thresholds"]["BTCUSDT"]), float(pool["initial_thresholds"]["ETHUSDT"])],
        dtype=float,
    )
    # The policy adjustments are deliberately reused, so the only new
    # degree of freedom is the lower base threshold of the pool.
    return values


def _pool_candidates(frame: pd.DataFrame, pool: dict) -> tuple[dict, list[np.ndarray]]:
    prepared = v92._prepare(frame, POLICY)
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask(v92.MODEL_NAME, v92.GATE)
    eligible_by_time: list[np.ndarray] = []
    for time_index, timestamp in enumerate(context.times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(pool["initial_thresholds"][str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        hour_block = int(timestamp.hour // 4)
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == hour_block:
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        local = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= row_thresholds)
        )
        eligible_by_time.append((lo + local).astype(np.int32))
    prepared["pool_eligible_by_time"] = eligible_by_time
    prepared["days"] = _days(context.frame)
    return prepared, eligible_by_time


def _route_label_table(prepared: dict, pool: dict) -> pd.DataFrame:
    """Label every eligible initial row by its exact forward five-attempt route."""

    context = prepared["context"]
    labels = prepared["labels"]
    base_preds = prepared["base_preds"]
    retry_candidates = prepared["retry_candidates"]
    rows: list[dict] = []
    for initial_time_index, candidates in enumerate(prepared["pool_eligible_by_time"]):
        for initial_row in candidates:
            cursor = int(initial_time_index)
            success = False
            complete = False
            attempts_used = 0
            for attempt_index in range(MAX_ATTEMPTS):
                if attempt_index == 0:
                    row_index = int(initial_row)
                else:
                    while cursor < context.n_times and int(retry_candidates[cursor]) < 0:
                        cursor += 1
                    if cursor >= context.n_times:
                        break
                    row_index = int(retry_candidates[cursor])
                attempts_used += 1
                if int(base_preds[row_index]) == int(labels[row_index]):
                    success = True
                    complete = True
                    break
                if attempt_index < MAX_ATTEMPTS - 1:
                    cursor += 1
                else:
                    complete = True
            if complete:
                rows.append(
                    {
                        "row_index": int(initial_row),
                        "event_time": context.times[initial_time_index],
                        "symbol": str(context.symbols[initial_row]),
                        "route_failure_5": int(not success),
                        "attempts_to_result": int(attempts_used),
                        "pool": str(pool["name"]),
                    }
                )
    return pd.DataFrame(rows)


def _feature_table(prepared: dict, labels: pd.DataFrame) -> pd.DataFrame:
    context_frame = prepared["context"].frame.reset_index(drop=True)
    if labels.empty:
        return pd.DataFrame(columns=["row_index", *RISK_FEATURES, "route_failure_5"])
    rows = labels.copy()
    rows = rows[rows["row_index"].between(0, len(context_frame) - 1)].copy()
    feature_values = context_frame.loc[rows["row_index"].astype(int), list(RISK_FEATURES)].reset_index(drop=True)
    feature_values["row_index"] = rows["row_index"].to_numpy(dtype=int)
    feature_values["route_failure_5"] = rows["route_failure_5"].to_numpy(dtype=int)
    return feature_values


def _make_model(kind: str):
    if kind == "logistic":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                ("classifier", LogisticRegression(C=0.20, max_iter=1400, random_state=1441)),
            ]
        )
    if kind == "hist":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=160,
                        learning_rate=0.035,
                        max_leaf_nodes=9,
                        min_samples_leaf=60,
                        l2_regularization=8.0,
                        random_state=1443,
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
                        n_estimators=140,
                        learning_rate=0.035,
                        num_leaves=9,
                        min_child_samples=60,
                        reg_alpha=0.35,
                        reg_lambda=8.0,
                        random_state=1445,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    raise ValueError(kind)


def _fit_risk_model(train_rows: pd.DataFrame, kind: str):
    if train_rows.empty or train_rows["route_failure_5"].nunique() < 2:
        return None, {"train_rows": int(len(train_rows)), "train_failures": int(train_rows.get("route_failure_5", pd.Series(dtype=int)).sum())}
    model = _make_model(kind)
    y = train_rows["route_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(int(len(y) - y.sum()), 1)
    weight = min(25.0, negative / positive)
    model.fit(
        train_rows[list(RISK_FEATURES)],
        y,
        classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0),
    )
    return model, {
        "train_rows": int(len(train_rows)),
        "train_failures": int(y.sum()),
        "train_failure_rate": float(y.mean()),
        "positive_weight": float(weight),
    }


def _select_initial_candidates(
    prepared: dict,
    candidate_features: pd.DataFrame,
    risk_model,
    risk_cutoff: float,
) -> np.ndarray:
    context = prepared["context"]
    scores = prepared["scores"]
    output = np.full(context.n_times, -1, dtype=np.int32)
    if candidate_features.empty:
        return output
    risks = np.full(len(context.frame), np.nan, dtype=float)
    if risk_model is not None:
        risks[candidate_features["row_index"].to_numpy(dtype=int)] = risk_model.predict_proba(
            candidate_features[list(RISK_FEATURES)]
        )[:, 1]
    else:
        risks[candidate_features["row_index"].to_numpy(dtype=int)] = 1.0 - scores[
            candidate_features["row_index"].to_numpy(dtype=int)
        ]
    for time_index, candidates in enumerate(prepared["pool_eligible_by_time"]):
        if len(candidates) == 0:
            continue
        local_risk = risks[candidates]
        allowed = np.isfinite(local_risk) & (local_risk <= float(risk_cutoff))
        if not allowed.any():
            continue
        candidate_rows = candidates[allowed]
        candidate_risk = local_risk[allowed]
        candidate_score = scores[candidate_rows]
        order = np.lexsort((-candidate_score, candidate_risk))
        output[time_index] = int(candidate_rows[order[0]])
    return output


def _simulate_with_initial(prepared: dict, initial_candidates: np.ndarray) -> tuple[dict, pd.DataFrame]:
    current = dict(prepared)
    current["initial_candidates"] = initial_candidates
    return v70._simulate(current, ("current",) * 4, with_routes=True)


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_segments() -> dict[str, pd.DataFrame]:
    validation_raw, old_raw = v92._load_frames()
    recent_raw = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    validation_raw = _normalise(validation_raw)
    old_raw = _normalise(old_raw)
    recent_raw = _normalise(recent_raw)
    validation_first, validation_second = _split(validation_raw)
    inner_first, inner_second = _split(validation_first)
    return {
        "inner_first": inner_first,
        "inner_second": inner_second,
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation": validation_raw,
        "old": old_raw,
        "recent": recent_raw,
    }


def _state_segments(segments: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    ordered = pd.concat(
        [
            segments["inner_first"],
            segments["inner_second"],
            segments["validation_second"],
            segments["old"],
            segments["recent"],
        ],
        ignore_index=True,
    ).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    state = v100._state_features(ordered)
    output: dict[str, pd.DataFrame] = {}
    for name, frame in segments.items():
        start = frame["event_time"].min()
        end = frame["event_time"].max()
        selected = state[(state["event_time"] >= start) & (state["event_time"] <= end)].copy()
        # Every segment is a full event-time interval in this experiment.
        output[name] = selected.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _fit_and_score(
    train_frame: pd.DataFrame,
    eval_frame: pd.DataFrame,
    pool: dict,
    kind: str,
    risk_cutoff: float,
) -> tuple[dict, pd.DataFrame, dict]:
    train_prepared, _ = _pool_candidates(train_frame, pool)
    eval_prepared, _ = _pool_candidates(eval_frame, pool)
    train_rows = _candidate_dataset(train_prepared, pool)
    eval_rows = _candidate_dataset(eval_prepared, pool)
    return _fit_from_datasets(train_prepared, train_rows, eval_prepared, eval_rows, kind, risk_cutoff)


def _candidate_dataset(prepared: dict, pool: dict) -> pd.DataFrame:
    return _feature_table(prepared, _route_label_table(prepared, pool))


def _fit_from_datasets(
    train_prepared: dict,
    train_rows: pd.DataFrame,
    eval_prepared: dict,
    eval_rows: pd.DataFrame,
    kind: str,
    risk_cutoff: float,
) -> tuple[dict, pd.DataFrame, dict]:
    model, fit_meta = _fit_risk_model(train_rows, kind)
    initial = _select_initial_candidates(eval_prepared, eval_rows, model, risk_cutoff)
    stats, audit = _simulate_with_initial(eval_prepared, initial)
    return stats, audit, {
        "fit": fit_meta,
        "train_candidate_rows": int(len(train_rows)),
        "train_candidate_failures": int(train_rows["route_failure_5"].sum()) if not train_rows.empty else 0,
        "eval_candidate_rows": int(len(eval_rows)),
    }


def _baseline(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    prepared = v92._prepare(frame, POLICY)
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    state_segments = _state_segments(segments)

    # Inner selection: no outer validation/OOS/recent values are consulted.
    inner_rows: list[dict] = []
    inner_audits: dict[tuple[str, str, float], pd.DataFrame] = {}
    for pool in POOL_SPECS:
        for kind in MODEL_KINDS:
            for risk_cutoff in RISK_CUTOFFS:
                stats, audit, meta = _fit_and_score(
                    state_segments["inner_first"],
                    state_segments["inner_second"],
                    pool,
                    kind,
                    risk_cutoff,
                )
                row = {
                    "pool": pool["name"],
                    "model": kind,
                    "risk_cutoff": risk_cutoff,
                    **_prefixed("inner", stats),
                    **{f"inner_meta_{key}": value for key, value in meta.items() if key != "fit"},
                    **{f"inner_fit_{key}": value for key, value in meta["fit"].items()},
                }
                inner_rows.append(row)
                inner_audits[(pool["name"], kind, risk_cutoff)] = audit

    inner_frontier = pd.DataFrame(inner_rows)
    eligible_inner = inner_frontier[inner_frontier["inner_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    inner_pool = eligible_inner if not eligible_inner.empty else inner_frontier.copy()
    selected_inner = inner_pool.sort_values(
        [
            "inner_failed_campaigns",
            "inner_incomplete_campaigns",
            "inner_first_accuracy",
            "inner_initial_signals_per_day",
            "pool",
            "model",
            "risk_cutoff",
        ],
        ascending=[True, True, False, False, True, True, True],
    ).iloc[0]
    selected_key = (
        str(selected_inner["pool"]),
        str(selected_inner["model"]),
        float(selected_inner["risk_cutoff"]),
    )

    # Outer chronological audits.  The selected configuration is frozen;
    # only the fitting history expands at each boundary.
    pool_by_name = {pool["name"]: pool for pool in POOL_SPECS}
    selected_pool = pool_by_name[selected_key[0]]
    outer_specs = {
        "validation_second": ("validation_first", "validation_second"),
        "old_oos": ("validation", "old"),
        "recent": ("old_plus_validation", "recent"),
    }
    train_old_plus_validation = pd.concat(
        [state_segments["validation"], state_segments["old"]], ignore_index=True
    ).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    train_frames = {
        "validation_second": state_segments["validation_first"],
        "old_oos": state_segments["validation"],
        "recent": train_old_plus_validation,
    }
    eval_frames = {
        "validation_second": state_segments["validation_second"],
        "old_oos": state_segments["old"],
        "recent": state_segments["recent"],
    }
    outer_rows: dict[str, dict] = {}
    outer_audits: dict[str, pd.DataFrame] = {}
    outer_meta: dict[str, dict] = {}
    for name in ("validation_second", "old_oos", "recent"):
        stats, audit, meta = _fit_and_score(
            train_frames[name],
            eval_frames[name],
            selected_pool,
            selected_key[1],
            selected_key[2],
        )
        outer_rows[name] = stats
        outer_audits[name] = audit
        outer_meta[name] = meta

    baseline_rows: dict[str, dict] = {}
    baseline_audits: dict[str, pd.DataFrame] = {}
    for name, frame in (
        ("validation_second", state_segments["validation_second"]),
        ("old_oos", state_segments["old"]),
        ("recent", state_segments["recent"]),
    ):
        baseline_rows[name], baseline_audits[name] = _baseline(frame)

    # Promotion is decided only after the configuration was frozen on the
    # inner split.  Every outer segment must keep capacity and not worsen
    # failures/incompletes, with at least one strict improvement.
    capacity_ok = all(
        float(outer_rows[name]["initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for name in outer_rows
    )
    failure_keys = ("failed_campaigns", "incomplete_campaigns")
    guard = capacity_ok and all(
        float(outer_rows[name][key]) <= float(baseline_rows[name][key])
        for name in outer_rows
        for key in failure_keys
    ) and any(
        float(outer_rows[name][key]) < float(baseline_rows[name][key])
        for name in outer_rows
        for key in failure_keys
    )
    promoted = "route_selective_v144" if guard else "baseline_v93"

    all_row = {"configuration": "route_selective_v144", "selected_inner": 1}
    for name, stats in outer_rows.items():
        all_row.update(_prefixed(name, stats))
    baseline_row = {"configuration": "baseline_v93", "selected_inner": 0}
    for name, stats in baseline_rows.items():
        baseline_row.update(_prefixed(name, stats))
    frontier = pd.DataFrame([all_row, baseline_row])
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "route_selective_frontier_v144.csv", index=False, encoding="utf-8-sig")
    inner_frontier["selected_on_inner_validation"] = (
        inner_frontier["pool"].eq(selected_key[0])
        & inner_frontier["model"].eq(selected_key[1])
        & inner_frontier["risk_cutoff"].eq(selected_key[2])
    ).astype(int)
    inner_frontier.to_csv(RESULTS_DIR / "route_selective_inner_frontier_v144.csv", index=False, encoding="utf-8-sig")

    for name, audit in outer_audits.items():
        audit.insert(0, "configuration", "route_selective_v144")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v144.csv", index=False, encoding="utf-8-sig")
    for name, audit in baseline_audits.items():
        audit.insert(0, "configuration", "baseline_v93")
        audit.to_csv(RESULTS_DIR / f"signal_audit_baseline_{name}_v144.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 容量约束下的因果路线风险筛选 V144",
        "",
        "V144 为 V93 之外的小候选池中的每个首单候选计算完整五笔 current-direction 路线标签，并只用历史完成候选训练低维风险模型；运行时按预测五连错风险筛选首单。补仓、单线程状态机和最多5笔总尝试均冻结。",
        "",
        f"内层验证选择：`{selected_key[0]} / {selected_key[1]} / risk_cutoff={selected_key[2]:.3f}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([all_row if promoted == "route_selective_v144" else baseline_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "内层完整前沿：`route_selective_inner_frontier_v144.csv`；外层前沿：`route_selective_frontier_v144.csv`。",
        "逐战役审计：`signal_audit_validation_second_v144.csv`、`signal_audit_old_oos_v144.csv`、`signal_audit_recent_v144.csv`。",
        "",
        "内层只使用 validation 前半段的再切分；validation 后半段、旧 OOS 和最新窗口没有参与选参。该方法仍不能把历史五连错率解释为未来100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V144.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v144.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "pool_specs": list(POOL_SPECS),
                "model_kinds": list(MODEL_KINDS),
                "risk_cutoffs": list(RISK_CUTOFFS),
                "risk_features": list(RISK_FEATURES),
                "nested_selection": "inner second half of validation first half",
                "selected_pool": selected_key[0],
                "selected_model": selected_key[1],
                "selected_risk_cutoff": selected_key[2],
                "promoted": promoted,
                "outer_fit_meta": outer_meta,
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
                "selected_pool": selected_key[0],
                "selected_model": selected_key[1],
                "selected_risk_cutoff": selected_key[2],
                "validation_second_failures": int(outer_rows["validation_second"]["failed_campaigns"]),
                "old_oos_failures": int(outer_rows["old_oos"]["failed_campaigns"]),
                "recent_failures": int(outer_rows["recent"]["failed_campaigns"]),
                "promoted": promoted,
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
