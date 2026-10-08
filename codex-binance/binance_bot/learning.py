"""Bounded online feedback from completed live-cycle outcomes.

This module is deliberately a small statistical controller, not an
unbounded self-modifying strategy.  It only consumes audit records that
contain a submitted bot exit and a same-day change in the account's net cash
PnL (realized PnL plus fees/funding when those fields are available).  With
too few attributable samples it stays neutral.  When recent outcomes
deteriorate it can raise the minimum signal threshold and reduce the
next-entry allocation multiplier.  For ATR breakout entries it can also make
a small, bounded adjustment to the entry multiplier, compression filter, and
ATR stop multiplier after enough attributable ATR trades exist.  These
adjustments only make entries harder or stops tighter than the operator's
baseline; they never increase leverage, account circuit breakers, or
exchange-side order permissions.
"""

from __future__ import annotations

import gzip
import json
import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .review import _tail_records


_FEEDBACK_SYMBOL_RE = re.compile(r"^[A-Z0-9]+$")


def _valid_feedback_symbol(value: object) -> bool:
    return isinstance(value, str) and bool(_FEEDBACK_SYMBOL_RE.fullmatch(value))


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _timestamp(record: Mapping[str, Any]) -> str:
    value = record.get("finishedAt") or record.get("startedAt") or ""
    return str(value)


def _same_utc_day(left: str, right: str) -> bool:
    try:
        ldt = datetime.fromisoformat(left.replace("Z", "+00:00"))
        rdt = datetime.fromisoformat(right.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        # Missing timestamps are not strong enough to attribute a realized
        # PnL delta across a day boundary.
        return False
    return ldt.date() == rdt.date()


def _submitted_exit_count(record: Mapping[str, Any]) -> int:
    actions = record.get("actions")
    if not isinstance(actions, list):
        return 0
    count = 0
    observed = 0
    for action in actions:
        if not isinstance(action, Mapping):
            continue
        if action.get("type") == "exit_evaluation" and action.get("submitted") is True:
            count += 1
        elif (
            action.get("type") == "managed_position_closed_observation"
            and action.get("observed") is True
            and action.get("correlatedExitEvaluation") is not True
        ):
            observed += 1
    # Prefer explicit submitted exits when both appear in the same cycle, so
    # a reversal exit followed by local cleanup is not double-counted.
    return count or observed


def _exit_symbol_counts(record: Mapping[str, Any]) -> dict[str, int]:
    """Return submitted/observed exit counts keyed by symbol.

    A cycle can contain both an explicit signal-reversal close and the later
    observation that its exchange position disappeared. Prefer the explicit
    close in that case so one trade is not taught twice.
    """

    submitted: dict[str, int] = {}
    observed: dict[str, int] = {}
    actions = record.get("actions")
    if not isinstance(actions, list):
        return {}
    for action in actions:
        if not isinstance(action, Mapping):
            continue
        symbol = str(action.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        kind = action.get("type")
        if kind == "exit_evaluation" and action.get("submitted") is True:
            submitted[symbol] = submitted.get(symbol, 0) + 1
        elif (
            kind == "managed_position_closed_observation"
            and action.get("observed") is True
            and action.get("correlatedExitEvaluation") is not True
        ):
            observed[symbol] = observed.get(symbol, 0) + 1
    return submitted or observed


def _realized_by_symbol(account: Mapping[str, Any]) -> dict[str, float] | None:
    """Read the cumulative same-day net-PnL map, with legacy fallback.

    New account snapshots include ``dailyNetPnlBySymbol`` (realized PnL,
    funding and commissions).  Older JSONL records only have the realized-PnL
    map; returning that fallback preserves backwards compatibility.
    """

    raw = account.get("dailyNetPnlBySymbol")
    if not isinstance(raw, Mapping):
        raw = account.get("dailyRealizedPnlBySymbol")
    if not isinstance(raw, Mapping):
        return None
    result: dict[str, float] = {}
    for symbol, value in raw.items():
        amount = _number(value)
        if amount is not None:
            result[str(symbol).upper()] = amount
    return result


def _funding_by_symbol(account: Mapping[str, Any]) -> dict[str, float]:
    """Read the cumulative same-day funding map used with trade audits."""

    raw = account.get("dailyFundingFeeBySymbol")
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, float] = {}
    for symbol, value in raw.items():
        amount = _number(value)
        if amount is not None:
            result[str(symbol).upper()] = amount
    return result


def _net_pnl(account: Mapping[str, Any]) -> float | None:
    """Return cumulative same-day net cash PnL for scalar-only records."""

    explicit = _number(account.get("dailyNetPnl"))
    if explicit is not None:
        return explicit
    fields = (
        "dailyRealizedPnl",
        "dailyFundingFee",
        "dailyCommission",
        "dailyCommissionRebate",
    )
    values = [_number(account.get(name)) for name in fields]
    if all(value is None for value in values):
        return None
    return sum(value or 0.0 for value in values)


def _atr_profile(action: Mapping[str, Any] | None) -> dict[str, float] | None:
    """Extract the effective ATR controls recorded with an entry signal."""

    if not isinstance(action, Mapping):
        return None
    signal = action.get("entrySignal")
    if not isinstance(signal, Mapping):
        return None
    metadata = signal.get("metadata")
    if not isinstance(metadata, Mapping) or metadata.get("strategy") != "atr_breakout":
        return None
    result: dict[str, float] = {}
    for source, target in (
        ("multiplier", "atr_multiplier"),
        ("filterRatio", "atr_filter_ratio"),
        ("atrStopMultiplier", "atr_stop_multiplier"),
    ):
        value = _number(metadata.get(source))
        if value is not None and value > 0.0:
            result[target] = value
    # Older entry metadata did not include the stop multiplier.  The entry
    # remains an ATR sample, but no stop tuning is inferred for that sample.
    return result or None


def _profile_kwargs(profile: Mapping[str, Any] | None) -> dict[str, float]:
    if not isinstance(profile, Mapping):
        return {}
    return {
        key: float(value)
        for key, value in (
            ("atr_multiplier", profile.get("atr_multiplier")),
            ("atr_filter_ratio", profile.get("atr_filter_ratio")),
            ("atr_stop_multiplier", profile.get("atr_stop_multiplier")),
        )
        if _number(value) is not None and float(value) > 0.0
    }


_LEARNING_ACCOUNT_FIELDS = (
    "dailyNetPnl",
    "dailyRealizedPnl",
    "dailyFundingFee",
    "dailyCommission",
    "dailyCommissionRebate",
    "dailyNetPnlBySymbol",
    "dailyRealizedPnlBySymbol",
    "dailyFundingFeeBySymbol",
)


def _compact_learning_record(record: Any) -> dict[str, Any] | None:
    """Keep only fields consumed by :class:`OnlineLearner`.

    A cycle audit also contains hundreds of full market snapshots.  Loading
    those snapshots again for every feedback calculation is unnecessary and
    made a long-running process spend most of a cycle on JSON allocation.  The
    compact form intentionally contains no prices, credentials, or strategy
    fields outside the exit/entry profile needed for attribution.
    """

    if not isinstance(record, Mapping):
        return None
    compact: dict[str, Any] = {}
    for key in ("cycleId", "finishedAt", "startedAt"):
        if key in record:
            compact[key] = record[key]
    account = record.get("account")
    if isinstance(account, Mapping):
        compact_account: dict[str, Any] = {}
        for key in _LEARNING_ACCOUNT_FIELDS:
            if key not in account:
                continue
            value = account[key]
            if key.endswith("BySymbol"):
                if not isinstance(value, Mapping):
                    continue
                compact_account[key] = {
                    str(symbol): amount
                    for symbol, amount in value.items()
                    if _number(amount) is not None
                }
            else:
                compact_account[key] = value
        compact["account"] = compact_account

    raw_actions = record.get("actions")
    compact_actions: list[dict[str, Any]] = []
    if isinstance(raw_actions, list):
        for raw in raw_actions:
            if not isinstance(raw, Mapping):
                continue
            kind = raw.get("type")
            if kind not in {"exit_evaluation", "managed_position_closed_observation"}:
                continue
            action: dict[str, Any] = {"type": kind}
            for key in (
                "symbol",
                "submitted",
                "observed",
                "correlatedExitEvaluation",
                "observationPnlDelta",
            ):
                if key in raw:
                    action[key] = raw[key]
            if kind == "exit_evaluation":
                entry_signal = raw.get("entrySignal")
                metadata = entry_signal.get("metadata") if isinstance(entry_signal, Mapping) else None
                if isinstance(metadata, Mapping):
                    action["entrySignal"] = {
                        "metadata": {
                            key: metadata[key]
                            for key in (
                                "strategy",
                                "multiplier",
                                "filterRatio",
                                "atrStopMultiplier",
                            )
                            if key in metadata
                        }
                    }
                execution = raw.get("execution")
                audit = execution.get("tradeAudit") if isinstance(execution, Mapping) else None
                if isinstance(audit, Mapping):
                    action["execution"] = {
                        "tradeAudit": {
                            key: audit[key]
                            for key in ("status", "netTradePnlExcludingFunding")
                            if key in audit
                        }
                    }
            compact_actions.append(action)
    compact["actions"] = compact_actions
    return compact


@dataclass(frozen=True)
class FeedbackSample:
    cycle_id: str
    timestamp: str
    realized_pnl_delta: float
    exit_count: int
    symbol: str | None = None
    atr_multiplier: float | None = None
    atr_filter_ratio: float | None = None
    atr_stop_multiplier: float | None = None

    @property
    def win(self) -> bool:
        return self.realized_pnl_delta > 0.0

    @property
    def loss(self) -> bool:
        return self.realized_pnl_delta < 0.0

    def to_dict(self) -> dict[str, Any]:
        result = {
            "cycleId": self.cycle_id,
            "timestamp": self.timestamp,
            "realizedPnlDelta": self.realized_pnl_delta,
            "exitCount": self.exit_count,
            "outcome": "win" if self.win else "loss" if self.loss else "flat",
        }
        if self.symbol:
            result["symbol"] = self.symbol
        if self.atr_multiplier is not None:
            result["atrMultiplier"] = self.atr_multiplier
        if self.atr_filter_ratio is not None:
            result["atrFilterRatio"] = self.atr_filter_ratio
        if self.atr_stop_multiplier is not None:
            result["atrStopMultiplier"] = self.atr_stop_multiplier
        return result


@dataclass(frozen=True)
class LearningPolicy:
    enabled: bool
    sample_count: int
    wins: int
    losses: int
    win_rate: float | None
    realized_pnl: float
    average_pnl: float | None
    loss_streak: int
    min_signal_strength: float
    allocation_scale: float
    confidence: str
    reason: str
    last_sample_at: str | None = None
    # Symbol-specific entry floors are deliberately sparse and conservative:
    # they are emitted only after multiple attributable outcomes for the same
    # symbol.  A missing symbol keeps the global policy unchanged.
    symbol_thresholds: dict[str, float] | None = None
    atr_tuning_enabled: bool = False
    atr_multiplier: float | None = None
    atr_filter_ratio: float | None = None
    atr_stop_multiplier: float | None = None
    atr_tuning_sample_count: int = 0
    atr_tuning_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "sampleCount": self.sample_count,
            "wins": self.wins,
            "losses": self.losses,
            "winRate": self.win_rate,
            "realizedPnl": self.realized_pnl,
            # Keep the legacy field for readers of older audit files, while
            # making the actual feedback basis explicit to operators.
            "netPnl": self.realized_pnl,
            "pnlBasis": "realized_plus_fees_funding",
            "averagePnl": self.average_pnl,
            "lossStreak": self.loss_streak,
            "minSignalStrength": self.min_signal_strength,
            "allocationScale": self.allocation_scale,
            "confidence": self.confidence,
            "reason": self.reason,
            "lastSampleAt": self.last_sample_at,
            "symbolThresholds": dict(sorted((self.symbol_thresholds or {}).items())),
            "atrTuningEnabled": self.atr_tuning_enabled,
            "atrMultiplier": self.atr_multiplier,
            "atrFilterRatio": self.atr_filter_ratio,
            "atrStopMultiplier": self.atr_stop_multiplier,
            "atrTuningSampleCount": self.atr_tuning_sample_count,
            "atrTuningReason": self.atr_tuning_reason,
        }


class OnlineLearner:
    """Read bounded audit history and derive a conservative entry policy."""

    def __init__(
        self,
        log_dir: Path,
        *,
        enabled: bool,
        base_min_signal_strength: float,
        min_samples: int = 8,
        window_cycles: int = 100,
        max_threshold_add: float = 0.1,
        min_allocation_scale: float = 0.25,
        atr_tuning_enabled: bool = False,
        atr_min_samples: int = 6,
        base_atr_multiplier: float = 2.5,
        base_atr_filter_ratio: float = 1.0,
        base_atr_stop_multiplier: float = 1.0,
    ) -> None:
        self.log_dir = log_dir
        self.enabled = bool(enabled)
        self.base_min_signal_strength = min(1.0, max(0.0, float(base_min_signal_strength)))
        self.min_samples = max(1, int(min_samples))
        self.window_cycles = max(self.min_samples + 1, int(window_cycles))
        self.max_threshold_add = min(0.3, max(0.0, float(max_threshold_add)))
        self.min_allocation_scale = min(1.0, max(0.1, float(min_allocation_scale)))
        self.atr_tuning_enabled = bool(atr_tuning_enabled)
        self.atr_min_samples = max(3, int(atr_min_samples))
        self.base_atr_multiplier = self._finite_positive(base_atr_multiplier, 2.5)
        self.base_atr_filter_ratio = self._finite_positive(base_atr_filter_ratio, 1.0)
        self.base_atr_stop_multiplier = self._finite_positive(base_atr_stop_multiplier, 1.0)
        self._cache_signature: tuple[tuple[str, int, int], ...] | None = None
        self._cache_policy: LearningPolicy | None = None
        # A completed gzip archive is immutable during a live day.  Keep its
        # bounded tail in memory so ``policy()`` does not decompress hundreds
        # of megabytes again every cycle just because today's JSONL changed.
        # The file signature is part of the key, so a replaced/rotated archive
        # is decoded once and stale entries are discarded below.
        self._archive_record_cache: dict[
            tuple[str, int, int, int], tuple[dict[str, Any], ...]
        ] = {}

    @staticmethod
    def _finite_positive(value: Any, fallback: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return fallback
        return number if math.isfinite(number) and number > 0.0 else fallback

    def _paths_signature(self) -> tuple[tuple[str, int, int], ...]:
        result: list[tuple[str, int, int]] = []
        try:
            paths = sorted(
                set(self.log_dir.glob("cycles-*.jsonl"))
                | set(self.log_dir.glob("cycles-*.jsonl.gz"))
            )
        except OSError:
            return ()
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            result.append((str(path), int(stat.st_mtime_ns), int(stat.st_size)))
        return tuple(result)

    def _records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        max_records = max(1, self.window_cycles + 1)
        try:
            paths = sorted(
                set(self.log_dir.glob("cycles-*.jsonl"))
                | set(self.log_dir.glob("cycles-*.jsonl.gz"))
            )
        except OSError:
            return records
        active_archive_keys: set[tuple[str, int, int, int]] = set()
        for path in paths:
            try:
                stat = path.stat()
                archive_key = (
                    str(path),
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                    max_records,
                )
                if path.name.endswith(".gz"):
                    active_archive_keys.add(archive_key)
                    cached_tail = self._archive_record_cache.get(archive_key)
                    if cached_tail is None:
                        # gzip streams cannot seek from the end efficiently,
                        # so retain only the last ``max_records`` decoded
                        # records while the archive is decoded once.
                        tail: deque[dict[str, Any]] = deque(maxlen=max_records)
                        with gzip.open(path, "rt", encoding="utf-8") as handle:
                            for line in handle:
                                try:
                                    value = json.loads(line)
                                except (TypeError, json.JSONDecodeError):
                                    continue
                                compact = _compact_learning_record(value)
                                if compact is not None:
                                    tail.append(compact)
                        cached_tail = tuple(tail)
                        self._archive_record_cache[archive_key] = cached_tail
                    records.extend(cached_tail)
                else:
                    for value in _tail_records(path, max_records):
                        compact = _compact_learning_record(value)
                        if compact is not None:
                            records.append(compact)
            except (OSError, ValueError):
                continue
        if self._archive_record_cache:
            self._archive_record_cache = {
                key: value
                for key, value in self._archive_record_cache.items()
                if key in active_archive_keys
            }
        records.sort(key=_timestamp)
        # Keep one extra record so the first selected cycle can compare its
        # realized PnL with the immediately preceding cycle.
        return records[-(self.window_cycles + 1) :]

    def _samples(self, records: Iterable[Mapping[str, Any]]) -> list[FeedbackSample]:
        samples: list[FeedbackSample] = []
        previous_account: Mapping[str, Any] | None = None
        previous_timestamp = ""
        previous_by_symbol: dict[str, float] | None = None
        previous_funding_by_symbol: dict[str, float] | None = None
        pending: list[dict[str, Any]] = []
        # A direct MARKET close is audited in its exit_evaluation cycle, then
        # the exchange position disappears one cycle later.  Older records do
        # not carry correlatedExitEvaluation, so retain a short-lived symbol
        # memory to avoid teaching that same realized delta twice.  A fresh
        # direct audit for the symbol resets the window for a legitimate
        # re-entry/re-exit.
        recent_audited_symbols: dict[str, int] = {}
        for record in records:
            account = record.get("account")
            timestamp = _timestamp(record)
            if not isinstance(account, Mapping):
                continue
            current_realized = _net_pnl(account)
            if current_realized is None:
                previous_account = account
                previous_timestamp = timestamp
                continue
            current_by_symbol = _realized_by_symbol(account)
            current_funding_by_symbol = _funding_by_symbol(account)
            exits = _submitted_exit_count(record)
            exit_symbols = _exit_symbol_counts(record)
            actions = record.get("actions")
            profiles_by_symbol: dict[str, dict[str, float]] = {}
            if isinstance(actions, list):
                for action in actions:
                    if not isinstance(action, Mapping):
                        continue
                    symbol = str(action.get("symbol") or "").strip().upper()
                    profile = _atr_profile(action)
                    if symbol and profile and symbol not in profiles_by_symbol:
                        profiles_by_symbol[symbol] = profile
            submitted_symbols = {
                str(action.get("symbol") or "").strip().upper()
                for action in actions
                if isinstance(action, Mapping)
                and action.get("type") == "exit_evaluation"
                and action.get("submitted") is True
                and str(action.get("symbol") or "").strip()
            } if isinstance(actions, list) else set()
            observed_symbols = {
                str(action.get("symbol") or "").strip().upper()
                for action in actions
                if isinstance(action, Mapping)
                and action.get("type") == "managed_position_closed_observation"
                and action.get("observed") is True
                and action.get("correlatedExitEvaluation") is not True
                and str(action.get("symbol") or "").strip()
            } if isinstance(actions, list) else set()
            # Only suppress observation-only records.  If the same cycle also
            # has a new explicit exit for this symbol, its direct audit must
            # remain eligible for learning.
            suppressed_observation_count = 0
            for symbol in observed_symbols - submitted_symbols:
                if recent_audited_symbols.get(symbol, 0) > 0:
                    exit_symbols.pop(symbol, None)
                    suppressed_observation_count += 1
            if suppressed_observation_count:
                # When the per-symbol map is unavailable, the scalar fallback
                # otherwise turns these suppressed observations into a
                # second combined sample with symbol=None.
                exits = max(0, exits - suppressed_observation_count)
            # Binance may publish the realized income one polling cycle after
            # the market close.  First settle pending exits from earlier
            # cycles, allowing a short bounded look-ahead instead of teaching
            # from a zero delta at the close cycle itself.
            still_pending: list[dict[str, Any]] = []
            settled_symbols: set[str] = set()
            settled_scalar = False
            for item in pending:
                created_at = str(item.get("timestamp", ""))
                if not _same_utc_day(timestamp, created_at):
                    continue
                symbol = str(item.get("symbol") or "").upper() or None
                baseline_map = item.get("baselineBySymbol")
                if (
                    symbol
                    and current_by_symbol is not None
                    and isinstance(baseline_map, Mapping)
                ):
                    baseline_value = _number(baseline_map.get(symbol))
                    delta = current_by_symbol.get(symbol, 0.0) - (baseline_value or 0.0)
                else:
                    baseline = _number(item.get("baseline"))
                    if baseline is None:
                        continue
                    delta = current_realized - baseline
                if abs(delta) > 1e-12:
                    samples.append(
                        FeedbackSample(
                            cycle_id=str(item.get("cycleId", "")),
                            timestamp=timestamp,
                            realized_pnl_delta=delta,
                            exit_count=int(item.get("exitCount", 1)),
                            symbol=symbol,
                            **_profile_kwargs(item.get("atrProfile")),
                        )
                    )
                    if symbol:
                        settled_symbols.add(symbol)
                    else:
                        settled_scalar = True
                    continue
                waits = int(item.get("waits", 0)) + 1
                if waits < 3:
                    item["waits"] = waits
                    still_pending.append(item)
            pending = still_pending

            # New close records contain either exchange user-trade evidence
            # keyed by orderId, or an approximate same-symbol delta captured
            # when an exchange-side protection order made the position
            # disappear. Prefer these close-scoped outcomes over a cumulative
            # symbol delta; direct market closes alone receive a separate
            # funding adjustment.
            audited_symbols: set[str] = set()
            audited_action_count = 0
            if isinstance(actions, list):
                for action in actions:
                    if not isinstance(action, Mapping):
                        continue
                    symbol = str(action.get("symbol") or "").strip().upper()
                    kind = action.get("type")
                    if kind == "exit_evaluation":
                        if action.get("submitted") is not True:
                            continue
                        execution = action.get("execution")
                        audit = execution.get("tradeAudit") if isinstance(execution, Mapping) else None
                        if not isinstance(audit, Mapping) or audit.get("status") != "filled":
                            continue
                        audited_pnl = _number(audit.get("netTradePnlExcludingFunding"))
                        if audited_pnl is None or not symbol:
                            continue
                        funding_delta = 0.0
                        if previous_funding_by_symbol is not None:
                            funding_delta = current_funding_by_symbol.get(symbol, 0.0) - previous_funding_by_symbol.get(symbol, 0.0)
                        sample_pnl = audited_pnl + funding_delta
                    elif kind == "managed_position_closed_observation":
                        # STOP/TP/Trailing Algo closes have no local
                        # exit_evaluation. The observation delta already
                        # includes fees/funding, so do not add them again.
                        if (
                            action.get("observed") is not True
                            or action.get("correlatedExitEvaluation") is True
                            or recent_audited_symbols.get(symbol, 0) > 0
                        ):
                            continue
                        sample_pnl = _number(action.get("observationPnlDelta"))
                        # A zero delta can be the cycle immediately after a
                        # protection trigger, before Binance publishes the
                        # realized income.  Leave it to the bounded pending
                        # cumulative fallback below instead of teaching a
                        # flat sample and suppressing the later update.
                        if sample_pnl is None or not symbol or abs(sample_pnl) <= 1e-12:
                            continue
                    else:
                        continue
                    samples.append(
                        FeedbackSample(
                            cycle_id=str(record.get("cycleId", "")),
                            timestamp=timestamp,
                            realized_pnl_delta=sample_pnl,
                            exit_count=1,
                            symbol=symbol,
                            **_profile_kwargs(_atr_profile(action)),
                        )
                    )
                    audited_symbols.add(symbol)
                    audited_action_count += 1
                    recent_audited_symbols[symbol] = 3
            if audited_symbols:
                # A pending cumulative fallback for the same symbol is now
                # superseded by the direct order audit; discard it before it
                # can be counted again after its three-cycle wait.
                pending = [
                    item
                    for item in pending
                    if str(item.get("symbol") or "").strip().upper() not in audited_symbols
                ]

            previous_realized = (
                _net_pnl(previous_account)
                if previous_account is not None and _same_utc_day(timestamp, previous_timestamp)
                else None
            )
            if exit_symbols and current_by_symbol is not None and previous_by_symbol is not None:
                # Prefer the exchange-provided cumulative per-symbol realized
                # PnL map. This prevents an exit on one symbol from inheriting
                # another symbol's profit/loss in the same cycle.
                for symbol, exit_count in exit_symbols.items():
                    if symbol in audited_symbols:
                        continue
                    if symbol in settled_symbols:
                        delta = 0.0
                    else:
                        delta = current_by_symbol.get(symbol, 0.0) - previous_by_symbol.get(symbol, 0.0)
                    if abs(delta) > 1e-12:
                        samples.append(
                            FeedbackSample(
                                cycle_id=str(record.get("cycleId", "")),
                                timestamp=timestamp,
                                realized_pnl_delta=delta,
                                exit_count=exit_count,
                                symbol=symbol,
                                **_profile_kwargs(profiles_by_symbol.get(symbol)),
                            )
                        )
                    else:
                        pending.append(
                            {
                                "cycleId": str(record.get("cycleId", "")),
                                "timestamp": timestamp,
                                "baselineBySymbol": dict(current_by_symbol),
                            "symbol": symbol,
                            "exitCount": exit_count,
                            "atrProfile": profiles_by_symbol.get(symbol),
                            "waits": 0,
                            }
                        )
            else:
                # A direct user-trade audit or a close-scoped protection
                # observation is already a complete sample.  Do not let the
                # scalar cumulative fallback teach the same exit a second
                # time when the account snapshot has no per-symbol map.
                remaining_exits = max(0, exits - audited_action_count)
                if not remaining_exits:
                    previous_account = account
                    previous_timestamp = timestamp
                    previous_by_symbol = current_by_symbol
                    previous_funding_by_symbol = current_funding_by_symbol
                    recent_audited_symbols = {
                        symbol: remaining - 1
                        for symbol, remaining in recent_audited_symbols.items()
                        if remaining > 1
                    }
                    continue
                previous_realized = (
                    _net_pnl(previous_account)
                    if previous_account is not None and _same_utc_day(timestamp, previous_timestamp)
                    else None
                )
                immediate_delta = (
                    current_realized - previous_realized
                    if previous_realized is not None
                    else 0.0
                )
                # If a delayed sample was settled in this same cycle, the
                # scalar delta may contain both the old and new exits. Defer
                # the new exits to the next income change instead of counting
                # that combined delta twice.
                if abs(immediate_delta) > 1e-12 and not settled_scalar:
                    samples.append(
                        FeedbackSample(
                            cycle_id=str(record.get("cycleId", "")),
                            timestamp=timestamp,
                            realized_pnl_delta=immediate_delta,
                            exit_count=remaining_exits,
                            **(
                                _profile_kwargs(next(iter(profiles_by_symbol.values())))
                                if len(profiles_by_symbol) == 1
                                else {}
                            ),
                        )
                    )
                else:
                    pending.append(
                        {
                            "cycleId": str(record.get("cycleId", "")),
                            "timestamp": timestamp,
                            "baseline": current_realized,
                            "exitCount": remaining_exits,
                            "atrProfile": (
                                next(iter(profiles_by_symbol.values()))
                                if len(profiles_by_symbol) == 1
                                else None
                            ),
                            "waits": 0,
                        }
                    )
            previous_account = account
            previous_timestamp = timestamp
            previous_by_symbol = current_by_symbol
            previous_funding_by_symbol = current_funding_by_symbol
            recent_audited_symbols = {
                symbol: remaining - 1
                for symbol, remaining in recent_audited_symbols.items()
                if remaining > 1
            }
        return samples[-self.window_cycles :]

    def _atr_tuning(
        self,
        samples: Iterable[FeedbackSample],
    ) -> tuple[float | None, float | None, float | None, int, str]:
        """Derive a conservative ATR profile from attributable ATR exits.

        Exploration is intentionally not allowed to loosen the configured
        baseline.  A negative ATR sample window can therefore demand more
        displacement (higher entry multiplier), a deeper compression
        requirement (lower short/long ratio), and a tighter stop.  Positive
        or mixed evidence restores the baseline instead of increasing risk.
        """

        if not self.atr_tuning_enabled:
            return None, None, None, 0, "ATR 参数调优未启用"
        atr_samples = [
            sample
            for sample in samples
            if sample.atr_multiplier is not None and sample.atr_filter_ratio is not None
        ]
        count = len(atr_samples)
        base = (
            self.base_atr_multiplier,
            self.base_atr_filter_ratio,
            self.base_atr_stop_multiplier,
        )
        if count < self.atr_min_samples:
            return (*base, count, f"ATR可归因样本不足 {count}/{self.atr_min_samples}，保持基线")
        total = sum(sample.realized_pnl_delta for sample in atr_samples)
        average = total / count
        wins = sum(1 for sample in atr_samples if sample.win)
        win_rate = wins / count
        # A small negative mean on a tiny notional can be noise; require both
        # negative net cash and a non-positive win-rate tilt before tightening.
        if total < -1e-9 and (win_rate < 0.5 or average < -1e-6):
            multiplier = min(self.base_atr_multiplier + 0.5, self.base_atr_multiplier + 0.25)
            filter_ratio = max(0.8, self.base_atr_filter_ratio - 0.05)
            stop_multiplier = max(0.5, self.base_atr_stop_multiplier - 0.25)
            reason = (
                f"ATR样本偏弱（{count}笔，胜率{win_rate:.1%}，均值{average:.6g}），"
                "收紧突破与止损参数"
            )
            return multiplier, filter_ratio, stop_multiplier, count, reason
        return (*base, count, f"ATR样本中性或为正（{count}笔，胜率{win_rate:.1%}），保持基线")

    def _neutral(
        self,
        *,
        confidence: str,
        reason: str,
        sample_count: int = 0,
        samples: Iterable[FeedbackSample] = (),
    ) -> LearningPolicy:
        atr_multiplier, atr_filter_ratio, atr_stop_multiplier, atr_count, atr_reason = self._atr_tuning(samples)
        return LearningPolicy(
            enabled=self.enabled,
            sample_count=sample_count,
            wins=0,
            losses=0,
            win_rate=None,
            realized_pnl=0.0,
            average_pnl=None,
            loss_streak=0,
            min_signal_strength=self.base_min_signal_strength,
            allocation_scale=1.0,
            confidence=confidence,
            reason=reason,
            symbol_thresholds={},
            atr_tuning_enabled=self.atr_tuning_enabled,
            atr_multiplier=atr_multiplier,
            atr_filter_ratio=atr_filter_ratio,
            atr_stop_multiplier=atr_stop_multiplier,
            atr_tuning_sample_count=atr_count,
            atr_tuning_reason=atr_reason,
        )

    def _symbol_thresholds(self, samples: Iterable[FeedbackSample]) -> dict[str, float]:
        """Derive bounded per-symbol entry floors from attributable outcomes.

        This is intentionally slower to react than the global controller: a
        symbol needs at least two realized samples, and only a negative net
        result or a clear loss majority can tighten it.  No symbol is hard
        blocked, and the threshold never exceeds 0.75, leaving room for a
        genuinely strong signal to recover after a poor short sample window.
        """

        by_symbol: dict[str, list[float]] = defaultdict(list)
        for sample in samples:
            symbol = str(sample.symbol or "").strip().upper()
            # Historical logs can contain malformed symbols from an older
            # universe snapshot.  Keep those trades in the global PnL sample,
            # but never create a per-symbol threshold for a value that could
            # not be a valid Binance identifier.
            if symbol and _valid_feedback_symbol(symbol):
                by_symbol[symbol].append(float(sample.realized_pnl_delta))
        result: dict[str, float] = {}
        for symbol, values in by_symbol.items():
            if len(values) < 2:
                continue
            net = sum(values)
            losses = sum(1 for value in values if value < 0.0)
            loss_ratio = losses / len(values)
            if net >= -1e-9 and loss_ratio < 0.6:
                continue
            if net < -1e-9 or loss_ratio >= 0.6:
                result[symbol] = min(
                    0.75,
                    max(self.base_min_signal_strength, self.base_min_signal_strength + self.max_threshold_add),
                )
        return result

    def policy(self) -> LearningPolicy:
        if not self.enabled:
            return self._neutral(confidence="disabled", reason="连续学习已关闭")
        signature = self._paths_signature()
        if signature == self._cache_signature and self._cache_policy is not None:
            return self._cache_policy
        records = self._records()
        samples = self._samples(records)
        if len(samples) < self.min_samples:
            policy = self._neutral(
                confidence="insufficient_data",
                reason=f"可归因平仓样本不足 {len(samples)}/{self.min_samples}，保持基础策略",
                sample_count=len(samples),
                samples=samples,
            )
            self._cache_signature = signature
            self._cache_policy = policy
            return policy

        wins = sum(1 for sample in samples if sample.win)
        losses = sum(1 for sample in samples if sample.loss)
        realized = sum(sample.realized_pnl_delta for sample in samples)
        average = realized / len(samples)
        win_rate = wins / len(samples) if samples else None
        loss_streak = 0
        for sample in reversed(samples):
            if sample.loss:
                loss_streak += 1
            else:
                break

        threshold = self.base_min_signal_strength
        allocation = 1.0
        if loss_streak >= 3:
            threshold += self.max_threshold_add
            allocation = self.min_allocation_scale
            reason = "近期连续亏损，提升信号门槛并降低新仓位分配"
            confidence = "protective"
        elif win_rate is not None and win_rate < 0.5 and realized < 0.0:
            # A negative recent sample set is enough to remove marginal
            # 0.50--0.55 votes; waiting for a three-loss streak or a sub-40%
            # win rate was too slow for a high-turnover account and allowed
            # repeated minimum-size entries while the edge was deteriorating.
            threshold += self.max_threshold_add
            allocation = self.min_allocation_scale
            reason = "近期胜率与已实现盈亏偏弱，收紧入场并降至学习分配下限"
            confidence = "cautious"
        elif win_rate is not None and win_rate >= 0.6 and realized > 0.0:
            # Good outcomes restore the configured baseline only.  They never
            # lower the configured threshold or increase risk above baseline.
            reason = "近期结果为正，保持配置基线，不放大风险"
            confidence = "positive"
        else:
            reason = "近期结果中性，保持配置基线"
            confidence = "neutral"

        threshold = min(1.0, max(self.base_min_signal_strength, threshold))
        allocation = min(1.0, max(self.min_allocation_scale, allocation))
        atr_multiplier, atr_filter_ratio, atr_stop_multiplier, atr_count, atr_reason = self._atr_tuning(samples)
        policy = LearningPolicy(
            enabled=True,
            sample_count=len(samples),
            wins=wins,
            losses=losses,
            win_rate=win_rate,
            realized_pnl=realized,
            average_pnl=average,
            loss_streak=loss_streak,
            min_signal_strength=threshold,
            allocation_scale=allocation,
            confidence=confidence,
            reason=reason,
            last_sample_at=samples[-1].timestamp if samples else None,
            symbol_thresholds=self._symbol_thresholds(samples),
            atr_tuning_enabled=self.atr_tuning_enabled,
            atr_multiplier=atr_multiplier,
            atr_filter_ratio=atr_filter_ratio,
            atr_stop_multiplier=atr_stop_multiplier,
            atr_tuning_sample_count=atr_count,
            atr_tuning_reason=atr_reason,
        )
        self._cache_signature = signature
        self._cache_policy = policy
        return policy
