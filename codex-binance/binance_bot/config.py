"""Configuration loading with strict validation and safe defaults.

The live trading path is implemented behind independent gates, but missing or
malformed configuration must never be interpreted as permission to trade.  The
explicit ``public_only`` mode is the only mode that bypasses the local config
file and it can only collect public market data.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse


class ConfigError(ValueError):
    """Raised when configuration cannot be safely used."""


SUPPORTED_INTERVALS = frozenset(
    {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"}
)
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,32}$")


def _value(data: Mapping[str, Any], key: str, *aliases: str, default: Any = None) -> Any:
    for name in (key, *aliases):
        if name in data:
            return data[name]
    return default


def _string(data: Mapping[str, Any], key: str, *aliases: str, default: str = "") -> str:
    value = _value(data, key, *aliases, default=default)
    if not isinstance(value, str):
        raise ConfigError(f"配置项 {key} 必须是字符串")
    return value.strip()


def _bool(data: Mapping[str, Any], key: str, *aliases: str, default: bool) -> bool:
    value = _value(data, key, *aliases, default=default)
    if not isinstance(value, bool):
        raise ConfigError(f"配置项 {key} 必须是 JSON boolean，不接受字符串")
    return value


def _int(data: Mapping[str, Any], key: str, *aliases: str, default: int, minimum: int, maximum: int) -> int:
    value = _value(data, key, *aliases, default=default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"配置项 {key} 必须是整数")
    if not minimum <= value <= maximum:
        raise ConfigError(f"配置项 {key} 必须在 {minimum}..{maximum} 范围内")
    return value


def _float(
    data: Mapping[str, Any],
    key: str,
    *aliases: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    value = _value(data, key, *aliases, default=default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"配置项 {key} 必须是数字")
    result = float(value)
    if not minimum <= result <= maximum:
        raise ConfigError(f"配置项 {key} 必须在 {minimum}..{maximum} 范围内")
    return result


def _strings(data: Mapping[str, Any], key: str, *, default: Sequence[str], upper: bool = False) -> tuple[str, ...]:
    value = _value(data, key, default=list(default))
    if not isinstance(value, (list, tuple)) or not value:
        raise ConfigError(f"配置项 {key} 必须是非空数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"配置项 {key} 中的每一项都必须是非空字符串")
        result.append(item.strip().upper() if upper else item.strip())
    return tuple(dict.fromkeys(result))


@dataclass(frozen=True)
class AppConfig:
    config_path: Path
    project_dir: Path
    api_key: str
    api_secret: str
    credentials_source: str
    environment: str
    base_url: str
    dry_run: bool
    allow_live_trading: bool
    symbols: tuple[str, ...]
    symbol_universe_mode: str
    universe_quote_volume_min: float
    universe_refresh_seconds: int
    universe_batch_size: int
    market_data_workers: int
    intervals: tuple[str, ...]
    kline_limit: int
    request_timeout_seconds: float
    max_data_age_seconds: int
    max_retries: int
    retry_backoff_seconds: float
    loop_interval_seconds: int
    leverage: int
    max_concurrent_positions: int
    # Reference number of simultaneously executable signals used to scale the
    # per-order budget.  Fewer opportunities can use a larger order (up to the
    # configured ceiling); many opportunities share the cycle budget.
    signal_count_reference: int
    signal_count_min_scale: float
    max_loss_per_trade_pct: float
    margin_ratio_only_sizing: bool
    margin_only_cycle_use_pct: float
    min_entry_notional: float
    max_entry_notional: float
    min_signal_strength: float
    margin_ratio_open_cutoff_pct: float
    margin_ratio_resume_pct: float
    recv_window_ms: int
    server_time_sync_interval_seconds: int
    enable_private_read_only: bool
    position_mode: str
    collect_extended_public_data: bool
    atr_breakout_enabled: bool
    atr_breakout_interval: str
    atr_breakout_multiplier: float
    atr_breakout_short_period: int
    atr_breakout_long_period: int
    atr_breakout_filter_ratio: float
    stop_loss_pct: float
    take_profit_pct: float
    adaptive_stops_enabled: bool
    adaptive_stop_interval: str
    atr_period: int
    atr_stop_multiplier: float
    risk_reward_ratio: float
    max_adaptive_stop_loss_pct: float
    max_adaptive_take_profit_pct: float
    trailing_stop_pct: float
    max_position_age_seconds: int
    enable_take_profit_order: bool
    enable_trailing_stop_order: bool
    trailing_callback_rate_pct: float
    max_notional_pct: float
    max_drawdown_pct: float
    daily_return_target_pct: float
    continuous_learning_enabled: bool
    learning_atr_tuning_enabled: bool
    learning_atr_min_samples: int
    learning_min_samples: int
    learning_window_cycles: int
    learning_max_threshold_add: float
    learning_min_allocation_scale: float
    consecutive_failure_threshold: int
    safe_mode_recovery_cycles: int
    state_file: Path
    log_dir: Path
    data_dir: Path
    enable_internal_endpoints: bool

    @property
    def credentials_configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    @property
    def private_api_enabled(self) -> bool:
        return self.credentials_configured and not self.dry_run and self.allow_live_trading

    def safe_summary(self) -> dict[str, Any]:
        """Return a summary that intentionally excludes all credential values."""

        return {
            "configPath": str(self.config_path),
            "environment": self.environment,
            "baseUrl": self.base_url,
            "dryRun": self.dry_run,
            "allowLiveTrading": self.allow_live_trading,
            "credentialsConfigured": self.credentials_configured,
            "credentialsSource": self.credentials_source,
            "symbols": list(self.symbols),
            "symbolUniverseMode": self.symbol_universe_mode,
            "universeQuoteVolumeMin": self.universe_quote_volume_min,
            "universeRefreshSeconds": self.universe_refresh_seconds,
            "universeBatchSize": self.universe_batch_size,
            "marketDataWorkers": self.market_data_workers,
            "intervals": list(self.intervals),
            "klineLimit": self.kline_limit,
            "maxDataAgeSeconds": self.max_data_age_seconds,
            "loopIntervalSeconds": self.loop_interval_seconds,
            "leverage": self.leverage,
            "maxConcurrentPositions": self.max_concurrent_positions,
            "signalCountReference": self.signal_count_reference,
            "signalCountMinScale": self.signal_count_min_scale,
            "marginRatioOnlySizing": self.margin_ratio_only_sizing,
            "marginOnlyCycleUsePct": self.margin_only_cycle_use_pct,
            "minEntryNotional": self.min_entry_notional,
            "maxEntryNotional": self.max_entry_notional,
            "minSignalStrength": self.min_signal_strength,
            "marginRatioOpenCutoffPct": self.margin_ratio_open_cutoff_pct,
            "marginRatioResumePct": self.margin_ratio_resume_pct,
            "recvWindowMs": self.recv_window_ms,
            "serverTimeSyncIntervalSeconds": self.server_time_sync_interval_seconds,
            "enablePrivateReadOnly": self.enable_private_read_only,
            "positionMode": self.position_mode,
            "collectExtendedPublicData": self.collect_extended_public_data,
            "atrBreakoutEnabled": self.atr_breakout_enabled,
            "atrBreakoutInterval": self.atr_breakout_interval,
            "atrBreakoutMultiplier": self.atr_breakout_multiplier,
            "atrBreakoutShortPeriod": self.atr_breakout_short_period,
            "atrBreakoutLongPeriod": self.atr_breakout_long_period,
            "atrBreakoutFilterRatio": self.atr_breakout_filter_ratio,
            "stopLossPct": self.stop_loss_pct,
            "takeProfitPct": self.take_profit_pct,
            "adaptiveStopsEnabled": self.adaptive_stops_enabled,
            "adaptiveStopInterval": self.adaptive_stop_interval,
            "atrPeriod": self.atr_period,
            "atrStopMultiplier": self.atr_stop_multiplier,
            "riskRewardRatio": self.risk_reward_ratio,
            "maxAdaptiveStopLossPct": self.max_adaptive_stop_loss_pct,
            "maxAdaptiveTakeProfitPct": self.max_adaptive_take_profit_pct,
            "trailingStopPct": self.trailing_stop_pct,
            "maxPositionAgeSeconds": self.max_position_age_seconds,
            "enableTakeProfitOrder": self.enable_take_profit_order,
            "enableTrailingStopOrder": self.enable_trailing_stop_order,
            "trailingCallbackRatePct": self.trailing_callback_rate_pct,
            "maxNotionalPct": self.max_notional_pct,
            "maxDrawdownPct": self.max_drawdown_pct,
            "dailyReturnTargetPct": self.daily_return_target_pct,
            "continuousLearningEnabled": self.continuous_learning_enabled,
            "learningAtrTuningEnabled": self.learning_atr_tuning_enabled,
            "learningAtrMinSamples": self.learning_atr_min_samples,
            "learningMinSamples": self.learning_min_samples,
            "learningWindowCycles": self.learning_window_cycles,
            "learningMaxThresholdAdd": self.learning_max_threshold_add,
            "learningMinAllocationScale": self.learning_min_allocation_scale,
            "safeModeRecoveryCycles": self.safe_mode_recovery_cycles,
            "enableInternalEndpoints": self.enable_internal_endpoints,
        }


def _resolve_path(project_dir: Path, configured: str, default: str) -> Path:
    value = configured or default
    path = Path(value)
    return path if path.is_absolute() else project_dir / path


def config_from_mapping(
    data: Mapping[str, Any],
    *,
    config_path: Path,
    project_dir: Path,
    public_only: bool = False,
) -> AppConfig:
    if not isinstance(data, Mapping):
        raise ConfigError("配置根节点必须是 JSON 对象")

    file_api_key = _string(data, "apiKey", "api_key")
    file_api_secret = _string(data, "secretKey", "api_secret")
    env_api_key = os.environ.get("BINANCE_API_KEY", "").strip()
    env_api_secret = os.environ.get("BINANCE_API_SECRET", "").strip()
    if public_only:
        # Public-only mode is intentionally independent of both the local
        # credential file and ambient environment variables.
        file_api_key = file_api_secret = env_api_key = env_api_secret = ""
    if bool(env_api_key) != bool(env_api_secret):
        raise ConfigError("BINANCE_API_KEY 与 BINANCE_API_SECRET 必须同时提供")
    if bool(file_api_key) != bool(file_api_secret):
        raise ConfigError("配置文件中的 apiKey/secretKey 必须同时提供")
    if env_api_key and env_api_secret:
        api_key, api_secret, credentials_source = env_api_key, env_api_secret, "environment"
    else:
        api_key, api_secret, credentials_source = file_api_key, file_api_secret, "file" if file_api_key and file_api_secret else "none"
    environment = _string(data, "environment", default="mainnet").lower()
    if environment not in {"mainnet", "testnet"}:
        raise ConfigError("environment 只能是 mainnet 或 testnet")

    default_base = "https://fapi.binance.com" if environment == "mainnet" else "https://demo-fapi.binance.com"
    base_url = _string(data, "baseUrl", "base_url", default=default_base).rstrip("/")
    if not base_url.startswith("https://"):
        raise ConfigError("baseUrl 必须使用 HTTPS")
    parsed_base = urlparse(base_url)
    allowed_hosts = (
        {"fapi.binance.com"}
        if environment == "mainnet"
        else {"demo-fapi.binance.com", "testnet.binancefuture.com"}
    )
    if (
        parsed_base.scheme != "https"
        or parsed_base.hostname not in allowed_hosts
        or parsed_base.username
        or parsed_base.password
        or parsed_base.query
        or parsed_base.fragment
        or parsed_base.path not in {"", "/"}
    ):
        raise ConfigError("baseUrl 必须是受支持的 Binance Futures HTTPS 主机")

    dry_run = _bool(data, "dryRun", "dry_run", default=True)
    allow_live = _bool(data, "allowLiveTrading", "allow_live_trading", default=False)
    symbols = _strings(data, "symbols", default=("BTCUSDT",), upper=True)
    for symbol in symbols:
        if not SYMBOL_RE.fullmatch(symbol):
            raise ConfigError(f"交易对格式无效: {symbol}")

    symbol_universe_mode = _string(
        data,
        "symbolUniverseMode",
        "symbol_universe_mode",
        default="CONFIGURED",
    ).upper()
    if symbol_universe_mode not in {"CONFIGURED", "ALL_USDT_PERPETUAL"}:
        raise ConfigError("symbolUniverseMode 只能是 CONFIGURED 或 ALL_USDT_PERPETUAL")
    universe_quote_volume_min = _float(
        data,
        "universeQuoteVolumeMin",
        "universe_quote_volume_min",
        default=10_000_000.0,
        minimum=0.0,
        maximum=1_000_000_000_000.0,
    )
    universe_refresh_seconds = _int(
        data,
        "universeRefreshSeconds",
        "universe_refresh_seconds",
        default=900,
        minimum=60,
        maximum=86400,
    )
    universe_batch_size = _int(
        data,
        "universeBatchSize",
        "universe_batch_size",
        default=20,
        minimum=1,
        maximum=500,
    )
    market_data_workers = _int(
        data,
        "marketDataWorkers",
        "market_data_workers",
        default=8,
        minimum=1,
        maximum=20,
    )

    intervals = _strings(data, "intervals", default=("1m", "5m", "15m", "1h"))
    unsupported = sorted(set(intervals) - SUPPORTED_INTERVALS)
    if unsupported:
        raise ConfigError(f"不支持的 K 线周期: {', '.join(unsupported)}")

    kline_limit = _int(data, "klineLimit", "kline_limit", default=100, minimum=20, maximum=1500)
    timeout = _float(
        data,
        "requestTimeoutSeconds",
        "request_timeout_seconds",
        default=10.0,
        minimum=1.0,
        maximum=60.0,
    )
    max_data_age = _int(
        data,
        "maxDataAgeSeconds",
        "max_data_age_seconds",
        default=180,
        minimum=10,
        maximum=3600,
    )
    retries = _int(data, "maxRetries", "max_retries", default=2, minimum=0, maximum=5)
    backoff = _float(
        data,
        "retryBackoffSeconds",
        "retry_backoff_seconds",
        default=0.5,
        minimum=0.0,
        maximum=10.0,
    )
    loop_interval = _int(
        data,
        "loopIntervalSeconds",
        "loop_interval_seconds",
        default=60,
        minimum=5,
        maximum=86400,
    )
    leverage = _int(data, "leverage", default=10, minimum=1, maximum=125)
    max_positions = _int(
        data,
        "maxConcurrentPositions",
        "max_concurrent_positions",
        # ``0`` means no arbitrary count cap; margin and exchange controls
        # remain mandatory in the risk engine.
        default=0,
        minimum=0,
        maximum=1000,
    )
    signal_count_reference = _int(
        data,
        "signalCountReference",
        "signal_count_reference",
        default=2,
        minimum=1,
        maximum=1000,
    )
    signal_count_min_scale = _float(
        data,
        "signalCountMinScale",
        "signal_count_min_scale",
        default=0.1,
        minimum=0.1,
        maximum=1.0,
    )
    max_loss = _float(
        data,
        "maxLossPerTradePct",
        "max_loss_per_trade_pct",
        default=0.005,
        minimum=0.000001,
        maximum=1.0,
    )
    margin_ratio_only_sizing = _bool(
        data,
        "marginRatioOnlySizing",
        "margin_ratio_only_sizing",
        default=False,
    )
    margin_only_cycle_use_pct = _float(
        data,
        "marginOnlyCycleUsePct",
        "margin_only_cycle_use_pct",
        default=0.2,
        minimum=0.05,
        maximum=1.0,
    )
    min_entry_notional = _float(
        data,
        "minEntryNotional",
        "min_entry_notional",
        default=30.0,
        minimum=0.0,
        maximum=1_000_000.0,
    )
    max_entry_notional = _float(
        data,
        "maxEntryNotional",
        "max_entry_notional",
        default=60.0,
        minimum=0.0,
        maximum=1_000_000.0,
    )
    if max_entry_notional < min_entry_notional:
        raise ConfigError("maxEntryNotional 必须大于或等于 minEntryNotional")
    min_signal_strength = _float(
        data,
        "minSignalStrength",
        "min_signal_strength",
        default=0.5,
        minimum=0.0,
        maximum=1.0,
    )
    margin_cutoff = _float(
        data,
        "marginRatioOpenCutoffPct",
        "margin_ratio_open_cutoff_pct",
        default=18.0,
        minimum=0.1,
        maximum=100.0,
    )
    margin_resume = _float(
        data,
        "marginRatioResumePct",
        "margin_ratio_resume_pct",
        default=max(0.1, min(15.0, margin_cutoff * 0.85)),
        minimum=0.1,
        maximum=100.0,
    )
    if margin_resume > margin_cutoff:
        raise ConfigError("marginRatioResumePct 不能高于 marginRatioOpenCutoffPct")
    recv_window = _int(
        data,
        "recvWindowMs",
        "recv_window_ms",
        default=5000,
        minimum=1000,
        maximum=60000,
    )
    time_sync_interval = _int(
        data,
        "serverTimeSyncIntervalSeconds",
        "server_time_sync_interval_seconds",
        default=300,
        minimum=10,
        maximum=86400,
    )
    enable_private_read_only = _bool(
        data,
        "enablePrivateReadOnly",
        "enable_private_read_only",
        default=False,
    )
    collect_extended_public_data = _bool(
        data,
        "collectExtendedPublicData",
        "collect_extended_public_data",
        default=True,
    )
    atr_breakout_enabled = _bool(
        data,
        "atrBreakoutEnabled",
        "atr_breakout_enabled",
        default=False,
    )
    atr_breakout_interval = _string(
        data,
        "atrBreakoutInterval",
        "atr_breakout_interval",
        default="15m",
    ).lower()
    if atr_breakout_interval not in intervals:
        raise ConfigError("atrBreakoutInterval 必须包含在 intervals 中")
    atr_breakout_multiplier = _float(
        data,
        "atrBreakoutMultiplier",
        "atr_breakout_multiplier",
        default=2.5,
        minimum=0.25,
        maximum=10.0,
    )
    atr_breakout_short_period = _int(
        data,
        "atrBreakoutShortPeriod",
        "atr_breakout_short_period",
        default=20,
        minimum=5,
        maximum=200,
    )
    atr_breakout_long_period = _int(
        data,
        "atrBreakoutLongPeriod",
        "atr_breakout_long_period",
        default=50,
        minimum=atr_breakout_short_period + 1,
        maximum=500,
    )
    atr_breakout_filter_ratio = _float(
        data,
        "atrBreakoutFilterRatio",
        "atr_breakout_filter_ratio",
        default=1.0,
        minimum=0.5,
        maximum=1.5,
    )
    position_mode = _string(data, "positionMode", "position_mode", default="AUTO").upper()
    if position_mode not in {"AUTO", "ONE_WAY", "HEDGE"}:
        raise ConfigError("positionMode 只能是 AUTO、ONE_WAY 或 HEDGE")
    stop_loss_pct = _float(
        data,
        "stopLossPct",
        "stop_loss_pct",
        default=0.01,
        minimum=0.0001,
        maximum=0.5,
    )
    take_profit_pct = _float(
        data,
        "takeProfitPct",
        "take_profit_pct",
        default=0.02,
        minimum=0.0001,
        maximum=2.0,
    )
    adaptive_stops_enabled = _bool(
        data,
        "adaptiveStopsEnabled",
        "adaptive_stops_enabled",
        default=True,
    )
    adaptive_stop_interval = _string(
        data,
        "adaptiveStopInterval",
        "adaptive_stop_interval",
        default="15m",
    ).lower()
    if adaptive_stop_interval not in intervals:
        raise ConfigError("adaptiveStopInterval 必须包含在 intervals 中")
    atr_period = _int(
        data,
        "atrPeriod",
        "atr_period",
        default=14,
        minimum=5,
        maximum=100,
    )
    atr_stop_multiplier = _float(
        data,
        "atrStopMultiplier",
        "atr_stop_multiplier",
        default=1.5,
        minimum=0.25,
        maximum=10.0,
    )
    risk_reward_ratio = _float(
        data,
        "riskRewardRatio",
        "risk_reward_ratio",
        default=2.0,
        minimum=1.0,
        maximum=10.0,
    )
    max_adaptive_stop_loss_pct = _float(
        data,
        "maxAdaptiveStopLossPct",
        "max_adaptive_stop_loss_pct",
        default=max(0.05, stop_loss_pct),
        minimum=stop_loss_pct,
        maximum=0.5,
    )
    max_adaptive_take_profit_pct = _float(
        data,
        "maxAdaptiveTakeProfitPct",
        "max_adaptive_take_profit_pct",
        default=max(0.2, take_profit_pct),
        minimum=take_profit_pct,
        maximum=2.0,
    )
    trailing_stop_pct = _float(
        data,
        "trailingStopPct",
        "trailing_stop_pct",
        default=0.01,
        minimum=0.0001,
        maximum=0.5,
    )
    max_position_age_seconds = _int(
        data,
        "maxPositionAgeSeconds",
        "max_position_age_seconds",
        default=0,
        minimum=0,
        maximum=7 * 24 * 60 * 60,
    )
    enable_take_profit = _bool(
        data,
        "enableTakeProfitOrder",
        "enable_take_profit_order",
        default=True,
    )
    enable_trailing_stop = _bool(
        data,
        "enableTrailingStopOrder",
        "enable_trailing_stop_order",
        default=False,
    )
    trailing_callback_rate = _float(
        data,
        "trailingCallbackRatePct",
        "trailing_callback_rate_pct",
        default=1.0,
        minimum=0.1,
        maximum=5.0,
    )
    max_notional_pct = _float(
        data,
        "maxNotionalPct",
        "max_notional_pct",
        default=0.2,
        minimum=0.0001,
        maximum=1.0,
    )
    max_drawdown_pct = _float(
        data,
        "maxDrawdownPct",
        "max_drawdown_pct",
        default=0.1,
        minimum=0.0001,
        maximum=1.0,
    )
    daily_return_target_pct = _float(
        data,
        "dailyReturnTargetPct",
        "daily_return_target_pct",
        default=1.0,
        minimum=0.0,
        maximum=10.0,
    )
    continuous_learning_enabled = _bool(
        data,
        "continuousLearningEnabled",
        "continuous_learning_enabled",
        default=True,
    )
    learning_atr_tuning_enabled = _bool(
        data,
        "learningAtrTuningEnabled",
        "learning_atr_tuning_enabled",
        default=True,
    )
    learning_atr_min_samples = _int(
        data,
        "learningAtrMinSamples",
        "learning_atr_min_samples",
        default=6,
        minimum=3,
        maximum=1000,
    )
    learning_min_samples = _int(
        data,
        "learningMinSamples",
        "learning_min_samples",
        default=8,
        minimum=3,
        maximum=1000,
    )
    learning_window_cycles = _int(
        data,
        "learningWindowCycles",
        "learning_window_cycles",
        default=100,
        minimum=20,
        maximum=5000,
    )
    learning_max_threshold_add = _float(
        data,
        "learningMaxThresholdAdd",
        "learning_max_threshold_add",
        default=0.1,
        minimum=0.0,
        maximum=0.3,
    )
    learning_min_allocation_scale = _float(
        data,
        "learningMinAllocationScale",
        "learning_min_allocation_scale",
        default=0.25,
        minimum=0.1,
        maximum=1.0,
    )
    failure_threshold = _int(
        data,
        "consecutiveFailureThreshold",
        "consecutive_failure_threshold",
        default=3,
        minimum=1,
        maximum=100,
    )
    safe_mode_recovery_cycles = _int(
        data,
        "safeModeRecoveryCycles",
        "safe_mode_recovery_cycles",
        default=3,
        minimum=1,
        maximum=100,
    )

    if not public_only and not dry_run:
        if not allow_live:
            raise ConfigError("当前配置请求实盘但 allowLiveTrading 未显式开启")
        if credentials_source != "environment":
            raise ConfigError("实盘密钥必须通过 BINANCE_API_KEY/BINANCE_API_SECRET 环境变量注入；禁止直接使用配置文件密钥")

    return AppConfig(
        config_path=config_path,
        project_dir=project_dir,
        api_key=api_key,
        api_secret=api_secret,
        credentials_source=credentials_source,
        environment=environment,
        base_url=base_url,
        dry_run=dry_run,
        allow_live_trading=allow_live,
        symbols=symbols,
        symbol_universe_mode=symbol_universe_mode,
        universe_quote_volume_min=universe_quote_volume_min,
        universe_refresh_seconds=universe_refresh_seconds,
        universe_batch_size=universe_batch_size,
        market_data_workers=market_data_workers,
        intervals=intervals,
        kline_limit=kline_limit,
        request_timeout_seconds=timeout,
        max_data_age_seconds=max_data_age,
        max_retries=retries,
        retry_backoff_seconds=backoff,
        loop_interval_seconds=loop_interval,
        leverage=leverage,
        max_concurrent_positions=max_positions,
        signal_count_reference=signal_count_reference,
        signal_count_min_scale=signal_count_min_scale,
        max_loss_per_trade_pct=max_loss,
        margin_ratio_only_sizing=margin_ratio_only_sizing,
        margin_only_cycle_use_pct=margin_only_cycle_use_pct,
        min_entry_notional=min_entry_notional,
        max_entry_notional=max_entry_notional,
        min_signal_strength=min_signal_strength,
        margin_ratio_open_cutoff_pct=margin_cutoff,
        margin_ratio_resume_pct=margin_resume,
        recv_window_ms=recv_window,
        server_time_sync_interval_seconds=time_sync_interval,
        enable_private_read_only=enable_private_read_only,
        position_mode=position_mode,
        collect_extended_public_data=collect_extended_public_data,
        atr_breakout_enabled=atr_breakout_enabled,
        atr_breakout_interval=atr_breakout_interval,
        atr_breakout_multiplier=atr_breakout_multiplier,
        atr_breakout_short_period=atr_breakout_short_period,
        atr_breakout_long_period=atr_breakout_long_period,
        atr_breakout_filter_ratio=atr_breakout_filter_ratio,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
        adaptive_stops_enabled=adaptive_stops_enabled,
        adaptive_stop_interval=adaptive_stop_interval,
        atr_period=atr_period,
        atr_stop_multiplier=atr_stop_multiplier,
        risk_reward_ratio=risk_reward_ratio,
        max_adaptive_stop_loss_pct=max_adaptive_stop_loss_pct,
        max_adaptive_take_profit_pct=max_adaptive_take_profit_pct,
        trailing_stop_pct=trailing_stop_pct,
        max_position_age_seconds=max_position_age_seconds,
        enable_take_profit_order=enable_take_profit,
        enable_trailing_stop_order=enable_trailing_stop,
        trailing_callback_rate_pct=trailing_callback_rate,
        max_notional_pct=max_notional_pct,
        max_drawdown_pct=max_drawdown_pct,
        daily_return_target_pct=daily_return_target_pct,
        continuous_learning_enabled=continuous_learning_enabled,
        learning_atr_tuning_enabled=learning_atr_tuning_enabled,
        learning_atr_min_samples=learning_atr_min_samples,
        learning_min_samples=learning_min_samples,
        learning_window_cycles=learning_window_cycles,
        learning_max_threshold_add=learning_max_threshold_add,
        learning_min_allocation_scale=learning_min_allocation_scale,
        consecutive_failure_threshold=failure_threshold,
        safe_mode_recovery_cycles=safe_mode_recovery_cycles,
        state_file=_resolve_path(project_dir, _string(data, "stateFile", "state_file"), "state/positions.json"),
        log_dir=_resolve_path(project_dir, _string(data, "logDir", "log_dir"), "logs"),
        data_dir=_resolve_path(project_dir, _string(data, "dataDir", "data_dir"), "data"),
        enable_internal_endpoints=_bool(
            data,
            "enableInternalEndpoints",
            "enable_internal_endpoints",
            default=False,
        ),
    )


def load_config(path: Path | None = None, *, public_only: bool = False, project_dir: Path | None = None) -> AppConfig:
    """Load and validate config without ever printing its contents.

    ``public_only=True`` intentionally skips reading the configured file.  It
    is useful for a public-data signal scan when the local credential file is
    malformed or awaiting rotation.
    """

    package_dir = Path(__file__).resolve().parent.parent
    root = (project_dir or package_dir).resolve()
    config_path = (path or root / "config.json").resolve()
    if public_only:
        return config_from_mapping({}, config_path=config_path, project_dir=root, public_only=True)

    if not config_path.exists():
        raise ConfigError(f"配置文件不存在: {config_path}")
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是严格 JSON（第 {exc.lineno} 行）：请移除尾随逗号或其它语法错误") from None
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件: {config_path} ({exc.__class__.__name__})") from None
    return config_from_mapping(raw, config_path=config_path, project_dir=config_path.parent, public_only=False)
