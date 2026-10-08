#!/usr/bin/env python3
"""Build and cache the 5m-entry candidate events and causal labels."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(rr.UNIVERSE_PATH)["symbol"].astype(str).tolist()
    events, data = rr.build_dataset(symbols, start, end)
    print(f"candidate events={len(events)}", flush=True)
    events, labels, exits = rr.label_all(events, data)
    events.reset_index(drop=True, inplace=True)
    events.to_csv(rr.RESULTS / "candidate_events.csv", index=False)
    np.savez_compressed(rr.RESULTS / "labels_and_exits.npz", labels=labels, exits=exits)
    print(json.dumps({"status": "PASS", "entry_tf": "5m", "events": len(events), "configs": len(rr.RISKS) * len(rr.HOLDS)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
