#!/usr/bin/env python3
"""V177: causal meta-model for the fifth-attempt direction.

Only campaigns that reach their fifth order are handled by the meta-model.
It predicts whether the unmodified V167 model direction on that fifth row
will be correct, using a fixed small causal feature set trained on earlier
fifth-order rows. If the predicted correctness is below 0.50, the fifth
direction is reversed; otherwise it is kept. The initial selector, V167
retry candidate/fallback, settlement blocking and five-total-attempt limit
are unchanged.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v177"
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
TARGET_INITIAL_PER_DAY = 40.0
FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "ret_1",
    "ret_3",
    "ret_6",
    "path_ret_3",
    "path_ret_10",
    "ctx_ret_10",
    "ctx_ret_30",
    "ctx_ret_60",
    "tech_return_vol_12",
    "tech_direction_run",
    "cross_return_mean_48",
    "hour_sin",
    "hour_cos",
    "is_btc",
)


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation, old, recent = map(_utc, (validation, old, recent))
    first, second = v92._split_validation(validation)
    return {
        "validation_first": first.reset_index(drop=True),
        "validation_second": second.reset_index(drop=True),
        "old_oos": old.reset_index(drop=True),
        "recent": recent.reset_index(drop=True),
    }


def _add_features(segments: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    extra_names = [
        name
        for name in FEATURES
        if name
        not in {
            "p_correct__blend_candidate",
            "p_up__blend_candidate",
            "predicted_label__blend_candidate",
            "cross_return_diff_48",
            "hour_sin",
            "hour_cos",
            "is_btc",
        }
    ]
    extra = events[["event_time", "symbol", *extra_names]].copy()
    extra["event_time"] = pd.to_datetime(extra["event_time"], utc=True)
    output: dict[str, pd.DataFrame] = {}
    for name, frame in segments.items():
        work = frame.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        hours = work["event_time"].dt.hour + work["event_time"].dt.minute / 60.0
        work["hour_sin"] = np.sin(2.0 * np.pi * hours / 24.0)
        work["hour_cos"] = np.cos(2.0 * np.pi * hours / 24.0)
        work["is_btc"] = work["symbol"].eq("BTCUSDT").astype(float)
        output[name] = work.sort_values(
            ["event_time", "symbol"]
        ).reset_index(drop=True)
    return output


def _fifth_rows(frames: list[pd.DataFrame]) -> pd.DataFrame:
    records: list[dict] = []
    for frame in frames:
        _, audit, _ = v167._simulate_candidate(frame)
        lookup = frame.set_index(["event_time", "symbol"])
        complete = audit[
            pd.to_numeric(audit["route_complete"], errors="coerce").eq(1)
        ]
        for route in complete.itertuples(index=False):
            times = [item for item in str(route.route_times).split(";") if item]
            symbols = [item for item in str(route.route_symbols).split(";") if item]
            bases = [
                item for item in str(route.route_base_directions).split(";") if item
            ]
            labels = [item for item in str(route.route_labels).split(";") if item]
            if len(times) < 5 or len(symbols) < 5 or len(bases) < 5 or len(labels) < 5:
                continue
            key = (pd.to_datetime(times[4], utc=True), symbols[4])
            if key not in lookup.index:
                continue
            current = lookup.loc[key]
            if isinstance(current, pd.DataFrame):
                current = current.iloc[0]
            record = {name: current[name] for name in FEATURES}
            base_direction = 1 if bases[4] == "UP" else 0
            label = 1 if labels[4] == "UP" else 0
            record["base_correct"] = int(base_direction == label)
            records.append(record)
    output = pd.DataFrame(records)
    if output.empty or output["base_correct"].nunique() < 2:
        raise RuntimeError("insufficient fifth-attempt labels")
    return output


def _fit_model(frames: list[pd.DataFrame]) -> tuple[Pipeline, dict]:
    training = _fifth_rows(frames)
    y = training["base_correct"].astype(int)
    model = Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            (
                "classifier",
                LogisticRegression(
                    C=0.10,
                    class_weight="balanced",
                    max_iter=2000,
                    random_state=177,
                ),
            ),
        ]
    )
    model.fit(training[list(FEATURES)], y)
    return model, {
        "train_rows": int(len(training)),
        "train_base_correct": int(y.sum()),
        "train_base_accuracy": float(y.mean()),
    }


def _simulate(frame: pd.DataFrame, model: Pipeline | None) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    context = prepared["context"]
    meta_p_correct = None
    if model is not None:
        meta_p_correct = model.predict_proba(
            context.frame[list(FEATURES)]
        )[:, 1]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = flips = 0
    v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            row_index = v167._choose_with_opposite_fallback(
                prepared, time_index, "current",
                int(attempts[-1]["executed"]), str(attempts[-1]["symbol"])
            )
            if row_index < 0:
                continue
            current_base = int(prepared["base_preds"][row_index])
            flip = (
                len(attempts) == 4
                and meta_p_correct is not None
                and np.isfinite(meta_p_correct[row_index])
                and float(meta_p_correct[row_index]) < 0.50
            )
            executed = 1 - current_base if flip else current_base
            flips += int(flip)

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": executed,
                "initial_direction": executed,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        label = int(prepared["labels"][row_index])
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": int(prepared["base_preds"][row_index]),
                "executed": executed,
                "label": label,
                "score": float(prepared["scores"][row_index]),
                "p_up": float(prepared["p_up"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(attempts) >= 5:
            routes.append(v70._route_record(active, bool(correct), True))
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = prepared["days"]
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / max(days, 1)),
        "orders": int(orders),
        "orders_per_day": float(orders / max(days, 1)),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(days, 1)),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
        "fifth_flips": int(flips),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _add_features(_load_segments())
    baseline: dict[str, dict] = {}
    baseline_audits: dict[str, pd.DataFrame] = {}
    for segment in SEGMENTS:
        baseline[segment], baseline_audits[segment] = _simulate(
            segments[segment], None
        )

    training_sets = {
        "validation_second": ["validation_first"],
        "old_oos": ["validation_first", "validation_second"],
        "recent": ["validation_first", "validation_second", "old_oos"],
    }
    models: dict[str, Pipeline] = {}
    metadata: dict[str, dict] = {}
    for target, names in training_sets.items():
        models[target], metadata[target] = _fit_model(
            [segments[name] for name in names]
        )

    candidate = dict(baseline)
    candidate_audits = dict(baseline_audits)
    for target, model in models.items():
        candidate[target], candidate_audits[target] = _simulate(
            segments[target], model
        )

    rows: list[dict] = []
    for name, values in (
        ("v167_frozen_baseline", baseline),
        ("fifth_attempt_meta_v177", candidate),
    ):
        row = {"configuration": name}
        for segment in SEGMENTS:
            row.update(_prefix(segment, values[segment]))
        rows.append(row)
    frontier = pd.DataFrame(rows)
    capacity_ok = all(
        candidate[segment]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for segment in SEGMENTS
    )
    no_worse = all(
        candidate[segment][metric] <= baseline[segment][metric]
        for segment in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        candidate[segment][metric] < baseline[segment][metric]
        for segment in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    frontier["capacity_ok"] = int(capacity_ok)
    frontier["no_worse"] = int(no_worse)
    frontier["strict_improvement"] = int(strict)
    frontier["promoted"] = frontier["configuration"].eq(
        "fifth_attempt_meta_v177" if guard else "v167_frozen_baseline"
    ).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "fifth_attempt_meta_frontier_v177.csv",
        index=False,
        encoding="utf-8-sig",
    )
    for name, audit in candidate_audits.items():
        audit.insert(0, "configuration", "fifth_attempt_meta_v177")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{name}_v177.csv",
            index=False,
            encoding="utf-8-sig",
        )
    report = [
        "# 第五笔方向元模型探针 V177",
        "",
        "模型只在第五笔触发，训练标签是更早已完成战役中第五笔未修改模型方向是否正确；当前和未来标签没有进入特征。若预测第五笔原方向正确率低于0.50才反向，其余路径完全沿用V167。",
        f"容量保护：`{capacity_ok}`；失败/未完成不增加：`{no_worse}`；严格改善：`{strict}`；外层保护：`{'PASS' if guard else 'FAIL'}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        pd.DataFrame(metadata).T.to_markdown(floatfmt=".4f"),
        "",
        "第五笔元模型若未通过四段保护，不替换V167。",
    ]
    (RESULTS_DIR / "REPORT_V177.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v177.json").write_text(
        json.dumps(
            {
                "features": list(FEATURES),
                "threshold": 0.50,
                "training_sets": training_sets,
                "training_metadata": metadata,
                "guard": {
                    "capacity_ok": capacity_ok,
                    "no_worse": no_worse,
                    "strict_improvement": strict,
                },
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
