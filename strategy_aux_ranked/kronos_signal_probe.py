#!/usr/bin/env python3
"""Extract causal Kronos representations for a trading-signal probe.

This is deliberately a representation experiment, not a live strategy.  The
context ends at the completed signal bar; the next bar and all labels are used
only after the representation has been produced.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import torch

ROOT = Path(__file__).resolve().parent.parent
KRONOS = ROOT / "Kronos"
sys.path.insert(0, str(KRONOS))
from model import Kronos, KronosTokenizer  # noqa: E402


DATA = ROOT / "kline_rolling_round5_day1" / "3m"
EVENTS = ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
OUT = ROOT / "strategy_aux_ranked" / "results_kronos_probe"


def load_series(symbols: list[str]) -> dict[str, dict[str, np.ndarray]]:
    result: dict[str, dict[str, np.ndarray]] = {}
    for symbol in symbols:
        frame = pd.read_csv(DATA / f"{symbol}_3m.csv", usecols=["open_time", "open", "high", "low", "close", "volume", "quote_vol"])
        result[symbol] = {name: frame[name].to_numpy(float) for name in ["open_time", "open", "high", "low", "close", "volume", "quote_vol"]}
    return result


def make_batch(rows: pd.DataFrame, series: dict[str, dict[str, np.ndarray]], lookback: int) -> tuple[np.ndarray, np.ndarray]:
    values: list[np.ndarray] = []
    stamps: list[np.ndarray] = []
    for row in rows.itertuples(index=False):
        s = series[str(row.symbol)]
        end = int(row.idx) + 1
        begin = end - lookback
        if begin < 0 or end > len(s["open_time"]):
            raise ValueError(f"insufficient context for {row.symbol} idx={row.idx}")
        x = np.column_stack([s["open"][begin:end], s["high"][begin:end], s["low"][begin:end], s["close"][begin:end], s["volume"][begin:end], s["quote_vol"][begin:end]])
        mean = x.mean(axis=0)
        std = x.std(axis=0)
        x = np.clip((x - mean) / (std + 1e-5), -5.0, 5.0).astype(np.float32)
        ts = pd.to_datetime(s["open_time"][begin:end], unit="ms", utc=True)
        stamp = np.column_stack([ts.minute, ts.hour, ts.dayofweek, ts.day, ts.month]).astype(np.float32)
        values.append(x)
        stamps.append(stamp)
    return np.stack(values), np.stack(stamps)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=4096)
    parser.add_argument("--stride", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--lookback", type=int, default=128)
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()
    torch.set_grad_enabled(False)
    torch.set_num_threads(max(1, min(8, (torch.get_num_threads() or 1))))
    OUT.mkdir(parents=True, exist_ok=True)

    events = pd.read_csv(EVENTS)
    events["_source_row"] = np.arange(len(events), dtype=np.int64)
    events = events.sort_values(["signal_time", "symbol", "side"], kind="stable").reset_index(drop=True)
    if args.stride > 1:
        events = events.iloc[::args.stride].reset_index(drop=True)
    if args.limit > 0:
        events = events.iloc[:args.limit].copy()
    series = load_series(events.symbol.astype(str).unique().tolist())
    tokenizer = KronosTokenizer.from_pretrained(str(KRONOS / "models" / "Kronos-Tokenizer-2k")).to(args.device).eval()
    model = Kronos.from_pretrained(str(KRONOS / "models" / "Kronos-mini")).to(args.device).eval()

    hidden_parts: list[np.ndarray] = []
    for start in range(0, len(events), args.batch_size):
        part = events.iloc[start:start + args.batch_size]
        x, stamp = make_batch(part, series, args.lookback)
        x_tensor = torch.from_numpy(x).to(args.device)
        stamp_tensor = torch.from_numpy(stamp).to(args.device)
        token_0, token_1 = tokenizer.encode(x_tensor, half=True)
        _, context = model.decode_s1(token_0, token_1, stamp_tensor)
        hidden_parts.append(context[:, -1, :].cpu().numpy().astype(np.float32))
        if (start // args.batch_size + 1) % 10 == 0 or start + args.batch_size >= len(events):
            print(f"embedded {min(start + args.batch_size, len(events))}/{len(events)}", flush=True)
    hidden = np.concatenate(hidden_parts, axis=0)
    labels = np.load(LABELS)["labels"]
    # Keep the original event row id so the cached label matrix remains aligned.
    events["original_event_row"] = events["_source_row"].to_numpy(dtype=np.int64)
    events.drop(columns=["_source_row"], inplace=True)
    events.to_csv(OUT / f"events_{len(events)}.csv", index=False)
    np.savez_compressed(OUT / f"hidden_{len(events)}.npz", hidden=hidden, original_event_row=events.original_event_row.to_numpy(dtype=np.int64), label_config0=labels[events.original_event_row.to_numpy(dtype=np.int64), 0], label_config1=labels[events.original_event_row.to_numpy(dtype=np.int64), 1])
    print({"rows": len(events), "hidden_shape": list(hidden.shape), "output": str(OUT)})


if __name__ == "__main__":
    main()
