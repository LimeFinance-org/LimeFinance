"""S2 模型引擎：聪明钱 + 平台策略信号发现，持仓监控与平仓判定。

流程：
1. 每 ``scan_interval_seconds``（默认 60s）扫描两类信号（聪明钱 / 平台策略），
   达标的新信号记录开仓价（信号触发价），分配信号编号 ``s2-N`` 并推送 Telegram。
2. 每 ``monitor_interval_seconds``（默认 10s）拉取 tracker 持仓数据
   （聪明钱 tagType=2 / KOL tagType=1，1 分钟窗口），对比开仓快照：
   大户/KOL 持仓显著下降或出现卖出 → 触发平仓。
3. DEV（创建人）：开仓时从代币元数据取 creatorAddress，定期查其钱包持仓，
   持仓显著下降同样触发平仓。
4. 平仓推送引用开仓信号编号，并计算 (平仓价 - 开仓价) / 开仓价 的收益率。

所有阈值均可通过 S2Config 调整；信号仅供参考，DYOR。
"""

from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

from .client import Web3APIError
from .models import parse_signal, score_signal
from .s2_client import S2Client, TAG_KOL, TAG_SMART_MONEY

BEIJING = timezone(timedelta(hours=8))


def _fmt_price(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"${f'{number:.10f}'.rstrip('0').rstrip('.')}"


def _fmt_qty(value: Any) -> str:
    """持仓数量格式（无 $，代币数量可能很大）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"{number / 1_000:.2f}K"
    return f"{number:.4f}"


def _now_beijing() -> str:
    return datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M")


def _resolve_state_path(relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute():
        return path
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / path
    return Path(__file__).resolve().parent.parent / path


@dataclass(frozen=True)
class S2Config:
    """S2 引擎配置（与 config.json 的 s2 段一一对应）。"""

    chain_id: str = "CT_501"
    scan_interval_seconds: int = 30
    monitor_interval_seconds: int = 5
    smy_enabled: bool = True
    smy_page_size: int = 20
    meme_page_size: int = 30
    # 聪明钱信号达标门槛（与 S1 一致）
    smy_min_score: float = 7.5
    smy_min_smart_money: int = 3
    # 平台策略信号达标门槛
    meme_min_win_rate: float = 0.8
    meme_min_golden_rate: float = 0.05
    # 平台策略额外过滤：只保留刚发射（≤N 分钟）且有聪明钱/KOL 流入的币
    meme_max_launch_age_minutes: int = 20
    meme_min_inflow_holders: int = 1
    # 持仓监控（无持仓数量上限）
    sell_ratio: float = 0.5
    min_sell_count: int = 1
    whale_exit_enabled: bool = True
    dev_poll_interval_seconds: int = 5
    tracker_token_size: int = 70
    # 信号新鲜度：触发时间超过 N 秒的旧信号直接过滤，不推送
    max_signal_age_seconds: int = 30
    # DEV 减仓需价格确认：持仓下降时要求价格同步下跌超过该比例（负值）才平仓；
    # 新币 DEV 常有转移/加池子等持仓骤降但价格无反应的操作，避免误报
    dev_price_confirm_drop_pct: float = -10.0
    # 大户/聪明钱减仓需价格确认：聪明钱快进快出是常态，
    # 持仓下降但价格未同步下跌（超过该负值比例）不视为跑路
    holders_price_confirm_drop_pct: float = -5.0
    # Telegram
    telegram_enabled: bool = False
    telegram_bot_url: str = ""
    telegram_chat_id: int | str | None = None
    telegram_message_thread_id: int | None = None
    state_file: str = "state/s2_state.json"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "S2Config":
        known = {name for name in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{key: value for key, value in data.items() if key in known and value is not None})


class S2Engine:
    """S2 信号发现 + 持仓监控 + 平仓判定的主引擎。"""

    def __init__(
        self,
        client: S2Client,
        config: S2Config,
        *,
        notifier: Any = None,
        executor: Any = None,
        printer: Any = print,
    ) -> None:
        self.client = client
        self.config = config
        self.notifier = notifier
        self.executor = executor
        self.printer = printer
        self._lock = threading.Lock()  # 保护状态文件写入（交易线程与主循环并发）
        self._running = True
        self._wallet_address = ""  # 钱包地址缓存（首次查价时解析）
        self.state_file = _resolve_state_path(config.state_file)
        self._state: dict[str, Any] = {
            "next_signal_id": 10001,
            "positions": {},
            "seen_signals": {},
            "discarded_contracts": {},
            "closed_positions": [],
        }
        self._load_state()
        # 重启后：历史观察期持仓转为待补推（开仓消息未发过）；
        # 交易中途被杀（pending_trade）的持仓补推信号消息（交易不再重试，避免重复下单）
        for position in self.positions.values():
            if position.get("observing"):
                position.pop("observing", None)
                position["open_pending"] = True
                position["pending_open_message"] = format_open_message(position)
            elif position.get("pending_trade"):
                position.pop("pending_trade", None)
                position["open_pending"] = True
                position["pending_open_message"] = format_open_message(position)
            # 有真实交易记录但没挂止盈单的（报错但可能已成交的游离仓）：自动补挂
            if (
                position.get("trade")
                and not position.get("take_profit_strategy_id")
                and not position.get("pending_tp")
            ):
                position["pending_tp"] = True
                position["last_tp_check"] = 0.0
                position["tp_retry_count"] = 0
            position["last_dev_poll"] = 0.0
        # 高频价格监控线程：记录持仓峰值（统计信号爆发力）+ 移动止盈判断
        self._trail_thread: threading.Thread | None = None
        if self.executor is not None:
            self._trail_thread = threading.Thread(target=self._trailing_monitor_loop, daemon=True)
            self._trail_thread.start()
            if getattr(self.executor.config, "trailing_enabled", False):
                self.printer("移动止盈监控已启动（高频查价 +30% 激活 / 回撤 10% 卖出 / +50% 直接止盈）")

    # ---- 状态持久化 ----

    def _load_state(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            self._state = {
                "next_signal_id": int(data.get("next_signal_id", 10001)),
                "positions": data.get("positions") if isinstance(data.get("positions"), dict) else {},
                "seen_signals": data.get("seen_signals") if isinstance(data.get("seen_signals"), dict) else {},
                "discarded_contracts": data.get("discarded_contracts") if isinstance(data.get("discarded_contracts"), dict) else {},
                "closed_positions": data.get("closed_positions") if isinstance(data.get("closed_positions"), list) else [],
            }

    def _save_state(self) -> None:
        with self._lock:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")

    @property
    def positions(self) -> dict[str, dict[str, Any]]:
        return self._state["positions"]

    # ---- 主循环 ----

    def run_forever(self) -> None:
        self.printer(f"S2 引擎启动: 链={self.config.chain_id} 信号扫描每{self.config.scan_interval_seconds}s 持仓监控每{self.config.monitor_interval_seconds}s")
        # 启动基线：把当前所有信号标记为已见，只等待启动之后的新信号（失败重试直到成功）
        while True:
            try:
                self.baseline_scan()
                break
            except (Web3APIError, ValueError, OSError) as exc:
                self.printer(f"信号基线建立失败，5 秒后重试: {exc.__class__.__name__}: {exc}")
                time.sleep(5.0)
        last_scan = 0.0
        last_monitor = 0.0
        scan_in_progress = False
        while True:
            now = time.monotonic()
            if not scan_in_progress and now - last_scan >= self.config.scan_interval_seconds:
                last_scan = now
                scan_in_progress = True
                try:
                    self.scan_signals()
                except (Web3APIError, ValueError, OSError) as exc:
                    self.printer(f"[{_now_beijing()}] 信号扫描失败: {exc.__class__.__name__}: {exc}")
                finally:
                    scan_in_progress = False
            if self.positions and now - last_monitor >= self.config.monitor_interval_seconds:
                last_monitor = now
                try:
                    self.monitor_positions()
                except (Web3APIError, ValueError, OSError) as exc:
                    self.printer(f"[{_now_beijing()}] 持仓监控失败: {exc.__class__.__name__}: {exc}")
            time.sleep(1.0)

    def baseline_scan(self) -> None:
        """启动时把当前信号列表全部标记为已见（基线），旧的信号不推送。

        失败时抛异常，由 run_forever 重试。
        """
        raw_smy = self.client.get_smart_money_signals(self.config.chain_id, page_size=100)
        for item in raw_smy:
            self._state["seen_signals"].setdefault(f"SM:{item.get('signalId')}", _now_beijing())
        raw_meme = self.client.get_platform_signals(self.config.chain_id, page_size=100)
        for item in raw_meme:
            self._state["seen_signals"].setdefault(f"MEME:{item.get('signalId')}", _now_beijing())
        self._save_state()
        self.printer(
            f"已建立信号基线: {len(raw_smy)} 条聪明钱 + {len(raw_meme)} 条平台策略"
            f"（启动前的旧信号不会推送，等待新信号）"
        )

    # ---- 信号发现 ----

    def _is_recent_launch_with_inflow(
        self,
        contract: str,
        smy_map: dict[str, Any],
        kol_map: dict[str, Any],
    ) -> bool:
        """平台策略币过滤：需同时满足「刚发射」且「有大户/聪明钱流入」。

        数据来自 tracker（聪明钱/KOL 持仓列表，含 launchTime 与地址级
        买入流入信息），一次拉取复用。
        """
        token = smy_map.get(contract) or kol_map.get(contract)
        if token is None:
            return False
        launch_ms = _as_int(token.get("launchTime"))
        if self.config.meme_max_launch_age_minutes > 0 and launch_ms > 0:
            age_minutes = (time.time() * 1000 - launch_ms) / 60000
            if age_minutes > self.config.meme_max_launch_age_minutes:
                return False
        count = 0
        for holder in token.get("addressList") or []:
            if not isinstance(holder, dict):
                continue
            buy = _as_int(holder.get("buyCount"))
            inflow = _as_float(holder.get("inflow"))
            if (buy and buy > 0) or (inflow and inflow > 0):
                count += 1
        return count >= self.config.meme_min_inflow_holders

    def _is_fresh(self, trigger_time_ms: Any) -> bool:
        """信号触发时间距今不超过 max_signal_age_seconds 秒。

        无时间信息时保守放行（由上游其它机制兜底）。
        """
        ts = _as_int(trigger_time_ms)
        if ts <= 0:
            return True
        return int(time.time() * 1000) - ts <= self.config.max_signal_age_seconds * 1000

    def scan_signals(self) -> None:
        candidates: list[dict[str, Any]] = []
        stale_count = 0
        # 1) 聪明钱信号（可配置开关关闭）
        if self.config.smy_enabled:
            raw_smy = self.client.get_smart_money_signals(self.config.chain_id, page_size=self.config.smy_page_size)
            for item in raw_smy:
                key = f"SM:{item.get('signalId')}"
                if key in self._state["seen_signals"]:
                    continue
                # 新鲜度过滤：超过 30 秒的旧信号不要
                if not self._is_fresh(item.get("signalTriggerTime")):
                    self._state["seen_signals"][key] = _now_beijing()
                    stale_count += 1
                    continue
                self._state["seen_signals"][key] = _now_beijing()
                signal = parse_signal(item)
                score, reasons = score_signal(signal)
                if score >= self.config.smy_min_score and signal.smart_money_count >= self.config.smy_min_smart_money:
                    candidates.append({
                        "ticker": signal.ticker,
                        "chain_id": signal.chain_id,
                        "contract_address": signal.contract_address,
                        "entry_price": signal.alert_price or signal.current_price,
                        "source": "聪明钱",
                        "score": score,
                        "reasons": reasons,
                        "win_rate": None,
                        "golden_rate": None,
                        "strategy_name": None,
                    })
        # 2) 平台策略信号
        raw_meme = self.client.get_platform_signals(self.config.chain_id, page_size=self.config.meme_page_size)
        # 大户/聪明钱流入映射（本轮复用，只拉一次）：用于「刚发射+有大户流入」过滤
        smy_map: dict[str, Any] = {}
        kol_map: dict[str, Any] = {}
        if self.config.meme_max_launch_age_minutes > 0 or self.config.meme_min_inflow_holders > 0:
            try:
                for token in self.client.get_tracker_tokens(
                    self.config.chain_id, TAG_SMART_MONEY, token_size=self.config.tracker_token_size, period="5m"
                ):
                    if token.get("ca"):
                        smy_map[token["ca"]] = token
                for token in self.client.get_tracker_tokens(
                    self.config.chain_id, TAG_KOL, token_size=self.config.tracker_token_size, period="5m"
                ):
                    if token.get("ca"):
                        kol_map[token["ca"]] = token
            except Web3APIError as exc:
                self.printer(f"  大户流入映射拉取失败，本轮平台策略信号全部跳过: {exc}")
                raw_meme = []
        for item in raw_meme:
            key = f"MEME:{item.get('signalId')}"
            if key in self._state["seen_signals"]:
                continue
            # 新鲜度过滤：超过 30 秒的旧信号不要
            if not self._is_fresh(item.get("signalTriggerTime")):
                self._state["seen_signals"][key] = _now_beijing()
                stale_count += 1
                continue
            self._state["seen_signals"][key] = _now_beijing()
            win_rate = _as_float(item.get("winRate"))
            golden_rate = _as_float(item.get("goldenRate"))
            if win_rate is None or win_rate < self.config.meme_min_win_rate:
                continue
            if golden_rate is None or golden_rate < self.config.meme_min_golden_rate:
                continue
            contract = str(item.get("contractAddress") or "")
            if not self._is_recent_launch_with_inflow(contract, smy_map, kol_map):
                continue
            candidates.append({
                "ticker": str(item.get("ticker") or ""),
                "chain_id": str(item.get("chainId") or self.config.chain_id),
                "contract_address": contract,
                "entry_price": _as_float(item.get("alertPrice")),
                "source": "平台策略",
                "score": None,
                "reasons": [],
                "win_rate": win_rate,
                "golden_rate": golden_rate,
                "strategy_name": str(item.get("strategyNameEn") or item.get("strategyName") or ""),
            })
        self._save_state()
        if stale_count:
            self.printer(
                f"  过滤超龄信号 {stale_count} 条（触发超过 {self.config.max_signal_age_seconds}s）"
            )
        if not candidates:
            return
        candidates.sort(key=lambda c: (c["score"] or 0.0), reverse=True)
        for candidate in candidates:
            self._open_position(candidate)

    def _open_position(self, candidate: dict[str, Any]) -> None:
        chain = candidate["chain_id"]
        contract = candidate["contract_address"]
        if not contract:
            return
        key = f"{chain}:{contract}"
        if key in self.positions:
            return
        signal_no = self._state["next_signal_id"]
        self._state["next_signal_id"] = signal_no + 1
        signal_id = f"s2-{signal_no}"
        position = {
            "signal_id": signal_id,
            "ticker": candidate["ticker"],
            "chain_id": chain,
            "contract_address": contract,
            "entry_price": candidate["entry_price"],
            "opened_at": _now_beijing(),
            "source": candidate["source"],
            "strategy_name": candidate["strategy_name"],
            "score": candidate["score"],
            "win_rate": candidate["win_rate"],
            "golden_rate": candidate["golden_rate"],
            "dev_address": None,
            "dev_qty": None,
            "holders_snapshot": {},
            "last_dev_poll": 0.0,
        }
        # DEV 创建人地址 + 初始持仓
        try:
            meta = self.client.get_token_meta(chain, contract)
            dev_address = meta.get("creatorAddress")
            if isinstance(dev_address, str) and dev_address:
                position["dev_address"] = dev_address
                dev_qty = self._find_dev_qty(dev_address, chain, contract)
                position["dev_qty"] = dev_qty
                position["last_dev_poll"] = time.monotonic()
        except Web3APIError as exc:
            self.printer(f"  {candidate['ticker']} DEV 信息获取失败: {exc}")
        # 大户/KOL 初始持仓快照（聪明钱 1h 窗口）
        try:
            position["holders_snapshot"] = self._collect_holders(chain, contract, TAG_SMART_MONEY, "1h")
        except Web3APIError as exc:
            self.printer(f"  {candidate['ticker']} 大户快照获取失败: {exc}")
        self.positions[key] = position
        # 下单与推送同步：后台线程执行买入（不阻塞监控），完成后推送含交易结果的开仓消息
        if self.executor is not None:
            position["pending_trade"] = True
            self._save_state()
            threading.Thread(target=self._trade_and_push_open, args=(position, chain, contract), daemon=True).start()
        else:
            self._save_state()
            self._push_open_confirmed(position)

    def _trade_and_push_open(self, position: dict[str, Any], chain: str, contract: str) -> None:
        """后台线程：执行买入（含止盈单），完成后更新状态并推送开仓消息。

        投入金额：平台策略按基础买入额，聪明钱信号按 smy_multiplier 倍。
        """
        from .s2_executor import BawError

        # 聪明钱信号放大投入（平台策略为 1 倍基准）
        multiplier = 1.0
        if position.get("source") == "聪明钱" and self.executor is not None:
            multiplier = float(getattr(self.executor.config, "smy_multiplier", 5.0))
        quote_usdt = self.executor.config.buy_quote_usdt * multiplier
        position["buy_quote_usdt"] = quote_usdt
        try:
            trade_result = self.executor.buy(chain, contract, quote_usdt=quote_usdt)
        except BawError as exc:
            trade_result = {"ok": False, "detail": str(exc)}
        position["trade"] = trade_result
        if trade_result.get("takeProfitStrategyId"):
            position["take_profit_strategy_id"] = trade_result["takeProfitStrategyId"]
            position["pending_tp"] = False
            position["last_tp_check"] = time.monotonic()
        elif trade_result.get("ok"):
            # 买入成交（含部分成功）但止盈单没挂上：标记待补挂，监控循环自动重试
            position["pending_tp"] = True
            position["last_tp_check"] = 0.0
            position["tp_retry_count"] = 0
        elif trade_result.get("failed"):
            # 买入明确失败（如滑点超限被拒）：无实际持仓，不补挂止盈单
            position["trade_failed"] = True
        else:
            # 报错但可能已实际成交（中间步骤网络失败）：也尝试补挂，最多重试 30 次（约 30 分钟）
            position["pending_tp"] = True
            position["last_tp_check"] = 0.0
            position["tp_retry_count"] = 0
        position.pop("pending_trade", None)
        self._save_state()
        self._push_open_confirmed(position)

    # ---- 持仓监控 ----

    def monitor_positions(self) -> None:
        if not self.positions:
            return
        exited: list[str] = []
        # 聪明钱与 KOL 的 5m 窗口数据（1m 窗口太窄，地址不在列表≠清仓，易误报）
        smy_tokens = self.client.get_tracker_tokens(
            self.config.chain_id, TAG_SMART_MONEY, token_size=self.config.tracker_token_size, period="5m"
        )
        kol_tokens = self.client.get_tracker_tokens(
            self.config.chain_id, TAG_KOL, token_size=self.config.tracker_token_size, period="5m"
        )
        # 钱包持仓快照（直接 HTTP，含实时价格与余额）
        holdings = self._address_holdings()
        for key, position in list(self.positions.items()):
            # 移动止盈线程已判定触发：由主循环统一执行平仓（避免并发卖出）
            if position.get("trailing_exit_reason"):
                reason = position.pop("trailing_exit_reason")
                hint = position.pop("trailing_exit_price", None)
                self._close_position(key, position, reason, smy_tokens, kol_tokens, exit_price_hint=hint)
                exited.append(key)
                continue
            # 游离仓位恢复：钱包有币但 state 无交易记录（引擎重启时买入线程记录丢失），
            # 补建 trade 记录并标记补挂止盈单，恢复止盈/止损/移动止盈监控
            if self.executor is not None and not position.get("trade"):
                holding = holdings.get(position["contract_address"])
                if holding and holding["balance"] > 0:
                    quote = float(position.get("buy_quote_usdt") or self.executor.config.buy_quote_usdt)
                    position["trade"] = {
                        "ok": True,
                        "quoteUsdt": quote,
                        "entryPrice": quote / holding["balance"],
                        "tokenQty": holding["balance"],
                        "detail": "游离仓位补建（重启恢复）",
                    }
                    position["pending_tp"] = True
                    position["last_tp_check"] = 0.0
                    position["tp_retry_count"] = 0
                    self._save_state()
                    self.printer(f"  -> 游离仓位恢复 {position['signal_id']} {position['ticker']}（补建交易记录，待补挂止盈单）")
            # 买入明确失败的仓位：无实际持仓，跳过交易相关监控（仅保留信号记录）
            if position.get("trade_failed"):
                continue
            # 之前平仓推送失败的补推
            if position.get("exit_pending"):
                if self.notifier is not None:
                    try:
                        self.notifier.send(position["pending_message"])
                        self.printer(f"  -> 已补推平仓消息 {position['signal_id']}")
                    except Exception as exc:
                        self.printer(f"  -> 平仓消息补推失败: {exc}")
                        continue
                del self.positions[key]
                continue
            # 之前开仓确认推送失败的补推
            if position.get("open_pending") and not position.get("observing"):
                if self.notifier is not None:
                    try:
                        self.notifier.send(position["pending_open_message"])
                        position.pop("open_pending", None)
                        position.pop("pending_open_message", None)
                        self.printer(f"  -> 已补推开仓消息 {position['signal_id']}")
                    except Exception as exc:
                        self.printer(f"  -> 开仓消息补推失败: {exc}")
                continue
            chain = position["chain_id"]
            contract = position["contract_address"]
            try:
                # 待补挂止盈单：每 60 秒重试（买入已成交但挂单失败/余额查询失败的情况）
                if (
                    self.executor is not None
                    and position.get("pending_tp")
                    and time.monotonic() - float(position.get("last_tp_check") or 0.0) >= 60
                ):
                    position["last_tp_check"] = time.monotonic()
                    try:
                        strategy_id = self.executor.ensure_take_profit(
                            chain, contract, quote_usdt=position.get("buy_quote_usdt")
                        )
                        position["take_profit_strategy_id"] = strategy_id
                        position.pop("pending_tp", None)
                        position.pop("tp_retry_count", None)
                        position["trade"]["takeProfitStrategyId"] = strategy_id
                        self._save_state()
                        self.printer(f"  -> 已补挂止盈单 {position['signal_id']} {position['ticker']} (strategyId={strategy_id})")
                        if self.notifier is not None:
                            try:
                                self.notifier.send(
                                    f"[{position['signal_id']}] {position['ticker']} 止盈单已补挂（+{self._tp_guard_pct():.0f}%）"
                                )
                            except Exception:
                                pass
                    except RuntimeError as exc:
                        retry_count = int(position.get("tp_retry_count") or 0) + 1
                        position["tp_retry_count"] = retry_count
                        if retry_count >= 30:
                            # 重试 30 次（约 30 分钟）仍无币：确认未成交，放弃补挂
                            position.pop("pending_tp", None)
                            self.printer(f"  -> 补挂止盈单放弃（重试 {retry_count} 次）: {exc}")
                        else:
                            self.printer(f"  -> 补挂止盈单失败（第 {retry_count} 次，60 秒后重试）: {exc}")
                # 止盈单状态监控（每 60 秒）：限价止盈单成交则平仓；查询失败不影响减仓监控
                if (
                    self.executor is not None
                    and position.get("take_profit_strategy_id")
                    and not position.get("pending_tp")
                    and time.monotonic() - float(position.get("last_tp_check") or 0.0) >= 60
                ):
                    position["last_tp_check"] = time.monotonic()
                    try:
                        tp_order = self.executor.take_profit_order(chain, position["take_profit_strategy_id"])
                        tp_status = str(tp_order.get("status") or "")
                        if tp_status == "FINISHED":
                            # 平仓价优先用止盈单实际成交数据，避免平台策略币不在 tracker 列表导致价格缺失；
                            # 止盈单已卖出全部持仓，无需再市价卖出
                            self._close_position(
                                key,
                                position,
                                f"限价止盈单成交（+{self._tp_guard_pct():.0f}%）",
                                smy_tokens,
                                kol_tokens,
                                exit_price_hint=_tp_executed_price(tp_order),
                                skip_sell=True,
                            )
                            exited.append(key)
                            continue
                        if tp_status == "FAILED":
                            # 止盈单失效（挂单被拒/参数异常等）：先看现价是否已达止盈目标，
                            # 已达标直接市价卖出锁定利润（限价单补挂时若价格已在触发价上方不会成交）；
                            # 未达标才补挂新止盈单
                            holding = holdings.get(contract)
                            if holding and holding["balance"] > 0 and holding["price"] > 0:
                                entry_price = (position.get("trade") or {}).get("entryPrice")
                                if not entry_price:
                                    quote = position.get("buy_quote_usdt") or self.executor.config.buy_quote_usdt
                                    entry_price = quote / holding["balance"]
                                target_price = entry_price * (1 + self._tp_guard_pct() / 100)
                                if holding["price"] >= target_price:
                                    self._close_position(
                                        key,
                                        position,
                                        "止盈单失效且价格已达标，市价卖出锁定利润",
                                        smy_tokens,
                                        kol_tokens,
                                        exit_price_hint=holding["price"],
                                    )
                                    exited.append(key)
                                    continue
                            try:
                                strategy_id = self.executor.ensure_take_profit(
                                    chain, contract, quote_usdt=position.get("buy_quote_usdt")
                                )
                                position["take_profit_strategy_id"] = strategy_id
                                trade = position.get("trade") or {}
                                trade["takeProfitStrategyId"] = strategy_id
                                position["trade"] = trade
                                self._save_state()
                                self.printer(
                                    f"  -> 止盈单失效已补挂 {position['signal_id']} {position['ticker']} (strategyId={strategy_id})"
                                )
                                if self.notifier is not None:
                                    try:
                                        self.notifier.send(
                                            f"[{position['signal_id']}] {position['ticker']} 原止盈单已失效，已重新补挂止盈单（+{self._tp_guard_pct():.0f}%）"
                                        )
                                    except Exception:
                                        pass
                            except RuntimeError as exc:
                                self.printer(f"  {position['ticker']} 止盈单补挂失败（60 秒后重试）: {exc}")
                    except RuntimeError as exc:
                        self.printer(f"  {position['ticker']} 止盈单查询失败（60 秒后重试）: {exc}")
                # 硬止损检查（每 30 秒）：浮亏超过 stop_loss_pct 直接市价平仓，作为庄家行为止损外的最后防线
                if (
                    self.executor is not None
                    and position.get("trade")
                    and time.monotonic() - float(position.get("last_sl_check") or 0.0) >= 30
                ):
                    position["last_sl_check"] = time.monotonic()
                    holding = holdings.get(contract)
                    if holding and holding["price"] > 0:
                        entry = (position.get("trade") or {}).get("entryPrice") or position.get("entry_price")
                        if entry:
                            change = (holding["price"] - entry) / entry * 100
                            sl_pct = self._stop_loss_pct()
                            if sl_pct > 0 and change <= -sl_pct:
                                self._close_position(
                                    key,
                                    position,
                                    f"浮亏超过 {sl_pct:.0f}%，止损平仓",
                                    smy_tokens,
                                    kol_tokens,
                                    exit_price_hint=holding["price"],
                                )
                                exited.append(key)
                                continue
                exit_reason = None
                if self.config.whale_exit_enabled:
                    exit_reason = self._check_holders(key, position, smy_tokens, kol_tokens)
                    if exit_reason is None:
                        exit_reason = self._check_dev(position, chain, contract, smy_tokens, kol_tokens)
                if exit_reason is not None:
                    self._close_position(key, position, exit_reason, smy_tokens, kol_tokens)
                    exited.append(key)
            except (Web3APIError, RuntimeError) as exc:
                self.printer(f"  {position['ticker']} 监控失败: {exc}")
        if exited:
            self._save_state()

    def _check_holders(
        self,
        key: str,
        position: dict[str, Any],
        smy_tokens: list[dict[str, Any]],
        kol_tokens: list[dict[str, Any]],
    ) -> str | None:
        """对比聪明钱/KOL 持仓与快照，返回平仓原因或 None。

        仅按「地址持仓数量显著下降 + 有卖出笔数 + 价格同步下跌」判定；
        地址不在当前窗口列表≠清仓（可能只是窗口内无交易）。
        聪明钱快进快出是常态，价格没跌的减仓只更新基准不视为跑路。
        """
        contract = position["contract_address"]
        snapshot: dict[str, float] = position.get("holders_snapshot") or {}
        current: dict[str, dict[str, Any]] = {}
        for token in smy_tokens + kol_tokens:
            if token.get("ca") != contract:
                continue
            for holder in token.get("addressList") or []:
                if isinstance(holder, dict) and isinstance(holder.get("address"), str):
                    current[holder["address"]] = holder
        if not current or not snapshot:
            return None
        for address, holder in current.items():
            qty = _as_float(holder.get("tokenQty"))
            base = snapshot.get(address)
            sell_count = _as_int(holder.get("sellCount"))
            if base is not None and qty is not None and base > 0:
                drop = (base - qty) / base
                if drop >= self.config.sell_ratio and sell_count >= self.config.min_sell_count:
                    # 价格确认：价格需同步下跌超过阈值才视为跑路；
                    # 否则仅更新该地址基准（聪明钱快进快出，价格没跌不追）
                    current_price = self._token_price(contract, smy_tokens, kol_tokens)
                    entry_price = position.get("entry_price")
                    if entry_price and current_price:
                        price_change = (current_price - entry_price) / entry_price * 100
                        if price_change > self.config.holders_price_confirm_drop_pct:
                            self.printer(
                                f"  {position['ticker']} 大户 {address[:6]}… 减仓 {drop:.0%} 但价格未同步下跌"
                                f"（{price_change:+.1f}%），视为快进快出，更新基准继续监控"
                            )
                            snapshot[address] = qty
                            continue
                    return f"{address[:6]}… 持仓下降 {drop:.0%}（{_fmt_qty(base)} -> {_fmt_qty(qty)}，卖出 {sell_count} 笔，价格同步下跌）"
        return None

    def _check_dev(
        self,
        position: dict[str, Any],
        chain: str,
        contract: str,
        smy_tokens: list[dict[str, Any]],
        kol_tokens: list[dict[str, Any]],
    ) -> str | None:
        """定期检查 DEV 创建人钱包持仓，显著下降且价格同步下跌则平仓。

        新币刚发射时 DEV 常有大额钱包操作（加流动性/转移做市钱包），持仓
        骤降但价格无反应——这类情况不视为跑路，仅更新持仓基准继续监控。
        """
        dev_address = position.get("dev_address")
        if not dev_address:
            return None
        if time.monotonic() - float(position.get("last_dev_poll") or 0.0) < self.config.dev_poll_interval_seconds:
            return None
        position["last_dev_poll"] = time.monotonic()
        qty = self._find_dev_qty(dev_address, chain, contract)
        base = position.get("dev_qty")
        if qty is None:
            return None
        if base is not None and base > 0 and qty <= base * (1 - self.config.sell_ratio):
            # 价格确认：价格需同步下跌超过 dev_price_confirm_drop_pct 才视为跑路
            current_price = self._token_price(contract, smy_tokens, kol_tokens)
            entry_price = position.get("entry_price")
            if entry_price and current_price:
                price_change = (current_price - entry_price) / entry_price * 100
                if price_change > self.config.dev_price_confirm_drop_pct:
                    # 价格未同步下跌（转移/加池子等），更新基准忽略本次变化
                    self.printer(
                        f"  {position['ticker']} DEV 持仓骤降但价格未跌（{price_change:+.1f}%），"
                        f"视为钱包转移，更新基准继续监控"
                    )
                    position["dev_qty"] = qty
                    return None
            return f"DEV 创建人持仓下降 {(base - qty) / base:.0%}（{_fmt_qty(base)} -> {_fmt_qty(qty)}，价格同步下跌）"
        position["dev_qty"] = qty
        return None

    def _token_price(
        self,
        contract: str,
        smy_tokens: list[dict[str, Any]],
        kol_tokens: list[dict[str, Any]],
    ) -> float | None:
        """从 tracker 数据中提取某代币的当前价格。"""
        for token in smy_tokens + kol_tokens:
            if token.get("ca") == contract:
                price = _as_float(token.get("price"))
                if price is not None:
                    return price
        return None

    def _find_dev_qty(self, dev_address: str, chain: str, contract: str) -> float | None:
        for item in self.client.get_address_positions(dev_address, chain):
            if item.get("contractAddress") == contract:
                return _as_float(item.get("remainQty"))
        return None

    def _address_holdings(self) -> dict[str, dict[str, Any]]:
        """钱包持仓快照（直接 HTTP 接口）：{合约地址: {price, balance}}。

        比 baw wallet balance 快数倍且更稳定（免 CLI 启动开销与 TLS 抖动）；
        钱包地址首次解析后缓存。
        """
        if not self._wallet_address:
            if self.executor is None:
                return {}
            try:
                self._wallet_address = self.executor.wallet_address(self.config.chain_id)
            except Exception:
                return {}
            if not self._wallet_address:
                return {}
        try:
            items = self.client.get_address_positions(self._wallet_address, self.config.chain_id)
        except Web3APIError:
            return {}
        holdings: dict[str, dict[str, Any]] = {}
        for item in items:
            contract = item.get("contractAddress")
            if not contract:
                continue
            holdings[contract] = {
                "price": _as_float(item.get("price")) or 0.0,
                "balance": _as_float(item.get("remainQty")) or 0.0,
            }
        return holdings

    def _tp_pct(self) -> float:
        """当前止盈比例（%），优先取执行器配置。"""
        if self.executor is not None:
            return float(self.executor.config.take_profit_pct)
        return 30.0

    def _tp_guard_pct(self) -> float:
        """挂单用的止盈触发比例（%）：移动止盈启用时挂直接止盈比例作为保险单。"""
        if self.executor is not None:
            cfg = self.executor.config
            if getattr(cfg, "trailing_enabled", False):
                return float(getattr(cfg, "trailing_take_profit_pct", 50.0))
            return float(cfg.take_profit_pct)
        return 30.0

    def _trailing_monitor_loop(self) -> None:
        """高频价格监控线程（一次性全量查价）。

        1. 全程记录持仓峰值 peak_price（统计信号爆发力，与移动止盈是否启用无关）
        2. 移动止盈判断（trailing_enabled 时）：
           - 涨幅 ≥ trailing_take_profit_pct（+50%）→ 直接止盈
           - 涨幅 ≥ trailing_activate_pct（+30%）→ 记录最高价，从高点回撤
             trailing_drop_pct（10%）→ 移动止盈卖出
        触发条件写入 position["trailing_exit_reason"]，由主循环统一平仓
        （卖出延迟最多一个监控轮次，避免与主循环并发卖出）。
        """
        cfg = self.executor.config
        trailing = bool(getattr(cfg, "trailing_enabled", False))
        activate = float(getattr(cfg, "trailing_activate_pct", 30.0))
        drop = float(getattr(cfg, "trailing_drop_pct", 10.0))
        tp = float(getattr(cfg, "trailing_take_profit_pct", 50.0))
        while self._running:
            holdings = self._address_holdings()
            if not holdings:
                time.sleep(1.0)
                continue
            for key, position in list(self.positions.items()):
                if position.get("trailing_exit_reason"):
                    continue
                trade = position.get("trade") or {}
                if not trade.get("ok") or position.get("exit_pending") or position.get("pending_sell"):
                    continue
                holding = holdings.get(position["contract_address"])
                if not holding or not holding["price"]:
                    continue
                price = holding["price"]
                entry = trade.get("entryPrice") or position.get("entry_price")
                if not entry:
                    continue
                gain = (price - entry) / entry * 100
                # 峰值记录：开仓后全程更新（信号爆发力统计用）
                peak = float(position.get("peak_price") or 0.0)
                if price > peak:
                    position["peak_price"] = price
                if not trailing:
                    continue
                if gain >= tp:
                    position["trailing_exit_reason"] = f"涨超 {tp:.0f}%，直接止盈"
                    position["trailing_exit_price"] = price
                    continue
                if gain >= activate:
                    high = float(position.get("trail_high") or 0.0)
                    high = max(high, price)
                    position["trail_high"] = high
                    if price <= high * (1 - drop / 100):
                        position["trailing_exit_reason"] = f"移动止盈：从高点回撤 {drop:.0f}%"
                        position["trailing_exit_price"] = price
                else:
                    position.pop("trail_high", None)
            time.sleep(0.33)  # 每秒约 3 轮（实际频率受 baw 查询耗时限制）

    def _stop_loss_pct(self) -> float:
        """当前止损比例（%），优先取执行器配置。"""
        if self.executor is not None:
            return float(getattr(self.executor.config, "stop_loss_pct", 25.0))
        return 25.0

    def _push_open_confirmed(self, position: dict[str, Any]) -> None:
        """推送开仓消息（紧跟庄家大户：信号出现立即推送）。"""
        message = format_open_message(position, self._tp_guard_pct())
        self.printer(
            f"  -> 新持仓 {position['signal_id']} {position['ticker']} 开仓价 {_fmt_price(position.get('entry_price'))}"
        )
        if self.notifier is not None:
            try:
                self.notifier.send(message)
                self.printer(f"  -> 已推送开仓消息 {position['signal_id']}")
            except Exception as exc:
                # 推送失败：挂起等待下轮补推
                self.printer(f"  -> 开仓推送失败（待补推）: {exc}")
                position["open_pending"] = True
                position["pending_open_message"] = message
                self._save_state()

    def _collect_holders(self, chain: str, contract: str, tag_type: int, period: str) -> dict[str, float]:
        """收集某代币的地址级持仓快照（{地址: 持仓数量}）。"""
        snapshot: dict[str, float] = {}
        tokens = self.client.get_tracker_tokens(chain, tag_type, token_size=self.config.tracker_token_size, period=period)
        for token in tokens:
            if token.get("ca") != contract:
                continue
            for holder in token.get("addressList") or []:
                if isinstance(holder, dict) and isinstance(holder.get("address"), str):
                    qty = _as_float(holder.get("tokenQty"))
                    if qty is not None and qty > 0:
                        snapshot[holder["address"]] = qty
        return snapshot

    def _close_position(
        self,
        key: str,
        position: dict[str, Any],
        reason: str,
        smy_tokens: list[dict[str, Any]],
        kol_tokens: list[dict[str, Any]],
        exit_price_hint: float | None = None,
        skip_sell: bool = False,
    ) -> None:
        exit_price: float | None = exit_price_hint
        if exit_price is None:
            # tracker 列表（聪明钱/KOL 近期交易过的币）里匹配；平台策略币可能不在其中
            for token in smy_tokens + kol_tokens:
                if token.get("ca") == position["contract_address"]:
                    exit_price = _as_float(token.get("price"))
                    break
        # 开仓价优先用实际成交价（trade.entryPrice），无成交记录时退回信号价
        entry = position.get("entry_price")
        trade_entry = (position.get("trade") or {}).get("entryPrice")
        if trade_entry:
            entry = _as_float(trade_entry)
        pnl_pct: float | None = None
        if exit_price is not None and entry:
            pnl_pct = (exit_price - entry) / entry * 100
        position["exit_price"] = exit_price
        position["exit_reason"] = reason
        position["pnl_pct"] = pnl_pct
        position["closed_at"] = _now_beijing()
        # 平仓历史存档（信号质量/峰值收益统计用）
        peak = position.get("peak_price")
        peak_gain: float | None = None
        if peak and entry:
            peak_gain = (peak - entry) / entry * 100
        self._state.setdefault("closed_positions", []).append({
            "signal_id": position["signal_id"],
            "ticker": position["ticker"],
            "source": position.get("source"),
            "strategy_name": position.get("strategy_name"),
            "entry_price": entry,
            "exit_price": exit_price,
            "peak_price": peak,
            "peak_gain_pct": peak_gain,
            "pnl_pct": pnl_pct,
            "reason": reason,
            "closed_at": position["closed_at"],
        })
        message = format_close_message(position, reason, pnl_pct)
        self.printer(f"  -> 平仓 {position['signal_id']} {position['ticker']}: {reason}")
        # 先推平仓消息，卖出在后台线程并行执行（不阻塞监控），完成后补推卖出结果；
        # skip_sell：止盈单成交场景，限价单已按触发价卖出全部持仓，无需再市价卖出
        if self.executor is not None and not skip_sell:
            position["pending_sell"] = True
            threading.Thread(target=self._sell_and_push_result, args=(position,), daemon=True).start()
        if self.notifier is not None:
            try:
                self.notifier.send(message)
                self.printer(f"  -> 已推送平仓消息 {position['signal_id']}")
            except Exception as exc:
                # 推送失败：挂起等待下一轮补推，不丢消息
                self.printer(f"  -> 平仓推送失败（待补推）: {exc}")
                position["exit_pending"] = True
                position["pending_message"] = message
                self._save_state()
                return
        del self.positions[key]

    def _sell_and_push_result(self, position: dict[str, Any]) -> None:
        """后台线程：执行市价卖出（含取消止盈单），完成后补推卖出结果消息。"""
        try:
            sell_result = self.executor.sell_all(
                chain_id=position["chain_id"],
                contract_address=position["contract_address"],
                take_profit_strategy_id=position.get("take_profit_strategy_id"),
            )
        except RuntimeError as exc:
            sell_result = {"ok": False, "detail": str(exc)}
        position["sell_result"] = sell_result
        position.pop("pending_sell", None)
        self._save_state()
        if self.notifier is not None:
            status = "已市价卖出" if sell_result.get("ok") else "卖出失败"
            follow_up = (
                f"[{position['signal_id']}] {position['ticker']} 自动卖出结果\n"
                f"{status}: {sell_result.get('detail', '')}"
            )
            try:
                self.notifier.send(follow_up)
                self.printer(f"  -> 已补推卖出结果 {position['signal_id']}")
            except Exception as exc:
                self.printer(f"  -> 卖出结果推送失败: {exc}")


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tp_executed_price(order: dict[str, Any]) -> float | None:
    """从止盈单订单数据提取实际平仓价。

    优先级：实际卖出 USDT / 数量（真实成交均价）→ 订单成交价字段 → 触发价兜底。
    止盈单成交后 tracker 列表可能已不含该币，这里直接复用订单自身数据。
    """
    from_qty = _as_float(order.get("fromTokenQty"))
    to_qty = _as_float(order.get("toTokenActualQty"))
    if from_qty and to_qty:
        return to_qty / from_qty
    for field in ("executedPrice", "avgPrice", "filledPrice", "actualPrice", "price"):
        value = _as_float(order.get(field))
        if value:
            return value
    return _as_float(order.get("triggerPrice"))


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _token_url(chain_id: str, contract: str) -> str:
    chain_path = "sol" if chain_id == "CT_501" else "bsc"
    return f"https://web3.binance.com/zh-CN/token/{chain_path}/{contract}?ref=OYJ5DI43"


def format_open_message(position: dict[str, Any], tp_pct: float | None = None) -> str:
    """S2 开仓 Telegram 消息（HTML）。"""
    chain_name = "Solana" if position["chain_id"] == "CT_501" else "BSC"
    lines = [
        f"[开仓 {escape(position['signal_id'])}] {escape(str(position['ticker']))} ({chain_name})",
        f"来源: {escape(position['source'])}",
    ]
    if position.get("strategy_name"):
        lines.append(f"策略: {escape(str(position['strategy_name']))}")
    if position.get("score") is not None:
        lines.append(f"聪明钱评分: {position['score']}/10")
    if position.get("win_rate") is not None:
        lines.append(f"胜率: {position['win_rate'] * 100:.1f}%  金狗率: {position['golden_rate'] * 100:.1f}%")
    lines.append(f"开仓价: {_fmt_price(position.get('entry_price'))}")
    if position.get("confirmed_price") is not None:
        lines.append(f"确认价(观察期结束): {_fmt_price(position.get('confirmed_price'))}")
    trade = position.get("trade")
    if trade:
        if trade.get("ok"):
            quote = trade.get("quoteUsdt")
            qty_part = f"{_fmt_price(trade.get('entryPrice'))} 买入 {_fmt_qty(trade.get('tokenQty'))} 枚"
            lines.append(f"自动买入: 已下单 {float(quote):.2f} USDT（{qty_part}）" if quote else f"自动买入: 已下单（{qty_part}）")
            if trade.get("takeProfitStrategyId"):
                lines.append(f"止盈单: {_fmt_price(trade.get('takeProfitPrice'))}（+{tp_pct:.0f}%）")
        else:
            lines.append(f"自动买入: 失败（{trade.get('detail', '未知')}）")
    if position.get("dev_address"):
        lines.append(f"DEV: <code>{escape(str(position['dev_address']))}</code>")
    lines.append(f"合约: <code>{escape(position['contract_address'])}</code>")
    lines.append(f"开仓时间: {position['opened_at']}")
    lines.append(f'<a href="{escape(_token_url(position['chain_id'], position['contract_address']))}">在币安 Web3 查看代币</a>')
    return "\n".join(lines)


def format_close_message(position: dict[str, Any], reason: str, pnl_pct: float | None) -> str:
    """S2 平仓 Telegram 消息（HTML），引用开仓信号编号并计算收益率。"""
    lines = [
        f"[平仓 {escape(position['signal_id'])}] {escape(str(position['ticker']))}",
    ]
    if pnl_pct is not None:
        sign = "+" if pnl_pct >= 0 else ""
        lines.append(f"平仓收益：{sign}{pnl_pct:.2f}%")
    else:
        lines.append("平仓收益：-")
    lines.append(f"平仓时间：{position['closed_at']}")
    lines.append(f"开仓价: {_fmt_price(position.get('entry_price'))} -> 平仓价: {_fmt_price(position.get('exit_price'))}")
    lines.append(f"平仓原因: {escape(reason)}")
    sell = position.get("sell_result")
    if sell:
        lines.append(f"自动卖出: {'已下单' if sell.get('ok') else '失败'}（{sell.get('detail', '')}）")
    lines.append(f"合约: <code>{escape(position['contract_address'])}</code>")
    lines.append(f'<a href="{escape(_token_url(position['chain_id'], position['contract_address']))}">在币安 Web3 查看代币</a>')
    return "\n".join(lines)
