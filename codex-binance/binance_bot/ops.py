"""Operational heartbeat, alerts and single-instance supervision."""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
import ctypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .storage import JsonlStore, redact


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def pid_is_alive(pid: int) -> bool:
    """Check a process identity without Windows ``os.kill`` false negatives.

    On Windows, ``os.kill(pid, 0)`` is not a reliable existence probe for a
    process in another console/session.  The instance lock is a safety gate,
    so a false "dead" result could allow two live trading loops.  Query the
    process exit code through the native API first and use ``os.kill`` only on
    platforms where that probe is meaningful.
    """

    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
            process_query_limited_information,
            False,
            pid,
        )
        if handle:
            exit_code = ctypes.c_ulong()
            try:
                ok = ctypes.windll.kernel32.GetExitCodeProcess(  # type: ignore[attr-defined]
                    handle,
                    ctypes.byref(exit_code),
                )
                # STILL_ACTIVE is 259; any other code means the process exited.
                return bool(ok) and int(exit_code.value) == 259
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        # Access denial is not proof of death.  Treat it conservatively as live
        # so the lock cannot be stolen by a second trading process.
        error = ctypes.get_last_error()
        if error in {5, 6}:  # ACCESS_DENIED / INVALID_HANDLE
            return True
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, ProcessLookupError):
        return False
    return True


class AlertSink:
    def __init__(self, directory: Path, *, sensitive_values: tuple[str, ...] = ()) -> None:
        self.store = JsonlStore(directory, sensitive_values=sensitive_values)

    def emit(self, level: str, event: str, message: str, **fields: Any) -> None:
        self.store.append(
            {"time": _now(), "level": level, "event": event, "message": message, **fields},
            prefix="alerts",
        )


class HealthFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, payload: dict[str, Any]) -> None:
        safe = redact(payload)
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


class InstanceLock:
    """Portable O_EXCL lock preventing two loops from trading simultaneously."""

    def __init__(self, path: Path, *, stale_after_seconds: int = 7200) -> None:
        self.path = path
        self.stale_after_seconds = stale_after_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.acquired = False

    def acquire(self) -> None:
        payload = {"pid": os.getpid(), "startedAt": _now(), "id": uuid.uuid4().hex}
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            stale = False
            try:
                age = time.time() - self.path.stat().st_mtime
                existing = json.loads(self.path.read_text(encoding="utf-8"))
                pid = int(existing.get("pid", 0)) if isinstance(existing, dict) else 0
                alive = pid_is_alive(pid)
                stale = age > self.stale_after_seconds or not alive
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                stale = True
            if stale:
                try:
                    self.path.unlink(missing_ok=True)
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except (OSError, FileExistsError):
                    raise RuntimeError(f"已有实例锁: {self.path}") from exc
            else:
                raise RuntimeError(f"已有实例锁: {self.path}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            self.acquired = True
        except Exception:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            raise

    def release(self) -> None:
        if self.acquired:
            try:
                self.path.unlink(missing_ok=True)
            finally:
                self.acquired = False

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.release()


def bounded_sleep(seconds: float, *, maximum: float = 60.0) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        duration = min(remaining, maximum)
        time.sleep(duration)
        remaining -= duration
