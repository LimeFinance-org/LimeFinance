"""Command-line entry point for the autonomous runner."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .account import normalize_positions
from .auth_client import BinanceSignedClient
from .autonomous import AutonomousRunner
from .client import BinancePublicClient
from .config import AppConfig, ConfigError, load_config
from .exchange_rules import parse_exchange_rules
from .execution import ExecutionPolicy
from .ops import AlertSink, HealthFile, InstanceLock
from .runner import DryRunRunner
from .storage import AuditLogger, MarketDataStore, StateStore
from .universe import SymbolUniverse


def _parser(project_dir: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LimeFinance Binance USDⓈ-M autonomous runner")
    parser.add_argument("--config", type=Path, default=project_dir / "config.json")
    parser.add_argument(
        "--public-only",
        action="store_true",
        help="跳过本地配置和凭据，只扫描官方公开行情；适用于密钥轮换期间",
    )
    parser.add_argument("--once", action="store_true", help="只执行一轮扫描后退出")
    parser.add_argument("--preflight", action="store_true", help="只执行连通性、交易规则和账户只读检查")
    parser.add_argument(
        "--private-readonly",
        action="store_true",
        help="在 dry-run 下启用签名只读账户/持仓检查；不会下单",
    )
    parser.add_argument("--symbol", action="append", dest="symbols", help="覆盖交易对，可重复指定")
    return parser


def _override_symbols(config: AppConfig, symbols: list[str] | None) -> AppConfig:
    if not symbols:
        return config
    normalized = tuple(symbol.strip().upper() for symbol in symbols if symbol.strip())
    if not normalized:
        raise ConfigError("--symbol 不能为空")
    from dataclasses import replace

    return replace(config, symbols=normalized)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    project_dir = Path(__file__).resolve().parent.parent
    parser = _parser(project_dir)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config, public_only=args.public_only, project_dir=project_dir)
        config = _override_symbols(config, args.symbols)
        if args.private_readonly:
            if args.public_only:
                raise ConfigError("--private-readonly 不能与 --public-only 同时使用")
            from dataclasses import replace

            config = replace(config, enable_private_read_only=True)
            if not config.credentials_configured:
                raise ConfigError("--private-readonly 需要通过 BINANCE_API_KEY/BINANCE_API_SECRET 注入凭据")
        if not config.dry_run:
            if not config.credentials_configured:
                raise ConfigError("实盘模式必须提供 API key/secret")
            # ``--preflight`` performs read-only connectivity checks and must
            # remain usable without setting the mutation confirmation secret.
            if not args.preflight and not ExecutionPolicy(config.dry_run, config.allow_live_trading, config.environment).live_armed:
                raise ConfigError("实盘模式还需要环境变量 LIME_BINANCE_LIVE_CONFIRM=I_UNDERSTAND_LIVE_TRADING")
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    client = BinancePublicClient(
        config.base_url,
        timeout_seconds=config.request_timeout_seconds,
        max_retries=config.max_retries,
        backoff_seconds=config.retry_backoff_seconds,
    )
    audit_logger = AuditLogger(config.log_dir, sensitive_values=(config.api_key, config.api_secret))
    market_store = MarketDataStore(config.data_dir, sensitive_values=(config.api_key, config.api_secret))
    state_store = StateStore(config.state_file)
    use_private = (not args.public_only) and config.credentials_configured and (
        config.enable_private_read_only or not config.dry_run
    )
    private_client = None
    if use_private:
        private_client = BinanceSignedClient(
            config.api_key,
            config.api_secret,
            config.base_url,
            timeout_seconds=config.request_timeout_seconds,
            max_retries=config.max_retries,
            backoff_seconds=config.retry_backoff_seconds,
            recv_window_ms=config.recv_window_ms,
            time_sync_interval_seconds=config.server_time_sync_interval_seconds,
        )
    if args.preflight:
        checks: dict[str, object] = {"config": config.safe_summary(), "public": {}, "private": {"enabled": bool(private_client)}}
        try:
            exchange_info = client.get_exchange_info()
            universe = SymbolUniverse(config, state_store)
            resolution = universe.resolve(
                client,
                force_refresh=config.symbol_universe_mode == "ALL_USDT_PERPETUAL",
            )
            public_checks: dict[str, object] = {
                "serverTime": client.get_server_time(),
                "symbolRules": {
                    key: value.to_dict()
                    for key, value in parse_exchange_rules(
                        resolution.exchange_info or exchange_info,
                        config.symbols,
                    ).items()
                },
                "symbolUniverse": resolution.summary(
                    mode=config.symbol_universe_mode,
                    threshold=config.universe_quote_volume_min,
                    batch_size=config.universe_batch_size,
                ),
            }
            if resolution.errors:
                public_checks["error"] = "; ".join(resolution.errors)
            checks["public"] = {
                **public_checks,
            }
        except Exception as exc:
            checks["public"] = {"error": f"{exc.__class__.__name__}: {exc}"}
        if private_client:
            try:
                account = private_client.get_account()
                positions = normalize_positions(private_client.get_position_risk())
                open_orders = private_client.get_open_orders()
                open_algo_orders = private_client.get_open_algo_orders()
                checks["private"] = {
                    "enabled": True,
                    "accountResponse": "ok",
                    "positionCount": len(positions),
                    "totalWalletBalancePresent": "totalWalletBalance" in account,
                    "openOrderCount": len(open_orders),
                    "openAlgoOrderCount": len(open_algo_orders),
                }
            except Exception as exc:
                checks["private"] = {"enabled": True, "error": f"{exc.__class__.__name__}: {exc}"}
        print(json.dumps(checks, ensure_ascii=False, indent=2))
        return 0 if "error" not in checks.get("public", {}) and "error" not in checks.get("private", {}) else 1
    if use_private or (not args.public_only and not config.dry_run):
        runner = AutonomousRunner(
            config,
            client,
            private_client,
            audit_logger,
            market_store,
            state_store,
            health_file=HealthFile(config.state_file.parent / "health.json"),
            alerts=AlertSink(config.log_dir, sensitive_values=(config.api_key, config.api_secret)),
            lock=InstanceLock(config.state_file.parent / "runner.lock"),
        )
    else:
        runner = DryRunRunner(config, client, audit_logger, market_store, state_store)
    try:
        if args.once:
            if isinstance(runner, AutonomousRunner) and runner.lock:
                with runner.lock:
                    result = runner.run_once()
            else:
                result = runner.run_once()
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(json.dumps({"status": "started", "config": config.safe_summary()}, ensure_ascii=False))
            runner.run_forever()
    except KeyboardInterrupt:
        print("已停止 dry-run 循环")
    except Exception as exc:
        print(f"运行失败：{exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 1
    return 0
