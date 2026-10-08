"""Recoverable autonomous cycle with private reconciliation and guarded execution."""

from __future__ import annotations

import gzip
import json
import math
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .account import AccountSnapshot, ReconciliationResult, reconcile_positions
from .auth_client import BinanceAPIError, BinanceSignedClient
from .client import BinancePublicClient, PublicMarketData
from .config import AppConfig, ConfigError, load_config
from .exchange_rules import SymbolRules, parse_exchange_rules
from .execution import ExecutionPolicy, OrderExecutor, OrderIntent
from .indicators import atr_breakout_signal, baseline_signal
from .learning import LearningPolicy, OnlineLearner
from .ops import AlertSink, HealthFile, InstanceLock, bounded_sleep
from .risk import RiskDecision, RiskEngine, _adaptive_exit_distances
from .runner import FailureTracker, _float_field, _normalize_snapshot, fetch_market_data_batch
from .storage import AuditLogger, MarketDataStore, StateStore
from .review import summarize_cycles
from .universe import SymbolUniverse, UniverseResolution


# These are deterministic per-order exchange rejections.  They do not mean
# the account, process, or existing protections are unsafe; the candidate is
# simply skipped and the next symbol/cycle remains eligible.  Unknown or
# ambiguous mutation errors still enter the normal fail-closed path.
_EXPECTED_ENTRY_REJECTION_CODES = frozenset({-2019, -2027, -4164})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _first_logged_daily_equity(log_dir: Any, day: str) -> tuple[float, str] | None:
    """Find the earliest valid equity snapshot for a UTC day.

    The live file is normally ``cycles-<UTC day>.jsonl``.  The gzip fallback
    makes the lookup resilient to a completed-day compaction or a process that
    was restarted just after rollover.  This runs only while a daily baseline
    is missing or being migrated, never on every cycle.
    """

    if log_dir is None:
        return None
    candidates = [
        log_dir / f"cycles-{day}.jsonl",
        log_dir / f"cycles-{day}.jsonl.gz",
    ]
    earliest: tuple[str, float] | None = None
    for path in candidates:
        try:
            opener = gzip.open if str(path).endswith(".gz") else open
            with opener(path, "rb") as handle:
                for raw in handle:
                    try:
                        record = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    timestamp = str(record.get("finishedAt") or record.get("startedAt") or "")
                    if not timestamp.startswith(day):
                        continue
                    account = record.get("account")
                    if not isinstance(account, dict):
                        continue
                    try:
                        equity = float(account.get("equity"))
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(equity) or equity <= 0.0:
                        continue
                    if earliest is None or timestamp < earliest[0]:
                        earliest = (timestamp, equity)
        except (OSError, EOFError):
            continue
    if earliest is None:
        return None
    return earliest[1], earliest[0]


def _daily_equity_tracking(
    state: dict[str, Any],
    account: AccountSnapshot | None,
    *,
    started: str,
    log_dir: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Track a UTC-day equity baseline for reporting only.

    The baseline is captured from the first valid account snapshot observed
    during a UTC day and persisted across restarts.  This is deliberately an
    observability metric: it never participates in the entry gate, sizing, or
    the user's explicitly removed daily-loss circuit breaker.
    """

    day = str(started)[:10]
    previous = state.get("dailyEquity")
    previous = dict(previous) if isinstance(previous, dict) else {}
    try:
        equity = float(account.equity) if account is not None else None
    except (TypeError, ValueError):
        equity = None
    if equity is None or not math.isfinite(equity) or equity <= 0.0:
        metrics = {
            "utcDay": day,
            "startEquity": previous.get("startEquity"),
            "currentEquity": None,
            "returnPct": None,
            "baselineCapturedAt": previous.get("baselineCapturedAt"),
            "baselineSource": previous.get("baselineSource"),
            "basis": "equity_snapshot",
        }
        return previous, metrics

    baseline = None
    captured_at = None
    baseline_source = None
    if previous.get("utcDay") == day:
        try:
            candidate = float(previous.get("startEquity"))
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None and math.isfinite(candidate) and candidate > 0.0:
            baseline = candidate
            captured_at = previous.get("baselineCapturedAt")
            baseline_source = previous.get("baselineSource")
    if baseline is not None and baseline_source != "audit_log" and log_dir is not None:
        logged = _first_logged_daily_equity(log_dir, day)
        if logged is not None:
            baseline, captured_at = logged[0], logged[1]
            baseline_source = "audit_log"
    if baseline is None:
        baseline = equity
        captured_at = started
        baseline_source = "first_observed_cycle"
    tracked = {
        "utcDay": day,
        "startEquity": baseline,
        "baselineCapturedAt": captured_at,
        "baselineSource": baseline_source,
    }
    metrics = {
        **tracked,
        "currentEquity": equity,
        "returnPct": (equity / baseline - 1.0) * 100.0,
        "baselineSource": baseline_source,
        "basis": "equity_snapshot",
    }
    return tracked, metrics


def _day_start_ms() -> int:
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)


def _signal_count_scale(signal_count: int, *, reference: int, minimum: float) -> float:
    """Convert the number of executable opportunities into a bounded share.

    One or two high-quality opportunities may use the full per-order budget;
    a crowded signal set receives a smaller share so the strongest candidates
    are tried first without allowing the cycle to reserve the whole account
    on every symbol.  The risk engine still enforces the configured minimum
    notional, loss ceiling, margin latch, and exchange filters.
    """

    try:
        count = int(signal_count)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return 0.0
    try:
        reference_value = max(1, int(reference))
    except (TypeError, ValueError):
        reference_value = 1
    try:
        minimum_value = float(minimum)
    except (TypeError, ValueError):
        minimum_value = 0.1
    if not math.isfinite(minimum_value):
        minimum_value = 0.1
    minimum_value = min(1.0, max(0.1, minimum_value))
    return min(1.0, max(minimum_value, reference_value / count))


def _order_bool(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"1", "true", "yes"}


def _order_status(order: dict[str, Any]) -> str:
    return str(order.get("algoStatus") or order.get("status") or "").strip().upper()


def _order_type(order: dict[str, Any]) -> str:
    return str(order.get("orderType") or order.get("type") or "").strip().upper()


def _decimal_order_price(order: dict[str, Any]) -> Decimal | None:
    raw = order.get("triggerPrice")
    if raw in (None, ""):
        raw = order.get("stopPrice")
    try:
        value = Decimal(str(raw))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return value if value.is_finite() and value > 0 else None


def _snapshot_mark_price(snapshot: Any) -> tuple[float | None, str | None]:
    """Return the freshest usable mark/last price from a public snapshot."""

    if snapshot is None:
        return None, None
    premium = getattr(snapshot, "premium", None)
    if isinstance(premium, dict):
        value = _float_field(premium, "markPrice")
        if value is not None and math.isfinite(value) and value > 0:
            return value, "premium.markPrice"
    ticker = getattr(snapshot, "ticker", None)
    if isinstance(ticker, dict):
        value = _float_field(ticker, "lastPrice")
        if value is not None and math.isfinite(value) and value > 0:
            return value, "ticker.lastPrice"
    indicators = getattr(snapshot, "indicators", None)
    if isinstance(indicators, dict):
        for interval in ("1m", "5m", "15m", "1h"):
            item = indicators.get(interval)
            if not isinstance(item, dict):
                continue
            value = _float_field(item, "lastClose")
            if value is not None and math.isfinite(value) and value > 0:
                return value, f"indicators.{interval}.lastClose"
    return None, None


def _mark_to_market_profit(position: Any, mark_price: float) -> float | None:
    """Revalue a position at a just-collected public mark price."""

    try:
        quantity = abs(float(position.position_amt))
        entry_price = float(position.entry_price)
    except (AttributeError, TypeError, ValueError):
        return None
    if not math.isfinite(quantity) or not math.isfinite(entry_price) or quantity <= 0 or entry_price <= 0:
        return None
    direction = str(getattr(position, "direction", "")).upper()
    if direction == "LONG":
        return (mark_price - entry_price) * quantity
    if direction == "SHORT":
        return (entry_price - mark_price) * quantity
    return None


def _profit_lock_floor(
    position: Any,
    snapshot: Any,
    *,
    base_floor: float,
) -> tuple[float, float | None]:
    """Add a bounded fee/latency cushion to a mark-price profit lock.

    A market close can move by a meaningful fraction of a small altcoin's
    one-minute ATR while the request is in flight.  The cushion is deliberately
    bounded and only delays an optional profit-lock; exchange-side STOP/TP and
    trailing protections remain active.
    """

    notional = abs(float(getattr(position, "notional", 0.0) or 0.0))
    indicators = getattr(snapshot, "indicators", None) if snapshot is not None else None
    atr_pct: float | None = None
    if isinstance(indicators, dict):
        for interval in ("1m", "5m", "15m", "1h"):
            item = indicators.get(interval)
            if not isinstance(item, dict):
                continue
            candidate = _float_field(item, "atrPct")
            if candidate is not None and math.isfinite(candidate) and candidate > 0:
                atr_pct = candidate
                break
    # One-half of the most recent ATR plus an estimated taker fee is a
    # conservative execution cushion.  Cap it so a noisy feed cannot suppress
    # all discretionary exits indefinitely.
    volatility_buffer = min(0.02, max(0.0, (atr_pct or 0.0) / 100.0 * 0.5))
    estimated_close_cost = notional * (0.0006 + volatility_buffer)
    return max(base_floor, estimated_close_cost), atr_pct


def _daily_net_pnl_by_symbol(account: AccountSnapshot | None) -> dict[str, float] | None:
    """Copy the account's cumulative same-day net cash PnL map.

    The map is captured before a new entry is submitted and kept with the
    managed-position intent.  If an exchange-side STOP/TAKE_PROFIT closes the
    position before a direct market-exit audit exists, the next authoritative
    account snapshot can then provide an approximate, symbol-scoped outcome
    instead of leaving the close invisible to the learner.
    """

    if account is None:
        return None
    raw = getattr(account, "daily_net_pnl_by_symbol", None)
    if not isinstance(raw, dict):
        return None
    result: dict[str, float] = {}
    for symbol, value in raw.items():
        try:
            amount = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(amount):
            result[str(symbol).upper()] = amount
    return result


class AutonomousRunner:
    """One cycle never assumes a failed dependency succeeded.

    Account/position errors allow risk-reducing actions to be considered but
    always disable new entries. Mutating operations are delegated to the
    guarded ``OrderExecutor`` and are never blindly retried.
    """

    def __init__(
        self,
        config: AppConfig,
        public_client: BinancePublicClient,
        private_client: BinanceSignedClient | None,
        audit_logger: AuditLogger,
        market_store: MarketDataStore,
        state_store: StateStore,
        *,
        health_file: HealthFile | None = None,
        alerts: AlertSink | None = None,
        lock: InstanceLock | None = None,
    ) -> None:
        self.config = config
        self.public_client = public_client
        self.private_client = private_client
        self.audit_logger = audit_logger
        self.market_store = market_store
        self.state_store = state_store
        self.health_file = health_file
        self.alerts = alerts
        self.lock = lock
        self.failures = FailureTracker(config.consecutive_failure_threshold)
        self.risk = RiskEngine(config)
        self.executor = OrderExecutor(
            private_client,
            ExecutionPolicy(config.dry_run, config.allow_live_trading, config.environment),
            enable_take_profit=config.enable_take_profit_order,
            enable_trailing_stop=config.enable_trailing_stop_order,
            trailing_callback_rate_pct=config.trailing_callback_rate_pct,
        )
        self.rules: dict[str, SymbolRules] = {}
        self._exchange_info_cache: dict[str, Any] | None = None
        # Leverage brackets change far less frequently than candles.  Querying
        # one private endpoint per scanned symbol on every cycle serialized
        # the full-universe pass and made a nominal 60-second loop take nearly
        # two minutes.  Keep a bounded in-memory cache and refresh it at the
        # same cadence as the dynamic universe (normally once per hour).
        self._leverage_cache: dict[str, tuple[float, int | None]] = {}
        self._leverage_cache_ttl_seconds = max(
            60.0,
            float(config.universe_refresh_seconds),
        )
        self.position_mode = config.position_mode if config.position_mode != "AUTO" else "ONE_WAY"
        self.universe = SymbolUniverse(config, state_store)
        self.learner = OnlineLearner(
            config.log_dir,
            enabled=config.continuous_learning_enabled,
            base_min_signal_strength=config.min_signal_strength,
            min_samples=config.learning_min_samples,
            window_cycles=config.learning_window_cycles,
            max_threshold_add=config.learning_max_threshold_add,
            min_allocation_scale=config.learning_min_allocation_scale,
            atr_tuning_enabled=config.learning_atr_tuning_enabled,
            atr_min_samples=config.learning_atr_min_samples,
            base_atr_multiplier=config.atr_breakout_multiplier,
            base_atr_filter_ratio=config.atr_breakout_filter_ratio,
            base_atr_stop_multiplier=config.atr_stop_multiplier,
        )
        self._managed_symbols: tuple[str, ...] = tuple(config.symbols)
        self._scan_symbols: tuple[str, ...] = tuple(config.symbols)
        self._universe_resolution: UniverseResolution | None = None
        self._runtime_config_signature: tuple[int, int] | None = None
        initial_state = self.state_store.read()
        # A corrupt/unreadable state file is itself a safety event.  Do not
        # treat the empty fallback as an instruction that no positions exist.
        self._persistent_safe_mode = bool(
            initial_state.get("safeMode") or initial_state.get("stateReadError")
        )
        self._healthy_recovery_cycles = 0
        self._managed_updates: dict[str, dict[str, Any]] = {}
        # Symbols for which Binance confirmed that an existing closePosition
        # stop blocks a second one.  Avoid repeating the same harmless -4130
        # probe every minute; a process/config restart can reassess it.
        self._stop_tighten_blocked: set[str] = set()
        self._pending_updates: dict[str, dict[str, Any]] = {}
        self._pending_promotions: dict[str, dict[str, Any]] = {}
        # Keys for which this process received a confirmed FILLED close.  The
        # next authoritative position snapshot can clear them immediately;
        # this avoids an unnecessary extra freeze cycle while still requiring
        # exchange-side position and order evidence before deleting state.
        self._expected_closed_keys: set[str] = set()
        # A close confirmed during the current cycle may still appear in the
        # position snapshot taken at the cycle's start.  Keep that marker
        # through both state merges so the next authoritative snapshot can
        # clear it without freezing a whole scan in between.
        self._expected_closed_this_cycle: set[str] = set()

    def _refresh_runtime_controls(self, errors: list[str]) -> None:
        """Reload a narrow set of non-secret controls without rearming live gates.

        A running process may have been started before an operator changed the
        local operational config.  Reload only the controls that are safe to
        apply between cycles; environment, endpoint, dry-run and credential
        gates remain fixed for the lifetime of the process.
        """

        try:
            stat = self.config.config_path.stat()
            signature = (int(stat.st_mtime_ns), int(stat.st_size))
        except OSError:
            return
        if signature == self._runtime_config_signature:
            return
        self._runtime_config_signature = signature
        try:
            fresh = load_config(self.config.config_path, project_dir=self.config.project_dir)
        except (ConfigError, OSError) as exc:
            errors.append(f"runtime_config: {exc.__class__.__name__}: {exc}")
            return
        immutable = (
            "environment",
            "base_url",
            "dry_run",
            "allow_live_trading",
            "api_key",
            "api_secret",
            "credentials_source",
        )
        if any(getattr(fresh, name) != getattr(self.config, name) for name in immutable):
            errors.append("runtime_config: 拒绝在运行中改变环境、端点、凭据或实盘闸门")
            return
        mutable_names = (
            "max_concurrent_positions",
            "signal_count_reference",
            "signal_count_min_scale",
            "margin_ratio_only_sizing",
            "margin_only_cycle_use_pct",
            "universe_batch_size",
            "min_entry_notional",
            "max_entry_notional",
            "continuous_learning_enabled",
            "learning_atr_tuning_enabled",
            "learning_atr_min_samples",
            "learning_min_samples",
            "learning_window_cycles",
            "learning_max_threshold_add",
            "learning_min_allocation_scale",
        )
        changes = {
            name: getattr(fresh, name)
            for name in mutable_names
            if getattr(fresh, name) != getattr(self.config, name)
        }
        if not changes:
            return
        self.config = replace(self.config, **changes)
        self.risk.config = self.config
        self.universe.config = self.config
        self.learner = OnlineLearner(
            self.config.log_dir,
            enabled=self.config.continuous_learning_enabled,
            base_min_signal_strength=self.config.min_signal_strength,
            min_samples=self.config.learning_min_samples,
            window_cycles=self.config.learning_window_cycles,
            max_threshold_add=self.config.learning_max_threshold_add,
            min_allocation_scale=self.config.learning_min_allocation_scale,
            atr_tuning_enabled=self.config.learning_atr_tuning_enabled,
            atr_min_samples=self.config.learning_atr_min_samples,
            base_atr_multiplier=self.config.atr_breakout_multiplier,
            base_atr_filter_ratio=self.config.atr_breakout_filter_ratio,
            base_atr_stop_multiplier=self.config.atr_stop_multiplier,
        )

    def _alert(self, level: str, event: str, message: str, **fields: Any) -> None:
        if self.alerts:
            self.alerts.emit(level, event, message, **fields)

    def _private_snapshot(
        self,
    ) -> tuple[
        AccountSnapshot | None,
        ReconciliationResult,
        list[dict[str, Any]],
        bool,
        bool,
        list[str],
    ]:
        state = self.state_store.read()
        if self.private_client is None:
            return None, ReconciliationResult((), (), True), [], False, False, ["私有客户端未启用，账户/持仓无法对账"]
        errors: list[str] = []
        account_payload: dict[str, Any] = {}
        balance_rows: list[dict[str, Any]] = []
        income_rows: list[dict[str, Any]] = []
        position_rows: list[dict[str, Any]] = []
        open_orders: list[dict[str, Any]] = []
        positions_available = False
        open_orders_available = False
        try:
            account_payload = self.private_client.get_account()
        except Exception as exc:
            errors.append(f"account: {exc.__class__.__name__}: {exc}")
        try:
            balance_rows = self.private_client.get_balance()
        except Exception as exc:
            errors.append(f"balance: {exc.__class__.__name__}: {exc}")
        try:
            income_rows = self._daily_income_rows()
        except Exception as exc:
            errors.append(f"income: {exc.__class__.__name__}: {exc}")
        try:
            position_rows = self.private_client.get_position_risk()
            positions_available = True
        except Exception as exc:
            errors.append(f"positionRisk: {exc.__class__.__name__}: {exc}")
        try:
            open_orders = self.private_client.get_open_orders()
            open_orders_available = True
        except Exception as exc:
            errors.append(f"openOrders: {exc.__class__.__name__}: {exc}")
        # Conditional STOP/TAKE_PROFIT protections are returned by Binance's
        # Algo Order API, not by ordinary ``openOrders``.  Normalize their
        # clientAlgoId/status fields into the same local shape so reconciliation
        # can treat both kinds of exchange order as one protection set.
        get_open_algo = getattr(self.private_client, "get_open_algo_orders", None)
        if callable(get_open_algo):
            try:
                algo_orders = get_open_algo()
                if not isinstance(algo_orders, list):
                    raise BinanceAPIError("Algo 挂单响应结构无效")
                for order in algo_orders:
                    if not isinstance(order, dict):
                        continue
                    normalized = dict(order)
                    if normalized.get("clientOrderId") is None and normalized.get("clientAlgoId"):
                        normalized["clientOrderId"] = normalized["clientAlgoId"]
                    if normalized.get("status") is None and normalized.get("algoStatus") is not None:
                        normalized["status"] = normalized["algoStatus"]
                    normalized["_algoOrder"] = True
                    open_orders.append(normalized)
            except Exception as exc:
                # A stale/partial protection snapshot must fail closed: the
                # cycle may still manage existing risk but must not infer that
                # a missing Algo row means an order is absent and blindly place
                # duplicates.
                open_orders_available = False
                errors.append(f"openAlgoOrders: {exc.__class__.__name__}: {exc}")
        if self.config.position_mode == "AUTO":
            try:
                self.position_mode = self.private_client.get_position_mode()
            except Exception as exc:
                errors.append(f"positionMode: {exc.__class__.__name__}: {exc}")
        else:
            try:
                actual_mode = self.private_client.get_position_mode()
                self.position_mode = actual_mode
                if actual_mode != self.config.position_mode:
                    errors.append(
                        f"positionMode: 配置为 {self.config.position_mode}，交易所实际为 {actual_mode}"
                    )
            except Exception as exc:
                errors.append(f"positionMode: {exc.__class__.__name__}: {exc}")
        account = AccountSnapshot.from_api(account_payload, balance_rows, income_rows) if account_payload or balance_rows else None
        reconciliation = reconcile_positions(state, position_rows, managed_symbols=self._managed_symbols)
        if reconciliation.drift:
            self._alert("warning", "position_drift", "交易所仓位与本地意图不一致，已冻结新开仓", drift=list(reconciliation.drift))
        return account, reconciliation, open_orders, positions_available, open_orders_available, errors

    def _daily_income_rows(self) -> list[dict[str, Any]]:
        """Read the complete UTC-day income stream, paging past Binance's cap.

        ``/fapi/v1/income`` returns rows oldest-first and caps each response at
        1000 rows.  A busy account can cross that cap in a single day; using
        one page silently freezes the per-symbol PnL map at the oldest page,
        which in turn teaches the learner from stale outcomes.  Pagination is
        read-only and bounded, and a failure is allowed to propagate so the
        caller keeps its fail-closed private-data behavior.
        """

        if self.private_client is None:
            return []
        day_start = _day_start_ms()
        end_time = int(time.time() * 1000)
        cursor = day_start
        rows: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        page_size = 1000
        # Ten pages covers 10,000 income rows (far beyond the account's
        # current turnover) without allowing a malformed endpoint to create
        # an unbounded cycle.
        for _ in range(10):
            page = self.private_client.get_income(
                start_time_ms=cursor,
                end_time_ms=end_time,
                limit=page_size,
            )
            if not isinstance(page, list):
                raise BinanceAPIError("资金流水分页响应结构无效")
            for item in page:
                if not isinstance(item, dict):
                    continue
                key = (
                    item.get("tranId"),
                    item.get("time"),
                    item.get("symbol"),
                    item.get("incomeType"),
                    item.get("income"),
                    item.get("asset"),
                )
                if key in seen:
                    continue
                seen.add(key)
                rows.append(item)
            if len(page) < page_size:
                break
            timestamps: list[int] = []
            for item in page:
                try:
                    timestamp = int(item.get("time"))
                except (TypeError, ValueError):
                    continue
                if timestamp >= cursor:
                    timestamps.append(timestamp)
            if not timestamps:
                break
            next_cursor = max(timestamps) + 1
            if next_cursor <= cursor or next_cursor > end_time:
                break
            cursor = next_cursor
        return rows

    def _load_rules(
        self,
        errors: list[str],
        *,
        exchange_info: dict[str, Any] | None = None,
        leverage_symbols: tuple[str, ...] | None = None,
    ) -> None:
        try:
            if exchange_info is not None:
                self._exchange_info_cache = exchange_info
            elif self._exchange_info_cache is not None:
                info = self._exchange_info_cache
            else:
                info = self.public_client.get_exchange_info()
                self._exchange_info_cache = info
            info = self._exchange_info_cache
            if info is None:
                raise RuntimeError("交易规则缓存为空")
            parsed = parse_exchange_rules(info, self._managed_symbols)
            # Keep previously learned leverage caps for symbols that are not
            # in this cycle's scan batch; the cached exchangeInfo snapshot is
            # refreshed with the dynamic universe rather than fetched per
            # market cycle.
            for symbol, rule in parsed.items():
                previous = self.rules.get(symbol)
                if previous is not None and previous.max_leverage is not None:
                    parsed[symbol] = rule.with_max_leverage(previous.max_leverage)
            self.rules.update(parsed)
            if self.private_client:
                now = time.monotonic()
                symbols = tuple(leverage_symbols or self._scan_symbols)
                pending_symbols: list[str] = []
                for symbol in symbols:
                    rule = self.rules.get(symbol)
                    if rule is None:
                        continue
                    cached = self._leverage_cache.get(symbol)
                    if cached is not None and now - cached[0] < self._leverage_cache_ttl_seconds:
                        self.rules[symbol] = rule.with_max_leverage(cached[1])
                        continue
                    pending_symbols.append(symbol)
                if pending_symbols:
                    # ``symbol`` is optional on Binance's USER_DATA endpoint;
                    # one signed call returns the current user's brackets for
                    # all symbols.  This avoids serializing one private call
                    # per market on every scan.  A narrow compatibility
                    # fallback keeps test doubles/older clients working.
                    try:
                        try:
                            brackets = self.private_client.get_leverage_bracket()
                        except TypeError:
                            brackets = []
                        by_symbol = {
                            str(item.get("symbol")): item
                            for item in brackets
                            if isinstance(item, dict) and item.get("symbol")
                        }
                    except Exception as exc:
                        errors.append(f"leverageBracket: {exc.__class__.__name__}: {exc}")
                        by_symbol = {}

                    def maximum_for(item: Any) -> int | None:
                        if not isinstance(item, dict) or not isinstance(item.get("brackets"), list):
                            return None
                        rows = item["brackets"]
                        if not rows or not isinstance(rows[0], dict):
                            return None
                        try:
                            return int(rows[0].get("initialLeverage"))
                        except (TypeError, ValueError):
                            return None

                    for symbol in pending_symbols:
                        rule = self.rules.get(symbol)
                        if rule is None:
                            continue
                        item = by_symbol.get(symbol)
                        # Some old clients only support a required symbol or
                        # may omit a newly listed market from an all-symbol
                        # response.  Fall back to that single-symbol query.
                        if item is None:
                            try:
                                single = self.private_client.get_leverage_bracket(symbol)
                                item = single[0] if single else None
                            except Exception as exc:
                                errors.append(
                                    f"leverageBracket[{symbol}]: {exc.__class__.__name__}: {exc}"
                                )
                                continue
                        maximum = maximum_for(item)
                        self.rules[symbol] = rule.with_max_leverage(maximum)
                        self._leverage_cache[symbol] = (now, maximum)
        except Exception as exc:
            errors.append(f"exchangeInfo: {exc.__class__.__name__}: {exc}")

    def _signal_action(
        self,
        signal: Any,
        snapshot: Any,
        account: AccountSnapshot | None,
        reconciliation: ReconciliationResult,
        safe_mode: bool,
        cycle_id: str,
        peak_equity: float | None,
        actions: list[dict[str, Any]],
        errors: list[str],
        reserved_position_keys: set[str] | None = None,
        allocation_scale: float = 1.0,
        learning_policy: LearningPolicy | None = None,
        reserved_notional: list[Decimal] | None = None,
        reserved_loss: list[Decimal] | None = None,
    ) -> RiskDecision:
        reserved_position_keys = reserved_position_keys if reserved_position_keys is not None else set()
        reserved_notional = reserved_notional if reserved_notional is not None else [Decimal("0")]
        reserved_loss = reserved_loss if reserved_loss is not None else [Decimal("0")]
        entry_daily_net_pnl_by_symbol = _daily_net_pnl_by_symbol(account)
        price = _float_field(dict(snapshot.ticker), "lastPrice")
        learning_threshold = (
            learning_policy.min_signal_strength
            if learning_policy is not None
            else self.config.min_signal_strength
        )
        if learning_policy is not None:
            symbol_thresholds = learning_policy.symbol_thresholds or {}
            try:
                symbol_floor = float(symbol_thresholds.get(signal.symbol.upper(), learning_threshold))
                if math.isfinite(symbol_floor):
                    learning_threshold = max(float(learning_threshold), symbol_floor)
            except (AttributeError, TypeError, ValueError):
                pass
        learning_scale = learning_policy.allocation_scale if learning_policy is not None else 1.0
        try:
            learning_scale = min(1.0, max(0.0, float(learning_scale)))
        except (TypeError, ValueError):
            learning_scale = 0.0
        # The signal-count share and the learning controller are independent
        # constraints.  Use the stricter one instead of multiplying them:
        # multiplying would apply the same reduction twice and often push a
        # valid 30-USDT order below the exchange minimum when both controls
        # are conservative.
        effective_allocation_scale = min(allocation_scale, learning_scale)
        decision = self.risk.evaluate_entry(
            signal,
            account=account,
            positions=reconciliation.exchange_positions,
            rules=self.rules.get(signal.symbol),
            current_price=price,
            safe_mode=safe_mode,
            reconciliation_freeze=reconciliation.freeze_new_entries,
            peak_equity=peak_equity,
            market_indicators=snapshot.indicators,
            reserved_position_count=len(reserved_position_keys),
            reserved_symbols={item.split(":", 1)[0] for item in reserved_position_keys},
            allocation_scale=effective_allocation_scale,
            min_signal_strength=learning_threshold,
            reserved_notional=reserved_notional[0],
            reserved_loss=reserved_loss[0],
            atr_stop_multiplier=(
                learning_policy.atr_stop_multiplier
                if learning_policy is not None
                else None
            ),
        )
        action: dict[str, Any] = {
            "type": "entry_evaluation",
            "symbol": signal.symbol,
            "signal": signal.to_dict(),
            "risk": decision.to_dict(),
            "learning": learning_policy.to_dict() if learning_policy is not None else None,
            "submitted": False,
        }
        if decision.allowed:
            intent = OrderIntent(
                symbol=signal.symbol,
                direction=signal.direction,
                quantity=decision.quantity,
                entry_price=decision.entry_price,
                stop_price=decision.stop_price,
                take_profit_price=decision.take_profit_price,
                cycle_id=cycle_id,
                position_side=signal.direction if self.position_mode == "HEDGE" else "BOTH",
            )
            try:
                result = self.executor.submit_protected_entry(intent, rules=self.rules.get(signal.symbol))
                action["execution"] = result
                action["submitted"] = bool(result.get("submitted"))
                status = str(result.get("status", "UNKNOWN"))
                if result.get("submitted") and status not in {
                    "CANCELED",
                    "CANCELLED",
                    "EXPIRED",
                    "REJECTED",
                    "EXPIRED_IN_MATCH",
                }:
                    # RiskEngine only sees the exchange snapshot from the
                    # start of the cycle. Reserve accepted entries locally so
                    # a single scan cannot bypass maxConcurrentPositions by
                    # submitting several orders before reconciliation runs.
                    reserved_position_keys.add(f"{intent.symbol}:{intent.position_side}")
                    reserved_notional[0] += decision.notional
                    reserved_loss[0] += decision.notional * Decimal(str(decision.stop_loss_pct))
                if result.get("submitted") and not result.get("protected"):
                    protection_error = result.get("protectionError", "入场没有确认交易所侧保护单")
                    errors.append(f"entry[{signal.symbol}]: {protection_error}")
                    self._alert(
                        "critical",
                        "entry_unprotected",
                        "入场结果未确认保护单，已进入安全模式",
                        symbol=signal.symbol,
                    )
                    if status not in {"CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"}:
                        entry = result.get("entry") if isinstance(result.get("entry"), dict) else {}
                        key = f"{intent.symbol}:{intent.position_side}"
                        self._pending_updates[key] = {
                            "symbol": intent.symbol,
                            "positionSide": intent.position_side,
                            "direction": intent.direction,
                            "entrySignal": signal.to_dict(),
                            "quantity": float(intent.quantity),
                            "entryPrice": float(intent.entry_price),
                            "entryClientOrderId": str(entry.get("clientOrderId") or intent.entry_client_id()),
                            "cycleId": intent.cycle_id,
                            "stopClientOrderId": intent.stop_client_id(),
                            "takeProfitClientOrderId": intent.take_profit_client_id(),
                            "trailingClientOrderId": intent.trailing_client_id(),
                            "stopPrice": float(intent.stop_price),
                            "takeProfitPrice": float(intent.take_profit_price),
                            "createdAt": _now(),
                            "missingCycles": 0,
                        }
                        if entry_daily_net_pnl_by_symbol is not None:
                            self._pending_updates[key]["entryDailyNetPnlBySymbol"] = dict(
                                entry_daily_net_pnl_by_symbol
                            )
                optional_errors = result.get("protectionErrors")
                if isinstance(optional_errors, list) and optional_errors:
                    # The mandatory STOP_MARKET has already been confirmed by
                    # ``protected=True``.  TAKE_PROFIT/TRAILING are optional
                    # enhancements and are repaired by the next authoritative
                    # protection audit; a transient -2013/-4130 here must not
                    # freeze unrelated entries for an entire scan cycle.
                    action["protectionWarnings"] = [str(item) for item in optional_errors]
                    self._alert(
                        "warning",
                        "optional_protection_error",
                        "可选止盈/移动止损未确认，将在下一轮保护审计中补挂",
                        symbol=signal.symbol,
                    )
                if result.get("submitted") and result.get("protected"):
                    entry = result.get("entry") if isinstance(result.get("entry"), dict) else {}
                    key = f"{intent.symbol}:{intent.position_side}"
                    self._managed_updates[key] = {
                        "managedByBot": True,
                        "symbol": intent.symbol,
                        "positionSide": intent.position_side,
                        "direction": intent.direction,
                        "entrySignal": signal.to_dict(),
                        "quantity": float(entry.get("executedQty", intent.quantity)),
                        "entryClientOrderId": intent.entry_client_id(),
                        "stopClientOrderId": intent.stop_client_id(),
                        "takeProfitClientOrderId": (
                            intent.take_profit_client_id() if self.config.enable_take_profit_order else None
                        ),
                        "trailingClientOrderId": (
                            intent.trailing_client_id() if self.config.enable_trailing_stop_order else None
                        ),
                        "stopPrice": float(intent.stop_price),
                        "takeProfitPrice": float(intent.take_profit_price),
                        "openedAt": _now(),
                        "missingCycles": 0,
                    }
                    if entry_daily_net_pnl_by_symbol is not None:
                        self._managed_updates[key]["entryDailyNetPnlBySymbol"] = dict(
                            entry_daily_net_pnl_by_symbol
                        )
            except BinanceAPIError as exc:
                if exc.code in _EXPECTED_ENTRY_REJECTION_CODES:
                    # A stale margin/position-bracket estimate can be
                    # rejected for one symbol even while all existing risk
                    # controls and other symbols remain healthy.  Record the
                    # exact exchange reason without turning a normal order
                    # rejection into a global safe-mode cycle.
                    action["executionRejected"] = True
                    action["rejectionCode"] = exc.code
                    action["executionError"] = f"{exc.__class__.__name__}: {exc}"
                    self._alert(
                        "warning",
                        "entry_rejected",
                        "交易所拒绝本次候选开仓，跳过该币种并继续扫描",
                        symbol=signal.symbol,
                    )
                else:
                    errors.append(f"entry[{signal.symbol}]: {exc.__class__.__name__}: {exc}")
                    action["executionError"] = f"{exc.__class__.__name__}: {exc}"
                    self._alert("critical", "entry_execution_error", "开仓或保护单执行失败", symbol=signal.symbol)
            except Exception as exc:
                errors.append(f"entry[{signal.symbol}]: {exc.__class__.__name__}: {exc}")
                action["executionError"] = f"{exc.__class__.__name__}: {exc}"
                self._alert("critical", "entry_execution_error", "开仓或保护单执行失败", symbol=signal.symbol)
        actions.append(action)
        return decision

    def _merge_managed_state(
        self,
        state: dict[str, Any],
        reconciliation: ReconciliationResult,
        open_orders: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        errors: list[str],
        *,
        positions_available: bool,
        open_orders_available: bool,
        advance_missing_cycles: bool = True,
        preserve_expected_keys: set[str] | None = None,
        account: AccountSnapshot | None = None,
    ) -> None:
        preserve_expected_keys = preserve_expected_keys or set()
        if not positions_available:
            # There is no authoritative exchange position list this cycle.
            # Keep the previous local intent untouched; deleting it would make
            # a still-open position look unmanaged after a transient outage.
            self._managed_updates.clear()
            pending = state.get("pendingEntries")
            if not isinstance(pending, dict):
                pending = {}
            pending.update(self._pending_updates)
            state["pendingEntries"] = pending
            self._pending_updates.clear()
            self._pending_promotions.clear()
            return
        positions = state.get("positions")
        if not isinstance(positions, dict):
            positions = {}
        positions.update(self._managed_updates)
        exchange_keys = {f"{item.symbol}:{item.position_side}" for item in reconciliation.exchange_positions}
        open_client_ids = {
            str(order.get("clientOrderId"))
            for order in open_orders
            if isinstance(order, dict) and order.get("clientOrderId")
        }
        open_algo_ids = {
            str(order.get("clientOrderId"))
            for order in open_orders
            if isinstance(order, dict) and order.get("_algoOrder") and order.get("clientOrderId")
        }
        for key in list(positions):
            item = positions.get(key)
            if not isinstance(item, dict) or not item.get("managedByBot"):
                continue
            if key in exchange_keys:
                self._expected_closed_keys.discard(key)
                if key in preserve_expected_keys:
                    self._expected_closed_keys.add(key)
                # Positions created before entry-level PnL attribution was
                # added have no baseline.  Capture a one-time current
                # snapshot so their eventual exchange-side close is still
                # observable to learning; never overwrite a real entry
                # baseline on subsequent cycles.
                if "entryDailyNetPnlBySymbol" not in item:
                    baseline = _daily_net_pnl_by_symbol(account)
                    if baseline is not None:
                        item["entryDailyNetPnlBySymbol"] = dict(baseline)
                        item["entryPnlBaselineCapturedAt"] = _now()
                        item["entryPnlBaselineApproximate"] = True
                item["missingCycles"] = 0
                continue
            if not open_orders_available:
                # Do not infer closure while the open-order query is stale or
                # failed; an entry/stop may still be working at the exchange.
                continue
            entry_id = str(item.get("entryClientOrderId")) if item.get("entryClientOrderId") else ""
            if entry_id and entry_id in open_client_ids:
                item["missingCycles"] = 0
                continue
            protection_names = (
                "stopClientOrderId",
                "takeProfitClientOrderId",
                "trailingClientOrderId",
            )
            known_protection_ids = tuple(
                str(item.get(name))
                for name in protection_names
                if item.get(name)
            )
            # When this process previously recorded the complete protection
            # set and the authoritative exchange snapshot now contains
            # neither the position nor any of those orders, a triggered
            # STOP/TP/trailing close is confirmed after one cycle.  This
            # avoids freezing every new entry for an extra minute.  A sparse
            # or unknown local intent still needs the original two-cycle
            # confirmation below.
            protections_confirmed_absent = bool(known_protection_ids) and not any(
                order_id in open_client_ids for order_id in known_protection_ids
            )
            if key in self._expected_closed_keys:
                # A confirmed market close already exists in the audit chain;
                # one fresh authoritative absence is enough to reconcile it.
                item["missingCycles"] = max(
                    2,
                    int(item.get("missingCycles", 0)) + (1 if advance_missing_cycles else 0),
                )
            elif advance_missing_cycles:
                item["missingCycles"] = int(item.get("missingCycles", 0)) + 1
            else:
                item["missingCycles"] = int(item.get("missingCycles", 0))
            if item["missingCycles"] >= 2 or (
                item["missingCycles"] >= 1 and protections_confirmed_absent
            ):
                protection_ids = tuple(
                    str(item.get(name))
                    for name in protection_names
                    if item.get(name) and str(item.get(name)) in open_client_ids
                )
                cleanup: dict[str, Any] | None = None
                cleanup_failed = False
                if protection_ids:
                    try:
                        cleanup = self.executor.cancel_orders(
                            str(item.get("symbol", "")),
                            protection_ids,
                            algo_client_order_ids=tuple(
                                order_id for order_id in protection_ids if order_id in open_algo_ids
                            ),
                        )
                        actions.append(
                            {
                                "type": "orphan_protection_cleanup",
                                "symbol": item.get("symbol"),
                                "positionSide": item.get("positionSide"),
                                "clientOrderIds": list(protection_ids),
                                "execution": cleanup,
                            }
                        )
                        if cleanup.get("errors"):
                            errors.extend(
                                f"orphan_cleanup[{item.get('symbol')}]: {message}"
                                for message in cleanup["errors"]
                            )
                    except Exception as exc:
                        cleanup_failed = True
                        errors.append(
                            f"orphan_cleanup[{item.get('symbol')}]: {exc.__class__.__name__}: {exc}"
                        )
                if cleanup_failed or (cleanup is not None and cleanup.get("errors")):
                    # Keep the intent as a freeze until every known protection
                    # order has a confirmed terminal state.
                    continue
                events = state.get("events")
                if not isinstance(events, list):
                    events = []
                    state["events"] = events
                events.append(
                    {"time": _now(), "type": "managed_position_closed_or_stopped", "key": key}
                )
                # Keep state bounded even after months of unattended uptime.
                if len(events) > 200:
                    del events[:-200]
                correlated_exit = key in self._expected_closed_keys
                observation: dict[str, Any] = {
                    "type": "managed_position_closed_observation",
                    "symbol": item.get("symbol"),
                    "positionSide": item.get("positionSide"),
                    "entrySignal": item.get("entrySignal"),
                    "observed": True,
                    # A market exit submitted by this process was already
                    # audited in the preceding exit_evaluation.  Mark the
                    # later disappearance so the learner does not count that
                    # same close a second time.
                    "correlatedExitEvaluation": correlated_exit,
                    "reason": (
                        "已确认平仓且交易所仓位消失"
                        if correlated_exit
                        else "交易所仓位连续两轮不存在且入场挂单已终止"
                    ),
                }
                # STOP/TAKE_PROFIT/Trailing Algo orders close positions at
                # the exchange without producing a local exit_evaluation.
                # Attribute the cumulative same-day net cash PnL since this
                # entry as an approximate outcome.  It includes entry/exit
                # fees and funding, so it must not be labelled as a direct
                # trade audit or compared with the gross mark PnL.
                if not correlated_exit:
                    baseline = item.get("entryDailyNetPnlBySymbol")
                    current = _daily_net_pnl_by_symbol(account)
                    symbol = str(item.get("symbol") or "").upper()
                    if isinstance(baseline, dict) and current is not None and symbol:
                        try:
                            baseline_value = float(baseline.get(symbol, 0.0))
                            current_value = float(current.get(symbol, 0.0))
                            delta = current_value - baseline_value
                        except (TypeError, ValueError):
                            delta = None
                        if delta is not None and math.isfinite(delta):
                            observation["observationPnlDelta"] = round(delta, 12)
                            observation["pnlBasis"] = "dailyNetPnlBySymbol_since_entry"
                            observation["pnlAttribution"] = "approximate_exchange_side_close"
                actions.append(observation)
                del positions[key]
                self._expected_closed_keys.discard(key)
        state["positions"] = positions
        self._managed_updates.clear()

        pending = state.get("pendingEntries")
        if not isinstance(pending, dict):
            pending = {}
        pending.update(self._pending_updates)
        self._pending_updates.clear()
        # A pending entry may become safely adoptable after the exchange
        # confirms both required protection orders.  Promote it atomically with
        # the state write so the next reconciliation no longer freezes the
        # entire account for a stale local intent.
        for key, promoted in self._pending_promotions.items():
            positions[key] = promoted
            pending.pop(key, None)
            actions.append(
                {
                    "type": "pending_entry_adopted",
                    "symbol": promoted.get("symbol"),
                    "positionSide": promoted.get("positionSide"),
                    "reason": "交易所已确认仓位及必需保护单，转为受管仓位",
                }
            )
        self._pending_promotions.clear()
        for key in list(pending):
            item = pending.get(key)
            if not isinstance(item, dict):
                del pending[key]
                continue
            if key in exchange_keys:
                # A position appeared without a confirmed protection order.
                # Keep it as a hard reconciliation freeze for manual review.
                item["positionDetected"] = True
                continue
            if not open_orders_available:
                continue
            entry_id = str(item.get("entryClientOrderId")) if item.get("entryClientOrderId") else ""
            if advance_missing_cycles:
                item["missingCycles"] = int(item.get("missingCycles", 0)) + 1
            if item["missingCycles"] < 2:
                continue
            if entry_id in open_client_ids:
                try:
                    cleanup = self.executor.cancel_orders(str(item.get("symbol", "")), (entry_id,))
                    actions.append(
                        {
                            "type": "pending_entry_cleanup",
                            "symbol": item.get("symbol"),
                            "clientOrderId": entry_id,
                            "execution": cleanup,
                        }
                    )
                    if cleanup.get("errors"):
                        errors.extend(
                            f"pending_entry_cleanup[{item.get('symbol')}]: {message}"
                            for message in cleanup["errors"]
                        )
                        continue
                except Exception as exc:
                    errors.append(
                        f"pending_entry_cleanup[{item.get('symbol')}]: {exc.__class__.__name__}: {exc}"
                    )
                    continue
            del pending[key]
        state["pendingEntries"] = pending

    def _reconcile_quantity_drift(
        self,
        state: dict[str, Any],
        reconciliation: ReconciliationResult,
        open_orders: list[dict[str, Any]],
        actions: list[dict[str, Any]],
    ) -> None:
        """Adopt exchange quantity/entry truth for a protected bot position.

        A MARKET order can be filled into a small pre-existing same-side
        position (or be normalized differently by Binance), leaving the
        locally requested quantity different from the authoritative position
        amount.  Freezing the whole account forever in that case is not
        autonomous.  Once a bot-owned close-position STOP_MARKET is visible,
        the exchange quantity and entry price are safe facts to adopt; no new
        exposure or order is created by this repair.  Unknown/unprotected
        quantity drift remains fail-closed.
        """

        positions = state.get("positions")
        if not isinstance(positions, dict):
            return
        exchange_by_key = {
            f"{position.symbol}:{position.position_side}": position
            for position in reconciliation.exchange_positions
        }
        terminal = {
            "CANCELED",
            "CANCELLED",
            "EXPIRED",
            "REJECTED",
            "FINISHED",
            "TRIGGERED",
            "EXPIRED_IN_MATCH",
        }
        for drift in reconciliation.drift:
            if not isinstance(drift, dict) or drift.get("type") != "quantity_drift":
                continue
            key = str(drift.get("key") or "")
            position = exchange_by_key.get(key)
            local = positions.get(key)
            if position is None or not isinstance(local, dict) or not local.get("managedByBot"):
                continue
            expected_side = "SELL" if position.direction == "LONG" else "BUY"
            expected_stop_id = str(local.get("stopClientOrderId") or "")
            stop_order: dict[str, Any] | None = None
            take_profit_order: dict[str, Any] | None = None
            expected_take_profit_id = str(local.get("takeProfitClientOrderId") or "")
            for order in open_orders:
                if not isinstance(order, dict):
                    continue
                if str(order.get("symbol") or "") != position.symbol:
                    continue
                if str(order.get("positionSide") or position.position_side) != position.position_side:
                    continue
                if str(order.get("side") or "").upper() != expected_side:
                    continue
                if not _order_bool(order.get("closePosition")) or not _order_bool(order.get("reduceOnly")):
                    continue
                if _order_status(order) in terminal:
                    continue
                client_id = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
                order_type = _order_type(order)
                if order_type == "STOP_MARKET" and (
                    (expected_stop_id and client_id == expected_stop_id)
                    or client_id.startswith(f"lime_protect_{position.symbol}_")
                ):
                    stop_order = order
                elif order_type == "TAKE_PROFIT_MARKET" and (
                    (expected_take_profit_id and client_id == expected_take_profit_id)
                    or client_id.startswith(f"lime_takeprofit_{position.symbol}_")
                ):
                    take_profit_order = order
            # Without a visible bot-owned hard stop, an unexpected quantity
            # increase could be a manual position; preserve the fail-closed
            # gate rather than silently claiming ownership.
            if stop_order is None:
                continue
            try:
                exchange_quantity = abs(float(position.position_amt))
                old_quantity = float(local.get("quantity"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(exchange_quantity) or exchange_quantity <= 0:
                continue
            local["quantity"] = exchange_quantity
            if math.isfinite(float(position.entry_price)) and float(position.entry_price) > 0:
                local["entryPrice"] = float(position.entry_price)
            stop_trigger = _decimal_order_price(stop_order)
            if stop_trigger is not None:
                local["stopPrice"] = float(stop_trigger)
            take_profit_trigger = _decimal_order_price(take_profit_order) if take_profit_order else None
            if take_profit_trigger is not None:
                local["takeProfitPrice"] = float(take_profit_trigger)
            local["quantityReconciledAt"] = _now()
            local["missingCycles"] = 0
            actions.append(
                {
                    "type": "quantity_drift_reconciled",
                    "symbol": position.symbol,
                    "positionSide": position.position_side,
                    "localQuantity": old_quantity,
                    "exchangeQuantity": exchange_quantity,
                    "exchangeEntryPrice": position.entry_price,
                    "reason": "已确认机器人止损单，采用交易所仓位数量与入场价",
                }
            )

    def _recover_orphan_position(
        self,
        position: Any,
        *,
        open_orders: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        errors: list[str],
        cycle_id: str,
    ) -> bool:
        """Recover a bot-owned position whose local intent was lost.

        A position is recoverable only when an active exchange-side stop has
        the bot's deterministic client-id prefix and matches the position's
        direction/side.  We never infer ownership from a symbol alone.  When
        the stop is proven bot-owned, repair a missing take-profit first and
        promote the position only after the next authoritative order snapshot
        confirms all required protection.
        """

        key = f"{position.symbol}:{position.position_side}"
        stop_prefix = f"lime_protect_{position.symbol}_"
        expected_exit_side = "BUY" if position.direction == "SHORT" else "SELL"
        stop_order: dict[str, Any] | None = None
        take_profit_order: dict[str, Any] | None = None
        terminal = {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FINISHED", "TRIGGERED", "EXPIRED_IN_MATCH"}
        for order in open_orders:
            if not isinstance(order, dict):
                continue
            if str(order.get("symbol") or "") != position.symbol:
                continue
            if str(order.get("positionSide") or position.position_side) != position.position_side:
                continue
            if str(order.get("side") or "").upper() != expected_exit_side:
                continue
            if not _order_bool(order.get("closePosition")) or not _order_bool(order.get("reduceOnly")):
                continue
            if _order_status(order) in terminal:
                continue
            client_id = str(order.get("clientOrderId") or order.get("clientAlgoId") or "")
            order_type = _order_type(order)
            trigger = _decimal_order_price(order)
            if trigger is None:
                continue
            if order_type == "STOP_MARKET":
                if client_id.startswith(stop_prefix) and client_id.endswith("_s"):
                    if position.direction == "LONG" and trigger < Decimal(str(position.entry_price)):
                        stop_order = order
                    elif position.direction == "SHORT" and trigger > Decimal(str(position.entry_price)):
                        stop_order = order
            elif order_type == "TAKE_PROFIT_MARKET":
                if position.direction == "LONG" and trigger > Decimal(str(position.entry_price)):
                    take_profit_order = order
                elif position.direction == "SHORT" and trigger < Decimal(str(position.entry_price)):
                    take_profit_order = order

        if stop_order is None:
            return False
        stop_id = str(stop_order.get("clientOrderId") or stop_order.get("clientAlgoId") or "")
        try:
            entry_price = Decimal(str(position.entry_price))
            stop_price = _decimal_order_price(stop_order)
            quantity = Decimal(str(abs(position.position_amt)))
            if stop_price is None or entry_price <= 0 or quantity <= 0:
                return False
            distance = abs(stop_price - entry_price)
            reward = distance * Decimal(str(self.config.risk_reward_ratio))
            take_profit_price = (
                entry_price + reward if position.direction == "LONG" else entry_price - reward
            )
            if take_profit_price <= 0:
                return False
        except (ArithmeticError, TypeError, ValueError):
            return False

        # Preserve the original ten-character cycle suffix when possible so
        # the repaired take-profit has the same deterministic family as the
        # surviving stop.  A stable fallback avoids changing on every cycle.
        cycle_suffix = stop_id[len(stop_prefix) : -2] if stop_id.startswith(stop_prefix) else ""
        recovery_cycle = cycle_suffix or uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:10]
        intent = OrderIntent(
            symbol=position.symbol,
            direction=position.direction,
            quantity=quantity,
            entry_price=entry_price,
            stop_price=stop_price,
            take_profit_price=take_profit_price,
            cycle_id=recovery_cycle,
            position_side=position.position_side,
        )
        take_profit_id = (
            str(take_profit_order.get("clientOrderId") or take_profit_order.get("clientAlgoId"))
            if take_profit_order is not None
            else intent.take_profit_client_id()
        )
        recovered_state: dict[str, Any] = {
            "autoRecovered": True,
            "positionDetected": True,
            "symbol": position.symbol,
            "positionSide": position.position_side,
            "direction": position.direction,
            "quantity": abs(position.position_amt),
            "entryPrice": position.entry_price,
            "entryClientOrderId": "",
            "cycleId": recovery_cycle,
            "stopClientOrderId": stop_id,
            "takeProfitClientOrderId": take_profit_id,
            "trailingClientOrderId": None,
            "stopPrice": float(stop_price),
            "takeProfitPrice": float(take_profit_price),
            "createdAt": _now(),
            "missingCycles": 0,
        }
        if take_profit_order is None and self.config.enable_take_profit_order:
            try:
                result = self.executor.ensure_protective_take_profit(
                    intent,
                    rules=self.rules.get(position.symbol),
                )
                recovered_state["takeProfitClientOrderId"] = str(
                    result.get("clientAlgoId") or intent.take_profit_client_id()
                )
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "status": "orphan_position_take_profit_repaired",
                        "positionSide": position.position_side,
                        "recovery": {
                            "stopClientOrderId": stop_id,
                            "takeProfitClientOrderId": recovered_state["takeProfitClientOrderId"],
                            "takeProfitPrice": float(take_profit_price),
                        },
                        "execution": result,
                    }
                )
            except Exception as exc:
                errors.append(f"protection[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                self._alert(
                    "critical",
                    "orphan_take_profit_repair_failed",
                    "已确认机器人止损的孤儿仓位补挂止盈失败",
                    symbol=position.symbol,
                )
                # Keep the pending state so the next authoritative cycle can
                # retry; the existing exchange-side stop remains in force.
                self._pending_updates[key] = recovered_state
                return True
        elif not self.config.enable_take_profit_order:
            recovered_state["takeProfitClientOrderId"] = None

        if self.config.enable_take_profit_order and take_profit_order is None:
            self._pending_updates[key] = recovered_state
            return True

        promoted = dict(recovered_state)
        promoted["managedByBot"] = True
        promoted.pop("positionDetected", None)
        promoted["openedAt"] = recovered_state["createdAt"]
        self._pending_promotions[key] = promoted
        actions.append(
            {
                "type": "protection_check",
                "symbol": position.symbol,
                "status": "orphan_position_adopted",
                "positionSide": position.position_side,
                "recovery": {
                    "stopClientOrderId": stop_id,
                    "takeProfitClientOrderId": recovered_state.get("takeProfitClientOrderId"),
                },
            }
        )
        return True

    def _protection_actions(
        self,
        state: dict[str, Any],
        reconciliation: ReconciliationResult,
        open_orders: list[dict[str, Any]],
        actions: list[dict[str, Any]],
        errors: list[str],
        cycle_id: str,
        *,
        positions_available: bool,
        open_orders_available: bool,
        market_snapshots: dict[str, Any] | None = None,
    ) -> None:
        if not positions_available or not open_orders_available:
            if positions_available and reconciliation.exchange_positions:
                actions.append(
                    {
                        "type": "protection_check",
                        "status": "skipped_private_data_unavailable",
                        "reason": "未能同时取得持仓与挂单快照，避免重复补挂保护单",
                    }
                )
            return
        positions = state.get("positions")
        if not isinstance(positions, dict):
            return
        pending = state.get("pendingEntries")
        if not isinstance(pending, dict):
            pending = {}
        open_client_ids = {
            str(order.get("clientOrderId"))
            for order in open_orders
            if isinstance(order, dict) and order.get("clientOrderId")
        }
        for position in reconciliation.exchange_positions:
            key = f"{position.symbol}:{position.position_side}"
            # Exit decisions run immediately before this protection audit.
            # If this key was closed in the same cycle, the reconciliation row
            # is intentionally stale; never mutate its protection orders.
            if key in self._expected_closed_this_cycle:
                continue
            intent_state = positions.get(key)
            if not isinstance(intent_state, dict) or not intent_state.get("managedByBot"):
                pending_state = pending.get(key)
                # The exchange position snapshot is authoritative.  A
                # pending entry can be observed before the state merge has
                # persisted ``positionDetected`` (or after a crash between
                # the two writes); once the position is present, always run
                # the protection-repair path instead of falling through to
                # the less-safe orphan heuristic.
                if isinstance(pending_state, dict):
                    try:
                        cycle_id = str(
                            pending_state.get("cycleId")
                            or pending_state.get("entryClientOrderId")
                            or uuid.uuid5(uuid.NAMESPACE_URL, key).hex
                        )
                        stop_price = Decimal(str(pending_state["stopPrice"]))
                        take_profit = Decimal(
                            str(pending_state.get("takeProfitPrice", position.mark_price))
                        )
                        intent = OrderIntent(
                            symbol=position.symbol,
                            direction=position.direction,
                            quantity=Decimal(str(abs(position.position_amt))),
                            entry_price=Decimal(str(position.entry_price)),
                            stop_price=stop_price,
                            take_profit_price=take_profit,
                            cycle_id=cycle_id,
                            position_side=position.position_side,
                        )
                    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                        errors.append(f"protection[{position.symbol}]: 待保护状态无效: {exc}")
                        self._alert(
                            "critical",
                            "invalid_pending_protection",
                            "待保护仓位缺少有效止损参数",
                            symbol=position.symbol,
                        )
                        continue
                    stop_id = str(pending_state.get("stopClientOrderId") or intent.stop_client_id())
                    take_profit_id = str(
                        pending_state.get("takeProfitClientOrderId") or intent.take_profit_client_id()
                    )
                    stop_missing = stop_id not in open_client_ids
                    take_profit_missing = (
                        self.config.enable_take_profit_order and take_profit_id not in open_client_ids
                    )
                    if not stop_missing and not take_profit_missing:
                        promoted = dict(pending_state)
                        promoted.update(
                            {
                                "managedByBot": True,
                                "symbol": position.symbol,
                                "positionSide": position.position_side,
                                "direction": position.direction,
                                "quantity": abs(position.position_amt),
                                "entryPrice": position.entry_price,
                                "openedAt": pending_state.get("createdAt") or _now(),
                                "missingCycles": 0,
                            }
                        )
                        promoted.pop("positionDetected", None)
                        self._pending_promotions[key] = promoted
                        continue
                    updated_pending = dict(pending_state)
                    updated_pending["positionDetected"] = True
                    if stop_missing:
                        try:
                            result = self.executor.ensure_protective_stop(
                                intent,
                                rules=self.rules.get(position.symbol),
                            )
                            actions.append(
                                {
                                    "type": "protection_check",
                                    "symbol": position.symbol,
                                    "status": "pending_entry_stop_repaired",
                                    "execution": result,
                                }
                            )
                            updated_pending["stopClientOrderId"] = intent.stop_client_id()
                        except Exception as exc:
                            errors.append(f"protection[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                            self._alert(
                                "critical",
                                "pending_entry_stop_missing",
                                "待保护仓位仍没有有效交易所侧止损",
                                symbol=position.symbol,
                            )
                    if take_profit_missing:
                        try:
                            result = self.executor.ensure_protective_take_profit(
                                intent,
                                rules=self.rules.get(position.symbol),
                            )
                            actions.append(
                                {
                                    "type": "protection_check",
                                    "symbol": position.symbol,
                                    "status": "pending_entry_take_profit_repaired",
                                    "execution": result,
                                }
                            )
                            updated_pending["takeProfitClientOrderId"] = intent.take_profit_client_id()
                        except Exception as exc:
                            errors.append(f"protection[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                            self._alert(
                                "warning",
                                "pending_entry_take_profit_missing",
                                "待保护仓位仍没有有效交易所侧止盈单",
                                symbol=position.symbol,
                            )
                    self._pending_updates[key] = updated_pending
                    continue
                if self._recover_orphan_position(
                    position,
                    open_orders=open_orders,
                    actions=actions,
                    errors=errors,
                    cycle_id=cycle_id,
                ):
                    continue
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "status": "orphan_position",
                        "action": "no_change",
                    }
                )
                continue
            stop_id = str(intent_state.get("stopClientOrderId") or "")
            take_profit_id = str(intent_state.get("takeProfitClientOrderId") or "")
            trailing_id = str(intent_state.get("trailingClientOrderId") or "")
            stop_missing = not stop_id or stop_id not in open_client_ids
            take_profit_missing = (
                self.config.enable_take_profit_order
                and (not take_profit_id or take_profit_id not in open_client_ids)
            )
            trailing_missing = self.config.enable_trailing_stop_order and (
                not trailing_id or trailing_id not in open_client_ids
            )
            if not stop_missing and not take_profit_missing and not trailing_missing:
                # A live quantity-based trailing Algo order is the active
                # profit-lock mechanism, but the static STOP_MARKET remains
                # the hard fallback.  Tighten that static stop from current
                # ATR context even when trailing is enabled; this keeps
                # legacy positions from being trapped on stale fixed exits.
                # Do not probe a second closePosition STOP_MARKET: Binance
                # rejects that duplicate with -4130, and the helper replaces
                # the existing stop idempotently before cancelling the old
                # one.
                self._tighten_protective_stop(
                    position,
                    intent_state,
                    actions=actions,
                    errors=errors,
                    cycle_id=cycle_id,
                    market_snapshot=(market_snapshots or {}).get(position.symbol),
                    open_orders=open_orders,
                )
                continue
            stop_price = intent_state.get("stopPrice")
            if stop_price is None:
                errors.append(f"protection[{position.symbol}]: 本地没有止损价")
                self._alert("critical", "missing_stop_price", "受管仓位缺少止损价，无法补挂保护单", symbol=position.symbol)
                continue
            intent = OrderIntent(
                symbol=position.symbol,
                direction=position.direction,
                quantity=Decimal(str(abs(position.position_amt))),
                entry_price=Decimal(str(position.entry_price)),
                stop_price=Decimal(str(stop_price)),
                take_profit_price=Decimal(str(intent_state.get("takeProfitPrice", position.mark_price))),
                cycle_id=cycle_id,
                position_side=position.position_side,
            )
            repaired_state: dict[str, Any] | None = None
            if stop_missing:
                try:
                    result = self.executor.ensure_protective_stop(intent, rules=self.rules.get(position.symbol))
                    repaired_state = dict(intent_state)
                    repaired_state["stopClientOrderId"] = str(
                        result.get("clientAlgoId") or intent.stop_client_id()
                    )
                    actions.append(
                        {
                            "type": "protection_check",
                            "symbol": position.symbol,
                            "status": "stop_missing_repaired",
                            "execution": result,
                        }
                    )
                except Exception as exc:
                    errors.append(f"protection[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                    self._alert("critical", "missing_stop", "受管仓位没有有效交易所侧止损", symbol=position.symbol)
            if take_profit_missing:
                try:
                    result = self.executor.ensure_protective_take_profit(
                        intent,
                        rules=self.rules.get(position.symbol),
                    )
                    if repaired_state is None:
                        repaired_state = dict(intent_state)
                    repaired_state["takeProfitClientOrderId"] = str(
                        result.get("clientAlgoId") or intent.take_profit_client_id()
                    )
                    actions.append(
                        {
                            "type": "protection_check",
                            "symbol": position.symbol,
                            "status": "take_profit_missing_repaired",
                            "execution": result,
                        }
                    )
                except Exception as exc:
                    errors.append(f"protection[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                    self._alert(
                        "warning",
                        "missing_take_profit",
                        "受管仓位没有有效交易所侧止盈单",
                        symbol=position.symbol,
                    )
            if repaired_state is not None:
                self._managed_updates[key] = repaired_state
            if trailing_missing:
                try:
                    result = self.executor.ensure_protective_trailing(
                        intent,
                        rules=self.rules.get(position.symbol),
                    )
                    trailing_id = str(result.get("clientAlgoId") or intent.trailing_client_id())
                    updated = dict(repaired_state or intent_state)
                    updated["trailingClientOrderId"] = trailing_id
                    self._managed_updates[key] = updated
                    actions.append(
                        {
                            "type": "protection_check",
                            "symbol": position.symbol,
                            "positionSide": position.position_side,
                            "status": "trailing_stop_missing_repaired",
                            "execution": result,
                        }
                    )
                except Exception as exc:
                    # The static STOP_MARKET remains the hard protection.  A
                    # trailing order is an optional profit-lock enhancement;
                    # defer it without freezing unrelated entries.
                    actions.append(
                        {
                            "type": "protection_check",
                            "symbol": position.symbol,
                            "positionSide": position.position_side,
                            "status": "trailing_stop_repair_deferred",
                            "error": f"{exc.__class__.__name__}: {exc}",
                        }
                    )

    def _tighten_protective_stop(
        self,
        position: Any,
        intent_state: dict[str, Any],
        *,
        actions: list[dict[str, Any]],
        errors: list[str],
        cycle_id: str,
        market_snapshot: Any | None,
        open_orders: list[dict[str, Any]],
    ) -> None:
        """Move an old stop closer using complete current ATR context.

        This is intentionally one-way: it never widens a stop, never removes
        the old order before the replacement is confirmed active, and skips
        incomplete snapshots.  The exchange-side stop remains the final
        authority if the process or market-data connection disappears.
        """

        if not isinstance(intent_state, dict) or market_snapshot is None:
            return
        key = f"{position.symbol}:{position.position_side}"
        if key in self._stop_tighten_blocked:
            return
        if getattr(market_snapshot, "source_errors", ()):
            return
        indicators = getattr(market_snapshot, "indicators", None)
        stop_distance, _target_distance, _model, _volatility = _adaptive_exit_distances(
            self.config,
            indicators if isinstance(indicators, dict) else None,
        )
        if _model == "atr_unavailable" or stop_distance <= 0:
            return
        try:
            entry_price = Decimal(str(position.entry_price))
            mark_price = Decimal(str(position.mark_price))
            old_stop = Decimal(str(intent_state.get("stopPrice")))
            if entry_price <= 0 or mark_price <= 0 or old_stop <= 0:
                return
            candidate = (
                entry_price * (Decimal("1") - Decimal(str(stop_distance)))
                if position.direction == "LONG"
                else entry_price * (Decimal("1") + Decimal(str(stop_distance)))
            )
            # A stop on the wrong side of the current mark would trigger as
            # soon as it is placed; let the existing protection and exit gate
            # handle that case instead of manufacturing an immediate close.
            if position.direction == "LONG":
                if candidate <= old_stop or candidate >= mark_price:
                    return
            else:
                if candidate >= old_stop or candidate <= mark_price:
                    return
            stop_id = str(intent_state.get("stopClientOrderId") or "")
            if not stop_id:
                return
            new_intent = OrderIntent(
                symbol=position.symbol,
                direction=position.direction,
                quantity=Decimal(str(abs(position.position_amt))),
                entry_price=entry_price,
                stop_price=candidate,
                take_profit_price=Decimal(str(intent_state.get("takeProfitPrice", mark_price))),
                cycle_id=f"tighten-{cycle_id}",
                position_side=position.position_side,
            )
        except (ArithmeticError, TypeError, ValueError):
            return

        try:
            replacement = self.executor.ensure_protective_stop(
                new_intent,
                rules=self.rules.get(position.symbol),
            )
            if not replacement.get("submitted") or replacement.get("status") == "dry_run":
                return
            replacement_id = str(
                replacement.get("clientAlgoId")
                or replacement.get("order", {}).get("clientAlgoId")
                or new_intent.stop_client_id()
            )
            if replacement_id == stop_id:
                # Binance permits only one closePosition stop in this
                # direction.  The idempotent executor may therefore return
                # the existing order after -4130; never cancel that same
                # order or manufacture an unprotected gap.
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "positionSide": position.position_side,
                        "status": "stop_tighten_skipped_existing",
                        "stopClientOrderId": stop_id,
                        "requestedStopPrice": float(candidate),
                    }
                )
                self._stop_tighten_blocked.add(key)
                return
            cancellation = self.executor.cancel_orders(
                position.symbol,
                (stop_id,),
                algo_client_order_ids=(stop_id,),
            )
            if cancellation.get("errors"):
                # The new stop is already active, so keep the position safe;
                # report the stale-order cleanup separately without freezing
                # all future entries for a non-risk-increasing condition.
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "positionSide": position.position_side,
                        "status": "stop_tightened_old_cancel_partial",
                        "oldStopClientOrderId": stop_id,
                        "newStopClientOrderId": replacement_id,
                        "newStopPrice": float(candidate),
                        "execution": cancellation,
                    }
                )
            else:
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "positionSide": position.position_side,
                        "status": "stop_tightened",
                        "oldStopClientOrderId": stop_id,
                        "newStopClientOrderId": replacement_id,
                        "oldStopPrice": float(old_stop),
                        "newStopPrice": float(candidate),
                        "stopDistancePct": float(stop_distance * 100.0),
                    }
                )
            updated = dict(intent_state)
            updated["stopClientOrderId"] = replacement_id
            updated["stopPrice"] = float(candidate)
            self._managed_updates[key] = updated
        except BinanceAPIError as exc:
            # A replacement can race with a triggered/expired Algo order or
            # with Binance's short propagation window.  ``-2011/-2013`` does
            # not prove that the position is unprotected: the previously
            # confirmed stop remains in force until reconciliation says
            # otherwise.  Defer this optional tightening without entering
            # safe mode or blocking unrelated symbols.
            if exc.code in {-2011, -2013}:
                actions.append(
                    {
                        "type": "protection_check",
                        "symbol": position.symbol,
                        "positionSide": position.position_side,
                        "status": "stop_tighten_deferred_unknown",
                        "code": exc.code,
                        "requestedStopPrice": float(candidate),
                    }
                )
                return
            errors.append(f"protection_tighten[{position.symbol}]: {exc.__class__.__name__}: {exc}")
        except Exception as exc:
            # Keep the old confirmed stop and let the normal protection audit
            # retry next cycle; a failed optional tightening is not an
            # unprotected-entry condition.
            errors.append(f"protection_tighten[{position.symbol}]: {exc.__class__.__name__}: {exc}")

    def _exit_actions(
        self,
        signals: dict[str, Any],
        reconciliation: ReconciliationResult,
        actions: list[dict[str, Any]],
        errors: list[str],
        cycle_id: str,
        *,
        state: dict[str, Any] | None = None,
        signal_strength_floor: float | None = None,
        market_snapshots: dict[str, Any] | None = None,
    ) -> None:
        state_positions = state.get("positions", {}) if isinstance(state, dict) else {}
        if not isinstance(state_positions, dict):
            state_positions = {}
        for position in reconciliation.exchange_positions:
            signal = signals.get(position.symbol)
            market_snapshot = (market_snapshots or {}).get(position.symbol)
            key = f"{position.symbol}:{position.position_side}"
            managed_state = state_positions.get(key)
            managed = isinstance(managed_state, dict) and bool(managed_state.get("managedByBot"))
            age_seconds: float | None = None
            if managed and self.config.max_position_age_seconds > 0:
                opened_at = managed_state.get("openedAt") if isinstance(managed_state, dict) else None
                try:
                    if isinstance(opened_at, str) and opened_at:
                        opened = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                        age_seconds = max(0.0, (datetime.now(timezone.utc) - opened.astimezone(timezone.utc)).total_seconds())
                except (TypeError, ValueError):
                    age_seconds = None
                if age_seconds is None and position.update_time_ms is not None:
                    age_seconds = max(
                        0.0,
                        datetime.now(timezone.utc).timestamp() - (position.update_time_ms / 1000.0),
                    )
            timed_out = bool(
                age_seconds is not None
                and age_seconds >= self.config.max_position_age_seconds > 0
            )
            raw_reversed_signal = bool(
                signal is not None
                and signal.direction in {"LONG", "SHORT"}
                and signal.direction != position.direction
            )
            # Do not wait for a complete opposite-direction vote to lock an
            # already profitable position.  A FLAT vote, or a same-direction
            # vote whose strength has dropped below the entry threshold, is a
            # meaningful loss of trend confirmation.  The floating PnL buffer
            # is intentionally fee-aware: Binance's unrealized PnL is gross
            # and does not include the closing commission/slippage.
            try:
                private_gross_profit = float(position.unrealized_profit)
            except (TypeError, ValueError):
                private_gross_profit = 0.0
            fresh_mark_price, fresh_mark_source = _snapshot_mark_price(market_snapshot)
            fresh_gross_profit = (
                _mark_to_market_profit(position, fresh_mark_price)
                if fresh_mark_price is not None
                else None
            )
            # The private position snapshot is collected before the full
            # universe scan.  Prefer the public mark collected immediately
            # before this exit decision so a two-minute scan cannot turn a
            # stale floating gain into a losing market close.
            gross_profit = (
                fresh_gross_profit
                if fresh_gross_profit is not None and math.isfinite(fresh_gross_profit)
                else private_gross_profit
            )
            # A mark-price profit is gross.  Require a little more than the
            # minimum exchange fee/slippage estimate before calling a small
            # move a profit lock; otherwise trades such as +0.05 USDT can
            # correctly become negative after the closing fill.
            # A small +0.08 USDT mark gain on a 30-USDT altcoin position can
            # disappear into one taker fee plus a few seconds of execution
            # movement.  Require a wider base cushion before discretionary
            # profit-locking; exchange-side TP/trailing orders still protect
            # the position while this gate waits.
            fee_aware_profit_floor = max(0.12, abs(float(position.notional)) * 0.004)
            profit_lock_floor, atr_pct = _profit_lock_floor(
                position,
                market_snapshot,
                base_floor=fee_aware_profit_floor,
            )
            try:
                signal_strength = float(getattr(signal, "strength", 1.0)) if signal is not None else 0.0
            except (TypeError, ValueError):
                signal_strength = 0.0
            if not math.isfinite(signal_strength):
                signal_strength = 0.0
            # A weak two-vote flip is not enough to cross a live position at a
            # loss.  The entry baseline is 0.5, so 0.65 requires a confirmed
            # multi-timeframe reversal (or a stronger configured baseline).
            reversal_exit_floor = min(
                1.0,
                max(0.65, float(self.config.min_signal_strength) + 0.1),
            )
            if signal_strength_floor is not None:
                try:
                    reversal_exit_floor = max(reversal_exit_floor, float(signal_strength_floor))
                except (TypeError, ValueError):
                    pass
            confirmed_reversal = raw_reversed_signal and signal_strength >= reversal_exit_floor
            profitable_reversal = raw_reversed_signal and gross_profit >= profit_lock_floor
            # Do not wait for a full crossover once a weak reversal is already
            # producing a meaningful adverse move.  This soft cap is based on
            # the position's own notional, not account equity.
            adverse_reversal_floor = max(0.15, abs(float(position.notional)) * 0.005)
            adverse_reversal = raw_reversed_signal and gross_profit <= -adverse_reversal_floor
            signal_weakening = bool(
                signal is not None
                and (
                    signal.direction == "FLAT"
                    or (
                        signal.direction == position.direction
                        and float(getattr(signal, "strength", 0.0))
                        < float(
                            self.config.min_signal_strength
                            if signal_strength_floor is None
                            else signal_strength_floor
                        )
                    )
                )
            )
            profitable_weakening = signal_weakening and gross_profit >= profit_lock_floor
            if (
                not timed_out
                and not confirmed_reversal
                and not profitable_reversal
                and not adverse_reversal
                and not profitable_weakening
            ):
                if raw_reversed_signal:
                    deferred_action: dict[str, Any] = {
                        "type": "exit_deferred",
                        "symbol": position.symbol,
                        "position": position.to_dict(),
                        "entrySignal": managed_state.get("entrySignal") if isinstance(managed_state, dict) else None,
                        "signal": (
                            signal.to_dict()
                            if hasattr(signal, "to_dict")
                            else {
                                "direction": getattr(signal, "direction", None),
                                "strength": round(signal_strength, 8),
                            }
                        ),
                        "reason": "弱反向信号未确认，保留交易所保护单",
                        "reversalExitStrengthFloor": round(reversal_exit_floor, 8),
                        "adverseReversalFloor": round(adverse_reversal_floor, 8),
                        "profitLockFloor": round(profit_lock_floor, 8),
                    }
                    if fresh_mark_price is not None:
                        deferred_action["markToMarket"] = {
                            "price": round(fresh_mark_price, 12),
                            "source": fresh_mark_source,
                            "grossUnrealizedProfit": round(gross_profit, 8),
                            "privateSnapshotGrossUnrealizedProfit": round(private_gross_profit, 8),
                        }
                    actions.append(deferred_action)
                continue
            if timed_out:
                reason = "超时平仓"
            elif confirmed_reversal:
                reason = "确认反转"
            elif adverse_reversal:
                reason = "反向信号且亏损扩大，提前止损"
            elif profitable_reversal:
                reason = "反向信号且已有净浮盈，提前锁定"
            else:
                reason = "趋势走弱且已有净浮盈，提前锁定"
            action: dict[str, Any] = {
                "type": "exit_evaluation",
                "symbol": position.symbol,
                "position": position.to_dict(),
                "entrySignal": managed_state.get("entrySignal") if isinstance(managed_state, dict) else None,
                "signal": (
                    signal.to_dict()
                    if hasattr(signal, "to_dict")
                    else {
                        "direction": getattr(signal, "direction", None),
                        "strength": round(signal_strength, 8),
                    }
                ),
                "reason": reason,
                "submitted": False,
            }
            if fresh_mark_price is not None:
                action["markToMarket"] = {
                    "price": round(fresh_mark_price, 12),
                    "source": fresh_mark_source,
                    "grossUnrealizedProfit": round(gross_profit, 8),
                    "privateSnapshotGrossUnrealizedProfit": round(private_gross_profit, 8),
                }
            if signal_weakening:
                action["profitLock"] = {
                    "grossUnrealizedProfit": round(gross_profit, 8),
                    "feeAwareProfitFloor": round(profit_lock_floor, 8),
                    "baseFeeAwareProfitFloor": round(fee_aware_profit_floor, 8),
                    "atrPct": round(atr_pct, 8) if atr_pct is not None else None,
                    "signalDirection": getattr(signal, "direction", None),
                    "signalStrength": round(signal_strength, 8),
                }
            if age_seconds is not None:
                action["positionAgeSeconds"] = round(age_seconds, 3)
            action["exitGate"] = {
                "rawReversedSignal": raw_reversed_signal,
                "confirmedReversal": confirmed_reversal,
                "reversalExitStrengthFloor": round(reversal_exit_floor, 8),
                "adverseReversal": adverse_reversal,
                "adverseReversalFloor": round(adverse_reversal_floor, 8),
                "profitLockFloor": round(profit_lock_floor, 8),
            }
            if reconciliation.freeze_new_entries and not managed:
                action["skipped"] = "持仓对账漂移；仅保留交易所侧止损，不自动接管未知仓位"
            else:
                try:
                    protection_ids = tuple(
                        str(managed_state.get(name))
                        for name in (
                            "stopClientOrderId",
                            "takeProfitClientOrderId",
                            "trailingClientOrderId",
                        )
                        if isinstance(managed_state, dict) and managed_state.get(name)
                    )
                    algo_protection_ids = tuple(
                        str(managed_state.get(name))
                        for name in (
                            "stopClientOrderId",
                            "takeProfitClientOrderId",
                            "trailingClientOrderId",
                        )
                        if isinstance(managed_state, dict) and managed_state.get(name)
                    )
                    result = self.executor.close_position(
                        position,
                        cycle_id=cycle_id,
                        protection_client_order_ids=protection_ids,
                        protection_algo_client_order_ids=algo_protection_ids,
                    )
                    action["execution"] = result
                    action["submitted"] = bool(result.get("submitted"))
                    if result.get("status") == "FILLED" or (
                        result.get("status") == "ALREADY_CLOSED"
                        and result.get("positionOpen") is False
                    ):
                        self._expected_closed_keys.add(key)
                        self._expected_closed_this_cycle.add(key)
                except Exception as exc:
                    errors.append(f"exit[{position.symbol}]: {exc.__class__.__name__}: {exc}")
                    action["executionError"] = f"{exc.__class__.__name__}: {exc}"
                    self._alert("critical", "exit_execution_error", "平仓执行失败", symbol=position.symbol)
            actions.append(action)

    def run_once(self) -> dict[str, Any]:
        started = _now()
        cycle_id = uuid.uuid4().hex
        self._expected_closed_this_cycle.clear()
        errors: list[str] = []
        snapshots: list[Any] = []
        signals: list[dict[str, Any]] = []
        signal_map: dict[str, Any] = {}
        actions: list[dict[str, Any]] = []
        self._refresh_runtime_controls(errors)
        learning_policy = self.learner.policy()
        resolution = self.universe.resolve(self.public_client)
        self._universe_resolution = resolution
        self._managed_symbols = resolution.managed_symbols or tuple(self.config.symbols)
        self._scan_symbols = resolution.scan_symbols
        errors.extend(resolution.errors)
        self._load_rules(
            errors,
            exchange_info=resolution.exchange_info,
            leverage_symbols=self._scan_symbols,
        )
        (
            account,
            reconciliation,
            open_orders,
            positions_available,
            open_orders_available,
            private_errors,
        ) = self._private_snapshot()
        errors.extend(private_errors)
        if account is not None:
            self.risk.margin_latch.update(
                account.margin_ratio_pct,
                cutoff=self.config.margin_ratio_open_cutoff_pct,
                resume=self.config.margin_ratio_resume_pct,
            )
        state_before = self.state_store.read()
        if state_before.get("stateReadError"):
            errors.append("state: 本地状态文件无法读取，已禁止开仓")
            self._alert("critical", "state_read_error", "本地状态文件无法读取，已进入安全模式")
        peak_equity = float(state_before.get("peakEquity", 0.0) or 0.0)
        if account is not None:
            peak_equity = max(peak_equity, account.equity)
        daily_equity_state, daily_equity_metrics = _daily_equity_tracking(
            state_before,
            account,
            started=started,
            log_dir=self.config.log_dir,
        )

        market_results, market_failures = fetch_market_data_batch(
            self.public_client,
            self._scan_symbols,
            self.config.intervals,
            self.config.kline_limit,
            include_extended=self.config.collect_extended_public_data,
            workers=self.config.market_data_workers,
        )
        for symbol in self._scan_symbols:
            try:
                if symbol in market_failures:
                    raise market_failures[symbol]
                raw: PublicMarketData = market_results[symbol]
                snapshot = _normalize_snapshot(
                    symbol,
                    raw,
                    max_age_seconds=self.config.max_data_age_seconds,
                    atr_period=self.config.atr_period,
                )
                snapshots.append(snapshot)
                self.market_store.save_snapshot(snapshot.to_dict())
                ticker_change = _float_field(dict(snapshot.ticker), "priceChangePercent")
                if self.config.atr_breakout_enabled:
                    atr_multiplier = (
                        learning_policy.atr_multiplier
                        if learning_policy.atr_multiplier is not None
                        else self.config.atr_breakout_multiplier
                    )
                    atr_filter_ratio = (
                        learning_policy.atr_filter_ratio
                        if learning_policy.atr_filter_ratio is not None
                        else self.config.atr_breakout_filter_ratio
                    )
                    signal = atr_breakout_signal(
                        symbol,
                        snapshot.candles,
                        current_price=_float_field(dict(snapshot.ticker), "lastPrice"),
                        interval=self.config.atr_breakout_interval,
                        short_period=self.config.atr_breakout_short_period,
                        long_period=self.config.atr_breakout_long_period,
                        multiplier=atr_multiplier,
                        filter_ratio=atr_filter_ratio,
                    )
                else:
                    signal = baseline_signal(
                        symbol,
                        snapshot.indicators,
                        ticker_change_pct=ticker_change,
                        extended=snapshot.extended,
                    )
                if signal.metadata.get("strategy") == "atr_breakout":
                    effective_stop_multiplier = (
                        learning_policy.atr_stop_multiplier
                        if learning_policy.atr_stop_multiplier is not None
                        else self.config.atr_stop_multiplier
                    )
                    signal = replace(
                        signal,
                        metadata={
                            **dict(signal.metadata),
                            "atrStopMultiplier": effective_stop_multiplier,
                            "learningAtrTuning": learning_policy.atr_tuning_enabled,
                        },
                    )
                signals.append(signal.to_dict())
                signal_map[symbol] = signal
                errors.extend(f"{symbol}: {item}" for item in snapshot.source_errors)
            except Exception as exc:
                errors.append(f"market[{symbol}]: {exc.__class__.__name__}: {exc}")

        self.failures.observe_cycle(bool(snapshots) and not errors)
        if errors:
            self._healthy_recovery_cycles = 0
        elif self._persistent_safe_mode:
            self._healthy_recovery_cycles += 1
            if self._healthy_recovery_cycles >= self.config.safe_mode_recovery_cycles:
                self._persistent_safe_mode = False
        safe_mode = self._persistent_safe_mode or self.failures.safe_mode or bool(errors)
        state_for_actions = self.state_store.read()
        self._exit_actions(
            signal_map,
            reconciliation,
            actions,
            errors,
            cycle_id,
            state=state_for_actions,
            signal_strength_floor=learning_policy.min_signal_strength,
            market_snapshots={item.symbol: item for item in snapshots},
        )
        self._protection_actions(
            state_for_actions,
            reconciliation,
            open_orders,
            actions,
            errors,
            cycle_id,
            positions_available=positions_available,
            open_orders_available=open_orders_available,
            market_snapshots={item.symbol: item for item in snapshots},
        )

        # Reconcile confirmed closures before evaluating fresh entries.  A
        # market close or an exchange-side stop is observed one cycle after
        # the position disappears; if cleanup waited until after entry
        # evaluation, that harmless stale local intent would freeze every
        # symbol for an extra minute.  The merge is still conservative (it
        # requires the existing authoritative position/order checks), and a
        # second merge below only persists entries accepted in this cycle.
        state = state_for_actions
        state.pop("stateReadError", None)
        if positions_available and open_orders_available:
            state.pop("manualInterventionRequired", None)
        self._merge_managed_state(
            state,
            reconciliation,
            open_orders,
            actions,
            errors,
            positions_available=positions_available,
            open_orders_available=open_orders_available,
            advance_missing_cycles=True,
            preserve_expected_keys=self._expected_closed_this_cycle,
            account=account,
        )
        if errors:
            safe_mode = True
        entry_reconciliation = reconciliation
        if positions_available:
            entry_reconciliation = reconcile_positions(
                state,
                [item.to_dict() for item in reconciliation.exchange_positions],
                managed_symbols=self._managed_symbols,
            )

        if errors:
            safe_mode = True
        reserved_position_keys: set[str] = set()
        reserved_notional: list[Decimal] = [Decimal("0")]
        reserved_loss: list[Decimal] = [Decimal("0")]
        executable_signals = [
            signal
            for signal in signal_map.values()
            if signal.direction in {"LONG", "SHORT"}
            and signal.strength
            >= max(
                learning_policy.min_signal_strength,
                float(
                    (learning_policy.symbol_thresholds or {}).get(
                        signal.symbol.upper(),
                        learning_policy.min_signal_strength,
                    )
                ),
            )
        ]
        signal_count_scale = _signal_count_scale(
            len(executable_signals),
            reference=self.config.signal_count_reference,
            minimum=self.config.signal_count_min_scale,
        )
        if self.config.max_concurrent_positions > 0:
            available_slots = max(
                0,
                self.config.max_concurrent_positions - len(entry_reconciliation.exchange_positions),
            )
            slot_allocation_scale = (
                min(1.0, available_slots / len(executable_signals))
                if executable_signals
                else 0.0
            )
            allocation_scale = min(slot_allocation_scale, signal_count_scale)
        else:
            # ``0`` explicitly disables the arbitrary count cap.  The risk
            # engine still applies margin, available-balance, per-trade loss,
            # drawdown, symbol-duplication and exchange-rule gates.
            available_slots = len(executable_signals)
            allocation_scale = signal_count_scale
        # Process the strongest valid opportunities first.  The scale above
        # then divides the available risk/notional budget across the current
        # opportunity set instead of letting scan order decide who receives it.
        ordered_signals = sorted(
            signal_map.values(),
            key=lambda signal: (-float(signal.strength), signal.symbol),
        )
        for signal in ordered_signals:
            self._signal_action(
                signal,
                next(item for item in snapshots if item.symbol == signal.symbol),
                account,
                entry_reconciliation,
                safe_mode,
                cycle_id,
                peak_equity,
                actions,
                errors,
                reserved_position_keys,
                allocation_scale,
                learning_policy,
                reserved_notional,
                reserved_loss,
            )
            # A mutation/protection error in one symbol must not allow another
            # symbol to open in the same cycle.
            if errors:
                break
        if errors:
            safe_mode = True

        # A successful MARKET entry can be absent from the position snapshot
        # collected at the beginning of this cycle for a short matching-engine
        # propagation window.  Refresh positions once after accepted entries
        # so the persisted reconciliation does not manufacture a false drift
        # (and one unnecessary minute of global entry freeze).  This is a
        # read-only query; if it is unavailable, the original snapshot remains
        # authoritative and the existing fail-closed reconciliation applies.
        post_reconciliation = reconciliation
        if positions_available and self._managed_updates and self.private_client is not None:
            get_positions = getattr(self.private_client, "get_position_risk", None)
            if callable(get_positions):
                try:
                    refreshed_rows = get_positions()
                    if isinstance(refreshed_rows, list):
                        refresh_state = dict(state)
                        refresh_positions = refresh_state.get("positions")
                        if not isinstance(refresh_positions, dict):
                            refresh_positions = {}
                        refresh_positions = dict(refresh_positions)
                        refresh_positions.update(self._managed_updates)
                        refresh_state["positions"] = refresh_positions
                        post_reconciliation = reconcile_positions(
                            refresh_state,
                            refreshed_rows,
                            managed_symbols=self._managed_symbols,
                        )
                except Exception:
                    # The first private snapshot was already checked before
                    # entry evaluation.  A best-effort refresh must not turn
                    # an otherwise protected entry into a mutation error.
                    post_reconciliation = reconciliation
        # Merge the entries/protection repairs produced above, then derive the
        # final reconciliation used for the persisted gate and audit record.
        # This keeps the decision and the state file consistent even when a
        # position was closed and a new one was accepted in the same minute.
        self._merge_managed_state(
            state,
            post_reconciliation,
            open_orders,
            actions,
            errors,
            positions_available=positions_available,
            open_orders_available=open_orders_available,
            advance_missing_cycles=False,
            preserve_expected_keys=self._expected_closed_this_cycle,
            account=account,
        )
        # A protected position can contain a small pre-existing or exchange-
        # normalized quantity that differs from the original local intent.
        # Adopt exchange truth before deriving the final entry gate; unknown
        # or unprotected drift remains frozen by reconcile_positions.
        if positions_available and open_orders_available:
            self._reconcile_quantity_drift(
                state,
                post_reconciliation,
                open_orders,
                actions,
            )
        if errors:
            safe_mode = True
        final_reconciliation = post_reconciliation
        if positions_available:
            final_reconciliation = reconcile_positions(
                state,
                [item.to_dict() for item in post_reconciliation.exchange_positions],
                managed_symbols=self._managed_symbols,
            )
        # The public/account summary must agree with the decision gate used by
        # each entry evaluation.  A position or order reconciliation drift is
        # a hard freeze for new entries even when the account margin ratio is
        # comfortably below the cutoff; existing exits/protection management
        # continue to run in that state.
        account_health_gate = bool(account) and account.equity > 0
        if account_health_gate and account is not None:
            if not self.config.margin_ratio_only_sizing and peak_equity > 0:
                account_health_gate = account_health_gate and (
                    1.0 - account.equity / peak_equity < self.config.max_drawdown_pct
                )
        open_allowed = (
            bool(account)
            and not safe_mode
            and not errors
            and not self.risk.margin_latch.latched
            and not final_reconciliation.freeze_new_entries
            and account_health_gate
            and (self.config.max_concurrent_positions == 0 or available_slots > 0)
        )
        sizing_plan = {
            "executableSignalCount": len(executable_signals),
            "availableSlots": available_slots,
            "signalCountReference": self.config.signal_count_reference,
            "signalCountScale": signal_count_scale,
            "learningScale": learning_policy.allocation_scale,
            "effectiveAllocationScale": min(allocation_scale, learning_policy.allocation_scale),
        }
        state.update(
            {
                "lastCycleAt": started,
                "lastCycleId": cycle_id,
                "lastSignals": signals,
                "exchangePositions": [item.to_dict() for item in final_reconciliation.exchange_positions],
                "lastReconciliation": final_reconciliation.to_dict(),
                "openOrderCount": len(open_orders),
                "positionSnapshotAvailable": positions_available,
                "openOrderSnapshotAvailable": open_orders_available,
                "positionMode": self.position_mode,
                "openAllowed": open_allowed,
                "sizingPlan": sizing_plan,
                "safeMode": safe_mode,
                "peakEquity": peak_equity,
                "dailyEquity": daily_equity_state,
                "symbolUniverse": resolution.state(mode=self.config.symbol_universe_mode),
                "learning": learning_policy.to_dict(),
            }
        )
        self.state_store.write(state)

        account_record = account.to_dict() if account else {"status": "unavailable"}
        account_record["openAllowed"] = open_allowed
        account_record["dailyEquity"] = daily_equity_metrics
        universe_summary = resolution.summary(
            mode=self.config.symbol_universe_mode,
            threshold=self.config.universe_quote_volume_min,
            batch_size=self.config.universe_batch_size,
        )
        record: dict[str, Any] = {
            "cycleId": cycle_id,
            "startedAt": started,
            "finishedAt": _now(),
            "mode": "autonomous-dry-run" if self.config.dry_run else "autonomous-live",
            "config": self.config.safe_summary(),
            "symbolUniverse": universe_summary,
            "learning": learning_policy.to_dict(),
            "sizingPlan": sizing_plan,
            "dailyEquity": daily_equity_metrics,
            # Keep the health/audit summary small enough for a 60-second live
            # loop. The online learner has its own 100-cycle window; loading
            # 1000 full multi-symbol records here needlessly inflated memory.
            "performanceSummary": summarize_cycles(self.config.log_dir, max_records=200),
            "account": account_record,
            "positions": final_reconciliation.to_dict(),
            "positionMode": self.position_mode,
            "openOrders": {
                "count": len(open_orders),
                "status": "queried" if open_orders_available else "unavailable",
            },
            "safeMode": safe_mode,
            "consecutiveFailures": self.failures.consecutive_failures,
            "snapshots": [item.summary() for item in snapshots],
            "signals": signals,
            "actions": actions,
            "errors": errors,
        }
        self.audit_logger.log_cycle(record)
        if self.health_file:
            self.health_file.write(
                {
                    "status": "degraded" if errors else "ok",
                    "lastCycleAt": record["finishedAt"],
                    "cycleId": cycle_id,
                    "safeMode": safe_mode,
                    "errorCount": len(errors),
                    "openAllowed": open_allowed,
                    "sizingPlan": sizing_plan,
                    "symbolUniverse": universe_summary,
                    "learning": learning_policy.to_dict(),
                    "dailyEquity": daily_equity_metrics,
                }
            )
        return record

    def run_forever(self) -> None:
        if self.lock:
            self.lock.acquire()
        try:
            next_run = time.monotonic()
            while True:
                try:
                    self.run_once()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    message = f"cycle crashed: {exc.__class__.__name__}: {exc}"
                    self._alert("critical", "cycle_crash", message)
                    if self.health_file:
                        self.health_file.write({"status": "crashed", "lastError": message, "time": _now()})
                    # A failed cycle must not terminate supervision or lead to
                    # a rapid retry storm. No mutation is attempted here.
                    bounded_sleep(min(self.config.loop_interval_seconds, 60))
                next_run += self.config.loop_interval_seconds
                now = time.monotonic()
                # If one full-universe cycle already consumed the scheduled
                # period, begin the next scan immediately.  Adding another
                # full 60-second sleep here turned a nominal one-minute loop
                # into a two-to-four-minute exit reaction window.  When the
                # cycle is faster than the interval, retain the normal cadence.
                if next_run <= now:
                    next_run = now
                bounded_sleep(next_run - now)
        finally:
            if self.lock:
                self.lock.release()
