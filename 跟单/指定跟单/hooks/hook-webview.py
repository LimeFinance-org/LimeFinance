"""Bundle the vendored pywebview 4.4 WebView2 SDK.

The machine used to build the application also has a newer pywebview installed.
The stock PyInstaller hook resolves that newer package's DLLs even though the
source path is intentionally pinned to ``vendor_pywebview``.  Server 2012
requires the 1.0.1518.46 SDK, so the hook copies the vendored renderer files
explicitly and prevents the newer SDK from leaking into V21.
"""

from pathlib import Path


_VENDOR_ROOT = Path(__file__).resolve().parents[1] / "vendor_pywebview" / "webview"
datas: list[tuple[str, str]] = []
binaries: list[tuple[str, str]] = []

for _subdir in ("lib", "js"):
    _root = _VENDOR_ROOT / _subdir
    if not _root.is_dir():
        continue
    for _file in _root.rglob("*"):
        if not _file.is_file():
            continue
        if "__pycache__" in _file.parts or _file.suffix.lower() in {".pyc", ".pyo"}:
            continue
        _relative_parent = _file.relative_to(_VENDOR_ROOT).parent.as_posix()
        _destination = f"webview/{_relative_parent}" if _relative_parent != "." else "webview"
        (binaries if _file.suffix.lower() in {".dll", ".pyd"} else datas).append(
            (str(_file), _destination)
        )
