#!/usr/bin/env python3
"""V156: causal cross-horizon retry audit under the strict one-order state machine.

The frozen V93 policy opens only a 10m initial contract.  V156 asks one narrow
question: after a 10m loss, can a *causal* 30m/60m candidate be used for the
next attempt without increasing five-loss campaigns, while respecting the
fact that a longer contract blocks the next order until its settlement?

The auxiliary 30m/60m probabilities are 14-day rolling HistGB predictions on
rolling-start events.  Initial selection, thresholds and route choices are
selected from two chronological validation halves.  The independent old OOS
and recent extension are audits only.

Unlike the earlier mixed-horizon probes, this simulator does not settle a
30m/60m attempt at its opening timestamp.  It records the label at launch but
only makes it actionable at ``event_time + horizon``.  This is essential for
the user's single-order requirement.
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

import flow_feature_optimizer_v12 as v12  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v156"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
AUX_HORIZONS = (30, 60)
MAX_ATTEMPTS = 5
STEP_DAYS = 14
TARGET_PER_DAY = 40.0

# V93's initial policy is frozen.  For the new retry candidates we test only
# a small, predeclared threshold set; 10m keeps V93's retry threshold.
RETRY_10M_THRESHOLD = 0.54
AUX_RETRY_THRESHOLDS = (0.52, 0.54, 0.56)
RETRY_MODES = ("baseline_10m", "mixed_none", "mixed_same_direction")
_MAP_CACHE: dict[
    tuple[int, int, str, float | None, tuple],
    tuple[dict, dict, list[pd.Timestamp]],
] = {}


def _load_raw_extended(symbol: str) -> pd.DataFrame:
    columns = [
        "open_time", "open", "high", "low", "close", "volume",
        "quote_vol", "trades", "taker_buy_base", "taker_buy_quote",
    ]
    frames: list[pd.DataFrame] = []
    for root in (MODULE_DIR / "data", MODULE_DIR / "data_recent"):
        path = root / "1m" / f"{symbol}_1m.csv"
        if path.exists():
            frames.append(pd.read_csv(path, usecols=columns))
    if not frames:
        raise FileNotFoundError(symbol)
    raw = pd.concat(frames, ignore_index=True)
    raw["dt"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    raw = raw.sort_values("dt").drop_duplicates("dt").set_index("dt")
    raw = raw.drop(columns=["open_time"]).astype(float)
    gaps = raw.index.to_series().diff().dropna()
    if not gaps.eq(pd.Timedelta(minutes=1)).all():
        raise RuntimeError(f"{symbol}: extended 1m data has a timestamp gap")
    return raw


def _build_auxiliary_events() -> pd.DataFrame:
    """Build rolling 30m/60m events from exact BTCUSDT/ETHUSDT symbols."""
    raw_by_symbol = {symbol: _load_raw_extended(symbol) for symbol in SYMBOLS}
    base_by_symbol = {
        symbol: v12.aggregate_bars_with_flow(raw_by_symbol[symbol], 10)
        for symbol in SYMBOLS
    }
    rolling_by_symbol = {
        symbol: {
            horizon: v35.rolling_bars(base_by_symbol[symbol], horizon)
            for horizon in (10, 30, 60)
        }
        for symbol in SYMBOLS
    }
    frames: list[pd.DataFrame] = []
    for symbol in SYMBOLS:
        for horizon in AUX_HORIZONS:
            frame = v35.build_events_rolling(
                symbol,
                horizon,
                raw_by_symbol[symbol],
                base_by_symbol[symbol],
                rolling_by_symbol,
            )
            frames.append(frame)
            print(
                json.dumps(
                    {
                        "built": True,
                        "symbol": symbol,
                        "horizon_minutes": horizon,
                        "rows": len(frame),
                        "start": frame["event_time"].min().isoformat(),
                        "end": frame["event_time"].max().isoformat(),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ).reset_index(drop=True)


def _dynamic_predictions(
    events: pd.DataFrame,
    horizon: int,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Causal 14-day rolling HistGB predictions for one auxiliary horizon."""
    event_frame = events[events["horizon_minutes"].eq(horizon)].copy()
    parts: list[pd.DataFrame] = []
    cursor = pd.Timestamp(start)
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        label_end = event_frame["event_time"] + pd.Timedelta(minutes=horizon)
        train = event_frame[
            event_frame["event_time"].lt(cursor) & label_end.le(cursor)
        ].copy()
        evaluation = event_frame[
            event_frame["event_time"].ge(cursor)
            & label_end.le(block_end)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        model = v62._make_estimator("hist")
        model.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        output = evaluation[
            ["event_time", "symbol", "horizon_minutes", "label", "future_return"]
        ].copy()
        output["p_up"] = p_up
        output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
        output["predicted_label"] = (p_up >= 0.5).astype(int)
        output["direction"] = np.where(output["predicted_label"].eq(1), "UP", "DOWN")
        output["model_name"] = "v156_dyn_hist_exp14"
        parts.append(output)
        print(
            json.dumps(
                {
                    "status": "rolling_fit",
                    "horizon_minutes": horizon,
                    "cutoff": cursor.isoformat(),
                    "train_rows": len(train),
                    "evaluation_rows": len(evaluation),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        cursor = block_end
    if not parts:
        raise RuntimeError(f"no auxiliary predictions for {horizon}m")
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _initial_threshold(policy: dict, symbol: str, event_time: pd.Timestamp) -> float:
    threshold = float(policy["initial_thresholds"][symbol])
    for adjustment in policy["adjustments"]:
        if int(adjustment["hour_block_utc"]) == int(event_time.hour // 4) and str(
            adjustment["symbol"]
        ) == symbol:
            threshold += float(adjustment["delta"])
    return threshold


def _same_direction(group: pd.DataFrame) -> bool:
    return len(group) >= 2 and group["predicted_label"].astype(int).nunique() == 1


def _candidate_maps(
    target: pd.DataFrame,
    aux: pd.DataFrame,
    policy: dict,
    aux_threshold: float,
    mode: str,
) -> tuple[dict[pd.Timestamp, pd.Series], dict[pd.Timestamp, pd.Series], list[pd.Timestamp]]:
    """Return initial candidates, retry candidates, and all observable times."""
    cache_threshold = None if mode == "baseline_10m" else float(aux_threshold)
    policy_key = (
        str(policy.get("name", "")),
        tuple(
            sorted(
                (str(symbol), float(threshold))
                for symbol, threshold in policy["initial_thresholds"].items()
            )
        ),
        tuple(
            (
                int(adjustment["hour_block_utc"]),
                str(adjustment["symbol"]),
                float(adjustment["delta"]),
            )
            for adjustment in policy["adjustments"]
        ),
    )
    # The policy changes initial eligibility.  It must be part of the cache
    # key; otherwise a threshold frontier can silently reuse another policy's
    # candidate map and report the wrong capacity/risk trade-off.
    cache_key = (id(target), id(aux), mode, cache_threshold, policy_key)
    cached = _MAP_CACHE.get(cache_key)
    if cached is not None:
        return cached

    target = target.copy()
    target["horizon_minutes"] = 10
    target = target.rename(
        columns={
            "p_up__blend_candidate": "p_up",
            "p_correct__blend_candidate": "p_correct",
            "predicted_label__blend_candidate": "predicted_label",
        }
    )
    target["direction"] = np.where(target["predicted_label"].eq(1), "UP", "DOWN")
    target["future_return"] = np.nan
    aux = aux.copy()
    all_rows = pd.concat(
        [
            target[[
                "event_time", "symbol", "horizon_minutes", "label", "p_up",
                "p_correct", "predicted_label", "direction", "future_return",
            ]],
            aux[[
                "event_time", "symbol", "horizon_minutes", "label", "p_up",
                "p_correct", "predicted_label", "direction", "future_return",
            ]],
        ],
        ignore_index=True,
    ).sort_values(["event_time", "horizon_minutes", "symbol"]).reset_index(drop=True)

    initial: dict[pd.Timestamp, pd.Series] = {}
    retry: dict[pd.Timestamp, pd.Series] = {}
    for event_time, group in all_rows.groupby("event_time", sort=True):
        ten = group[group["horizon_minutes"].eq(10)].copy()
        if len(ten) >= 2 and _same_direction(ten):
            eligible = ten[
                ten.apply(
                    lambda row: float(row["p_correct"])
                    >= _initial_threshold(policy, str(row["symbol"]), event_time),
                    axis=1,
                )
            ]
            if not eligible.empty:
                initial[event_time] = eligible.sort_values(
                    ["p_correct", "symbol"], ascending=[False, True]
                ).iloc[0]

        ten_retry = ten[ten["p_correct"].ge(RETRY_10M_THRESHOLD)].copy()
        if len(ten) >= 2 and _same_direction(ten):
            ten_retry = ten_retry[ten_retry["predicted_label"].eq(ten["predicted_label"].iloc[0])]
        else:
            # V93's retry gate is a true symbol-consensus gate: when BTC and
            # ETH disagree, neither 10m row is eligible for that retry.
            ten_retry = ten_retry.iloc[0:0]

        if mode == "baseline_10m":
            candidates = ten_retry
        else:
            aux_group = group[group["horizon_minutes"].isin(AUX_HORIZONS)].copy()
            candidates = pd.concat(
                [ten_retry, aux_group[aux_group["p_correct"].ge(aux_threshold)]],
                ignore_index=True,
            )
            if mode == "mixed_same_direction":
                kept: list[pd.DataFrame] = []
                for horizon, horizon_group in candidates.groupby("horizon_minutes"):
                    if _same_direction(horizon_group):
                        kept.append(horizon_group)
                candidates = pd.concat(kept, ignore_index=True) if kept else candidates.iloc[0:0]
        if not candidates.empty:
            retry[event_time] = candidates.sort_values(
                ["p_correct", "horizon_minutes", "symbol"],
                ascending=[False, False, True],
            ).iloc[0]

    times = sorted(pd.to_datetime(all_rows["event_time"], utc=True).drop_duplicates().tolist())
    result = (initial, retry, times)
    _MAP_CACHE[cache_key] = result
    return result


def _route_record(active: dict, success: bool | None, complete: bool) -> dict:
    attempts = active["attempts"]
    return {
        "initial_time": active["initial_time"],
        "initial_symbol": active["initial_symbol"],
        "initial_horizon": active["initial_horizon"],
        "initial_p_correct": active["initial_score"],
        "initial_direction": "UP" if active["initial_direction"] else "DOWN",
        "first_correct": attempts[0].get("correct", np.nan),
        "success": success,
        "failure_after_5": int(not success) if success is not None else np.nan,
        "attempts_used": len(attempts),
        "topups_used": len(attempts) - 1,
        "route_complete": int(complete),
        "route_times": ";".join(str(a["time"]) for a in attempts),
        "route_symbols": ";".join(a["symbol"] for a in attempts),
        "route_horizons": ";".join(str(a["horizon"]) for a in attempts),
        "route_directions": ";".join("UP" if a["direction"] else "DOWN" for a in attempts),
        "route_labels": ";".join("UP" if a["label"] else "DOWN" for a in attempts),
        "route_p_corrects": ";".join(f"{a['score']:.6f}" for a in attempts),
        "route_stakes": ";".join(f"{a['stake']:.6f}" for a in attempts),
        "recovery_stake_pnl": (
            (1.0 if success else -sum(a["stake"] for a in attempts))
            if complete
            else np.nan
        ),
    }


def _simulate(target: pd.DataFrame, aux: pd.DataFrame, policy: dict, aux_threshold: float, mode: str, with_routes: bool = False):
    initial, retry, times = _candidate_maps(target, aux, policy, aux_threshold, mode)
    if not times:
        return {}, pd.DataFrame()
    days = int((times[-1].normalize() - times[0].normalize()).days + 1)
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    complete = 0
    successes = 0
    failures = 0
    first_correct = 0
    attempts_total = 0
    pnl = 0.0
    max_attempts = 0
    max_topups = 0
    incomplete = 0

    def close_route(success: bool, final_time: pd.Timestamp) -> None:
        nonlocal active, complete, successes, failures, first_correct, attempts_total, pnl, max_attempts, max_topups
        assert active is not None
        complete += 1
        successes += int(success)
        failures += int(not success)
        first_correct += int(active["attempts"][0]["correct"])
        attempts_total += len(active["attempts"])
        pnl += 1.0 if success else -sum(a["stake"] for a in active["attempts"])
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)
        if with_routes:
            routes.append(_route_record(active, success, True))
        active = None

    for current_time in times:
        # A previous attempt becomes actionable only at its settlement time.
        if active is not None and not active["settled"] and current_time >= active["settlement_time"]:
            attempt = active["attempts"][-1]
            attempt["correct"] = int(attempt["direction"] == attempt["label"])
            active["settled"] = True
            if attempt["correct"]:
                close_route(True, current_time)
            elif len(active["attempts"]) >= MAX_ATTEMPTS:
                close_route(False, current_time)

        if active is None:
            candidate = initial.get(current_time)
        elif active["settled"]:
            candidate = retry.get(current_time)
        else:
            candidate = None

        if candidate is None:
            continue

        if active is None:
            active = {
                "initial_time": current_time,
                "initial_symbol": str(candidate["symbol"]),
                "initial_horizon": int(candidate["horizon_minutes"]),
                "initial_score": float(candidate["p_correct"]),
                "initial_direction": int(candidate["predicted_label"]),
                "attempts": [],
            }

        attempts = active["attempts"]
        index = len(attempts)
        odds = float(v92.v70.base.ODDS[int(candidate["horizon_minutes"])])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if index == 0 else (cumulative_loss + 1.0) / odds
        attempts.append(
            {
                "time": current_time,
                "symbol": str(candidate["symbol"]),
                "horizon": int(candidate["horizon_minutes"]),
                "direction": int(candidate["predicted_label"]),
                "label": int(candidate["label"]),
                "score": float(candidate["p_correct"]),
                "stake": float(stake),
                "correct": np.nan,
            }
        )
        active["settlement_time"] = current_time + pd.Timedelta(minutes=int(candidate["horizon_minutes"]))
        active["settled"] = False
        orders += 1

    if active is not None and active["attempts"]:
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)
        if with_routes:
            routes.append(_route_record(active, None, False))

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
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["worst_validation_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["sum_validation_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        ["worst_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day", "sum_validation_failures"],
        ascending=[True, False, False, True],
    ).iloc[0]


def _segment_frames() -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict[str, pd.DataFrame]]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    return (
        {
            "validation_first": validation_first,
            "validation_second": validation_second,
            "validation_full": validation,
            "old": old,
            "recent": recent,
        },
        validation,
        {"recent": recent},
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments, validation, _ = _segment_frames()
    aux_events = _build_auxiliary_events()

    train_end = pd.Timestamp(validation["event_time"].min())
    old_end = pd.Timestamp(segments["old"]["event_time"].max())
    recent_start = pd.Timestamp(segments["recent"]["event_time"].min())
    aux_old = {}
    aux_recent = {}
    for horizon in AUX_HORIZONS:
        old_path = RESULTS_DIR / f"predictions_old_{horizon}m_v156.csv"
        recent_path = RESULTS_DIR / f"predictions_recent_{horizon}m_v156.csv"
        if old_path.exists():
            old_pred = pd.read_csv(old_path, parse_dates=["event_time"])
            old_pred["event_time"] = pd.to_datetime(old_pred["event_time"], utc=True)
        else:
            old_pred = _dynamic_predictions(aux_events, horizon, train_end, old_end + pd.Timedelta(minutes=1))
        horizon_data_end = (
            pd.Timestamp(
                aux_events.loc[aux_events["horizon_minutes"].eq(horizon), "event_time"].max()
            )
            + pd.Timedelta(minutes=horizon + 1)
        )
        if recent_path.exists():
            recent_pred = pd.read_csv(recent_path, parse_dates=["event_time"])
            recent_pred["event_time"] = pd.to_datetime(recent_pred["event_time"], utc=True)
        else:
            recent_pred = _dynamic_predictions(aux_events, horizon, recent_start, horizon_data_end)
        aux_old[horizon] = old_pred
        aux_recent[horizon] = recent_pred
        old_pred.to_csv(RESULTS_DIR / f"predictions_old_{horizon}m_v156.csv", index=False, encoding="utf-8-sig")
        recent_pred.to_csv(RESULTS_DIR / f"predictions_recent_{horizon}m_v156.csv", index=False, encoding="utf-8-sig")

    # Keep auxiliary rows in the same segment time range as the target frame.
    aux_by_segment: dict[str, pd.DataFrame] = {}
    for segment, target in segments.items():
        if segment.startswith("validation"):
            lo, hi = pd.Timestamp(target["event_time"].min()), pd.Timestamp(target["event_time"].max())
            source = aux_old
        elif segment == "old":
            lo, hi = pd.Timestamp(target["event_time"].min()), pd.Timestamp(target["event_time"].max())
            source = aux_old
        else:
            lo, hi = pd.Timestamp(target["event_time"].min()), pd.Timestamp(target["event_time"].max())
            source = aux_recent
        pieces = []
        for horizon in AUX_HORIZONS:
            frame = source[horizon]
            pieces.append(frame[frame["event_time"].between(lo, hi)].copy())
        aux_by_segment[segment] = pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame()

    policy = next(item for item in v92.POLICIES if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp")
    rows: list[dict] = []
    # The lowest-threshold, no-gate mixed route is the capacity upper bound
    # for every stricter mixed variant.  If it fails the 40/day floor, higher
    # thresholds and same-direction gating cannot become feasible.  Evaluate
    # that upper bound plus the frozen baseline only; this keeps the probe
    # deliberately small and avoids a redundant parameter sweep.
    specs = [("baseline_10m", RETRY_10M_THRESHOLD), ("mixed_none", min(AUX_RETRY_THRESHOLDS))]
    for mode, aux_threshold in specs:
        row = {"mode": mode, "aux_retry_threshold": aux_threshold}
        for segment in ("validation_first", "validation_second", "validation_full", "old", "recent"):
            stats, _ = _simulate(
                segments[segment],
                aux_by_segment[segment],
                policy,
                aux_threshold,
                mode,
            )
            row.update(_prefix(segment, stats))
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    chosen_mode = str(chosen["mode"])
    chosen_threshold = float(chosen["aux_retry_threshold"])
    chosen_stats, chosen_audit = _simulate(
        segments["old"],
        aux_by_segment["old"],
        policy,
        chosen_threshold,
        chosen_mode,
        with_routes=True,
    )
    chosen_audit.insert(0, "mode", chosen_mode)
    chosen_audit.insert(1, "aux_retry_threshold", chosen_threshold)
    chosen_audit.to_csv(RESULTS_DIR / "signal_audit_old_selected_v156.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["mode"].eq(chosen_mode) & frontier["aux_retry_threshold"].eq(chosen_threshold)
    ).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "old_failed_campaigns", "recent_failed_campaigns", "recent_initial_signals_per_day"],
        ascending=[False, True, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "cross_horizon_retry_frontier_v156.csv", index=False, encoding="utf-8-sig")

    baseline = frontier[(frontier["mode"].eq("baseline_10m")) & frontier["aux_retry_threshold"].eq(0.54)].iloc[0]
    selected = frontier[frontier["selected_on_validation"].eq(1)].iloc[0]
    selected_capacity = bool(
        all(float(selected[f"{seg}_initial_signals_per_day"]) >= TARGET_PER_DAY for seg in ("validation_first", "validation_second", "old", "recent"))
    )
    selected_no_worse = bool(
        all(int(selected[f"{seg}_failed_campaigns"]) <= int(baseline[f"{seg}_failed_campaigns"]) for seg in ("validation_first", "validation_second", "old", "recent"))
    )
    strict = bool(
        selected_no_worse
        and any(int(selected[f"{seg}_failed_campaigns"]) < int(baseline[f"{seg}_failed_campaigns"]) for seg in ("validation_first", "validation_second", "old", "recent"))
    )
    promote = bool(selected_capacity and selected_no_worse and strict)

    report = [
        "# 严格单线程跨周期补仓审计 V156",
        "",
        "初始信号冻结为V93的10m BTCUSDT/ETHUSDT规则；仅在前一笔结算后，测试是否允许下一笔切换到因果30m/60m候选。30m/60m尝试按真实结算时间阻塞后续订单，不把开仓时刻当成结算时刻。",
        "",
        f"validation选择：`{chosen_mode}`，30m/60m补仓门槛 `{chosen_threshold:.2f}`。",
        f"外层保护：容量={selected_capacity}；五连错不变差={selected_no_worse}；严格改善={strict}；升级={promote}。",
        "",
        pd.DataFrame([selected]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "V156不改变V93推荐；只有容量、验证两段和旧/近期审计同时通过时才允许升级。",
        "",
        "完整前沿：`cross_horizon_retry_frontier_v156.csv`；旧OOS逐战役：`signal_audit_old_selected_v156.csv`。",
        "",
        "该实验仍是历史回测，不能保证未来每个战役五笔内命中。",
    ]
    (RESULTS_DIR / "REPORT_V156.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v156.json").write_text(
        json.dumps(
            {
                "initial_policy": policy,
                "retry_modes": list(RETRY_MODES),
                "aux_retry_thresholds": list(AUX_RETRY_THRESHOLDS),
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation first half + second half",
                "selected_mode": chosen_mode,
                "selected_aux_retry_threshold": chosen_threshold,
                "outer_capacity": selected_capacity,
                "outer_no_worse": selected_no_worse,
                "outer_strict_improvement": strict,
                "promote": promote,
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
                "selected_mode": chosen_mode,
                "selected_aux_retry_threshold": chosen_threshold,
                "promote": promote,
                "old": chosen_stats,
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
