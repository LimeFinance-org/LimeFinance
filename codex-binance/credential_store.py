"""Windows-user-scoped DPAPI credential storage for local automation.

The encrypted file is bound to the current Windows user profile.  It is not a
portable backup and is never suitable for committing to a repository.  This
module intentionally exposes only an import/load API; callers must not print
the returned values.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any


class CredentialStoreError(RuntimeError):
    """Raised when local credential protection or decryption fails."""


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _crypt32() -> Any:
    if os.name != "nt":
        raise CredentialStoreError("DPAPI 凭据存储仅支持 Windows")
    return ctypes.WinDLL("crypt32", use_last_error=True)


def _kernel32() -> Any:
    if os.name != "nt":
        raise CredentialStoreError("DPAPI 凭据存储仅支持 Windows")
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _protect(payload: bytes) -> bytes:
    crypt32 = _crypt32()
    kernel32 = _kernel32()
    source = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
    source_blob = _DataBlob(len(payload), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
    protected_blob = _DataBlob()
    description = ctypes.c_wchar_p("LimeFinance Binance credentials")
    ok = crypt32.CryptProtectData(
        ctypes.byref(source_blob),
        description,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(protected_blob),
    )
    if not ok:
        raise CredentialStoreError("Windows DPAPI 加密失败")
    try:
        return ctypes.string_at(protected_blob.pbData, protected_blob.cbData)
    finally:
        kernel32.LocalFree(protected_blob.pbData)


def _unprotect(blob: bytes) -> bytes:
    crypt32 = _crypt32()
    kernel32 = _kernel32()
    source = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    source_blob = _DataBlob(len(blob), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
    plain_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(source_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(plain_blob),
    )
    if not ok:
        raise CredentialStoreError("Windows DPAPI 解密失败；请使用创建该文件的 Windows 用户运行")
    try:
        return ctypes.string_at(plain_blob.pbData, plain_blob.cbData)
    finally:
        kernel32.LocalFree(plain_blob.pbData)


def _validate(api_key: Any, api_secret: Any) -> tuple[str, str]:
    key = str(api_key or "").strip()
    secret = str(api_secret or "").strip()
    if not key or not secret:
        raise CredentialStoreError("凭据文件必须同时包含非空 API key 和 secret")
    return key, secret


def protect_credentials(api_key: Any, api_secret: Any, path: Path) -> Path:
    key, secret = _validate(api_key, api_secret)
    payload = json.dumps(
        {"apiKey": key, "apiSecret": secret},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    encrypted = _protect(payload)
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            handle.write(encrypted)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return path


def load_credentials(path: Path) -> tuple[str, str]:
    path = path.expanduser().resolve()
    try:
        encrypted = path.read_bytes()
    except OSError as exc:
        raise CredentialStoreError(f"DPAPI 凭据文件无法读取: {path}") from exc
    if not encrypted:
        raise CredentialStoreError("DPAPI 凭据文件为空")
    try:
        payload = json.loads(_unprotect(encrypted).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CredentialStoreError("DPAPI 凭据内容不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise CredentialStoreError("DPAPI 凭据内容结构无效")
    return _validate(
        payload.get("apiKey", payload.get("api_key")),
        payload.get("apiSecret", payload.get("api_secret")),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a Windows-user-scoped LimeFinance DPAPI credential file")
    parser.add_argument("--import-config", type=Path, required=True, help="含本地凭据的 JSON 文件；不会输出凭据")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("state/live-credentials.dpapi"),
        help="加密文件路径（默认 state/live-credentials.dpapi）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        raw = args.import_config.expanduser().resolve().read_text(encoding="utf-8")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise CredentialStoreError("配置不是 JSON 对象")
        key, secret = _validate(
            payload.get("apiKey", payload.get("api_key")),
            payload.get("apiSecret", payload.get("api_secret")),
        )
        path = protect_credentials(key, secret, args.output)
        print(f"已创建当前 Windows 用户可解密的 DPAPI 凭据文件：{path}")
        return 0
    except (OSError, json.JSONDecodeError, CredentialStoreError) as exc:
        print(f"凭据存储失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
