"""聪明钱信号工具命令行入口。

用法示例::

    # 每 60 秒输出 Solana 上评分最高的前 5 条聪明钱买入信号
    python -m smart_money.cli watch

    # 按自定义配置监控（每分钟一轮）
    python -m smart_money.cli watch --config config.json

    # 单次拉取信号（过滤 + 评分 + 排序）
    python -m smart_money.cli scan --chain CT_501 --min-smart-money 3 --json

    # 审计某个代币合约
    python -m smart_money.cli audit --chain CT_501 --address <contractAddress>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .client import BinanceWeb3Client, Web3APIError
from .models import parse_signal, score_signal
from .monitor import MonitorConfig, format_line, scan_once, watch

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


def _load_config(path: str) -> dict[str, Any]:
    file = Path(path)
    if not file.is_file():
        print(f"配置文件不存在: {file}", file=sys.stderr)
        raise SystemExit(2)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"配置文件不是有效 JSON: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    if not isinstance(data, dict):
        print("配置文件顶层必须是 JSON 对象", file=sys.stderr)
        raise SystemExit(2)
    return data


def cmd_watch(args: argparse.Namespace) -> None:
    config = MonitorConfig()
    if args.config:
        config = MonitorConfig.from_dict(_load_config(args.config))
    elif DEFAULT_CONFIG_PATH.is_file():
        config = MonitorConfig.from_dict(_load_config(str(DEFAULT_CONFIG_PATH)))
    if args.chain:
        config = MonitorConfig(**{**config.__dict__, "chain_id": args.chain})
    if args.interval:
        config = MonitorConfig(**{**config.__dict__, "interval_seconds": args.interval})
    if args.top:
        config = MonitorConfig(**{**config.__dict__, "top_n": args.top})
    client = BinanceWeb3Client()
    notifier = _build_notifier(config)
    try:
        watch(client, config, printer=print, notifier=notifier)
    except KeyboardInterrupt:
        print("\n监控已停止")


def _build_notifier(config: MonitorConfig) -> Any:
    """根据配置构建 Telegram 推送器；未启用或配置不完整时返回 None。"""
    from .notify import TelegramNotifier

    if not config.telegram_enabled:
        return None
    if not config.telegram_bot_url or config.telegram_chat_id is None:
        print("Telegram 推送已启用但 bot_url/chat_id 未配置，本轮仅终端输出", file=sys.stderr)
        return None
    return TelegramNotifier(
        config.telegram_bot_url,
        config.telegram_chat_id,
        config.telegram_message_thread_id,
    )


def cmd_s2(args: argparse.Namespace) -> None:
    """S2 引擎：聪明钱+平台策略信号发现，持仓监控，自动交易，平仓推送。"""
    from .notify import TelegramNotifier
    from .s2_client import S2Client
    from .s2_engine import S2Config, S2Engine
    from .s2_executor import BawExecutor, TradeConfig

    data: dict[str, Any] = {}
    if args.config:
        data = _load_config(args.config)
    elif DEFAULT_CONFIG_PATH.is_file():
        data = _load_config(str(DEFAULT_CONFIG_PATH))
    s2_data = data.get("s2") if isinstance(data.get("s2"), dict) else {}
    s2_config = S2Config.from_dict(s2_data)
    if args.chain:
        s2_config = S2Config(**{**s2_config.__dict__, "chain_id": args.chain})
    notifier = None
    if s2_config.telegram_enabled and s2_config.telegram_bot_url and s2_config.telegram_chat_id is not None:
        notifier = TelegramNotifier(
            s2_config.telegram_bot_url,
            s2_config.telegram_chat_id,
            s2_config.telegram_message_thread_id,
        )
    trade_config = TradeConfig.from_dict(s2_data.get("trade") if isinstance(s2_data.get("trade"), dict) else {})
    executor = BawExecutor(trade_config) if trade_config.enabled else None
    if executor is not None:
        mode = "dry-run（只打印命令不执行）" if trade_config.dry_run else "实盘"
        if getattr(trade_config, "trailing_enabled", False):
            print(
                f"自动交易已启用（{mode}）: 每笔 {trade_config.buy_quote_usdt} USDT 市价买入，"
                f"移动止盈 +{getattr(trade_config, 'trailing_activate_pct', 30):.0f}% 激活 / "
                f"回撤 {getattr(trade_config, 'trailing_drop_pct', 10):.0f}% 卖出 / "
                f"+{getattr(trade_config, 'trailing_take_profit_pct', 50):.0f}% 直接止盈"
            )
        else:
            print(f"自动交易已启用（{mode}）: 每笔 {trade_config.buy_quote_usdt} USDT 市价买入，止盈 +{trade_config.take_profit_pct}%")
    engine = S2Engine(S2Client(), s2_config, notifier=notifier, executor=executor)
    try:
        engine.run_forever()
    except KeyboardInterrupt:
        print("\nS2 引擎已停止")


def cmd_scan(args: argparse.Namespace) -> None:
    config = MonitorConfig.from_dict(
        {
            "chain_id": args.chain,
            "page_size": args.size,
            "top_n": args.top,
            "statuses": args.status.split(",") if args.status else ("active", "valid"),
            "direction": args.direction,
            "min_smart_money": args.min_smart_money,
            "max_exit_rate": args.max_exit_rate,
            "signal_types": tuple(filter(None, args.type.split(","))) if args.type else (),
            "min_score": args.min_score,
        }
    )
    client = BinanceWeb3Client()
    result = scan_once(client, config)
    if result.error:
        print(f"扫描失败: {result.error}", file=sys.stderr)
        raise SystemExit(1)
    if args.json:
        payload = result.to_dict()
        payload["best"] = payload["best"][: args.top]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not result.ranked:
        print(f"[{result.round_at}] 共 {result.total_signals} 条信号，没有符合条件的候选")
        return
    for index, (signal, score, reasons) in enumerate(result.ranked[: args.top], start=1):
        print(format_line(index, signal, score, reasons))
        print("")


def cmd_fetch(args: argparse.Namespace) -> None:
    """拉取原始信号（按评分排序输出），方便调试上游字段。"""
    client = BinanceWeb3Client()
    try:
        raw = client.get_smart_money_signals(
            args.chain,
            page=args.page,
            page_size=args.size,
            smart_signal_type=args.type or None,
        )
    except (Web3APIError, ValueError) as exc:
        print(f"拉取失败: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps(raw, ensure_ascii=False, indent=2))
        return
    signals = [parse_signal(item) for item in raw]
    scored = [(signal, *score_signal(signal)) for signal in signals]
    scored.sort(key=lambda item: item[1], reverse=True)
    print(f"共 {len(scored)} 条信号（{args.chain}），按评分排序:")
    for index, (signal, score, reasons) in enumerate(scored, start=1):
        print(format_line(index, signal, score, reasons))
        print("")


def cmd_audit(args: argparse.Namespace) -> None:
    client = BinanceWeb3Client()
    try:
        data = client.audit_token(args.chain, args.address)
    except (Web3APIError, ValueError) as exc:
        print(f"审计失败: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(f"审计结果（{args.chain} {args.address}）:")
    has_result = bool(data.get("hasResult"))
    is_supported = bool(data.get("isSupported"))
    if not (has_result and is_supported):
        print("  该链上此代币暂无可用审计数据（hasResult/isSupported 为 false），风险等级不可信")
        return
    risk_enum = data.get("riskLevelEnum")
    if risk_enum:
        print(f"  风险等级: {risk_enum} (riskLevel={data.get('riskLevel')})")
    else:
        print("  风险等级: 上游未提供聚合风险等级，请结合下方命中项自行判断")
    extra = data.get("extraInfo") or {}
    if isinstance(extra, dict):
        print(f"  买入税: {extra.get('buyTax', '-')}%  卖出税: {extra.get('sellTax', '-')}%  合约已验证: {extra.get('isVerified', '-')}")
    hit_count = 0
    risk_items = data.get("riskItems")
    if isinstance(risk_items, list):
        for item in risk_items:
            if not isinstance(item, dict):
                continue
            details = item.get("details")
            if isinstance(details, list):
                for detail in details:
                    if isinstance(detail, dict) and detail.get("isHit"):
                        hit_count += 1
                        print(f"  [命中] {detail.get('riskType')} | {detail.get('title')}: {detail.get('description')}")
    if hit_count == 0:
        print("  未命中任何风险项")
    print("  ⚠️ 审计结果仅供参考，不构成投资建议，请自行做好研究（DYOR）。")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="smart-money", description="币安聪明钱信号监控工具（只读，不交易）")
    sub = parser.add_subparsers(dest="command", required=True)

    watch_parser = sub.add_parser("watch", help="持续监控：每分钟输出评分最高的信号")
    watch_parser.add_argument("--config", help="配置文件路径（默认读项目根目录 config.json）")
    watch_parser.add_argument("--chain", choices=["CT_501", "56"], help="链：CT_501=Solana，56=BSC")
    watch_parser.add_argument("--interval", type=int, help="轮询间隔（秒），默认 60")
    watch_parser.add_argument("--top", type=int, help="每轮输出前 N 名，默认 5")
    watch_parser.set_defaults(func=cmd_watch)

    scan_parser = sub.add_parser("scan", help="单次扫描：拉取、过滤、评分并输出最佳信号")
    scan_parser.add_argument("--chain", default="CT_501", choices=["CT_501", "56"], help="链（默认 CT_501）")
    scan_parser.add_argument("--size", type=int, default=20, help="拉取条数 1-100（默认 20）")
    scan_parser.add_argument("--top", type=int, default=5, help="输出前 N 名（默认 5）")
    scan_parser.add_argument("--status", default="active,valid", help="状态过滤，逗号分隔（默认 active,valid）")
    scan_parser.add_argument("--direction", default="buy", choices=["buy", "sell"], help="方向（默认 buy）")
    scan_parser.add_argument("--min-smart-money", type=int, default=0, help="最少聪明钱地址数")
    scan_parser.add_argument("--max-exit-rate", type=float, default=100.0, help="最大退出率%（默认 100）")
    scan_parser.add_argument("--type", default="", help="信号类型过滤，如 SMART_MONEY（逗号分隔）")
    scan_parser.add_argument("--min-score", type=float, default=None, help="最低评分")
    scan_parser.add_argument("--json", action="store_true", help="输出 JSON")
    scan_parser.set_defaults(func=cmd_scan)

    fetch_parser = sub.add_parser("fetch", help="拉取原始信号（按评分排序输出，便于调试）")
    fetch_parser.add_argument("--chain", default="CT_501", choices=["CT_501", "56"], help="链（默认 CT_501）")
    fetch_parser.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    fetch_parser.add_argument("--size", type=int, default=20, help="拉取条数 1-100（默认 20）")
    fetch_parser.add_argument("--type", default="", help="信号类型过滤，如 SMART_MONEY")
    fetch_parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    fetch_parser.set_defaults(func=cmd_fetch)

    audit_parser = sub.add_parser("audit", help="审计单个代币合约安全性")
    audit_parser.add_argument("--chain", required=True, choices=["CT_501", "56", "8453", "1"], help="链")
    audit_parser.add_argument("--address", required=True, help="代币合约地址")
    audit_parser.add_argument("--json", action="store_true", help="输出 JSON")
    audit_parser.set_defaults(func=cmd_audit)

    s2_parser = sub.add_parser("s2", help="S2 引擎：聪明钱+平台策略信号 + 持仓监控 + 平仓推送")
    s2_parser.add_argument("--config", help="配置文件路径（默认读项目根目录 config.json）")
    s2_parser.add_argument("--chain", choices=["CT_501", "56"], help="链：CT_501=Solana，56=BSC")
    s2_parser.set_defaults(func=cmd_s2)

    return parser


def main(argv: list[str] | None = None) -> None:
    # Windows 控制台默认 GBK 代码页，强制 UTF-8 输出避免中文乱码
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
