"""Restartable live-process supervisor.

The supervisor keeps credentials process-scoped: it accepts them from the
environment or prompts once, then passes them only through the child process
environment.  They are never put in command-line arguments or supervisor
logs.  It refuses to start when another runner owns the instance lock.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from binance_bot.ops import InstanceLock, pid_is_alive
from credential_store import CredentialStoreError, load_credentials
from run_live import _credentials


PROJECT_DIR = Path(__file__).resolve().parent


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LimeFinance Binance live supervisor")
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_DIR / "config.live.local.json",
        help="本地实盘配置；相对路径按 codex-binance 目录解析",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="明确确认允许主网变更",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="只使用环境变量凭据，不提示输入；适合任务计划程序",
    )
    parser.add_argument(
        "--credential-file",
        type=Path,
        default=None,
        help="可选 Windows DPAPI 凭据文件；仅当前用户可解密",
    )
    parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="已有实例时等待其退出，再安全接管；不创建并行实例",
    )
    parser.add_argument(
        "--health-file",
        type=Path,
        default=None,
        help="可选心跳文件；默认取配置 stateFile 同目录的 health.json",
    )
    parser.add_argument(
        "--health-stale-seconds",
        type=int,
        default=300,
        help="心跳超过此时长且子进程仍存活时重启（默认 300）",
    )
    parser.add_argument(
        "--max-restarts",
        type=int,
        default=10,
        help="连续异常重启上限；0 表示不限制（默认 10）",
    )
    parser.add_argument(
        "--restart-delay-seconds",
        type=float,
        default=5.0,
        help="首次异常重启等待秒数，随后指数退避到 300 秒",
    )
    parser.add_argument("--symbol", action="append", dest="symbols", help="覆盖交易对，可重复指定")
    return parser


def _resolve(path: Path) -> Path:
    path = path.expanduser()
    return path if path.is_absolute() else (PROJECT_DIR / path)


def _live_pid(lock_path: Path) -> int | None:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = int(payload.get("pid", 0)) if isinstance(payload, dict) else 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    if pid <= 0:
        return None
    return pid if pid_is_alive(pid) else None


def _health_age_seconds(path: Path) -> float | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        stamp = payload.get("lastCycleAt") if isinstance(payload, dict) else None
        if not isinstance(stamp, str):
            return None
        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - observed).total_seconds())
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _stop_child(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is not None:
        return
    try:
        if os.name == "nt":
            child.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            child.terminate()
        child.wait(timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        child.kill()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.confirm_live:
        print("必须显式传入 --confirm-live；监督入口不会默认启动主网", file=sys.stderr)
        return 2
    config_path = _resolve(args.config).resolve()
    if not config_path.is_file():
        print(f"找不到配置文件: {config_path}", file=sys.stderr)
        return 2
    credential_file = _resolve(args.credential_file).resolve() if args.credential_file else None
    try:
        if credential_file is not None and not (
            os.environ.get("BINANCE_API_KEY", "").strip()
            and os.environ.get("BINANCE_API_SECRET", "").strip()
        ):
            api_key, api_secret = load_credentials(credential_file)
        else:
            api_key, api_secret = _credentials(non_interactive=args.non_interactive)
    except (RuntimeError, CredentialStoreError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        config_payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"配置无法读取：{exc.__class__.__name__}", file=sys.stderr)
        return 2
    state_file = config_payload.get("stateFile", "state/positions.json") if isinstance(config_payload, dict) else "state/positions.json"
    state_path = _resolve(Path(str(state_file))).resolve()
    supervisor_lock = InstanceLock(state_path.parent / "supervisor.lock")
    try:
        supervisor_lock.acquire()
    except RuntimeError as exc:
        print(f"已有监督实例运行：{exc}", file=sys.stderr)
        return 2
    atexit.register(supervisor_lock.release)
    lock_path = state_path.parent / "runner.lock"
    existing_pid = _live_pid(lock_path)
    if existing_pid is not None:
        if not args.adopt_existing:
            print(f"已有运行实例占用锁（PID {existing_pid}），监督进程拒绝重复启动", file=sys.stderr)
            return 2
        print(f"已有运行实例占用锁（PID {existing_pid}），监督进程等待其退出后接管", file=sys.stderr)
        while pid_is_alive(existing_pid):
            time.sleep(5.0)
        # Re-check after the handoff wait.  A different instance may have
        # acquired the lock in the meantime; never steal it blindly.
        replacement_pid = _live_pid(lock_path)
        if replacement_pid is not None:
            print(f"接管等待结束后发现新实例 PID {replacement_pid}，监督进程退出", file=sys.stderr)
            return 2

    health_path = _resolve(args.health_file) if args.health_file else state_path.parent / "health.json"
    env = os.environ.copy()
    env["BINANCE_API_KEY"] = api_key
    env["BINANCE_API_SECRET"] = api_secret
    env["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
    command = [
        sys.executable,
        str(PROJECT_DIR / "run_live.py"),
        "--config",
        str(config_path),
        "--confirm-live",
        "--non-interactive",
    ]
    for symbol in args.symbols or []:
        if symbol and symbol.strip():
            command.extend(("--symbol", symbol.strip().upper()))

    restart_count = 0
    delay = max(0.0, float(args.restart_delay_seconds))
    stale_limit = max(60, int(args.health_stale_seconds))
    max_restarts = max(0, int(args.max_restarts))
    child: subprocess.Popen[bytes] | None = None
    try:
        while True:
            child = subprocess.Popen(
                command,
                cwd=str(PROJECT_DIR),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=None,
                stderr=None,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            child_started = time.monotonic()
            stale_reported = False
            while child.poll() is None:
                time.sleep(5.0)
                age = _health_age_seconds(health_path)
                # A health file from the previous child may already be older
                # than the stale threshold when a supervisor is recovering.
                # Give the fresh child a full grace window to publish its first
                # cycle; otherwise a slow but healthy initial scan is killed
                # immediately and the supervisor enters an endless restart
                # loop.
                child_runtime = time.monotonic() - child_started
                stale = (
                    child_runtime > stale_limit
                    and (
                        (age is not None and age > stale_limit)
                        or (age is None)
                    )
                )
                if stale and not stale_reported:
                    age_text = f"{age:.0f}s" if age is not None else "无有效心跳"
                    print(
                        f"心跳已陈旧（{age_text}），停止并重启子进程；不会创建并行实例",
                        file=sys.stderr,
                    )
                    stale_reported = True
                    _stop_child(child)
                    break
            code = child.poll()
            if code is None:
                code = child.wait()
            if code == 0:
                return 0
            # Exit code 2 is a configuration/confirmation error and retrying
            # it would only create a restart storm without changing anything.
            if code == 2:
                return code
            restart_count += 1
            if max_restarts and restart_count > max_restarts:
                print("连续异常重启次数达到上限，监督进程停止", file=sys.stderr)
                return 1
            wait_seconds = min(300.0, delay * (2 ** max(0, restart_count - 1)))
            print(
                f"子进程异常退出(code={code})，{wait_seconds:.1f}s 后第 {restart_count} 次重启",
                file=sys.stderr,
            )
            time.sleep(wait_seconds)
    except KeyboardInterrupt:
        if child is not None:
            _stop_child(child)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
