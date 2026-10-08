#!/usr/bin/env python3
"""V121: causal full-feature campaign-risk ranking for strict 10m signals.

The direction model and V93 thresholds/retry route are frozen.  A separate
model learns, from completed historical V93 campaigns, the probability that a
candidate's exact five-attempt route will fail.  At each chronological test
segment the risk model is trained only on campaigns completed before that
segment, then only the initial BTC/ETH candidate ranking is changed.  This is
an audit of a hard-negative filter, not a claim of guaranteed safety.
"""

from __future__ import annotations

import copy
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

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v121"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MAX_ATTEMPTS = 5
RISK_MODELS = ("hist", "lgbm", "logistic")
RISK_RANKS = ("risk_rank", "score_minus_risk")
BETA_VALUES = (0.5, 1.0, 2.0)
POLICY = next(p for p in v92.POLICIES if p["name"] == "v92_eth_04_08_raise_btc_12_16_comp")

# These are fixed before the probe is run.  Raw V21 features are allowed only
# as current-bar inputs; lagged state features are produced by v100 with a
# one-row/time shift before they enter the risk model.
RISK_FEATURES = tuple(
    dict.fromkeys(
        [
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
            "cross_return_diff_48",
            "symbol_code",
            "hour_sin",
            "hour_cos",
            *v21.FEATURE_COLUMNS,
            *v100.STATE_FEATURES,
        ]
    )
)


def _base(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    p = output["p_up__blend_candidate"].astype(float)
    output["p_up__blend_candidate"] = p
    output["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
    output["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
    return output[
        [
            "event_time", "symbol", "label", "future_return", "cross_return_diff_48",
            "p_up__blend_candidate", "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _blend_dynamic(hist: pd.DataFrame, lgbm: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    left = hist[keys + ["label", "future_return", "cross_return_diff_48", "p_up"]].rename(columns={"p_up": "p_hist"})
    right = lgbm[keys + ["p_up"]].rename(columns={"p_up": "p_lgbm"})
    output = left.merge(right, on=keys, how="inner", validate="one_to_one")
    p = 0.75 * output.pop("p_hist") + 0.25 * output.pop("p_lgbm")
    output["p_up__blend_candidate"] = p
    output["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
    output["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _make_risk_model(kind: str):
    if kind == "hist":
        model = HistGradientBoostingClassifier(
            max_iter=180,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=45,
            l2_regularization=6.0,
            random_state=401,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", model)])
    if kind == "lgbm":
        model = LGBMClassifier(
            objective="binary",
            n_estimators=180,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=45,
            reg_alpha=0.25,
            reg_lambda=6.0,
            random_state=403,
            n_jobs=1,
            verbosity=-1,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", model)])
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("classifier", LogisticRegression(C=0.20, max_iter=1400, random_state=407)),
        ]
    )


def _campaign_labels(frame: pd.DataFrame) -> pd.DataFrame:
    prepared = v92._prepare(frame, POLICY)
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    complete = audit[audit["route_complete"].eq(1)].copy()
    if complete.empty:
        return pd.DataFrame(columns=["event_time", "symbol", "campaign_failure_5"])
    output = complete[["initial_time", "initial_symbol", "failure_after_5"]].rename(
        columns={"initial_time": "event_time", "initial_symbol": "symbol", "failure_after_5": "campaign_failure_5"}
    )
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output["symbol"] = output["symbol"].astype(str)
    return output.reset_index(drop=True)


def _risk_table(feature_frame: pd.DataFrame, train_end: pd.Timestamp) -> pd.DataFrame:
    train_base = feature_frame[feature_frame["event_time"] < train_end].copy()
    labels = _campaign_labels(train_base)
    if labels.empty or labels["campaign_failure_5"].nunique() < 2:
        raise RuntimeError(f"insufficient risk labels before {train_end}: {len(labels)}")
    train = train_base.merge(labels, on=["event_time", "symbol"], how="inner", validate="one_to_one")
    y = train["campaign_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(int(len(y) - positive), 1)
    weight = min(20.0, negative / positive)
    result: dict[str, object] = {"train_rows": len(train), "train_failures": int(y.sum()), "train_failure_rate": float(y.mean())}
    for kind in RISK_MODELS:
        model = _make_risk_model(kind)
        model.fit(
            train[list(RISK_FEATURES)],
            y,
            classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0),
        )
        result[kind] = model
    print(json.dumps({"status": "risk_fit", "cutoff": str(train_end), "train_rows": len(train), "train_failures": int(y.sum())}), flush=True)
    return pd.DataFrame({"event_time": feature_frame["event_time"], "symbol": feature_frame["symbol"], **{
        kind: result[kind].predict_proba(feature_frame[list(RISK_FEATURES)])[:, 1] for kind in RISK_MODELS
    }}), result


def _initial_candidates_risk(prepared: dict, risk: np.ndarray, mode: str, beta: float) -> np.ndarray:
    context = prepared["context"]
    frame = context.frame
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    output = np.full(context.n_times, -1, dtype=np.int32)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = POLICY["initial_thresholds"]
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray([float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float)
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        eligible = np.flatnonzero(gate[lo:hi] & np.isfinite(scores[lo:hi]) & (scores[lo:hi] >= row_thresholds))
        if len(eligible) == 0:
            continue
        local_risk = risk[lo:hi][eligible]
        local_scores = scores[lo:hi][eligible]
        finite = np.isfinite(local_risk)
        if not finite.any():
            output[time_index] = lo + int(eligible[np.argmax(local_scores)])
            continue
        eligible = eligible[finite]
        local_risk = local_risk[finite]
        local_scores = local_scores[finite]
        if mode == "risk_rank":
            order = np.lexsort((-local_scores, local_risk))
        elif mode == "score_minus_risk":
            order = np.argsort(-(local_scores - float(beta) * local_risk), kind="stable")
        else:
            raise ValueError(mode)
        output[time_index] = lo + int(eligible[order[0]])
    return output


def _evaluate(frame: pd.DataFrame, risk_by_key: pd.DataFrame | None, risk_kind: str | None, mode: str | None, beta: float) -> tuple[dict, pd.DataFrame]:
    prepared = v92._prepare(frame, POLICY)
    if risk_by_key is not None and risk_kind is not None and mode is not None:
        context_frame = prepared["context"].frame
        risk_frame = context_frame[["event_time", "symbol"]].merge(
            risk_by_key[["event_time", "symbol", risk_kind]],
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        prepared["initial_candidates"] = _initial_candidates_risk(
            prepared,
            risk_frame[risk_kind].to_numpy(dtype=float),
            mode,
            beta,
        )
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])
    validation_components, old_components = v77._load()
    validation_base = _base(v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    old_base = _base(v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    recent_base = _base(pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]))
    validation_start = validation_base["event_time"].min()
    old_start = old_base["event_time"].min()
    old_end = old_base["event_time"].max()

    # Generate only the pre-validation direction cache; validation/OOS/recent
    # use their already-audited V93 predictions so their policy is identical.
    pre_start = validation_start - pd.Timedelta(days=98)
    cache = RESULTS_DIR / "prevalidation_base_v121.csv"
    if cache.exists():
        pre_base = pd.read_csv(cache, parse_dates=["event_time"])
        pre_base["event_time"] = pd.to_datetime(pre_base["event_time"], utc=True)
    else:
        events = v94._build_events()
        hist = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, pre_start, validation_start, "hist", 14)
        lgbm = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, pre_start, validation_start, "lgbm", 14)
        pre_base = _base(_blend_dynamic(hist, lgbm))
        pre_base.to_csv(cache, index=False, encoding="utf-8-sig")

    full_base = pd.concat([pre_base, validation_base, old_base, recent_base], ignore_index=True)
    full_base = full_base.sort_values(["event_time", "symbol"]).drop_duplicates(["event_time", "symbol"], keep="last").reset_index(drop=True)
    events = v94._build_events()
    event_features = events[["event_time", "symbol", "label", "future_return", *v21.FEATURE_COLUMNS]].copy()
    state = v100._state_features(full_base)
    state_columns = [
        "event_time",
        "symbol",
        *[
            column
            for column in RISK_FEATURES
            if column in state.columns and column not in event_features.columns
        ],
    ]
    feature_frame = event_features.merge(state[state_columns], on=["event_time", "symbol"], how="inner", validate="one_to_one")
    feature_frame["symbol_code"] = feature_frame["symbol"].eq("BTCUSDT").astype(int)
    hour = feature_frame["event_time"].dt.hour + feature_frame["event_time"].dt.minute / 60.0
    feature_frame["hour_sin"] = np.sin(2.0 * np.pi * hour / 24.0)
    feature_frame["hour_cos"] = np.cos(2.0 * np.pi * hour / 24.0)
    missing = [column for column in RISK_FEATURES if column not in feature_frame.columns]
    if missing:
        raise RuntimeError(f"missing risk features: {missing}")

    # One frozen risk fit for each chronological evaluation segment.
    cutoffs = {
        "validation": validation_start,
        "old_oos": old_start,
        "recent": recent_start,
    }
    risk_tables: dict[str, pd.DataFrame] = {}
    for name, cutoff in cutoffs.items():
        risk_tables[name], _ = _risk_table(feature_frame, cutoff)

    base_sets = {
        "validation": validation_base,
        "old_oos": old_base,
        "recent": recent_base,
    }
    validation_first, validation_second = v92._split_validation(validation_base)
    variants: list[tuple[str, str | None, str | None, float]] = [("fixed_hist075", None, None, 0.0)]
    for kind in RISK_MODELS:
        for mode in RISK_RANKS:
            for beta in (BETA_VALUES if mode == "score_minus_risk" else (0.0,)):
                variants.append((f"{kind}_{mode}_b{beta:.1f}", kind, mode, beta))

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for index, (name, kind, mode, beta) in enumerate(variants, start=1):
        risk_table = risk_tables if kind is not None else {key: None for key in base_sets}
        row = {"variant": name, "risk_model": kind, "risk_mode": mode, "beta": beta}
        for set_name, frame in base_sets.items():
            if set_name == "validation":
                eval_frame = frame
            else:
                eval_frame = frame
            table = risk_table[set_name]
            stats, audit = _evaluate(eval_frame, table, kind, mode, beta)
            row.update(_prefix(set_name, stats))
            audits[(name, set_name)] = audit
        # Validation is split after the single causal risk score was produced.
        val_audit = audits[(name, "validation")]
        # Re-run the two validation halves with the same risk table and model.
        val_first_frame = validation_first
        val_second_frame = validation_second
        for label, part in (("validation_first", val_first_frame), ("validation_second", val_second_frame)):
            stats, audit = _evaluate(part, risk_tables["validation"], kind, mode, beta)
            for key, value in _prefix(label, stats).items():
                row[key] = value
            audits[(name, label)] = audit
        rows.append(row)
        print(json.dumps({"status": "variant", "index": index, "total": len(variants), "variant": name}), flush=True)

    frontier = pd.DataFrame(rows)
    base_row = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]
    eligible = frontier[frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    eligible["val_worst"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].max(axis=1)
    eligible["val_sum"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].sum(axis=1)
    chosen = eligible.sort_values(["val_worst", "val_sum", "validation_first_first_accuracy"], ascending=[True, True, False]).iloc[0] if not eligible.empty else base_row
    guard = frontier[frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["old_oos_failed_campaigns"].le(float(base_row["old_oos_failed_campaigns"])) & frontier["recent_failed_campaigns"].le(float(base_row["recent_failed_campaigns"]))]
    promoted = str(chosen["variant"]) if str(chosen["variant"]) in set(guard["variant"]) else "fixed_hist075"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "fullrisk_frontier_v121.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v121.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m全特征五连错风险探针 V121",
        "",
        "V93方向模型、初始门槛、同向门控和补仓方向冻结；风险模型只用评估段开始前已完成的五笔战役训练，改变初始BTC/ETH候选排序，不改变单线程5笔状态机。",
        "",
        f"validation选择：`{chosen['variant']}`；留出保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(base_row['old_oos_failed_campaigns'])}，近期五连错 {int(base_row['recent_failed_campaigns'])}。",
    ]
    (RESULTS_DIR / "REPORT_V121.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v121.json").write_text(json.dumps({"policy": POLICY, "risk_features": list(RISK_FEATURES), "risk_models": RISK_MODELS, "risk_modes": RISK_RANKS, "chosen": str(chosen["variant"]), "promoted": promoted, "guard_count": int(len(guard))}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "promoted": promoted}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
