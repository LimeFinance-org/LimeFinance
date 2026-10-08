"""聪明钱信号的数据模型：解析、价格比对与质量评分。

评分基于 trading-signal Skill 官方定义的信号质量指标：

- ``smartMoneyCount`` — 触发的聪明钱地址数（≥5 更强）
- ``exitRate`` — 聪明钱退出比例（≥70 说明机会已过）
- ``status`` — active/valid 仍有效，timeout/completed 已过期
- 触发价 vs 当前价 — 判断入场时机（现价接近触发价更优）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

# 仍可跟进的信号状态；timeout/completed 视为已过期
ACTIVE_STATUSES = frozenset({"active", "valid"})

# tokenTag 的已知分类（Skill 文档 + 真实响应中出现的类别）
TAG_CATEGORIES = (
    "Social Events",
    "Launch Platform",
    "Sensitive Events",
    "Wash Trading Behavior",
    "Volume Trend",
)


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Signal:
    """一条聪明钱买卖信号（``data[]`` 中的一项，已做类型归一化）。"""

    signal_id: int
    ticker: str
    chain_id: str
    contract_address: str
    logo_url: str
    chain_logo_url: str
    token_decimals: int
    is_alpha: bool
    launch_platform: str | None
    mark: str | None
    # 分类标签：{类别: (标签名, ...)}，如 {"Launch Platform": ("Pumpfun",)}
    tags: dict[str, tuple[str, ...]]
    signal_type: str
    direction: str
    smart_money_count: int
    signal_count: int
    trigger_time_ms: int
    time_frame_ms: int
    alert_price: float | None
    alert_market_cap: float | None
    current_price: float | None
    current_market_cap: float | None
    highest_price: float | None
    highest_price_time_ms: int | None
    total_token_value: float | None
    # 官方规则：maxGain 是十进制分数字符串，乘 100 转百分比
    max_gain_pct: float | None
    exit_rate: float
    status: str

    # ---- 价格比对 ----

    def price_gap_pct(self) -> float | None:
        """当前价相对触发价的涨跌幅（%）。负值 = 已跌破触发价，正值 = 已上涨。"""
        if self.alert_price and self.current_price and self.alert_price > 0:
            return (self.current_price - self.alert_price) / self.alert_price * 100
        return None

    def drawdown_from_high_pct(self) -> float | None:
        """当前价相对信号后最高点的回撤（%，通常为负）。"""
        if self.highest_price and self.current_price and self.highest_price > 0:
            return (self.current_price - self.highest_price) / self.highest_price * 100
        return None

    # ---- 展示辅助 ----

    def logo_full_url(self) -> str:
        if self.logo_url.startswith("http"):
            return self.logo_url
        return f"https://bin.bnbstatic.com{self.logo_url}"

    def trigger_time_beijing(self) -> str:
        """信号触发时间的北京时间（UTC+8）。"""
        beijing = timezone(timedelta(hours=8))
        return datetime.fromtimestamp(self.trigger_time_ms / 1000, tz=beijing).strftime("%m-%d %H:%M")

    def flat_tags(self) -> tuple[str, ...]:
        """把分类标签扁平化成 ``("Pumpfun", "Smart Money Add Holdings", ...)``。"""
        return tuple(tag for category in TAG_CATEGORIES for tag in self.tags.get(category, ()))

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 友好的 dict（含价格比对结果）。"""
        return {
            "signalId": self.signal_id,
            "ticker": self.ticker,
            "chainId": self.chain_id,
            "contractAddress": self.contract_address,
            "direction": self.direction,
            "status": self.status,
            "signalType": self.signal_type,
            "smartMoneyCount": self.smart_money_count,
            "exitRate": self.exit_rate,
            "alertPrice": self.alert_price,
            "currentPrice": self.current_price,
            "priceGapPct": self.price_gap_pct(),
            "drawdownFromHighPct": self.drawdown_from_high_pct(),
            "maxGainPct": self.max_gain_pct,
            "launchPlatform": self.launch_platform,
            "tags": list(self.flat_tags()),
            "triggerTime": self.trigger_time_beijing(),
        }


def parse_signal(raw: dict[str, Any]) -> Signal:
    """把接口原始 dict 解析为 :class:`Signal`，数值字段容错归一化。"""
    tags: dict[str, tuple[str, ...]] = {}
    raw_tags = raw.get("tokenTag")
    if isinstance(raw_tags, dict):
        for category, entries in raw_tags.items():
            if isinstance(entries, list):
                names = tuple(
                    entry.get("tagName")
                    for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("tagName"), str)
                )
                if names:
                    tags[str(category)] = names
    return Signal(
        signal_id=_as_int(raw.get("signalId")),
        ticker=str(raw.get("ticker") or ""),
        chain_id=str(raw.get("chainId") or ""),
        contract_address=str(raw.get("contractAddress") or ""),
        logo_url=str(raw.get("logoUrl") or ""),
        chain_logo_url=str(raw.get("chainLogoUrl") or ""),
        token_decimals=_as_int(raw.get("tokenDecimals")),
        is_alpha=bool(raw.get("isAlpha")),
        launch_platform=str(raw["launchPlatform"]) if raw.get("launchPlatform") else None,
        mark=str(raw["mark"]) if raw.get("mark") else None,
        tags=tags,
        signal_type=str(raw.get("smartSignalType") or ""),
        direction=str(raw.get("direction") or ""),
        smart_money_count=_as_int(raw.get("smartMoneyCount")),
        signal_count=_as_int(raw.get("signalCount")),
        trigger_time_ms=_as_int(raw.get("signalTriggerTime")),
        time_frame_ms=_as_int(raw.get("timeFrame")),
        alert_price=_as_float(raw.get("alertPrice")),
        alert_market_cap=_as_float(raw.get("alertMarketCap")),
        current_price=_as_float(raw.get("currentPrice")),
        current_market_cap=_as_float(raw.get("currentMarketCap")),
        highest_price=_as_float(raw.get("highestPrice")),
        highest_price_time_ms=_as_int(raw.get("highestPriceTime")) or None,
        total_token_value=_as_float(raw.get("totalTokenValue")),
        max_gain_pct=_as_float(raw.get("maxGain")) * 100 if _as_float(raw.get("maxGain")) is not None else None,
        exit_rate=_as_float(raw.get("exitRate")) or 0.0,
        status=str(raw.get("status") or ""),
    )


def score_signal(signal: Signal) -> tuple[float, list[str]]:
    """给信号打 0-10 分，返回 ``(得分, 理由)``。

    基准 5 分，按官方质量指标加减，最后截断到 [0, 10]。
    """
    score = 5.0
    reasons: list[str] = []

    if signal.status in ACTIVE_STATUSES:
        score += 1.0
        reasons.append(f"状态有效({signal.status})")
    elif signal.status == "timeout":
        score -= 2.0
        reasons.append("已超时(timeout)")
    elif signal.status:
        score -= 1.5
        reasons.append(f"已结束({signal.status})")

    if signal.smart_money_count >= 5:
        score += 1.5
        reasons.append(f"聪明钱地址多({signal.smart_money_count}个)")
    elif signal.smart_money_count >= 3:
        score += 0.5

    if signal.exit_rate >= 70:
        score -= 2.0
        reasons.append(f"聪明钱退出率高({signal.exit_rate:.0f}%)")
    elif signal.exit_rate <= 30:
        score += 0.5
        reasons.append(f"聪明钱退出率低({signal.exit_rate:.0f}%)")

    if signal.direction == "buy":
        score += 0.5
    elif signal.direction == "sell":
        score -= 1.5
        reasons.append("卖出信号")

    if signal.signal_type == "SMART_MONEY":
        score += 0.5

    gap = signal.price_gap_pct()
    if gap is not None:
        if -20 <= gap <= 10:
            score += 1.0
            reasons.append(f"现价接近触发价({gap:+.1f}%)")
        elif gap > 50:
            score -= 1.0
            reasons.append(f"现价远离触发价({gap:+.1f}%,追高)")
        elif gap < -30:
            score -= 1.0
            reasons.append(f"现价跌破触发价({gap:+.1f}%)")

    if signal.max_gain_pct is not None and signal.max_gain_pct >= 100:
        score += 0.5
        reasons.append(f"历史爆发力强(maxGain {signal.max_gain_pct:.0f}%)")

    sensitive = signal.tags.get("Sensitive Events", ())
    if any("Remove Holdings" in tag for tag in sensitive):
        score -= 1.0
        reasons.append("聪明钱减持标签")
    if any("Add Holdings" in tag for tag in sensitive):
        score += 0.5
        reasons.append("聪明钱增持标签")

    return max(0.0, min(10.0, round(score, 1))), reasons


def rank_signals(
    signals: list[Signal],
    *,
    statuses: tuple[str, ...] = ("active", "valid"),
    direction: str | None = "buy",
    min_smart_money: int = 0,
    max_exit_rate: float = 100.0,
    signal_types: tuple[str, ...] = (),
    min_score: float | None = None,
) -> list[tuple[Signal, float, list[str]]]:
    """过滤并按评分从高到低排序，返回 ``[(信号, 得分, 理由), ...]``。"""
    scored: list[tuple[Signal, float, list[str]]] = []
    for signal in signals:
        if statuses and signal.status not in statuses:
            continue
        if direction and signal.direction != direction:
            continue
        if signal.smart_money_count < min_smart_money:
            continue
        if signal.exit_rate > max_exit_rate:
            continue
        if signal_types and signal.signal_type not in signal_types:
            continue
        score, reasons = score_signal(signal)
        if min_score is not None and score < min_score:
            continue
        scored.append((signal, score, reasons))
    scored.sort(key=lambda item: (item[1], item[0].smart_money_count), reverse=True)
    return scored
