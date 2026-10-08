"""Local JSONL audit and market-data persistence with secret redaction."""

from __future__ import annotations

import json
import gzip
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


SENSITIVE_KEY_PARTS = ("api_key", "apikey", "secret", "signature", "authorization", "token")


def redact(value: Any, *, sensitive_values: Iterable[str] = ()) -> Any:
    known = tuple(item for item in sensitive_values if item)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).replace("-", "_").lower()
            if any(part in normalized for part in SENSITIVE_KEY_PARTS):
                result[str(key)] = "[REDACTED]"
            else:
                result[str(key)] = redact(item, sensitive_values=known)
        return result
    if isinstance(value, list):
        return [redact(item, sensitive_values=known) for item in value]
    if isinstance(value, tuple):
        return [redact(item, sensitive_values=known) for item in value]
    if isinstance(value, str) and known and any(secret in value for secret in known):
        return "[REDACTED]"
    return value


def _utc_date() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class JsonlStore:
    def __init__(self, directory: Path, *, sensitive_values: Iterable[str] = ()) -> None:
        self.directory = directory
        self.sensitive_values = tuple(item for item in sensitive_values if item)
        self.directory.mkdir(parents=True, exist_ok=True)

    def append(self, record: dict[str, Any], *, prefix: str) -> Path:
        target = self.directory / f"{prefix}-{_utc_date()}.jsonl"
        safe = redact(record, sensitive_values=self.sensitive_values)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n")
        return target


class _CompressingJsonlStore(JsonlStore):
    """JSONL store that compacts completed UTC-day files asynchronously.

    The gzip stream contains the exact original JSONL bytes, so no audit data
    is discarded.  The current day's file remains ordinary JSONL and is never
    touched while it is being written.
    """

    def __init__(
        self,
        directory: Path,
        *,
        compression_prefix: str,
        sensitive_values: Iterable[str] = (),
    ) -> None:
        super().__init__(directory, sensitive_values=sensitive_values)
        self._compression_prefix = compression_prefix
        self._maintenance_date: str | None = None
        self._compression_lock = threading.Lock()
        self._compression_in_progress: set[str] = set()

    def append(self, record: dict[str, Any], *, prefix: str) -> Path:
        target = super().append(record, prefix=prefix)
        if prefix == self._compression_prefix:
            self._schedule_closed_day_compression()
        return target

    def _schedule_closed_day_compression(self) -> None:
        today = _utc_date()
        if self._maintenance_date == today:
            return
        self._maintenance_date = today
        try:
            candidates = sorted(self.directory.glob(f"{self._compression_prefix}-*.jsonl"))
        except OSError:
            return
        for path in candidates:
            name = path.name
            prefix = f"{self._compression_prefix}-"
            if not name.startswith(prefix) or not name.endswith(".jsonl"):
                continue
            date_part = name[len(prefix) : -len(".jsonl")]
            if len(date_part) != 10 or date_part >= today:
                continue
            key = str(path)
            with self._compression_lock:
                if key in self._compression_in_progress:
                    continue
                self._compression_in_progress.add(key)
            thread = threading.Thread(
                target=self._compress_closed_file,
                args=(path,),
                name=f"{self._compression_prefix}-compress-{date_part}",
                daemon=True,
            )
            thread.start()

    def _compress_closed_file(self, path: Path) -> None:
        key = str(path)
        temporary = path.with_name(path.name + ".gz.tmp")
        target = path.with_name(path.name + ".gz")
        try:
            if not path.exists() or target.exists():
                return
            with path.open("rb") as source, gzip.open(temporary, "wb", compresslevel=6) as compressed:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    compressed.write(block)
            os.replace(temporary, target)
            # Remove only after the compressed file has been atomically
            # installed.  The complete JSONL content is preserved in gzip.
            path.unlink()
        except (OSError, EOFError):
            try:
                temporary.unlink()
            except OSError:
                pass
        finally:
            with self._compression_lock:
                self._compression_in_progress.discard(key)


class AuditLogger(_CompressingJsonlStore):
    def __init__(self, directory: Path, *, sensitive_values: Iterable[str] = ()) -> None:
        super().__init__(directory, compression_prefix="cycles", sensitive_values=sensitive_values)

    def log_cycle(self, record: dict[str, Any]) -> Path:
        return self.append(record, prefix="cycles")


class MarketDataStore(_CompressingJsonlStore):
    """Persist market snapshots at a bounded cadence and compact old days.

    The live scanner polls every minute, while each snapshot contains 100
    candles for four intervals. Appending the same candle window on every
    poll made the current day's JSONL grow by several megabytes per minute
    without adding information useful to the 15m ATR strategy. Keep the
    latest snapshot in memory for execution, but persist one record per
    symbol and 5m candle boundary.
    """

    def __init__(self, directory: Path, *, sensitive_values: Iterable[str] = ()) -> None:
        super().__init__(directory, compression_prefix="market", sensitive_values=sensitive_values)
        self._last_persisted_candle: dict[str, int] = {}

    def save_snapshot(self, snapshot: dict[str, Any]) -> Path:
        symbol = str(snapshot.get("symbol") or "").strip().upper()
        candles = snapshot.get("candles")
        interval_rows = candles.get("5m") if isinstance(candles, dict) else None
        anchor = interval_rows[-1] if isinstance(interval_rows, list) and interval_rows else None
        try:
            candle_open = int(anchor.get("openTimeMs")) if isinstance(anchor, dict) else None
        except (TypeError, ValueError):
            candle_open = None
        if symbol and candle_open is not None:
            if self._last_persisted_candle.get(symbol) == candle_open:
                return self.directory / f"market-{_utc_date()}.jsonl"
            self._last_persisted_candle[symbol] = candle_open
        return self.append(snapshot, prefix="market")


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"positions": {}, "signals": {}}
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            if not isinstance(value, dict):
                return {"positions": {}, "signals": {}, "stateReadError": True}
            if "positions" in value and not isinstance(value.get("positions"), dict):
                return {"positions": {}, "signals": {}, "stateReadError": True}
            result = dict(value)
            result.setdefault("positions", {})
            result.setdefault("signals", {})
            return result
        except (OSError, json.JSONDecodeError):
            return {"positions": {}, "signals": {}, "stateReadError": True}

    def write(self, state: dict[str, Any]) -> None:
        safe = redact(state)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = handle.name
                json.dump(safe, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
