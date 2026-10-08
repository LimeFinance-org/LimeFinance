"""Interactive live runner with an explicit command-line confirmation.

This wrapper does not read credentials from configuration files.  It prefers
process-scoped environment variables and otherwise prompts once, then
delegates all live gates and mutation handling to ``binance_bot.cli``.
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
    parser = argparse.ArgumentParser(description="LimeFinance Binance live runner")
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_DIR / "config.live.local.json",
        help="本地实盘配置；相对路径按 codex-binance 目录解析",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="明确确认允许主网变更；缺少此开关不会启动",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="只使用 BINANCE_API_KEY/BINANCE_API_SECRET 环境变量，不提示输入",
    )
    parser.add_argument("--once", action="store_true", help="只执行一轮；仍可能提交真实订单")
    parser.add_argument("--preflight", action="store_true", help="只做 GET 预检，不下单")
    parser.add_argument("--symbol", action="append", dest="symbols", help="覆盖交易对，可重复指定")
    return parser


def _credentials(*, non_interactive: bool = False) -> tuple[str, str]:
    """Resolve credentials without ever placing them in argv or output."""

    api_key = os.environ.get("BINANCE_API_KEY", "").strip()
    api_secret = os.environ.get("BINANCE_API_SECRET", "").strip()
    if api_key and api_secret:
        return api_key, api_secret
    if non_interactive:
        raise RuntimeError(
            "非交互模式需要同时设置 BINANCE_API_KEY 与 BINANCE_API_SECRET"
        )
    if not api_key:
        api_key = input("Binance API key: ").strip()
    if not api_key:
        raise RuntimeError("API key 不能为空")
    if not api_secret:
        api_secret = getpass.getpass("Binance API secret: ").strip()
    if not api_secret:
        raise RuntimeError("API secret 不能为空")
    return api_key, api_secret


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.confirm_live:
        print("必须显式传入 --confirm-live；只读检查请使用 private_preflight.py", file=sys.stderr)
        return 2

    config_path = args.config.expanduser()
    if not config_path.is_absolute():
        config_path = PROJECT_DIR / config_path
    config_path = config_path.resolve()
    if not config_path.exists():
        print(f"找不到配置文件: {config_path}", file=sys.stderr)
        return 2

    try:
        api_key, api_secret = _credentials(non_interactive=args.non_interactive)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    old_key = os.environ.get("BINANCE_API_KEY")
    old_secret = os.environ.get("BINANCE_API_SECRET")
    old_confirm = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
    os.environ["BINANCE_API_KEY"] = api_key
    os.environ["BINANCE_API_SECRET"] = api_secret
    os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
    try:
        cli_args = ["--config", str(config_path)]
        if args.once:
            cli_args.append("--once")
        if args.preflight:
            cli_args.append("--preflight")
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
        if old_confirm is None:
            os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
        else:
            os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old_confirm


if __name__ == "__main__":
    raise SystemExit(main())
