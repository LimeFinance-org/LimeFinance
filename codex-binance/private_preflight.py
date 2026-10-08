"""Interactive signed read-only preflight without PowerShell script policy.

Credentials are prompted at runtime and kept only in this process.  This
wrapper never reads credential fields from a config file and always invokes
the CLI's read-only preflight path.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from binance_bot.cli import main as cli_main


PROJECT_DIR = Path(__file__).resolve().parent


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LimeFinance signed read-only Binance preflight")
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_DIR / "config.example.json",
        help="配置文件；相对路径按 codex-binance 目录解析",
    )
    parser.add_argument("--symbol", action="append", dest="symbols", help="覆盖交易对，可重复指定")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    config_path = args.config.expanduser()
    if not config_path.is_absolute():
        config_path = PROJECT_DIR / config_path

    api_key = input("Binance API key: ").strip()
    if not api_key:
        print("API key 不能为空", file=sys.stderr)
        return 2
    api_secret = getpass.getpass("Binance API secret: ").strip()
    if not api_secret:
        print("API secret 不能为空", file=sys.stderr)
        return 2

    old_key = os.environ.get("BINANCE_API_KEY")
    old_secret = os.environ.get("BINANCE_API_SECRET")
    os.environ["BINANCE_API_KEY"] = api_key
    os.environ["BINANCE_API_SECRET"] = api_secret
    try:
        cli_args = [
            "--config",
            str(config_path.resolve()),
            "--private-readonly",
            "--preflight",
        ]
        for symbol in args.symbols or []:
            cli_args.extend(("--symbol", symbol))
        return cli_main(cli_args)
    finally:
        if old_key is None:
            os.environ.pop("BINANCE_API_KEY", None)
        else:
            os.environ["BINANCE_API_KEY"] = old_key
        if old_secret is None:
            os.environ.pop("BINANCE_API_SECRET", None)
        else:
            os.environ["BINANCE_API_SECRET"] = old_secret


if __name__ == "__main__":
    raise SystemExit(main())
