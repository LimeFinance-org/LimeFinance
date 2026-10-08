#!/usr/bin/env python3
"""V134: a deliberately tiny causal temporal probe.

V93 remains the frozen execution baseline.  This experiment adds one small
sequence model only: a two-layer 1-D convolution over the current and prior
11 completed 10-minute feature rows.  It is pooled across BTCUSDT/ETHUSDT,
uses a fixed 14-day rolling training window, and is trained once per causal
14-day prediction block.  No feature, architecture, epoch, window, or blend
weight is selected from OOS data.

The output is a diagnostic frontier, not an automatic strategy change.  A
temporal candidate can replace V93 only if validation selects it, both old
OOS and the independent recent window retain at least 40 initial campaigns per
day, neither guard window has more five-wrong campaigns than V93, and at least
one guard window strictly improves.  Otherwise the promoted result is exactly
the V93 baseline.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v134"
RECENT_PREDICTIONS = MODULE_DIR / "results_v94" / "predictions_recent_v94.csv"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
SEQUENCE_LENGTH = 12
TRAIN_DAYS = 14
STEP_DAYS = 14
EPOCHS = 8
BATCH_SIZE = 256
SEED = 134
MAX_ATTEMPTS = 5

# This list is fixed before reading any validation/OOS result.  The sequence
# deliberately uses a compact subset of V21 features rather than feeding all
# 233 columns to a neural net.  Every feature is computed from the current or
# earlier completed bar.
SEQUENCE_FEATURES = (
    "tech_body_signed",
    "tech_range",
    "tech_close_pos",
    "tech_body_to_range",
    "tech_direction_run",
    "tech_ema_gap_3_8",
    "tech_ema_gap_5_13",
    "tech_macd_hist",
    "tech_adx_14",
    "tech_di_spread_14",
    "tech_bb_pos_24",
    "tech_return_vol_24",
    "tech_up_rate_24",
    "tech_volume_rel_24",
    "buy_ratio_quote",
    "buy_imbalance_6",
    "quote_vol_z_24",
    "trades_z_24",
    "cross_return_diff_6",
    "cross_return_diff_12",
    "cross_return_diff_48",
    "cross_corr_24",
    "cross_relative_vol_24",
)

# Only the temporal contribution is varied.  Weight 0 is the exact V93
# baseline; the remaining weights are declared here before any result is
# inspected.  A broad neural-only route is retained as a diagnostic control.
BLEND_WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)


class TinyTemporalCNN(nn.Module):
    """Small fixed-capacity sequence classifier."""

    def __init__(self, feature_count: int) -> None:
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv1d(feature_count, 16, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.Conv1d(16, 8, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.AdaptiveAvgPool1d(1),
        )
        self.head = nn.Linear(8, 1)

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        encoded = self.encoder(values).squeeze(-1)
        return self.head(encoded).squeeze(-1)


def _load_base_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(RECENT_PREDICTIONS, parse_dates=["event_time"])
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    frames = [validation, old_oos, recent]
    base = pd.concat(frames, ignore_index=True, sort=False)
    base["event_time"] = pd.to_datetime(base["event_time"], utc=True)
    base = base.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    keys = ["event_time", "symbol"]
    if base.duplicated(keys).any():
        raise RuntimeError("V93 base frames contain duplicate event_time/symbol keys")
    return validation, old_oos, recent, base


def _prepare_event_sequences(events: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    events = events.sort_values(["event_time", "symbol"]).reset_index(drop=True).copy()
    missing = [column for column in SEQUENCE_FEATURES if column not in events.columns]
    if missing:
        raise RuntimeError(f"missing temporal features: {missing}")

    raw = events[list(SEQUENCE_FEATURES)].to_numpy(dtype=np.float32)
    symbol_feature = (events["symbol"].astype(str).eq("ETHUSDT")).to_numpy(
        dtype=np.float32
    )[:, None]
    raw = np.concatenate([raw, symbol_feature], axis=1)
    row_count, feature_count = raw.shape
    sequence_indices = np.full(
        (row_count, SEQUENCE_LENGTH), -1, dtype=np.int32
    )
    for _, positions in events.groupby("symbol", sort=False).indices.items():
        positions = np.asarray(positions, dtype=np.int32)
        for position in range(SEQUENCE_LENGTH - 1, len(positions)):
            sequence_indices[positions[position]] = positions[
                position - SEQUENCE_LENGTH + 1 : position + 1
            ]

    valid = sequence_indices[:, 0] >= 0
    sequences = np.full(
        (row_count, SEQUENCE_LENGTH, feature_count),
        np.nan,
        dtype=np.float32,
    )
    sequences[valid] = raw[sequence_indices[valid]]
    return events, sequences, valid


def _fit_scaler(train_values: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    flattened = train_values.reshape(-1, train_values.shape[-1]).astype(np.float64)
    medians = np.nanmedian(flattened, axis=0)
    medians = np.where(np.isfinite(medians), medians, 0.0)
    filled = np.where(np.isfinite(flattened), flattened, medians)
    means = filled.mean(axis=0)
    scales = filled.std(axis=0)
    scales = np.where(np.isfinite(scales) & (scales > 1e-8), scales, 1.0)
    return medians.astype(np.float32), means.astype(np.float32), scales.astype(np.float32)


def _transform(
    values: np.ndarray,
    medians: np.ndarray,
    means: np.ndarray,
    scales: np.ndarray,
) -> np.ndarray:
    output = np.where(np.isfinite(values), values, medians[None, None, :])
    output = (output - means[None, None, :]) / scales[None, None, :]
    # Fixed numerical guard, not a fitted hyperparameter.
    return np.clip(output, -8.0, 8.0).astype(np.float32)


def _fit_predict(
    sequences: np.ndarray,
    labels: np.ndarray,
    train_rows: np.ndarray,
    evaluation_rows: np.ndarray,
    fit_number: int,
) -> np.ndarray:
    if len(train_rows) == 0 or len(evaluation_rows) == 0:
        return np.full(len(evaluation_rows), np.nan, dtype=float)

    medians, means, scales = _fit_scaler(sequences[train_rows])
    train_values = _transform(sequences[train_rows], medians, means, scales)
    evaluation_values = _transform(sequences[evaluation_rows], medians, means, scales)
    torch.manual_seed(SEED + fit_number)
    model = TinyTemporalCNN(train_values.shape[-1])
    optimizer = torch.optim.Adam(model.parameters(), lr=0.001, weight_decay=1e-4)
    criterion = nn.BCEWithLogitsLoss()
    dataset = TensorDataset(
        torch.from_numpy(train_values.transpose(0, 2, 1)),
        torch.from_numpy(labels[train_rows].astype(np.float32)),
    )
    loader = DataLoader(
        dataset,
        batch_size=BATCH_SIZE,
        shuffle=True,
        drop_last=False,
        num_workers=0,
        generator=torch.Generator().manual_seed(SEED + fit_number),
    )
    model.train()
    for _ in range(EPOCHS):
        for batch_values, batch_labels in loader:
            optimizer.zero_grad(set_to_none=True)
            loss = criterion(model(batch_values), batch_labels)
            loss.backward()
            optimizer.step()

    model.eval()
    with torch.no_grad():
        logits = model(torch.from_numpy(evaluation_values.transpose(0, 2, 1)))
        return torch.sigmoid(logits).cpu().numpy().astype(float)


def _rolling_predictions(
    events: pd.DataFrame,
    sequences: np.ndarray,
    sequence_valid: np.ndarray,
    base: pd.DataFrame,
) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    events = events.copy()
    events["_row_id"] = np.arange(len(events), dtype=np.int32)
    target = base[keys].merge(
        events[keys + ["_row_id"]],
        on=keys,
        how="left",
        validate="one_to_one",
    )
    if target["_row_id"].isna().any():
        missing = int(target["_row_id"].isna().sum())
        raise RuntimeError(f"temporal event feature join missing {missing} base rows")
    target["_row_id"] = target["_row_id"].astype(np.int32)

    event_times = events["event_time"]
    labels = events["label"].astype(int).to_numpy()
    output_parts: list[pd.DataFrame] = []
    cursor = target["event_time"].min()
    end = target["event_time"].max() + pd.Timedelta(minutes=HORIZON_MINUTES)
    fit_number = 0
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        train_mask = (
            (event_times < cursor)
            & (event_times + pd.Timedelta(minutes=HORIZON_MINUTES) <= cursor)
            & (event_times >= cursor - pd.Timedelta(days=TRAIN_DAYS))
            & sequence_valid
        )
        evaluation = target[
            (target["event_time"] >= cursor)
            & (target["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= block_end)
        ].sort_values(keys)
        evaluation_rows = evaluation["_row_id"].to_numpy(dtype=np.int32)
        train_rows = np.flatnonzero(train_mask).astype(np.int32)
        p_up = _fit_predict(
            sequences,
            labels,
            train_rows,
            evaluation_rows,
            fit_number,
        )
        output = evaluation[keys].copy()
        output["p_up__temporal_cnn"] = p_up
        output_parts.append(output)
        print(
            json.dumps(
                {
                    "status": "temporal_fit",
                    "cutoff": str(cursor),
                    "block_end": str(block_end),
                    "train_rows": int(len(train_rows)),
                    "evaluation_rows": int(len(evaluation_rows)),
                }
            ),
            flush=True,
        )
        cursor = block_end
        fit_number += 1

    predictions = pd.concat(output_parts, ignore_index=True).sort_values(keys).reset_index(drop=True)
    if predictions["p_up__temporal_cnn"].isna().any():
        raise RuntimeError("temporal model produced missing predictions")
    if predictions.duplicated(keys).any() or len(predictions) != len(base):
        raise RuntimeError("temporal prediction key coverage is not one-to-one with base")
    return predictions


def _candidate_frame(base: pd.DataFrame, temporal: pd.DataFrame, temporal_weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base[keys + ["label", "cross_return_diff_48"]].merge(
        temporal,
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    base_p = base.set_index(keys)["p_up__blend_candidate"].reindex(
        pd.MultiIndex.from_frame(output[keys])
    ).to_numpy(dtype=float)
    temporal_p = output["p_up__temporal_cnn"].to_numpy(dtype=float)
    weight = float(temporal_weight)
    p_up = (1.0 - weight) * base_p + weight * temporal_p
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
            "temporal_weight",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]


def _guard(chosen: pd.Series, baseline: pd.Series) -> bool:
    capacity_ok = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
    )
    failures_not_worse = bool(
        int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    strict_improvement = bool(
        int(chosen["old_oos_failed_campaigns"]) < int(baseline["old_oos_failed_campaigns"])
        or int(chosen["recent_failed_campaigns"]) < int(baseline["recent_failed_campaigns"])
    )
    return capacity_ok and failures_not_worse and strict_improvement


def main() -> int:
    warnings.filterwarnings("ignore")
    torch.set_num_threads(1)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent, base = _load_base_frames()
    events = v94._build_events()
    events, sequences, sequence_valid = _prepare_event_sequences(events)
    temporal = _rolling_predictions(events, sequences, sequence_valid, base)

    candidate_frames: dict[float, pd.DataFrame] = {}
    rows: list[dict] = []
    validation_first, validation_second = v92._split_validation(validation)
    for weight in BLEND_WEIGHTS:
        candidate = _candidate_frame(base, temporal, weight)
        candidate_frames[float(weight)] = candidate
        val = candidate[candidate["event_time"].isin(validation["event_time"].unique())]
        # The time ranges are disjoint in this experiment; using the exact
        # validation key set prevents a symbol from being mistaken for a row.
        val = candidate.merge(validation[["event_time", "symbol"]], on=["event_time", "symbol"], how="inner", validate="one_to_one")
        old = candidate.merge(old_oos[["event_time", "symbol"]], on=["event_time", "symbol"], how="inner", validate="one_to_one")
        rec = candidate.merge(recent[["event_time", "symbol"]], on=["event_time", "symbol"], how="inner", validate="one_to_one")
        val_first, val_second = v92._split_validation(val)
        first_stats, _ = v92._simulate(val_first, v92.POLICIES[4])
        second_stats, _ = v92._simulate(val_second, v92.POLICIES[4])
        full_stats, _ = v92._simulate(val, v92.POLICIES[4])
        old_stats, _ = v92._simulate(old, v92.POLICIES[4])
        recent_stats, _ = v92._simulate(rec, v92.POLICIES[4])
        rows.append(
            {
                "candidate": "fixed_v93" if weight == 0.0 else f"temporal_w{weight:.2f}",
                "temporal_weight": float(weight),
                **_prefix("validation_first", first_stats),
                **_prefix("validation_second", second_stats),
                **_prefix("validation_full", full_stats),
                **_prefix("old_oos", old_stats),
                **_prefix("recent", recent_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["temporal_weight"].eq(0.0)].iloc[0]
    guard = _guard(chosen, baseline)
    promoted = chosen if guard else baseline
    promoted_weight = float(promoted["temporal_weight"])
    promoted_name = str(promoted["candidate"])

    promoted_candidate = candidate_frames[promoted_weight]
    old_eval = promoted_candidate.merge(
        old_oos[["event_time", "symbol"]],
        on=["event_time", "symbol"],
        how="inner",
        validate="one_to_one",
    )
    recent_eval = promoted_candidate.merge(
        recent[["event_time", "symbol"]],
        on=["event_time", "symbol"],
        how="inner",
        validate="one_to_one",
    )
    _, old_audit = v92._simulate(old_eval, v92.POLICIES[4], with_routes=True)
    _, recent_audit = v92._simulate(recent_eval, v92.POLICIES[4], with_routes=True)
    old_audit.insert(0, "policy", f"v134_{promoted_name}")
    recent_audit.insert(0, "policy", f"v134_{promoted_name}")
    old_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_old_oos_v134.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_recent_v134.csv", index=False, encoding="utf-8-sig")

    predictions = base.merge(temporal, on=["event_time", "symbol"], how="inner", validate="one_to_one")
    predictions.to_csv(RESULTS_DIR / "predictions_temporal_v134.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["candidate"].eq(chosen["candidate"]).astype(int)
    frontier["promoted"] = frontier["candidate"].eq(promoted_name).astype(int)
    frontier.to_csv(RESULTS_DIR / "temporal_cnn_frontier_v134.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m固定小型时序模型探针 V134",
        "",
        "V134只用每个资产当前及过去11根已完成10m柱的固定23个V21技术/成交/跨资产特征，加一个资产标识；14天滚动、因果训练一个固定小型1D CNN。执行仍冻结V93的同向门控、时段门槛、当前方向补仓和最多5笔状态机。",
        "",
        f"validation选择：`{chosen['candidate']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted_name}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`temporal_cnn_frontier_v134.csv`；预测缓存：`predictions_temporal_v134.csv`；逐战役审计：`signal_audit_promoted_old_oos_v134.csv`、`signal_audit_promoted_recent_v134.csv`。",
        "",
        "只有同时保持两段容量、五笔全错不增加并且至少一个独立窗口严格减少失败时才允许替换V93；否则V134只作为负对照。回测不能保证未来五笔内100%准确。",
    ]
    (RESULTS_DIR / "REPORT_V134.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v134.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON_MINUTES,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "sequence_length": SEQUENCE_LENGTH,
                "train_days": TRAIN_DAYS,
                "step_days": STEP_DAYS,
                "epochs": EPOCHS,
                "batch_size": BATCH_SIZE,
                "seed": SEED,
                "feature_columns": list(SEQUENCE_FEATURES),
                "blend_weights": list(BLEND_WEIGHTS),
                "frozen_policy": v92.POLICIES[4],
                "validation_selected": str(chosen["candidate"]),
                "guard_pass": guard,
                "promoted": promoted_name,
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
                "validation_selected": str(chosen["candidate"]),
                "guard_pass": guard,
                "promoted": promoted_name,
                "old_failures": int(promoted["old_oos_failed_campaigns"]),
                "recent_failures": int(promoted["recent_failed_campaigns"]),
                "old_initial_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "recent_initial_per_day": float(promoted["recent_initial_signals_per_day"]),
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
