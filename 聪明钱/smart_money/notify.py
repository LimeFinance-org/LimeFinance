"""Telegram 推送与推送去重。

- :class:`TelegramNotifier` — 调 Telegram Bot API 的 sendMessage 接口
- :class:`PushHistory` — 记录已推送的 signalId，同一信号只推一次
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramError(RuntimeError):
    """Telegram Bot API 调用失败。"""


class TelegramNotifier:
    """极简 Telegram sendMessage 推送器（零依赖，urllib 实现）。"""

    def __init__(
        self,
        bot_url: str,
        chat_id: int | str,
        message_thread_id: int | None = None,
        *,
        timeout_seconds: float = 10.0,
        opener: Callable[..., Any] = urlopen,
    ) -> None:
        self.bot_url = bot_url
        self.chat_id = chat_id
        self.message_thread_id = message_thread_id
        self.timeout_seconds = timeout_seconds
        self._opener = opener

    def send(self, text: str, *, parse_mode: str = "HTML") -> dict[str, Any]:
        """发送一条消息，返回 Telegram 的 ``result``；失败抛 :class:`TelegramError`。

        默认用 HTML 解析模式：文本中的 ``<code>`` 块点击即可复制，
        ``<a href>`` 为可点击链接。网络错误自动重试一次。
        """
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                return self._send_once(text, parse_mode=parse_mode)
            except (TelegramError, URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(1.0)
        raise last_error if isinstance(last_error, Exception) else TelegramError("Telegram 发送失败")

    def _send_once(self, text: str, *, parse_mode: str = "HTML") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if self.message_thread_id is not None:
            payload["message_thread_id"] = self.message_thread_id
        request = Request(
            self.bot_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except OSError:
                pass
            raise TelegramError(f"Telegram HTTP {exc.code}: {body.decode('utf-8', errors='replace')}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise TelegramError(f"Telegram 网络错误: {exc.__class__.__name__}") from None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TelegramError("Telegram 返回不是有效 JSON") from None
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            raise TelegramError(f"Telegram 返回错误: {parsed}")
        result = parsed.get("result")
        return result if isinstance(result, dict) else {}


class PushHistory:
    """基于 JSON 文件的推送去重记录（同一 signalId 只推一次）。"""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._pushed: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            self._pushed = {str(key): value for key, value in data.items() if isinstance(value, dict)}

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(self._pushed, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def is_pushed(self, signal_id: int) -> bool:
        return str(signal_id) in self._pushed

    def mark_pushed(self, signal_id: int, score: float, pushed_at: str) -> None:
        self._pushed[str(signal_id)] = {
            "score": score,
            "pushedAt": pushed_at,
            "epochSeconds": int(time.time()),
        }
        self._save()

    def prune(self, keep_days: int = 7) -> int:
        """清理超过 ``keep_days`` 天的记录，返回清理条数。"""
        cutoff = time.time() - keep_days * 86400
        stale = [
            key
            for key, value in self._pushed.items()
            if not isinstance(value.get("epochSeconds"), int) or value["epochSeconds"] < cutoff
        ]
        for key in stale:
            del self._pushed[key]
        if stale:
            self._save()
        return len(stale)
