"""Small bounded performance/health review derived from JSONL cycle logs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _tail_records(path: Path, max_records: int) -> list[dict[str, Any]]:
    """Read at most ``max_records`` JSONL records from the end of ``path``.

    Cycle logs are append-only and can grow to hundreds of megabytes during a
    live run.  ``Path.read_text().splitlines()`` made every 60-second cycle
    rescan the entire history, eventually competing with market-data and
    private-account requests.  Read backwards in bounded chunks instead; the
    returned order is newest first, matching the old implementation.
    """

    if max_records <= 0:
        return []
    records: list[dict[str, Any]] = []
    chunk_size = 64 * 1024
    pending = b""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            remaining = handle.tell()
            while remaining > 0 and len(records) < max_records:
                size = min(chunk_size, remaining)
                remaining -= size
                handle.seek(remaining)
                pending = handle.read(size) + pending
                parts = pending.split(b"\n")
                pending = parts[0]
                for raw in reversed(parts[1:]):
                    if len(records) >= max_records:
                        break
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        value = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(value, dict):
                        records.append(value)
            if pending.strip() and len(records) < max_records:
                try:
                    value = json.loads(pending.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    value = None
                if isinstance(value, dict):
                    records.append(value)
    except OSError:
        return []
    return records


def summarize_cycles(log_dir: Path, *, max_records: int = 200) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    paths = sorted(log_dir.glob("cycles-*.jsonl"), key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    for path in paths:
        records.extend(_tail_records(path, max_records - len(records)))
        if len(records) >= max_records:
            break
    errors = sum(1 for item in records if item.get("errors"))
    safe = sum(1 for item in records if item.get("safeMode"))
    submitted = sum(
        1
        for item in records
        for action in item.get("actions", [])
        if isinstance(action, dict) and action.get("submitted")
    )
    signal_count = sum(len(item.get("signals", [])) for item in records if isinstance(item.get("signals"), list))
    equity_series: list[float] = []
    for item in reversed(records):
        account = item.get("account")
        if not isinstance(account, dict):
            continue
        try:
            equity = float(account.get("equity"))
        except (TypeError, ValueError):
            continue
        if equity > 0:
            equity_series.append(equity)
    starting_equity = equity_series[0] if equity_series else None
    latest_equity = equity_series[-1] if equity_series else None
    peak_equity = 0.0
    max_drawdown = 0.0
    for equity in equity_series:
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity)
    return {
        "records": len(records),
        "errorCycles": errors,
        "safeModeCycles": safe,
        "submittedActions": submitted,
        "signals": signal_count,
        "latestCycleAt": records[0].get("finishedAt") if records else None,
        "startingEquity": starting_equity,
        "latestEquity": latest_equity,
        "equityReturnPct": ((latest_equity / starting_equity - 1.0) * 100.0) if starting_equity and latest_equity else None,
        "maxDrawdownPct": max_drawdown * 100.0 if equity_series else None,
    }
