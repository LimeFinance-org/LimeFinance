"""Embedded WebView desktop UI for LimeFinance Signal Monitor.

The existing Binance/Telegram/following implementation lives in :mod:`app`.
This module supplies a small headless adapter around that implementation and
keeps all credentials and signed requests on the Python side.  The browser
surface is local HTML/CSS/JS rendered by WebView2; it is not a network server
and does not open an external browser.
"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import replace
import ctypes
import inspect
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# V21 ships the last WebView2 SDK line that is compatible with Windows
# Server 2012/2012 R2.  Put it ahead of site-packages for source runs too, so
# the tested renderer and the packaged renderer use the same API surface.
_VENDORED_WEBVIEW_DIR = Path(__file__).resolve().parent / "vendor_pywebview"
if _VENDORED_WEBVIEW_DIR.is_dir():
    sys.path.insert(0, str(_VENDORED_WEBVIEW_DIR))

try:  # source execution and the PyInstaller script alias both use ``app``
    import app as core
except ImportError:  # pragma: no cover - defensive fallback for unusual hosts
    import __main__ as core  # type: ignore[no-redef]


try:
    import webview
except ImportError:  # pragma: no cover - exercised only when dependency absent
    webview = None  # type: ignore[assignment]


class _Box:
    """A tiny Tk-Variable compatible value holder for the headless backend."""

    def __init__(self, value: Any = "") -> None:
        self.value = value

    def get(self) -> Any:
        return self.value

    def set(self, value: Any) -> None:
        self.value = value


class WebRuntimeUnavailable(RuntimeError):
    """The embedded WebView cannot be started on this machine."""


_WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
_WEBVIEW2_BOOTSTRAPPER_NAME = "MicrosoftEdgeWebView2Setup.exe"
_WEBVIEW2_BOOTSTRAPPER_MIN_BYTES = 500_000
_WEBVIEW2_DOWNLOAD_TIMEOUT_SECONDS = 45
_WEBVIEW2_INSTALL_TIMEOUT_SECONDS = 900
_WEBVIEW2_RUNTIME_WAIT_SECONDS = 90


def _windows_build() -> int:
    """Return the Windows build number without raising on non-Windows hosts."""
    if sys.platform != "win32":
        return 0
    try:
        return int(sys.getwindowsversion().build)
    except (AttributeError, OSError, ValueError):
        return 0


def _runtime_major(version: str | None) -> int:
    try:
        return int(str(version or "").split(".", 1)[0])
    except (TypeError, ValueError):
        return 0


def _show_runtime_message(message: str, *, error: bool = False) -> None:
    """Show a native prerequisite message before the WebView exists.

    This is deliberately a Windows message box rather than a Tk window.  The
    application remains Web-only; this message is used only while the embedded
    renderer is being installed or when installation cannot complete.
    """
    if sys.platform != "win32":
        return
    try:
        flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, message, "LimeFinance", flags)
    except (AttributeError, OSError):  # pragma: no cover - native host only
        return


def _bundled_webview2_bootstrapper() -> Path | None:
    try:
        path = core.RESOURCE_DIR / "assets" / _WEBVIEW2_BOOTSTRAPPER_NAME
    except (AttributeError, TypeError):
        return None
    return path if path.is_file() else None


def _download_webview2_bootstrapper() -> Path:
    """Return a verified-looking Microsoft bootstrapper cached in temp.

    The bootstrapper is Authenticode-signed by Microsoft and is intentionally
    kept small.  It downloads the architecture/OS-appropriate Evergreen
    Runtime itself; on Server 2012 Microsoft serves the last compatible 109
    line.  The bundled copy avoids a second download for packaged releases,
    while the source run still works when the asset is absent.
    """
    bundled = _bundled_webview2_bootstrapper()
    if bundled is not None:
        return bundled

    cache_dir = Path(tempfile.gettempdir()) / "LimeFinance"
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / _WEBVIEW2_BOOTSTRAPPER_NAME
    try:
        if target.is_file() and target.stat().st_size >= _WEBVIEW2_BOOTSTRAPPER_MIN_BYTES:
            return target
    except OSError:
        pass

    partial = target.with_suffix(".download")
    try:
        request = Request(
            _WEBVIEW2_BOOTSTRAPPER_URL,
            headers={"User-Agent": "LimeFinance SignalMonitor"},
        )
        with urlopen(request, timeout=_WEBVIEW2_DOWNLOAD_TIMEOUT_SECONDS) as response:
            with partial.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
        if partial.stat().st_size < _WEBVIEW2_BOOTSTRAPPER_MIN_BYTES:
            raise RuntimeError("下载文件大小异常")
        os.replace(partial, target)
        return target
    except (HTTPError, URLError, OSError, RuntimeError) as exc:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"下载 WebView2 安装引导程序失败：{exc}") from exc


def _install_webview2_runtime() -> str | None:
    """Automatically install the WebView2 Runtime when the registry is empty."""
    if sys.platform != "win32":
        return None

    _show_runtime_message(
        "首次启动需要安装 Microsoft WebView2 Runtime。\n\n"
        "程序将自动下载并安装，Server 2012 会使用兼容的 Runtime 109；"
        "安装过程可能需要网络和管理员权限。点击“确定”后会显示安装进度，"
        "请勿关闭安装窗口。"
    )
    try:
        installer = _download_webview2_bootstrapper()
        creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        completed = subprocess.run(
            # Keep the Microsoft installer UI visible.  The WebView page does
            # not exist yet, so a visible installer progress window is the
            # only reliable way to show download/install progress instead of
            # making the user think the EXE has exited.
            [str(installer), "/install"],
            check=False,
            timeout=_WEBVIEW2_INSTALL_TIMEOUT_SECONDS,
            creationflags=creationflags,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"自动安装 WebView2 Runtime 失败：{exc}") from exc

    # The bootstrapper may return before EdgeUpdate has published its registry
    # value.  Give it a short settling window before declaring failure.
    deadline = time.monotonic() + _WEBVIEW2_RUNTIME_WAIT_SECONDS
    version = _webview2_version()
    while not version and time.monotonic() < deadline:
        time.sleep(1)
        version = _webview2_version()
    if version:
        logging.info("已自动安装 WebView2 Runtime：%s（安装程序返回码 %s）", version, completed.returncode)
        return version
    raise RuntimeError(
        f"WebView2 安装程序未检测到 Runtime（返回码 {completed.returncode}）"
    )


def _webview2_version() -> str | None:
    """Return the installed Evergreen WebView2 version, if discoverable."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        client_id = r"{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        locations = (
            "SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\" + client_id,
            "SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\" + client_id,
        )
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for location in locations:
                try:
                    with winreg.OpenKey(hive, location) as key:
                        value = str(winreg.QueryValueEx(key, "pv")[0] or "").strip()
                        if value and value != "0.0.0.0":
                            return value
                except OSError:
                    continue
    except (ImportError, OSError):
        return None
    return None


def check_web_runtime() -> str:
    """Validate the modern renderer before constructing any window."""
    if webview is None:
        raise WebRuntimeUnavailable("未安装 pywebview，无法启动嵌入式 Web 界面")
    if sys.platform != "win32":
        raise WebRuntimeUnavailable("当前版本只提供 Windows WebView2 界面")
    build = _windows_build()
    version = _webview2_version()
    if not version:
        try:
            version = _install_webview2_runtime()
        except RuntimeError as exc:
            if build and build < 10240:
                message = (
                    "Windows Server 2012 未检测到 WebView2 Runtime 109，"
                    f"自动安装失败：{exc}"
                )
            else:
                message = f"未检测到 WebView2 Runtime，自动安装失败：{exc}"
            _show_runtime_message(message, error=True)
            raise WebRuntimeUnavailable(message) from exc
        if not version:
            raise WebRuntimeUnavailable("自动安装 WebView2 Runtime 后仍未检测到运行时")
    if build and build < 10240:
        runtime_major = _runtime_major(version)
        if runtime_major != 109:
            raise WebRuntimeUnavailable(
                f"Windows Server 2012 仅支持 WebView2 Runtime 109，当前检测到 {version}"
            )
    return version


class WebMonitorBackend(core.LatestOperationsApp):
    """Reuse the tested follow engine without constructing a Tk widget tree.

    ``LatestOperationsApp`` contains the mature monitor/follow methods.  Its
    business methods only require a handful of Tk variables and event sinks,
    so this adapter supplies compatible value boxes and serializes events for
    the WebView.  No Tk mainloop is started in the Web version.
    """

    def __init__(self) -> None:
        # Deliberately skip tk.Tk.__init__ and all widget construction.
        # The inherited monitor methods are pure Python apart from their
        # variable/event sinks, which are initialized below.
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._gui_log_handler: logging.Handler | None = None
        self._file_log_handler: logging.Handler | None = None
        self._web_log_lines: deque[str] = deque(maxlen=core.LOG_VIEW_MAX_LINES)
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._web_status = "就绪：点击“开始监控”后读取最新操作记录。"
        self._web_status_error = False
        self._web_last_error = ""
        self._web_runtime_version = _webview2_version() or ""
        self._web_last_margin_event: dict[str, Any] = {}
        self._web_missing_credentials: list[str] = []
        self._web_new_ids: set[str] = set()

        self._setup_logging()
        self._load_existing_logs()
        self.config = self._load_config()
        # 杠杆按钮是一次性账户操作：BTC/ETH 固定 100×，其余 USDT
        # 永续合约固定 20×。它不与带单来源绑定，也不写入 config.json。
        self._last_leverage_results: list[dict[str, Any]] = []

        self.ui_theme_var = _Box(
            str(self.config.get("ui_theme") or core.DEFAULT_UI_THEME).lower()
        )
        if self.ui_theme_var.get() not in {"light", "dark"}:
            self.ui_theme_var.set(core.DEFAULT_UI_THEME)
        self.ui_language_var = _Box(
            str(self.config.get("ui_language") or core.DEFAULT_UI_LANGUAGE)
        )
        if self.ui_language_var.get() not in dict(core.UI_LANGUAGE_OPTIONS):
            self.ui_language_var.set(core.DEFAULT_UI_LANGUAGE)

        self._runtime_settings_lock = threading.RLock()
        self._runtime_settings_after_id = None
        self._follow_state_lock = threading.Lock()
        self._signal_history_lock = threading.RLock()
        self._signal_history: dict[str, core.Operation] = {}
        self._signal_history_labels: dict[str, str] = {}
        self._follow_results: dict[str, str] = {}
        self._persisted_follow_state: dict[str, Any] = self._load_follow_state()
        self._load_signal_history()

        self._client = core.BinancePublicClient()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._active_follow_ctx: dict[str, Any] | None = None
        self._leader_margin_cache: dict[str, core.Decimal] = {}
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque(maxlen=3000)
        self._seen_operation_keys: set[tuple[str, ...]] = set()
        self._seen_operation_key_order: deque[tuple[str, ...]] = deque(maxlen=3000)
        self._new_ids: set[str] = set()
        self._source_widgets: list[Any] = []
        self._follow_widgets: list[Any] = []

        configured_urls = self.config.get("lead_urls")
        self.lead_entries: list[core.LeadLink] = (
            self._config_lead_entries(configured_urls)
            if configured_urls is not None
            else [core.LeadLink(core.DEFAULT_LEAD_URL, core.DEFAULT_LEAD_NOTE)]
        )

        # Tk-Variable compatible settings consumed by the inherited follow
        # planner/context code.
        self.url_var = _Box("")
        self.note_var = _Box("")
        self.poll_interval_var = _Box("")
        self.status_var = _Box(self._web_status)
        self.api_key_var = _Box(self.config.get("api_key", ""))
        self.secret_var = _Box(self.config.get("secret_key", ""))
        self.telegram_bot_token_var = _Box(self.config.get("telegram_bot_token", ""))
        self.follow_mode_var = _Box(self.config.get("follow_mode") or core.DEFAULT_FOLLOW_MODE)
        if self.follow_mode_var.get() not in {"immediate", "callback", "auto"}:
            self.follow_mode_var.set(core.DEFAULT_FOLLOW_MODE)
        self.auto_callback_threshold_var = _Box(
            self.config.get("auto_callback_threshold_pct")
            or core.DEFAULT_AUTO_CALLBACK_THRESHOLD
        )
        self.open_amount_mode_var = _Box(
            self.config.get("open_amount_mode") or core.DEFAULT_OPEN_AMOUNT_MODE
        )
        if self.open_amount_mode_var.get() not in {"ratio", "fixed"}:
            self.open_amount_mode_var.set(core.DEFAULT_OPEN_AMOUNT_MODE)
        self.fixed_open_notional_var = _Box(
            self.config.get("fixed_open_notional") or core.DEFAULT_FIXED_OPEN_NOTIONAL
        )
        self.ratio_multiplier_var = _Box(
            self.config.get("ratio_multiplier") or core.DEFAULT_RATIO_MULTIPLIER
        )
        self.trailing_tp_enabled_var = _Box(
            core._config_bool(
                self.config.get("trailing_tp_enabled"),
                core.DEFAULT_TRAILING_TP_ENABLED,
            )
        )
        self.trailing_activation_pct_var = _Box(
            self.config.get("trailing_activation_pct")
            or core.DEFAULT_TRAILING_ACTIVATION_PERCENT
        )
        self.trailing_callback_rate_var = _Box(
            self.config.get("trailing_callback_rate")
            or core.DEFAULT_TRAILING_CALLBACK_RATE
        )
        self.btc_eth_trailing_activation_pct_var = _Box(
            self.config.get("btc_eth_trailing_activation_pct")
            or core.DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
        )
        self.btc_eth_trailing_callback_rate_var = _Box(
            self.config.get("btc_eth_trailing_callback_rate")
            or core.DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
        )
        self.margin_threshold_var = _Box(
            self.config.get("margin_threshold_pct") or "18"
        )
        self.margin_balance_card_var = _Box("—")
        self.margin_ratio_card_var = _Box("—")
        self.margin_threshold_card_var = _Box(
            f"{self.margin_threshold_var.get()}%"
        )
        self.margin_state_card_var = _Box("检测中")
        self.margin_var = _Box("")

    # ------------------------------------------------------------------
    # Tk/UI compatibility sinks
    # ------------------------------------------------------------------

    def _set_status(self, text: str, error: bool = False) -> None:
        self._web_status = str(text)
        self._web_status_error = bool(error)
        self.status_var.set(self._web_status)
        if error:
            self._web_last_error = self._web_status

    def _append_log_line(self, line: str) -> None:
        self._web_log_lines.append(str(line).rstrip("\n"))

    def _load_existing_logs(self) -> None:
        """Preload rotated and current app.log for the Web log tab."""
        # _setup_logging emits the current startup line into the queue.  The
        # file is the source of truth; clear that queue before reading it so
        # the same line is not shown twice on the first bridge call.
        while True:
            try:
                self._log_queue.get_nowait()
            except queue.Empty:
                break
        chunks: list[str] = []
        for path in (
            core.APP_DIR / "app.log.3",
            core.APP_DIR / "app.log.2",
            core.APP_DIR / "app.log.1",
            core.APP_DIR / "app.log",
        ):
            try:
                chunk = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if chunk:
                chunks.append(chunk.rstrip("\n"))
        if chunks:
            self._web_log_lines.extend("\n".join(chunks).splitlines()[-core.LOG_VIEW_MAX_LINES:])

    def _prompt_missing_credentials(self) -> bool:
        missing: list[str] = []
        if not str(self.api_key_var.get() or "").strip():
            missing.append("api_key")
        if not str(self.secret_var.get() or "").strip():
            missing.append("secret_key")
        if not str(self.telegram_bot_token_var.get() or "").strip():
            missing.append("telegram_bot_token")
        if missing:
            self._web_missing_credentials = missing
            self._events.put({"type": "credentials_required", "fields": missing})
            self._set_status("请填写缺少的 API/Telegram 凭证后再开始监控。", error=True)
            return False
        self._web_missing_credentials = []
        return True

    def _validation_error(self, text: str) -> None:
        self._set_status(text, error=True)
        self._events.put({"type": "warning", "text": text})

    @staticmethod
    def _parse_positive(
        raw: Any,
        label: str,
        minimum: core.Decimal,
        maximum: core.Decimal | None = None,
        *,
        minimum_inclusive: bool = False,
        maximum_inclusive: bool = True,
    ) -> core.Decimal | None:
        value = core._decimal(str(raw or "").strip().replace("%", "").replace("USDT", ""))
        if not value.is_finite():
            return None
        if (value < minimum if minimum_inclusive else value <= minimum):
            return None
        if maximum is not None and (
            value > maximum if maximum_inclusive else value >= maximum
        ):
            return None
        return value

    def _read_auto_callback_threshold(self) -> core.Decimal | None:
        value = self._parse_positive(
            self.auto_callback_threshold_var.get(),
            "自动回调阈值",
            core.Decimal("0"),
            core.Decimal("100"),
        )
        if value is None:
            self._validation_error("自动回调阈值必须大于 0 且不超过 100%。")
            return None
        self.auto_callback_threshold_var.set(core.format_number(value, 8))
        return value

    def _read_ratio_multiplier(self) -> core.Decimal | None:
        value = self._parse_positive(
            str(self.ratio_multiplier_var.get()).replace("×", "").replace("x", ""),
            "比例倍数",
            core.Decimal("0.1"),
            core.Decimal("100"),
            minimum_inclusive=True,
        )
        if value is None:
            self._validation_error("跟单比例倍数必须在 0.1× 到 100× 之间。")
            return None
        self.ratio_multiplier_var.set(core.format_number(value, 8))
        return value

    def _read_trailing_settings(self) -> tuple[core.Decimal, core.Decimal] | None:
        activation = self._parse_positive(
            self.trailing_activation_pct_var.get(),
            "其他币种移动止盈激活幅度",
            core.Decimal("0"),
            core.Decimal("100"),
        )
        callback = self._parse_positive(
            self.trailing_callback_rate_var.get(),
            "其他币种移动止盈回调比例",
            core.Decimal("0.1"),
            core.Decimal("10"),
            minimum_inclusive=True,
        )
        if activation is None or callback is None:
            self._validation_error("移动止盈参数无效：激活幅度需大于 0%，回调需为 0.1%–10%。")
            return None
        self.trailing_activation_pct_var.set(core.format_number(activation, 8))
        self.trailing_callback_rate_var.set(core.format_number(callback, 8))
        return activation, callback

    def _read_btc_eth_trailing_settings(self) -> tuple[core.Decimal, core.Decimal] | None:
        activation = self._parse_positive(
            self.btc_eth_trailing_activation_pct_var.get(),
            "BTC/ETH 移动止盈激活幅度",
            core.Decimal("0"),
            core.Decimal("100"),
        )
        callback = self._parse_positive(
            self.btc_eth_trailing_callback_rate_var.get(),
            "BTC/ETH 移动止盈回调比例",
            core.Decimal("0.1"),
            core.Decimal("10"),
            minimum_inclusive=True,
        )
        if activation is None or callback is None:
            self._validation_error("BTC/ETH 移动止盈参数无效：激活需大于 0%，回调需为 0.1%–10%。")
            return None
        self.btc_eth_trailing_activation_pct_var.set(core.format_number(activation, 8))
        self.btc_eth_trailing_callback_rate_var.set(core.format_number(callback, 8))
        return activation, callback

    def _read_fixed_open_notional(self) -> core.Decimal | None:
        value = self._parse_positive(
            self.fixed_open_notional_var.get(), "固定开仓金额", core.Decimal("0")
        )
        if value is None:
            self._validation_error("固定开仓金额必须是大于 0 的 USDT 名义价值。")
            return None
        self.fixed_open_notional_var.set(core.format_number(value, 8))
        return value

    def _read_margin_threshold(self) -> core.Decimal | None:
        value = self._parse_positive(
            self.margin_threshold_var.get(),
            "保证金率阈值",
            core.Decimal("0"),
            core.Decimal("100"),
        )
        if value is None:
            self._validation_error("保证金率阈值必须大于 0 且不超过 100%。")
            return None
        self.margin_threshold_var.set(core.format_number(value, 8))
        return value

    def _build_lead_sources(self) -> list[core.LeadSource] | None:
        sources: list[core.LeadSource] = []
        seen_ids: set[str] = set()
        for entry in self.lead_entries:
            try:
                portfolio_id = core.extract_portfolio_id(entry.url)
            except ValueError as exc:
                logging.warning("跳过无效带单链接 %r：%s", entry.url, exc)
                continue
            if portfolio_id in seen_ids:
                continue
            seen_ids.add(portfolio_id)
            sources.append(
                core.LeadSource(
                    portfolio_id=portfolio_id,
                    url=entry.url,
                    note=entry.note,
                    trailing_activation_pct=entry.trailing_activation_pct,
                    trailing_callback_rate=entry.trailing_callback_rate,
                    max_margin_pct=entry.max_margin_pct,
                )
            )
        if not sources:
            self._set_status("没有有效带单链接，请先添加带单来源。", error=True)
            self._events.put({"type": "warning", "text": self._web_status})
            return None
        return sources

    # ------------------------------------------------------------------
    # Web-facing state and commands
    # ------------------------------------------------------------------

    def missing_credentials(self) -> list[str]:
        fields: list[str] = []
        if not str(self.api_key_var.get() or "").strip():
            fields.append("api_key")
        if not str(self.secret_var.get() or "").strip():
            fields.append("secret_key")
        if not str(self.telegram_bot_token_var.get() or "").strip():
            fields.append("telegram_bot_token")
        return fields

    def save_credentials(self, api_key: str, secret_key: str, telegram_token: str) -> dict[str, Any]:
        if not str(api_key or "").strip() or not str(secret_key or "").strip():
            return {"ok": False, "error": "API Key 和 API Secret 不能为空"}
        if not str(telegram_token or "").strip():
            return {"ok": False, "error": "Telegram Bot Token 不能为空"}
        self.api_key_var.set(str(api_key).strip())
        self.secret_var.set(str(secret_key).strip())
        self.telegram_bot_token_var.set(str(telegram_token).strip())
        self._save_config()
        self._web_missing_credentials = []
        self._set_status("凭证已保存，可以开始监控。")
        return {"ok": True}

    def add_source(self, url: str, note: str) -> dict[str, Any]:
        if self._running:
            return {"ok": False, "error": "监控运行中不能修改带单来源"}
        url = str(url or "").strip()
        note = str(note or "").strip()
        try:
            portfolio_id = core.extract_portfolio_id(url)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        for entry in self.lead_entries:
            if not entry.url:
                continue
            try:
                existing_id = core.extract_portfolio_id(entry.url)
            except ValueError:
                # 配置文件中的旧/损坏链接不应阻塞新增有效来源；启动时
                # _build_lead_sources 会继续安全跳过它。
                continue
            if existing_id == portfolio_id:
                return {"ok": False, "error": "这个带单者已经添加，无需重复添加"}
        self.lead_entries.append(core.LeadLink(url=url, note=note))
        self._save_config()
        logging.info(
            "已添加带单来源：%s（备注：%s；当前 %d 个来源）",
            portfolio_id,
            note or "无",
            len(self.lead_entries),
        )
        self._set_status(f"已添加带单来源：{portfolio_id}。")
        return {"ok": True}

    def remove_source(self, index: int) -> dict[str, Any]:
        if self._running:
            return {"ok": False, "error": "监控运行中不能修改带单来源"}
        try:
            index = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "error": "来源索引无效"}
        if index < 0 or index >= len(self.lead_entries):
            return {"ok": False, "error": "来源不存在"}
        deleted = self.lead_entries.pop(index)
        self._save_config()
        logging.info("已删除带单来源：%s（当前 %d 个来源）", deleted.url, len(self.lead_entries))
        self._set_status("带单来源已删除。")
        return {"ok": True}

    def _parse_optional_source_setting(
        self, raw: Any, label: str, *, kind: str
    ) -> core.Decimal | None:
        """解析来源级可选百分比；空白值代表继承/不限。"""
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if kind == "max_margin":
            value = core._optional_source_percent(
                raw,
                minimum=core.Decimal("0"),
                maximum=core.Decimal("100"),
                minimum_inclusive=True,
            )
        elif kind == "callback":
            value = core._optional_source_percent(
                raw,
                minimum=core.Decimal("0.1"),
                maximum=core.Decimal("10"),
                minimum_inclusive=True,
            )
        else:
            value = core._optional_source_percent(
                raw,
                minimum=core.Decimal("0"),
                maximum=core.Decimal("100"),
                maximum_inclusive=False,
            )
        if value is None:
            raise ValueError(
                f"{label}无效：激活比例需大于 0%，回撤需为 0.1%–10%，"
                "最大保证金比例需为 0%–100%。"
            )
        return value

    def update_source_settings(self, index: int, payload: dict[str, Any]) -> dict[str, Any]:
        """保存并立即应用单个带单来源的止盈/保证金上限设置。"""
        if not isinstance(payload, dict):
            return {"ok": False, "error": "来源设置格式无效"}
        try:
            index = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "error": "来源索引无效"}
        if index < 0 or index >= len(self.lead_entries):
            return {"ok": False, "error": "来源不存在"}
        try:
            activation = self._parse_optional_source_setting(
                payload.get("trailing_activation_pct"),
                "移动止盈激活比例",
                kind="activation",
            )
            callback = self._parse_optional_source_setting(
                payload.get("trailing_callback_rate"),
                "移动止盈回撤比例",
                kind="callback",
            )
            max_margin = self._parse_optional_source_setting(
                payload.get("max_margin_pct"),
                "最大保证金比例",
                kind="max_margin",
            )
        except ValueError as exc:
            self._validation_error(str(exc))
            return {"ok": False, "error": str(exc)}

        entry = self.lead_entries[index]
        updated = replace(
            entry,
            trailing_activation_pct=activation,
            trailing_callback_rate=callback,
            max_margin_pct=max_margin,
        )
        self.lead_entries[index] = updated
        self._save_config()

        portfolio_id = ""
        try:
            portfolio_id = core.extract_portfolio_id(updated.url)
        except ValueError:
            pass
        active_ctx = self._active_follow_ctx if self._running else None
        if isinstance(active_ctx, dict) and portfolio_id:
            with self._runtime_settings_lock:
                configs = active_ctx.setdefault("source_configs", {})
                if isinstance(configs, dict):
                    previous = configs.get(portfolio_id)
                    configs[portfolio_id] = {
                        "trailing_activation_pct": activation,
                        "trailing_callback_rate": callback,
                        "max_margin_pct": max_margin,
                    }
                    trailing_changed = not isinstance(previous, dict) or any(
                        previous.get(key) != configs[portfolio_id].get(key)
                        for key in (
                            "trailing_activation_pct",
                            "trailing_callback_rate",
                        )
                    )
                    if trailing_changed:
                        revision = int(
                            active_ctx.get("settings_revision") or 0
                        ) + 1
                        active_ctx["settings_revision"] = revision
                        active_ctx["trailing_refresh_revision"] = revision
        logging.info(
            "已更新带单来源设置：%s（激活=%s，回撤=%s，最大保证金=%s）",
            portfolio_id or updated.url,
            core.format_number(activation, 8) if activation is not None else "继承全局",
            core.format_number(callback, 8) if callback is not None else "继承全局",
            core.format_number(max_margin, 8) if max_margin is not None else "不限",
        )
        self._set_status("带单来源设置已保存并即时生效。")
        return {"ok": True}

    def get_leverage_settings(self) -> dict[str, Any]:
        """Return the fixed, account-wide one-click leverage action state."""
        total = len(self._last_leverage_results)
        failed = sum(
            1
            for item in self._last_leverage_results
            if isinstance(item, dict) and item.get("error")
        )
        return {
            "ok": True,
            "btc_eth_leverage": int(core.DEFAULT_BTC_ETH_LEVERAGE),
            "other_leverage": int(core.DEFAULT_OTHER_LEVERAGE),
            "last_run": {
                "total": total,
                "success": total - failed,
                "failed": failed,
            }
            if total
            else None,
        }

    def _leverage_trader(self) -> tuple[Any | None, str | None]:
        """Get the current account trader without touching configuration."""
        ctx = self._active_follow_ctx if self._running else None
        if isinstance(ctx, dict) and ctx.get("trader") is not None:
            return ctx["trader"], None
        api_key = str(self.api_key_var.get() or "").strip()
        secret = str(self.secret_var.get() or "").strip()
        if not api_key or not secret:
            return None, "请先填写 API Key 和 API Secret，再调整账户杠杆"
        try:
            return core.BinanceFuturesTrader(api_key, secret), None
        except Exception as exc:
            return None, f"账户接口初始化失败：{exc}"

    def update_leverage_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply the fixed BTC/ETH 100× and other-USDT 20× account rule.

        The payload is intentionally ignored.  There is no per-source,
        per-symbol, or persisted override: clicking the Web button discovers
        the full current USDT-perpetual list and submits the fixed account
        settings once.
        """
        trader, error = self._leverage_trader()
        if trader is None:
            return {"ok": False, "error": error or "账户接口初始化失败"}

        fetch_symbols = getattr(trader, "fetch_tradable_usdt_perpetual_symbols", None)
        if not callable(fetch_symbols):
            return {"ok": False, "error": "当前账户接口不支持自动读取 USDT 永续合约"}
        try:
            symbols = fetch_symbols()
        except Exception as exc:
            return {"ok": False, "error": f"读取可交易 USDT 永续合约失败：{exc}"}
        if not isinstance(symbols, list):
            return {"ok": False, "error": "可交易 USDT 永续合约返回格式异常"}

        requested = {
            symbol: (
                int(core.DEFAULT_BTC_ETH_LEVERAGE)
                if symbol in {"BTCUSDT", "ETHUSDT"}
                else int(core.DEFAULT_OTHER_LEVERAGE)
            )
            for symbol in sorted(
                {
                    core._normalize_leverage_symbol(value)
                    for value in symbols
                    if core._is_valid_symbol(core._normalize_leverage_symbol(value))
                    and core._normalize_leverage_symbol(value).endswith("USDT")
                }
            )
        }
        if not requested:
            return {"ok": False, "error": "当前没有可设置的 USDT 永续合约"}

        total = len(requested)
        self._set_status(f"正在调整账户杠杆：0/{total}。")
        logging.info(
            "开始批量调整账户杠杆：BTC/ETH=100×，其他 USDT 永续合约=20×（共 %d 个）",
            total,
        )

        def on_progress(done: int, all_count: int, symbol: str) -> None:
            # 刷新界面可见进度，但避免每一个交易对都刷一条运行日志。
            if done == 1 or done == all_count or done % 20 == 0:
                self._set_status(f"正在调整账户杠杆：{done}/{all_count}（{symbol}）。")

        batch_setter = getattr(trader, "set_initial_leverages_capped", None)
        try:
            if callable(batch_setter):
                results = batch_setter(requested, on_progress=on_progress)
            else:
                # 保留最小兼容回退，避免替换中的账户客户端导致整项操作
                # 完全不可用。正式 BinanceFuturesTrader 使用上方的批量接口。
                results = []
                setter = getattr(trader, "set_initial_leverage_capped", None)
                if not callable(setter):
                    raise core.BinanceApiError("当前账户接口不支持杠杆设置")
                for index, (symbol, target) in enumerate(requested.items(), start=1):
                    try:
                        item = setter(symbol, target)
                        if not isinstance(item, dict):
                            raise core.BinanceApiError("杠杆设置返回格式异常")
                        item = dict(item)
                        item.setdefault("symbol", symbol)
                        item.setdefault("requested", target)
                        results.append(item)
                    except Exception as exc:
                        results.append(
                            {
                                "symbol": symbol,
                                "requested": target,
                                "max": None,
                                "leverage": None,
                                "error": str(exc),
                            }
                        )
                    finally:
                        on_progress(index, total, symbol)
        except Exception as exc:
            self._set_status("账户杠杆调整失败。", error=True)
            logging.warning("账户杠杆批量调整失败：%s", exc)
            return {"ok": False, "error": f"账户杠杆调整失败：{exc}"}

        if not isinstance(results, list):
            return {"ok": False, "error": "账户杠杆设置返回格式异常"}
        self._last_leverage_results = [
            dict(item) for item in results if isinstance(item, dict)
        ]
        success_count = sum(
            1 for item in self._last_leverage_results if not item.get("error")
        )
        failed_items = [
            item for item in self._last_leverage_results if item.get("error")
        ]
        failed_count = len(failed_items)
        if failed_count:
            for item in failed_items:
                logging.warning(
                    "账户杠杆设置失败：%s：%s",
                    item.get("symbol") or "未知交易对",
                    item.get("error"),
                )
        logging.info(
            "账户杠杆批量调整完成：成功 %d/%d%s",
            success_count,
            total,
            f"，失败 {failed_count} 个" if failed_count else "",
        )
        self._set_status(
            f"账户杠杆已调整：成功 {success_count}/{total}"
            + (f"，失败 {failed_count} 个。" if failed_count else "。"),
            error=bool(failed_count),
        )
        payload = {
            "results": self._last_leverage_results,
            "total": total,
            "success": success_count,
            "failed": failed_count,
        }
        if failed_count:
            sample = "；".join(
                f"{item.get('symbol')}：{item.get('error')}"
                for item in failed_items[:5]
            )
            return {
                "ok": False,
                "error": f"{failed_count} 个交易对设置失败" + (f"：{sample}" if sample else ""),
                **payload,
            }
        return {"ok": True, **payload}

    def set_theme(self, theme: str) -> dict[str, Any]:
        theme = str(theme or "").strip().lower()
        if theme not in {"light", "dark"}:
            return {"ok": False, "error": "主题无效"}
        self.ui_theme_var.set(theme)
        self._save_config()
        return {"ok": True}

    def set_language(self, language: str) -> dict[str, Any]:
        language = str(language or "").strip()
        if language not in dict(core.UI_LANGUAGE_OPTIONS):
            return {"ok": False, "error": "语言无效"}
        self.ui_language_var.set(language)
        self._save_config()
        return {"ok": True}

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "设置格式无效"}
        mapping = {
            "entry_mode": self.follow_mode_var,
            "auto_callback_threshold_pct": self.auto_callback_threshold_var,
            "open_amount_mode": self.open_amount_mode_var,
            "fixed_open_notional": self.fixed_open_notional_var,
            "ratio_multiplier": self.ratio_multiplier_var,
            "trailing_tp_enabled": self.trailing_tp_enabled_var,
            "trailing_activation_pct": self.trailing_activation_pct_var,
            "trailing_callback_rate": self.trailing_callback_rate_var,
            "btc_eth_trailing_activation_pct": self.btc_eth_trailing_activation_pct_var,
            "btc_eth_trailing_callback_rate": self.btc_eth_trailing_callback_rate_var,
            "margin_threshold_pct": self.margin_threshold_var,
        }
        # 逐次更新前保存后端已接受的值。输入框可能在用户编辑过程中
        # 暂时为空或包含半成品；如果校验失败，不能让这些未生效的值
        # 留在后端兼容变量里，否则下一次界面刷新会出现“显示值”和
        # 实际运行值不一致（例如界面显示 2×、后端仍采用 0.2×）。
        previous_values = {
            key: variable.get() for key, variable in mapping.items()
        }
        self._web_status_error = False
        self._web_last_error = ""
        for key, variable in mapping.items():
            if key in payload:
                variable.set(payload[key])
        self._apply_runtime_settings_from_gui()
        ok = not self._web_status_error
        if not ok:
            for key, value in previous_values.items():
                mapping[key].set(value)
        # 返回后端当前已接受的设置，前端会强制同步输入框，即使输入框
        # 仍处于焦点状态，也不会继续显示一组没有生效的旧值。
        current_state = self.state()
        return {
            "ok": ok,
            "error": self._web_last_error if not ok else "",
            "settings": current_state.get("settings", {}),
        }

    def _begin_monitor(self) -> dict[str, Any]:
        if self._running:
            return {"ok": True, "already_running": True}
        sources = self._build_lead_sources()
        if sources is None:
            return {"ok": False, "error": self._web_status}
        missing = self.missing_credentials()
        if missing:
            self._web_missing_credentials = missing
            return {"ok": False, "needs_credentials": True, "fields": missing}
        try:
            follow_ctx = self._build_follow_context()
        except Exception as exc:
            logging.exception("Web 界面开始监控配置异常")
            self._set_status(f"开始监控失败：{exc}", error=True)
            return {"ok": False, "error": self._web_status}
        if follow_ctx is None:
            return {"ok": False, "error": self._web_status or "自动跟单配置未通过"}
        follow_ctx["source_count"] = len(sources)
        follow_ctx["source_configs"] = self._source_configs_for(sources)
        follow_ctx["source_labels"] = {
            source.portfolio_id: source.label for source in sources
        }
        self._seen.clear()
        self._seen_order = deque(maxlen=max(3000, 3000 * len(sources)))
        self._seen_operation_keys.clear()
        self._seen_operation_key_order = deque(maxlen=self._seen_order.maxlen)
        self._new_ids.clear()
        self._leader_margin_cache = {}
        self._persisted_follow_state = self._load_follow_state()
        self._active_follow_ctx = follow_ctx
        self._stop_event.clear()
        self._running = True
        self._web_status_error = False
        self._set_status(
            f"监控启动中：{len(sources)} 个来源，轮询间隔 {core.POLL_SECONDS * len(sources)} 秒。"
        )
        telegram = follow_ctx.get("telegram")
        self._thread = threading.Thread(
            target=self._monitor_loop,
            args=(sources, follow_ctx, telegram),
            name="latest-operations-monitor-web",
            daemon=True,
        )
        self._thread.start()
        logging.info(
            "Web 界面启动监控：%s 个来源，轮询 %s 秒",
            len(sources),
            core.POLL_SECONDS * len(sources),
        )
        return {"ok": True}

    def _end_monitor(self) -> dict[str, Any]:
        self._stop_event.set()
        self._set_status("正在停止监控…")
        logging.info("Web 界面请求停止监控")
        return {"ok": True}

    def _drain_events(self) -> None:
        while True:
            try:
                self._append_log_line(self._log_queue.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            kind = str(event.get("type") or "")
            if kind == "operations":
                event_operations = event.get("operations")
                event_labels = event.get("labels")
                if isinstance(event_operations, list):
                    merged = self._merge_signal_history(
                        event_operations,
                        event_labels if isinstance(event_labels, dict) else {},
                    )
                    if merged:
                        # 首轮历史基线也要落盘；否则 Web 界面关闭后，
                        # 这些已经显示过的最新一页会在下次启动时消失。
                        self._save_signal_history()
                for fingerprint in event.get("new_ids") or []:
                    self._web_new_ids.add(str(fingerprint))
            elif kind == "follow_result":
                fingerprint = str(event.get("fingerprint") or "")
                if fingerprint:
                    with self._signal_history_lock:
                        self._follow_results[fingerprint] = str(event.get("text") or "")
            elif kind == "margins":
                self._web_last_margin_event = dict(event)
            elif kind == "credentials_required":
                self._web_missing_credentials = [
                    str(item) for item in event.get("fields") or []
                ]
            elif kind in {"status", "warning", "error"}:
                self._set_status(
                    str(event.get("text") or ""), error=kind in {"warning", "error"}
                )
            elif kind == "stopped":
                self._running = False
                if self._stop_event.is_set():
                    self._set_status("监控已停止。")

    @staticmethod
    def _json_decimal(value: Any, digits: int = 8) -> str | None:
        if value is None:
            return None
        try:
            decimal = core._decimal(value)
        except Exception:
            return None
        if not decimal.is_finite():
            return None
        return core.format_number(decimal, digits)

    @staticmethod
    def _json_value(value: Any) -> Any:
        """Convert Decimal-containing runtime snapshots to bridge-safe JSON."""
        if isinstance(value, core.Decimal):
            return core.format_number(value, 12)
        if isinstance(value, dict):
            return {str(key): WebMonitorBackend._json_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [WebMonitorBackend._json_value(item) for item in value]
        if value is None or isinstance(value, (str, bool, int, float)):
            return value
        return str(value)

    def _operation_payload(self, operation: core.Operation) -> dict[str, Any]:
        with self._signal_history_lock:
            label = self._signal_history_labels.get(operation.fingerprint) or operation.action
            follow = self._follow_results.get(operation.fingerprint, "")
        values = operation.table_values(label)
        return {
            "id": operation.fingerprint,
            "time": values[0],
            "source": operation.source_label or operation.source_id or "—",
            "symbol": values[1],
            "action": values[2],
            "type": values[3],
            "qty": values[4],
            "price": values[5],
            "leader_ratio": operation.leader_ratio_text(),
            "leader_ratio_pct": self._json_decimal(operation.leader_ratio_pct, 8),
            "capital": values[6],
            "leader_pnl": values[7],
            # 保留旧键，避免已缓存的前端资源在升级瞬间报错。
            "pnl": values[7],
            "follower_pnl_value": self._json_decimal(
                operation.follower_realized_pnl, 12
            ),
            "follower_pnl_event_count": operation.follower_pnl_event_count,
            "follower_trailing_count": operation.follower_trailing_count,
            "follower_pnl_pending_count": operation.follower_pnl_pending_count,
            "follow": follow,
            "new": operation.fingerprint in self._web_new_ids,
        }

    def state(self) -> dict[str, Any]:
        self._drain_events()
        self._ensure_signal_history_state()
        operations = [
            self._operation_payload(operation)
            for operation in self._display_history_operations()
        ]
        ctx = self._active_follow_ctx
        # 来源占比只读取监控线程已经缓存的受管仓位，不在 GUI 刷新时
        # 发起签名请求；没有有效仓位时每个来源显示 0.00%。
        with self._runtime_settings_lock:
            source_margin_shares = core.LatestOperationsApp.source_position_margin_shares(
                ctx
            )
        source_payload: list[dict[str, Any]] = []
        for index, entry in enumerate(self.lead_entries):
            try:
                portfolio_id = core.extract_portfolio_id(entry.url)
            except ValueError:
                portfolio_id = "—"
            share = source_margin_shares.get(portfolio_id, core.Decimal("0"))
            if not share.is_finite() or share < 0:
                share = core.Decimal("0")
            source_payload.append(
                {
                    "index": index,
                    "id": portfolio_id,
                    "note": entry.note or "—",
                    "url": entry.url,
                    "position_margin_pct": format(share, ".2f"),
                    "trailing_activation_pct": self._json_decimal(
                        entry.trailing_activation_pct
                    ),
                    "trailing_callback_rate": self._json_decimal(
                        entry.trailing_callback_rate
                    ),
                    "max_margin_pct": self._json_decimal(entry.max_margin_pct),
                    "state": "监控中" if self._running else "正常",
                }
            )

        margin: dict[str, Any] = dict(self._web_last_margin_event)
        pending_count = 0
        position_count = 0
        position_symbols: list[str] = []
        if isinstance(ctx, dict):
            with self._runtime_settings_lock:
                pending = ctx.get("pending_entries")
                positions = ctx.get("session_positions")
                pending_count = len(pending) if isinstance(pending, dict) else 0
                if isinstance(positions, dict):
                    try:
                        position_items = list(positions.items())
                    except RuntimeError:
                        position_items = []
                    symbol_set: set[str] = set()
                    active_position_count = 0
                    for position_key, position in position_items:
                        if not isinstance(position, core.SessionPosition):
                            continue
                        follower_qty = core._decimal(position.follower_qty)
                        if not follower_qty.is_finite() or follower_qty <= 0:
                            continue
                        active_position_count += 1
                        try:
                            _source_id, symbol, _direction = str(position_key).split("|", 2)
                        except ValueError:
                            continue
                        symbol = symbol.strip().upper()
                        if symbol.endswith("USDT"):
                            symbol = symbol[:-4]
                        if symbol:
                            symbol_set.add(symbol)
                    position_count = active_position_count
                    position_symbols = sorted(symbol_set)
                for key in (
                    "margin_ratio_pct",
                    "margin_open_blocked",
                    "margin_guard_ready",
                    "margin_check_error",
                    "margin_threshold_pct",
                    "margin_latest_total_margin_balance",
                    "leader_margins",
                    "base_ratios",
                    "ratios",
                ):
                    if key in ctx and key not in margin:
                        margin[key] = ctx.get(key)
                settings = {
                    "entry_mode": ctx.get("entry_mode", self.follow_mode_var.get()),
                    "auto_callback_threshold_pct": ctx.get(
                        "auto_callback_threshold_pct", self.auto_callback_threshold_var.get()
                    ),
                    "open_amount_mode": ctx.get("open_amount_mode", self.open_amount_mode_var.get()),
                    "fixed_open_notional": ctx.get(
                        "fixed_open_notional", self.fixed_open_notional_var.get()
                    ),
                    "ratio_multiplier": ctx.get("ratio_multiplier", self.ratio_multiplier_var.get()),
                    "trailing_tp_enabled": ctx.get(
                        "trailing_tp_enabled", self.trailing_tp_enabled_var.get()
                    ),
                    "trailing_activation_pct": ctx.get(
                        "trailing_activation_pct", self.trailing_activation_pct_var.get()
                    ),
                    "trailing_callback_rate": ctx.get(
                        "trailing_callback_rate", self.trailing_callback_rate_var.get()
                    ),
                    "btc_eth_trailing_activation_pct": ctx.get(
                        "btc_eth_trailing_activation_pct", self.btc_eth_trailing_activation_pct_var.get()
                    ),
                    "btc_eth_trailing_callback_rate": ctx.get(
                        "btc_eth_trailing_callback_rate", self.btc_eth_trailing_callback_rate_var.get()
                    ),
                    "margin_threshold_pct": ctx.get(
                        "margin_threshold_pct", self.margin_threshold_var.get()
                    ),
                }
        else:
            settings = {
                "entry_mode": self.follow_mode_var.get(),
                "auto_callback_threshold_pct": self.auto_callback_threshold_var.get(),
                "open_amount_mode": self.open_amount_mode_var.get(),
                "fixed_open_notional": self.fixed_open_notional_var.get(),
                "ratio_multiplier": self.ratio_multiplier_var.get(),
                "trailing_tp_enabled": self.trailing_tp_enabled_var.get(),
                "trailing_activation_pct": self.trailing_activation_pct_var.get(),
                "trailing_callback_rate": self.trailing_callback_rate_var.get(),
                "btc_eth_trailing_activation_pct": self.btc_eth_trailing_activation_pct_var.get(),
                "btc_eth_trailing_callback_rate": self.btc_eth_trailing_callback_rate_var.get(),
                "margin_threshold_pct": self.margin_threshold_var.get(),
            }

        # The pywebview bridge serializes the return value through JSON.  The
        # follow context intentionally uses Decimal for order precision, so
        # normalize the settings snapshot before returning it to JavaScript.
        settings = self._json_value(settings)

        margin_payload = {
            "mine": self._json_decimal(margin.get("mine") or margin.get("margin_latest_total_margin_balance")),
            "ratio": self._json_decimal(margin.get("margin_ratio_pct")),
            "threshold": self._json_decimal(
                margin.get("margin_threshold_pct") or settings["margin_threshold_pct"]
            ),
            "blocked": bool(margin.get("margin_open_blocked", True)),
            "ready": bool(margin.get("margin_guard_ready", False)),
            "leader_margins": {
                str(key): self._json_decimal(value)
                for key, value in (margin.get("leader_margins") or {}).items()
            },
            "base_ratios": {
                str(key): self._json_decimal(value, 12)
                for key, value in (margin.get("base_ratios") or {}).items()
            },
            "ratios": {
                str(key): self._json_decimal(value, 12)
                for key, value in (margin.get("ratios") or {}).items()
            },
        }
        return {
            "running": bool(self._running),
            "status": self._web_status,
            "status_error": self._web_status_error,
            "poll_seconds": core.POLL_SECONDS * max(len(self.lead_entries), 1),
            "source_count": len(self.lead_entries),
            "sources": source_payload,
            "settings": settings,
            "margin": margin_payload,
            "pending_count": pending_count,
            "position_count": position_count,
            "position_symbols": position_symbols,
            "operations": operations,
            "logs": list(self._web_log_lines)[-4000:],
            "theme": str(self.ui_theme_var.get()),
            "language": str(self.ui_language_var.get()),
            "missing_credentials": list(self._web_missing_credentials),
            "runtime": self._web_runtime_version,
        }

    def export_xlsx(self) -> dict[str, Any]:
        """Export the complete persisted history to a deterministic local file."""
        self._ensure_signal_history_state()
        operations = self._history_operations()
        if not operations:
            return {"ok": False, "error": "当前没有可导出的信号记录"}
        with self._signal_history_lock:
            labels = dict(self._signal_history_labels)
            follow_results = dict(self._follow_results)
        for fingerprint, action_label in core.classify_operations(operations).items():
            labels.setdefault(fingerprint, action_label)
        headers = [
            "操作时间", "信号来源/备注", "交易对", "操作", "订单类型",
            "成交数量", "成交均价", "带单比例", "资金变化（USDT名义）",
            "带单者盈亏", "跟单盈亏", "跟单状态",
        ]
        rows: list[list[Any]] = []
        for operation in operations:
            label = labels.get(operation.fingerprint) or operation.action
            values = operation.table_values(label)
            source = operation.source_label or operation.source_id or "—"
            capital = operation.capital_change(label) if operation.is_opening or operation.is_closing else None
            pnl = None if label in core.REALIZED_PNL_HIDDEN_ACTIONS else operation.total_pnl
            rows.append([
                values[0], source, values[1], values[2], values[3],
                operation.executed_qty, operation.avg_price,
                operation.leader_ratio_pct, capital, pnl,
                operation.follower_pnl_text(),
                follow_results.get(operation.fingerprint, ""),
            ])
        path = core.APP_DIR / f"signal_history_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
        try:
            core.write_signal_history_xlsx(path, headers, rows)
        except Exception as exc:
            logging.exception("Web 界面导出信号列表失败")
            return {"ok": False, "error": f"导出失败：{exc}"}
        logging.info("已导出 %d 条信号到 %s", len(rows), path)
        return {"ok": True, "path": str(path), "count": len(rows)}

    def close(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
        self._save_follow_state(self._active_follow_ctx)
        self._save_signal_history()
        self._save_config()
        root = logging.getLogger()
        for handler_name in ("_gui_log_handler", "_file_log_handler"):
            handler = getattr(self, handler_name, None)
            if handler is not None:
                try:
                    root.removeHandler(handler)
                    handler.close()
                except (ValueError, OSError):
                    pass
                setattr(self, handler_name, None)


class WebBridge:
    """Explicit, JSON-only API exposed to the local page."""

    def __init__(self, backend: WebMonitorBackend) -> None:
        # pywebview recursively inspects public object attributes when it
        # builds the JavaScript bridge.  Keeping the full backend private
        # prevents it from walking the inherited Tk object graph and hitting
        # Python's recursion limit during page initialization.
        self._backend = backend
        self._window: Any = None
        self._window_maximized = False

    def _bind_window(self, window: Any) -> None:
        """Attach the native host window without exposing it to JavaScript."""
        self._window = window
        self._window_maximized = False

    def window_minimize(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "窗口尚未初始化"}
        try:
            self._window.minimize()
            return {"ok": True}
        except Exception as exc:  # pragma: no cover - native host dependent
            logging.exception("最小化 Web 窗口失败")
            return {"ok": False, "error": str(exc)}

    def window_toggle_maximize(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "窗口尚未初始化", "maximized": False}
        try:
            target_maximized = not self._window_maximized
            if self._set_window_maximized(target_maximized):
                self._window_maximized = target_maximized
            else:
                raise RuntimeError("当前 Web 窗口后端不支持最大化")
            return {"ok": True, "maximized": self._window_maximized}
        except Exception as exc:  # pragma: no cover - native host dependent
            logging.exception("切换 Web 窗口最大化状态失败")
            return {"ok": False, "error": str(exc), "maximized": self._window_maximized}

    def _set_window_maximized(self, maximized: bool) -> bool:
        """Set the native window state across pywebview compatibility lines.

        pywebview 5 exposes ``Window.maximize``.  The vendored pywebview 4.4
        line used for Windows Server 2012 exposes only ``restore`` on the
        public Window object; its WinForms BrowserForm still has the native
        ``WindowState`` property.  Use the public API when available and then
        fall back to that BrowserForm without changing the bundled renderer.
        """
        window = self._window
        method_name = "maximize" if maximized else "restore"
        method = getattr(window, method_name, None)
        if callable(method):
            method()
            return True

        # The compatibility renderer is WinForms.  ``Window.gui`` points to
        # the selected pywebview platform module after ``webview.start`` and
        # ``BrowserView.instances`` maps the pywebview uid to BrowserForm.
        gui = getattr(window, "gui", None)
        browser_view_type = getattr(gui, "BrowserView", None)
        instances = getattr(browser_view_type, "instances", None)
        uid = getattr(window, "uid", None)
        native_window = instances.get(uid) if hasattr(instances, "get") else None
        winforms = getattr(gui, "WinForms", None)
        form_window_state = getattr(winforms, "FormWindowState", None)
        target_state = getattr(form_window_state, "Maximized" if maximized else "Normal", None)
        if native_window is None or target_state is None:
            return False

        def set_state() -> None:
            native_window.WindowState = target_state

        if bool(getattr(native_window, "InvokeRequired", False)):
            func_type = getattr(gui, "Func", None)
            type_type = getattr(gui, "Type", None)
            invoke = getattr(native_window, "Invoke", None)
            if not callable(invoke) or func_type is None or type_type is None:
                return False
            invoke(func_type[type_type](set_state))
        else:
            set_state()
        return True

    def window_close(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "窗口尚未初始化"}
        try:
            self._window.destroy()
            return {"ok": True}
        except Exception as exc:  # pragma: no cover - native host dependent
            logging.exception("关闭 Web 窗口失败")
            return {"ok": False, "error": str(exc)}

    def get_bootstrap(self) -> dict[str, Any]:
        payload = self._backend.state()
        try:
            logo = core.LOGO_PNG_FILE.read_bytes()
            payload["logo_data_uri"] = "data:image/png;base64," + base64.b64encode(logo).decode("ascii")
        except OSError:
            payload["logo_data_uri"] = ""
        payload["runtime"] = _webview2_version() or ""
        payload["language_options"] = [
            {"value": value, "label": label}
            for value, label in core.UI_LANGUAGE_OPTIONS
        ]
        return payload

    def get_state(self) -> dict[str, Any]:
        return self._backend.state()

    def start_monitor(self) -> dict[str, Any]:
        return self._backend._begin_monitor()

    def stop_monitor(self) -> dict[str, Any]:
        return self._backend._end_monitor()

    def save_credentials(self, api_key: str, secret_key: str, telegram_bot_token: str) -> dict[str, Any]:
        return self._backend.save_credentials(api_key, secret_key, telegram_bot_token)

    def add_source(self, url: str, note: str) -> dict[str, Any]:
        return self._backend.add_source(url, note)

    def remove_source(self, index: int) -> dict[str, Any]:
        return self._backend.remove_source(index)

    def update_source_settings(
        self, index: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._backend.update_source_settings(index, payload)

    def get_leverage_settings(self) -> dict[str, Any]:
        return self._backend.get_leverage_settings()

    def update_leverage_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._backend.update_leverage_settings(payload)

    def set_theme(self, theme: str) -> dict[str, Any]:
        return self._backend.set_theme(theme)

    def set_language(self, language: str) -> dict[str, Any]:
        return self._backend.set_language(language)

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._backend.update_settings(payload)

    def export_xlsx(self) -> dict[str, Any]:
        return self._backend.export_xlsx()


class WebDesktopApp:
    """Main embedded window lifecycle."""

    def __init__(self) -> None:
        self.runtime_version = check_web_runtime()
        self.backend = WebMonitorBackend()
        self.bridge = WebBridge(self.backend)
        self.window: Any = None

    def run(self) -> None:
        if webview is None:  # pragma: no cover - guarded by check_web_runtime
            raise WebRuntimeUnavailable("pywebview 不可用")
        index = core.RESOURCE_DIR / "webui" / "index.html"
        if not index.is_file():
            raise WebRuntimeUnavailable(f"缺少 Web 界面资源：{index}")
        self.window = webview.create_window(
            "LimeFinance · 带单监控",
            url=str(index),
            js_api=self.bridge,
            width=1440,
            height=920,
            min_size=(1040, 700),
            resizable=True,
            frameless=True,
            easy_drag=False,
            text_select=True,
        )
        self.bridge._bind_window(self.window)
        # The EdgeChromium renderer is explicitly requested so the page always
        # uses the same modern WebView2 rendering path.
        icon = str(core.WINDOW_ICON_FILE) if core.WINDOW_ICON_FILE.is_file() else None
        start_kwargs: dict[str, Any] = {
            "gui": "edgechromium",
            "debug": False,
            "private_mode": True,
        }
        # pywebview 4.4 (SDK 1.0.1518.46) is the compatibility line for
        # Server 2012 and predates the optional ``icon`` argument.  Newer
        # pywebview releases support it, so pass it only when available.
        try:
            if "icon" in inspect.signature(webview.start).parameters:
                start_kwargs["icon"] = icon
        except (TypeError, ValueError):
            pass
        webview.start(**start_kwargs)

    def close(self) -> None:
        self.backend.close()


def run_web_app() -> None:
    application = WebDesktopApp()
    try:
        application.run()
    finally:
        application.close()
