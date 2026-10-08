"""聪明钱信号监控器：每隔一段时间拉取信号，输出评分最高的前几名。

默认每 60 秒一轮，只做只读监控，不下任何单、不触发任何交易。
可配置 Telegram 推送：每轮取评分最高的信号，达到阈值才推送，
同一 signalId 只推一次（拿不准时不推）。
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

from .client import BinanceWeb3Client, Web3APIError
from .models import Signal, parse_signal, rank_signals

# 币安 Web3 钱包代币页链接的 ref 参数（推荐码）
WEB3_REF = "OYJ5DI43"


@dataclass(frozen=True)
class MonitorConfig:
    """监控参数（与 config.json 字段一一对应）。"""

    chain_id: str = "CT_501"
    page_size: int = 20
    interval_seconds: int = 60
    top_n: int = 5
    statuses: tuple[str, ...] = ("active", "valid")
    direction: str = "buy"
    min_smart_money: int = 0
    max_exit_rate: float = 100.0
    signal_types: tuple[str, ...] = ()
    min_score: float | None = None
    # Telegram 推送
    telegram_enabled: bool = False
    telegram_bot_url: str = ""
    telegram_chat_id: int | str | None = None
    telegram_message_thread_id: int | None = None
    # 推送门槛：拿不准（低于阈值）就不推
    push_min_score: float = 7.5
    push_min_smart_money: int = 3
    state_file: str = "state/pushed_signals.json"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MonitorConfig":
        known = {name for name in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs = {key: value for key, value in data.items() if key in known and value is not None}
        # JSON 里的数组字段读出来是 list，统一转成 tuple
        for key in ("statuses", "signal_types"):
            if isinstance(kwargs.get(key), list):
                kwargs[key] = tuple(kwargs[key])
        return cls(**kwargs)


@dataclass
class MonitorResult:
    """一轮扫描的完整结果，便于 JSON 输出与测试。"""

    round_at: str
    chain_id: str
    elapsed_seconds: float
    total_signals: int
    ranked: list[tuple[Signal, float, list[str]]] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "roundAt": self.round_at,
            "chainId": self.chain_id,
            "elapsedSeconds": round(self.elapsed_seconds, 2),
            "totalSignals": self.total_signals,
            "error": self.error,
            "best": [
                {
                    "score": score,
                    "reasons": reasons,
                    **signal.to_dict(),
                }
                for signal, score, reasons in self.ranked
            ],
        }


def scan_once(client: BinanceWeb3Client, config: MonitorConfig) -> MonitorResult:
    """拉取一轮信号并返回完整排名（推送遍历全部，终端显示取前 ``top_n``）。"""
    round_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    started = time.monotonic()
    try:
        raw = client.get_smart_money_signals(config.chain_id, page_size=config.page_size)
        signals = [parse_signal(item) for item in raw]
        ranked = rank_signals(
            signals,
            statuses=config.statuses,
            direction=config.direction,
            min_smart_money=config.min_smart_money,
            max_exit_rate=config.max_exit_rate,
            signal_types=config.signal_types,
            min_score=config.min_score,
        )
        return MonitorResult(
            round_at=round_at,
            chain_id=config.chain_id,
            elapsed_seconds=time.monotonic() - started,
            total_signals=len(signals),
            ranked=ranked,
        )
    except (Web3APIError, ValueError, OSError) as exc:
        return MonitorResult(
            round_at=round_at,
            chain_id=config.chain_id,
            elapsed_seconds=time.monotonic() - started,
            total_signals=0,
            error=f"{exc.__class__.__name__}: {exc}",
        )


def _resolve_state_path(relative: str) -> Path:
    """把 state_file 相对路径解析为绝对路径。

    普通运行时落在项目根目录；PyInstaller 打包运行时落在 exe 所在目录
    （临时解包目录 _MEIPASS 重启即清空，不能存放状态）。
    """
    path = Path(relative)
    if path.is_absolute():
        return path
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / path
    return Path(__file__).resolve().parent.parent / path


def watch(client: BinanceWeb3Client, config: MonitorConfig, *, printer: Any, notifier: Any = None) -> None:
    """无限循环：每 ``interval_seconds`` 秒扫描一轮。

    终端打印前 ``top_n`` 名；若启用 Telegram 推送，本轮所有满足推送条件
    （评分 ≥ ``push_min_score``、聪明钱地址 ≥ ``push_min_smart_money``、
    未推送过）的信号都会被推送，不限制数量。

    :param printer: 输出函数，通常传 :func:`print`；测试时可替换。
    :param notifier: :class:`~smart_money.notify.TelegramNotifier`，None 表示不推送。
    """
    from .notify import PushHistory, TelegramError

    history = PushHistory(_resolve_state_path(config.state_file)) if (notifier is not None and config.telegram_enabled) else None
    printer(f"监控开始: 链={config.chain_id} 每{config.interval_seconds}s一轮 输出前{config.top_n}名 (Ctrl+C 停止)")
    if notifier is not None and config.telegram_enabled:
        printer(
            f"Telegram 推送已启用: 推送所有达标信号（阈值 {config.push_min_score} 分，"
            f"聪明钱地址 ≥{config.push_min_smart_money}，拿不准不推）"
        )
    while True:
        result = scan_once(client, config)
        if result.error:
            printer(f"[{result.round_at}] 扫描失败: {result.error}")
        elif not result.ranked:
            printer(f"[{result.round_at}] 本轮 {result.total_signals} 条信号中没有符合条件的候选")
        else:
            for index, (signal, score, reasons) in enumerate(result.ranked[: config.top_n], start=1):
                printer(format_line(index, signal, score, reasons))
            if notifier is not None and history is not None and config.telegram_enabled:
                try:
                    _push_qualified(notifier, history, result.ranked, config, printer)
                except TelegramError as exc:
                    printer(f"[{result.round_at}] Telegram 推送失败: {exc}")
        printer("")
        time.sleep(config.interval_seconds)


def _push_qualified(
    notifier: Any,
    history: Any,
    ranked: list[tuple[Signal, float, list[str]]],
    config: MonitorConfig,
    printer: Any,
) -> int:
    """把本轮所有满足推送条件的信号推送到 Telegram，返回推送数量。"""
    pushed_count = 0
    for signal, score, reasons in ranked:
        if signal.signal_id == 0:
            continue
        if history.is_pushed(signal.signal_id):
            printer(f"  {signal.ticker} (signalId={signal.signal_id}) 已推送过，跳过")
            continue
        if score < config.push_min_score:
            printer(f"  {signal.ticker} {score} 分，低于推送阈值 {config.push_min_score}，不推送")
            continue
        if signal.smart_money_count < config.push_min_smart_money:
            printer(
                f"  {signal.ticker} 聪明钱地址仅 {signal.smart_money_count} 个"
                f"（要求 ≥{config.push_min_smart_money}），不推送"
            )
            continue
        pushed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        notifier.send(format_telegram_message(signal, score, reasons))
        history.mark_pushed(signal.signal_id, score, pushed_at)
        pushed_count += 1
        printer(f"  -> 已推送 {signal.ticker} 到 Telegram (signalId={signal.signal_id}, {score} 分)")
        time.sleep(1.0)  # Telegram 同群消息限流保护
    return pushed_count


def format_telegram_message(signal: Signal, score: float, reasons: list[str]) -> str:
    """把一条信号格式化为 Telegram HTML 消息。

    合约地址用 ``<code>`` 包裹（点击即可复制），Web3 代币页用 ``<a href>``
    包裹（点击直接打开）。其余文本经 HTML 转义。
    """
    chain_name = "Solana" if signal.chain_id == "CT_501" else "BSC"
    gap = signal.price_gap_pct()
    max_gain = signal.max_gain_pct
    tags = signal.flat_tags()
    lines = [
        f"[s1] {escape(signal.ticker)} ({chain_name})",
        f"评分: {score}/10",
        f"方向: {signal.direction} | 状态: {signal.status}",
        f"现价: {_fmt_price(signal.current_price)}",
    ]
    if gap is not None:
        lines.append(f"相对触发价: {gap:+.1f}%")
    if max_gain is not None:
        lines.append(f"历史最大涨幅: {max_gain:.0f}%")
    lines.append(f"聪明钱地址: {signal.smart_money_count} 个 | 退出率: {signal.exit_rate:.0f}%")
    if tags:
        lines.append(f"标签: {', '.join(escape(tag) for tag in tags[:5])}")
    lines.append(f"合约: <code>{escape(signal.contract_address)}</code>")
    if reasons:
        lines.append(f"理由: {'; '.join(escape(reason) for reason in reasons)}")
    lines.append(f"触发时间(北京时间): {signal.trigger_time_beijing()}")
    url = web3_token_url(signal)
    lines.append(f'<a href="{escape(url)}">在币安 Web3 查看代币</a>')
    return "\n".join(lines)


def web3_token_url(signal: Signal) -> str:
    """生成币安 Web3 钱包的代币详情页链接（按链选择路径）。

    Solana 用 ``/token/sol/``，BSC 用 ``/token/bsc/``。
    """
    chain_path = "sol" if signal.chain_id == "CT_501" else "bsc"
    return f"https://web3.binance.com/zh-CN/token/{chain_path}/{signal.contract_address}?ref={WEB3_REF}"


def format_line(index: int, signal: Signal, score: float, reasons: list[str]) -> str:
    """把一条最佳信号格式化为单行摘要。"""
    price = signal.current_price
    gap = signal.price_gap_pct()
    max_gain = signal.max_gain_pct
    price_text = _fmt_price(signal.current_price)
    gap_text = f"{gap:+.1f}%" if gap is not None else "-"
    gain_text = f"{max_gain:.0f}%" if max_gain is not None else "-"
    tags = signal.flat_tags()
    tag_text = ",".join(tags[:4]) if tags else "-"
    return (
        f"{index}. {signal.ticker:<12} {price_text:<12} 相对触发价{gap_text:<8} "
        f"maxGain{gain_text:<7} 分数{score:<5} {signal.direction:<4} "
        f"聪明钱x{signal.smart_money_count:<2} 退出率{signal.exit_rate:.0f}%  [{signal.chain_id}]\n"
        f"   现价对比: 触发价{_fmt_price(signal.alert_price)} -> 现价{_fmt_price(signal.current_price)}"
        f" | 标签:{tag_text}\n"
        f"   理由: {'; '.join(reasons)}\n"
        f"   合约: {signal.contract_address}"
    )


def _fmt_price(value: float | None) -> str:
    if value is None:
        return "-"
    # 去掉科学计数法与多余的尾零，适合极小价格（如 0.0000991）
    return f"${f'{value:.10f}'.rstrip('0').rstrip('.')}"
