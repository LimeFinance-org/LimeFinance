# -*- coding: utf-8 -*-
"""币安带单“最新操作记录”实时监控 + 自动跟单（单文件程序）。

启动后建立历史基线，按带单来源数以 3 秒为单位轮询；历史开仓/补仓记录只展示、不回放。
已保存的受管仓位可在重启后接管减仓/平仓，避免软件短暂停止期间留下风险仓位。
开启自动跟单后，开仓/补仓仅处理本次启动后收到的新信号；已保存的受管仓位
可在重启后接管减仓/平仓，并按下单前最新计算的保证金比例（我的 ÷ 带单）在币安
USDT 合约同步市价下单；界面中的交易参数可在监控期间热更新。
账户保证金率每分钟检查一次，达到设定阈值时暂停开仓/补仓，仅执行减仓/平仓。
每条新信号同时异步推送到固定 Telegram 群组话题。
运行日志保存在同级目录 app.log（1MB 轮转，保留 3 份）；信号列表另存为
signal_history.json，供下次启动恢复和导出 Excel。签名时间戳使用 Binance
服务端时间；监控运行期间每小时校准一次，并尝试同步 Windows 系统时钟。
开仓金额默认按当前保证金比例计算并支持倍数调节，也可切换为固定 USDT 名义价值。
Web 界面“自动跟单设置”旁的杠杆图标可一次性为自己的账户调整初始杠杆；
BTC/ETH 默认 100 倍、其他 USDT 永续合约默认 20 倍，并按 Binance 杠杆档位上限裁剪。
开仓后默认通过 Binance 条件单接口设置服务器端移动止盈，并随受管仓位变化维护。
移动止盈触发后若带单端仍有同向仓位，会等待价格回到带单端加权开仓价再自动市价重开。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import math
from pathlib import Path
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape as xml_escape
import zipfile


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

# 开发运行时使用源码目录；PyInstaller 单文件运行时使用 exe 所在目录，
# 让外置 config.json 和 app.log 在打包后仍能持久保存。
APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
ASSET_DIR = RESOURCE_DIR / "assets"
LOGO_PNG_FILE = ASSET_DIR / "Lime.png"
WINDOW_ICON_FILE = ASSET_DIR / "Lime.ico"
BUNDLED_FONT_FILE = ASSET_DIR / "NotoSansSC-Regular.ttf"
BUNDLED_FONT_FAMILY = "Noto Sans SC"
CONFIG_FILE = APP_DIR / "config.json"  # 保存账户及 Telegram 凭证（明文）
SIGNAL_HISTORY_FILE = APP_DIR / "signal_history.json"  # 结构化信号日志，跨次启动保留
# 只保存本程序已经实际跟踪的会话仓位，用于重启后接管减仓/平仓及移动止盈后的
# 自动重开状态；不用于回放历史开仓。
FOLLOW_STATE_FILE = APP_DIR / "follow_state.json"
POLL_SECONDS = 3  # 每个带单来源占用 3 秒轮询间隔
CALLBACK_PRICE_CHECK_SECONDS = 3  # 等待回调的开/补仓每 3 秒检查一次最新价
MARGIN_CHECK_INTERVAL_SECONDS = 60  # 我的总保证金余额每分钟检查一次
SERVER_TIME_SYNC_INTERVAL_SECONDS = 60 * 60  # 每小时从 Binance 服务端重新校准
HISTORY_PAGE_SIZE = 10  # 启动/轮询每个来源只请求最新一页（10 条）
# 条件单提交后，币安的查询接口可能短暂读不到刚创建的订单。这个窗口内
# 将“Order does not exist”视为状态未确认，保留原 ID，避免误判后重复挂单。
TRAILING_ORDER_CONFIRM_GRACE_SECONDS = 6.0
TRAILING_ORDER_CONFIRM_RETRY_DELAYS = (0.25, 0.5, 1.0)
LOG_VIEW_MAX_LINES = 20000  # GUI 日志页保留的最大行数；完整日志仍写入 app.log
DEFAULT_OPEN_AMOUNT_MODE = "ratio"  # ratio=按保证金比例，fixed=固定名义价值
DEFAULT_FIXED_OPEN_NOTIONAL = "100"  # 固定金额模式的 USDT 名义价值
DEFAULT_RATIO_MULTIPLIER = "1"  # 按比例模式：计算所得基础比例的调节倍数
DEFAULT_FOLLOW_MODE = "auto"  # immediate=立即，callback=回调，auto=自动
DEFAULT_AUTO_CALLBACK_THRESHOLD = "0.5"  # 自动模式价格偏离百分比
DEFAULT_TRAILING_TP_ENABLED = True
DEFAULT_TRAILING_ACTIVATION_PERCENT = "5"  # 多仓 +5%，空仓 -5%
DEFAULT_TRAILING_CALLBACK_RATE = "2"  # Binance callbackRate，单位 %
DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT = "1.5"  # BTC/ETH 多仓 +1.5%，空仓 -1.5%
DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE = "0.5"  # BTC/ETH callbackRate，单位 %
BTC_ETH_TRAILING_SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT"})
# 账户杠杆初始化按钮使用的固定规则。币安不同交易对的最高杠杆不同，
# 执行时会先读取 leverageBracket，再把目标值裁剪到交易所允许的上限。
DEFAULT_BTC_ETH_LEVERAGE = "100"
DEFAULT_OTHER_LEVERAGE = "20"
MAX_INITIAL_LEVERAGE = 125
LEVERAGE_CACHE_SECONDS = 15 * 60
WINDOW_GEOMETRY = "1440x920"
DEFAULT_UI_THEME = "light"
DEFAULT_UI_LANGUAGE = "zh_CN"
UI_LANGUAGE_OPTIONS = (
    ("zh_CN", "简体中文"),
    ("zh_TW", "繁體中文"),
    ("en", "English"),
)

# UI 的三语文案集中在这里；数据、币种、带单备注和完整日志保持原始内容，
# 不会因切换界面语言而被改写。后续扩展语言仅需增加同名键值。
UI_TEXT: dict[str, dict[str, str]] = {
    "zh_CN": {
        "window_title": "LimeFinance · 带单监控",
        "monitoring": "监控中",
        "idle": "未启动",
        "theme_light": "浅色",
        "theme_dark": "深色",
        "total_margin_balance": "总保证金余额",
        "current_margin_rate": "当前保证金率",
        "risk_threshold": "风控阈值",
        "opening_status": "开仓状态",
        "opening_allowed": "允许开仓",
        "opening_blocked": "暂停开仓",
        "checking": "检测中",
        "source_section": "带单来源",
        "follow_settings": "自动跟单设置",
        "link": "链接：",
        "note": "备注：",
        "added_sources": "已添加来源：",
        "add_source": "＋  添加来源",
        "delete_selected": "⌫  删除选中",
        "start_monitor": "▶  开始监控",
        "stop_monitor": "■  停止监控",
        "export_excel": "⇩  导出 Excel",
        "source_col_note": "来源备注",
        "source_col_margin_share": "投入占比",
        "source_col_id": "Portfolio ID",
        "source_col_state": "状态",
        "source_settings": "设置选中来源",
        "source_ready": "● 正常",
        "entry_mode": "开仓方式",
        "immediate": "立即跟单",
        "callback": "等待回调",
        "auto": "自动",
        "threshold": "回调阈值",
        "open_amount": "开仓金额",
        "ratio": "按比例",
        "fixed": "固定金额",
        "first_base": "首单基准",
        "ratio_multiplier": "比例倍数",
        "trailing": "移动止盈",
        "enabled": "启用",
        "other_coins": "其他币种",
        "btc_eth": "BTC / ETH",
        "activation": "激活",
        "callback_rate": "回调",
        "margin_threshold": "保证金率阈值",
        "signals": "信号列表",
        "logs": "运行日志",
        "all_params_live": "所有可调参数均实时生效",
        "ready": "就绪：点击“开始监控”后读取最新操作记录。",
        "poll": "轮询",
        "no_sources": "暂无带单来源",
        "table_time": "时间",
        "table_source": "来源备注",
        "table_symbol": "币种",
        "table_action": "操作",
        "table_direction": "方向",
        "table_qty": "数量",
        "table_price": "价格",
        "table_capital": "资金变化（USDT名义）",
        "table_pnl": "盈亏",
        "table_follow": "跟单状态",
    },
    "zh_TW": {
        "window_title": "LimeFinance · 帶單監控",
        "monitoring": "監控中",
        "idle": "未啟動",
        "theme_light": "淺色",
        "theme_dark": "深色",
        "total_margin_balance": "總保證金餘額",
        "current_margin_rate": "目前保證金率",
        "risk_threshold": "風控閾值",
        "opening_status": "開倉狀態",
        "opening_allowed": "允許開倉",
        "opening_blocked": "暫停開倉",
        "checking": "檢測中",
        "source_section": "帶單來源",
        "follow_settings": "自動跟單設定",
        "link": "連結：",
        "note": "備註：",
        "added_sources": "已新增來源：",
        "add_source": "＋  新增來源",
        "delete_selected": "⌫  刪除選取",
        "start_monitor": "▶  開始監控",
        "stop_monitor": "■  停止監控",
        "export_excel": "⇩  匯出 Excel",
        "source_col_note": "來源備註",
        "source_col_margin_share": "投入佔比",
        "source_col_id": "Portfolio ID",
        "source_col_state": "狀態",
        "source_settings": "設定選取來源",
        "source_ready": "● 正常",
        "entry_mode": "開倉方式",
        "immediate": "立即跟單",
        "callback": "等待回調",
        "auto": "自動",
        "threshold": "回調閾值",
        "open_amount": "開倉金額",
        "ratio": "按比例",
        "fixed": "固定金額",
        "first_base": "首單基準",
        "ratio_multiplier": "比例倍數",
        "trailing": "移動止盈",
        "enabled": "啟用",
        "other_coins": "其他幣種",
        "btc_eth": "BTC / ETH",
        "activation": "啟動",
        "callback_rate": "回調",
        "margin_threshold": "保證金率閾值",
        "signals": "訊號列表",
        "logs": "執行日誌",
        "all_params_live": "所有可調參數均即時生效",
        "ready": "就緒：點擊「開始監控」後讀取最新操作紀錄。",
        "poll": "輪詢",
        "no_sources": "暫無帶單來源",
        "table_time": "時間",
        "table_source": "來源備註",
        "table_symbol": "幣種",
        "table_action": "操作",
        "table_direction": "方向",
        "table_qty": "數量",
        "table_price": "價格",
        "table_capital": "資金變化（USDT名義）",
        "table_pnl": "盈虧",
        "table_follow": "跟單狀態",
    },
    "en": {
        "window_title": "LimeFinance · Copy Trading Monitor",
        "monitoring": "Monitoring",
        "idle": "Idle",
        "theme_light": "Light",
        "theme_dark": "Dark",
        "total_margin_balance": "Total Margin Balance",
        "current_margin_rate": "Margin Ratio",
        "risk_threshold": "Risk Threshold",
        "opening_status": "Entry Status",
        "opening_allowed": "Entries Allowed",
        "opening_blocked": "Entries Paused",
        "checking": "Checking",
        "source_section": "Signal Sources",
        "follow_settings": "Copy Trading Settings",
        "link": "Link:",
        "note": "Note:",
        "added_sources": "Added sources:",
        "add_source": "＋  Add source",
        "delete_selected": "⌫  Delete selected",
        "start_monitor": "▶  Start monitoring",
        "stop_monitor": "■  Stop monitoring",
        "export_excel": "⇩  Export Excel",
        "source_col_note": "Source note",
        "source_col_margin_share": "Margin share",
        "source_col_id": "Portfolio ID",
        "source_col_state": "Status",
        "source_settings": "Source settings",
        "source_ready": "● Ready",
        "entry_mode": "Entry mode",
        "immediate": "Immediate",
        "callback": "Wait for pullback",
        "auto": "Auto",
        "threshold": "Pullback threshold",
        "open_amount": "Entry amount",
        "ratio": "By ratio",
        "fixed": "Fixed amount",
        "first_base": "First-entry base",
        "ratio_multiplier": "Ratio multiplier",
        "trailing": "Trailing take profit",
        "enabled": "Enabled",
        "other_coins": "Other coins",
        "btc_eth": "BTC / ETH",
        "activation": "Activate",
        "callback_rate": "Callback",
        "margin_threshold": "Margin ratio threshold",
        "signals": "Signals",
        "logs": "Logs",
        "all_params_live": "All adjustable settings take effect immediately",
        "ready": "Ready: click Start monitoring to read the latest operations.",
        "poll": "Polling",
        "no_sources": "No signal sources",
        "table_time": "Time",
        "table_source": "Source note",
        "table_symbol": "Symbol",
        "table_action": "Action",
        "table_direction": "Direction",
        "table_qty": "Quantity",
        "table_price": "Price",
        "table_capital": "Capital change (USDT notional)",
        "table_pnl": "PnL",
        "table_follow": "Copy status",
    },
}
FILTER_CACHE_SECONDS = 15 * 60
BEIJING_TIMEZONE = timezone(timedelta(hours=8))

DEFAULT_LEAD_URL = (
    "https://www.binance.com/zh-CN/copy-trading/lead-details/"
    "5075281354358777856?timeRange=30D"
)
DEFAULT_LEAD_PORTFOLIO_ID = "5075281354358777856"
DEFAULT_LEAD_NOTE = "熬鹰资本"

# “已实现盈亏”只对减仓/平仓记录有意义；开仓和补仓的接口值通常是 0，
# 界面应留空而不是把 0 当成已实现盈亏展示出来。
REALIZED_PNL_HIDDEN_ACTIONS = frozenset({"开仓", "补仓"})

# 网页使用的公开查询接口；不需要登录 Cookie。
ORDER_HISTORY_URL = (
    "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/"
    "lead-portfolio/order-history"
)
# 带单者详情（含保证金余额 marginBalance）；GET + query portfolioId，同样无需登录。
LEAD_PORTFOLIO_DETAIL_URL = (
    "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/"
    "lead-portfolio/detail"
)
# Keep the endpoint separate from its query string.  Binance lists some newer
# USDⓈ-M contracts with Chinese Unicode symbols (for example ``龙虾USDT``),
# which must be percent-encoded before being placed in a URL.  The signed
# client already uses ``urlencode`` for its query parameters; the public
# client uses this endpoint base together with ``_symbol_query_url`` below.
FUTURES_MARK_PRICE_URL = "https://fapi.binance.com/fapi/v1/premiumIndex"
FUTURES_LAST_PRICE_URL = "https://fapi.binance.com/fapi/v2/ticker/price"
# 实盘 USDT 合约接口基地址；下单与持仓查询需要 API Key 签名。
FUTURES_BASE_URL = "https://fapi.binance.com"
# Telegram 通知固定发送到指定群组的话题；Bot Token 从 config.json 读取。
TELEGRAM_CHAT_ID = "-1004446627093"
TELEGRAM_MESSAGE_THREAD_ID = 1311
TELEGRAM_SEND_MESSAGE_URL = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_LIVE_URL = "https://live.limefinance.org"
TELEGRAM_SEPARATOR = "-" * 42
REQUEST_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://www.binance.com",
    "Referer": "https://www.binance.com/zh-CN/copy-trading",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
    ),
}


# --------------------------------------------------------------------------
# 基础工具与数据模型
# --------------------------------------------------------------------------

class BinanceApiError(RuntimeError):
    """币安接口未能返回预期结果。"""


class GuiLogHandler(logging.Handler):
    """把 Python logging 记录安全转交给 Tk 主线程显示。"""

    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__()
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sink(self.format(record))
        except Exception:
            # 日志窗口不可用时不能反过来影响监控/下单线程。
            pass


class RoundedButton(tk.Canvas):
    """基于 Canvas 的跨 Windows 圆角按钮，避免 ttk 原生外观随系统变化。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        text: str = "",
        command: Callable[[], None] | None = None,
        palette_provider: Callable[[], dict[str, str]] | None = None,
        font_family: str = "TkDefaultFont",
        kind: str = "secondary",
        height: int = 36,
        width: int | None = None,
        icon: str | None = None,
    ) -> None:
        self._text = str(text)
        self._command = command
        self._palette_provider = palette_provider or (lambda: {})
        self._kind = kind
        self._button_height = max(28, int(height))
        self._requested_width = width
        self._icon = icon
        self._selected = False
        self._hovered = False
        self._button_state = "normal"
        super().__init__(
            master,
            height=self._button_height,
            width=max(36, int(width or 36)),
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            cursor="hand2",
        )
        self._font = tkfont.Font(
            root=self,
            family=font_family,
            size=9,
            weight="bold" if kind in {"primary", "danger", "segment"} else "normal",
        )
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<Button-1>", self._on_click, add="+")
        self._resize_and_draw()

    def _palette(self) -> dict[str, str]:
        palette = self._palette_provider()
        if palette:
            return palette
        return {
            "surface": "#ffffff",
            "card": "#ffffff",
            "border": "#dbe3ef",
            "text": "#172033",
            "muted": "#66758a",
            "primary": "#2563eb",
            "primary_active": "#1d4ed8",
            "danger": "#dc2626",
            "danger_bg": "#fff0f0",
            "table_alt": "#f8fafc",
        }

    def _button_colors(self) -> tuple[str, str, str]:
        palette = self._palette()
        if self._button_state == "disabled":
            return palette.get("border", "#dbe3ef"), palette.get("muted", "#66758a"), palette.get("border", "#dbe3ef")
        if self._kind == "primary":
            fill = palette.get("primary", "#2563eb")
            if self._hovered:
                fill = palette.get("primary_active", fill)
            return fill, "#ffffff", fill
        if self._kind == "danger":
            if self._hovered:
                return palette.get("danger", "#dc2626"), "#ffffff", palette.get("danger", "#dc2626")
            return palette.get("danger_bg", "#fff0f0"), palette.get("danger", "#dc2626"), palette.get("danger", "#dc2626")
        if self._kind == "segment" and self._selected:
            fill = palette.get("primary", "#2563eb")
            if self._hovered:
                fill = palette.get("primary_active", fill)
            return fill, "#ffffff", fill
        if self._kind == "neutral":
            fill = palette.get("table_alt", palette.get("surface", "#ffffff")) if self._hovered else palette.get("surface", "#ffffff")
            outline = palette.get("border", "#dbe3ef")
            return fill, palette.get("text", "#172033"), outline
        fill = palette.get("table_alt", palette.get("surface", "#ffffff")) if self._hovered else palette.get("surface", "#ffffff")
        # Secondary controls are the accent-outline buttons shown in the
        # design reference.  Keeping the accent visible in the idle state
        # also makes the continuous rounded edge readable on white surfaces.
        outline = palette.get("primary", "#2563eb")
        text = palette.get("primary", "#2563eb") if self._kind == "secondary" else palette.get("text", "#172033")
        return fill, text, outline

    @staticmethod
    def _rounded_rect(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float, radius: float, *, fill: str, outline: str) -> None:
        """Draw a rounded rectangle with overlapping vector primitives.

        The fill is the union of two rectangles and four circles.  For the
        border, straight segments deliberately extend underneath the corner
        arcs; this avoids the one-pixel tangent seams produced by older Tk
        Canvas builds while keeping the control fully vector based.
        """
        radius = max(1, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
        canvas.create_rectangle(x1 + radius, y1, x2 - radius, y2, fill=fill, outline="")
        canvas.create_rectangle(x1, y1 + radius, x2, y2 - radius, fill=fill, outline="")
        for box in (
            (x1, y1, x1 + 2 * radius, y1 + 2 * radius),
            (x2 - 2 * radius, y1, x2, y1 + 2 * radius),
            (x1, y2 - 2 * radius, x1 + 2 * radius, y2),
            (x2 - 2 * radius, y2 - 2 * radius, x2, y2),
        ):
            canvas.create_oval(*box, fill=fill, outline="")
        if outline:
            overlap = 1.5
            canvas.create_line(
                x1 + radius - overlap, y1, x2 - radius + overlap, y1,
                fill=outline, width=1, capstyle="round",
            )
            canvas.create_line(
                x1 + radius - overlap, y2, x2 - radius + overlap, y2,
                fill=outline, width=1, capstyle="round",
            )
            canvas.create_line(
                x1, y1 + radius - overlap, x1, y2 - radius + overlap,
                fill=outline, width=1, capstyle="round",
            )
            canvas.create_line(
                x2, y1 + radius - overlap, x2, y2 - radius + overlap,
                fill=outline, width=1, capstyle="round",
            )
            for start, box in (
                (90, (x1, y1, x1 + 2 * radius, y1 + 2 * radius)),
                (0, (x2 - 2 * radius, y1, x2, y1 + 2 * radius)),
                (180, (x1, y2 - 2 * radius, x1 + 2 * radius, y2)),
                (270, (x2 - 2 * radius, y2 - 2 * radius, x2, y2)),
            ):
                canvas.create_arc(
                    *box, start=start, extent=90, style="arc",
                    outline=outline, width=1,
                )

    def _resize_and_draw(self) -> None:
        width = max(
            int(self._requested_width or 0),
            (36 if self._icon else self._font.measure(self._text) + (28 if self._kind != "segment" else 22)),
        )
        self._computed_width = max(36, width)
        tk.Canvas.configure(self, width=self._computed_width, height=self._button_height)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        fill, text_color, outline = self._button_colors()
        width = max(self._computed_width, int(self.winfo_width() or 0))
        height = self._button_height
        # Keep transparent corners on the same surface as the surrounding
        # panels while all geometry remains native Canvas vector drawing.
        try:
            tk.Canvas.configure(self, background=self._palette().get("surface", fill))
        except tk.TclError:
            pass
        self._rounded_rect(
            self,
            1,
            1,
            width - 1,
            height - 1,
            8,
            fill=fill,
            outline=outline,
        )
        if self._icon:
            self._draw_icon(self._icon, width, height, text_color, fill)
        else:
            self.create_text(
                width / 2,
                height / 2,
                text=self._text,
                fill=text_color,
                font=self._font,
            )

    def _draw_icon(self, icon: str, width: int, height: int, color: str, surface: str) -> None:
        """Draw a small monochrome symbol without relying on emoji fonts."""
        cx, cy = width / 2, height / 2
        if icon == "sun":
            self.create_oval(cx - 5, cy - 5, cx + 5, cy + 5, outline=color, width=1)
            for angle in range(0, 360, 45):
                radians = math.radians(angle)
                inner = 8
                outer = 11
                self.create_line(
                    cx + inner * math.cos(radians),
                    cy + inner * math.sin(radians),
                    cx + outer * math.cos(radians),
                    cy + outer * math.sin(radians),
                    fill=color,
                    width=1,
                    capstyle="round",
                )
            return
        if icon == "moon":
            self.create_oval(cx - 7, cy - 8, cx + 8, cy + 8, fill=color, outline=color)
            self.create_oval(cx - 1, cy - 9, cx + 10, cy + 5, fill=surface, outline=surface)
            return
        if icon == "globe":
            self.create_oval(cx - 9, cy - 9, cx + 9, cy + 9, outline=color, width=1)
            self.create_arc(cx - 5, cy - 9, cx + 5, cy + 9, start=90, extent=180, style="arc", outline=color, width=1)
            self.create_arc(cx - 5, cy - 9, cx + 5, cy + 9, start=270, extent=180, style="arc", outline=color, width=1)
            self.create_arc(cx - 9, cy - 5, cx + 9, cy + 5, start=180, extent=180, style="arc", outline=color, width=1)
            self.create_line(cx - 8, cy, cx + 8, cy, fill=color, width=1)
            return
        self.create_text(cx, cy, text=icon, fill=color, font=self._font)

    def set_icon(self, icon: str | None) -> None:
        self._icon = icon
        if icon:
            self._text = ""
        self._resize_and_draw()

    def _on_enter(self, _event: tk.Event) -> None:
        self._hovered = True
        self._draw()

    def _on_leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self._draw()

    def _on_click(self, _event: tk.Event) -> None:
        self.invoke()

    def invoke(self) -> None:
        if self._button_state != "disabled" and self._command is not None:
            self._command()

    def set_selected(self, selected: bool) -> None:
        self._selected = bool(selected)
        self._draw()

    def configure(self, cnf: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        options = dict(cnf or {})
        options.update(kwargs)
        text_value = options.pop("text", None)
        state_value = options.pop("state", None)
        font_value = options.pop("font", None)
        selected_value = options.pop("selected", None)
        result = tk.Canvas.configure(self, **options) if options else None
        if text_value is not None:
            self._text = str(text_value)
        if state_value is not None:
            self._button_state = str(state_value)
        if font_value is not None:
            self._font.configure(font=font_value)
        if selected_value is not None:
            self._selected = bool(selected_value)
        if text_value is not None or state_value is not None or font_value is not None or selected_value is not None:
            self._resize_and_draw()
        return result

    config = configure

    def cget(self, key: str) -> Any:
        if key == "text":
            return self._text
        if key == "state":
            return self._button_state
        return tk.Canvas.cget(self, key)


def set_windows_system_time(server_time_ms: int) -> tuple[bool, str]:
    """将 Windows 系统时钟设置为 Binance 返回的 UTC 时间。

    ``SetSystemTime`` 接收 UTC 的 ``SYSTEMTIME``，不会修改 Windows 的时区设置；
    如果当前进程没有 ``SeSystemtimePrivilege``（通常需要管理员权限），只返回
    失败原因，不抛异常，让签名仍可使用服务端时间偏移继续工作。
    """
    if sys.platform != "win32":
        return False, "当前平台不是 Windows，未修改系统时钟"

    try:
        import ctypes
        from ctypes import wintypes

        timestamp_ms = int(server_time_ms)
        if timestamp_ms <= 0:
            return False, "Binance 服务端时间无效，未修改系统时钟"
        seconds, milliseconds = divmod(timestamp_ms, 1000)
        utc_time = datetime.fromtimestamp(seconds, tz=timezone.utc)

        class SYSTEMTIME(ctypes.Structure):
            _fields_ = [
                ("wYear", wintypes.WORD),
                ("wMonth", wintypes.WORD),
                ("wDayOfWeek", wintypes.WORD),
                ("wDay", wintypes.WORD),
                ("wHour", wintypes.WORD),
                ("wMinute", wintypes.WORD),
                ("wSecond", wintypes.WORD),
                ("wMilliseconds", wintypes.WORD),
            ]

        # Windows 的星期日为 0，Python 的 weekday() 以星期一为 0。
        system_time = SYSTEMTIME(
            utc_time.year,
            utc_time.month,
            (utc_time.weekday() + 1) % 7,
            utc_time.day,
            utc_time.hour,
            utc_time.minute,
            utc_time.second,
            milliseconds,
        )
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_system_time = kernel32.SetSystemTime
        set_system_time.argtypes = [ctypes.POINTER(SYSTEMTIME)]
        set_system_time.restype = wintypes.BOOL
        if not set_system_time(ctypes.byref(system_time)):
            error_code = ctypes.get_last_error()
            try:
                error_text = ctypes.FormatError(error_code).strip()
            except Exception:
                error_text = "未知错误"
            return (
                False,
                f"Windows SetSystemTime 失败（错误 {error_code}：{error_text}；请用管理员权限运行）",
            )
        return True, "Windows 系统时钟已同步"
    except Exception as exc:
        return False, f"Windows 系统时钟同步异常：{exc}"


def extract_portfolio_id(value: str) -> str:
    """从带单主页链接或纯数字 ID 中提取 portfolioId。"""
    value = (value or "").strip()
    if value.isdigit() and len(value) >= 8:
        return value

    match = re.search(r"(?:lead-details|portfolioId)[/=]?(\d{8,})", value, re.IGNORECASE)
    if match:
        return match.group(1)
    raise ValueError("未能从链接中识别带单者 ID；请粘贴含 lead-details/数字 的链接。")


def _decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(value if value is not None else default))
    except (InvalidOperation, ValueError):
        return default


def _normalize_symbol(value: Any) -> str:
    """Normalize a Binance contract symbol without restricting its alphabet.

    Binance's USDⓈ-M exchangeInfo includes both the usual ASCII symbols and
    Chinese-name contracts such as ``龙虾USDT``/``牛来USDT``.  ``upper`` is
    still useful for ASCII symbols, while leaving CJK characters unchanged.
    """
    return str(value or "").strip().upper()


def _is_valid_symbol(
    value: Any, *, min_length: int = 4, max_length: int = 30
) -> bool:
    """Return whether ``value`` is safe to use as a Binance symbol.

    The previous ASCII-only regular expression rejected valid Binance
    contracts whose symbol is a Chinese name.  Binance symbols are returned
    by the exchange API, but this check is also used for persisted/user input,
    so only Unicode letters/digits and the delivery-contract underscore are
    accepted; whitespace, URL delimiters and control characters are rejected.
    """
    symbol = _normalize_symbol(value)
    if symbol in {"", "—"} or not min_length <= len(symbol) <= max_length:
        return False
    return all(char.isalnum() or char == "_" for char in symbol)


def _is_valid_position_key(value: Any) -> bool:
    """Validate the persisted ``SYMBOL|LONG/SHORT`` position-key format."""
    if not isinstance(value, str):
        return False
    try:
        symbol, direction = value.rsplit("|", 1)
    except ValueError:
        return False
    return _is_valid_symbol(symbol) and direction in {"LONG", "SHORT"}


def _symbol_query_url(base_url: str, symbol: str) -> str:
    """Build a URL with a UTF-8 encoded ``symbol`` query parameter."""
    return f"{base_url}?{urlencode({'symbol': _normalize_symbol(symbol)})}"


def trailing_settings_for_symbol(
    symbol: str, settings: dict[str, Any], source_id: str | None = None
) -> tuple[Decimal, Decimal]:
    """按交易对和带单来源返回移动止盈配置。

    来源级参数是可选覆盖项；留空时沿用全局的币种档位。这样既兼容旧
    ``follow_ctx``，也允许同一账户的不同带单员使用不同的止盈策略。
    """
    normalized_symbol = str(symbol or "").strip().upper()
    if normalized_symbol in BTC_ETH_TRAILING_SYMBOLS:
        activation = _decimal(
            settings.get("btc_eth_trailing_activation_pct")
            or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
        )
        callback = _decimal(
            settings.get("btc_eth_trailing_callback_rate")
            or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
        )
    else:
        activation = _decimal(
            settings.get("trailing_activation_pct")
            or DEFAULT_TRAILING_ACTIVATION_PERCENT
        )
        callback = _decimal(
            settings.get("trailing_callback_rate")
            or DEFAULT_TRAILING_CALLBACK_RATE
        )
    source_configs = settings.get("source_configs")
    source_config: dict[str, Any] | None = None
    if source_id and isinstance(source_configs, dict):
        candidate = source_configs.get(str(source_id).strip())
        if isinstance(candidate, dict):
            source_config = candidate
    if source_config is not None:
        source_activation = _finite_decimal_or_none(
            source_config.get("trailing_activation_pct")
        )
        source_callback = _finite_decimal_or_none(
            source_config.get("trailing_callback_rate")
        )
        if (
            source_activation is not None
            and Decimal("0") < source_activation < Decimal("100")
        ):
            activation = source_activation
        if source_callback is not None and Decimal("0.1") <= source_callback <= Decimal("10"):
            callback = source_callback
    return activation, callback


def _finite_decimal_or_none(value: Any) -> Decimal | None:
    """严格解析接口数值；空串/非法文本不能静默变成 0。"""
    if value is None:
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _nonnegative_int(value: Any, default: int = 0) -> int:
    """把持久化/接口字段安全转成非负整数，异常值使用默认值。"""
    try:
        parsed = _decimal(value)
        if not parsed.is_finite():
            return max(int(default), 0)
        return max(int(parsed), 0)
    except (TypeError, ValueError, InvalidOperation, OverflowError):
        return max(int(default), 0)


def _optional_source_percent(
    value: Any,
    *,
    minimum: Decimal,
    maximum: Decimal | None = None,
    minimum_inclusive: bool = False,
    maximum_inclusive: bool = True,
) -> Decimal | None:
    """解析来源级百分比；空值代表继承全局/不设上限。

    配置文件是用户可编辑的，非法值不应让整个程序启动失败，因此这里
    统一返回 ``None``，由调用方安全回退到全局策略。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    parsed = _finite_decimal_or_none(
        str(value).strip().replace("%", "").replace("％", "")
    )
    if parsed is None:
        return None
    below_minimum = parsed < minimum if minimum_inclusive else parsed <= minimum
    if below_minimum:
        return None
    if maximum is not None:
        above_maximum = parsed > maximum if maximum_inclusive else parsed >= maximum
        if above_maximum:
            return None
    return parsed


def _config_bool(value: Any, default: bool = False) -> bool:
    """兼容 JSON 布尔值及旧配置中的字符串/数字布尔值。"""
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "否", "禁用", ""}:
        return False
    return bool(default)


def _normalize_leverage_symbol(value: Any) -> str:
    """Normalize a user-entered USDⓈ-M symbol for leverage operations.

    The Binance REST endpoint expects the full contract symbol (for example
    ``BTCUSDT``).  Accepting a short base asset in the small Web dialog is a
    useful convenience, so ``BTC`` is normalized to ``BTCUSDT`` while all
    other symbols are left intact for the exchange to validate.
    """
    symbol = _normalize_symbol(value).replace("/", "")
    if symbol and not symbol.endswith("USDT") and _is_valid_symbol(
        symbol, min_length=2, max_length=20
    ):
        symbol += "USDT"
    return symbol


def format_number(value: Any, digits: int = 8) -> str:
    """以紧凑、不会出现科学计数法的形式显示数值。"""
    dec = _decimal(value)
    if not dec.is_finite():
        return "—"
    if dec == 0:
        return "0"
    rendered = f"{dec:.{digits}f}".rstrip("0").rstrip(".")
    return rendered or "0"


def truncate_step(value: Any, step_size: Any) -> Decimal:
    """按交易所数量步长把数量向下截断；只截断，不做四舍五入。"""
    value = _decimal(value)
    step = _decimal(step_size)
    if not value.is_finite() or not step.is_finite() or value <= 0 or step <= 0:
        return Decimal("0")
    buckets = (value / step).to_integral_value(rounding=ROUND_DOWN)
    result = buckets * step
    # 规整到步长的指数位，避免除法/乘法留下多余尾数。
    try:
        return result.quantize(step)
    except InvalidOperation:
        return result


def decimal_places(value: Any) -> int:
    """返回 Decimal 的小数位数（例如 0.001 → 3，1 → 0）。"""
    decimal_value = _decimal(value)
    if not decimal_value.is_finite():
        return 0
    exponent = decimal_value.as_tuple().exponent
    return max(-int(exponent), 0)


def format_quantity(value: Any, step_size: Any | None = None) -> str:
    """按下单步长的小数位数格式化数量，避免科学计数法与精度丢失。"""
    dec = _decimal(value)
    if not dec.is_finite():
        return "—"
    if dec == 0:
        return "0"
    places = decimal_places(step_size) if step_size is not None else 8
    rendered = f"{dec:.{places}f}".rstrip("0").rstrip(".")
    return rendered or "0"


def quantity_tolerance(quantity: Any) -> Decimal:
    """用于 Decimal 表示噪声的极小容差，不能把可交易数量误当作零。"""
    value = abs(_decimal(quantity))
    if not value.is_finite():
        return Decimal("0")
    return max(value * Decimal("0.000000000001"), Decimal("0.000000000001"))


def format_timestamp(milliseconds: Any) -> str:
    try:
        return datetime.fromtimestamp(
            int(milliseconds) / 1000, tz=timezone.utc
        ).astimezone(BEIJING_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


@dataclass(frozen=True)
class Operation:
    """网页“最新操作记录”接口的一条记录。"""

    symbol: str
    side: str
    position_side: str
    order_type: str
    executed_qty: Decimal
    avg_price: Decimal
    total_pnl: Decimal
    order_time: int
    order_update_time: int
    fingerprint: str
    raw: dict[str, Any]
    # 多个带单来源同时监控时，来源信息用于隔离会话仓位、去重和表格行。
    source_id: str = ""
    source_label: str = ""
    # 以下字段只用于本地跟单审计，不属于带单公开接口原始响应。
    # 带单比例按“该信号名义金额 / 当时读取到的带单者保证金余额”保存快照；
    # 旧历史无法可靠还原当时余额，因此保持 None 而不是用当前余额倒填。
    leader_ratio_pct: Decimal | None = None
    # 跟单盈亏严格来自我方成交明细的 realizedPnl。事件数用于区分
    # “尚无已实现盈亏”和“已平仓但盈亏恰好为 0”。
    follower_realized_pnl: Decimal = Decimal("0")
    follower_pnl_event_count: int = 0
    follower_trailing_count: int = 0
    follower_pnl_pending_count: int = 0
    # 已计入本行的我方订单键，防止重启或重复对账时把同一订单加两次。
    follower_pnl_order_keys: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Operation":
        # 接口未提供稳定 orderId，因此仍保存完整原始记录指纹；监控层另外
        # 使用来源/交易对/方向/创建时间做稳定身份去重，兼容分批成交更新。
        canonical = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        symbol = _normalize_symbol(raw.get("symbol") or "—")
        executed_qty = _decimal(raw.get("executedQty"))
        avg_price = _decimal(raw.get("avgPrice") or raw.get("price"))
        total_pnl = _decimal(raw.get("totalPnl"))
        order_time = int(_decimal(raw.get("orderTime")))
        # 个别历史响应/旧缓存可能不带 orderUpdateTime；创建时间仍足够
        # 排序、启动边界和稳定去重，回退后不能因此丢掉整行历史记录。
        order_update_time = int(
            _decimal(raw.get("orderUpdateTime") or raw.get("orderTime"))
        )
        if (
            symbol == "—"
            or not _is_valid_symbol(symbol)
            or order_time <= 0
            or order_update_time <= 0
            or any(
                not value.is_finite()
                for value in (executed_qty, avg_price, total_pnl)
            )
        ):
            raise ValueError("记录缺少有效交易对、时间或数值字段")
        return cls(
            symbol=symbol,
            side=str(raw.get("side") or "").upper(),
            position_side=str(raw.get("positionSide") or "").upper(),
            order_type=str(raw.get("type") or "").upper(),
            executed_qty=executed_qty,
            avg_price=avg_price,
            total_pnl=total_pnl,
            order_time=order_time,
            order_update_time=order_update_time,
            fingerprint=fingerprint,
            raw=dict(raw),
        )

    @property
    def timestamp_text(self) -> str:
        return format_timestamp(self.order_time)

    @property
    def is_opening(self) -> bool:
        return self.opening_direction is not None

    @property
    def is_closing(self) -> bool:
        return self.closing_direction is not None

    @property
    def opening_direction(self) -> str | None:
        """根据 side + positionSide 明确表示开/加仓时返回方向。

        不能用 totalPnl 判断开平：LONG + SELL、SHORT + BUY 即使 totalPnl 为 0
        也仍是保本平仓。公开记录在双向仓位下由 side 与 positionSide 足以
        表达四种明确的开/平动作。
        """
        if self.position_side == "LONG" and self.side == "BUY":
            return "LONG"
        if self.position_side == "SHORT" and self.side == "SELL":
            return "SHORT"
        return None

    @property
    def closing_direction(self) -> str | None:
        """根据 side + positionSide 明确表示减/平仓时返回方向。"""
        if self.position_side == "LONG" and self.side == "SELL":
            return "LONG"
        if self.position_side == "SHORT" and self.side == "BUY":
            return "SHORT"
        return None

    @property
    def action(self) -> str:
        if self.opening_direction == "LONG":
            return "开多"
        if self.opening_direction == "SHORT":
            return "开空"
        if self.closing_direction == "LONG":
            return "平多"
        if self.closing_direction == "SHORT":
            return "平空"
        return "信号不明"

    @property
    def position_direction(self) -> str | None:
        """这条记录明确影响的仓位方向；不明确时返回 None。"""
        return self.opening_direction or self.closing_direction

    @property
    def leader_notional(self) -> Decimal:
        """带单者这一笔记录的 USDT 名义金额（数量 × 成交均价）。"""
        return self.executed_qty * self.avg_price

    @property
    def quote_asset(self) -> str:
        """记录使用的计价资产；公开接口缺失时按 USDⓈ-M 常见值回退。"""
        return str(self.raw.get("quoteAsset") or "USDT").upper()

    def capital_change(self, action_label: str | None = None) -> Decimal:
        """估算这笔操作带来的资金方向变化（按 USDT 名义金额）。

        公开带单记录没有实际保证金、杠杆或账户余额字段，因此这里用
        成交数量 × 成交均价表示资金变化；开仓/补仓记为流入仓位的正数，
        减仓/全部平仓记为释放仓位的负数。
        """
        opening = action_label in {"开仓", "补仓"}
        closing = action_label in {"减仓", "全部平仓"}
        if not opening and not closing:
            if self.is_opening:
                opening = True
            elif self.is_closing:
                closing = True
            else:
                return Decimal("0")
        return self.leader_notional if opening else -self.leader_notional

    def capital_change_text(self, action_label: str | None = None) -> str:
        amount = self.capital_change(action_label)
        if amount == 0:
            return ""
        sign = "+" if amount > 0 else "-"
        return f"{sign}{format_number(abs(amount))} {self.quote_asset}"

    def table_values(self, action_label: str | None = None) -> tuple[str, ...]:
        if action_label in REALIZED_PNL_HIDDEN_ACTIONS or (
            action_label is None and self.is_opening
        ):
            pnl = ""
        else:
            pnl = format_number(self.total_pnl)
            if self.total_pnl > 0:
                pnl = f"+{pnl}"
        return (
            self.timestamp_text,
            self.symbol,
            action_label or self.action,
            self.order_type,
            format_number(self.executed_qty),
            format_number(self.avg_price),
            self.capital_change_text(action_label),
            pnl,
        )

    def leader_ratio_text(self) -> str:
        ratio = self.leader_ratio_pct
        if ratio is None or not ratio.is_finite() or ratio < 0:
            return ""
        return f"{format_number(ratio, 6)}%"

    def follower_pnl_text(
        self, *, trailing_label: str = "移止", pending_label: str = "待同步"
    ) -> str:
        """返回本行跟单已实现盈亏及移动止盈/待同步说明。"""
        parts: list[str] = []
        if self.follower_pnl_event_count > 0:
            value = _decimal(self.follower_realized_pnl)
            rendered = format_number(value, 8)
            if value > 0:
                rendered = f"+{rendered}"
            parts.append(f"{rendered} USDT")
        if self.follower_trailing_count > 0:
            parts.append(f"{trailing_label}×{self.follower_trailing_count}")
        if self.follower_pnl_pending_count > 0:
            parts.append(f"{pending_label}×{self.follower_pnl_pending_count}")
        return " · ".join(parts)


def classify_operations(operations: list[Operation]) -> dict[str, str]:
    """按时间顺序给列表展示记录标注业务标签。

    带单公开接口没有直接返回这四个业务标签，因此按同一来源、交易对和方向
    的累计成交数量推断。单向持仓的来源会返回 ``positionSide=BOTH``，这时
    按同一交易对的有符号净数量推断 BUY/SELL 的方向。它只用于表格展示；
    自动跟单的新信号使用本次启动后的独立会话状态，不会引用这里的历史推断。
    """
    positions: dict[tuple[str, str, str], Decimal] = {}
    labels: dict[str, str] = {}
    # One-way lead portfolios return positionSide=BOTH.  Keep a signed net
    # quantity for those rows so BUY/SELL can be interpreted from the
    # preceding rows in the page (positive=LONG, negative=SHORT).
    one_way_net: dict[tuple[str, str], Decimal] = {}
    ordered = sorted(
        operations,
        key=lambda item: (item.order_time, item.order_update_time, item.fingerprint),
    )
    for operation in ordered:
        direction = operation.position_direction
        opening = operation.is_opening
        if direction is None and operation.position_side == "BOTH":
            one_way_key = (operation.source_id, operation.symbol)
            current_signed = one_way_net.get(one_way_key, Decimal("0"))
            if operation.side == "BUY":
                direction = "SHORT" if current_signed < 0 else "LONG"
                opening = current_signed >= 0
            elif operation.side == "SELL":
                direction = "LONG" if current_signed > 0 else "SHORT"
                opening = current_signed <= 0
        if not direction:
            labels[operation.fingerprint] = "信号不明（不跟单）"
            continue
        # 历史展示也按带单来源隔离；同一币种在不同来源的仓位不能互相抵消。
        key = (operation.source_id, operation.symbol, direction)
        current = positions.get(key, Decimal("0"))
        quantity = max(operation.executed_qty, Decimal("0"))
        if opening:
            labels[operation.fingerprint] = "开仓" if current <= 0 else "补仓"
            positions[key] = current + quantity
        elif current <= 0:
            # 历史窗口没有对应开仓时，不能把它猜成全部平仓。
            labels[operation.fingerprint] = "未跟踪仓位平仓（不跟单）"
        else:
            tolerance = quantity_tolerance(current)
            if quantity >= current - tolerance:
                labels[operation.fingerprint] = "全部平仓"
                positions[key] = Decimal("0")
            else:
                labels[operation.fingerprint] = "减仓"
                positions[key] = max(current - quantity, Decimal("0"))
        if operation.position_side == "BOTH" and operation.side in {"BUY", "SELL"}:
            delta = quantity if operation.side == "BUY" else -quantity
            one_way_key = (operation.source_id, operation.symbol)
            one_way_net[one_way_key] = one_way_net.get(
                one_way_key, Decimal("0")
            ) + delta
    return labels


def _fetch_json(request: Request, timeout_seconds: int, context: str) -> Any:
    """发送请求并解析 JSON；网络/协议错误统一转为 BinanceApiError。"""
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            body = response.read().decode("utf-8")
    except HTTPError as exc:
        # 币安错误响应体通常带 {"code": ..., "msg": ...}，尽量带出原始原因。
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            detail = str(payload.get("msg") or payload.get("message") or "")
        except Exception:
            pass
        raise BinanceApiError(
            f"{context}返回 HTTP {exc.code}" + (f"：{detail}" if detail else "")
        ) from exc
    except URLError as exc:
        raise BinanceApiError(f"无法连接{context}：{exc.reason}") from exc
    except TimeoutError as exc:
        raise BinanceApiError(f"请求{context}超时") from exc
    except OSError as exc:
        raise BinanceApiError(f"请求{context}失败：{exc}") from exc
    except UnicodeError as exc:
        raise BinanceApiError(f"{context}返回了无法解码的数据") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise BinanceApiError(f"{context}返回了无法解析的数据") from exc


def _is_retryable_public_error(error_text: Any) -> bool:
    """判断公开接口错误是否适合短暂退避重试。

    418/IP ban 不是短暂 busy，继续快速重试只会延长封禁，因此明确禁止
    重试；普通 busy、限频和临时服务不可用才使用调用方的退避策略。
    """
    lowered = str(error_text or "").lower()
    if any(
        marker in lowered
        for marker in (
            "banned until",
            "ip banned",
            "http 418",
            "code 418",
            "418:",
        )
    ):
        return False
    return any(
        marker in lowered
        for marker in (
            "busy",
            "server busy",
            "service unavailable",
            "try again",
            "rate limit",
            "too many",
            "temporarily",
            "http 503",
            "code 503",
            "http 500",
            "http 502",
            "http 504",
            "bad gateway",
            "gateway timeout",
            "http 429",
            "code 429",
            "timeout",
            "timed out",
            "超时",
            "无法连接",
            "connection reset",
            "connection aborted",
            "连接重置",
            "网络错误",
            "暂时不可用",
            "频繁",
            "繁忙",
            "限流",
            "超载",
            "稍后重试",
        )
    )


def _is_algo_order_not_found_error(error_text: Any) -> bool:
    """判断条件单查询/撤销是否明确返回“订单已不存在”。

    Binance 在条件单已取消、已过期或已触发后，部分时间窗口会直接返回
    ``-2013 Order does not exist``，而不是一个带终态字段的订单对象。这个
    结果表示原条件单 ID 已经不再活动，不能无限保留旧 ID 让保护逻辑永久
    卡住；调用方仍会结合当前账户持仓判断是触发还是自然结束。
    """
    lowered = str(error_text or "").lower()
    return any(
        marker in lowered
        for marker in (
            "-2013",
            "code -2013",
            "order does not exist",
            "unknown order",
            "订单不存在",
            "未知订单",
        )
    )


def _is_retryable_order_query_error(error_text: Any) -> bool:
    """判断市价单提交后的查询错误是否适合短暂重试。"""
    return _is_retryable_public_error(error_text) or _is_algo_order_not_found_error(
        error_text
    )


def _is_successful_bapi_code(value: Any) -> bool:
    """兼容 BAPI 成功码 ``000000`` 与网关/测试中常见的 0/200。"""
    if isinstance(value, bool):
        # Python 中 False == 0；不能把异常响应里的布尔 false 当成成功码。
        return False
    return value in {0, 200} or str(value).strip() in {"0", "000000", "200"}


class TelegramApiError(RuntimeError):
    """Telegram 通知接口未能确认消息发送成功。"""


class TelegramNotifier:
    """向固定群组话题发送新带单信号通知。"""

    def __init__(self, bot_token: str, timeout_seconds: int = 10) -> None:
        token = (bot_token or "").strip()
        if not token:
            raise ValueError("Telegram Bot Token 不能为空")
        self._token = token
        self._timeout_seconds = timeout_seconds

    @staticmethod
    def signal_text(operation: Operation, action_label: str, follow_text: str) -> str:
        source = operation.source_label or operation.source_id or "未标注来源"
        if len(source) > 256:
            source = source[:253] + "..."
        direction = operation.position_direction or "不明"
        english_action = {
            "开仓": "Open",
            "补仓": "Add",
            "减仓": "Reduce",
            "全部平仓": "Close All",
            "启动前仓位平仓（忽略）": "Close pre-existing position (Ignored)",
            "其他来源已占用（忽略）": "Ignored (another source already owns position)",
            "信号数量无效（忽略）": "Ignored (invalid signal quantity)",
            "信号不明（忽略）": "Unknown signal (Ignored)",
            "开仓信号（仅监控）": "Open signal (Monitor only)",
            "平仓信号（仅监控）": "Close signal (Monitor only)",
            "信号不明（仅监控）": "Unknown signal (Monitor only)",
        }.get(str(action_label or "").strip(), str(action_label or "信号不明"))
        # follow_text 保留在方法签名中以兼容已有调用；Telegram 只推送信号本身。
        del follow_text
        signal_values = [
            f"来源：{source}",
            f"币种：{operation.symbol}",
            f"操作：{action_label}",
            f"方向：{direction}",
            f"数量：{format_number(operation.executed_qty)}",
            f"价格：{format_number(operation.avg_price)}",
            f"时间：{operation.timestamp_text}",
            f"直播：{TELEGRAM_LIVE_URL}",
        ]
        english_values = [
            f"Source: {source}",
            f"Symbol: {operation.symbol}",
            f"Action: {english_action}",
            f"Direction: {direction}",
            f"Quantity: {format_number(operation.executed_qty)}",
            f"Price: {format_number(operation.avg_price)}",
            f"Time: {operation.timestamp_text}",
            f"Live: {TELEGRAM_LIVE_URL}",
        ]
        return "\n".join(
            [*signal_values, TELEGRAM_SEPARATOR, *english_values]
        )

    def send_signal(self, operation: Operation, action_label: str, follow_text: str) -> None:
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_thread_id": TELEGRAM_MESSAGE_THREAD_ID,
            "text": self.signal_text(operation, action_label, follow_text),
            "disable_web_page_preview": True,
        }
        request = Request(
            TELEGRAM_SEND_MESSAGE_URL.format(token=self._token),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": REQUEST_HEADERS["User-Agent"],
            },
            method="POST",
        )
        retry_delays = (1.0, 2.0)
        for attempt in range(len(retry_delays) + 1):
            try:
                response = _fetch_json(request, self._timeout_seconds, "Telegram 通知接口")
                if not isinstance(response, dict) or response.get("ok") is not True:
                    description = (
                        response.get("description")
                        if isinstance(response, dict)
                        else None
                    )
                    raise TelegramApiError(
                        "Telegram 未确认消息发送成功"
                        + (f"：{description}" if description else "")
                    )
                return
            except BinanceApiError as exc:
                error = TelegramApiError(str(exc))
            except TelegramApiError as exc:
                error = exc
            if attempt >= len(retry_delays) or not _is_retryable_public_error(str(error)):
                raise error
            delay = retry_delays[attempt]
            logging.warning(
                "Telegram 推送遇到临时错误，第 %d 次重试（%.1f 秒后）：%s",
                attempt + 1,
                delay,
                error,
            )
            time.sleep(delay)


@dataclass(frozen=True)
class FollowOrder:
    """一条准备提交到币安 USDⓈ-M 合约的市价订单计划。"""

    symbol: str
    side: str  # BUY / SELL
    position_side: str  # LONG / SHORT（双向持仓模式）
    quantity: Decimal  # 合约基础币数量，已按 MARKET_LOT_SIZE 截断
    action_label: str
    step_size: Decimal  # MARKET_LOT_SIZE 步长，用于下单数量格式化
    client_order_id: str


@dataclass
class SessionPosition:
    """程序受管的同向仓位，可在重启后恢复用于减仓/平仓及自动重开。"""

    leader_qty: Decimal = Decimal("0")
    follower_qty: Decimal = Decimal("0")
    # 最近一次影响带单端会话仓位的信号时间；用于识别停机期间新增的减/平信号。
    last_signal_time: int = 0
    # 从持久状态或旧版信号日志接管的仓位，启动基线中的新开/补仓仍不会回放。
    recovered: bool = False
    # 固定金额模式以首次开仓信号的 USDT 名义价值作为补仓缩放基准。
    baseline_leader_notional: Decimal = Decimal("0")
    # 按比例模式同一来源+币种+方向的首笔实际成交基准。后续补仓先按
    # 带单信号相对于首单的名义倍数缩放，再应用本次下单前重新计算的比例。
    ratio_baseline_leader_notional: Decimal = Decimal("0")
    ratio_baseline_follower_notional: Decimal = Decimal("0")
    # 本程序受管数量的加权开仓均价；旧状态缺失时可从当前方向持仓均价回退。
    managed_entry_price: Decimal = Decimal("0")
    # 本程序创建的服务器端移动止盈条件单。只凭这些 ID 查询/撤销，绝不碰手动单。
    trailing_client_algo_id: str = ""
    trailing_algo_id: str = ""
    trailing_quantity: Decimal = Decimal("0")
    trailing_activate_price: Decimal = Decimal("0")
    trailing_activation_pct: Decimal = Decimal("0")
    trailing_callback_rate: Decimal = Decimal("0")
    # 最近一次成功提交移动止盈的时间；用于区分“刚提交尚未同步”与真正的
    # 已触发/已撤销终态。旧版状态文件缺失时按 0 兼容。
    trailing_created_at_ms: int = 0
    # 带单端当前同方向仓位的加权开仓均价。移动止盈触发后若带单端仍在场，
    # 程序会以这个价格作为再次开仓的回归目标；旧状态缺失时由信号日志补齐。
    leader_entry_price: Decimal = Decimal("0")
    # 移动止盈已触发、但带单端尚未平仓时的自动重新开仓状态。
    reentry_pending: bool = False
    reentry_target_price: Decimal = Decimal("0")
    reentry_fingerprint: str = ""
    reentry_status: str = ""
    # 每次移动止盈触发后递增；避免同一带单仓位多轮“止盈→回归→重开”
    # 复用上一轮已成交的合成订单指纹。
    reentry_generation: int = 0
    # 最近一条实际跟随成交的带单开/补仓信号。移动止盈本身没有带单信号行，
    # 因而把其 realizedPnl 累计到这条记录；合成重开不会覆盖该指纹。
    latest_signal_fingerprint: str = ""


@dataclass(frozen=True)
class PendingEntry:
    """等待价格回调后才执行的一条本次会话开/补仓信号。"""

    operation: Operation
    action_label: str
    target_price: Decimal


@dataclass(frozen=True)
class LeadLink:
    """界面中保存的带单链接及用户备注。"""

    url: str
    note: str = ""
    # 来源级移动止盈覆盖；None 表示继承全局设置。
    trailing_activation_pct: Decimal | None = None
    trailing_callback_rate: Decimal | None = None
    # 来源级最大保证金占用比例；None 表示不设来源上限。
    max_margin_pct: Decimal | None = None


@dataclass(frozen=True)
class LeadSource:
    """一个已校验的带单来源。"""

    portfolio_id: str
    url: str
    note: str = ""
    trailing_activation_pct: Decimal | None = None
    trailing_callback_rate: Decimal | None = None
    max_margin_pct: Decimal | None = None

    @property
    def label(self) -> str:
        # 页面链接可能很长，表格优先显示备注，同时保留 ID 便于核对。
        return f"{self.note} ({self.portfolio_id})" if self.note else self.portfolio_id


def operations_for_source(
    operations: list[Operation], source: LeadSource
) -> list[Operation]:
    """为公开记录加上来源，避免多个带单者的相同记录互相覆盖。"""
    return [
        replace(
            operation,
            fingerprint=f"{source.portfolio_id}:{operation.fingerprint}",
            source_id=source.portfolio_id,
            source_label=source.label,
        )
        for operation in operations
    ]


def _operation_history_key(operation: Operation) -> tuple[int, int, str]:
    """返回信号日志的稳定排序键（最新记录排在前面）。"""
    return (operation.order_time, operation.order_update_time, operation.fingerprint)


def operation_history_record(
    operation: Operation, follow_text: str = "", action_label: str = ""
) -> dict[str, Any]:
    """把 Operation 转成可跨版本保存的 JSON 记录。

    公开接口的原始字段也一并保留，便于以后接口字段增加时仍能追溯；
    Decimal 字段使用普通十进制字符串，避免浮点精度或科学计数法问题。
    """
    return {
        "fingerprint": operation.fingerprint,
        "source_id": operation.source_id,
        "source_label": operation.source_label,
        "symbol": operation.symbol,
        "side": operation.side,
        "position_side": operation.position_side,
        "order_type": operation.order_type,
        "executed_qty": format(operation.executed_qty, "f"),
        "avg_price": format(operation.avg_price, "f"),
        "total_pnl": format(operation.total_pnl, "f"),
        "leader_ratio_pct": (
            format(operation.leader_ratio_pct, "f")
            if operation.leader_ratio_pct is not None
            and operation.leader_ratio_pct.is_finite()
            else None
        ),
        "follower_realized_pnl": format(operation.follower_realized_pnl, "f"),
        "follower_pnl_event_count": max(int(operation.follower_pnl_event_count), 0),
        "follower_trailing_count": max(int(operation.follower_trailing_count), 0),
        "follower_pnl_pending_count": max(
            int(operation.follower_pnl_pending_count), 0
        ),
        "follower_pnl_order_keys": list(operation.follower_pnl_order_keys),
        "order_time": operation.order_time,
        "order_update_time": operation.order_update_time,
        "action_label": str(action_label or ""),
        "follow": str(follow_text or ""),
        "raw": dict(operation.raw),
    }


def operation_from_history_record(record: Any) -> Operation | None:
    """从 signal_history.json 的一条记录安全恢复 Operation。"""
    if not isinstance(record, dict):
        return None
    raw_value = record.get("raw")
    raw = dict(raw_value) if isinstance(raw_value, dict) else {}
    symbol = _normalize_symbol(record.get("symbol") or raw.get("symbol") or "")
    if not _is_valid_symbol(symbol):
        return None
    side = str(record.get("side") or raw.get("side") or "").strip().upper()
    position_side = str(
        record.get("position_side")
        or record.get("positionSide")
        or raw.get("positionSide")
        or raw.get("position_side")
        or ""
    ).strip().upper()
    order_type = str(
        record.get("order_type") or record.get("type") or raw.get("type") or ""
    ).strip().upper()
    source_id = str(record.get("source_id") or "").strip()
    source_label = str(record.get("source_label") or "").strip()
    if not source_label:
        source_label = source_id
    # 旧日志可能只保存了默认来源 ID；补上现在的默认备注，但不覆盖用户自定义备注。
    if source_id == DEFAULT_LEAD_PORTFOLIO_ID and (
        not source_label or source_label == source_id
    ):
        source_label = f"{DEFAULT_LEAD_NOTE} ({source_id})"
    try:
        order_time = int(_decimal(record.get("order_time") or raw.get("orderTime")))
        order_update_time = int(
            _decimal(
                record.get("order_update_time")
                or raw.get("orderUpdateTime")
                or order_time
            )
        )
        if order_update_time <= 0:
            order_update_time = order_time
    except (TypeError, ValueError, InvalidOperation, OverflowError):
        return None
    executed_qty = _decimal(record.get("executed_qty") or raw.get("executedQty"))
    avg_price = _decimal(
        record.get("avg_price") or raw.get("avgPrice") or raw.get("price")
    )
    total_pnl = _decimal(record.get("total_pnl") or raw.get("totalPnl"))
    if any(
        not value.is_finite() for value in (executed_qty, avg_price, total_pnl)
    ) or order_time <= 0 or order_update_time <= 0:
        return None
    fingerprint = str(record.get("fingerprint") or "").strip()
    if not fingerprint:
        canonical = json.dumps(
            {
                "source_id": source_id,
                "symbol": symbol,
                "side": side,
                "position_side": position_side,
                "order_type": order_type,
                "executed_qty": str(record.get("executed_qty") or raw.get("executedQty")),
                "avg_price": str(record.get("avg_price") or raw.get("avgPrice") or raw.get("price")),
                "order_time": order_time,
                "order_update_time": order_update_time,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        fingerprint = f"{source_id}:{digest}" if source_id else digest
    raw.setdefault("symbol", symbol)
    raw.setdefault("side", side)
    raw.setdefault("positionSide", position_side)
    raw.setdefault("type", order_type)
    raw.setdefault("executedQty", str(record.get("executed_qty") or "0"))
    raw.setdefault("avgPrice", str(record.get("avg_price") or "0"))
    raw.setdefault("totalPnl", str(record.get("total_pnl") or "0"))
    raw.setdefault("orderTime", order_time)
    raw.setdefault("orderUpdateTime", order_update_time)
    leader_ratio_pct = _finite_decimal_or_none(record.get("leader_ratio_pct"))
    if leader_ratio_pct is not None and leader_ratio_pct < 0:
        leader_ratio_pct = None
    follower_realized_pnl = _decimal(record.get("follower_realized_pnl"))
    if not follower_realized_pnl.is_finite():
        follower_realized_pnl = Decimal("0")

    def history_count(name: str) -> int:
        try:
            return max(0, int(_decimal(record.get(name))))
        except (TypeError, ValueError, InvalidOperation, OverflowError):
            return 0

    raw_order_keys = record.get("follower_pnl_order_keys")
    follower_pnl_order_keys = tuple(
        dict.fromkeys(
            str(item).strip()[:160]
            for item in (raw_order_keys if isinstance(raw_order_keys, list) else [])
            if str(item).strip()
        )
    )
    return Operation(
        symbol=symbol,
        side=side,
        position_side=position_side,
        order_type=order_type,
        executed_qty=executed_qty,
        avg_price=avg_price,
        total_pnl=total_pnl,
        order_time=order_time,
        order_update_time=order_update_time,
        fingerprint=fingerprint,
        raw=raw,
        source_id=source_id,
        source_label=source_label,
        leader_ratio_pct=leader_ratio_pct,
        follower_realized_pnl=follower_realized_pnl,
        follower_pnl_event_count=history_count("follower_pnl_event_count"),
        follower_trailing_count=history_count("follower_trailing_count"),
        follower_pnl_pending_count=history_count("follower_pnl_pending_count"),
        follower_pnl_order_keys=follower_pnl_order_keys,
    )


def _xlsx_column_name(index: int) -> str:
    """把 0-based 列号转换为 Excel 列名（A、B … AA）。"""
    result = ""
    value = int(index) + 1
    while value:
        value, remainder = divmod(value - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _xlsx_number_text(value: Any) -> str:
    """把 Decimal/数字转换成 Excel XML 可接受的十进制文本。"""
    if isinstance(value, Decimal):
        if not value.is_finite():
            return ""
        text = format(value, "f")
    elif isinstance(value, bool):
        return "1" if value else "0"
    else:
        try:
            decimal_value = Decimal(str(value))
            if not decimal_value.is_finite():
                return ""
            text = format(decimal_value, "f")
        except (InvalidOperation, ValueError, TypeError):
            return ""
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _xlsx_display_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format_number(value, 12)
    return str(value)


def _xlsx_width(value: Any) -> int:
    """粗略估计中英文混排宽度，用于导出表格的可读列宽。"""
    text = _xlsx_display_text(value)
    return sum(2 if ord(char) > 127 else 1 for char in text)


def write_signal_history_xlsx(
    path: str | Path, headers: list[str], rows: list[list[Any]]
) -> None:
    """使用 Python 标准库生成单工作表 XLSX，避免打包时引入额外依赖。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    all_rows = [headers, *rows]
    column_count = max(len(headers), max((len(row) for row in rows), default=0))
    row_count = len(all_rows)
    last_cell = f"{_xlsx_column_name(max(column_count - 1, 0))}{row_count}"
    width_values: list[int] = []
    for column_index in range(column_count):
        width = max((_xlsx_width(row[column_index]) for row in all_rows if column_index < len(row)), default=0)
        width_values.append(min(max(width + 2, 10), 42))

    def cell_xml(row_number: int, column_index: int, value: Any, style: int = 0) -> str:
        if value is None or value == "":
            return ""
        ref = f"{_xlsx_column_name(column_index)}{row_number}"
        if isinstance(value, Decimal) or isinstance(value, (int, float)) and not isinstance(value, bool):
            number = _xlsx_number_text(value)
            if not number:
                return ""
            numeric_style = 2 if style == 0 else style
            return f'<c r="{ref}" s="{numeric_style}" t="n"><v>{number}</v></c>'
        text_value = xml_escape(_xlsx_display_text(value))
        return (
            f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">'
            f"{text_value}</t></is></c>"
        )

    sheet_rows: list[str] = []
    for row_number, row in enumerate(all_rows, start=1):
        style = 1 if row_number == 1 else 0
        cells = "".join(
            cell_xml(row_number, column_index, row[column_index], style)
            for column_index in range(len(row))
        )
        sheet_rows.append(f'<row r="{row_number}">{cells}</row>')
    cols = "".join(
        f'<col min="{index + 1}" max="{index + 1}" width="{width}" customWidth="1"/>'
        for index, width in enumerate(width_values)
    )
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>"""
    package_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="信号列表" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""
    styles = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="1"><numFmt numFmtId="164" formatCode="0.##########"/></numFmts>
  <fonts count="2">
    <font><sz val="11"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/></font>
  </fonts>
  <fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFD9EAF7"/><bgColor indexed="64"/></patternFill></fill></fills>
  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="3">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
    <xf numFmtId="0" fontId="1" fillId="1" borderId="0" applyFont="1" applyFill="1"/>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/>
  </cellXfs>
</styleSheet>"""
    sheet = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <dimension ref="A1:{last_cell}"/>
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{"".join(sheet_rows)}</sheetData>
  <autoFilter ref="A1:{last_cell}"/>
  <pageMargins left="0.25" right="0.25" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>
</worksheet>'''
    now_text = datetime.now().isoformat(timespec="seconds")
    core = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:title>带单信号列表</dc:title><dc:creator>LimeFinance</dc:creator>
  <dcterms:created xsi:type="dcterms:W3CDTF">{now_text}</dcterms:created>
</cp:coreProperties>'''
    app_props = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>LimeFinance</Application><AppVersion>1.0</AppVersion>
</Properties>"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", package_rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/styles.xml", styles)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        archive.writestr("docProps/core.xml", core)
        archive.writestr("docProps/app.xml", app_props)


class FollowOrderPlanner:
    """把带单者操作记录换算成我的等比例订单计划；纯计算，不联网。"""

    @staticmethod
    def _validate_market_quantity(
        quantity: Decimal,
        price: Decimal,
        min_qty: Decimal,
        max_qty: Decimal,
        min_notional: Decimal,
    ) -> str | None:
        if any(
            not value.is_finite()
            for value in (quantity, price, min_qty, max_qty, min_notional)
        ):
            return "交易所市价单过滤器或价格不是有效有限数值，已安全跳过"
        if quantity <= 0:
            return "按规则截断后的下单数量为 0"
        if min_qty <= 0 or max_qty <= 0 or min_notional <= 0:
            return "交易所市价单过滤器不完整，已安全跳过"
        if quantity < min_qty:
            return "数量低于交易所市价单最小数量，跳过"
        if quantity > max_qty:
            return "数量超过交易所市价单最大数量，已安全跳过"
        if quantity * price < min_notional:
            return "名义金额低于交易所最小限额，跳过"
        return None

    def plan(
        self,
        operation: Operation,
        action_label: str,
        ratio: Decimal,
        market_price: Decimal,
        tracked_leader_qty: Decimal,
        tracked_follower_qty: Decimal,
        actual_follower_qty: Decimal,
        market_step_size: Decimal,
        market_min_qty: Decimal,
        market_max_qty: Decimal,
        min_notional: Decimal,
        client_order_id: str,
        open_amount_mode: str = DEFAULT_OPEN_AMOUNT_MODE,
        fixed_open_notional: Decimal = Decimal(DEFAULT_FIXED_OPEN_NOTIONAL),
        fixed_baseline_leader_notional: Decimal = Decimal("0"),
        ratio_baseline_leader_notional: Decimal = Decimal("0"),
        ratio_baseline_follower_notional: Decimal = Decimal("0"),
        use_ratio_baseline: bool = False,
    ) -> tuple[FollowOrder | None, str]:
        """返回 (订单计划, 说明)；无法执行时订单计划为 None，说明给出原因。

            开仓/补仓默认按带单名义金额和固定比例换算为基础币 quantity，
            也可以按用户指定的固定 USDT 名义价值换算。固定金额模式第一笔
            开仓为基准，后续补仓金额按“本次带单信号名义价值 ÷ 首次开仓信号
            名义价值”缩放；按比例模式对同一来源+币种+方向也保存首笔实际
            成交基准，补仓先按同一倍数缩放，再应用当前有效比例；
        减仓/平仓按本程序已受管的仓位与带单仓位的实际缩减比例计算，
        永远不会按账户的全部同方向持仓盲目平仓。
        """
        direction = operation.position_direction
        if not direction:
            return None, "记录方向或开平方向不明，已安全跳过"
        signal_qty = _decimal(operation.executed_qty)
        signal_price = _decimal(operation.avg_price)
        if not signal_qty.is_finite() or not signal_price.is_finite():
            return None, "信号数量或成交均价不是有效有限数值，已安全跳过"
        opening = action_label in {"开仓", "补仓"}
        closing = action_label in {"减仓", "全部平仓"}
        if not opening and not closing:
            return None, f"操作标签 {action_label} 不在可跟单范围内"
        if operation.quote_asset != "USDT":
            return None, f"仅支持 USDT 保证金合约，当前为 {operation.quote_asset}"

        if direction == "LONG":
            side = "BUY" if opening else "SELL"
        else:
            side = "SELL" if opening else "BUY"

        price = _decimal(market_price)
        step_size = _decimal(market_step_size)
        min_qty = _decimal(market_min_qty)
        max_qty = _decimal(market_max_qty)
        min_value = _decimal(min_notional)
        if not all(
            value.is_finite()
            for value in (price, step_size, min_qty, max_qty, min_value)
        ):
            return None, "交易所市价单参数不是有效有限数值"
        if price <= 0:
            return None, "标记价格无效，无法换算数量"
        if step_size <= 0:
            return None, "交易所未返回有效的市价单数量步长，已安全跳过"

        quantity: Decimal
        note = ""
        if opening:
            amount_mode = str(open_amount_mode or DEFAULT_OPEN_AMOUNT_MODE).strip().lower()
            if amount_mode == "fixed":
                base_notional = _decimal(fixed_open_notional)
                if not base_notional.is_finite() or base_notional <= 0:
                    return None, "固定开仓金额必须大于 0 USDT 名义价值"
                target_notional = base_notional
                if action_label == "补仓":
                    baseline_notional = _decimal(fixed_baseline_leader_notional)
                    signal_notional = signal_qty * signal_price
                    if (
                        baseline_notional.is_finite()
                        and baseline_notional > 0
                        and signal_notional.is_finite()
                        and signal_notional > 0
                    ):
                        scale = signal_notional / baseline_notional
                        if not scale.is_finite() or scale <= 0:
                            return None, "带单补仓相对首次开仓的比例无效，已安全跳过"
                        target_notional = base_notional * scale
                        note = (
                            f"固定基准 {format_number(base_notional)} USDT × "
                            f"带单比例 {format_number(scale, 8)} = "
                            f"{format_number(target_notional)} USDT"
                        )
                    else:
                        # 旧版状态文件可能没有保存首次开仓名义价值；
                        # 仍以固定金额下单，避免因升级而直接丢失补仓信号。
                        note = (
                            f"固定名义价值 {format_number(base_notional)} USDT"
                            "（缺少首次开仓基准，按 1 倍处理）"
                        )
                else:
                    note = f"固定名义价值 {format_number(base_notional)} USDT（首单基准）"
            else:
                ratio = _decimal(ratio)
                if not ratio.is_finite() or ratio <= 0:
                    return None, "跟单比例尚未就绪，已安全跳过"
                signal_notional = signal_qty * signal_price
                if not signal_notional.is_finite() or signal_notional <= 0:
                    return None, "带单名义金额无效，已安全跳过"
                baseline_leader = _decimal(ratio_baseline_leader_notional)
                baseline_follower = _decimal(ratio_baseline_follower_notional)
                use_baseline = bool(use_ratio_baseline) or action_label == "补仓"
                if (
                    use_baseline
                    and baseline_leader.is_finite()
                    and baseline_leader > 0
                    and baseline_follower.is_finite()
                    and baseline_follower > 0
                ):
                    scale = signal_notional / baseline_leader
                    baseline_ratio = baseline_follower / baseline_leader
                    if (
                        not scale.is_finite()
                        or scale <= 0
                        or not baseline_ratio.is_finite()
                        or baseline_ratio <= 0
                    ):
                        return None, "同来源首单基准无效，已安全跳过"
                    # 用首单实际成交名义作为基准，处理数量步长截断造成的
                    # 微小误差；再按本次最新有效比例复利调整。
                    target_notional = (
                        baseline_follower * scale * ratio / baseline_ratio
                    )
                    note = (
                        f"首单基准 {format_number(baseline_follower)} USDT × "
                        f"带单倍数 {format_number(scale, 8)} × "
                        f"当前比例 {format_number(ratio, 12)}"
                    )
                else:
                    target_notional = signal_notional * ratio
                if not target_notional.is_finite() or target_notional <= 0:
                    return None, "带单名义价值或跟单比例无效，已安全跳过"
            quantity = truncate_step(target_notional / price, step_size)
            reason = self._validate_market_quantity(
                quantity, price, min_qty, max_qty, min_value
            )
            if reason:
                return None, reason
        else:
            leader_qty = _decimal(tracked_leader_qty)
            follower_qty = _decimal(tracked_follower_qty)
            actual_qty = _decimal(actual_follower_qty)
            if any(
                not value.is_finite()
                for value in (leader_qty, follower_qty, actual_qty)
            ):
                return None, "受管仓位数量不是有效有限数值，已安全跳过"
            if leader_qty <= 0 or follower_qty <= 0:
                return None, "没有可关联的受管跟单仓位，已安全跳过"
            available_qty = min(follower_qty, actual_qty)
            if available_qty <= 0:
                return None, "账户没有可平的受管仓位，已安全跳过"
            source_close_qty = max(signal_qty, Decimal("0"))
            source_is_full_close = source_close_qty >= leader_qty - quantity_tolerance(leader_qty)
            if action_label == "全部平仓" or source_is_full_close:
                quantity = truncate_step(available_qty, step_size)
                if quantity < available_qty - quantity_tolerance(available_qty):
                    return None, "受管仓位不符合市价数量精度，无法安全全部平仓"
                if source_is_full_close and action_label != "全部平仓":
                    note = "带单减仓覆盖已跟踪仓位，按受管仓位全部平仓"
            else:
                quantity = truncate_step(
                    available_qty * source_close_qty / leader_qty, step_size
                )
            reason = self._validate_market_quantity(
                quantity, price, min_qty, max_qty, min_value
            )
            if reason:
                return None, reason

        return (
            FollowOrder(
                symbol=operation.symbol,
                side=side,
                position_side=direction,
                quantity=quantity,
                action_label=action_label,
                step_size=step_size,
                client_order_id=client_order_id,
            ),
            note,
        )


class BinancePublicClient:
    """只访问币安公开读取接口的轻量客户端。"""

    def __init__(self, timeout_seconds: int = 15) -> None:
        self.timeout_seconds = timeout_seconds
        # 历史接口的 start/endTime 也必须使用 Binance 时间；本机时钟偏移
        # 会让接口查询到未来/过去的窗口，从而看起来像没有历史记录。
        self._server_time_offset_ms = 0
        # 公开接口返回 418/429 时暂缓所有公开请求，避免多来源轮询继续
        # 撞限频或延长 IP 封禁；冷却结束后由下一轮自动恢复。
        self._cooldown_until = 0.0
        self._cooldown_reason = ""

    @property
    def server_time_offset_ms(self) -> int:
        return int(self._server_time_offset_ms)

    def set_server_time_offset(self, offset_ms: int) -> None:
        self._server_time_offset_ms = int(offset_ms)

    def sync_server_time(self) -> bool:
        """校准公开历史查询使用的时间窗口，不修改 Windows 系统时钟。"""
        try:
            request = Request(
                f"{FUTURES_BASE_URL}/fapi/v1/time",
                headers={
                    "Accept": "application/json",
                    "User-Agent": REQUEST_HEADERS["User-Agent"],
                },
                method="GET",
            )
            data = self._json_request(request)
            if not isinstance(data, dict):
                raise BinanceApiError("Binance 服务端时间返回格式异常")
            server_time = int(_decimal(data.get("serverTime")))
            if server_time <= 0:
                raise BinanceApiError("Binance 服务端时间无效")
            self._server_time_offset_ms = server_time - int(time.time() * 1000)
            logging.info(
                "公开历史查询时间已校准：偏移 %+d ms（服务端北京时间 %s）",
                self._server_time_offset_ms,
                format_timestamp(server_time),
            )
            return True
        except Exception as exc:
            logging.warning(
                "公开历史查询时间校准失败，保持原偏移 %+d ms：%s",
                self._server_time_offset_ms,
                exc,
            )
            return False

    def _apply_cooldown_from_error(self, error_text: str) -> None:
        """根据 HTTP/Binance 限频错误设置公开接口冷却时间。"""
        lowered = str(error_text or "").lower()
        cooldown_seconds = 0.0
        ban_match = re.search(r"banned\s+until\s+(\d{10,})", lowered)
        if ban_match:
            try:
                until_ms = int(ban_match.group(1))
                cooldown_seconds = max(
                    0.0, min(until_ms / 1000 - time.time(), 24 * 60 * 60)
                )
            except (TypeError, ValueError, OverflowError):
                cooldown_seconds = 300.0
        elif any(marker in lowered for marker in ("http 418", "code 418")):
            cooldown_seconds = 300.0
        elif any(marker in lowered for marker in ("http 429", "code 429")):
            cooldown_seconds = 10.0
        elif any(
            marker in lowered
            for marker in ("too many requests", "rate limit", "限流", "频繁")
        ):
            cooldown_seconds = 10.0
        if cooldown_seconds > 0:
            self._cooldown_until = max(
                self._cooldown_until, time.monotonic() + cooldown_seconds
            )
            self._cooldown_reason = str(error_text)
            logging.error(
                "币安公开接口进入冷却 %.0f 秒：%s",
                cooldown_seconds,
                error_text,
            )

    def _json_request(self, request: Request) -> Any:
        now = time.monotonic()
        if now < self._cooldown_until:
            remaining = max(1, int(self._cooldown_until - now))
            raise BinanceApiError(
                f"币安公开接口暂缓请求（约 {remaining} 秒；{self._cooldown_reason or '触发限频'}）"
            )
        try:
            return _fetch_json(request, self.timeout_seconds, "币安公开接口")
        except BinanceApiError as exc:
            error_text = str(exc)
            self._apply_cooldown_from_error(error_text)
            raise

    def fetch_operations(
        self,
        portfolio_id: str,
        history_days: int = 30,
        page_size: int = HISTORY_PAGE_SIZE,
    ) -> list[Operation]:
        """读取带单接口返回的单页记录，不分页追读更早的历史。"""
        portfolio_id = extract_portfolio_id(portfolio_id)
        history_days = max(1, min(int(history_days), 90))
        page_size = max(1, min(int(page_size), 100))
        end_time = int(time.time() * 1000) + self._server_time_offset_ms
        payload = {
            "portfolioId": portfolio_id,
            "startTime": end_time - history_days * 24 * 60 * 60 * 1000,
            "endTime": end_time,
            "pageSize": page_size,
        }
        request = Request(
            ORDER_HISTORY_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=REQUEST_HEADERS,
            method="POST",
        )
        response = self._json_request(request)
        if not isinstance(response, dict):
            raise BinanceApiError("带单记录接口返回格式异常")
        raw_code = response.get("code")
        success_flag = response.get("success")
        if (
            success_flag is False
            or (
                isinstance(success_flag, str)
                and success_flag.strip().lower() in {"false", "0", "no"}
            )
            or (
                raw_code is not None
                and str(raw_code).strip()
                and not _is_successful_bapi_code(raw_code)
            )
        ):
            message = str(response.get("message") or response.get("msg") or "未知错误")
            self._apply_cooldown_from_error(message)
            raise BinanceApiError(f"带单记录接口错误：{message}")
        data = response.get("data") or {}
        if not isinstance(data, dict):
            raise BinanceApiError("带单记录接口返回的数据格式异常")
        rows = data.get("list") or []
        if not isinstance(rows, list):
            raise BinanceApiError("带单记录接口的列表格式异常")
        operations: list[Operation] = []
        skipped = 0
        for item in rows:
            if not isinstance(item, dict):
                skipped += 1
                continue
            try:
                operations.append(Operation.from_api(item))
            except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
                # 单行字段损坏不应让同一页的其他历史记录全部消失。
                skipped += 1
                logging.warning(
                    "跳过格式异常的带单记录（来源 %s，交易对 %s）：%s",
                    portfolio_id,
                    str(item.get("symbol") or item.get("baseAsset") or "—").strip(),
                    exc,
                )
        if skipped:
            logging.warning(
                "带单记录接口本页跳过 %d 条格式异常记录（来源 %s）",
                skipped,
                portfolio_id,
            )
        return operations

    def fetch_leader_margin(self, portfolio_id: str) -> Decimal:
        """读取带单者保证金余额（lead-portfolio/detail 公开接口）。"""
        portfolio_id = extract_portfolio_id(portfolio_id)
        request = Request(
            f"{LEAD_PORTFOLIO_DETAIL_URL}?portfolioId={portfolio_id}",
            headers=REQUEST_HEADERS,
            method="GET",
        )
        response = self._json_request(request)
        if not isinstance(response, dict):
            raise BinanceApiError("带单详情接口返回格式异常")
        raw_code = response.get("code")
        success_flag = response.get("success")
        if (
            success_flag is False
            or (
                isinstance(success_flag, str)
                and success_flag.strip().lower() in {"false", "0", "no"}
            )
            or (
                raw_code is not None
                and str(raw_code).strip()
                and not _is_successful_bapi_code(raw_code)
            )
        ):
            message = str(response.get("message") or response.get("msg") or "未知错误")
            self._apply_cooldown_from_error(message)
            raise BinanceApiError(f"带单详情接口错误：{message}")
        data = response.get("data") or {}
        if not isinstance(data, dict):
            raise BinanceApiError("带单详情接口返回的数据格式异常")
        margin = _decimal(data.get("marginBalance"))
        if not margin.is_finite() or margin <= 0:
            raise BinanceApiError("带单详情接口未返回有效的保证金余额")
        return margin

    def fetch_mark_price(self, symbol: str) -> Decimal:
        symbol = (symbol or "").upper().strip()
        if not _is_valid_symbol(symbol):
            raise BinanceApiError("交易对格式不正确")
        request = Request(
            _symbol_query_url(FUTURES_MARK_PRICE_URL, symbol),
            headers={"Accept": "application/json", "User-Agent": REQUEST_HEADERS["User-Agent"]},
            method="GET",
        )
        data = self._json_request(request)
        if not isinstance(data, dict):
            raise BinanceApiError("标记价格接口返回格式异常")
        price = _decimal(data.get("markPrice"))
        if not price.is_finite() or price <= 0:
            raise BinanceApiError(f"未取得 {symbol} 的有效标记价格")
        return price

    def fetch_last_price(self, symbol: str) -> Decimal:
        """读取合约最新成交价，用于回调及自动模式的开仓时机判断。"""
        symbol = (symbol or "").upper().strip()
        if not _is_valid_symbol(symbol):
            raise BinanceApiError("交易对格式不正确")
        request = Request(
            _symbol_query_url(FUTURES_LAST_PRICE_URL, symbol),
            headers={"Accept": "application/json", "User-Agent": REQUEST_HEADERS["User-Agent"]},
            method="GET",
        )
        data = self._json_request(request)
        if not isinstance(data, dict):
            raise BinanceApiError("最新价格接口返回格式异常")
        price = _decimal(data.get("price"))
        if not price.is_finite() or price <= 0:
            raise BinanceApiError(f"未取得 {symbol} 的有效最新价")
        return price


class BinanceFuturesTrader:
    """通过带签名的币安 USDT 合约接口执行真实跟单订单。

    下单默认按双向持仓模式（Hedge Mode）携带 positionSide；
    时间戳以服务端时间校准，避免本机时钟偏差导致 -1021 错误。
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = FUTURES_BASE_URL,
        timeout_seconds: int = 15,
        clock: Callable[[], int] | None = None,
        system_time_setter: Callable[[int], tuple[bool, str]] | None = None,
    ) -> None:
        api_key = (api_key or "").strip()
        api_secret = (api_secret or "").strip()
        if not api_key or not api_secret:
            raise ValueError("API Key 和 Secret 不能为空")
        self._api_key = api_key
        self._api_secret = api_secret
        self.base_url = (base_url or FUTURES_BASE_URL).rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._server_time_offset = 0
        # 生产环境使用 Windows SetSystemTime；注入点便于离线测试而不会改动测试机时钟。
        self._system_time_setter = system_time_setter or set_windows_system_time
        self._last_server_time_ms: int | None = None
        self._last_server_time_sync_at: float | None = None
        self._last_system_time_sync_ok: bool | None = None
        self._last_system_time_sync_message = ""
        self._filters: dict[str, tuple[int, dict[str, Decimal]]] = {}
        self._filters_lock = threading.Lock()
        self._position_leverage_cache: dict[
            tuple[str, str], tuple[float, Decimal]
        ] = {}
        self._position_leverage_lock = threading.Lock()
        self._max_leverage_cache: dict[str, tuple[float, int]] = {}
        self._max_leverage_lock = threading.Lock()

    @property
    def server_time_offset_ms(self) -> int:
        """当前签名时间相对本机 ``time.time()`` 的毫秒偏移。"""
        return int(self._server_time_offset)

    def sync_server_time(self, adjust_system_clock: bool = False) -> bool:
        """通过 Binance ``/fapi/v1/time`` 校准签名时间，并可同步 Windows 时钟。

        服务端接口失败时保持上一次偏移，不抛异常。``adjust_system_clock`` 只在
        监控循环的启动和每小时调度点传入 ``True``；普通调用仍只校准程序偏移。
        Windows 系统时钟同步失败不会阻断跟单，因为签名仍使用本次获取的服务端偏移。
        """
        try:
            request = Request(
                f"{self.base_url}/fapi/v1/time",
                headers={
                    "Accept": "application/json",
                    "User-Agent": REQUEST_HEADERS["User-Agent"],
                },
                method="GET",
            )
            data = _fetch_json(request, self.timeout_seconds, "币安合约接口")
            server = int(_decimal(data.get("serverTime")))
            if server <= 0:
                raise BinanceApiError("Binance 服务端时间无效")

            local_before = self._clock()
            system_time_ok: bool | None = None
            system_time_message = "未请求 Windows 系统时钟同步"
            if adjust_system_clock:
                try:
                    system_time_ok, system_time_message = self._system_time_setter(server)
                except Exception as exc:
                    system_time_ok = False
                    system_time_message = f"Windows 系统时钟同步异常：{exc}"
                self._last_system_time_sync_ok = bool(system_time_ok)
                self._last_system_time_sync_message = system_time_message
                if system_time_ok:
                    # 系统时钟成功调整后，重新计算偏移，避免把旧偏移重复叠加。
                    self._server_time_offset = server - self._clock()
                else:
                    self._server_time_offset = server - local_before
                    logging.warning("%s", system_time_message)
            else:
                self._server_time_offset = server - local_before

            self._last_server_time_ms = server
            self._last_server_time_sync_at = time.monotonic()
            offset = self.server_time_offset_ms
            beijing_text = format_timestamp(server)
            if adjust_system_clock and system_time_ok:
                system_text = "Windows 系统时钟已同步"
            elif adjust_system_clock:
                system_text = f"Windows 系统时钟未同步：{system_time_message}"
            else:
                system_text = "未请求 Windows 系统时钟同步"
            logging.info(
                "已通过 Binance 服务端时间校准签名时间：服务端北京时间 %s，偏移 %+d ms；%s",
                beijing_text,
                offset,
                system_text,
            )
            return True
        except Exception as exc:
            logging.warning("Binance 服务端时间校准失败，保持原偏移 %+d ms：%s", self.server_time_offset_ms, exc)
            return False

    def _timestamp(self) -> int:
        return self._clock() + self._server_time_offset

    def _signed_request(self, method: str, path: str, params: dict[str, Any]) -> Any:
        query_params = {key: value for key, value in params.items() if value is not None}
        query_params["timestamp"] = self._timestamp()
        query_params["recvWindow"] = 10000
        query = urlencode(sorted(query_params.items()))
        signature = hmac.new(
            self._api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        request = Request(
            f"{self.base_url}{path}?{query}&signature={signature}",
            headers={
                "Accept": "application/json",
                "User-Agent": REQUEST_HEADERS["User-Agent"],
                "X-MBX-APIKEY": self._api_key,
            },
            method=method,
        )
        return _fetch_json(request, self.timeout_seconds, "币安合约接口")

    def fetch_max_initial_leverage(self, symbol: str) -> int:
        """Read the highest initial leverage allowed for ``symbol``.

        ``GET /fapi/v1/leverageBracket`` is a signed user-data endpoint even
        though it describes exchange brackets.  Binance has returned both a
        one-item list and a single object for symbol-filtered requests over
        time, so the parser deliberately accepts both shapes.
        """
        normalized_symbol = _normalize_leverage_symbol(symbol)
        if not _is_valid_symbol(normalized_symbol):
            raise ValueError("交易对格式不合法")
        now = time.monotonic()
        with self._max_leverage_lock:
            cached = self._max_leverage_cache.get(normalized_symbol)
            if cached and now - cached[0] < LEVERAGE_CACHE_SECONDS:
                return cached[1]

        result = self._signed_request(
            "GET", "/fapi/v1/leverageBracket", {"symbol": normalized_symbol}
        )
        self._check_error(result, "杠杆档位查询")
        if isinstance(result, dict):
            rows: list[Any] = [result]
        elif isinstance(result, list):
            rows = result
        else:
            rows = []

        maximum = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_symbol = str(row.get("symbol") or "").strip().upper()
            if row_symbol and row_symbol != normalized_symbol:
                continue
            brackets = row.get("brackets")
            if not isinstance(brackets, list):
                # A defensive fallback for wrappers that return the bracket
                # array directly under ``data``/``list``.
                brackets = row.get("data") or row.get("list") or []
            if not isinstance(brackets, list):
                continue
            for bracket in brackets:
                if not isinstance(bracket, dict):
                    continue
                candidate = _finite_decimal_or_none(
                    bracket.get("initialLeverage")
                )
                if (
                    candidate is not None
                    and candidate.is_finite()
                    and candidate >= 1
                    and candidate == candidate.to_integral_value()
                ):
                    maximum = max(maximum, int(candidate))
        if maximum <= 0:
            raise BinanceApiError(f"杠杆档位接口未返回 {normalized_symbol} 的最高杠杆")
        # Never cache an impossible value even if Binance adds a larger tier;
        # the endpoint's integer leverage parameter currently tops out at 125.
        maximum = min(maximum, MAX_INITIAL_LEVERAGE)
        with self._max_leverage_lock:
            self._max_leverage_cache[normalized_symbol] = (time.monotonic(), maximum)
        return maximum

    def change_initial_leverage(self, symbol: str, leverage: int | str | Decimal) -> dict[str, Any]:
        """Set one symbol's initial leverage via signed ``POST /fapi/v1/leverage``."""
        normalized_symbol = _normalize_leverage_symbol(symbol)
        if not _is_valid_symbol(normalized_symbol):
            raise ValueError("交易对格式不合法")
        parsed = _finite_decimal_or_none(leverage)
        if (
            parsed is None
            or parsed < Decimal("1")
            or parsed > Decimal(str(MAX_INITIAL_LEVERAGE))
            or parsed != parsed.to_integral_value()
        ):
            raise ValueError("初始杠杆必须是 1 到 125 之间的整数")
        target = int(parsed)
        result = self._signed_request(
            "POST",
            "/fapi/v1/leverage",
            {"symbol": normalized_symbol, "leverage": target},
        )
        self._check_error(result, "初始杠杆设置")
        if not isinstance(result, dict):
            raise BinanceApiError("初始杠杆接口返回格式异常")
        response_leverage = _finite_decimal_or_none(result.get("leverage"))
        if (
            response_leverage is not None
            and response_leverage.is_finite()
            and response_leverage >= 1
            and response_leverage == response_leverage.to_integral_value()
        ):
            result = dict(result)
            result["leverage"] = int(response_leverage)
        return result

    def set_initial_leverage_capped(
        self, symbol: str, requested_leverage: int | str | Decimal
    ) -> dict[str, Any]:
        """Apply a requested leverage, clipping it to the symbol's max tier."""
        requested = _finite_decimal_or_none(requested_leverage)
        if (
            requested is None
            or requested < Decimal("1")
            or requested > Decimal(str(MAX_INITIAL_LEVERAGE))
            or requested != requested.to_integral_value()
        ):
            raise ValueError("目标杠杆必须是 1 到 125 之间的整数")
        requested_int = int(requested)
        maximum = self.fetch_max_initial_leverage(symbol)
        effective = min(requested_int, maximum)
        response = self.change_initial_leverage(symbol, effective)
        actual = _finite_decimal_or_none(response.get("leverage"))
        actual_int = (
            int(actual)
            if actual is not None
            and actual.is_finite()
            and actual >= 1
            and actual == actual.to_integral_value()
            else effective
        )
        return {
            "symbol": _normalize_leverage_symbol(symbol),
            "requested": requested_int,
            "max": maximum,
            "leverage": actual_int,
            "response": response,
        }

    def fetch_tradable_usdt_perpetual_symbols(self) -> list[str]:
        """Return every currently tradable USDT-margined perpetual symbol.

        The one-click account-leverage action must cover symbols that have not
        appeared in a copied signal yet; otherwise a later first trade could
        still inherit the account's old 5x default.  ``exchangeInfo`` is a
        public market-data endpoint, so this discovery intentionally does not
        consume signed-account request quota.
        """
        request = Request(
            f"{self.base_url}/fapi/v1/exchangeInfo",
            headers={
                "Accept": "application/json",
                "User-Agent": REQUEST_HEADERS["User-Agent"],
            },
            method="GET",
        )
        data = _fetch_json(request, self.timeout_seconds, "币安合约接口")
        rows = data.get("symbols") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise BinanceApiError("交易所未返回可交易合约列表")

        symbols: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "").upper() != "TRADING":
                continue
            if str(row.get("contractType") or "").upper() != "PERPETUAL":
                continue
            if str(row.get("quoteAsset") or "").upper() != "USDT":
                continue
            if str(row.get("marginAsset") or "").upper() != "USDT":
                continue
            symbol = _normalize_leverage_symbol(row.get("symbol"))
            if _is_valid_symbol(symbol) and symbol.endswith("USDT"):
                symbols.add(symbol)
        if not symbols:
            raise BinanceApiError("交易所当前未返回可交易的 USDT 永续合约")
        return sorted(symbols)

    def fetch_all_max_initial_leverages(self) -> dict[str, int]:
        """Read maximum initial leverage for all symbols in one signed call.

        Calling the bracket endpoint without ``symbol`` avoids an additional
        signed request for each contract during the one-click account setup.
        The response is still checked and normalized before any leverage is
        changed.
        """
        result = self._signed_request("GET", "/fapi/v1/leverageBracket", {})
        self._check_error(result, "杠杆档位查询")
        rows = result if isinstance(result, list) else [result]
        limits: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = _normalize_leverage_symbol(row.get("symbol"))
            if not _is_valid_symbol(symbol):
                continue
            brackets = row.get("brackets")
            if not isinstance(brackets, list):
                continue
            maximum = 0
            for bracket in brackets:
                if not isinstance(bracket, dict):
                    continue
                candidate = _finite_decimal_or_none(bracket.get("initialLeverage"))
                if (
                    candidate is not None
                    and candidate.is_finite()
                    and candidate >= 1
                    and candidate == candidate.to_integral_value()
                ):
                    maximum = max(maximum, int(candidate))
            if maximum > 0:
                maximum = min(maximum, MAX_INITIAL_LEVERAGE)
                limits[symbol] = maximum
        if not limits:
            raise BinanceApiError("杠杆档位接口未返回有效交易对")
        now = time.monotonic()
        with self._max_leverage_lock:
            for symbol, maximum in limits.items():
                self._max_leverage_cache[symbol] = (now, maximum)
        return limits

    def set_initial_leverages_capped(
        self,
        requested_by_symbol: dict[str, int | str | Decimal],
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Set a batch of symbol leverages while respecting Binance limits.

        Per-symbol failures are returned as result rows instead of aborting the
        full account setup.  This is important for newly listed or temporarily
        unavailable contracts: all other supported USDT contracts still get
        their intended leverage.
        """
        normalized_targets: dict[str, int] = {}
        for raw_symbol, raw_target in requested_by_symbol.items():
            symbol = _normalize_leverage_symbol(raw_symbol)
            target = _finite_decimal_or_none(raw_target)
            if not _is_valid_symbol(symbol):
                raise ValueError(f"交易对格式不合法：{raw_symbol!r}")
            if (
                target is None
                or target < Decimal("1")
                or target > Decimal(str(MAX_INITIAL_LEVERAGE))
                or target != target.to_integral_value()
            ):
                raise ValueError(f"{symbol} 的目标杠杆必须是 1 到 125 之间的整数")
            normalized_targets[symbol] = int(target)
        if not normalized_targets:
            raise ValueError("没有可设置杠杆的交易对")

        maximums = self.fetch_all_max_initial_leverages()
        items = list(normalized_targets.items())
        total = len(items)
        results: list[dict[str, Any]] = []
        for index, (symbol, requested) in enumerate(items, start=1):
            try:
                # A just-listed symbol can occasionally be present in
                # exchangeInfo before the all-symbol bracket response.  Fall
                # back to the symbol-filtered call in that narrow case.
                maximum = maximums.get(symbol)
                if maximum is None:
                    maximum = self.fetch_max_initial_leverage(symbol)
                effective = min(requested, maximum)
                response = self.change_initial_leverage(symbol, effective)
                actual = _finite_decimal_or_none(response.get("leverage"))
                actual_int = (
                    int(actual)
                    if actual is not None
                    and actual.is_finite()
                    and actual >= 1
                    and actual == actual.to_integral_value()
                    else effective
                )
                results.append(
                    {
                        "symbol": symbol,
                        "requested": requested,
                        "max": maximum,
                        "leverage": actual_int,
                        "response": response,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "symbol": symbol,
                        "requested": requested,
                        "max": maximums.get(symbol),
                        "leverage": None,
                        "error": str(exc),
                    }
                )
            finally:
                if on_progress is not None:
                    try:
                        on_progress(index, total, symbol)
                    except Exception:
                        # UI progress must never interrupt account requests.
                        pass
        return results

    @staticmethod
    def _check_error(result: Any, action: str) -> None:
        if not isinstance(result, dict):
            return
        message = result.get("msg") or result.get("message") or "未知错误"
        success_flag = result.get("success")
        if success_flag is False or (
            isinstance(success_flag, str)
            and success_flag.strip().lower() in {"false", "0", "no"}
        ):
            raise BinanceApiError(f"{action}被拒绝：{message}")
        raw_code = result.get("code")
        # 成功响应有的完全不带 code，有的 algoOrder 响应使用 200；
        # 其余可解析的非零码和无法解析的异常码都必须按错误处理，不能
        # 让服务端返回的错误对象继续被当成已提交订单。
        if raw_code is None or str(raw_code).strip() == "":
            return
        try:
            code = int(str(raw_code).strip())
        except (TypeError, ValueError):
            raise BinanceApiError(f"{action}被拒绝：{message}（返回码 {raw_code!r}）")
        if code not in {0, 200}:
            raise BinanceApiError(f"{action}被拒绝：{message}（返回码 {code}）")

    def place_market_order(
        self,
        symbol: str,
        side: str,
        position_side: str,
        quantity: Decimal,
        step_size: Decimal,
        client_order_id: str,
    ) -> dict[str, Any]:
        """提交一笔 Hedge Mode 的 USDⓈ-M 市价单。

        USDⓈ-M 市价单使用基础币 ``quantity``，不支持 quoteOrderQty。
        Hedge Mode 不能发送 reduceOnly；由 side 与 positionSide 共同决定开/平。
        """
        quantity = _decimal(quantity)
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("下单数量必须大于 0")
        symbol = (symbol or "").upper().strip()
        side = (side or "").upper().strip()
        position_side = (position_side or "").upper().strip()
        if not _is_valid_symbol(symbol):
            raise ValueError("交易对格式不合法")
        if side not in {"BUY", "SELL"}:
            raise ValueError("下单方向必须是 BUY 或 SELL")
        if position_side not in {"LONG", "SHORT"}:
            raise ValueError("持仓方向必须是 LONG 或 SHORT")
        step = _decimal(step_size)
        if not step.is_finite() or step <= 0:
            raise ValueError("数量步长必须是大于 0 的有限数值")
        if truncate_step(quantity, step) != quantity:
            raise ValueError("下单数量未按交易所数量步长对齐")
        client_order_id = (client_order_id or "").strip()
        if not re.fullmatch(r"[.A-Z:/a-z0-9_-]{1,36}", client_order_id):
            raise ValueError("client_order_id 格式不合法")
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "positionSide": position_side,
            "type": "MARKET",
            "quantity": format_quantity(quantity, step),
            "newClientOrderId": client_order_id,
            "newOrderRespType": "RESULT",
        }
        result = self._signed_request("POST", "/fapi/v1/order", params)
        self._check_error(result, "下单")
        if not isinstance(result, dict):
            raise BinanceApiError("下单接口返回格式异常")
        return result

    def query_order_by_client_id(self, symbol: str, client_order_id: str) -> dict[str, Any]:
        """在请求超时等不确定场景下，用客户端订单号核对实际状态。"""
        result = self._signed_request(
            "GET",
            "/fapi/v1/order",
            {
                "symbol": (symbol or "").upper(),
                "origClientOrderId": (client_order_id or "").strip(),
            },
        )
        self._check_error(result, "订单查询")
        if not isinstance(result, dict):
            raise BinanceApiError("订单查询接口返回格式异常")
        return result

    def query_order_by_id(self, symbol: str, order_id: str | int) -> dict[str, Any]:
        """按交易所订单 ID 查询实际订单，供成交盈亏对账使用。"""
        normalized_order_id = str(order_id or "").strip()
        if not normalized_order_id.isdigit():
            raise ValueError("order_id 格式不合法")
        result = self._signed_request(
            "GET",
            "/fapi/v1/order",
            {
                "symbol": (symbol or "").upper(),
                "orderId": normalized_order_id,
            },
        )
        self._check_error(result, "订单查询")
        if not isinstance(result, dict):
            raise BinanceApiError("订单查询接口返回格式异常")
        return result

    def fetch_order_realized_pnl(
        self, symbol: str, order_id: str | int
    ) -> Decimal:
        """从账户成交明细精确汇总一张订单的 ``realizedPnl``。

        一张市价单可能拆成多笔成交，因此不能读取单行或通过开平价格估算；
        必须按 orderId 汇总 ``GET /fapi/v1/userTrades`` 返回的全部成交。
        """
        normalized_symbol = (symbol or "").strip().upper()
        normalized_order_id = str(order_id or "").strip()
        if not _is_valid_symbol(normalized_symbol):
            raise ValueError("交易对格式不合法")
        if not normalized_order_id.isdigit():
            raise ValueError("order_id 格式不合法")
        matching_rows: list[dict[str, Any]] = []
        from_id: int | None = None
        # 极大市价单可能拆成超过 1000 笔成交。按成交 id 继续翻页，避免只
        # 汇总第一页导致跟单盈亏偏小；普通订单只会请求一次。
        for _page in range(20):
            result = self._signed_request(
                "GET",
                "/fapi/v1/userTrades",
                {
                    "symbol": normalized_symbol,
                    "orderId": normalized_order_id,
                    "fromId": from_id,
                    "limit": 1000,
                },
            )
            self._check_error(result, "成交明细查询")
            if not isinstance(result, list):
                raise BinanceApiError("成交明细接口返回格式异常")
            page_rows = [
                row
                for row in result
                if isinstance(row, dict)
                and str(row.get("orderId") or "").strip() == normalized_order_id
            ]
            matching_rows.extend(page_rows)
            if len(result) < 1000:
                break
            trade_ids = [
                _nonnegative_int(row.get("id"), -1)
                for row in result
                if isinstance(row, dict) and row.get("id") is not None
            ]
            if not trade_ids:
                break
            next_from_id = max(trade_ids) + 1
            if from_id is not None and next_from_id <= from_id:
                break
            from_id = next_from_id
        if not matching_rows:
            # 市价单刚成交时，订单结果与 userTrades 偶尔存在短暂传播延迟。
            # 调用方会持久化为“待同步”并按退避间隔重试，不能在此返回 0。
            raise BinanceApiError("成交明细尚未同步")
        unique_rows: dict[str, dict[str, Any]] = {}
        for row in matching_rows:
            trade_id = str(row.get("id") or "").strip()
            if trade_id:
                row_key = f"id:{trade_id}"
            else:
                row_key = json.dumps(
                    row, sort_keys=True, ensure_ascii=False, default=str
                )
            unique_rows[row_key] = row
        realized_values = [
            _decimal(row.get("realizedPnl")) for row in unique_rows.values()
        ]
        if any(not value.is_finite() for value in realized_values):
            raise BinanceApiError("成交明细包含无效 realizedPnl")
        return sum(realized_values, Decimal("0"))

    def place_trailing_stop_order(
        self,
        symbol: str,
        position_side: str,
        quantity: Decimal,
        step_size: Decimal,
        activate_price: Decimal | None,
        price_tick_size: Decimal,
        callback_rate: Decimal,
        client_algo_id: str,
    ) -> dict[str, Any]:
        """通过 USDⓈ-M 条件单接口提交服务器端移动止盈。

        2026 版接口使用 ``POST /fapi/v1/algoOrder``，激活价字段为
        ``activatePrice``。Hedge Mode 不允许携带 ``reduceOnly``，平仓方向由
        ``side + positionSide`` 表达；数量仅覆盖本程序受管仓位。
        """
        symbol = (symbol or "").upper().strip()
        position_side = (position_side or "").upper().strip()
        if not _is_valid_symbol(symbol):
            raise ValueError("交易对格式不合法")
        if position_side not in {"LONG", "SHORT"}:
            raise ValueError("持仓方向必须是 LONG 或 SHORT")
        quantity = _decimal(quantity)
        step = _decimal(step_size)
        if (
            not quantity.is_finite()
            or quantity <= 0
            or not step.is_finite()
            or step <= 0
            or truncate_step(quantity, step) != quantity
        ):
            raise ValueError("移动止盈数量无效或未按交易所数量步长对齐")
        callback = _decimal(callback_rate)
        # Binance USDⓈ-M trailing callbackRate 的有效百分比范围为 0.1–10。
        if not callback.is_finite() or callback < Decimal("0.1") or callback > Decimal("10"):
            raise ValueError("移动止盈回调比例必须在 0.1% 到 10% 之间")
        tick = _decimal(price_tick_size)
        if not tick.is_finite() or tick <= 0:
            raise ValueError("价格步长无效")
        client_algo_id = (client_algo_id or "").strip()
        if not re.fullmatch(r"[.A-Z:/a-z0-9_-]{1,36}", client_algo_id):
            raise ValueError("client_algo_id 格式不合法")
        params: dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": "SELL" if position_side == "LONG" else "BUY",
            "positionSide": position_side,
            "type": "TRAILING_STOP_MARKET",
            "quantity": format_quantity(quantity, step),
            "callbackRate": format_number(callback, 8),
            "clientAlgoId": client_algo_id,
            "workingType": "CONTRACT_PRICE",
            "newOrderRespType": "ACK",
        }
        if activate_price is not None:
            activation = _decimal(activate_price)
            if (
                not activation.is_finite()
                or activation <= 0
                or truncate_step(activation, tick) != activation
            ):
                raise ValueError("移动止盈激活价无效或未按价格步长对齐")
            params["activatePrice"] = format_quantity(activation, tick)
        result = self._signed_request("POST", "/fapi/v1/algoOrder", params)
        self._check_error(result, "移动止盈条件单")
        if not isinstance(result, dict):
            raise BinanceApiError("移动止盈条件单接口返回格式异常")
        return result

    def query_algo_order(
        self, client_algo_id: str = "", algo_id: str = ""
    ) -> dict[str, Any]:
        """查询本程序记录的 USDⓈ-M 条件单。"""
        client_algo_id = (client_algo_id or "").strip()
        algo_id = str(algo_id or "").strip()
        if not client_algo_id and not algo_id:
            raise ValueError("查询条件单必须提供 clientAlgoId 或 algoId")
        # 文档要求 algoId / clientAlgoId 至少提供一个。软件创建条件单时总会
        # 生成唯一 clientAlgoId，因此优先只按它查询，避免同时发送两个选择器
        # 时受到服务端参数优先级变化影响；旧状态缺失 clientAlgoId 才回退 algoId。
        params: dict[str, Any] = {
            "clientAlgoId": client_algo_id or None,
            "algoId": algo_id if not client_algo_id else None,
        }
        result = self._signed_request("GET", "/fapi/v1/algoOrder", params)
        self._check_error(result, "移动止盈条件单查询")
        if not isinstance(result, dict):
            raise BinanceApiError("条件单查询接口返回格式异常")
        return result

    def query_all_algo_orders(
        self,
        symbol: str,
        *,
        algo_id: str = "",
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """查询条件单历史，用于终态订单直接查询不到时找回 actualOrderId。"""
        normalized_symbol = (symbol or "").strip().upper()
        if not _is_valid_symbol(normalized_symbol):
            raise ValueError("交易对格式不合法")
        normalized_algo_id = str(algo_id or "").strip()
        if normalized_algo_id and not normalized_algo_id.isdigit():
            normalized_algo_id = ""
        result = self._signed_request(
            "GET",
            "/fapi/v1/allAlgoOrders",
            {
                "symbol": normalized_symbol,
                "algoId": normalized_algo_id or None,
                "startTime": int(start_time) if start_time else None,
                "endTime": int(end_time) if end_time else None,
                "limit": max(1, min(int(limit), 1000)),
            },
        )
        self._check_error(result, "条件单历史查询")
        if isinstance(result, list):
            return [row for row in result if isinstance(row, dict)]
        if isinstance(result, dict):
            rows = result.get("orders") or result.get("list") or result.get("rows")
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
        raise BinanceApiError("条件单历史接口返回格式异常")

    def cancel_algo_order(
        self, client_algo_id: str = "", algo_id: str = ""
    ) -> dict[str, Any]:
        """撤销本程序记录的 USDⓈ-M 条件单。"""
        client_algo_id = (client_algo_id or "").strip()
        algo_id = str(algo_id or "").strip()
        if not client_algo_id and not algo_id:
            raise ValueError("撤销条件单必须提供 clientAlgoId 或 algoId")
        params: dict[str, Any] = {
            "clientAlgoId": client_algo_id or None,
            "algoId": algo_id if not client_algo_id else None,
        }
        result = self._signed_request("DELETE", "/fapi/v1/algoOrder", params)
        self._check_error(result, "移动止盈条件单撤销")
        if not isinstance(result, dict):
            raise BinanceApiError("条件单撤销接口返回格式异常")
        return result

    def ensure_hedge_mode(self) -> None:
        """仅允许在双向持仓模式下自动跟单，避免参数与账户模式不匹配。"""
        result = self._signed_request("GET", "/fapi/v1/positionSide/dual", {})
        self._check_error(result, "持仓模式查询")
        if not isinstance(result, dict):
            raise BinanceApiError("持仓模式接口返回格式异常")
        enabled = result.get("dualSidePosition")
        if str(enabled).lower() not in {"true", "1"}:
            raise BinanceApiError("自动跟单要求币安合约账户处于双向持仓模式（Hedge Mode）")

    def fetch_position_snapshot(
        self, symbol: str, position_side: str
    ) -> dict[str, Decimal]:
        """查询指定交易对、方向的当前数量与账户方向持仓均价。"""
        result = self._signed_request(
            "GET", "/fapi/v2/positionRisk", {"symbol": (symbol or "").upper()}
        )
        self._check_error(result, "持仓查询")
        rows = result if isinstance(result, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("positionSide") or "").upper() != (position_side or "").upper():
                continue
            amount = abs(_decimal(row.get("positionAmt")))
            entry_price = _decimal(row.get("entryPrice"))
            leverage = _decimal(row.get("leverage"))
            return {
                "quantity": amount if amount.is_finite() and amount > 0 else Decimal("0"),
                "entry_price": (
                    entry_price
                    if entry_price.is_finite() and entry_price > 0
                    else Decimal("0")
                ),
                "leverage": (
                    leverage if leverage.is_finite() and leverage >= 1 else Decimal("1")
                ),
            }
        return {
            "quantity": Decimal("0"),
            "entry_price": Decimal("0"),
            "leverage": Decimal("1"),
        }

    def fetch_position_leverage(self, symbol: str, position_side: str) -> Decimal:
        """读取指定方向的杠杆，用于来源级保证金上限估算。

        杠杆通常在同一轮监控内保持不变，短缓存可避免每条信号重复请求
        ``positionRisk``；查不到时由调用方按 1 倍保守处理。
        """
        normalized_symbol = (symbol or "").strip().upper()
        normalized_side = (position_side or "").strip().upper()
        key = (normalized_symbol, normalized_side)
        now = time.monotonic()
        with self._position_leverage_lock:
            cached = self._position_leverage_cache.get(key)
            if cached and now - cached[0] < 60:
                return cached[1]
        result = self._signed_request(
            "GET", "/fapi/v2/positionRisk", {"symbol": normalized_symbol}
        )
        self._check_error(result, "持仓杠杆查询")
        rows = result if isinstance(result, list) else []
        leverage = Decimal("1")
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("positionSide") or "").upper() != normalized_side:
                continue
            candidate = _decimal(row.get("leverage"))
            if candidate.is_finite() and candidate >= 1:
                leverage = candidate
            break
        with self._position_leverage_lock:
            self._position_leverage_cache[key] = (time.monotonic(), leverage)
        return leverage

    def fetch_position_qty(self, symbol: str, position_side: str) -> Decimal:
        """查询我在指定交易对、指定方向的当前持仓数量（绝对值）。"""
        return self.fetch_position_snapshot(symbol, position_side)["quantity"]

    def fetch_open_positions(self) -> dict[str, Decimal]:
        """一次读取账户所有 Hedge Mode 持仓，返回 ``SYMBOL|LONG/SHORT`` 数量。

        重启接管只需要知道当前账户已有的方向仓位；使用一次全量
        ``positionRisk`` 请求，避免按每个信号/来源重复读取签名接口。
        """
        result = self._signed_request("GET", "/fapi/v2/positionRisk", {})
        self._check_error(result, "持仓查询")
        rows = result if isinstance(result, list) else []
        positions: dict[str, Decimal] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "").strip().upper()
            direction = str(row.get("positionSide") or "").strip().upper()
            if not _is_valid_symbol(symbol):
                continue
            if direction not in {"LONG", "SHORT"}:
                # 自动跟单要求 Hedge Mode；BOTH 方向不是本程序可安全接管的仓位。
                continue
            amount = abs(_decimal(row.get("positionAmt")))
            if not amount.is_finite() or amount <= 0:
                continue
            key = f"{symbol}|{direction}"
            positions[key] = max(positions.get(key, Decimal("0")), amount)
        return positions

    def _fetch_account_info(self) -> dict[str, Any]:
        """读取 USDⓈ-M 账户信息，供余额和保证金率共用一次签名请求。"""
        result = self._signed_request("GET", "/fapi/v2/account", {})
        self._check_error(result, "账户保证金查询")
        if not isinstance(result, dict):
            raise BinanceApiError("账户保证金接口返回格式异常")
        return result

    def fetch_total_margin_balance(self) -> Decimal:
        """读取 USDⓈ-M 总保证金余额，与带单端 marginBalance 使用同一口径。"""
        result = self._fetch_account_info()
        margin = _finite_decimal_or_none(result.get("totalMarginBalance"))
        if margin is None or margin <= 0:
            raise BinanceApiError("账户 totalMarginBalance 无效")
        return margin

    def fetch_margin_snapshot(self) -> dict[str, Decimal | None]:
        """读取总保证金余额和维持保证金，计算账户保证金率所需。"""
        result = self._fetch_account_info()
        raw_maint_margin = result.get("totalMaintMargin")
        total_margin_balance = _finite_decimal_or_none(
            result.get("totalMarginBalance")
        )
        if total_margin_balance is None or total_margin_balance <= 0:
            raise BinanceApiError("账户 totalMarginBalance 无效")
        total_maint_margin = _finite_decimal_or_none(raw_maint_margin)
        if raw_maint_margin is not None and total_maint_margin is None:
            raise BinanceApiError("账户 totalMaintMargin 无效")
        return {
            "total_margin_balance": total_margin_balance,
            "total_maint_margin": total_maint_margin,
        }

    def symbol_filters(self, symbol: str) -> dict[str, Decimal]:
        """查询交易对的精度过滤（exchangeInfo），结果缓存。

        市价单必须按 MARKET_LOT_SIZE 的 minQty / maxQty / stepSize 校验；
        MIN_NOTIONAL 按标记价格校验。缓存会定期刷新，避免长期使用旧规则。
        """
        symbol = (symbol or "").upper()
        if not _is_valid_symbol(symbol):
            raise BinanceApiError("交易对格式不正确")
        now = int(time.time())
        with self._filters_lock:
            cached = self._filters.get(symbol)
            if cached and now - cached[0] < FILTER_CACHE_SECONDS:
                return cached[1]
        request = Request(
            _symbol_query_url(f"{self.base_url}/fapi/v1/exchangeInfo", symbol),
            headers={"Accept": "application/json", "User-Agent": REQUEST_HEADERS["User-Agent"]},
            method="GET",
        )
        data = _fetch_json(request, self.timeout_seconds, "币安合约接口")
        found = False
        market_step_size = Decimal("0")
        market_min_qty = Decimal("0")
        market_max_qty = Decimal("0")
        min_notional = Decimal("0")
        price_tick_size = Decimal("0")
        lot_step_size = Decimal("0")
        lot_min_qty = Decimal("0")
        lot_max_qty = Decimal("0")
        symbols = data.get("symbols") if isinstance(data, dict) else None
        if isinstance(symbols, list):
            for item in symbols:
                if not isinstance(item, dict) or item.get("symbol") != symbol:
                    continue
                found = True
                if str(item.get("status") or "").upper() != "TRADING":
                    raise BinanceApiError(f"{symbol} 当前不是可交易状态")
                for flt in item.get("filters") or []:
                    if not isinstance(flt, dict):
                        continue
                    kind = flt.get("filterType")
                    if kind == "MARKET_LOT_SIZE":
                        market_step_size = _decimal(flt.get("stepSize"))
                        market_min_qty = _decimal(flt.get("minQty"))
                        market_max_qty = _decimal(flt.get("maxQty"))
                    elif kind == "LOT_SIZE":
                        lot_step_size = _decimal(flt.get("stepSize"))
                        lot_min_qty = _decimal(flt.get("minQty"))
                        lot_max_qty = _decimal(flt.get("maxQty"))
                    elif kind in {"MIN_NOTIONAL", "NOTIONAL"}:
                        min_notional = _decimal(
                            flt.get("notional") or flt.get("minNotional")
                        )
                    elif kind == "PRICE_FILTER":
                        price_tick_size = _decimal(flt.get("tickSize"))
                break
        if not found:
            raise BinanceApiError(f"交易所未返回 {symbol} 的合约规则")
        # 极少数合约历史返回中没有 MARKET_LOT_SIZE；LOT_SIZE 对基础币
        # 数量约束等价，可作为安全回退，仍不会放宽交易所最小/最大数量。
        if any(
            not value.is_finite() or value <= 0
            for value in (market_step_size, market_min_qty, market_max_qty)
        ):
            market_step_size = lot_step_size
            market_min_qty = lot_min_qty
            market_max_qty = lot_max_qty
        filter_values = (
            market_step_size,
            market_min_qty,
            market_max_qty,
            min_notional,
            price_tick_size,
        )
        if any(not value.is_finite() or value <= 0 for value in filter_values):
            raise BinanceApiError(f"{symbol} 的市价单过滤器不完整，已拒绝下单")
        result = {
            "market_step_size": market_step_size,
            "market_min_qty": market_min_qty,
            "market_max_qty": market_max_qty,
            "min_notional": min_notional,
            "price_tick_size": price_tick_size,
        }
        with self._filters_lock:
            self._filters[symbol] = (now, result)
        return result


# ==== GUI 部分 ====

class LatestOperationsApp(tk.Tk):
    """只负责最新操作记录的持续读取、展示与自动跟单下单。"""

    def __init__(self) -> None:
        super().__init__()
        self._set_windows_app_identity()
        self.minsize(960, 640)

        self._log_queue: queue.Queue[str] = queue.Queue()
        self._gui_log_handler: GuiLogHandler | None = None
        self._file_log_handler: RotatingFileHandler | None = None
        self._setup_logging()
        self.config = self._load_config()
        configured_theme = str(
            self.config.get("ui_theme") or DEFAULT_UI_THEME
        ).strip().lower()
        self.ui_theme_var = tk.StringVar(
            value=configured_theme if configured_theme in {"light", "dark"} else DEFAULT_UI_THEME
        )
        configured_language = str(
            self.config.get("ui_language") or DEFAULT_UI_LANGUAGE
        ).strip()
        self.ui_language_var = tk.StringVar(
            value=(
                configured_language
                if configured_language in dict(UI_LANGUAGE_OPTIONS)
                else DEFAULT_UI_LANGUAGE
            )
        )
        self._i18n_widgets: list[tuple[tk.Widget, str, str]] = []
        self._i18n_tab_labels: list[tuple[ttk.Notebook, tk.Widget, str]] = []
        self._menu_theme: tk.Menu | None = None
        self._language_menu: tk.Menu | None = None
        self._theme_button: RoundedButton | None = None
        self._language_button: RoundedButton | None = None
        self._footer_label: ttk.Label | None = None
        self._metric_card_widgets: list[tk.Widget] = []
        self._metric_icon_canvases: list[tuple[tk.Canvas, int, int, str]] = []
        self._custom_controls: list[RoundedButton] = []
        self._entry_mode_segment_buttons: list[tuple[RoundedButton, str]] = []
        self._amount_mode_segment_buttons: list[tuple[RoundedButton, str]] = []
        self._metric_title_widgets: list[ttk.Label] = []
        self._metric_value_widgets: list[ttk.Label] = []
        self._metric_state_widget: ttk.Label | None = None
        self.margin_balance_card_var = tk.StringVar(value="—")
        self.margin_ratio_card_var = tk.StringVar(value="—")
        self.margin_threshold_card_var = tk.StringVar(value="18.0%")
        self.margin_state_card_var = tk.StringVar(value=self._tr("checking"))
        self.title(self._tr("window_title"))
        # Apply the icon after the native window has a title.  On some Tk/
        # Windows combinations setting it before title() leaves the titlebar
        # with the generic Tk icon.
        self._set_window_icon()
        self._set_initial_geometry()
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._client = BinancePublicClient()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        # 带单者保证金只用于展示和计算跟单比例；缓存后不在每个
        # 3/6/9 秒轮询中重复请求公开详情接口，避免多来源触发限频。
        self._leader_margin_cache: dict[str, Decimal] = {}
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque(maxlen=3000)
        # 公开带单接口没有稳定 orderId；同一订单在分批成交或字段更新时
        # 可能生成不同原始指纹，另用稳定字段身份避免重复跟单。
        self._seen_operation_keys: set[tuple[str, ...]] = set()
        self._seen_operation_key_order: deque[tuple[str, ...]] = deque(maxlen=3000)
        self._new_ids: set[str] = set()
        self._follow_results: dict[str, str] = {}
        # 信号日志跨次启动保留；受管仓位另存为轻量状态，用于重启后只接管减/平。
        self._follow_state_lock = threading.Lock()
        # GUI 主线程写入运行参数、监控线程读取并执行下单/条件单维护。
        # 更新时以一组完整快照写入，避免某笔订单混用新旧参数。
        self._runtime_settings_lock = threading.RLock()
        self._runtime_settings_after_id: str | None = None
        self._persisted_follow_state: dict[str, Any] = self._load_follow_state()
        self._active_follow_ctx: dict[str, Any] | None = None
        # 信号日志既由 Tk 主线程刷新界面，也可能在监控线程收到新信号时
        # 立即落盘；使用同一把锁避免关闭/高频信号下并发遍历字典。
        self._signal_history_lock = threading.RLock()
        self._signal_history: dict[str, Operation] = {}
        self._signal_history_labels: dict[str, str] = {}
        self._load_signal_history()
        self._bundled_font_registered = self._register_bundled_font()
        self._ui_font_family = self._detect_ui_font_family()
        # 表格使用的字体也用于按真实像素宽度计算列宽。
        self._tree_body_font = tkfont.Font(
            root=self, family=self._ui_font_family, size=9
        )
        self._tree_heading_font = tkfont.Font(
            root=self, family=self._ui_font_family, size=9, weight="bold"
        )

        configured_urls = self.config.get("lead_urls")
        self.lead_entries: list[LeadLink] = (
            self._config_lead_entries(configured_urls)
            if configured_urls is not None
            else [LeadLink(DEFAULT_LEAD_URL, DEFAULT_LEAD_NOTE)]
        )
        self.url_var = tk.StringVar(value="")
        self.note_var = tk.StringVar(value="")
        self.poll_interval_var = tk.StringVar()
        self.status_var = tk.StringVar(value=self._tr("ready"))
        self.api_key_var = tk.StringVar(value=self.config["api_key"])
        self.secret_var = tk.StringVar(value=self.config["secret_key"])
        self.telegram_bot_token_var = tk.StringVar(value=self.config["telegram_bot_token"])
        configured_follow_mode = str(
            self.config.get("follow_mode") or DEFAULT_FOLLOW_MODE
        ).strip().lower()
        self.follow_mode_var = tk.StringVar(
            value=(
                configured_follow_mode
                if configured_follow_mode in {"immediate", "callback", "auto"}
                else DEFAULT_FOLLOW_MODE
            )
        )
        self.auto_callback_threshold_var = tk.StringVar(
            value=str(
                self.config.get("auto_callback_threshold_pct")
                or DEFAULT_AUTO_CALLBACK_THRESHOLD
            )
        )
        configured_amount_mode = str(
            self.config.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
        ).strip().lower()
        self.open_amount_mode_var = tk.StringVar(
            value=(
                configured_amount_mode
                if configured_amount_mode in {"ratio", "fixed"}
                else DEFAULT_OPEN_AMOUNT_MODE
            )
        )
        self.fixed_open_notional_var = tk.StringVar(
            value=str(
                self.config.get("fixed_open_notional")
                or DEFAULT_FIXED_OPEN_NOTIONAL
            )
        )
        self.ratio_multiplier_var = tk.StringVar(
            value=str(
                self.config.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            )
        )
        self.trailing_tp_enabled_var = tk.BooleanVar(
            value=_config_bool(
                self.config.get("trailing_tp_enabled"), DEFAULT_TRAILING_TP_ENABLED
            )
        )
        self.trailing_activation_pct_var = tk.StringVar(
            value=str(
                self.config.get("trailing_activation_pct")
                or DEFAULT_TRAILING_ACTIVATION_PERCENT
            )
        )
        self.trailing_callback_rate_var = tk.StringVar(
            value=str(
                self.config.get("trailing_callback_rate")
                or DEFAULT_TRAILING_CALLBACK_RATE
            )
        )
        self.btc_eth_trailing_activation_pct_var = tk.StringVar(
            value=str(
                self.config.get("btc_eth_trailing_activation_pct")
                or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
            )
        )
        self.btc_eth_trailing_callback_rate_var = tk.StringVar(
            value=str(
                self.config.get("btc_eth_trailing_callback_rate")
                or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
            )
        )
        self.margin_threshold_var = tk.StringVar(
            value=str(self.config.get("margin_threshold_pct") or "18")
        )
        self.margin_var = tk.StringVar(
            value=(
                "带单保证金：—  |  我的保证金：—  |  跟单比例（下单前动态计算）：—"
                f"  |  保证金率风控阈值：{self.margin_threshold_var.get()}%"
            )
        )
        self._follow_widgets: list[tk.Widget] = []
        self._source_widgets: list[tk.Widget] = []

        self._configure_style()
        self._build_ui()
        # 在控件创建完成后恢复上次保存的信号列表。
        if self._signal_history:
            self._render_operations([], [], self._signal_history_labels)
        self._extract_id(silent=True)
        self.after(100, self._drain_events)

    def _detect_ui_font_family(self) -> str:
        """选择多代 Windows 都常见的字体，旧 Server 没有雅黑 UI 时自动回退。"""
        candidates = (
            BUNDLED_FONT_FAMILY,
            "Microsoft YaHei UI",
            "Microsoft YaHei",
            "Segoe UI",
            "Arial",
        )
        try:
            available = {str(name) for name in self.tk.call("font", "families")}
        except tk.TclError:
            available = set()
        return next((name for name in candidates if name in available), "TkDefaultFont")

    def _set_initial_geometry(self) -> None:
        """按当前屏幕留出边距，避免低分辨率 Server 窗口超出屏幕。"""
        try:
            screen_width = int(self.winfo_screenwidth())
            screen_height = int(self.winfo_screenheight())
        except tk.TclError:
            self.geometry(WINDOW_GEOMETRY)
            return
        width = min(1600, max(960, screen_width - 80))
        height = min(1000, max(640, screen_height - 100))
        x = max((screen_width - width) // 2, 0)
        y = max((screen_height - height) // 2, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _setup_logging(self) -> None:
        """把运行日志写入同级目录 app.log（1MB 轮转，保留 3 份）。"""
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        # logging 默认跟随系统时区；显式固定为北京时间，便于对照信号时间。
        formatter.converter = lambda timestamp: datetime.fromtimestamp(
            timestamp, tz=BEIJING_TIMEZONE
        ).timetuple()
        try:
            file_handler = RotatingFileHandler(
                APP_DIR / "app.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
            self._file_log_handler = file_handler
        except OSError:
            self._file_log_handler = None

        # 启动时明确记录外置数据目录，避免 UAC/快捷方式的工作目录让用户
        # 误以为配置或历史记录丢失。
        logging.info(
            "应用数据目录：%s；配置文件：%s；信号历史：%s",
            APP_DIR,
            CONFIG_FILE,
            SIGNAL_HISTORY_FILE,
        )

        gui_handler = GuiLogHandler(self._log_queue.put)
        gui_handler.setFormatter(formatter)
        root.addHandler(gui_handler)
        self._gui_log_handler = gui_handler

    @staticmethod
    def _theme_palette(theme: str) -> dict[str, str]:
        """返回浅/深色界面的颜色令牌；跟单业务逻辑不依赖这些视觉设置。"""
        if theme == "dark":
            return {
                "bg": "#0f172a",
                "surface": "#111c2f",
                "card": "#17243a",
                "input": "#0d1626",
                "border": "#314158",
                "text": "#edf3ff",
                "muted": "#9cadc2",
                "primary": "#2f80ed",
                "primary_active": "#1d62bf",
                "success": "#22c55e",
                "success_bg": "#123b2a",
                "danger": "#f05252",
                "danger_bg": "#4a1f28",
                "warning": "#f59e0b",
                "icon_blue_bg": "#17345e",
                "icon_blue": "#66a3ff",
                "icon_green_bg": "#123b2a",
                "icon_green": "#4ade80",
                "icon_orange_bg": "#4a3213",
                "icon_orange": "#fbbf24",
                "icon_purple_bg": "#35205c",
                "icon_purple": "#c084fc",
                "table_alt": "#142036",
                "table_select": "#204d87",
            }
        return {
            "bg": "#f5f7fb",
            "surface": "#ffffff",
            "card": "#ffffff",
            "input": "#ffffff",
            "border": "#dbe3ef",
            "text": "#172033",
            "muted": "#66758a",
            "primary": "#2563eb",
            "primary_active": "#1d4ed8",
            "success": "#16a34a",
            "success_bg": "#eaf8ef",
            "danger": "#dc2626",
            "danger_bg": "#fff0f0",
            "warning": "#d97706",
            "icon_blue_bg": "#eaf2ff",
            "icon_blue": "#2563eb",
            "icon_green_bg": "#eaf8ef",
            "icon_green": "#16a34a",
            "icon_orange_bg": "#fff5df",
            "icon_orange": "#d97706",
            "icon_purple_bg": "#f4ecff",
            "icon_purple": "#7c3aed",
            "table_alt": "#f8fafc",
            "table_select": "#dbeafe",
        }

    def _tr(self, key: str) -> str:
        """取得当前界面语言文案；未翻译键安全回退到简体中文。"""
        language = getattr(self, "ui_language_var", None)
        code = language.get() if language is not None else DEFAULT_UI_LANGUAGE
        return UI_TEXT.get(code, UI_TEXT[DEFAULT_UI_LANGUAGE]).get(
            key, UI_TEXT[DEFAULT_UI_LANGUAGE].get(key, key)
        )

    def _register_i18n(self, widget: tk.Widget, key: str, option: str = "text") -> None:
        self._i18n_widgets.append((widget, key, option))

    def _set_windows_app_identity(self) -> None:
        """让 Windows 任务栏按本程序的 AppUserModelID 使用打包图标。"""
        if not sys.platform.startswith("win"):
            return
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "LimeFinance.SignalMonitor"
            )
        except (AttributeError, OSError):
            pass

    @staticmethod
    def _register_bundled_font() -> bool:
        """在 Windows 进程内加载随程序分发的 Noto Sans SC 字体。"""
        if sys.platform != "win32" or not BUNDLED_FONT_FILE.is_file():
            return False
        try:
            # FR_PRIVATE=0x10：只对本进程有效，不污染系统字体目录。
            added = ctypes.windll.gdi32.AddFontResourceExW(
                str(BUNDLED_FONT_FILE), 0x10, None
            )
            return bool(added)
        except (AttributeError, OSError):
            return False

    def _unregister_bundled_font(self) -> None:
        if not getattr(self, "_bundled_font_registered", False):
            return
        try:
            ctypes.windll.gdi32.RemoveFontResourceExW(
                str(BUNDLED_FONT_FILE), 0x10, None
            )
        except (AttributeError, OSError):
            pass
        self._bundled_font_registered = False

    def _set_window_icon(self) -> None:
        """应用用户提供的 Lime Logo 到窗口标题栏、任务栏和界面头部。"""
        self._window_icon_image: tk.PhotoImage | None = None
        self._header_logo_image: tk.PhotoImage | None = None
        self._logo_source_image: tk.PhotoImage | None = None
        self._win32_icon_handles: list[int] = []
        try:
            if LOGO_PNG_FILE.is_file():
                source = tk.PhotoImage(file=str(LOGO_PNG_FILE))
                self._logo_source_image = source
                # Keep the titlebar icon compact.  Passing the original
                # 1000×1000 image to iconphoto can make Windows reject it or
                # silently fall back to Tk's generic icon.
                self._window_icon_image = source.subsample(32, 32)
                self._header_logo_image = source.subsample(20, 20)
                self.iconphoto(True, self._window_icon_image)
        except tk.TclError as exc:
            logging.warning("加载 Lime Logo PNG 失败：%s", exc)
        try:
            if WINDOW_ICON_FILE.is_file():
                self.iconbitmap(default=str(WINDOW_ICON_FILE))
                # Re-apply the small transparent PNG after iconbitmap.  This
                # keeps the icon visible in Tk's titlebar while the ICO is
                # still available for the taskbar/shortcut shell metadata.
                if self._window_icon_image is not None:
                    self.iconphoto(True, self._window_icon_image)
        except tk.TclError as exc:
            logging.warning("加载 Lime Windows 图标失败：%s", exc)
        self._apply_win32_window_icon()

    def _apply_win32_window_icon(self) -> None:
        """通过 WM_SETICON 补强标题栏图标，避免 Tk 回退到默认图标。"""
        if sys.platform != "win32" or not WINDOW_ICON_FILE.is_file():
            return
        try:
            user32 = ctypes.windll.user32
            load_image = user32.LoadImageW
            load_image.restype = ctypes.c_void_p
            flags = 0x00000010  # LR_LOADFROMFILE
            image_icon = 1       # IMAGE_ICON
            large = int(load_image(None, str(WINDOW_ICON_FILE), image_icon, 32, 32, flags) or 0)
            small = int(load_image(None, str(WINDOW_ICON_FILE), image_icon, 16, 16, flags) or 0)
            if not large and not small:
                return
            self._win32_icon_handles = [handle for handle in (large, small) if handle]
            hwnd = wintypes.HWND(self.winfo_id())
            send_message = user32.SendMessageW
            send_message.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            send_message.restype = wintypes.LPARAM
            wm_seticon = 0x0080
            if large:
                send_message(hwnd, wm_seticon, 1, large)  # ICON_BIG
            if small:
                send_message(hwnd, wm_seticon, 0, small)  # ICON_SMALL
            # Also update the Tk class icon used by newly-created native
            # decorations.  SetClassLongPtrW is available on 64-bit Windows;
            # SetClassLongW is the fallback for older/32-bit systems.
            setter = getattr(user32, "SetClassLongPtrW", None) or getattr(user32, "SetClassLongW", None)
            if setter is not None:
                setter.restype = ctypes.c_void_p
                if large:
                    setter(hwnd, -14, ctypes.c_void_p(large))  # GCLP_HICON
                if small:
                    setter(hwnd, -34, ctypes.c_void_p(small))  # GCLP_HICONSM
            logging.info("已加载 Lime 标题栏图标（透明 ICO）")
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            logging.debug("通过 Win32 设置标题栏图标失败：%s", exc)

    def _configure_style(self) -> None:
        """使用可热切换的浅/深色 ttk 调色板。"""
        self._style = ttk.Style(self)
        try:
            self._style.theme_use("clam")
        except tk.TclError:
            pass
        self._apply_theme_styles()

    def _apply_theme_styles(self) -> None:
        palette = self._theme_palette(self.ui_theme_var.get())
        self._palette = palette
        style = self._style
        self.configure(background=palette["bg"])
        ui_font = self._ui_font_family
        style.configure(".", font=(ui_font, 9), background=palette["bg"], foreground=palette["text"])
        style.configure("TFrame", background=palette["bg"])
        style.configure("Panel.TFrame", background=palette["surface"])
        # Only the outer metric card owns a border.  Nested content frames must
        # stay flat; applying the old relief to every nested frame created the
        # visible L-shaped/"gear" seams in the packaged build.
        style.configure("MetricCard.TFrame", background=palette["card"], relief="flat", borderwidth=0)
        style.configure("TLabel", background=palette["bg"], foreground=palette["text"])
        style.configure("Panel.TLabel", background=palette["surface"], foreground=palette["text"])
        style.configure("Title.TLabel", background=palette["bg"], foreground=palette["text"], font=(ui_font, 16, "bold"))
        style.configure("MetricTitle.TLabel", background=palette["card"], foreground=palette["muted"], font=(ui_font, 9))
        style.configure("MetricValue.TLabel", background=palette["card"], foreground=palette["text"], font=(ui_font, 16, "bold"))
        style.configure("MetricGood.TLabel", background=palette["card"], foreground=palette["success"], font=(ui_font, 16, "bold"))
        style.configure("MetricDanger.TLabel", background=palette["card"], foreground=palette["danger"], font=(ui_font, 16, "bold"))
        style.configure("MetricMuted.TLabel", background=palette["card"], foreground=palette["muted"], font=(ui_font, 16, "bold"))
        style.configure("StatusChip.TLabel", background=palette["success_bg"], foreground=palette["success"], font=(ui_font, 9, "bold"), padding=(10, 5))
        style.configure("Muted.TLabel", background=palette["bg"], foreground=palette["muted"])
        style.configure("Status.TLabel", background=palette["bg"], foreground=palette["success"])
        style.configure("Danger.TLabel", background=palette["bg"], foreground=palette["danger"])
        style.configure("Panel.TLabelframe", background=palette["surface"], bordercolor=palette["border"], relief="solid", borderwidth=1)
        style.configure("Panel.TLabelframe.Label", background=palette["surface"], foreground=palette["text"], font=(ui_font, 10, "bold"))
        style.configure("TButton", padding=(10, 6), background=palette["surface"], foreground=palette["text"], bordercolor=palette["border"])
        style.map("TButton", background=[("active", palette["table_alt"])], bordercolor=[("active", palette["primary"])])
        style.configure("Secondary.TButton", background=palette["surface"], foreground=palette["primary"], bordercolor=palette["primary"], padding=(11, 6))
        style.configure("Primary.TButton", background=palette["primary"], foreground="#ffffff", bordercolor=palette["primary"], padding=(13, 7), font=(ui_font, 9, "bold"))
        style.map("Primary.TButton", background=[("active", palette["primary_active"]), ("disabled", palette["border"])], foreground=[("disabled", palette["muted"])])
        style.configure("Danger.TButton", background=palette["danger_bg"], foreground=palette["danger"], bordercolor=palette["danger"], padding=(11, 6))
        style.map("Danger.TButton", background=[("active", palette["danger"])], foreground=[("active", "#ffffff")])
        style.configure("TEntry", fieldbackground=palette["input"], foreground=palette["text"], bordercolor=palette["border"], insertcolor=palette["text"])
        style.configure("TSpinbox", fieldbackground=palette["input"], foreground=palette["text"], bordercolor=palette["border"], arrowsize=14)
        style.configure("TRadiobutton", background=palette["surface"], foreground=palette["text"])
        style.map("TRadiobutton", background=[("active", palette["surface"])], foreground=[("disabled", palette["muted"])])
        style.configure(
            "Segment.TRadiobutton",
            background=palette["surface"],
            foreground=palette["text"],
            padding=(10, 5),
            relief="solid",
            borderwidth=1,
            bordercolor=palette["border"],
        )
        style.map(
            "Segment.TRadiobutton",
            background=[
                ("selected", palette["primary"]),
                ("active", palette["table_alt"]),
            ],
            foreground=[
                ("selected", "#ffffff"),
                ("disabled", palette["muted"]),
            ],
            bordercolor=[("selected", palette["primary"])],
        )
        style.configure("TCheckbutton", background=palette["surface"], foreground=palette["text"])
        style.map("TCheckbutton", background=[("active", palette["surface"])], foreground=[("disabled", palette["muted"])])
        style.configure(
            "TNotebook",
            background=palette["bg"],
            borderwidth=0,
            tabmargins=(0, 0, 0, 0),
        )
        # The selected tab is intentionally larger/bolder.  Clam's default
        # map makes selected padding smaller than normal, which looked like
        # the active and inactive states were reversed.
        style.configure(
            "TNotebook.Tab",
            background=palette["surface"],
            foreground=palette["muted"],
            padding=(14, 7),
            font=(ui_font, 9),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", palette["surface"]), ("active", palette["table_alt"])],
            foreground=[("selected", palette["primary"]), ("active", palette["text"])],
            font=[("selected", (ui_font, 11, "bold")), ("!selected", (ui_font, 9))],
            padding=[("selected", (18, 10)), ("!selected", (14, 7))],
        )
        style.configure("Treeview", background=palette["surface"], fieldbackground=palette["surface"], foreground=palette["text"], rowheight=30, font=self._tree_body_font, bordercolor=palette["border"])
        style.map("Treeview", background=[("selected", palette["table_select"])], foreground=[("selected", palette["text"])])
        style.configure(
            "Source.Treeview",
            background=palette["card"],
            fieldbackground=palette["card"],
            foreground=palette["text"],
            rowheight=34,
            font=self._tree_body_font,
            borderwidth=0,
        )
        style.configure(
            "Source.Treeview.Heading",
            background=palette["card"],
            foreground=palette["muted"],
            font=(ui_font, 8, "bold"),
            relief="flat",
        )
        style.map(
            "Source.Treeview",
            background=[("selected", palette["table_select"])],
            foreground=[("selected", palette["text"])],
        )
        style.configure("Treeview.Heading", background=palette["table_alt"], foreground=palette["muted"], font=self._tree_heading_font, relief="flat")
        style.map("Treeview.Heading", background=[("active", palette["table_select"])])

        tree = getattr(self, "tree", None)
        if tree is not None:
            tree.tag_configure("new", background=palette["success_bg"])
            tree.tag_configure(
                "history",
                foreground=palette["muted"],
                background=palette["table_alt"],
            )
            tree.tag_configure("pnl_profit", foreground=palette["success"])
            tree.tag_configure("pnl_loss", foreground=palette["danger"])

        for widget in getattr(self, "_metric_card_widgets", []):
            try:
                widget.configure(background=palette["card"], highlightbackground=palette["border"])
            except tk.TclError:
                pass
        listbox = getattr(self, "lead_listbox", None)
        if listbox is not None:
            if isinstance(listbox, ttk.Treeview):
                style.configure(
                    "Source.Treeview",
                    background=palette["card"],
                    fieldbackground=palette["card"],
                    foreground=palette["text"],
                )
            else:
                listbox.configure(
                    background=palette["input"], foreground=palette["text"],
                    selectbackground=palette["table_select"], selectforeground=palette["text"],
                    highlightbackground=palette["border"], highlightcolor=palette["primary"],
                )
        log_text = getattr(self, "log_text", None)
        if log_text is not None:
            log_text.configure(
                background=palette["input"], foreground=palette["text"],
                insertbackground=palette["text"], selectbackground=palette["table_select"],
            )
        for menu in (getattr(self, "_language_menu", None), getattr(self, "_menu_theme", None)):
            if menu is not None:
                menu.configure(
                    background=palette["surface"], foreground=palette["text"],
                    activebackground=palette["table_select"], activeforeground=palette["text"],
                    selectcolor=palette["surface"], borderwidth=1, relief="solid",
                )
        for control in getattr(self, "_custom_controls", []):
            try:
                control._draw()
            except tk.TclError:
                pass
        self._refresh_metric_icon_canvases()

    def _refresh_metric_icon_canvases(self) -> None:
        """按当前主题刷新概览卡的图标圆形和符号颜色。"""
        palette = getattr(self, "_palette", None)
        if not palette:
            return
        for canvas, circle_id, text_id, tone in getattr(
            self, "_metric_icon_canvases", []
        ):
            try:
                canvas.configure(background=palette["card"])
                canvas.itemconfigure(
                    circle_id,
                    fill=palette.get(f"icon_{tone}_bg", palette["table_alt"]),
                )
                canvas.itemconfigure(
                    text_id,
                    fill=palette.get(f"icon_{tone}", palette["primary"]),
                )
            except tk.TclError:
                continue

    def _toggle_theme(self) -> None:
        self.ui_theme_var.set("dark" if self.ui_theme_var.get() == "light" else "light")
        self._apply_theme_styles()
        self._refresh_localized_ui()
        self._save_config()

    def _sync_segment_controls(self) -> None:
        """同步自绘分段按钮的选中状态。"""
        for button, value in self._entry_mode_segment_buttons:
            button.set_selected(self.follow_mode_var.get() == value)
        for button, value in self._amount_mode_segment_buttons:
            button.set_selected(self.open_amount_mode_var.get() == value)

    def _set_language(self, language: str) -> None:
        if language not in dict(UI_LANGUAGE_OPTIONS):
            return
        self.ui_language_var.set(language)
        self._refresh_localized_ui()
        self._save_config()

    def _show_language_menu(self) -> None:
        if self._language_menu is None or self._language_button is None:
            return
        try:
            self._language_menu.tk_popup(
                self._language_button.winfo_rootx(),
                self._language_button.winfo_rooty() + self._language_button.winfo_height(),
            )
        finally:
            self._language_menu.grab_release()

    def _build_language_menu(self) -> None:
        if self._language_menu is not None:
            self._language_menu.destroy()
        menu = tk.Menu(self, tearoff=False, font=(self._ui_font_family, 9))
        self._language_menu = menu
        for code, label in UI_LANGUAGE_OPTIONS:
            menu.add_radiobutton(
                label=label,
                variable=self.ui_language_var,
                value=code,
                command=lambda selected=code: self._set_language(selected),
            )
        self._apply_theme_styles()

    def _refresh_localized_ui(self) -> None:
        self.title(self._tr("window_title"))
        for widget, key, option in list(self._i18n_widgets):
            try:
                widget.configure(**{option: self._tr(key)})
            except tk.TclError:
                continue
        for notebook, tab, key in list(self._i18n_tab_labels):
            try:
                notebook.tab(tab, text=self._tr(key))
            except tk.TclError:
                continue
        if self._theme_button is not None:
            icon = "sun" if self.ui_theme_var.get() == "light" else "moon"
            self._theme_button.set_icon(icon)
        if self._language_button is not None:
            self._language_button.set_icon("globe")
        source_tree = getattr(self, "lead_listbox", None)
        if isinstance(source_tree, ttk.Treeview):
            source_tree.heading("source_note", text=self._tr("source_col_note"))
            source_tree.heading(
                "source_margin_share", text=self._tr("source_col_margin_share")
            )
            source_tree.heading("source_id", text=self._tr("source_col_id"))
            source_tree.heading("source_state", text=self._tr("source_col_state"))
            for item in source_tree.get_children(""):
                values = list(source_tree.item(item, "values"))
                if len(values) >= 5:
                    values[4] = self._tr("source_ready")
                    source_tree.item(item, values=values)
        if hasattr(self, "_tree_column_specs"):
            for column, (key, anchor) in self._tree_column_specs.items():
                self.tree.heading(column, text=self._tr(key))
                self.tree.column(
                    column,
                    width=self._tree_heading_font.measure(self._tr(key)) + 28,
                    anchor=anchor,
                )
            self._fit_tree_columns()
        self.margin_threshold_card_var.set(
            f"{self.margin_threshold_var.get().strip() or '18'}%"
            if hasattr(self, "margin_threshold_var")
            else "18%"
        )
        self._sync_segment_controls()
        self._build_language_menu()
        self._update_poll_interval_text()

    def _build_legacy_ui(self) -> None:
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 10))
        ttk.Label(header, text="最新操作记录实时监控", style="Title.TLabel").pack(side="left")

        source = ttk.LabelFrame(outer, text="监控对象", padding=10)
        source.pack(fill="x", pady=(0, 8))
        source.columnconfigure(1, weight=3)
        source.columnconfigure(3, weight=2)
        ttk.Label(source, text="链接：").grid(row=0, column=0, sticky="w")
        url_entry = ttk.Entry(source, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, sticky="ew")
        url_entry.bind("<Return>", lambda _event: self._add_lead_url())
        ttk.Label(source, text="备注：").grid(row=0, column=2, sticky="w", padx=(12, 0))
        note_entry = ttk.Entry(source, textvariable=self.note_var)
        note_entry.grid(row=0, column=3, sticky="ew", padx=(4, 0))
        note_entry.bind("<Return>", lambda _event: self._add_lead_url())
        add_source_button = ttk.Button(source, text="添加", command=self._add_lead_url)
        add_source_button.grid(row=0, column=4, padx=(8, 0))

        ttk.Label(source, text="已添加来源：").grid(row=1, column=0, sticky="nw", pady=(8, 0))
        source_list_frame = ttk.Frame(source)
        source_list_frame.grid(row=1, column=1, columnspan=3, sticky="ew", pady=(8, 0))
        source_list_frame.columnconfigure(0, weight=1)
        source_listbox = tk.Listbox(
            source_list_frame,
            height=4,
            selectmode=tk.SINGLE,
            exportselection=False,
            activestyle="none",
        )
        source_listbox.grid(row=0, column=0, sticky="ew")
        source_scrollbar = ttk.Scrollbar(
            source_list_frame, orient="vertical", command=source_listbox.yview
        )
        source_scrollbar.grid(row=0, column=1, sticky="ns")
        source_horizontal = ttk.Scrollbar(
            source_list_frame, orient="horizontal", command=source_listbox.xview
        )
        source_horizontal.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        source_listbox.configure(
            yscrollcommand=source_scrollbar.set, xscrollcommand=source_horizontal.set
        )
        delete_source_button = ttk.Button(
            source, text="删除选中", command=self._delete_selected_lead_url
        )
        delete_source_button.grid(row=1, column=4, sticky="n", padx=(8, 0), pady=(8, 0))
        source_settings_button = ttk.Button(
            source, text=self._tr("source_settings"), command=self._edit_selected_source_settings
        )
        source_settings_button.grid(row=1, column=5, sticky="n", padx=(8, 0), pady=(8, 0))
        self._register_i18n(source_settings_button, "source_settings")
        self.lead_listbox = source_listbox
        source_listbox.bind("<Double-1>", lambda _event: self._edit_selected_source_settings())
        self._refresh_lead_listbox()
        self._source_widgets = [
            url_entry,
            note_entry,
            add_source_button,
            delete_source_button,
        ]

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(0, 8))
        ttk.Label(controls, textvariable=self.poll_interval_var).pack(side="left")
        self.start_button = ttk.Button(controls, text="开始监控", command=self._start_monitor)
        self.start_button.pack(side="left", padx=(14, 0))
        self.stop_button = ttk.Button(
            controls, text="停止监控", command=self._stop_monitor, state="disabled"
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        self.export_button = ttk.Button(
            controls, text="导出 Excel", command=self._export_xlsx
        )
        self.export_button.pack(side="left", padx=(8, 0))
        self.status_label = ttk.Label(
            controls, textvariable=self.status_var, style="Status.TLabel", anchor="w"
        )
        self.status_label.pack(side="left", fill="x", expand=True, padx=(18, 0))

        follow_frame = ttk.LabelFrame(outer, text="自动跟单设置（真实下单，风险自负）", padding=10)
        follow_frame.pack(fill="x", pady=(0, 8))
        follow_frame.columnconfigure(1, weight=1)
        ttk.Label(follow_frame, text="开仓方式：").grid(
            row=0, column=0, sticky="w", pady=(0, 2)
        )
        mode_frame = ttk.Frame(follow_frame)
        mode_frame.grid(row=0, column=1, sticky="w", pady=(0, 2))
        immediate_radio = ttk.Radiobutton(
            mode_frame,
            text="立即跟单（市价）",
            variable=self.follow_mode_var,
            value="immediate",
            command=self._runtime_setting_control_changed,
        )
        immediate_radio.pack(side="left")
        callback_radio = ttk.Radiobutton(
            mode_frame,
            text="等待回调跟单（开仓/补仓）",
            variable=self.follow_mode_var,
            value="callback",
            command=self._runtime_setting_control_changed,
        )
        callback_radio.pack(side="left", padx=(16, 0))
        auto_radio = ttk.Radiobutton(
            mode_frame,
            text="自动（偏离达到阈值时等待回调）",
            variable=self.follow_mode_var,
            value="auto",
            command=self._runtime_setting_control_changed,
        )
        auto_radio.pack(side="left", padx=(16, 0))
        ttk.Label(mode_frame, text="阈值：").pack(side="left", padx=(12, 0))
        threshold_spinbox = ttk.Spinbox(
            mode_frame,
            from_=0.01,
            to=100,
            increment=0.1,
            width=6,
            justify="right",
            textvariable=self.auto_callback_threshold_var,
            command=self._runtime_setting_control_changed,
        )
        threshold_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(mode_frame, text="%").pack(side="left", padx=(2, 0))
        ttk.Label(follow_frame, text="开仓金额：").grid(
            row=1, column=0, sticky="w", pady=(4, 0)
        )
        amount_frame = ttk.Frame(follow_frame)
        amount_frame.grid(row=1, column=1, sticky="w", pady=(4, 0))
        ratio_amount_radio = ttk.Radiobutton(
            amount_frame,
            text="按比例开仓（默认）",
            variable=self.open_amount_mode_var,
            value="ratio",
            command=self._open_amount_mode_changed,
        )
        ratio_amount_radio.pack(side="left")
        fixed_amount_radio = ttk.Radiobutton(
            amount_frame,
            text="固定金额开仓（名义价值）",
            variable=self.open_amount_mode_var,
            value="fixed",
            command=self._open_amount_mode_changed,
        )
        fixed_amount_radio.pack(side="left", padx=(16, 0))
        fixed_open_notional_spinbox = ttk.Spinbox(
            amount_frame,
            from_=0.01,
            to=100000000,
            increment=10,
            width=10,
            justify="right",
            textvariable=self.fixed_open_notional_var,
            command=self._runtime_setting_control_changed,
        )
        fixed_open_notional_spinbox.pack(side="left", padx=(8, 0))
        ttk.Label(amount_frame, text="USDT 首单基准").pack(side="left", padx=(4, 0))
        ttk.Label(amount_frame, text="比例倍数：").pack(side="left", padx=(16, 0))
        ratio_multiplier_spinbox = ttk.Spinbox(
            amount_frame,
            from_=0.1,
            to=100,
            increment=0.5,
            width=6,
            justify="right",
            textvariable=self.ratio_multiplier_var,
            command=self._runtime_setting_control_changed,
        )
        ratio_multiplier_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(amount_frame, text="×").pack(side="left", padx=(2, 0))
        self._fixed_open_notional_spinbox = fixed_open_notional_spinbox
        self._ratio_multiplier_spinbox = ratio_multiplier_spinbox
        self._update_open_amount_controls()

        ttk.Label(follow_frame, text="移动止盈：").grid(
            row=2, column=0, sticky="w", pady=(4, 0)
        )
        trailing_frame = ttk.Frame(follow_frame)
        trailing_frame.grid(row=2, column=1, sticky="w", pady=(4, 0))
        trailing_tp_checkbutton = ttk.Checkbutton(
            trailing_frame,
            text="启用（Binance 服务器端条件单，默认勾选）",
            variable=self.trailing_tp_enabled_var,
            command=self._trailing_setting_toggle_changed,
        )
        trailing_tp_checkbutton.pack(side="left")
        ttk.Label(trailing_frame, text="其他币种：激活 ±").pack(side="left", padx=(12, 0))
        trailing_activation_spinbox = ttk.Spinbox(
            trailing_frame,
            from_=0.1,
            to=99.9,
            increment=0.5,
            width=6,
            justify="right",
            textvariable=self.trailing_activation_pct_var,
            command=self._runtime_setting_control_changed,
        )
        trailing_activation_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(trailing_frame, text="%").pack(side="left", padx=(2, 0))
        ttk.Label(trailing_frame, text="回调止盈：").pack(side="left", padx=(12, 0))
        trailing_callback_spinbox = ttk.Spinbox(
            trailing_frame,
            from_=0.1,
            to=10,
            increment=0.1,
            width=6,
            justify="right",
            textvariable=self.trailing_callback_rate_var,
            command=self._runtime_setting_control_changed,
        )
        trailing_callback_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(trailing_frame, text="%").pack(side="left", padx=(2, 0))

        ttk.Label(follow_frame, text="BTC / ETH：").grid(
            row=3, column=0, sticky="w", pady=(4, 0)
        )
        btc_eth_trailing_frame = ttk.Frame(follow_frame)
        btc_eth_trailing_frame.grid(row=3, column=1, sticky="w", pady=(4, 0))
        ttk.Label(btc_eth_trailing_frame, text="激活：开仓价 ±").pack(side="left")
        btc_eth_trailing_activation_spinbox = ttk.Spinbox(
            btc_eth_trailing_frame,
            from_=0.1,
            to=99.9,
            increment=0.1,
            width=6,
            justify="right",
            textvariable=self.btc_eth_trailing_activation_pct_var,
            command=self._runtime_setting_control_changed,
        )
        btc_eth_trailing_activation_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(btc_eth_trailing_frame, text="%").pack(side="left", padx=(2, 0))
        ttk.Label(btc_eth_trailing_frame, text="回调止盈：").pack(
            side="left", padx=(12, 0)
        )
        btc_eth_trailing_callback_spinbox = ttk.Spinbox(
            btc_eth_trailing_frame,
            from_=0.1,
            to=10,
            increment=0.1,
            width=6,
            justify="right",
            textvariable=self.btc_eth_trailing_callback_rate_var,
            command=self._runtime_setting_control_changed,
        )
        btc_eth_trailing_callback_spinbox.pack(side="left", padx=(2, 0))
        ttk.Label(btc_eth_trailing_frame, text="%（默认 1.5% / 0.5%）").pack(
            side="left", padx=(2, 0)
        )
        self._trailing_activation_spinbox = trailing_activation_spinbox
        self._trailing_callback_spinbox = trailing_callback_spinbox
        self._btc_eth_trailing_activation_spinbox = (
            btc_eth_trailing_activation_spinbox
        )
        self._btc_eth_trailing_callback_spinbox = btc_eth_trailing_callback_spinbox
        self._update_trailing_controls()

        ttk.Label(follow_frame, text="保证金率阈值：").grid(
            row=4, column=0, sticky="w", pady=(4, 0)
        )
        margin_threshold_frame = ttk.Frame(follow_frame)
        margin_threshold_frame.grid(row=4, column=1, sticky="w", pady=(4, 0))
        margin_threshold_spinbox = ttk.Spinbox(
            margin_threshold_frame,
            from_=0.1,
            to=100,
            increment=1,
            width=6,
            justify="right",
            textvariable=self.margin_threshold_var,
            command=self._runtime_setting_control_changed,
        )
        margin_threshold_spinbox.pack(side="left")
        ttk.Label(
            margin_threshold_frame, text="%（totalMaintMargin ÷ totalMarginBalance）"
        ).pack(side="left", padx=(4, 0))
        self.margin_label = ttk.Label(follow_frame, textvariable=self.margin_var)
        self.margin_label.grid(row=5, column=0, columnspan=2, sticky="e", pady=(4, 0))
        self._follow_widgets = [
            immediate_radio,
            callback_radio,
            auto_radio,
            threshold_spinbox,
            ratio_amount_radio,
            fixed_amount_radio,
            fixed_open_notional_spinbox,
            ratio_multiplier_spinbox,
            trailing_tp_checkbutton,
            trailing_activation_spinbox,
            trailing_callback_spinbox,
            btc_eth_trailing_activation_spinbox,
            btc_eth_trailing_callback_spinbox,
            margin_threshold_spinbox,
        ]
        # Spinbox 既可点箭头，也可直接键入。键入时短暂防抖，按回车或
        # 离开输入框则立即提交；所有回调都在 Tk 主线程内读取变量。
        for spinbox in (
            threshold_spinbox,
            fixed_open_notional_spinbox,
            ratio_multiplier_spinbox,
            trailing_activation_spinbox,
            trailing_callback_spinbox,
            btc_eth_trailing_activation_spinbox,
            btc_eth_trailing_callback_spinbox,
            margin_threshold_spinbox,
        ):
            spinbox.bind("<KeyRelease>", self._schedule_runtime_settings_update, add="+")
            spinbox.bind("<Return>", self._runtime_setting_focus_out, add="+")
            spinbox.bind("<FocusOut>", self._runtime_setting_focus_out, add="+")

        view_notebook = ttk.Notebook(outer)
        view_notebook.pack(fill="both", expand=True)
        signal_tab = ttk.Frame(view_notebook)
        log_tab = ttk.Frame(view_notebook)
        view_notebook.add(signal_tab, text="信号列表")
        view_notebook.add(log_tab, text="日志")
        self.view_notebook = view_notebook

        table_frame = ttk.Frame(signal_tab)
        table_frame.pack(fill="both", expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        columns = (
            "time",
            "source",
            "symbol",
            "action",
            "type",
            "qty",
            "price",
            "capital",
            "pnl",
            "follow",
        )
        self.tree = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="browse"
        )
        # 独立的右侧垂直滚动条：历史行超过窗口高度时始终可以拖动浏览。
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")

        log_tab.rowconfigure(0, weight=1)
        log_tab.columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_tab,
            wrap="none",
            state="disabled",
            font=(self._ui_font_family, 9),
            padx=8,
            pady=6,
        )
        log_vertical = ttk.Scrollbar(
            log_tab, orient="vertical", command=self.log_text.yview
        )
        log_horizontal = ttk.Scrollbar(
            log_tab, orient="horizontal", command=self.log_text.xview
        )
        self.log_text.configure(
            yscrollcommand=log_vertical.set, xscrollcommand=log_horizontal.set
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_vertical.grid(row=0, column=1, sticky="ns")
        log_horizontal.grid(row=1, column=0, sticky="ew")
        self._load_log_view()

        self._tree_column_specs = {
            "time": ("操作时间", "center"),
            "source": ("信号来源/备注", "center"),
            "symbol": ("交易对", "center"),
            "action": ("操作", "center"),
            "type": ("订单类型", "center"),
            "qty": ("成交数量", "e"),
            "price": ("成交均价", "e"),
            "capital": ("资金变化（USDT名义）", "e"),
            "pnl": ("已实现盈亏", "e"),
            "follow": ("跟单状态", "w"),
        }
        for column, (label, anchor) in self._tree_column_specs.items():
            self.tree.heading(column, text=label)
            self.tree.column(
                column,
                width=self._tree_heading_font.measure(label) + 28,
                anchor=anchor,
                stretch=False,
            )
        self.tree.tag_configure("new", background="#e8f5e9")
        self.tree.tag_configure("history", foreground="#8a94a6", background="#f3f4f6")
        self.tree.tag_configure("pnl_profit", foreground="#188038")
        self.tree.tag_configure("pnl_loss", foreground="#c5221f")
        self._fit_tree_columns()

    def _build_ui(self) -> None:
        """新版桌面交易台布局：顶部概览、来源/参数双栏、底部完整信号表。"""
        outer = ttk.Frame(self, padding=16)
        outer.pack(fill="both", expand=True)

        # 顶部应用栏：Logo、运行状态、主操作、主题和语言入口。
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 8))
        brand = ttk.Frame(header)
        brand.pack(side="left")
        if self._header_logo_image is not None:
            ttk.Label(brand, image=self._header_logo_image, style="Title.TLabel").pack(
                side="left", padx=(0, 8)
            )
        brand_title = ttk.Label(brand, style="Title.TLabel")
        brand_title.pack(side="left")
        self._register_i18n(brand_title, "window_title")

        header_meta = ttk.Frame(header)
        header_meta.pack(side="left", padx=(30, 0))
        self.monitor_chip_var = tk.StringVar(value=self._tr("idle"))
        ttk.Label(
            header_meta, textvariable=self.monitor_chip_var, style="StatusChip.TLabel"
        ).pack(side="left")
        ttk.Label(
            header_meta, textvariable=self.poll_interval_var, style="Muted.TLabel"
        ).pack(side="left", padx=(14, 0))

        actions = ttk.Frame(header)
        actions.pack(side="right")
        self.export_button = RoundedButton(
            actions,
            text=self._tr("export_excel"),
            command=self._export_xlsx,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="neutral",
        )
        self.export_button.pack(side="left")
        self._register_i18n(self.export_button, "export_excel")
        self.stop_button = RoundedButton(
            actions,
            text=self._tr("stop_monitor"),
            command=self._stop_monitor,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="danger",
        )
        self.stop_button.configure(state="disabled")
        self.stop_button.pack(side="left", padx=(8, 0))
        self._register_i18n(self.stop_button, "stop_monitor")
        self.start_button = RoundedButton(
            actions,
            text=self._tr("start_monitor"),
            command=self._start_monitor,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="primary",
        )
        self.start_button.pack(side="left", padx=(8, 0))
        self._register_i18n(self.start_button, "start_monitor")
        ttk.Separator(actions, orient="vertical").pack(
            side="left", fill="y", padx=12, pady=2
        )
        self._theme_button = RoundedButton(
            actions,
            command=self._toggle_theme,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="secondary",
            width=38,
            icon="sun" if self.ui_theme_var.get() == "light" else "moon",
        )
        self._theme_button.pack(side="left")
        self._language_button = RoundedButton(
            actions,
            command=self._show_language_menu,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="secondary",
            width=38,
            icon="globe",
        )
        self._language_button.pack(side="left", padx=(8, 0))
        self._custom_controls.extend(
            [
                self.export_button,
                self.stop_button,
                self.start_button,
                self._theme_button,
                self._language_button,
            ]
        )

        self.status_label = ttk.Label(
            outer, textvariable=self.status_var, style="Status.TLabel", anchor="w"
        )
        self.status_label.pack(fill="x", pady=(0, 10))

        # 账户与风控摘要卡。
        metrics = ttk.Frame(outer)
        metrics.pack(fill="x", pady=(0, 10))
        metrics.columnconfigure((0, 1, 2, 3), weight=1, uniform="metric")
        card_specs = (
            ("total_margin_balance", self.margin_balance_card_var, "MetricValue.TLabel", "▣", "blue"),
            ("current_margin_rate", self.margin_ratio_card_var, "MetricGood.TLabel", "%", "green"),
            ("risk_threshold", self.margin_threshold_card_var, "MetricValue.TLabel", "!", "orange"),
            ("opening_status", self.margin_state_card_var, "MetricGood.TLabel", "✓", "purple"),
        )
        for index, (title_key, value_var, value_style, icon_char, icon_tone) in enumerate(card_specs):
            # A plain tk.Frame gives us a stable one-pixel card edge across
            # Tk themes.  Padding belongs to the inner content frame so it is
            # not accidentally painted as another border.
            card = tk.Frame(
                metrics,
                background=self._palette["card"],
                borderwidth=0,
                highlightthickness=1,
                highlightbackground=self._palette["border"],
                highlightcolor=self._palette["border"],
            )
            card.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 6, 0))
            self._metric_card_widgets.append(card)
            metric_content = ttk.Frame(card, style="MetricCard.TFrame", padding=(16, 11))
            metric_content.pack(fill="both", expand=True)
            icon_canvas = tk.Canvas(
                metric_content,
                width=44,
                height=44,
                borderwidth=0,
                highlightthickness=0,
                background=self._palette["card"],
            )
            icon_canvas.pack(side="left", padx=(0, 12), pady=(1, 0))
            circle_id = icon_canvas.create_oval(
                2, 2, 42, 42,
                fill=self._palette[f"icon_{icon_tone}_bg"],
                outline="",
            )
            icon_id = icon_canvas.create_text(
                22, 22,
                text=icon_char,
                fill=self._palette[f"icon_{icon_tone}"],
                font=(self._ui_font_family, 16, "bold"),
            )
            self._metric_icon_canvases.append(
                (icon_canvas, circle_id, icon_id, icon_tone)
            )
            value_content = ttk.Frame(metric_content, style="MetricCard.TFrame")
            value_content.pack(side="left", fill="both", expand=True)
            title = ttk.Label(value_content, style="MetricTitle.TLabel")
            title.pack(anchor="w")
            self._register_i18n(title, title_key)
            value = ttk.Label(value_content, textvariable=value_var, style=value_style)
            value.pack(anchor="w", pady=(4, 0))
            if title_key == "opening_status":
                self._metric_state_widget = value

        content = ttk.Frame(outer)
        content.pack(fill="x", pady=(0, 10))
        content.columnconfigure(0, weight=1)
        content.columnconfigure(1, weight=2)

        # 左列：带单来源。
        source = ttk.LabelFrame(content, style="Panel.TLabelframe", padding=12)
        source.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        source.columnconfigure(1, weight=1)
        source_title = ttk.Label(source, style="Panel.TLabelframe.Label")
        source.configure(labelwidget=source_title)
        self._register_i18n(source_title, "source_section")

        ttk.Label(source, style="Panel.TLabel", text=self._tr("link")).grid(
            row=0, column=0, sticky="w"
        )
        link_label = source.grid_slaves(row=0, column=0)[0]
        self._register_i18n(link_label, "link")
        url_entry = ttk.Entry(source, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        url_entry.bind("<Return>", lambda _event: self._add_lead_url())
        ttk.Label(source, style="Panel.TLabel", text=self._tr("note")).grid(
            row=1, column=0, sticky="w", pady=(8, 0)
        )
        note_label = source.grid_slaves(row=1, column=0)[0]
        self._register_i18n(note_label, "note")
        note_entry = ttk.Entry(source, textvariable=self.note_var)
        note_entry.grid(row=1, column=1, sticky="ew", padx=(5, 0), pady=(8, 0))
        note_entry.bind("<Return>", lambda _event: self._add_lead_url())
        add_source_button = RoundedButton(
            source,
            text=self._tr("add_source"),
            command=self._add_lead_url,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="secondary",
        )
        add_source_button.grid(row=2, column=0, columnspan=2, sticky="w", pady=(9, 0))
        self._register_i18n(add_source_button, "add_source")

        added_label = ttk.Label(source, style="Panel.TLabel")
        added_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 4))
        self._register_i18n(added_label, "added_sources")
        source_list_frame = ttk.Frame(source, style="Panel.TFrame")
        source_list_frame.grid(row=4, column=0, columnspan=2, sticky="ew")
        source_list_frame.columnconfigure(0, weight=1)
        source_listbox = ttk.Treeview(
            source_list_frame,
            columns=(
                "selected",
                "source_note",
                "source_margin_share",
                "source_id",
                "source_state",
            ),
            show="headings",
            height=5,
            selectmode="browse",
            style="Source.Treeview",
        )
        source_listbox.heading("selected", text="")
        source_listbox.heading("source_note", text=self._tr("source_col_note"))
        source_listbox.heading(
            "source_margin_share", text=self._tr("source_col_margin_share")
        )
        source_listbox.heading("source_id", text=self._tr("source_col_id"))
        source_listbox.heading("source_state", text=self._tr("source_col_state"))
        source_listbox.column("selected", width=34, minwidth=34, anchor="center", stretch=False)
        source_listbox.column("source_note", width=120, minwidth=70, anchor="w", stretch=True)
        source_listbox.column(
            "source_margin_share", width=92, minwidth=80, anchor="e", stretch=False
        )
        source_listbox.column("source_id", width=170, minwidth=120, anchor="w", stretch=True)
        source_listbox.column("source_state", width=72, minwidth=60, anchor="center", stretch=False)
        source_listbox.grid(row=0, column=0, sticky="ew")
        source_scrollbar = ttk.Scrollbar(
            source_list_frame, orient="vertical", command=source_listbox.yview
        )
        source_scrollbar.grid(row=0, column=1, sticky="ns")
        source_horizontal = ttk.Scrollbar(
            source_list_frame, orient="horizontal", command=source_listbox.xview
        )
        source_horizontal.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        source_listbox.configure(
            yscrollcommand=source_scrollbar.set, xscrollcommand=source_horizontal.set
        )
        delete_source_button = RoundedButton(
            source,
            text=self._tr("delete_selected"),
            command=self._delete_selected_lead_url,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="danger",
        )
        delete_source_button.grid(row=5, column=1, sticky="w", pady=(9, 0), padx=(8, 0))
        self._register_i18n(delete_source_button, "delete_selected")
        source_settings_button = RoundedButton(
            source,
            text=self._tr("source_settings"),
            command=self._edit_selected_source_settings,
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="secondary",
        )
        source_settings_button.grid(row=5, column=0, sticky="w", pady=(9, 0))
        self._register_i18n(source_settings_button, "source_settings")
        self.lead_listbox = source_listbox
        source_listbox.bind("<Double-1>", lambda _event: self._edit_selected_source_settings())
        self._refresh_lead_listbox()
        self._source_widgets = [
            url_entry,
            note_entry,
            add_source_button,
            delete_source_button,
        ]
        self._custom_controls.extend(
            [add_source_button, delete_source_button, source_settings_button]
        )

        # 右列：热更新的跟单设置。
        follow_frame = ttk.LabelFrame(content, style="Panel.TLabelframe", padding=12)
        follow_frame.grid(row=0, column=1, sticky="nsew")
        follow_frame.columnconfigure(1, weight=1)
        follow_title = ttk.Label(follow_frame, style="Panel.TLabelframe.Label")
        follow_frame.configure(labelwidget=follow_title)
        self._register_i18n(follow_title, "follow_settings")

        entry_label = ttk.Label(follow_frame, style="Panel.TLabel")
        entry_label.grid(row=0, column=0, sticky="w", pady=(0, 3))
        self._register_i18n(entry_label, "entry_mode")
        mode_frame = ttk.Frame(follow_frame, style="Panel.TFrame")
        mode_frame.grid(row=0, column=1, sticky="w", pady=(0, 3))
        def select_entry_mode(value: str) -> None:
            self.follow_mode_var.set(value)
            self._sync_segment_controls()
            self._runtime_setting_control_changed()

        immediate_radio = RoundedButton(
            mode_frame,
            text=self._tr("immediate"),
            command=lambda: select_entry_mode("immediate"),
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="segment",
        )
        immediate_radio.pack(side="left")
        self._register_i18n(immediate_radio, "immediate")
        callback_radio = RoundedButton(
            mode_frame,
            text=self._tr("callback"),
            command=lambda: select_entry_mode("callback"),
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="segment",
        )
        callback_radio.pack(side="left", padx=(6, 0))
        self._register_i18n(callback_radio, "callback")
        auto_radio = RoundedButton(
            mode_frame,
            text=self._tr("auto"),
            command=lambda: select_entry_mode("auto"),
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="segment",
        )
        auto_radio.pack(side="left", padx=(6, 0))
        self._register_i18n(auto_radio, "auto")
        self._entry_mode_segment_buttons.extend(
            [
                (immediate_radio, "immediate"),
                (callback_radio, "callback"),
                (auto_radio, "auto"),
            ]
        )
        self._custom_controls.extend(
            [immediate_radio, callback_radio, auto_radio]
        )
        threshold_label = ttk.Label(mode_frame, style="Panel.TLabel")
        threshold_label.pack(side="left", padx=(14, 0))
        self._register_i18n(threshold_label, "threshold")
        threshold_spinbox = ttk.Spinbox(
            mode_frame,
            from_=0.01,
            to=100,
            increment=0.1,
            width=6,
            justify="right",
            textvariable=self.auto_callback_threshold_var,
            command=self._runtime_setting_control_changed,
        )
        threshold_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(mode_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))

        amount_label = ttk.Label(follow_frame, style="Panel.TLabel")
        amount_label.grid(row=1, column=0, sticky="w", pady=(7, 0))
        self._register_i18n(amount_label, "open_amount")
        amount_frame = ttk.Frame(follow_frame, style="Panel.TFrame")
        amount_frame.grid(row=1, column=1, sticky="w", pady=(7, 0))
        def select_amount_mode(value: str) -> None:
            self.open_amount_mode_var.set(value)
            self._open_amount_mode_changed()

        ratio_amount_radio = RoundedButton(
            amount_frame,
            text=self._tr("ratio"),
            command=lambda: select_amount_mode("ratio"),
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="segment",
        )
        ratio_amount_radio.pack(side="left")
        self._register_i18n(ratio_amount_radio, "ratio")
        fixed_amount_radio = RoundedButton(
            amount_frame,
            text=self._tr("fixed"),
            command=lambda: select_amount_mode("fixed"),
            palette_provider=lambda: self._palette,
            font_family=self._ui_font_family,
            kind="segment",
        )
        fixed_amount_radio.pack(side="left", padx=(6, 0))
        self._register_i18n(fixed_amount_radio, "fixed")
        self._amount_mode_segment_buttons.extend(
            [(ratio_amount_radio, "ratio"), (fixed_amount_radio, "fixed")]
        )
        self._custom_controls.extend([ratio_amount_radio, fixed_amount_radio])
        self._sync_segment_controls()
        multiplier_label = ttk.Label(amount_frame, style="Panel.TLabel")
        multiplier_label.pack(side="left", padx=(18, 0))
        self._register_i18n(multiplier_label, "ratio_multiplier")
        ratio_multiplier_spinbox = ttk.Spinbox(
            amount_frame,
            from_=0.1,
            to=100,
            increment=0.5,
            width=6,
            justify="right",
            textvariable=self.ratio_multiplier_var,
            command=self._runtime_setting_control_changed,
        )
        ratio_multiplier_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(amount_frame, text="×", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        base_label = ttk.Label(amount_frame, style="Panel.TLabel")
        base_label.pack(side="left", padx=(14, 0))
        self._register_i18n(base_label, "first_base")
        fixed_open_notional_spinbox = ttk.Spinbox(
            amount_frame,
            from_=0.01,
            to=100000000,
            increment=10,
            width=9,
            justify="right",
            textvariable=self.fixed_open_notional_var,
            command=self._runtime_setting_control_changed,
        )
        fixed_open_notional_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(amount_frame, text="USDT", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        self._fixed_open_notional_spinbox = fixed_open_notional_spinbox
        self._ratio_multiplier_spinbox = ratio_multiplier_spinbox
        self._update_open_amount_controls()

        trailing_label = ttk.Label(follow_frame, style="Panel.TLabel")
        trailing_label.grid(row=2, column=0, sticky="w", pady=(7, 0))
        self._register_i18n(trailing_label, "trailing")
        trailing_frame = ttk.Frame(follow_frame, style="Panel.TFrame")
        trailing_frame.grid(row=2, column=1, sticky="w", pady=(7, 0))
        trailing_tp_checkbutton = ttk.Checkbutton(
            trailing_frame,
            variable=self.trailing_tp_enabled_var,
            command=self._trailing_setting_toggle_changed,
        )
        trailing_tp_checkbutton.pack(side="left")
        self._register_i18n(trailing_tp_checkbutton, "enabled")
        other_label = ttk.Label(trailing_frame, style="Panel.TLabel")
        other_label.pack(side="left", padx=(18, 0))
        self._register_i18n(other_label, "other_coins")
        activation_label = ttk.Label(trailing_frame, style="Panel.TLabel")
        activation_label.pack(side="left", padx=(8, 0))
        self._register_i18n(activation_label, "activation")
        trailing_activation_spinbox = ttk.Spinbox(
            trailing_frame, from_=0.1, to=99.9, increment=0.5, width=6,
            justify="right", textvariable=self.trailing_activation_pct_var,
            command=self._runtime_setting_control_changed,
        )
        trailing_activation_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(trailing_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        callback_label = ttk.Label(trailing_frame, style="Panel.TLabel")
        callback_label.pack(side="left", padx=(12, 0))
        self._register_i18n(callback_label, "callback_rate")
        trailing_callback_spinbox = ttk.Spinbox(
            trailing_frame, from_=0.1, to=10, increment=0.1, width=6,
            justify="right", textvariable=self.trailing_callback_rate_var,
            command=self._runtime_setting_control_changed,
        )
        trailing_callback_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(trailing_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))

        btc_label = ttk.Label(follow_frame, style="Panel.TLabel")
        btc_label.grid(row=3, column=0, sticky="w", pady=(7, 0))
        self._register_i18n(btc_label, "btc_eth")
        btc_eth_trailing_frame = ttk.Frame(follow_frame, style="Panel.TFrame")
        btc_eth_trailing_frame.grid(row=3, column=1, sticky="w", pady=(7, 0))
        btc_activation_label = ttk.Label(btc_eth_trailing_frame, style="Panel.TLabel")
        btc_activation_label.pack(side="left")
        self._register_i18n(btc_activation_label, "activation")
        btc_eth_trailing_activation_spinbox = ttk.Spinbox(
            btc_eth_trailing_frame, from_=0.1, to=99.9, increment=0.1, width=6,
            justify="right", textvariable=self.btc_eth_trailing_activation_pct_var,
            command=self._runtime_setting_control_changed,
        )
        btc_eth_trailing_activation_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(btc_eth_trailing_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        btc_callback_label = ttk.Label(btc_eth_trailing_frame, style="Panel.TLabel")
        btc_callback_label.pack(side="left", padx=(12, 0))
        self._register_i18n(btc_callback_label, "callback_rate")
        btc_eth_trailing_callback_spinbox = ttk.Spinbox(
            btc_eth_trailing_frame, from_=0.1, to=10, increment=0.1, width=6,
            justify="right", textvariable=self.btc_eth_trailing_callback_rate_var,
            command=self._runtime_setting_control_changed,
        )
        btc_eth_trailing_callback_spinbox.pack(side="left", padx=(4, 0))
        ttk.Label(btc_eth_trailing_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        ttk.Label(
            btc_eth_trailing_frame, text="（1.5% / 0.5%）", style="Panel.TLabel"
        ).pack(side="left", padx=(5, 0))
        self._trailing_activation_spinbox = trailing_activation_spinbox
        self._trailing_callback_spinbox = trailing_callback_spinbox
        self._btc_eth_trailing_activation_spinbox = btc_eth_trailing_activation_spinbox
        self._btc_eth_trailing_callback_spinbox = btc_eth_trailing_callback_spinbox
        self._update_trailing_controls()

        risk_label = ttk.Label(follow_frame, style="Panel.TLabel")
        risk_label.grid(row=4, column=0, sticky="w", pady=(7, 0))
        self._register_i18n(risk_label, "margin_threshold")
        margin_threshold_frame = ttk.Frame(follow_frame, style="Panel.TFrame")
        margin_threshold_frame.grid(row=4, column=1, sticky="w", pady=(7, 0))
        margin_threshold_spinbox = ttk.Spinbox(
            margin_threshold_frame, from_=0.1, to=100, increment=1, width=6,
            justify="right", textvariable=self.margin_threshold_var,
            command=self._runtime_setting_control_changed,
        )
        margin_threshold_spinbox.pack(side="left")
        ttk.Label(margin_threshold_frame, text="%", style="Panel.TLabel").pack(side="left", padx=(3, 0))
        self.margin_label = ttk.Label(
            follow_frame, textvariable=self.margin_var, style="Panel.TLabel", anchor="w"
        )
        self.margin_label.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(9, 0))
        self._follow_widgets = [
            immediate_radio, callback_radio, auto_radio, threshold_spinbox,
            ratio_amount_radio, fixed_amount_radio, fixed_open_notional_spinbox,
            ratio_multiplier_spinbox, trailing_tp_checkbutton, trailing_activation_spinbox,
            trailing_callback_spinbox, btc_eth_trailing_activation_spinbox,
            btc_eth_trailing_callback_spinbox, margin_threshold_spinbox,
        ]
        for spinbox in (
            threshold_spinbox, fixed_open_notional_spinbox, ratio_multiplier_spinbox,
            trailing_activation_spinbox, trailing_callback_spinbox,
            btc_eth_trailing_activation_spinbox, btc_eth_trailing_callback_spinbox,
            margin_threshold_spinbox,
        ):
            spinbox.bind("<KeyRelease>", self._schedule_runtime_settings_update, add="+")
            spinbox.bind("<Return>", self._runtime_setting_focus_out, add="+")
            spinbox.bind("<FocusOut>", self._runtime_setting_focus_out, add="+")

        # 底部大面积数据区，表格宽度继续按字段实际最大长度自适应。
        view_notebook = ttk.Notebook(outer)
        view_notebook.pack(fill="both", expand=True)
        signal_tab = ttk.Frame(view_notebook)
        log_tab = ttk.Frame(view_notebook)
        view_notebook.add(signal_tab, text=self._tr("signals"))
        view_notebook.add(log_tab, text=self._tr("logs"))
        self._i18n_tab_labels.extend(
            [(view_notebook, signal_tab, "signals"), (view_notebook, log_tab, "logs")]
        )
        self.view_notebook = view_notebook

        table_frame = ttk.Frame(signal_tab)
        table_frame.pack(fill="both", expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        columns = ("time", "source", "symbol", "action", "type", "qty", "price", "capital", "pnl", "follow")
        self.tree = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="browse"
        )
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")

        log_tab.rowconfigure(0, weight=1)
        log_tab.columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_tab, wrap="none", state="disabled", font=(self._ui_font_family, 9), padx=8, pady=6,
            borderwidth=0, highlightthickness=0,
        )
        log_vertical = ttk.Scrollbar(log_tab, orient="vertical", command=self.log_text.yview)
        log_horizontal = ttk.Scrollbar(log_tab, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=log_vertical.set, xscrollcommand=log_horizontal.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_vertical.grid(row=0, column=1, sticky="ns")
        log_horizontal.grid(row=1, column=0, sticky="ew")
        self._load_log_view()

        self._tree_column_specs = {
            "time": ("table_time", "center"),
            "source": ("table_source", "center"),
            "symbol": ("table_symbol", "center"),
            "action": ("table_action", "center"),
            "type": ("table_direction", "center"),
            "qty": ("table_qty", "e"),
            "price": ("table_price", "e"),
            "capital": ("table_capital", "e"),
            "pnl": ("table_pnl", "e"),
            "follow": ("table_follow", "w"),
        }
        self._refresh_localized_ui()
        self._apply_theme_styles()
        self._footer_label = ttk.Label(outer, style="Muted.TLabel", anchor="w")
        self._footer_label.pack(fill="x", pady=(8, 0))
        self._register_i18n(self._footer_label, "all_params_live")
        self._refresh_localized_ui()

    def _update_poll_interval_text(self, source_count: int | None = None) -> None:
        count = source_count if source_count is not None else len(self.lead_entries)
        if count <= 0:
            self.poll_interval_var.set(
                f"{self._tr('poll')}：—（{self._tr('no_sources')}）"
            )
            return
        interval = POLL_SECONDS * max(count, 1)
        self.poll_interval_var.set(
            f"{self._tr('poll')}：{format_number(interval)} s · "
            f"{max(count, 1)} × {POLL_SECONDS} s"
        )

    def _refresh_lead_listbox(self) -> None:
        with self._runtime_settings_lock:
            source_margin_shares = self.source_position_margin_shares(
                self._active_follow_ctx
            )
        share_label = self._tr("source_col_margin_share")

        def share_text(portfolio_id: str) -> str:
            share = source_margin_shares.get(portfolio_id, Decimal("0"))
            if not share.is_finite() or share < 0:
                share = Decimal("0")
            return f"{format(share, '.2f')}%"

        if isinstance(self.lead_listbox, ttk.Treeview):
            for item in self.lead_listbox.get_children(""):
                self.lead_listbox.delete(item)
            for index, entry in enumerate(self.lead_entries):
                try:
                    portfolio_id = extract_portfolio_id(entry.url)
                except ValueError:
                    portfolio_id = "—"
                self.lead_listbox.insert(
                    "",
                    "end",
                    iid=str(index),
                    values=(
                        "✓",
                        entry.note or "—",
                        share_text(portfolio_id),
                        portfolio_id,
                        self._tr("source_ready"),
                    ),
                )
            if self.lead_entries:
                self.lead_listbox.selection_set("0")
        else:
            self.lead_listbox.delete(0, tk.END)
            for entry in self.lead_entries:
                try:
                    portfolio_id = extract_portfolio_id(entry.url)
                except ValueError:
                    portfolio_id = ""
                share = share_text(portfolio_id) if portfolio_id else "0.00%"
                text = (
                    f"{entry.note}  |  {share_label}:{share}  |  {entry.url}"
                    if entry.note
                    else f"{share_label}:{share}  |  {entry.url}"
                )
                self.lead_listbox.insert(tk.END, text)
            if self.lead_entries:
                self.lead_listbox.selection_set(0)
        self._update_poll_interval_text()

    def _refresh_source_margin_display(self) -> None:
        """只刷新来源列表中的当前持仓保证金占比，保留用户选中项。"""
        listbox = getattr(self, "lead_listbox", None)
        if listbox is None:
            return
        with self._runtime_settings_lock:
            source_margin_shares = self.source_position_margin_shares(
                self._active_follow_ctx
            )
        share_label = self._tr("source_col_margin_share")

        def share_text(portfolio_id: str) -> str:
            share = source_margin_shares.get(portfolio_id, Decimal("0"))
            if not share.is_finite() or share < 0:
                share = Decimal("0")
            return f"{format(share, '.2f')}%"

        if isinstance(listbox, ttk.Treeview):
            for item in listbox.get_children(""):
                values = list(listbox.item(item, "values"))
                if len(values) < 5:
                    continue
                values[2] = share_text(str(values[3] or ""))
                listbox.item(item, values=values)
            return

        selected = listbox.curselection()
        selected_index = int(selected[0]) if selected else None
        listbox.delete(0, tk.END)
        for entry in self.lead_entries:
            try:
                portfolio_id = extract_portfolio_id(entry.url)
            except ValueError:
                portfolio_id = ""
            share = share_text(portfolio_id) if portfolio_id else "0.00%"
            text = (
                f"{entry.note}  |  {share_label}:{share}  |  {entry.url}"
                if entry.note
                else f"{share_label}:{share}  |  {entry.url}"
            )
            listbox.insert(tk.END, text)
        if selected_index is not None and self.lead_entries:
            listbox.selection_set(min(selected_index, len(self.lead_entries) - 1))

    def _add_lead_url(self) -> None:
        url = self.url_var.get().strip()
        note = self.note_var.get().strip()
        try:
            portfolio_id = extract_portfolio_id(url)
        except ValueError as exc:
            messagebox.showwarning("无法添加带单链接", str(exc), parent=self)
            return
        existing_ids = set()
        for existing in self.lead_entries:
            try:
                existing_ids.add(extract_portfolio_id(existing.url))
            except ValueError:
                continue
        if portfolio_id in existing_ids:
            messagebox.showinfo("链接已存在", "这个带单者已经添加，无需重复添加。", parent=self)
            return
        self.lead_entries.append(LeadLink(url=url, note=note))
        self.url_var.set("")
        self.note_var.set("")
        self._refresh_lead_listbox()
        self._save_config()
        note_text = f"（备注：{note}）" if note else ""
        self._set_status(
            f"已添加带单来源：{portfolio_id}{note_text}。当前共 {len(self.lead_entries)} 个来源。"
        )
        logging.info(
            "已添加带单来源：%s（备注：%s；当前 %d 个来源）",
            portfolio_id,
            note or "无",
            len(self.lead_entries),
        )

    def _delete_selected_lead_url(self) -> None:
        if isinstance(self.lead_listbox, ttk.Treeview):
            selection = self.lead_listbox.selection()
        else:
            selection = self.lead_listbox.curselection()
        if not selection:
            messagebox.showinfo("未选择链接", "请先在列表中选择要删除的带单链接。", parent=self)
            return
        index = int(selection[0])
        if index < 0 or index >= len(self.lead_entries):
            return
        deleted = self.lead_entries.pop(index)
        self._refresh_lead_listbox()
        self._save_config()
        self._set_status(
            f"已删除带单来源：{deleted.note + ' | ' if deleted.note else ''}{deleted.url}。"
            f"当前共 {len(self.lead_entries)} 个来源。"
        )
        logging.info(
            "已删除带单来源：%s（备注：%s；当前 %d 个来源）",
            deleted.url,
            deleted.note or "无",
            len(self.lead_entries),
        )

    def _edit_selected_source_settings(self) -> None:
        """在 Tk 回退界面编辑来源级止盈与保证金上限。"""
        if isinstance(self.lead_listbox, ttk.Treeview):
            selection = self.lead_listbox.selection()
        else:
            selection = self.lead_listbox.curselection()
        if not selection:
            messagebox.showinfo("未选择来源", "请先在列表中选择要设置的带单来源。", parent=self)
            return
        try:
            index = int(selection[0])
        except (TypeError, ValueError):
            return
        if index < 0 or index >= len(self.lead_entries):
            return
        entry = self.lead_entries[index]

        def initial(value: Decimal | None) -> str:
            return format_number(value, 8) if value is not None else ""

        activation_text = simpledialog.askstring(
            "来源移动止盈激活比例",
            "请输入该来源的激活比例（留空继承全局设置）：",
            initialvalue=initial(entry.trailing_activation_pct),
            parent=self,
        )
        if activation_text is None:
            return
        callback_text = simpledialog.askstring(
            "来源移动止盈回撤比例",
            "请输入该来源的回撤比例（留空继承全局设置）：",
            initialvalue=initial(entry.trailing_callback_rate),
            parent=self,
        )
        if callback_text is None:
            return
        max_margin_text = simpledialog.askstring(
            "来源最大保证金比例",
            "请输入该来源最多可占用我方 totalMarginBalance 的比例（留空不限）：",
            initialvalue=initial(entry.max_margin_pct),
            parent=self,
        )
        if max_margin_text is None:
            return

        def parse_optional(
            raw: str,
            *,
            minimum: Decimal,
            maximum: Decimal,
            minimum_inclusive: bool = False,
            maximum_inclusive: bool = True,
        ) -> Decimal | None:
            if not str(raw or "").strip():
                return None
            value = _optional_source_percent(
                raw,
                minimum=minimum,
                maximum=maximum,
                minimum_inclusive=minimum_inclusive,
                maximum_inclusive=maximum_inclusive,
            )
            if value is None:
                raise ValueError("输入数值超出允许范围")
            return value

        try:
            activation = parse_optional(
                activation_text,
                minimum=Decimal("0"),
                maximum=Decimal("100"),
                maximum_inclusive=False,
            )
            callback = parse_optional(
                callback_text,
                minimum=Decimal("0.1"),
                maximum=Decimal("10"),
                minimum_inclusive=True,
            )
            max_margin = parse_optional(
                max_margin_text,
                minimum=Decimal("0"),
                maximum=Decimal("100"),
                minimum_inclusive=True,
            )
        except ValueError:
            messagebox.showwarning(
                "来源设置无效",
                "激活比例需大于 0% 且小于 100%；回撤需为 0.1%–10%；"
                "最大保证金比例需为 0%–100%。",
                parent=self,
            )
            return

        updated = replace(
            entry,
            trailing_activation_pct=activation,
            trailing_callback_rate=callback,
            max_margin_pct=max_margin,
        )
        self.lead_entries[index] = updated
        self._refresh_lead_listbox()
        self._save_config()
        try:
            source_id = extract_portfolio_id(updated.url)
        except ValueError:
            source_id = ""
        if self._running and isinstance(self._active_follow_ctx, dict) and source_id:
            follow_ctx = self._active_follow_ctx
            with self._runtime_settings_lock:
                configs = follow_ctx.setdefault("source_configs", {})
                if isinstance(configs, dict):
                    previous = configs.get(source_id)
                    configs[source_id] = {
                        "trailing_activation_pct": activation,
                        "trailing_callback_rate": callback,
                        "max_margin_pct": max_margin,
                    }
                    if not isinstance(previous, dict) or any(
                        previous.get(key) != configs[source_id].get(key)
                        for key in (
                            "trailing_activation_pct",
                            "trailing_callback_rate",
                        )
                    ):
                        revision = int(follow_ctx.get("settings_revision") or 0) + 1
                        follow_ctx["settings_revision"] = revision
                        follow_ctx["trailing_refresh_revision"] = revision
        self._set_status("带单来源设置已保存并即时生效。")
        logging.info(
            "已更新带单来源设置：%s（激活=%s，回撤=%s，最大保证金=%s）",
            source_id or updated.url,
            format_number(activation, 8) if activation is not None else "继承全局",
            format_number(callback, 8) if callback is not None else "继承全局",
            format_number(max_margin, 8) if max_margin is not None else "不限",
        )

    def _build_lead_sources(self) -> list[LeadSource] | None:
        sources: list[LeadSource] = []
        seen_ids: set[str] = set()
        for entry in self.lead_entries:
            try:
                portfolio_id = extract_portfolio_id(entry.url)
            except ValueError as exc:
                logging.warning("跳过无效带单链接 %r：%s", entry.url, exc)
                continue
            if portfolio_id in seen_ids:
                continue
            seen_ids.add(portfolio_id)
            sources.append(
                LeadSource(
                    portfolio_id=portfolio_id,
                    url=entry.url,
                    note=entry.note,
                    trailing_activation_pct=entry.trailing_activation_pct,
                    trailing_callback_rate=entry.trailing_callback_rate,
                    max_margin_pct=entry.max_margin_pct,
                )
            )
        if not sources:
            messagebox.showwarning(
                "没有有效带单链接",
                "请先添加至少一个含 lead-details/数字 的带单主页链接。",
                parent=self,
            )
            return None
        return sources

    @staticmethod
    def _source_configs_for(sources: list[LeadSource]) -> dict[str, dict[str, Any]]:
        """把来源级设置转成监控线程使用的不可变快照形状。"""
        return {
            source.portfolio_id: {
                "trailing_activation_pct": source.trailing_activation_pct,
                "trailing_callback_rate": source.trailing_callback_rate,
                "max_margin_pct": source.max_margin_pct,
            }
            for source in sources
        }

    @staticmethod
    def _combine_source_operations(
        source_operations: dict[str, list[Operation]], sources: list[LeadSource]
    ) -> list[Operation]:
        combined: list[Operation] = []
        for source in sources:
            combined.extend(source_operations.get(source.portfolio_id, []))
        return sorted(
            combined,
            key=lambda item: (item.order_time, item.order_update_time, item.fingerprint),
            reverse=True,
        )

    def _fetch_source_operations(self, source: LeadSource) -> list[Operation]:
        # 启动和运行中的每次来源读取都只取最新一页；旧记录只用于建立基线，
        # 不通过分页补取，也不会因历史记录触发下单。
        # 币安公开接口在多个来源连续请求时偶尔会返回“系统繁忙”。这不是
        # “没有历史记录”，而是临时失败；对这类响应做短暂退避重试，其他
        # 错误仍交给监控循环记录并在下一轮继续处理。
        retry_delays = (1.0, 2.0)
        for attempt in range(len(retry_delays) + 1):
            try:
                operations = self._client.fetch_operations(
                    source.portfolio_id, history_days=30, page_size=HISTORY_PAGE_SIZE
                )
            except BinanceApiError as exc:
                error_text = str(exc)
                if not _is_retryable_public_error(error_text) or attempt >= len(retry_delays):
                    raise
                delay = retry_delays[attempt]
                logging.warning(
                    "读取带单来源 %s 返回临时忙碌，第 %d 次重试（%.1f 秒后）：%s",
                    source.portfolio_id,
                    attempt + 1,
                    delay,
                    error_text,
                )
                if self._stop_event.wait(delay):
                    raise
                continue
            return operations_for_source(operations, source)
        # 理论上不会走到这里；保留明确异常，避免静默返回空列表。
        raise BinanceApiError(f"读取带单来源 {source.portfolio_id} 失败")

    def _fetch_leader_margin_with_retry(self, source: LeadSource) -> Decimal:
        """读取带单者保证金；公开详情接口忙碌时短暂退避重试。"""
        retry_delays = (1.0, 2.0)
        for attempt in range(len(retry_delays) + 1):
            try:
                margin = _decimal(
                    self._client.fetch_leader_margin(source.portfolio_id)
                )
                if not margin.is_finite() or margin <= 0:
                    raise BinanceApiError("带单详情接口未返回有效的保证金余额")
            except BinanceApiError as exc:
                error_text = str(exc)
                if not _is_retryable_public_error(error_text) or attempt >= len(retry_delays):
                    raise
                delay = retry_delays[attempt]
                logging.warning(
                    "读取带单来源 %s 保证金返回临时忙碌，第 %d 次重试（%.1f 秒后）：%s",
                    source.portfolio_id,
                    attempt + 1,
                    delay,
                    error_text,
                )
                if self._stop_event.wait(delay):
                    raise
                continue
            return margin
        raise BinanceApiError(f"读取带单来源 {source.portfolio_id} 保证金失败")

    def _extract_id(self, silent: bool) -> str | None:
        try:
            portfolio_id = extract_portfolio_id(self.url_var.get())
        except ValueError as exc:
            if not silent:
                messagebox.showwarning("无法提取 ID", str(exc), parent=self)
            return None
        return portfolio_id

    def _start_monitor(self) -> None:
        """按钮入口；把启动阶段异常写入日志并恢复可操作状态。"""
        try:
            self._start_monitor_inner()
        except Exception as exc:
            # 确认弹窗之后的初始化原本没有统一异常边界，任何 Tk 控件或
            # 状态文件异常都会让按钮看起来“确认了但没有启动”，也不会留下
            # 可定位的错误。这里明确记录 traceback，并允许用户重试。
            logging.exception("开始监控按钮处理异常")
            self._running = False
            self._stop_event.set()
            if hasattr(self, "monitor_chip_var"):
                self.monitor_chip_var.set(self._tr("idle"))
            try:
                self.start_button.configure(state="normal")
                self.stop_button.configure(state="disabled")
                for widget in self._source_widgets + self._follow_widgets:
                    widget.configure(state="normal")
            except (AttributeError, tk.TclError):
                pass
            try:
                self._set_status(f"开始监控失败：{exc}", error=True)
            except (AttributeError, tk.TclError):
                pass
            try:
                messagebox.showerror(
                    "开始监控失败",
                    f"启动监控时发生异常：{exc}\n请查看 app.log 中的完整 traceback。",
                    parent=self,
                )
            except tk.TclError:
                pass

    def _start_monitor_inner(self) -> None:
        # 按钮入口也写入文件，便于区分“没有点击/确认取消”和“接口读取失败”。
        logging.info("收到开始监控按钮请求")
        if self._running:
            logging.info("开始监控请求被忽略：监控已经在运行")
            return
        logging.info("开始监控：正在校验带单来源")
        sources = self._build_lead_sources()
        if sources is None:
            logging.warning("开始监控未启动：没有有效的带单来源")
            return
        logging.info("开始监控：正在校验 API/Telegram 配置")
        try:
            follow_ctx = self._build_follow_context()
        except Exception as exc:
            logging.exception("开始监控按钮处理异常（校验配置阶段）")
            self._set_status(f"开始监控失败：{exc}", error=True)
            messagebox.showerror(
                "开始监控失败",
                f"启动前校验发生异常：{exc}",
                parent=self,
            )
            return
        if follow_ctx is None:
            logging.warning("开始监控未启动：自动跟单前置配置未通过")
            return
        follow_ctx["source_count"] = len(sources)
        follow_ctx["source_configs"] = self._source_configs_for(sources)
        telegram = follow_ctx.get("telegram")
        logging.info("开始监控：等待自动跟单确认弹窗")
        confirmed = self._confirm_auto_follow(len(sources))
        logging.info("开始监控：自动跟单确认结果=%s", "同意" if confirmed else "取消")
        if not confirmed:
            logging.info("开始监控未启动：用户取消自动跟单确认")
            self._set_status("已取消开启自动跟单。")
            return

        logging.info("开始监控：确认完成，正在初始化本次运行状态")
        self._seen.clear()
        # 保持每个来源至少与单来源一样的去重窗口，避免来源增多后互相挤掉记录。
        self._seen_order = deque(maxlen=max(3000, 3000 * len(sources)))
        self._seen_operation_keys.clear()
        self._seen_operation_key_order = deque(maxlen=self._seen_order.maxlen)
        self._new_ids.clear()
        # 跟单结果属于持久化信号日志；重新点击“开始监控”只重置本次
        # 去重/临时状态，受管仓位会在监控线程启动时恢复用于减仓/平仓。
        self._leader_margin_cache = {}
        self._persisted_follow_state = self._load_follow_state()
        logging.info(
            "开始监控：已加载受管仓位状态（%d 个记录）",
            len(self._persisted_follow_state.get("positions", []))
            if isinstance(self._persisted_follow_state.get("positions"), list)
            else 0,
        )
        follow_ctx["source_labels"] = {
            source.portfolio_id: source.label for source in sources
        }
        self._active_follow_ctx = follow_ctx
        self._stop_event.clear()
        self._running = True
        if hasattr(self, "monitor_chip_var"):
            self.monitor_chip_var.set(self._tr("monitoring"))
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self._update_poll_interval_text(len(sources))
        logging.info("开始监控：已更新轮询间隔；带单来源锁定，交易参数可随时调整")
        # 运行中的来源列表对应监控线程固定的轮询计划，因此只锁定来源控件；
        # 自动跟单设置保持可编辑，并通过运行参数热更新应用到下一笔订单。
        for widget in self._source_widgets:
            widget.configure(state="disabled")
        self._update_open_amount_controls()
        self._update_trailing_controls()
        if follow_ctx.get("entry_mode") == "callback":
            entry_mode = "等待回调"
        elif follow_ctx.get("entry_mode") == "auto":
            entry_mode = (
                "自动（阈值 "
                f"{format_number(follow_ctx['auto_callback_threshold_pct'], 4)}%）"
            )
        else:
            entry_mode = "立即"
        if follow_ctx.get("open_amount_mode") == "fixed":
            amount_mode = (
                "固定首单基准 "
                f"{format_number(follow_ctx['fixed_open_notional'])} USDT；"
                "补仓按带单信号相对首单名义价值缩放；"
                "同币种同方向同一分钟最多一笔"
            )
        else:
            amount_mode = (
                "按保证金比例 × "
                f"{format_number(follow_ctx.get('ratio_multiplier') or 1, 8)}"
            )
        if follow_ctx.get("trailing_tp_enabled"):
            trailing_mode = (
                "移动止盈启用（BTC/ETH ±"
                f"{format_number(follow_ctx.get('btc_eth_trailing_activation_pct') or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT, 8)}% / "
                f"回调 {format_number(follow_ctx.get('btc_eth_trailing_callback_rate') or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE, 8)}%；"
                "其他币种 ±"
                f"{format_number(follow_ctx.get('trailing_activation_pct') or DEFAULT_TRAILING_ACTIVATION_PERCENT, 8)}% / "
                f"回调 {format_number(follow_ctx.get('trailing_callback_rate') or DEFAULT_TRAILING_CALLBACK_RATE, 8)}%）"
            )
        else:
            trailing_mode = "移动止盈关闭"
        mode_text = (
            f"自动跟单（开仓：{entry_mode}；金额：{amount_mode}；{trailing_mode}）"
        )
        source_text = ", ".join(source.portfolio_id for source in sources)
        poll_interval = POLL_SECONDS * len(sources)
        logging.info(
            "开始监控：带单者 %s，轮询 %s 秒，模式：%s",
            source_text,
            poll_interval,
            mode_text,
        )
        self._set_status(
            f"正在读取 {len(sources)} 个带单来源…（{mode_text}，轮询间隔 {poll_interval} 秒）"
        )
        logging.info("开始监控：正在创建监控线程")
        self._thread = threading.Thread(
            target=self._monitor_loop,
            args=(sources, follow_ctx, telegram),
            name="latest-operations-monitor",
            daemon=True,
        )
        self._thread.start()
        logging.info("开始监控：监控线程已启动，等待首次读取来源")

    def _stop_monitor(self) -> None:
        self._stop_event.set()
        self._save_follow_state(self._active_follow_ctx)
        if hasattr(self, "monitor_chip_var"):
            self.monitor_chip_var.set(self._tr("idle"))
        self._set_status("正在停止监控…")
        logging.info("请求停止监控")

    def _notify_new_signal(
        self,
        telegram: TelegramNotifier | None,
        operation: Operation,
        action_label: str,
        follow_text: str,
    ) -> None:
        """异步推送新信号，通知失败不影响跟单主循环。"""
        if telegram is None:
            return

        def send() -> None:
            try:
                telegram.send_signal(operation, action_label, follow_text)
                logging.info(
                    "Telegram 已推送新信号（来源 %s，指纹 %s）",
                    operation.source_id,
                    operation.fingerprint[-12:],
                )
            except Exception as exc:
                logging.warning(
                    "Telegram 推送失败（来源 %s，币种 %s）：%s",
                    operation.source_id,
                    operation.symbol,
                    exc,
                )
                self._events.put(
                    {
                        "type": "warning",
                        "text": f"Telegram 推送失败（{operation.symbol}）：{exc}",
                    }
                )

        threading.Thread(
            target=send,
            name="telegram-signal-notifier",
            daemon=True,
        ).start()

    def _process_new_operations(
        self,
        new_operations: list[Operation],
        labels: dict[str, str],
        follow_ctx: dict[str, Any] | None,
        telegram: TelegramNotifier | None,
    ) -> None:
        """处理已经越过本次启动边界的新信号并发送通知。

        启动首轮或某个来源首次成功读取可能晚于点击时间；调用方会把这段时间
        内出现的记录单独传入，避免临时接口失败把真实新信号误当成历史基线。
        """
        self._ensure_signal_history_state()
        if not new_operations:
            return
        logging.info(
            "发现 %d 条新操作记录（%d 个来源）",
            len(new_operations),
            len({operation.source_id for operation in new_operations}),
        )
        for operation in sorted(
            new_operations,
            key=lambda item: (
                item.order_time,
                item.order_update_time,
                item.fingerprint,
            ),
        ):
            if self._stop_event.is_set():
                break
            if follow_ctx:
                # A one-way lead portfolio reports positionSide=BOTH.  Resolve
                # that row against this source's tracked lead position before
                # classifying it; otherwise the planner would correctly refuse
                # to send a Hedge-Mode order with an unknown direction.
                operation = self._resolve_one_way_operation(operation, follow_ctx)
                action_label = self._classify_new_signal(operation, follow_ctx)
                labels[operation.fingerprint] = action_label
                logging.info(
                    "新记录（来源 %s）：%s %s %s 数量 %s 均价 %s",
                    operation.source_id,
                    operation.timestamp_text,
                    operation.symbol,
                    action_label,
                    format_number(operation.executed_qty),
                    format_number(operation.avg_price),
                )
                if action_label in {"减仓", "全部平仓"}:
                    cancelled = self._cancel_pending_entries_for_close(
                        operation, follow_ctx
                    )
                    for pending in cancelled:
                        cancelled_text = f"已取消等待回调：带单者已{action_label}"
                        logging.info(
                            "取消等待回调 %s %s：%s",
                            pending.operation.symbol,
                            pending.action_label,
                            cancelled_text,
                        )
                        with self._signal_history_lock:
                            self._follow_results[pending.operation.fingerprint] = (
                                cancelled_text
                            )
                        self._events.put(
                            {
                                "type": "follow_result",
                                "fingerprint": pending.operation.fingerprint,
                                "text": cancelled_text,
                            }
                        )
                text = self._try_follow(operation, action_label, follow_ctx)
                logging.info(
                    "跟单（来源 %s）%s %s：%s",
                    operation.source_id,
                    operation.symbol,
                    action_label,
                    text,
                )
                self._events.put(
                    {
                        "type": "follow_result",
                        "fingerprint": operation.fingerprint,
                        "text": text,
                    }
                )
                self._events.put(
                    {
                        "type": "status",
                        "text": f"来源 {operation.source_id} · {operation.symbol} {action_label}：{text}",
                    }
                )
                # 先在监控线程记录并保存信号，再异步交给 Tk 刷新列表；即使
                # 用户在事件队列尚未排空前关闭窗口，最新信号也不会丢失。
                display_operation = self._operation_with_signal_metrics(
                    operation, follow_ctx
                )
                self._merge_signal_history(
                    [display_operation], {operation.fingerprint: action_label}
                )
                with self._signal_history_lock:
                    self._follow_results[operation.fingerprint] = text
                self._notify_new_signal(telegram, operation, action_label, text)
            else:
                # Even without a trading context, keep one-way lead signals
                # useful for the signal list and Telegram direction. The
                # display classifier has already inferred whether the row is
                # opening or closing, so it is safe to map BUY/SELL to a side.
                operation = self._resolve_one_way_operation_for_label(
                    operation, labels.get(operation.fingerprint, "")
                )
                if operation.is_opening:
                    action_label = "开仓信号（仅监控）"
                elif operation.is_closing:
                    action_label = "平仓信号（仅监控）"
                else:
                    action_label = "信号不明（仅监控）"
                labels[operation.fingerprint] = action_label
                display_operation = self._operation_with_signal_metrics(
                    operation, follow_ctx
                )
                self._merge_signal_history(
                    [display_operation], {operation.fingerprint: action_label}
                )
                self._notify_new_signal(
                    telegram,
                    operation,
                    action_label,
                    "当前仅监控，未执行跟单",
                )

    def _monitor_loop(
        self,
        sources: list[LeadSource],
        follow_ctx: dict[str, Any] | None,
        telegram: TelegramNotifier | None = None,
    ) -> None:
        """按来源顺序轮询，并独立每 3 秒检测等待回调的最新价。"""
        source_operations: dict[str, list[Operation]] = {}
        baseline_ready: set[str] = set()
        poll_interval = POLL_SECONDS * len(sources)
        trader: BinanceFuturesTrader | None = None
        trader_time_sync_ok = False
        try:
            if follow_ctx:
                try:
                    trader = follow_ctx["trader"]
                    # 首次启动即用 Binance 服务端时间校准签名，并尝试同步
                    # Windows 系统时钟；服务端时间本身校准失败时安全降级为仅监控。
                    sync_server_time = getattr(trader, "sync_server_time", None)
                    if callable(sync_server_time):
                        trader_time_sync_ok = bool(
                            sync_server_time(adjust_system_clock=True)
                        )
                        if not trader_time_sync_ok:
                            raise BinanceApiError(
                                "Binance 服务端时间校准失败，已禁用自动跟单"
                            )
                    else:
                        # 仅兼容旧的测试/嵌入调用方；真实 trader 一定提供该方法。
                        trader_time_sync_ok = True
                        logging.warning(
                            "交易客户端未提供服务端时间校准方法，继续仅按调用方时间运行"
                        )
                    set_offset = getattr(self._client, "set_server_time_offset", None)
                    if callable(set_offset):
                        set_offset(getattr(trader, "server_time_offset_ms", 0))
                    trader.ensure_hedge_mode()
                except Exception as exc:
                    logging.error("自动跟单前置校验失败，已降级为仅监控：%s", exc)
                    self._events.put(
                        {
                            "type": "warning",
                            "text": f"自动跟单未启用：{exc}。当前仅监控，不会下单。",
                        }
                    )
                    # 监控线程降级后清除活动跟单上下文，避免 GUI 仍把后续
                    # 参数修改误报为“已热更新”或停止时覆盖旧的受管状态。
                    self._active_follow_ctx = None
                    follow_ctx = None
                    trader = None

            # 即使自动跟单前置校验失败，公开历史查询也要用 Binance 时间窗口；
            # 否则本机时钟偏移可能让 start/endTime 落在错误日期而返回空列表。
            if not trader_time_sync_ok:
                sync_public_time = getattr(self._client, "sync_server_time", None)
                if callable(sync_public_time):
                    sync_public_time()

            # 用 Binance 时间偏移记录本次启动边界。首轮读取若因网络/限频
            # 延后，边界之后创建的记录仍必须作为新信号处理，不能被误记为历史。
            # 只比较 orderTime，不比较 orderUpdateTime；后者可能因接口补写
            # 成交/盈亏字段而晚于启动，但那不是用户在启动后新收到的信号。
            monitor_start_time_ms = int(
                time.time() * 1000
                + int(getattr(self._client, "server_time_offset_ms", 0) or 0)
            )
            startup_new_operations: list[Operation] = []

            # 首次成功读取的每个来源只建立自己的历史基线；开仓/补仓不回放，
            # 已恢复仓位对应的停机期间减仓/平仓稍后单独接管。
            for source_index, source in enumerate(sources):
                # 多来源首轮也遵守“每个来源 3 秒”的节奏；连续命中公开
                # 接口会触发 Binance 的临时 busy 响应，导致看起来像没有历史。
                if source_index and self._stop_event.wait(POLL_SECONDS):
                    break
                try:
                    source_rows = self._fetch_source_operations(source)
                except Exception as exc:
                    logging.warning("首次读取带单来源 %s 失败：%s", source.portfolio_id, exc)
                    self._events.put(
                        {
                            "type": "warning",
                            "text": f"首次读取带单来源 {source.portfolio_id} 失败，将重试：{exc}",
                        }
                    )
                    continue
                source_operations[source.portfolio_id] = source_rows
                baseline_ready.add(source.portfolio_id)
                for operation in source_rows:
                    already_seen = self._remember_operation(operation)
                    if (
                        not already_seen
                        and operation.order_time > monitor_start_time_ms
                    ):
                        startup_new_operations.append(operation)

            operations = self._combine_source_operations(source_operations, sources)
            labels = classify_operations(operations)
            logging.info(
                "已加载 %d/%d 个带单来源、%d 条已有记录作为基线（不开仓/补仓回放）",
                len(source_operations),
                len(sources),
                len(operations),
            )
            if follow_ctx:
                self._restore_follow_state(sources, follow_ctx, operations)
                recovery_results = self._recover_baseline_closes(
                    operations, follow_ctx
                )
                trailing_recovery_events = self._reconcile_trailing_orders(follow_ctx)
                pnl_recovery_results = self._reconcile_follow_pnl_orders(follow_ctx)
                with self._runtime_settings_lock:
                    initialized_trailing_revision = int(
                        follow_ctx.get("trailing_refresh_revision") or 0
                    )
                self._initialize_trailing_protections(follow_ctx)
                with self._runtime_settings_lock:
                    follow_ctx["trailing_refresh_applied_revision"] = max(
                        int(
                            follow_ctx.get("trailing_refresh_applied_revision")
                            or 0
                        ),
                        initialized_trailing_revision,
                    )
            else:
                recovery_results = []
                trailing_recovery_events = []
                pnl_recovery_results = []
            recovered_fingerprints = {
                operation.fingerprint for operation, _text in recovery_results
            }
            if recovery_results:
                with self._signal_history_lock:
                    for recovered_operation, recovered_text in recovery_results:
                        self._follow_results[recovered_operation.fingerprint] = (
                            f"重启接管：{recovered_text}"
                        )
                self._save_signal_history()
            if recovered_fingerprints:
                startup_new_operations = [
                    operation
                    for operation in startup_new_operations
                    if operation.fingerprint not in recovered_fingerprints
                ]
            startup_new_ids = [
                operation.fingerprint for operation in startup_new_operations
            ]
            self._refresh_margins(sources, follow_ctx)
            labels = classify_operations(operations)
            # 首轮请求可能跨过启动边界；这些记录要立即按新信号处理，
            # 但仍先完成状态恢复，避免把历史仓位与本次新信号混淆。
            if startup_new_operations:
                self._process_new_operations(
                    startup_new_operations, labels, follow_ctx, telegram
                )
                self._save_signal_history()
                if follow_ctx:
                    self._save_follow_state(follow_ctx)
            self._events.put(
                {
                    "type": "operations",
                    "operations": operations,
                    "new_ids": startup_new_ids,
                    "labels": labels,
                }
            )
            for operation, text in recovery_results:
                self._events.put(
                    {
                        "type": "follow_result",
                        "fingerprint": operation.fingerprint,
                        "text": f"重启接管：{text}",
                    }
                )
            for position_key, text in trailing_recovery_events:
                logging.info("启动恢复移动止盈状态（%s）：%s", position_key, text)
                self._events.put(
                    {
                        "type": "status",
                        "text": f"移动止盈恢复 · {position_key}：{text}",
                    }
                )
                # trailing_recovery_events 只返回仓位键和状态文本，不能复用
                # 上一个 recovery_results 循环中的 operation（该循环可能为空）。
                try:
                    recovered_source, recovered_symbol, _recovered_direction = str(
                        position_key
                    ).split("|", 2)
                except ValueError:
                    recovered_source = str(position_key)
                    recovered_symbol = ""
                recovery_label = (
                    f"来源 {recovered_source}"
                    + (f" · {recovered_symbol}" if recovered_symbol else "")
                )
                self._events.put(
                    {
                        "type": "status",
                        "text": f"重启接管 · {recovery_label}：{text}",
                    }
                )
            self._events.put(
                {
                    "type": "status",
                    "text": (
                        f"监控中：已加载 {len(source_operations)}/{len(sources)} 个来源、{len(operations)} 条记录，"
                        f"轮询间隔 {poll_interval} 秒"
                        + (
                            f"，已恢复 {len(follow_ctx.get('recovered_position_keys') or set())} 个受管仓位"
                            if follow_ctx
                            else ""
                        )
                        + "，等待新操作…"
                    ),
                }
            )

            # 来源轮询和等待回调使用两个独立的时间表；来源数增多只会
            # 拉长来源数据轮询，不会把回调价格检查拖成 4/6 秒甚至更久。
            schedule_now = time.monotonic()
            next_poll_at = schedule_now + poll_interval
            next_callback_at = schedule_now + CALLBACK_PRICE_CHECK_SECONDS
            next_server_time_sync_at = schedule_now + SERVER_TIME_SYNC_INTERVAL_SECONDS
            while not self._stop_event.is_set():
                now = time.monotonic()
                next_due = min(
                    next_poll_at, next_callback_at, next_server_time_sync_at
                )
                wait_seconds = max(0.05, next_due - now)
                if self._stop_event.wait(wait_seconds):
                    break

                now = time.monotonic()
                poll_due = now >= next_poll_at
                callback_due = now >= next_callback_at
                time_sync_due = now >= next_server_time_sync_at
                if not poll_due and not callback_due and not time_sync_due:
                    continue

                if follow_ctx:
                    self._process_runtime_settings_updates(sources, follow_ctx)

                new_operations: list[Operation] = []
                if poll_due:
                    while next_poll_at <= now:
                        next_poll_at += poll_interval
                    for source_index, source in enumerate(sources):
                        # 让来源请求间隔至少 3 秒，且停止监控时可立即退出等待。
                        if source_index and self._stop_event.wait(POLL_SECONDS):
                            break
                        # 多来源的一轮可能较长；在每个来源之间也消费热更新，
                        # 让移动止盈撤单重建和新阈值不必等完整轮询结束。
                        if follow_ctx:
                            self._process_runtime_settings_updates(
                                sources, follow_ctx
                            )
                        try:
                            source_rows = self._fetch_source_operations(source)
                        except Exception as exc:
                            logging.warning(
                                "读取带单来源 %s 失败，将重试：%s",
                                source.portfolio_id,
                                exc,
                            )
                            self._events.put(
                                {
                                    "type": "warning",
                                    "text": f"读取带单来源 {source.portfolio_id} 失败，将重试：{exc}",
                                }
                            )
                            continue
                        source_operations[source.portfolio_id] = source_rows
                        if source.portfolio_id not in baseline_ready:
                            # 某来源首轮读取失败后，首次成功读取仍需建立历史基线；
                            # 但启动边界之后产生的记录必须立即作为新信号处理，
                            # 不能因网络失败而被整页静默丢弃。
                            baseline_ready.add(source.portfolio_id)
                            for operation in source_rows:
                                already_seen = self._remember_operation(operation)
                                if (
                                    not already_seen
                                    and operation.order_time > monitor_start_time_ms
                                ):
                                    new_operations.append(operation)
                            continue
                        # 先在本来源内逐条记入去重集合，再收集新记录；除指纹
                        # 去重外还必须通过本次启动时间边界。公开接口若把启动前
                        # 的旧订单更新了 totalPnl/数量等字段，会产生新指纹，但
                        # 不能因此被误当成启动后的开仓/补仓信号。
                        new_source_operations: list[Operation] = []
                        for operation in source_rows:
                            if (
                                not self._remember_operation(operation)
                                and operation.order_time > monitor_start_time_ms
                            ):
                                new_source_operations.append(operation)
                        new_operations.extend(new_source_operations)

                    operations = self._combine_source_operations(source_operations, sources)
                    self._refresh_margins(sources, follow_ctx)
                    labels = classify_operations(operations)

                # 新信号处理与来源轮询解耦：首轮失败后首次成功读取的记录也会
                # 走同一套跟单/Telegram 流程，避免基线分支提前 continue 后丢信号。
                if new_operations:
                    self._process_new_operations(
                        new_operations, labels, follow_ctx, telegram
                    )
                    self._save_signal_history()
                    if follow_ctx:
                        self._save_follow_state(follow_ctx)

                # 来源请求可能耗时，刚完成一轮后重新判断回调时间，避免
                # 因请求耗时把本该每 3 秒执行的检测再延后一轮。
                after_poll = time.monotonic()
                if after_poll >= next_callback_at:
                    callback_due = True
                if after_poll >= next_server_time_sync_at:
                    time_sync_due = True

                if time_sync_due:
                    while next_server_time_sync_at <= after_poll:
                        next_server_time_sync_at += SERVER_TIME_SYNC_INTERVAL_SECONDS
                    if trader is not None:
                        sync_ok = trader.sync_server_time(adjust_system_clock=True)
                        set_offset = getattr(self._client, "set_server_time_offset", None)
                        if callable(set_offset):
                            set_offset(getattr(trader, "server_time_offset_ms", 0))
                        system_ok = getattr(trader, "_last_system_time_sync_ok", None)
                        if sync_ok and system_ok:
                            sync_text = (
                                "已通过 Binance 服务端时间校准签名，并同步 Windows 系统时钟"
                                f"（北京时间 {format_timestamp(trader._last_server_time_ms)}）"
                            )
                        elif sync_ok:
                            sync_text = (
                                "已通过 Binance 服务端时间校准签名；Windows 系统时钟同步失败，"
                                "请确认程序以管理员权限运行"
                            )
                        else:
                            sync_text = "Binance 服务端时间校准失败，继续使用上一次签名偏移"
                    else:
                        sync_ok = self._client.sync_server_time()
                        sync_text = (
                            "已校准公开历史查询的 Binance 时间窗口"
                            if sync_ok
                            else "公开历史查询时间校准失败，继续使用上一次偏移"
                        )
                    logging.info(sync_text)
                    self._events.put({"type": "status", "text": sync_text})
                pending_results: list[tuple[PendingEntry, str]] = []
                trailing_events: list[tuple[str, str]] = []
                reentry_results: list[tuple[str, str]] = []
                pnl_results: list[tuple[str, Decimal]] = []

                # 账户保证金率即使在来源轮询间隔较长时也要每分钟复查。
                # 仅刷新账户快照时复用已缓存的带单者保证金，避免额外请求公开接口。
                margin_due = False
                if follow_ctx:
                    last_checked = follow_ctx.get("margin_last_checked_at")
                    try:
                        margin_due = (
                            last_checked is None
                            or after_poll - float(last_checked)
                            >= MARGIN_CHECK_INTERVAL_SECONDS
                        )
                    except (TypeError, ValueError):
                        margin_due = True
                    if margin_due and not poll_due:
                        self._refresh_margins(
                            sources, follow_ctx, refresh_leader=False
                        )

                if callback_due:
                    while next_callback_at <= after_poll:
                        next_callback_at += CALLBACK_PRICE_CHECK_SECONDS
                    if follow_ctx:
                        trailing_events = self._reconcile_trailing_orders(follow_ctx)
                        pending_results = self._process_pending_entries(follow_ctx)
                        reentry_results = self._process_trailing_reentries(follow_ctx)
                        pnl_results = self._reconcile_follow_pnl_orders(follow_ctx)
                        if pending_results:
                            with self._signal_history_lock:
                                for pending, pending_text in pending_results:
                                    self._follow_results[
                                        pending.operation.fingerprint
                                    ] = pending_text
                            self._save_signal_history()
                        if (
                            pending_results
                            or trailing_events
                            or reentry_results
                            or pnl_results
                        ):
                            self._save_follow_state(follow_ctx)
                        for position_key, text in trailing_events:
                            logging.info(
                                "移动止盈状态（%s）：%s", position_key, text
                            )
                            self._events.put(
                                {
                                    "type": "status",
                                    "text": f"移动止盈 · {position_key}：{text}",
                                }
                            )
                        for pending, text in pending_results:
                            logging.info(
                                "回调触发（来源 %s）%s %s：%s",
                                pending.operation.source_id,
                                pending.operation.symbol,
                                pending.action_label,
                                text,
                            )
                            self._events.put(
                                {
                                    "type": "follow_result",
                                    "fingerprint": pending.operation.fingerprint,
                                    "text": text,
                                }
                            )
                            self._events.put(
                                {
                                    "type": "status",
                                    "text": f"来源 {pending.operation.source_id} · {pending.operation.symbol} {pending.action_label}：{text}",
                                }
                            )
                        for position_key, text in reentry_results:
                            logging.info(
                                "移动止盈后自动重开（%s）：%s", position_key, text
                            )
                            self._events.put(
                                {
                                    "type": "status",
                                    "text": f"移动止盈重开 · {position_key}：{text}",
                                }
                            )

                if (
                    poll_due
                    or pending_results
                    or trailing_events
                    or reentry_results
                    or pnl_results
                ):
                    self._events.put(
                        {
                            "type": "operations",
                            "operations": operations,
                            "new_ids": [
                                operation.fingerprint for operation in new_operations
                            ],
                            "labels": labels,
                        }
                    )
                if poll_due:
                    if new_operations:
                        self._events.put(
                            {
                                "type": "status",
                                "text": (
                                    f"发现 {len(new_operations)} 条新操作记录（{len(sources)} 个来源），列表已更新。"
                                ),
                                "new_count": len(new_operations),
                            }
                        )
                    elif pending_results:
                        self._events.put(
                            {
                                "type": "status",
                                "text": f"{len(pending_results)} 条等待回调信号已触发，列表已更新。",
                            }
                        )
                    elif reentry_results:
                        self._events.put(
                            {
                                "type": "status",
                                "text": f"{len(reentry_results)} 个移动止盈后重开状态已更新，列表已更新。",
                            }
                        )
                    elif trailing_events:
                        self._events.put(
                            {
                                "type": "status",
                                "text": f"{len(trailing_events)} 个移动止盈状态已更新，列表已更新。",
                            }
                        )
                    else:
                        self._events.put(
                            {
                                "type": "status",
                                "text": f"监控中：暂无新操作记录（{len(sources)} 个来源，{poll_interval} 秒一轮）。",
                            }
                        )
                elif pending_results:
                    self._events.put(
                        {
                            "type": "status",
                            "text": f"{len(pending_results)} 条等待回调信号已触发，列表已更新。",
                        }
                    )
                elif reentry_results:
                    self._events.put(
                        {
                            "type": "status",
                            "text": f"{len(reentry_results)} 个移动止盈后重开状态已更新。",
                        }
                    )
                elif trailing_events:
                    self._events.put(
                        {
                            "type": "status",
                            "text": f"{len(trailing_events)} 个移动止盈状态已更新。",
                        }
                    )
        except Exception as exc:
            logging.error("启动监控失败：%s", exc)
            self._events.put({"type": "error", "text": f"启动监控失败：{exc}"})
        finally:
            self._save_follow_state(follow_ctx)
            logging.info("监控循环结束")
            self._events.put({"type": "stopped"})

    def _refresh_margins(
        self,
        sources: list[LeadSource],
        follow_ctx: dict[str, Any] | None,
        refresh_leader: bool = True,
    ) -> None:
        """读取来源保证金并更新比例；我的账户保证金率每分钟复查一次。

        实际提交比例开/补仓前还会调用 ``_refresh_ratio_before_open`` 强制
        刷新一次账户快照，保证订单金额使用下单瞬间的最新保证金余额。
        """
        with self._runtime_settings_lock:
            fixed_amount_mode = bool(
                follow_ctx
                and str(follow_ctx.get("open_amount_mode") or "").strip().lower()
                == "fixed"
            )
            configured_multiplier = _decimal(
                (follow_ctx or {}).get("ratio_multiplier")
                or DEFAULT_RATIO_MULTIPLIER
            )
            configured_margin_threshold = _decimal(
                (follow_ctx or {}).get("margin_threshold_pct") or "18"
            )
        leader_margins: dict[str, Decimal] = dict(
            getattr(self, "_leader_margin_cache", {})
        )
        leader_margin_retry_at: dict[str, float] = {}
        if follow_ctx:
            cached_leader_margins = follow_ctx.get("leader_margins")
            if isinstance(cached_leader_margins, dict):
                for portfolio_id, value in cached_leader_margins.items():
                    margin = _decimal(value)
                    if margin.is_finite() and margin > 0:
                        leader_margins[str(portfolio_id)] = margin
            cached_retry_at = follow_ctx.get("leader_margin_retry_at")
            if isinstance(cached_retry_at, dict):
                leader_margin_retry_at = cached_retry_at
            else:
                follow_ctx["leader_margin_retry_at"] = leader_margin_retry_at
        if fixed_amount_mode:
            # 固定名义价值模式不使用带单者保证金/跟单比例，避免无意义的
            # 公开详情请求触发限频；已有比例数据仍保留，便于运行中切回
            # 比例模式时立即按最新余额重新计算。
            pass
        elif refresh_leader:
            # 只补读尚未成功的来源。公开详情仍然缓存，避免多来源在短
            # 轮询中连续命中同一接口的限频保护；我方账户余额则在每笔
            # 比例开/补仓提交前强制刷新。
            now_mono = time.monotonic()
            missing_sources: list[LeadSource] = []
            for source in sources:
                portfolio_id = source.portfolio_id
                if portfolio_id in leader_margins:
                    # 成功读取后清掉旧的退避时间；切回比例模式即可立即使用缓存。
                    leader_margin_retry_at.pop(portfolio_id, None)
                    continue
                retry_raw = leader_margin_retry_at.get(portfolio_id, 0.0)
                try:
                    retry_at = float(retry_raw or 0.0)
                except (TypeError, ValueError):
                    retry_at = 0.0
                if retry_at <= now_mono:
                    missing_sources.append(source)
            for source_index, source in enumerate(missing_sources):
                if source_index and self._stop_event.wait(POLL_SECONDS):
                    break
                try:
                    leader_margins[source.portfolio_id] = self._fetch_leader_margin_with_retry(
                        source
                    )
                    leader_margin_retry_at.pop(source.portfolio_id, None)
                except Exception as exc:
                    # 异常来源最多每分钟重试一次，避免多来源轮询时每 3/6/9 秒
                    # 重复打公开接口；成功读取后会立即清除该退避时间。
                    leader_margin_retry_at[source.portfolio_id] = (
                        time.monotonic() + MARGIN_CHECK_INTERVAL_SECONDS
                    )
                    logging.warning("读取带单来源 %s 保证金失败：%s", source.portfolio_id, exc)
            self._leader_margin_cache = dict(leader_margins)
        elif follow_ctx:
            self._leader_margin_cache = dict(leader_margins)

        mine: Decimal | None = None
        base_ratios: dict[str, Decimal] = {}
        ratios: dict[str, Decimal] = {}
        if follow_ctx:
            base_ratios = follow_ctx.setdefault("base_ratios", {})
            ratios = follow_ctx.setdefault("ratios", {})
            cached_mine = follow_ctx.get("margin_latest_total_margin_balance")
            if cached_mine is not None:
                mine = _decimal(cached_mine)

            now = time.monotonic()
            last_checked = follow_ctx.get("margin_last_checked_at")
            try:
                elapsed = now - float(last_checked) if last_checked is not None else None
            except (TypeError, ValueError):
                elapsed = None
            should_check = (
                elapsed is None or elapsed >= MARGIN_CHECK_INTERVAL_SECONDS
            )
            if should_check:
                # 无论成功或失败都从本次开始计时，保证失败时也按每分钟重试，
                # 而不是在每个 3/6/9 秒轮询中反复请求签名账户接口。
                follow_ctx["margin_last_checked_at"] = now
                checked_mine: Decimal | None = None
                checked_maint: Decimal | None = None
                check_error: str | None = None
                try:
                    trader = follow_ctx["trader"]
                    fetch_snapshot = getattr(trader, "fetch_margin_snapshot", None)
                    if callable(fetch_snapshot):
                        snapshot = fetch_snapshot()
                        if not isinstance(snapshot, dict):
                            raise BinanceApiError("账户保证金快照格式异常")
                        raw_snapshot_mine = snapshot.get("total_margin_balance")
                        raw_snapshot_maint = snapshot.get("total_maint_margin")
                        checked_mine = _decimal(raw_snapshot_mine)
                        checked_maint = (
                            _decimal(raw_snapshot_maint)
                            if raw_snapshot_maint is not None
                            else None
                        )
                    else:
                        # 兼容旧的测试/调用上下文；只有 totalMarginBalance 时仍可
                        # 保留账户余额，但无法得出保证金率，故安全禁止新开仓。
                        checked_mine = _decimal(trader.fetch_total_margin_balance())
                    if (
                        not checked_mine.is_finite()
                        or checked_mine <= 0
                        or (
                            checked_maint is not None
                            and not checked_maint.is_finite()
                        )
                    ):
                        raise BinanceApiError("账户 totalMarginBalance 无效")
                except Exception as exc:
                    check_error = str(exc)
                    logging.warning("读取我的保证金率失败：%s", exc)
                else:
                    mine = checked_mine
                    follow_ctx["margin_latest_total_margin_balance"] = checked_mine
                    follow_ctx["margin_latest_maint_margin"] = checked_maint
                    if checked_maint is None:
                        check_error = (
                            "账户接口未返回 totalMaintMargin，暂不允许开仓/补仓"
                        )
                    else:
                        maint = max(checked_maint, Decimal("0"))
                        margin_ratio_pct = maint * Decimal("100") / checked_mine
                        threshold_pct = configured_margin_threshold
                        if not threshold_pct.is_finite() or threshold_pct <= 0:
                            check_error = "保证金率阈值无效"
                        else:
                            follow_ctx["margin_ratio_pct"] = margin_ratio_pct
                            follow_ctx["margin_guard_ready"] = True
                            follow_ctx["margin_open_blocked"] = (
                                margin_ratio_pct >= threshold_pct
                            )
                            follow_ctx["margin_check_error"] = None
                            logging.info(
                                "账户保证金率：%s%%（阈值 %s%%），%s开仓/补仓",
                                format_number(margin_ratio_pct, 8),
                                format_number(threshold_pct, 8),
                                "暂停" if follow_ctx["margin_open_blocked"] else "允许",
                            )
                if check_error:
                    follow_ctx["margin_guard_ready"] = False
                    follow_ctx["margin_open_blocked"] = True
                    follow_ctx["margin_check_error"] = check_error
                if checked_mine is not None:
                    # 即使保证金率字段缺失，也保留余额供下次有效检查使用。
                    mine = checked_mine

            if (
                not fixed_amount_mode
                and mine is not None
                and mine.is_finite()
                and mine > 0
            ):
                multiplier = configured_multiplier
                for source in sources:
                    leader = leader_margins.get(source.portfolio_id)
                    if (
                        leader is not None
                        and leader.is_finite()
                        and leader > 0
                    ):
                        base_ratio = mine / leader
                        effective_ratio = base_ratio * multiplier
                        if base_ratio > 0 and multiplier > 0 and effective_ratio > 0:
                            previous_base = _decimal(base_ratios.get(source.portfolio_id))
                            base_ratios[source.portfolio_id] = base_ratio
                            ratios[source.portfolio_id] = effective_ratio
                            if (
                                not previous_base.is_finite()
                                or previous_base <= 0
                                or previous_base != base_ratio
                            ):
                                logging.info(
                                    "来源 %s 的跟单比例已更新：基础 %s × %s = 有效 %s",
                                    source.portfolio_id,
                                    format_number(base_ratio, 12),
                                    format_number(multiplier, 8),
                                    format_number(effective_ratio, 12),
                                )
            # 保留单来源旧字段，兼容既有测试上下文和日志读取逻辑。
            if len(sources) == 1:
                follow_ctx["ratio"] = ratios.get(sources[0].portfolio_id)
            follow_ctx["leader_margins"] = dict(leader_margins)

        event = {
            "type": "margins",
            "leader_margins": leader_margins,
            "mine": mine,
            "base_ratios": dict(base_ratios),
            "ratios": dict(ratios),
            "source_count": len(sources),
            "open_amount_mode": (
                "fixed" if fixed_amount_mode else "ratio"
            ),
        }
        if follow_ctx:
            event.update(
                {
                    "fixed_open_notional": follow_ctx.get("fixed_open_notional"),
                    "ratio_multiplier": configured_multiplier,
                    "margin_threshold_pct": configured_margin_threshold,
                    "margin_ratio_pct": follow_ctx.get("margin_ratio_pct"),
                    "margin_open_blocked": bool(
                        follow_ctx.get("margin_open_blocked", True)
                    ),
                    "margin_guard_ready": bool(
                        follow_ctx.get("margin_guard_ready", False)
                    ),
                    "margin_check_error": follow_ctx.get("margin_check_error"),
                }
            )
        self._events.put(event)

    def _refresh_ratio_before_open(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> str | None:
        """比例模式实际下单前强制刷新我方保证金并重算来源比例。

        ``_refresh_margins`` 为了降低请求频率每分钟读取一次账户快照，
        但比例开/补仓的金额必须以订单提交前的最新余额为准。此方法只
        在比例模式的开仓路径调用；固定金额模式不会触发额外账户请求。
        返回非空文本表示本次不能安全开仓，调用方应按新信号/等待项
        的状态机分别处理，绝不使用旧比例盲目下单。
        """
        trader = follow_ctx.get("trader")
        fetch_snapshot = getattr(trader, "fetch_margin_snapshot", None)
        checked_mine: Decimal | None = None
        checked_maint: Decimal | None = None
        check_error: str | None = None
        try:
            if callable(fetch_snapshot):
                snapshot = fetch_snapshot()
                if not isinstance(snapshot, dict):
                    raise BinanceApiError("账户保证金快照格式异常")
                checked_mine = _decimal(snapshot.get("total_margin_balance"))
                raw_maint = snapshot.get("total_maint_margin")
                checked_maint = _decimal(raw_maint) if raw_maint is not None else None
            else:
                fetch_balance = getattr(trader, "fetch_total_margin_balance", None)
                if not callable(fetch_balance):
                    raise BinanceApiError("交易客户端不支持账户保证金查询")
                checked_mine = _decimal(fetch_balance())
            if (
                checked_mine is None
                or not checked_mine.is_finite()
                or checked_mine <= 0
                or (checked_maint is not None and not checked_maint.is_finite())
            ):
                raise BinanceApiError("账户 totalMarginBalance 无效")
        except Exception as exc:
            check_error = str(exc)
            logging.warning(
                "比例开仓前读取我的保证金失败（来源 %s，币种 %s）：%s",
                operation.source_id,
                operation.symbol,
                exc,
            )

        now = time.monotonic()
        if check_error or checked_mine is None:
            with self._runtime_settings_lock:
                follow_ctx["margin_last_checked_at"] = now
                follow_ctx["margin_guard_ready"] = False
                follow_ctx["margin_open_blocked"] = True
                follow_ctx["margin_check_error"] = check_error or "账户保证金无效"
            self._publish_ratio_margin_event(follow_ctx)
            return f"开仓前保证金读取失败：{check_error or '账户保证金无效'}"

        with self._runtime_settings_lock:
            threshold = _decimal(
                follow_ctx.get("margin_threshold_pct") or "18"
            )
            multiplier = _decimal(
                follow_ctx.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            )
            follow_ctx["margin_last_checked_at"] = now
            follow_ctx["margin_latest_total_margin_balance"] = checked_mine
            follow_ctx["margin_latest_maint_margin"] = checked_maint

        if checked_maint is None:
            check_error = "账户接口未返回 totalMaintMargin，暂不允许开仓/补仓"
            with self._runtime_settings_lock:
                follow_ctx["margin_guard_ready"] = False
                follow_ctx["margin_open_blocked"] = True
                follow_ctx["margin_check_error"] = check_error
            self._publish_ratio_margin_event(follow_ctx)
            return check_error
        if not threshold.is_finite() or threshold <= 0:
            check_error = "保证金率阈值无效"
            with self._runtime_settings_lock:
                follow_ctx["margin_guard_ready"] = False
                follow_ctx["margin_open_blocked"] = True
                follow_ctx["margin_check_error"] = check_error
            self._publish_ratio_margin_event(follow_ctx)
            return check_error

        maint = max(checked_maint, Decimal("0"))
        margin_ratio_pct = maint * Decimal("100") / checked_mine
        margin_blocked = margin_ratio_pct >= threshold
        with self._runtime_settings_lock:
            follow_ctx["margin_ratio_pct"] = margin_ratio_pct
            follow_ctx["margin_guard_ready"] = True
            follow_ctx["margin_open_blocked"] = margin_blocked
            follow_ctx["margin_check_error"] = None

        leader_margins = follow_ctx.setdefault("leader_margins", {})
        if not isinstance(leader_margins, dict):
            leader_margins = {}
            follow_ctx["leader_margins"] = leader_margins
        source_id = str(operation.source_id or "").strip()
        leader = _decimal(leader_margins.get(source_id))
        if not leader.is_finite() or leader <= 0:
            cached = self.__dict__.get("_leader_margin_cache", {})
            if isinstance(cached, dict):
                leader = _decimal(cached.get(source_id))
                if leader.is_finite() and leader > 0:
                    leader_margins[source_id] = leader
        if (
            (not leader.is_finite() or leader <= 0)
            and not source_id
            and len(leader_margins) == 1
        ):
            source_id, leader = next(iter(leader_margins.items()))
            leader = _decimal(leader)
        if not leader.is_finite() or leader <= 0:
            self._publish_ratio_margin_event(follow_ctx)
            return "等待带单者保证金读取完成，暂不能计算跟单比例"
        if not multiplier.is_finite() or multiplier <= 0:
            self._publish_ratio_margin_event(follow_ctx)
            return "比例倍数无效，暂不允许开仓/补仓"

        base_ratio = checked_mine / leader
        effective_ratio = base_ratio * multiplier
        if (
            not base_ratio.is_finite()
            or base_ratio <= 0
            or not effective_ratio.is_finite()
            or effective_ratio <= 0
        ):
            self._publish_ratio_margin_event(follow_ctx)
            return "最新保证金无法计算有效跟单比例"
        base_ratios = follow_ctx.setdefault("base_ratios", {})
        ratios = follow_ctx.setdefault("ratios", {})
        base_ratios[source_id] = base_ratio
        ratios[source_id] = effective_ratio
        if int(follow_ctx.get("source_count") or 1) <= 1:
            follow_ctx["ratio"] = effective_ratio
        self._publish_ratio_margin_event(follow_ctx)
        if margin_blocked:
            return (
                f"账户保证金率 {format_number(margin_ratio_pct, 8)}%"
                f" 已达到阈值 {format_number(threshold, 8)}%"
            )
        return None

    def _publish_ratio_margin_event(self, follow_ctx: dict[str, Any]) -> None:
        """把下单前刷新的保证金状态同步到 Web/Tk 展示；测试上下文可无队列。"""
        # LatestOperationsApp 继承 Tk；对象尚未执行 Tk 初始化时，getattr
        # 缺失属性会进入 Tk.__getattr__ 并递归。直接查 __dict__ 兼容测试
        # 上下文和启动早期状态。
        events = self.__dict__.get("_events")
        if events is None or not hasattr(events, "put"):
            return
        with self._runtime_settings_lock:
            leader_margins = dict(follow_ctx.get("leader_margins") or {})
            base_ratios = dict(follow_ctx.get("base_ratios") or {})
            ratios = dict(follow_ctx.get("ratios") or {})
            amount_mode = str(
                follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
            ).strip().lower()
            event = {
                "type": "margins",
                "leader_margins": leader_margins,
                "mine": follow_ctx.get("margin_latest_total_margin_balance"),
                "base_ratios": base_ratios,
                "ratios": ratios,
                "source_count": int(follow_ctx.get("source_count") or len(leader_margins) or 1),
                "open_amount_mode": amount_mode,
                "fixed_open_notional": follow_ctx.get("fixed_open_notional"),
                "ratio_multiplier": follow_ctx.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER,
                "margin_threshold_pct": follow_ctx.get("margin_threshold_pct") or "18",
                "margin_ratio_pct": follow_ctx.get("margin_ratio_pct"),
                "margin_open_blocked": bool(follow_ctx.get("margin_open_blocked", True)),
                "margin_guard_ready": bool(follow_ctx.get("margin_guard_ready", False)),
                "margin_check_error": follow_ctx.get("margin_check_error"),
            }
        try:
            events.put(event)
        except Exception:
            logging.debug("推送下单前保证金状态到界面失败", exc_info=True)

    @staticmethod
    def _session_position_key(operation: Operation) -> str | None:
        direction = operation.position_direction
        if not direction:
            return None
        return f"{operation.source_id}|{operation.symbol}|{direction}"

    @staticmethod
    def _position_owner_key(operation: Operation) -> str | None:
        """返回不带来源的同币种+同方向会话仓位键。"""
        direction = operation.position_direction
        if not direction:
            return None
        return f"{operation.symbol}|{direction}"

    def _session_position(
        self, operation: Operation, follow_ctx: dict[str, Any], create: bool = False
    ) -> SessionPosition | None:
        key = self._session_position_key(operation)
        if not key:
            return None
        positions: dict[str, SessionPosition] = follow_ctx["session_positions"]
        position = positions.get(key)
        if position is None and create:
            position = SessionPosition()
            positions[key] = position
        return position

    def _resolve_one_way_operation(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> Operation:
        """Resolve a one-way lead row whose API ``positionSide`` is ``BOTH``.

        Lead portfolios may use Binance one-way mode even though this follower
        account deliberately trades in Hedge Mode.  In that response shape
        BUY/SELL alone is ambiguous: it opens/adds the same-side position when
        one exists, and closes the opposite-side position when that is the
        only tracked position.  With no tracked position, the requested
        startup rule treats BUY as a first LONG opening and SELL as a first
        SHORT opening.  The raw ``positionSide=BOTH`` remains in ``raw`` for
        audit; the copied Operation receives the resolved side used by the
        planner, state keys, trailing protection and Telegram text.
        """
        if operation.position_side != "BOTH" or operation.position_direction:
            return operation
        if operation.side not in {"BUY", "SELL"}:
            return operation
        source_id = str(operation.source_id or "").strip()
        symbol = _normalize_symbol(operation.symbol)
        if not source_id or not _is_valid_symbol(symbol):
            return operation

        positions = follow_ctx.get("session_positions")

        def has_leader_position(direction: str) -> bool:
            if not isinstance(positions, dict):
                return False
            candidate = positions.get(f"{source_id}|{symbol}|{direction}")
            if not isinstance(candidate, SessionPosition):
                return False
            quantity = _finite_decimal_or_none(candidate.leader_qty)
            return quantity is not None and quantity > quantity_tolerance(quantity)

        has_long = has_leader_position("LONG")
        has_short = has_leader_position("SHORT")
        if operation.side == "BUY":
            # BUY closes an existing short only when there is no same-side
            # long position to which it could be an add.
            direction = "SHORT" if has_short and not has_long else "LONG"
        else:
            # SELL closes an existing long only when there is no same-side
            # short position to which it could be an add.
            direction = "LONG" if has_long and not has_short else "SHORT"
        return replace(operation, position_side=direction)

    @staticmethod
    def _resolve_one_way_operation_for_label(
        operation: Operation, action_label: str
    ) -> Operation:
        """Resolve ``BOTH`` for display/notification when no follow context exists.

        The automatic-follow path has a session position and uses
        :meth:`_resolve_one_way_operation`. A monitoring-only run may not have a
        trader context (for example, when API credentials are unavailable), but
        its signal list and Telegram notification should still expose a useful
        LONG/SHORT direction. The already inferred business label tells whether
        BUY/SELL is an opening or closing action; unknown labels deliberately
        remain unresolved instead of guessing.
        """
        if operation.position_side != "BOTH" or operation.position_direction:
            return operation
        if operation.side not in {"BUY", "SELL"}:
            return operation
        label = str(action_label or "").strip()
        if label in {"开仓", "补仓"}:
            direction = "LONG" if operation.side == "BUY" else "SHORT"
        elif label in {
            "减仓",
            "全部平仓",
            "未跟踪仓位平仓（不跟单）",
        }:
            direction = "SHORT" if operation.side == "BUY" else "LONG"
        else:
            return operation
        return replace(operation, position_side=direction)

    def _classify_new_signal(self, operation: Operation, follow_ctx: dict[str, Any]) -> str:
        """按本次会话或重启接管的仓位状态分类新信号。

        没有可恢复状态时，首次明确的开仓型新信号总是“开仓”，首次收到的
        减仓/平仓则直接忽略；若存在恢复仓位，则只允许其后续减仓/平仓接管，
        不会用历史开仓再次下单。同一币种+同一方向一旦接受了某个来源的开仓，
        在该仓位完全平仓前只接受这个来源的后续开/补/减/平信号；其他来源的
        信号不会改变会话仓位，也不会触发跟单。单向带单来源的
        ``positionSide=BOTH`` 已在调用前根据该来源的会话仓位解析为 LONG/SHORT。
        """
        if operation.executed_qty <= 0:
            return "信号数量无效（忽略）"

        owner_key = self._position_owner_key(operation)
        source_owners: dict[str, str] = follow_ctx.setdefault("source_owners", {})
        owner = source_owners.get(owner_key) if owner_key else None
        if owner and owner != operation.source_id:
            return "其他来源已占用（忽略）"

        if operation.opening_direction:
            position = self._session_position(operation, follow_ctx)
            if position is None or position.leader_qty <= quantity_tolerance(position.leader_qty):
                return "开仓"
            return "补仓"
        if operation.closing_direction:
            position = self._session_position(operation, follow_ctx)
            if position is None or position.leader_qty <= quantity_tolerance(position.leader_qty):
                return "启动前仓位平仓（忽略）"
            if operation.executed_qty >= position.leader_qty - quantity_tolerance(position.leader_qty):
                return "全部平仓"
            return "减仓"
        return "信号不明（忽略）"

    @staticmethod
    def _margin_opening_block_reason(follow_ctx: dict[str, Any]) -> str | None:
        """返回保证金率触发时的开仓拦截原因；减仓/平仓不受此限制。"""
        if not follow_ctx.get("margin_guard_ready", False):
            detail = str(
                follow_ctx.get("margin_check_error") or "等待首次保证金率检测"
            )
            return f"保证金率风控未就绪（{detail}）"
        ratio = follow_ctx.get("margin_ratio_pct")
        threshold = _decimal(follow_ctx.get("margin_threshold_pct") or "18")
        ratio_pct = _decimal(ratio) if ratio is not None else Decimal("NaN")
        if (
            ratio is None
            or not ratio_pct.is_finite()
            or ratio_pct < 0
            or not threshold.is_finite()
            or threshold <= 0
        ):
            return f"保证金率检测失败，暂停开仓/补仓（阈值 {format_number(threshold, 8)}%）"
        if ratio_pct < threshold:
            return None
        return (
            f"保证金率 {format_number(ratio_pct, 8)}% 已达到/超过阈值 "
            f"{format_number(threshold, 8)}%，暂停开仓/补仓"
        )

    @staticmethod
    def _source_config(
        follow_ctx: dict[str, Any], source_id: str | None
    ) -> dict[str, Any] | None:
        configs = follow_ctx.get("source_configs")
        if not source_id or not isinstance(configs, dict):
            return None
        config = configs.get(str(source_id).strip())
        return config if isinstance(config, dict) else None

    @staticmethod
    def source_position_margin_shares(
        follow_ctx: dict[str, Any] | None,
    ) -> dict[str, Decimal]:
        """返回各带单来源当前受管持仓占账户保证金余额的比例。

        这里仅使用监控线程已经保存的受管数量、加权开仓价和杠杆缓存，
        不在 GUI 状态查询中发起网络请求。杠杆缓存缺失或过期时按 1 倍
        保守估算；这只影响展示，不改变下单风控。分母是最近一次检测到的
        ``totalMarginBalance``，因此显示值与来源最大保证金比例使用同一
        账户余额口径；余额尚未检测成功时不虚构比例。
        """
        if not isinstance(follow_ctx, dict):
            return {}
        positions = follow_ctx.get("session_positions")
        if not isinstance(positions, dict):
            return {}
        balance = _finite_decimal_or_none(
            follow_ctx.get("margin_latest_total_margin_balance")
        )
        if balance is None or balance <= 0:
            return {}
        leverage_cache = follow_ctx.get("leverage_cache")
        now = time.monotonic()
        margins: dict[str, Decimal] = {}
        try:
            position_items = list(positions.items())
        except RuntimeError:
            # 监控线程可能正好在完成一笔成交时修改字典；本轮 GUI
            # 只显示 0%，下一次刷新会重新读取，不影响下单线程。
            return {}
        for raw_key, position in position_items:
            if not isinstance(position, SessionPosition):
                continue
            try:
                source_id, symbol, direction = str(raw_key).split("|", 2)
            except ValueError:
                continue
            source_id = source_id.strip()
            symbol = symbol.strip().upper()
            direction = direction.strip().upper()
            if not source_id or not symbol or direction not in {"LONG", "SHORT"}:
                continue
            quantity = _finite_decimal_or_none(position.follower_qty)
            entry_price = _finite_decimal_or_none(position.managed_entry_price)
            if (
                quantity is None
                or quantity <= 0
                or entry_price is None
                or entry_price <= 0
            ):
                continue
            leverage = Decimal("1")
            cache_key = f"{symbol}|{direction}"
            cached = leverage_cache.get(cache_key) if isinstance(leverage_cache, dict) else None
            if isinstance(cached, (tuple, list)) and len(cached) == 2:
                try:
                    cached_at = float(cached[0])
                    cached_leverage = _finite_decimal_or_none(cached[1])
                    cache_age = now - cached_at
                    if (
                        cached_at >= 0
                        and 0 <= cache_age < 60
                        and cached_leverage is not None
                        and cached_leverage >= 1
                    ):
                        leverage = cached_leverage
                except (TypeError, ValueError, OverflowError):
                    pass
            margin = quantity * entry_price / leverage
            if margin.is_finite() and margin > 0:
                margins[source_id] = margins.get(source_id, Decimal("0")) + margin
        return {
            source_id: margin * Decimal("100") / balance
            for source_id, margin in margins.items()
        }

    def _position_leverage(
        self,
        trader: Any,
        symbol: str,
        direction: str,
        follow_ctx: dict[str, Any],
    ) -> Decimal:
        """读取并短暂缓存杠杆；未知时用 1 倍作保守保证金估算。"""
        key = f"{str(symbol or '').strip().upper()}|{str(direction or '').strip().upper()}"
        with self._runtime_settings_lock:
            cache = follow_ctx.setdefault("leverage_cache", {})
            cached = cache.get(key) if isinstance(cache, dict) else None
        if isinstance(cached, tuple) and len(cached) == 2:
            try:
                cache_age = time.monotonic() - float(cached[0])
                if 0 <= cache_age < 60:
                    value = _decimal(cached[1])
                    if value.is_finite() and value >= 1:
                        return value
            except (TypeError, ValueError, OverflowError):
                pass
        leverage = Decimal("1")
        fetch = getattr(trader, "fetch_position_leverage", None)
        if callable(fetch):
            try:
                candidate = _decimal(fetch(symbol, direction))
                if candidate.is_finite() and candidate >= 1:
                    leverage = candidate
                else:
                    logging.warning(
                        "%s %s 的杠杆返回无效，按 1 倍保守估算", symbol, direction
                    )
            except Exception as exc:
                # 不能因杠杆读取的短暂失败放开来源上限；按 1 倍估算会
                # 高估保证金，从而宁可少开，不会超过用户设定的上限。
                logging.warning(
                    "%s %s 的杠杆读取失败，按 1 倍保守估算：%s", symbol, direction, exc
                )
        if isinstance(cache, dict):
            with self._runtime_settings_lock:
                cache[key] = (time.monotonic(), leverage)
        return leverage

    def _source_margin_block_reason(
        self,
        operation: Operation,
        order: FollowOrder,
        market_price: Decimal,
        position: SessionPosition | None,
        follow_ctx: dict[str, Any],
        trader: Any,
    ) -> str | None:
        """检查来源级保证金占用上限；减仓/平仓不调用此方法。"""
        config = self._source_config(follow_ctx, operation.source_id)
        raw_limit = config.get("max_margin_pct") if config is not None else None
        if raw_limit is None or (isinstance(raw_limit, str) and not raw_limit.strip()):
            return None
        limit = _finite_decimal_or_none(raw_limit)
        if limit is None or not limit.is_finite() or limit < 0 or limit > 100:
            return "该带单来源的最大保证金比例无效，已暂停开仓/补仓"
        balance = _decimal(follow_ctx.get("margin_latest_total_margin_balance"))
        if not balance.is_finite() or balance <= 0:
            return "该带单来源的保证金上限等待有效 totalMarginBalance 检测"
        price = _decimal(market_price)
        quantity = _decimal(order.quantity)
        if not price.is_finite() or price <= 0 or not quantity.is_finite() or quantity <= 0:
            return "无法计算该带单来源本次订单的保证金占用"
        direction = operation.position_direction or order.position_side
        leverage = self._position_leverage(
            trader, operation.symbol, direction, follow_ctx
        )
        candidate_margin = quantity * price / leverage
        if not candidate_margin.is_finite() or candidate_margin <= 0:
            return "无法计算该带单来源本次订单的保证金占用"

        used_margin = Decimal("0")
        positions = follow_ctx.get("session_positions")
        unknown_position = False
        if isinstance(positions, dict):
            for key, existing in list(positions.items()):
                if not isinstance(existing, SessionPosition):
                    continue
                try:
                    existing_source, existing_symbol, existing_direction = str(key).split(
                        "|", 2
                    )
                except ValueError:
                    continue
                if existing_source != operation.source_id:
                    continue
                existing_qty = _decimal(existing.follower_qty)
                if not existing_qty.is_finite() or existing_qty <= 0:
                    continue
                entry = _decimal(existing.managed_entry_price)
                if not entry.is_finite() or entry <= 0:
                    unknown_position = True
                    continue
                existing_leverage = self._position_leverage(
                    trader, existing_symbol, existing_direction, follow_ctx
                )
                margin = existing_qty * entry / existing_leverage
                if margin.is_finite() and margin > 0:
                    used_margin += margin
                else:
                    unknown_position = True
        if unknown_position:
            return "无法准确计算该来源已有仓位的保证金占用，已暂停开仓/补仓"
        maximum = balance * limit / Decimal("100")
        if not maximum.is_finite() or maximum < 0:
            return "该带单来源的最大保证金上限无效，已暂停开仓/补仓"
        if used_margin + candidate_margin > maximum + Decimal("0.00000001"):
            return (
                f"该来源保证金占用 {format_number(used_margin + candidate_margin, 8)} USDT "
                f"将超过上限 {format_number(maximum, 8)} USDT "
                f"（totalMarginBalance {format_number(balance, 8)} × "
                f"{format_number(limit, 8)}%）"
            )
        return None

    @staticmethod
    def _fixed_entry_minute_key(operation: Operation) -> tuple[str, int] | None:
        """返回固定金额模式的“币种+方向+信号分钟”去重键。"""
        owner_key = LatestOperationsApp._position_owner_key(operation)
        # 同一分钟限频应按带单记录的创建时间 orderTime 计算。orderUpdateTime
        # 可能因后续成交/盈亏字段补写而跨到下一分钟，不能让同一笔信号更新
        # 或同一分钟的多笔信号绕过固定金额模式的节流。
        try:
            signal_time = int(operation.order_time)
        except (TypeError, ValueError, OverflowError):
            signal_time = 0
        if not owner_key or signal_time <= 0:
            return None
        return owner_key, signal_time // 60_000

    @classmethod
    def _fixed_entry_minute_used(
        cls,
        operation: Operation,
        follow_ctx: dict[str, Any],
        *,
        force_fixed_mode: bool = False,
    ) -> bool:
        if (
            not force_fixed_mode
            and str(follow_ctx.get("open_amount_mode") or "").strip().lower()
            != "fixed"
        ):
            return False
        key = cls._fixed_entry_minute_key(operation)
        if key is None:
            return False
        used = follow_ctx.get("fixed_entry_minutes")
        if not isinstance(used, dict):
            return False
        buckets = used.get(key[0])
        return isinstance(buckets, set) and key[1] in buckets

    @classmethod
    def _mark_fixed_entry_minute(
        cls,
        operation: Operation,
        follow_ctx: dict[str, Any],
        *,
        force_fixed_mode: bool = False,
    ) -> None:
        if (
            not force_fixed_mode
            and str(follow_ctx.get("open_amount_mode") or "").strip().lower()
            != "fixed"
        ):
            return
        key = cls._fixed_entry_minute_key(operation)
        if key is None:
            return
        used = follow_ctx.setdefault("fixed_entry_minutes", {})
        if not isinstance(used, dict):
            used = {}
            follow_ctx["fixed_entry_minutes"] = used
        buckets = used.setdefault(key[0], set())
        if not isinstance(buckets, set):
            buckets = set()
            used[key[0]] = buckets
        buckets.add(key[1])
        # 保留最近约 24 小时的分钟键，长期运行不会无限增长；延迟到达的
        # 远古记录本身也不应再次影响当前固定金额节流。
        cutoff = key[1] - 24 * 60
        buckets.intersection_update(
            {bucket for bucket in buckets if bucket >= cutoff}
        )

    def _advance_session_leader_position(
        self, operation: Operation, action_label: str, follow_ctx: dict[str, Any]
    ) -> None:
        """推进已确认可纳入会话的带单端仓位变化。

        开/补仓的拦截信号仍会推进（避免历史信号反复重试）；减/平仓则由
        ``_execute_follow`` 仅在订单完全确认后调用，失败/未知/部分成交会保留
        原状态等待下一条同来源信号继续处理。
        """
        quantity = max(operation.executed_qty, Decimal("0"))
        if quantity <= 0:
            return
        owner_key = self._position_owner_key(operation)
        source_owners: dict[str, str] = follow_ctx.setdefault("source_owners", {})
        if action_label in {"开仓", "补仓"}:
            # 首个被接受的开仓来源获得该币种+方向的会话所有权；后续分类会
            # 在仓位完全平仓前拒绝其他来源，避免不同带单者互相加减仓。
            if owner_key:
                source_owners.setdefault(owner_key, operation.source_id)
            position = self._session_position(operation, follow_ctx, create=True)
            if position:
                previous_leader_qty = max(_decimal(position.leader_qty), Decimal("0"))
                previous_leader_entry = _decimal(position.leader_entry_price)
                # 固定金额的“首单基准”只能在实际确认成交后建立。
                # 开仓信号可能因保证金率、精度或同分钟节流被跳过；若
                # 在这里按信号预先写入基准，后续第一笔真正成交会被误判
                # 为补仓并按被跳过信号的名义价值缩放。已存在受管仓位
                # 但旧状态缺少基准时，保留兼容性回填；首次未成交信号
                # 的 follower_qty 仍为 0，不会占用基准。
                if (
                    _decimal(position.follower_qty) > quantity_tolerance(position.follower_qty)
                    and (
                        not _decimal(position.baseline_leader_notional).is_finite()
                        or _decimal(position.baseline_leader_notional) <= 0
                    )
                ):
                    first_notional = _decimal(operation.leader_notional)
                    if first_notional.is_finite() and first_notional > 0:
                        position.baseline_leader_notional = first_notional
                operation_price = _decimal(operation.avg_price)
                if previous_leader_qty <= quantity_tolerance(previous_leader_qty):
                    if operation_price.is_finite() and operation_price > 0:
                        position.leader_entry_price = operation_price
                elif operation_price.is_finite() and operation_price > 0:
                    if previous_leader_entry.is_finite() and previous_leader_entry > 0:
                        position.leader_entry_price = (
                            previous_leader_qty * previous_leader_entry
                            + quantity * operation_price
                        ) / (previous_leader_qty + quantity)
                    else:
                        position.leader_entry_price = operation_price
                position.leader_qty += quantity
                # 新的带单开/补仓信号改变了回归目标；如果当前还在等待移动
                # 止盈后的再次开仓，按最新加权价继续等待，避免用旧目标追价。
                if position.reentry_pending:
                    target = _decimal(position.leader_entry_price)
                    if target.is_finite() and target > 0:
                        position.reentry_target_price = target
                        position.reentry_fingerprint = self._reentry_fingerprint(
                            self._session_position_key(operation) or "", position
                        )
                position.last_signal_time = max(
                    position.last_signal_time, self._signal_time(operation)
                )
        elif action_label in {"减仓", "全部平仓"}:
            position = self._session_position(operation, follow_ctx)
            if position:
                position.leader_qty = max(position.leader_qty - quantity, Decimal("0"))
                position.last_signal_time = max(
                    position.last_signal_time, self._signal_time(operation)
                )
                if position.leader_qty <= quantity_tolerance(position.leader_qty):
                    position.leader_qty = Decimal("0")
                    position.leader_entry_price = Decimal("0")
                    self._clear_reentry(position, "leader_closed")
                    if position.follower_qty <= quantity_tolerance(position.follower_qty):
                        # 同一来源+币种下一次重新开仓必须重新建立首单
                        # 基准，不能沿用已经完全平掉的旧仓位数据。
                        position.baseline_leader_notional = Decimal("0")
                        position.ratio_baseline_leader_notional = Decimal("0")
                        position.ratio_baseline_follower_notional = Decimal("0")
                    # 全部平仓后释放来源锁，下一笔新开仓可以来自任意来源。
                    if owner_key:
                        source_owners.pop(owner_key, None)

    def _record_filled_signal(
        self,
        operation: Operation,
        action_label: str,
        order: FollowOrder,
        result: dict[str, Any],
        follow_ctx: dict[str, Any],
        note: str,
        reconciled: bool = False,
    ) -> str:
        status = str(result.get("status") or "").upper()
        executed_qty = _decimal(result.get("executedQty"))
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        # 市价单通常一次 FILLED，但在流动性不足/账户风控时也可能只返回
        # PARTIALLY_FILLED。只要接口给出了已成交数量，就先把这部分纳入
        # 受管仓位并立即维护移动止盈；若完全没有成交数量，才按未知处理，
        # 避免把真实已成交部分当成“未下单”而留下无保护仓位。
        if executed_qty <= 0:
            order_states[operation.fingerprint] = {
                "status": "unknown",
                "client_order_id": order.client_order_id,
            }
            return (
                f"订单状态未确认（{status or '未知'}），不会自动重试；"
                f"请用客户端订单号 {order.client_order_id} 核对"
            )
        position = self._session_position(operation, follow_ctx, create=True)
        if position is None:
            order_states[operation.fingerprint] = {
                "status": "unknown",
                "client_order_id": order.client_order_id,
            }
            return "订单已成交但无法关联会话仓位，已停止后续自动平仓"
        planned_state = order_states.get(operation.fingerprint) or {}
        planned_amount_mode = str(
            planned_state.get("amount_mode")
            or follow_ctx.get("open_amount_mode")
            or DEFAULT_OPEN_AMOUNT_MODE
        ).strip().lower()
        if action_label in {"开仓", "补仓"}:
            # 一笔正常的新开/补仓成交后，移动止盈触发留下的自动重入等待
            # 已被这笔真实信号接替；合成的重入订单则标记为已完成。
            if position.reentry_pending:
                if self._is_trailing_reentry_operation(operation):
                    self._clear_reentry(position, "filled")
                else:
                    self._clear_reentry(position, "superseded_by_signal")
            previous_qty = max(_decimal(position.follower_qty), Decimal("0"))
            previous_entry = _decimal(position.managed_entry_price)
            # 固定金额模式以“第一笔实际成交的开仓/补仓”为基准，不能
            # 使用仅收到但因保证金率/精度/节流而未成交的旧信号。这样
            # 保证金恢复后真正执行的第一笔仍会下固定基准金额。
            amount_mode = planned_amount_mode
            if (
                amount_mode == "fixed"
                and (
                    not _decimal(position.baseline_leader_notional).is_finite()
                    or _decimal(position.baseline_leader_notional) <= 0
                )
            ):
                first_notional = _decimal(operation.leader_notional)
                if first_notional.is_finite() and first_notional > 0:
                    position.baseline_leader_notional = first_notional
            fill_price = _decimal(result.get("avgPrice"))
            if not fill_price.is_finite() or fill_price <= 0:
                cumulative_quote = _decimal(
                    result.get("cumQuote") or result.get("cumQuoteQty")
                )
                if cumulative_quote.is_finite() and cumulative_quote > 0:
                    fill_price = cumulative_quote / executed_qty
            if not fill_price.is_finite() or fill_price <= 0:
                fill_price = _decimal(operation.avg_price)
            # 比例模式同一来源+币种+方向保存第一笔实际成交的双方名义
            # 基准。补仓时由规划器按带单信号相对首单的倍数缩放，避免
            # 把另一来源或另一币种的余额变化混入当前仓位。
            if (
                amount_mode == "ratio"
                and previous_qty <= quantity_tolerance(previous_qty)
                and (
                    not _decimal(position.ratio_baseline_leader_notional).is_finite()
                    or _decimal(position.ratio_baseline_leader_notional) <= 0
                    or not _decimal(position.ratio_baseline_follower_notional).is_finite()
                    or _decimal(position.ratio_baseline_follower_notional) <= 0
                )
            ):
                first_leader_notional = _decimal(operation.leader_notional)
                first_follower_notional = executed_qty * fill_price
                if (
                    first_leader_notional.is_finite()
                    and first_leader_notional > 0
                    and first_follower_notional.is_finite()
                    and first_follower_notional > 0
                ):
                    position.ratio_baseline_leader_notional = first_leader_notional
                    position.ratio_baseline_follower_notional = first_follower_notional
            new_qty = previous_qty + executed_qty
            if fill_price.is_finite() and fill_price > 0:
                if previous_qty > 0 and previous_entry.is_finite() and previous_entry > 0:
                    position.managed_entry_price = (
                        previous_qty * previous_entry + executed_qty * fill_price
                    ) / new_qty
                else:
                    position.managed_entry_price = fill_price
            position.follower_qty += executed_qty
            if not self._is_trailing_reentry_operation(operation):
                position.latest_signal_fingerprint = operation.fingerprint
        else:
            self._register_follow_pnl_order(
                follow_ctx,
                symbol=operation.symbol,
                source_id=operation.source_id,
                direction=operation.position_direction or order.position_side,
                target_fingerprint=operation.fingerprint,
                position_key=self._session_position_key(operation) or "",
                order_id=result.get("orderId"),
                client_order_id=(
                    result.get("clientOrderId") or order.client_order_id
                ),
                order_status=status,
                kind="signal",
            )
            position.follower_qty = max(position.follower_qty - executed_qty, Decimal("0"))
            if position.follower_qty <= quantity_tolerance(position.follower_qty):
                position.follower_qty = Decimal("0")
                position.managed_entry_price = Decimal("0")
                if position.leader_qty <= quantity_tolerance(position.leader_qty):
                    position.baseline_leader_notional = Decimal("0")
                    position.ratio_baseline_leader_notional = Decimal("0")
                    position.ratio_baseline_follower_notional = Decimal("0")
        # 来源投入占比需要按保证金而不是名义价值展示。成交后把该交易对
        # 当前杠杆放入短缓存；即使关闭了移动止盈，GUI 也无需用 1 倍名义
        # 估算来替代真实杠杆。读取失败时 _position_leverage 会安全回退 1 倍。
        if position.follower_qty > 0 and hasattr(self, "_runtime_settings_lock"):
            try:
                self._position_leverage(
                    follow_ctx.get("trader"),
                    operation.symbol,
                    operation.position_direction or order.position_side,
                    follow_ctx,
                )
            except Exception as exc:
                logging.debug("成交后缓存 %s 杠杆失败：%s", operation.symbol, exc)
        requested_qty = _decimal(order.quantity)
        partial_fill = bool(
            requested_qty.is_finite()
            and requested_qty > 0
            and executed_qty < requested_qty - quantity_tolerance(requested_qty)
        )
        order_states[operation.fingerprint] = {
            "status": "filled",
            "client_order_id": order.client_order_id,
            "amount_mode": planned_amount_mode,
            # 保留实际订单结果，供平仓状态机区分“全部成交”和“只成交一部分”。
            # 开仓部分成交仍会纳入受管数量；平仓部分成交则不能把带单端
            # 会话仓位提前清零，下一条平/减信号仍需能够继续处理。
            "result_status": status or "UNKNOWN",
            "requested_qty": format(requested_qty, "f")
            if requested_qty.is_finite()
            else "",
            "executed_qty": format(executed_qty, "f"),
            "partial": "1" if partial_fill else "0",
        }
        if status == "PARTIALLY_FILLED":
            prefix = "超时后已核对部分成交" if reconciled else "部分成交"
        elif status == "FILLED":
            prefix = "超时后已核对成交" if reconciled else "已成交"
        else:
            # 查询接口在极少数情况下会返回 CANCELED/EXPIRED，但仍带有
            # executedQty（例如市价单撮合后剩余数量被终止）。只要有真实
            # 成交数量就必须纳入受管仓位，不能把它误当成完全未成交。
            prefix = "超时后已核对部分成交" if reconciled else "部分成交"
            prefix += f"（状态 {status or '未知'}）"
        text = (
            f"{prefix} {order.side} {format_quantity(executed_qty, order.step_size)}"
            f" 币（{status}）"
        )
        if note:
            text += f"；{note}"
        return text

    def _operation_with_signal_metrics(
        self, operation: Operation, follow_ctx: dict[str, Any] | None
    ) -> Operation:
        """给一条启动后新信号补上带单比例及待对账订单数量。"""
        margin: Decimal | None = None
        if follow_ctx:
            margins = follow_ctx.get("leader_margins")
            if isinstance(margins, dict):
                candidate = _finite_decimal_or_none(margins.get(operation.source_id))
                if candidate is not None and candidate > 0:
                    margin = candidate
        if margin is None:
            cached = getattr(self, "_leader_margin_cache", {})
            if isinstance(cached, dict):
                candidate = _finite_decimal_or_none(cached.get(operation.source_id))
                if candidate is not None and candidate > 0:
                    margin = candidate
        # 固定金额模式通常不会在启动时读取带单者保证金。跟单订单已经处理
        # 完成后再补一次公开详情读取，因此不会延迟这笔市价单；失败时仅留空。
        if margin is None and operation.source_id:
            try:
                candidate = self._client.fetch_leader_margin(operation.source_id)
                if candidate.is_finite() and candidate > 0:
                    margin = candidate
                    if not isinstance(getattr(self, "_leader_margin_cache", None), dict):
                        self._leader_margin_cache = {}
                    self._leader_margin_cache[operation.source_id] = candidate
                    if follow_ctx is not None:
                        runtime_margins = follow_ctx.setdefault("leader_margins", {})
                        if isinstance(runtime_margins, dict):
                            runtime_margins[operation.source_id] = candidate
            except Exception as exc:
                logging.warning(
                    "读取带单来源 %s 的信号比例余额失败：%s",
                    operation.source_id,
                    exc,
                )
        ratio_pct: Decimal | None = None
        notional = abs(_decimal(operation.leader_notional))
        if (
            margin is not None
            and margin.is_finite()
            and margin > 0
            and notional.is_finite()
            and notional >= 0
        ):
            ratio_pct = notional * Decimal("100") / margin

        pending_count = 0
        if follow_ctx:
            pending_orders = follow_ctx.get("pending_pnl_orders")
            if isinstance(pending_orders, dict):
                pending_count = sum(
                    1
                    for entry in pending_orders.values()
                    if isinstance(entry, dict)
                    and str(entry.get("target_fingerprint") or "")
                    == operation.fingerprint
                )
        return replace(
            operation,
            leader_ratio_pct=ratio_pct,
            follower_pnl_pending_count=max(
                operation.follower_pnl_pending_count, pending_count
            ),
        )

    def _latest_signal_fingerprint_for_position(self, position_key: str) -> str:
        """寻找可承载移动止盈盈亏的最近一条真实带单开/补仓信号。"""
        try:
            source_id, symbol, direction = str(position_key).split("|", 2)
        except ValueError:
            return ""
        self._ensure_signal_history_state()
        with self._signal_history_lock:
            candidates = [
                operation
                for operation in self._signal_history.values()
                if operation.source_id == source_id
                and operation.symbol == symbol
                and operation.position_direction == direction
                and operation.is_opening
            ]
            follow_results = dict(self._follow_results)
        if not candidates:
            return ""
        followed = [
            operation
            for operation in candidates
            if self._follow_text_indicates_filled(
                follow_results.get(operation.fingerprint, "")
            )
        ]
        selected = max(followed or candidates, key=_operation_history_key)
        return selected.fingerprint

    @staticmethod
    def _pnl_order_key(
        symbol: str,
        *,
        order_id: Any = "",
        client_order_id: Any = "",
        client_algo_id: Any = "",
        algo_id: Any = "",
    ) -> str:
        normalized_symbol = str(symbol or "").strip().upper()
        normalized_order_id = str(order_id or "").strip()
        if normalized_order_id.isdigit() and normalized_order_id != "0":
            return f"{normalized_symbol}:order:{normalized_order_id}"
        normalized_client_order_id = str(client_order_id or "").strip()
        if normalized_client_order_id:
            return f"{normalized_symbol}:client:{normalized_client_order_id}"
        normalized_client_algo_id = str(client_algo_id or "").strip()
        if normalized_client_algo_id:
            return f"{normalized_symbol}:algo-client:{normalized_client_algo_id}"
        normalized_algo_id = str(algo_id or "").strip()
        if normalized_algo_id:
            return f"{normalized_symbol}:algo:{normalized_algo_id}"
        return ""

    def _register_follow_pnl_order(
        self,
        follow_ctx: dict[str, Any],
        *,
        symbol: str,
        source_id: str,
        direction: str,
        target_fingerprint: str = "",
        position_key: str = "",
        order_id: Any = "",
        client_order_id: Any = "",
        client_algo_id: Any = "",
        algo_id: Any = "",
        algo_created_at_ms: int = 0,
        order_status: str = "",
        kind: str = "signal",
    ) -> bool:
        """登记一张需要从 userTrades 精确读取 realizedPnl 的平仓订单。"""
        key = self._pnl_order_key(
            symbol,
            order_id=order_id,
            client_order_id=client_order_id,
            client_algo_id=client_algo_id,
            algo_id=algo_id,
        )
        if not key:
            logging.warning("%s 跟单盈亏无法登记：订单响应缺少订单标识", symbol)
            return False
        pending_orders = follow_ctx.setdefault("pending_pnl_orders", {})
        if not isinstance(pending_orders, dict):
            pending_orders = {}
            follow_ctx["pending_pnl_orders"] = pending_orders
        if key in pending_orders:
            return False
        canonical_order_key = self._pnl_order_key(symbol, order_id=order_id)
        target_fingerprint = str(target_fingerprint or "").strip()
        if not target_fingerprint and position_key:
            target_fingerprint = self._latest_signal_fingerprint_for_position(
                position_key
            )
        self._ensure_signal_history_state()
        with self._signal_history_lock:
            target_operation = self._signal_history.get(target_fingerprint)
            if (
                target_operation is not None
                and canonical_order_key
                and canonical_order_key in target_operation.follower_pnl_order_keys
            ):
                return False
            if target_operation is not None:
                self._signal_history[target_fingerprint] = replace(
                    target_operation,
                    follower_pnl_pending_count=(
                        target_operation.follower_pnl_pending_count + 1
                    ),
                )
        pending_orders[key] = {
            "symbol": str(symbol or "").strip().upper(),
            "source_id": str(source_id or "").strip(),
            "direction": str(direction or "").strip().upper(),
            "target_fingerprint": target_fingerprint,
            "position_key": str(position_key or "").strip(),
            "order_id": str(order_id or "").strip(),
            "client_order_id": str(client_order_id or "").strip(),
            "client_algo_id": str(client_algo_id or "").strip(),
            "algo_id": str(algo_id or "").strip(),
            "algo_created_at_ms": _nonnegative_int(algo_created_at_ms),
            "order_status": str(order_status or "").strip().upper()[:32],
            "kind": "trailing" if kind == "trailing" else "signal",
            "attempts": 0,
            "next_retry_at_ms": 0,
            "last_error": "",
        }
        if target_operation is not None:
            self._save_signal_history()
        return True

    @staticmethod
    def _actual_order_id_from_algo(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        value = str(
            result.get("actualOrderId")
            or result.get("orderId")
            or result.get("actual_order_id")
            or ""
        ).strip()
        return value if value.isdigit() and value != "0" else ""

    def _resolve_pending_pnl_order_id(
        self, trader: Any, entry: dict[str, Any]
    ) -> str:
        order_id = str(entry.get("order_id") or "").strip()
        if order_id.isdigit() and order_id != "0":
            return order_id
        symbol = str(entry.get("symbol") or "").strip().upper()
        client_order_id = str(entry.get("client_order_id") or "").strip()
        if client_order_id:
            query_order = getattr(trader, "query_order_by_client_id", None)
            if callable(query_order):
                result = query_order(symbol, client_order_id)
                resolved = str(result.get("orderId") or "").strip()
                if resolved.isdigit() and resolved != "0":
                    entry["order_id"] = resolved
                    return resolved

        client_algo_id = str(entry.get("client_algo_id") or "").strip()
        algo_id = str(entry.get("algo_id") or "").strip()
        if client_algo_id or algo_id:
            direct_error: Exception | None = None
            query_algo = getattr(trader, "query_algo_order", None)
            if callable(query_algo):
                try:
                    algo_result = query_algo(
                        client_algo_id=client_algo_id,
                        algo_id=algo_id,
                    )
                    resolved = self._actual_order_id_from_algo(algo_result)
                    if resolved:
                        entry["order_id"] = resolved
                        return resolved
                except Exception as exc:
                    direct_error = exc
            query_all = getattr(trader, "query_all_algo_orders", None)
            if callable(query_all):
                created_at_ms = _nonnegative_int(entry.get("algo_created_at_ms"))
                now_ms = int(time.time() * 1000)
                # 历史查询的时间窗口限制在最近 7 天；有 algoId 时同时携带，
                # 再按本程序保存的 clientAlgoId 精确筛选，绝不归入其它条件单。
                start_time = max(created_at_ms - 60_000, now_ms - 7 * 86_400_000)
                rows = query_all(
                    symbol,
                    algo_id=algo_id,
                    start_time=start_time,
                    end_time=now_ms,
                    limit=100,
                )
                for row in rows:
                    row_client = str(row.get("clientAlgoId") or "").strip()
                    row_algo = str(row.get("algoId") or "").strip()
                    if client_algo_id and row_client != client_algo_id:
                        continue
                    if not client_algo_id and algo_id and row_algo != algo_id:
                        continue
                    resolved = self._actual_order_id_from_algo(row)
                    if resolved:
                        entry["order_id"] = resolved
                        return resolved
            if direct_error is not None:
                raise direct_error
        raise BinanceApiError("平仓订单 ID 尚未同步")

    def _apply_resolved_follow_pnl(
        self,
        entry: dict[str, Any],
        order_id: str,
        realized_pnl: Decimal,
    ) -> bool:
        target_fingerprint = str(entry.get("target_fingerprint") or "").strip()
        if not target_fingerprint:
            target_fingerprint = self._latest_signal_fingerprint_for_position(
                str(entry.get("position_key") or "")
            )
            entry["target_fingerprint"] = target_fingerprint
        if not target_fingerprint:
            raise BinanceApiError("未找到可显示跟单盈亏的信号记录")
        canonical_key = self._pnl_order_key(
            str(entry.get("symbol") or ""), order_id=order_id
        )
        if not canonical_key:
            raise BinanceApiError("平仓订单 ID 无效")
        with self._signal_history_lock:
            operation = self._signal_history.get(target_fingerprint)
            if operation is None:
                raise BinanceApiError("对应信号记录尚未写入历史")
            if canonical_key in operation.follower_pnl_order_keys:
                self._signal_history[target_fingerprint] = replace(
                    operation,
                    follower_pnl_pending_count=max(
                        operation.follower_pnl_pending_count - 1, 0
                    ),
                )
                return False
            self._signal_history[target_fingerprint] = replace(
                operation,
                follower_realized_pnl=(
                    operation.follower_realized_pnl + realized_pnl
                ),
                follower_pnl_event_count=operation.follower_pnl_event_count + 1,
                follower_trailing_count=(
                    operation.follower_trailing_count
                    + (1 if entry.get("kind") == "trailing" else 0)
                ),
                follower_pnl_pending_count=max(
                    operation.follower_pnl_pending_count - 1, 0
                ),
                follower_pnl_order_keys=(
                    operation.follower_pnl_order_keys + (canonical_key,)
                ),
            )
        return True

    def _reconcile_follow_pnl_orders(
        self, follow_ctx: dict[str, Any]
    ) -> list[tuple[str, Decimal]]:
        """按退避节奏把待同步平仓订单的 realizedPnl 写回信号历史。"""
        pending_orders = follow_ctx.get("pending_pnl_orders")
        trader = follow_ctx.get("trader")
        if not isinstance(pending_orders, dict) or trader is None:
            return []
        fetch_pnl = getattr(trader, "fetch_order_realized_pnl", None)
        if not callable(fetch_pnl):
            return []
        now_ms = int(time.time() * 1000)
        resolved_rows: list[tuple[str, Decimal]] = []
        history_changed = False
        # 每轮最多处理 10 张，避免积压恢复时占用过多签名接口权重。
        processed = 0
        for pending_key, raw_entry in list(pending_orders.items()):
            if processed >= 10 or self._stop_event.is_set():
                break
            if not isinstance(raw_entry, dict):
                pending_orders.pop(pending_key, None)
                continue
            entry = raw_entry
            try:
                next_retry = int(_decimal(entry.get("next_retry_at_ms")))
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                next_retry = 0
            if next_retry > now_ms:
                continue
            processed += 1
            try:
                order_id = self._resolve_pending_pnl_order_id(trader, entry)
                terminal_statuses = {
                    "FILLED",
                    "CANCELED",
                    "CANCELLED",
                    "EXPIRED",
                    "REJECTED",
                }
                order_status = str(entry.get("order_status") or "").strip().upper()
                if order_status not in terminal_statuses:
                    query_order = getattr(trader, "query_order_by_id", None)
                    if callable(query_order):
                        order_result = query_order(entry.get("symbol"), order_id)
                        order_status = str(
                            order_result.get("status") or ""
                        ).strip().upper()
                        entry["order_status"] = order_status
                        if order_status not in terminal_statuses:
                            raise BinanceApiError(
                                f"平仓订单尚未终态（{order_status or '未知'}）"
                            )
                pnl = _decimal(fetch_pnl(entry.get("symbol"), order_id))
                if not pnl.is_finite():
                    raise BinanceApiError("成交明细返回无效 realizedPnl")
                applied = self._apply_resolved_follow_pnl(entry, order_id, pnl)
            except Exception as exc:
                try:
                    attempts = max(0, int(_decimal(entry.get("attempts")))) + 1
                except (TypeError, ValueError, InvalidOperation, OverflowError):
                    attempts = 1
                entry["attempts"] = attempts
                entry["next_retry_at_ms"] = now_ms + min(
                    300_000, 3_000 * (2 ** min(attempts - 1, 7))
                )
                error_text = str(exc)
                if entry.get("last_error") != error_text:
                    logging.warning(
                        "跟单盈亏待同步（%s）：%s",
                        pending_key,
                        error_text,
                    )
                    entry["last_error"] = error_text
                continue
            pending_orders.pop(pending_key, None)
            history_changed = True
            target = str(entry.get("target_fingerprint") or "")
            if applied:
                resolved_rows.append((target, pnl))
                logging.info(
                    "跟单盈亏已同步（%s，orderId=%s）：%s USDT",
                    entry.get("symbol"),
                    order_id,
                    format_number(pnl, 8),
                )
        if history_changed:
            self._save_signal_history()
        return resolved_rows

    @staticmethod
    def _is_trailing_reentry_operation(operation: Operation) -> bool:
        raw = operation.raw if isinstance(operation.raw, dict) else {}
        return str(raw.get("synthetic") or "").strip().lower() == "trailing_reentry"

    @staticmethod
    def _clear_reentry(position: SessionPosition, status: str = "") -> None:
        """清除移动止盈后的再次开仓等待，并保留一个可读的最终状态。"""
        position.reentry_pending = False
        position.reentry_target_price = Decimal("0")
        position.reentry_fingerprint = ""
        if status:
            position.reentry_status = str(status)

    @staticmethod
    def _reentry_fingerprint(position_key: str, position: SessionPosition) -> str:
        seed = "|".join(
            (
                str(position_key or ""),
                format_number(position.leader_qty, 18),
                format_number(position.leader_entry_price, 18),
                str(int(position.last_signal_time or 0)),
                str(max(int(position.reentry_generation or 0), 0)),
            )
        )
        return "reentry-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()

    @classmethod
    def _mark_reentry_pending(
        cls, position_key: str, position: SessionPosition
    ) -> bool:
        """记录一轮移动止盈后的重入目标；返回目标是否有效。"""
        target = _decimal(position.leader_entry_price)
        if (
            position.leader_qty <= quantity_tolerance(position.leader_qty)
            or not target.is_finite()
            or target <= 0
        ):
            cls._clear_reentry(position, "no_valid_leader_entry")
            return False
        if not position.reentry_pending:
            try:
                generation = max(int(position.reentry_generation or 0), 0)
            except (TypeError, ValueError, OverflowError):
                generation = 0
            position.reentry_generation = generation + 1
        position.reentry_pending = True
        position.reentry_target_price = target
        position.reentry_fingerprint = cls._reentry_fingerprint(position_key, position)
        position.reentry_status = "waiting"
        return True

    @staticmethod
    def _reentry_price_reached(
        direction: str, latest_price: Decimal, target_price: Decimal
    ) -> bool:
        latest = _decimal(latest_price)
        target = _decimal(target_price)
        if (
            direction not in {"LONG", "SHORT"}
            or not latest.is_finite()
            or latest <= 0
            or not target.is_finite()
            or target <= 0
        ):
            return False
        if direction == "LONG":
            return latest <= target
        return latest >= target

    @classmethod
    def _make_trailing_reentry_operation(
        cls,
        position_key: str,
        position: SessionPosition,
        source_label: str = "",
    ) -> Operation | None:
        try:
            source_id, symbol, direction = str(position_key).split("|", 2)
        except ValueError:
            return None
        source_id = source_id.strip()
        symbol = symbol.strip().upper()
        direction = direction.strip().upper()
        quantity = _decimal(position.leader_qty)
        target = _decimal(position.reentry_target_price or position.leader_entry_price)
        if (
            not source_id
            or not _is_valid_symbol(symbol)
            or direction not in {"LONG", "SHORT"}
            or not quantity.is_finite()
            or quantity <= 0
            or not target.is_finite()
            or target <= 0
        ):
            return None
        now_ms = int(time.time() * 1000)
        side = "BUY" if direction == "LONG" else "SELL"
        fingerprint = str(position.reentry_fingerprint or "").strip()
        if not fingerprint:
            fingerprint = cls._reentry_fingerprint(position_key, position)
            position.reentry_fingerprint = fingerprint
        raw = {
            "symbol": symbol,
            "side": side,
            "positionSide": direction,
            "type": "TRAILING_REENTRY",
            "executedQty": format_number(quantity, 18),
            "avgPrice": format_number(target, 18),
            "orderTime": now_ms,
            "orderUpdateTime": now_ms,
            "quoteAsset": "USDT",
            "synthetic": "trailing_reentry",
        }
        return Operation(
            symbol=symbol,
            side=side,
            position_side=direction,
            order_type="TRAILING_REENTRY",
            executed_qty=quantity,
            avg_price=target,
            total_pnl=Decimal("0"),
            order_time=now_ms,
            order_update_time=now_ms,
            fingerprint=fingerprint,
            raw=raw,
            source_id=source_id,
            source_label=str(source_label or ""),
        )

    @staticmethod
    def _has_trailing_order(position: SessionPosition | None) -> bool:
        return bool(
            position
            and (
                str(position.trailing_client_algo_id or "").strip()
                or str(position.trailing_algo_id or "").strip()
            )
        )

    @staticmethod
    def _clear_trailing_order(position: SessionPosition) -> None:
        position.trailing_client_algo_id = ""
        position.trailing_algo_id = ""
        position.trailing_quantity = Decimal("0")
        position.trailing_activate_price = Decimal("0")
        position.trailing_activation_pct = Decimal("0")
        position.trailing_callback_rate = Decimal("0")
        position.trailing_created_at_ms = 0

    @staticmethod
    def _trailing_order_is_in_confirmation_window(
        position: SessionPosition,
        *,
        now_ms: int | None = None,
    ) -> bool:
        """判断条件单是否仍处于创建后的状态同步保护窗口。"""
        try:
            created_at_ms = int(position.trailing_created_at_ms or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        if created_at_ms <= 0:
            return False
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        age_ms = int(now_ms) - created_at_ms
        # 本机时间校准时可能发生极小的回拨；回拨期间也不要把刚提交的
        # 条件单误判为不存在。超过窗口后仍按正常终态处理。
        return -1000 <= age_ms < int(TRAILING_ORDER_CONFIRM_GRACE_SECONDS * 1000)

    def _query_trailing_order_with_confirmation(
        self,
        position: SessionPosition,
        query: Callable[..., dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, bool, Exception | None]:
        """查询移动止盈并对刚提交订单的短暂“未找到”做确认重试。

        返回 ``(result, confirmed_missing, deferred_error)``：
        - ``result`` 非空表示查询得到 Binance 响应；
        - ``confirmed_missing`` 表示可以按已不存在处理；
        - ``deferred_error`` 非空且 ``confirmed_missing`` 为 False 表示状态
          仍不确定，调用方必须保留原 ID，不得创建第二张条件单。
        """
        client_algo_id = str(position.trailing_client_algo_id or "").strip()
        algo_id = str(position.trailing_algo_id or "").strip()
        try:
            return (
                query(client_algo_id=client_algo_id, algo_id=algo_id),
                False,
                None,
            )
        except Exception as exc:
            if not _is_algo_order_not_found_error(exc):
                raise
            recently_created = self._trailing_order_is_in_confirmation_window(position)
            last_error: Exception = exc
            stop_event = getattr(self, "_stop_event", None)
            for delay in TRAILING_ORDER_CONFIRM_RETRY_DELAYS:
                if stop_event is not None:
                    if stop_event.wait(delay):
                        return None, False, last_error
                else:
                    time.sleep(delay)
                try:
                    return (
                        query(client_algo_id=client_algo_id, algo_id=algo_id),
                        False,
                        None,
                    )
                except Exception as retry_exc:
                    if not _is_algo_order_not_found_error(retry_exc):
                        raise
                    last_error = retry_exc
            if recently_created:
                # 新订单连续多次仍未查到时，下一轮再继续确认；此时绝不能
                # 清除 ID 或重建，避免把尚未同步的活动订单变成孤儿单。
                return None, False, last_error
            # 对旧状态也先经过上述重试，排除单次查询抖动；重试后仍不存在
            # 才交给调用方按已结束条件单处理。
            return None, True, last_error

    @staticmethod
    def _algo_order_is_active(result: dict[str, Any]) -> bool:
        status = str(
            result.get("algoStatus") or result.get("status") or ""
        ).strip().upper()
        # 有 actualOrderId/triggerTime 说明条件已经触发并转成实际订单，原条件
        # 不会再次触发。对其余未知新状态采取保守策略：除明确终态外都视为
        # 尚在活动，避免接口新增状态时误建第二张重复条件单。
        actual_order_id = str(result.get("actualOrderId") or "").strip()
        trigger_time = _decimal(result.get("triggerTime"))
        if actual_order_id or (trigger_time.is_finite() and trigger_time > 0):
            return False
        if not status:
            # 查询响应缺少状态时属于“未知”，按仍活动处理，避免误建第二张
            # 条件单；只有明确终态才允许清理状态。
            return True
        return status not in {
            "CANCELED",
            "CANCELLED",
            "EXPIRED",
            "REJECTED",
            "FILLED",
            "FINISHED",
            "TRIGGERED",
            "EXECUTED",
            "SUCCESS",
            "SUCCESSFUL",
        }

    @staticmethod
    def _algo_order_was_triggered(result: dict[str, Any]) -> bool:
        """识别移动止盈条件单是否已转成实际订单并触发。"""
        if not isinstance(result, dict):
            return False
        actual_order_id = str(result.get("actualOrderId") or "").strip()
        trigger_time = _decimal(result.get("triggerTime"))
        if actual_order_id or (trigger_time.is_finite() and trigger_time > 0):
            return True
        status = str(
            result.get("algoStatus") or result.get("status") or ""
        ).strip().upper()
        return status in {
            "TRIGGERED",
            "EXECUTED",
            "FILLED",
            "FINISHED",
            "SUCCESS",
            "SUCCESSFUL",
        }

    def _cancel_managed_trailing_order(
        self, position: SessionPosition, trader: BinanceFuturesTrader
    ) -> bool:
        """只撤销状态中精确记录的条件单；返回是否确实清除了一个 ID。"""
        if not self._has_trailing_order(position):
            self._clear_trailing_order(position)
            return False
        client_algo_id = str(position.trailing_client_algo_id or "").strip()
        algo_id = str(position.trailing_algo_id or "").strip()
        cancel = getattr(trader, "cancel_algo_order", None)
        query = getattr(trader, "query_algo_order", None)
        if not callable(cancel) or not callable(query):
            raise BinanceApiError("交易客户端不支持条件单查询/撤销")

        last_error: Exception | None = None
        for attempt in range(2):
            try:
                cancel(client_algo_id=client_algo_id, algo_id=algo_id)
                self._clear_trailing_order(position)
                return True
            except Exception as exc:
                if _is_algo_order_not_found_error(exc):
                    # Binance 对已触发/已取消/已过期的条件单可能直接返回
                    # -2013。撤销目标既然已经不存在，就视为已清除；调用方
                    # 会立即读取实际持仓，避免把“撤销失败”误当成活动保护单。
                    self._clear_trailing_order(position)
                    return True
                last_error = exc
                try:
                    current = query(
                        client_algo_id=client_algo_id,
                        algo_id=algo_id,
                    )
                except Exception as query_exc:
                    if _is_algo_order_not_found_error(query_exc):
                        self._clear_trailing_order(position)
                        return True
                    last_error = BinanceApiError(
                        f"撤销错误：{exc}；查询错误：{query_exc}"
                    )
                else:
                    if not self._algo_order_is_active(current):
                        # 已触发、已完成、已取消、已过期或被拒绝都不再是活动条件单。
                        self._clear_trailing_order(position)
                        return True
                    last_error = BinanceApiError(
                        f"条件单仍为活动状态 {current.get('algoStatus') or current.get('status') or '未知'}"
                    )
            if attempt == 0 and self._stop_event.wait(0.25):
                break
        raise BinanceApiError(f"无法确认移动止盈条件单已撤销：{last_error}")

    def _reconcile_trailing_before_entry(
        self,
        position: SessionPosition,
        trader: BinanceFuturesTrader,
        symbol: str,
        direction: str,
        follow_ctx: dict[str, Any],
        position_key: str = "",
    ) -> None:
        """补仓前识别已触发的移动止盈，避免把已平数量继续计入受管仓位。"""
        if not self._has_trailing_order(position):
            return
        query = getattr(trader, "query_algo_order", None)
        if not callable(query):
            raise BinanceApiError("交易客户端不支持条件单查询")
        previous_follower_qty = max(_decimal(position.follower_qty), Decimal("0"))
        trailing_client_algo_id = str(position.trailing_client_algo_id or "").strip()
        trailing_algo_id = str(position.trailing_algo_id or "").strip()
        trailing_created_at_ms = max(int(position.trailing_created_at_ms or 0), 0)
        try:
            source_id = str(position_key).split("|", 1)[0]
        except (AttributeError, ValueError):
            source_id = ""
        try:
            result, missing_order, missing_error = (
                self._query_trailing_order_with_confirmation(position, query)
            )
        except Exception as exc:
            raise BinanceApiError(f"现有移动止盈状态无法确认：{exc}") from exc
        if result is None and not missing_order:
            # 订单刚提交后查询仍未同步时，先暂停本次开/补仓，避免在
            # 原条件单可能仍活动的情况下叠加第二张保护单。
            raise BinanceApiError(
                "移动止盈刚提交，订单状态暂未同步；已暂缓本次开/补仓，"
                f"保留原条件单等待复核（{missing_error}）"
            )
        if missing_order:
            # 条件单 ID 已不存在时，结合实际方向持仓判断是否刚刚触发；
            # 若受管数量减少，先清状态并在完全平掉时登记重开等待，随后
            # 当前新信号仍可安全继续处理，不会因旧 ID 永久卡住。
            snapshot = self._position_snapshot_for_trailing(
                trader,
                symbol,
                direction,
                previous_follower_qty,
            )
            actual_qty = max(_decimal(snapshot.get("quantity")), Decimal("0"))
            # 快照读取成功后再清除旧 ID；读取失败时由上层保留原状态并
            # 暂缓本次信号，防止状态丢失后重复建单。
            self._clear_trailing_order(position)
            position.follower_qty = min(previous_follower_qty, actual_qty)
            if position.follower_qty < (
                previous_follower_qty - quantity_tolerance(previous_follower_qty)
            ):
                self._register_follow_pnl_order(
                    follow_ctx,
                    symbol=symbol,
                    source_id=source_id,
                    direction=direction,
                    target_fingerprint=position.latest_signal_fingerprint,
                    position_key=position_key,
                    client_algo_id=trailing_client_algo_id,
                    algo_id=trailing_algo_id,
                    algo_created_at_ms=trailing_created_at_ms,
                    kind="trailing",
                )
            if position.follower_qty <= 0:
                position.managed_entry_price = Decimal("0")
                if (
                    previous_follower_qty > 0
                    and position_key
                    and self._mark_reentry_pending(position_key, position)
                ):
                    logging.info(
                        "移动止盈条件单已不存在且受管仓位已平，等待自动重开（%s）",
                        position_key,
                    )
            elif (
                not _decimal(position.managed_entry_price).is_finite()
                or _decimal(position.managed_entry_price) <= 0
            ):
                entry = _decimal(snapshot.get("entry_price"))
                if entry.is_finite() and entry > 0:
                    position.managed_entry_price = entry
            return
        active = self._algo_order_is_active(result)
        triggered = (not active) and self._algo_order_was_triggered(result)
        if not active:
            # 条件已触发时，给撮合产生的市价单一个很短的持仓传播窗口。
            self._stop_event.wait(0.2)
        snapshot = self._position_snapshot_for_trailing(
            trader,
            symbol,
            direction,
            _decimal(position.follower_qty),
        )
        actual_qty = snapshot["quantity"]
        if triggered and previous_follower_qty > 0 and actual_qty >= (
            previous_follower_qty - quantity_tolerance(previous_follower_qty)
        ):
            # 条件单已经报告触发，但账户持仓尚未传播完成；保留 ID 并让本次
            # 新信号安全跳过，下一轮 3 秒检查再确认，避免重复叠加仓位。
            raise BinanceApiError("移动止盈已触发但持仓尚未更新，暂缓本次开/补仓")
        if not active:
            self._clear_trailing_order(position)
        position.follower_qty = min(
            max(_decimal(position.follower_qty), Decimal("0")), actual_qty
        )
        if triggered and position.follower_qty < (
            previous_follower_qty - quantity_tolerance(previous_follower_qty)
        ):
            self._register_follow_pnl_order(
                follow_ctx,
                symbol=symbol,
                source_id=source_id,
                direction=direction,
                target_fingerprint=position.latest_signal_fingerprint,
                position_key=position_key,
                order_id=self._actual_order_id_from_algo(result),
                client_algo_id=trailing_client_algo_id,
                algo_id=trailing_algo_id,
                algo_created_at_ms=trailing_created_at_ms,
                kind="trailing",
            )
        if position.follower_qty <= 0:
            position.managed_entry_price = Decimal("0")
            if active:
                self._cancel_managed_trailing_order(position, trader)
            if triggered:
                self._mark_reentry_pending(position_key, position)
        elif not position.managed_entry_price.is_finite() or position.managed_entry_price <= 0:
            position.managed_entry_price = snapshot["entry_price"]

    @staticmethod
    def _trailing_client_algo_id(position_key: str) -> str:
        seed = f"{position_key}|{time.time_ns()}".encode("utf-8")
        return "lf-tp-" + hashlib.sha256(seed).hexdigest()[:28]

    def _position_snapshot_for_trailing(
        self,
        trader: BinanceFuturesTrader,
        symbol: str,
        direction: str,
        expected_qty: Decimal,
    ) -> dict[str, Decimal]:
        """成交后读取持仓；短暂为零时小幅重试，避免接口传播延迟误清状态。"""
        fetch_snapshot = getattr(trader, "fetch_position_snapshot", None)
        last_error: Exception | None = None
        # Binance 的 positionRisk 在市价成交、条件单触发或撤单后偶尔会有
        # 数百毫秒到约 1 秒的传播延迟。多给几次短重试，避免把刚成交的
        # 真实仓位误判为 0，进而漏建保护或把减/平仓信号永久跳过。
        for attempt in range(6):
            try:
                if callable(fetch_snapshot):
                    raw = fetch_snapshot(symbol, direction)
                    if not isinstance(raw, dict):
                        raise BinanceApiError("持仓快照格式异常")
                    raw_quantity = _finite_decimal_or_none(raw.get("quantity"))
                    if raw_quantity is None:
                        raise BinanceApiError("持仓快照数量无效")
                    raw_entry_price = _finite_decimal_or_none(raw.get("entry_price"))
                    raw_leverage = _finite_decimal_or_none(raw.get("leverage"))
                    snapshot = {
                        "quantity": max(raw_quantity, Decimal("0")),
                        "entry_price": max(
                            raw_entry_price or Decimal("0"), Decimal("0")
                        ),
                        "leverage": (
                            raw_leverage
                            if raw_leverage is not None and raw_leverage >= 1
                            else Decimal("1")
                        ),
                    }
                else:
                    snapshot = {
                        "quantity": max(
                            _decimal(trader.fetch_position_qty(symbol, direction)),
                            Decimal("0"),
                        ),
                        "entry_price": Decimal("0"),
                        "leverage": Decimal("1"),
                    }
            except Exception as exc:
                # 签名持仓接口的 5xx/超时是可恢复的；格式错误或其它
                # 明确拒绝则立即抛出，不能用 0 数量继续交易。
                last_error = exc
                if (
                    attempt >= 5
                    or not _is_retryable_public_error(exc)
                    or self._stop_event.wait(0.2)
                ):
                    raise
                continue
            if snapshot["quantity"] > 0 or expected_qty <= 0 or attempt >= 5:
                return snapshot
            if self._stop_event.wait(0.2):
                return snapshot
        if last_error is not None:
            raise last_error
        return {"quantity": Decimal("0"), "entry_price": Decimal("0")}

    def _sync_trailing_position(
        self,
        position_key: str,
        position: SessionPosition,
        follow_ctx: dict[str, Any],
        *,
        replace_existing: bool,
    ) -> str:
        """按当前受管数量创建、保留、替换或撤销一张服务器端移动止盈单。"""
        try:
            _source_id, symbol, direction = position_key.split("|", 2)
        except ValueError as exc:
            raise BinanceApiError("受管仓位键格式异常") from exc
        if direction not in {"LONG", "SHORT"}:
            raise BinanceApiError("受管仓位方向无效")
        trader: BinanceFuturesTrader = follow_ctx["trader"]
        # 一次条件单维护固定使用同一份参数快照；GUI 若在网络请求期间再次
        # 调整，会留下更高修订号并在下一轮重新维护，避免一张单混用新旧值。
        with self._runtime_settings_lock:
            enabled = bool(follow_ctx.get("trailing_tp_enabled", False))
            configured_activation, configured_callback = (
                trailing_settings_for_symbol(symbol, follow_ctx, source_id=_source_id)
            )

        if self._has_trailing_order(position) and not replace_existing:
            query = getattr(trader, "query_algo_order", None)
            if not callable(query):
                raise BinanceApiError("交易客户端不支持条件单查询")
            try:
                current, missing_existing, missing_error = (
                    self._query_trailing_order_with_confirmation(position, query)
                )
            except Exception as exc:
                # 状态不明时不能再建第二张条件单，否则可能重复平仓。
                raise BinanceApiError(f"现有移动止盈状态无法确认：{exc}") from exc
            if current is None and not missing_existing:
                # 刚提交的订单仍处于 Binance 状态同步窗口；保留原 ID，
                # 不做撤单/重建，下一轮监控继续确认。
                return (
                    "移动止盈刚提交，订单状态暂未同步；"
                    f"保留原条件单等待复核（{missing_error}）"
                )
            if missing_existing:
                # 查询接口对已触发/取消/过期条件单可能返回 -2013。清除旧
                # ID 后复核实际持仓：仍有仓位就重建保护，数量已归零则登记
                # 带单端未平时的自动重开等待。
                previous_qty = max(_decimal(position.follower_qty), Decimal("0"))
                snapshot = self._position_snapshot_for_trailing(
                    trader, symbol, direction, previous_qty
                )
                actual_qty = max(_decimal(snapshot.get("quantity")), Decimal("0"))
                # 持仓快照读取成功后再清除旧 ID；如果快照接口异常，原
                # 条件单状态仍然保留，避免下次维护时无保护地重复建单。
                self._clear_trailing_order(position)
                position.follower_qty = min(previous_qty, actual_qty)
                if position.follower_qty <= 0:
                    position.managed_entry_price = Decimal("0")
                    if (
                        previous_qty > 0
                        and self._mark_reentry_pending(position_key, position)
                    ):
                        return (
                            "移动止盈条件单已不存在且受管仓位已平，"
                            "已等待价格回到带单者开仓价后自动重开"
                        )
                    return "移动止盈条件单已不存在，当前无受管仓位"
                entry = _decimal(snapshot.get("entry_price"))
                if (
                    not _decimal(position.managed_entry_price).is_finite()
                    or _decimal(position.managed_entry_price) <= 0
                ) and entry.is_finite() and entry > 0:
                    position.managed_entry_price = entry
                current = {"algoStatus": "CANCELED"}
            quantity_matches = (
                abs(
                    _decimal(position.trailing_quantity)
                    - _decimal(position.follower_qty)
                )
                <= quantity_tolerance(position.follower_qty)
            )
            callback_matches = (
                abs(
                    _decimal(position.trailing_callback_rate)
                    - configured_callback
                )
                <= Decimal("0.00000001")
            )
            activation_matches = (
                abs(
                    _decimal(position.trailing_activation_pct)
                    - configured_activation
                )
                <= Decimal("0.00000001")
            )
            if (
                self._algo_order_is_active(current)
                and enabled
                and position.follower_qty > 0
                and quantity_matches
                and callback_matches
                and activation_matches
            ):
                current_snapshot = self._position_snapshot_for_trailing(
                    trader,
                    symbol,
                    direction,
                    _decimal(position.follower_qty),
                )
                current_actual_qty = current_snapshot["quantity"]
                if current_actual_qty <= 0:
                    position.follower_qty = Decimal("0")
                    position.managed_entry_price = Decimal("0")
                    self._cancel_managed_trailing_order(position, trader)
                    return "当前方向持仓已为零，原移动止盈条件单已撤销"
                if (
                    current_actual_qty
                    >= _decimal(position.follower_qty)
                    - quantity_tolerance(position.follower_qty)
                ):
                    return (
                        "移动止盈条件单继续有效（数量 "
                        f"{format_number(position.trailing_quantity)}）"
                    )
                # 手动减仓或其他成交令实际持仓小于受管数量，旧条件单数量已不安全；
                # 下方会先撤销并按实际剩余数量重建。
                position.follower_qty = current_actual_qty
            if self._algo_order_is_active(current) and not missing_existing:
                self._cancel_managed_trailing_order(position, trader)
            else:
                self._clear_trailing_order(position)

        # 补仓/减仓后的数量发生变化时，必须先撤销旧条件单，再读取实际仓位。
        # 若旧条件单恰好在这一瞬间触发，撤单后的持仓快照才能反映其成交结果，
        # 避免随后用撤单前的旧数量重建另一张移动止盈。
        if self._has_trailing_order(position) and replace_existing:
            self._cancel_managed_trailing_order(position, trader)

        expected_qty = max(_decimal(position.follower_qty), Decimal("0"))
        snapshot = self._position_snapshot_for_trailing(
            trader, symbol, direction, expected_qty
        )
        snapshot_leverage = _finite_decimal_or_none(snapshot.get("leverage"))
        if snapshot_leverage is not None and snapshot_leverage >= 1:
            with self._runtime_settings_lock:
                leverage_cache = follow_ctx.setdefault("leverage_cache", {})
                if isinstance(leverage_cache, dict):
                    leverage_cache[f"{symbol}|{direction}"] = (
                        time.monotonic(),
                        snapshot_leverage,
                    )
        actual_qty = snapshot["quantity"]
        if actual_qty.is_finite() and actual_qty >= 0:
            position.follower_qty = min(expected_qty, actual_qty)

        if not enabled or position.follower_qty <= 0 or actual_qty <= 0:
            cancelled = self._cancel_managed_trailing_order(position, trader)
            if position.follower_qty <= 0:
                position.managed_entry_price = Decimal("0")
            if not enabled:
                return "移动止盈已关闭" + ("，原条件单已撤销" if cancelled else "")
            return "当前无受管持仓，移动止盈条件单已撤销" if cancelled else "当前无受管持仓"

        filters = trader.symbol_filters(symbol)
        step_size = _decimal(filters.get("market_step_size"))
        min_qty = _decimal(filters.get("market_min_qty"))
        max_qty = _decimal(filters.get("market_max_qty"))
        tick_size = _decimal(filters.get("price_tick_size"))
        desired_qty = truncate_step(min(position.follower_qty, actual_qty), step_size)
        if desired_qty < min_qty or desired_qty <= 0:
            self._cancel_managed_trailing_order(position, trader)
            raise BinanceApiError(
                f"受管剩余数量 {format_number(desired_qty)} 低于条件单最小数量 {format_number(min_qty)}"
            )
        if max_qty > 0 and desired_qty > max_qty:
            self._cancel_managed_trailing_order(position, trader)
            raise BinanceApiError("受管数量超过单张条件单最大数量，未设置移动止盈")
        if not tick_size.is_finite() or tick_size <= 0:
            raise BinanceApiError("交易所未返回有效价格步长")

        entry_price = _decimal(position.managed_entry_price)
        if not entry_price.is_finite() or entry_price <= 0:
            entry_price = snapshot["entry_price"]
            if entry_price.is_finite() and entry_price > 0:
                position.managed_entry_price = entry_price
        if not entry_price.is_finite() or entry_price <= 0:
            raise BinanceApiError("无法取得受管仓位开仓均价")
        activation_pct = configured_activation
        callback_rate = configured_callback
        factor = (
            Decimal("1") + activation_pct / Decimal("100")
            if direction == "LONG"
            else Decimal("1") - activation_pct / Decimal("100")
        )
        nominal_activation = truncate_step(entry_price * factor, tick_size)
        if nominal_activation <= 0:
            raise BinanceApiError("计算出的移动止盈激活价无效")

        latest_price = self._client.fetch_last_price(symbol)
        # Binance 会拒绝会立即触发的显式激活价。若价格已经越过开仓价 ± 激活幅度，
        # 说明激活条件已经满足；省略 activatePrice，让交易所从当前价立即开始追踪。
        activation_to_send: Decimal | None = nominal_activation
        threshold_already_reached = (
            direction == "LONG" and latest_price >= nominal_activation
        ) or (direction == "SHORT" and latest_price <= nominal_activation)
        if threshold_already_reached:
            activation_to_send = None

        client_algo_id = self._trailing_client_algo_id(position_key)
        place = getattr(trader, "place_trailing_stop_order", None)
        if not callable(place):
            raise BinanceApiError("交易客户端不支持移动止盈条件单")
        # 请求超时后仍可能已被交易所接受；先记录客户端 ID，再按同一 ID 查询，
        # 绝不直接生成第二张条件单。
        position.trailing_client_algo_id = client_algo_id
        position.trailing_algo_id = ""
        position.trailing_quantity = desired_qty
        position.trailing_activate_price = (
            activation_to_send
            if activation_to_send is not None
            else latest_price
        )
        position.trailing_activation_pct = activation_pct
        position.trailing_callback_rate = callback_rate
        try:
            result = place(
                symbol=symbol,
                position_side=direction,
                quantity=desired_qty,
                step_size=step_size,
                activate_price=activation_to_send,
                price_tick_size=tick_size,
                callback_rate=callback_rate,
                client_algo_id=client_algo_id,
            )
        except Exception as place_exc:
            query = getattr(trader, "query_algo_order", None)
            if not callable(query):
                raise BinanceApiError(
                    f"移动止盈提交结果未知，请按 clientAlgoId={client_algo_id} 核对：{place_exc}"
                ) from place_exc
            try:
                queried = query(client_algo_id=client_algo_id, algo_id="")
            except Exception as query_exc:
                raise BinanceApiError(
                    "移动止盈提交结果未知，不会自动重试；"
                    f"请按 clientAlgoId={client_algo_id} 核对"
                    f"（提交错误：{place_exc}；查询错误：{query_exc}）"
                ) from query_exc
            if not self._algo_order_is_active(queried):
                self._clear_trailing_order(position)
                raise BinanceApiError(
                    "移动止盈提交未形成活动条件单："
                    f"{queried.get('algoStatus') or queried.get('status') or '未知'}"
                ) from place_exc
            result = queried
        position.trailing_client_algo_id = str(
            result.get("clientAlgoId") or client_algo_id
        ).strip()
        position.trailing_algo_id = str(result.get("algoId") or "").strip()
        position.trailing_quantity = desired_qty
        response_activation = _decimal(result.get("activatePrice"))
        position.trailing_activate_price = (
            response_activation
            if response_activation.is_finite() and response_activation > 0
            else (
                activation_to_send
                if activation_to_send is not None
                else latest_price
            )
        )
        position.trailing_activation_pct = activation_pct
        position.trailing_callback_rate = callback_rate
        # 以拿到 Binance 提交响应的时刻作为确认窗口起点；若接口刚提交后
        # 查询暂时返回“Order does not exist”，下一轮会先确认而不是重建。
        position.trailing_created_at_ms = int(time.time() * 1000)
        # 条件单一旦被交易所接受就已经能保护真实仓位；立即落盘客户端/交易所
        # ID，缩小“已建单但程序崩溃后状态文件仍为空”导致重启重复建单的窗口。
        self._save_follow_state(follow_ctx)
        activation_text = (
            format_number(nominal_activation)
            if not threshold_already_reached
            else f"阈值已达到，从当前价 {format_number(latest_price)} 开始追踪"
        )
        logging.info(
            "移动止盈已设置：%s %s，数量 %s，激活 %s，回调 %s%%，clientAlgoId=%s",
            symbol,
            direction,
            format_quantity(desired_qty, step_size),
            activation_text,
            format_number(callback_rate, 8),
            position.trailing_client_algo_id,
        )
        return (
            "移动止盈已设置：激活 "
            f"{activation_text}，回调 {format_number(callback_rate, 8)}%"
        )

    def _sync_trailing_after_order(
        self,
        operation: Operation,
        follow_ctx: dict[str, Any],
        base_text: str,
        *,
        replace_existing: bool = True,
    ) -> str:
        """订单处理结果后安全维护条件单；失败只报警，不把已成交市价单重复核算。"""
        order_state = follow_ctx.get("order_states", {}).get(operation.fingerprint, {})
        if order_state.get("status") != "filled":
            return base_text
        key = self._session_position_key(operation)
        position = follow_ctx.get("session_positions", {}).get(key) if key else None
        if not key or not isinstance(position, SessionPosition):
            return base_text + "；移动止盈未设置：找不到受管仓位"
        with self._runtime_settings_lock:
            trailing_enabled = bool(follow_ctx.get("trailing_tp_enabled", False))
        if not trailing_enabled and not self._has_trailing_order(position):
            # 已关闭且没有旧条件单时无需再调用签名持仓/交易规则接口；市价单
            # 的成交状态已经在 _record_filled_signal 中更新，避免关闭止盈后
            # 因额外查询失败给出误导性的“维护失败”。
            return base_text + "；移动止盈已关闭"
        try:
            trailing_text = self._sync_trailing_position(
                key,
                position,
                follow_ctx,
                replace_existing=replace_existing,
            )
        except Exception as exc:
            logging.error("%s %s 移动止盈维护失败：%s", operation.symbol, operation.position_direction, exc)
            self._events.put(
                {
                    "type": "warning",
                    "text": f"{operation.symbol} 移动止盈维护失败：{exc}",
                }
            )
            return base_text + f"；移动止盈维护失败：{exc}"
        return base_text + f"；{trailing_text}"

    def _initialize_trailing_protections(self, follow_ctx: dict[str, Any]) -> None:
        """启动恢复后继续使用活动条件单，或为旧受管仓位补建保护。"""
        positions = follow_ctx.get("session_positions")
        if not isinstance(positions, dict):
            return
        for key, position in list(positions.items()):
            if not isinstance(position, SessionPosition):
                continue
            try:
                text = self._sync_trailing_position(
                    str(key), position, follow_ctx, replace_existing=False
                )
                logging.info("恢复移动止盈 %s：%s", key, text)
            except Exception as exc:
                logging.error("恢复移动止盈 %s 失败：%s", key, exc)
                self._events.put(
                    {
                        "type": "warning",
                        "text": f"恢复移动止盈失败（{key}）：{exc}",
                    }
                )
        self._save_follow_state(follow_ctx)

    def _reconcile_trailing_orders(
        self, follow_ctx: dict[str, Any]
    ) -> list[tuple[str, str]]:
        """每次价格回调检查时核对本程序的移动止盈条件单。

        条件单触发并把受管仓位平掉、而带单端仍有仓位时，建立一条以带单端
        加权开仓价为目标的再次开仓等待。取消/过期等非触发终态则在账户仍有
        受管仓位时恢复保护；查询或持仓状态不明时保留原 ID，绝不重复建单。
        """
        positions = follow_ctx.get("session_positions")
        trader = follow_ctx.get("trader")
        if not isinstance(positions, dict) or trader is None:
            return []
        query = getattr(trader, "query_algo_order", None)
        if not callable(query):
            return []
        reconcile_errors = follow_ctx.setdefault("trailing_reconcile_errors", {})
        if not isinstance(reconcile_errors, dict):
            reconcile_errors = {}
            follow_ctx["trailing_reconcile_errors"] = reconcile_errors
        with self._runtime_settings_lock:
            trailing_enabled = bool(follow_ctx.get("trailing_tp_enabled", False))
        events: list[tuple[str, str]] = []
        for key, position in list(positions.items()):
            if self._stop_event.is_set():
                break
            if not isinstance(position, SessionPosition) or not self._has_trailing_order(position):
                continue
            try:
                result, missing_order, missing_error = (
                    self._query_trailing_order_with_confirmation(position, query)
                )
            except Exception as exc:
                error_text = str(exc)
                if reconcile_errors.get(str(key)) != error_text:
                    logging.warning("查询移动止盈状态失败（%s）：%s", key, exc)
                    reconcile_errors[str(key)] = error_text
                continue
            if result is None and not missing_order:
                # 刚提交的条件单在 Binance 查询接口中暂时不可见时，状态仍
                # 不确定。保留原 ID 等下一轮复核，绝不能在此处重建第二张。
                error_text = (
                    "移动止盈刚提交，订单状态暂未同步；保留原条件单 ID，稍后重试："
                    f"{missing_error}"
                )
                if reconcile_errors.get(str(key)) != error_text:
                    logging.warning("移动止盈状态暂不确定（%s）：%s", key, error_text)
                    reconcile_errors[str(key)] = error_text
                continue
            if missing_order:
                # 条件单已触发/取消/过期后，Binance 可能直接返回 -2013，
                # 不再提供终态对象。只有经过创建确认窗口后仍然不存在，才
                # 允许用账户持仓快照判断是否需要恢复保护。
                result = {"algoStatus": "CANCELED"}
                logging.info(
                    "移动止盈条件单已不存在（%s，clientAlgoId=%s），改用持仓快照复核：%s",
                    key,
                    position.trailing_client_algo_id,
                    missing_error,
                )
            else:
                reconcile_errors.pop(str(key), None)
            if not isinstance(result, dict) or not result:
                # 空响应没有足够信息判断终态，保留条件单 ID 等下一轮复核。
                continue
            if self._algo_order_is_active(result):
                continue
            triggered = self._algo_order_was_triggered(result)
            expected_qty = max(
                _decimal(position.trailing_quantity),
                _decimal(position.follower_qty),
                Decimal("0"),
            )
            if triggered:
                # 条件单触发后实际市价单可能还在撮合/持仓接口传播中。
                if self._stop_event.wait(0.2):
                    break
            try:
                _source_id, symbol, direction = str(key).split("|", 2)
                snapshot = self._position_snapshot_for_trailing(
                    trader,
                    symbol,
                    direction,
                    expected_qty,
                )
            except Exception as exc:
                error_text = str(exc)
                if reconcile_errors.get(str(key)) != error_text:
                    logging.warning("读取移动止盈后持仓失败（%s）：%s", key, exc)
                    reconcile_errors[str(key)] = error_text
                continue
            actual_qty = max(_decimal(snapshot.get("quantity")), Decimal("0"))
            if missing_order and expected_qty > 0 and actual_qty < (
                expected_qty - quantity_tolerance(expected_qty)
            ):
                # 查询不到且账户受管数量已减少，按“已触发”路径处理；若仍有
                # 剩余仓位会重建保护，完全平掉则建立回到带单价的重开等待。
                triggered = True
            if triggered and expected_qty > 0 and actual_qty >= (
                expected_qty - quantity_tolerance(expected_qty)
            ):
                # 触发状态已到达，但账户数量仍未减少；继续保留 ID，避免在
                # 传播延迟期间按同一方向重复开仓。
                logging.debug(
                    "移动止盈已触发但 %s 持仓仍为 %s（预期至少 %s），下一轮继续确认",
                    key,
                    format_number(actual_qty),
                    format_number(expected_qty),
                )
                continue

            previous_follower_qty = max(_decimal(position.follower_qty), Decimal("0"))
            trailing_client_algo_id = str(
                position.trailing_client_algo_id or ""
            ).strip()
            trailing_algo_id = str(position.trailing_algo_id or "").strip()
            trailing_created_at_ms = max(
                int(position.trailing_created_at_ms or 0), 0
            )
            self._clear_trailing_order(position)
            if triggered:
                # 条件单可能只成交一部分：以持仓接口返回的实际剩余数量为准，
                # 不得把未平部分误清成 0，否则既失去保护也会在重开时重复加仓。
                position.follower_qty = min(previous_follower_qty, actual_qty)
                closed_qty = max(
                    previous_follower_qty - position.follower_qty, Decimal("0")
                )
                if closed_qty > quantity_tolerance(previous_follower_qty):
                    self._register_follow_pnl_order(
                        follow_ctx,
                        symbol=symbol,
                        source_id=_source_id,
                        direction=direction,
                        target_fingerprint=position.latest_signal_fingerprint,
                        position_key=str(key),
                        order_id=self._actual_order_id_from_algo(result),
                        client_algo_id=trailing_client_algo_id,
                        algo_id=trailing_algo_id,
                        algo_created_at_ms=trailing_created_at_ms,
                        kind="trailing",
                    )
                if position.follower_qty > 0:
                    entry = _decimal(snapshot.get("entry_price"))
                    if entry.is_finite() and entry > 0:
                        position.managed_entry_price = entry
                    if trailing_enabled:
                        try:
                            restore_text = self._sync_trailing_position(
                                str(key), position, follow_ctx, replace_existing=False
                            )
                        except Exception as exc:
                            restore_text = f"剩余仓位移动止盈重建失败：{exc}"
                            logging.error(
                                "移动止盈部分成交后重建失败（%s）：%s", key, exc
                            )
                        text = (
                            "移动止盈已部分成交，按实际剩余仓位继续保护："
                            f"{format_number(position.follower_qty)}；{restore_text}"
                        )
                    else:
                        text = (
                            "移动止盈已部分成交，仍有受管剩余仓位 "
                            f"{format_number(position.follower_qty)}；当前未启用移动止盈"
                        )
                else:
                    position.managed_entry_price = Decimal("0")
                    if self._mark_reentry_pending(str(key), position):
                        target = position.reentry_target_price
                        text = (
                            "移动止盈已触发并平掉受管仓位；带单者仍有仓位，"
                            f"等待价格回到带单者加权开仓价 {format_number(target)} 后自动市价重开"
                        )
                    else:
                        text = "移动止盈已触发并平掉受管仓位；带单者已无有效开仓价，取消自动重开"
                events.append((str(key), text))
                continue

            if actual_qty > 0 and previous_follower_qty > 0:
                position.follower_qty = min(previous_follower_qty, actual_qty)
                if (
                    not _decimal(position.managed_entry_price).is_finite()
                    or _decimal(position.managed_entry_price) <= 0
                ):
                    entry = _decimal(snapshot.get("entry_price"))
                    if entry.is_finite() and entry > 0:
                        position.managed_entry_price = entry
                if trailing_enabled and position.follower_qty > 0:
                    try:
                        restore_text = self._sync_trailing_position(
                            str(key), position, follow_ctx, replace_existing=False
                        )
                    except Exception as exc:
                        restore_text = f"移动止盈恢复失败：{exc}"
                        logging.error("移动止盈终态后恢复失败（%s）：%s", key, exc)
                    text = f"移动止盈条件单已结束但未触发，已复核并处理：{restore_text}"
                else:
                    text = "移动止盈条件单已结束但未触发，受管仓位仍在；当前未启用移动止盈"
            else:
                position.follower_qty = Decimal("0")
                position.managed_entry_price = Decimal("0")
                text = "移动止盈条件单已结束且账户无受管仓位"
            events.append((str(key), text))
        # 建单超时、短暂网络错误或启动恢复失败时，状态里可能暂时没有
        # 条件单 ID，但账户仍有受管仓位。后续回调检查不能只查询已有 ID，
        # 否则这类仓位会永久失去保护；在确认未处于重开等待后补建一张。
        if trailing_enabled:
            for key, position in list(positions.items()):
                if self._stop_event.is_set():
                    break
                if (
                    not isinstance(position, SessionPosition)
                    or position.reentry_pending
                    or self._has_trailing_order(position)
                    or _decimal(position.follower_qty) <= 0
                ):
                    continue
                try:
                    _source_id, symbol, direction = str(key).split("|", 2)
                    restore_text = self._sync_trailing_position(
                        str(key), position, follow_ctx, replace_existing=False
                    )
                except Exception as exc:
                    error_key = f"{key}:missing"
                    error_text = str(exc)
                    if reconcile_errors.get(error_key) != error_text:
                        logging.warning("受管仓位缺少移动止盈，补建失败（%s）：%s", key, exc)
                        reconcile_errors[error_key] = error_text
                    continue
                reconcile_errors.pop(f"{key}:missing", None)
                events.append((str(key), f"移动止盈条件单缺失，已补建：{restore_text}"))
        return events

    def _process_trailing_reentries(
        self, follow_ctx: dict[str, Any]
    ) -> list[tuple[str, str]]:
        """价格回到带单端开仓价后，提交一次新的市价开仓。"""
        positions = follow_ctx.get("session_positions")
        order_states: dict[str, dict[str, str]] = follow_ctx.get("order_states", {})
        if not isinstance(positions, dict) or not isinstance(order_states, dict):
            return []
        latest_prices: dict[str, Decimal] = {}
        results: list[tuple[str, str]] = []
        for key, position in list(positions.items()):
            if self._stop_event.is_set():
                break
            if not isinstance(position, SessionPosition) or not position.reentry_pending:
                continue
            # 若旧状态同时残留条件单 ID，先等待条件单复核完成，绝不在保护单
            # 尚未确认终止时叠加新的开仓。
            if self._has_trailing_order(position):
                continue
            try:
                source_id, symbol, direction = str(key).split("|", 2)
            except ValueError:
                self._clear_reentry(position, "invalid_position_key")
                results.append((str(key), "移动止盈后的自动重开仓位键无效，已取消"))
                continue
            leader_qty = max(_decimal(position.leader_qty), Decimal("0"))
            leader_entry = _decimal(position.leader_entry_price)
            if leader_qty <= quantity_tolerance(leader_qty):
                self._clear_reentry(position, "leader_closed")
                results.append((str(key), "带单者仓位已平，已取消移动止盈后的自动重开"))
                continue
            if not leader_entry.is_finite() or leader_entry <= 0:
                self._clear_reentry(position, "no_valid_leader_entry")
                results.append((str(key), "带单者开仓价无效，已取消移动止盈后的自动重开"))
                continue
            # 带单端补仓会改变加权开仓价；等待状态始终跟随最新目标。
            if (
                not _decimal(position.reentry_target_price).is_finite()
                or _decimal(position.reentry_target_price) <= 0
                or _decimal(position.reentry_target_price) != leader_entry
            ):
                position.reentry_target_price = leader_entry
                position.reentry_fingerprint = self._reentry_fingerprint(str(key), position)
                position.reentry_status = "waiting"
            target = _decimal(position.reentry_target_price)
            try:
                latest = latest_prices.get(symbol)
                if latest is None:
                    latest = self._client.fetch_last_price(symbol)
                    latest_prices[symbol] = latest
                latest = _decimal(latest)
            except Exception as exc:
                logging.debug("移动止盈重开读取 %s 最新价失败：%s", key, exc)
                continue
            if not self._reentry_price_reached(direction, latest, target):
                continue
            with self._runtime_settings_lock:
                amount_mode = str(
                    follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
                ).strip().lower()
            # 固定金额模式继续使用缓存的每分钟保证金率；比例模式的
            # _execute_follow 会在真正重开前强制刷新，避免旧缓存阻止恢复。
            if amount_mode == "fixed":
                margin_reason = self._margin_opening_block_reason(follow_ctx)
                if margin_reason:
                    if position.reentry_status != "waiting_margin":
                        position.reentry_status = "waiting_margin"
                        results.append((str(key), f"价格已回到带单者开仓价，但{margin_reason}；继续等待"))
                    continue
            operation = self._make_trailing_reentry_operation(
                str(key),
                position,
                str(
                    (
                        follow_ctx.get("source_labels")
                        if isinstance(follow_ctx.get("source_labels"), dict)
                        else {}
                    ).get(source_id)
                    or ""
                ),
            )
            if operation is None:
                self._clear_reentry(position, "invalid_operation")
                results.append((str(key), "移动止盈后的自动重开参数无效，已取消"))
                continue
            fingerprint = operation.fingerprint
            previous_state = order_states.get(fingerprint) or {}
            previous_status = str(previous_state.get("status") or "").lower()
            if previous_status in {"filled", "unknown", "skipped", "skipped_fixed_minute"}:
                self._clear_reentry(position, previous_status)
                results.append((str(key), f"移动止盈后的自动重开已结束（{previous_status}）"))
                continue
            position.reentry_status = "submitting"
            # 合成重开不是公开信号，不受固定金额模式“同一分钟一笔信号”
            # 的节流影响；其自身仍由 reentry_fingerprint 保证只尝试一次。
            order_states[fingerprint] = {
                "status": "submitting",
                "reentry": "1",
                "fixed_minute_reserved": "1",
            }
            # 固定金额模式的首单是基准；重开时带单端可能已经补仓，
            # 因此按“补仓”路径用当前带单累计名义价值 ÷ 首单基准缩放，
            # 恢复与当前带单仓位相匹配的跟单名义价值。比例模式下两条
            # 路径计算相同，仍使用“开仓”语义保持兼容。
            reentry_action = "补仓" if amount_mode == "fixed" else "开仓"
            text = self._execute_follow(
                operation,
                reentry_action,
                follow_ctx,
                advance_leader_position=False,
            )
            final_status = str(
                (order_states.get(fingerprint) or {}).get("status") or "unknown"
            ).lower()
            if final_status == "filled":
                self._clear_reentry(position, "filled")
                results.append(
                    (
                        str(key),
                        f"价格 {format_number(latest)} 回到带单者开仓价 {format_number(target)}，已再次市价开仓；{text}",
                    )
                )
            elif final_status in {"blocked_margin", "waiting_margin"}:
                position.reentry_status = "waiting_margin"
                # 保留等待状态；下一次保证金率低于阈值后继续尝试同一指纹。
            elif final_status == "skipped" and "跟单比例尚未就绪" in text:
                # 比例模式首次读取带单者保证金可能晚于价格触发；保留这次
                # 重开等待，等比例重新计算完成后再用同一目标重试，而不是永久丢单。
                position.reentry_status = "waiting_ratio"
                order_states[fingerprint] = {
                    "status": "waiting_reentry_ratio",
                    "reentry": "1",
                    "fixed_minute_reserved": "1",
                }
            elif final_status in {"skipped", "skipped_fixed_minute"}:
                self._clear_reentry(position, final_status)
                results.append((str(key), f"移动止盈后的自动重开已跳过：{text}"))
            else:
                self._clear_reentry(position, "unknown")
                results.append((str(key), f"移动止盈后的自动重开结果未知，已停止自动重试：{text}"))
        return results

    def _process_runtime_settings_updates(
        self, sources: list[LeadSource], follow_ctx: dict[str, Any]
    ) -> None:
        """在监控线程执行热更新所需的余额刷新和移动止盈撤单重建。"""
        # 该方法会在来源轮询前和每个来源之间被调用；没有待处理的 GUI
        # 修订时直接返回，避免与每 3 秒的正常状态复核重复查询同一条件单。
        with self._runtime_settings_lock:
            retry_keys_raw = follow_ctx.get("trailing_refresh_retry_keys")
            retry_keys = (
                {str(key) for key in retry_keys_raw if str(key).strip()}
                if isinstance(retry_keys_raw, (set, list, tuple))
                else set()
            )
            has_pending_update = bool(
                follow_ctx.get("runtime_margin_refresh_requested")
                or follow_ctx.get("runtime_refresh_leader_margins")
                or int(follow_ctx.get("trailing_refresh_revision") or 0)
                > int(follow_ctx.get("trailing_refresh_applied_revision") or 0)
                or retry_keys
            )
        if not has_pending_update:
            return
        # 先复核已终止的条件单，再处理 GUI 热更新。这样即使移动止盈刚好
        # 在来源轮询前触发，也不会被“撤单重建”路径清掉而漏掉自动重开状态。
        trailing_events = self._reconcile_trailing_orders(follow_ctx)
        pnl_results = self._reconcile_follow_pnl_orders(follow_ctx)
        if trailing_events or pnl_results:
            self._save_follow_state(follow_ctx)
            for position_key, text in trailing_events:
                logging.info("移动止盈状态（%s）：%s", position_key, text)
                self._events.put(
                    {
                        "type": "status",
                        "text": f"移动止盈 · {position_key}：{text}",
                    }
                )
        with self._runtime_settings_lock:
            refresh_margins = bool(
                follow_ctx.pop("runtime_margin_refresh_requested", False)
            )
            refresh_leader = bool(
                follow_ctx.pop("runtime_refresh_leader_margins", False)
            )
            trailing_revision = int(
                follow_ctx.get("trailing_refresh_revision") or 0
            )
            applied_trailing_revision = int(
                follow_ctx.get("trailing_refresh_applied_revision") or 0
            )

        if refresh_margins:
            # 阈值使用已缓存的最新保证金率立即重算；切回比例模式且尚无
            # 基础比例时，才补读带单者保证金。
            self._refresh_margins(
                sources, follow_ctx, refresh_leader=refresh_leader
            )

        full_trailing_refresh = trailing_revision > applied_trailing_revision
        if not full_trailing_refresh and not retry_keys:
            return

        positions = follow_ctx.get("session_positions")
        managed_positions = (
            list(positions.items()) if isinstance(positions, dict) else []
        )
        success_count = 0
        failure_count = 0
        for key, position in managed_positions:
            key_text = str(key)
            if not isinstance(position, SessionPosition):
                continue
            # 新修订号首次到达时复核全部受管仓位；参数未变化的币种保留
            # 原条件单，只有命中对应配置且参数不一致的仓位才撤单重建。
            # 若某一仓位因网络/接口短暂失败，后续仅重试失败项。
            if not full_trailing_refresh and key_text not in retry_keys:
                continue
            if (
                _decimal(position.follower_qty) <= 0
                and not self._has_trailing_order(position)
            ):
                retry_keys.discard(key_text)
                continue
            try:
                text = self._sync_trailing_position(
                    key_text, position, follow_ctx, replace_existing=False
                )
                success_count += 1
                retry_keys.discard(key_text)
                logging.info("运行参数更新后重建移动止盈 %s：%s", key_text, text)
            except Exception as exc:
                failure_count += 1
                retry_keys.add(key_text)
                logging.error("运行参数更新后维护移动止盈 %s 失败：%s", key_text, exc)
                self._events.put(
                    {
                        "type": "warning",
                        "text": f"移动止盈参数已更新，但 {key_text} 撤单/重建失败：{exc}",
                    }
                )

        # 只标记本轮开始时捕获的修订号。若重建期间用户再次调参，新的
        # 修订号仍大于 applied，下一轮会再次统一撤单重建到最新设置；
        # 失败项由 retry_keys 单独保留，下一轮只重试这些仓位。
        with self._runtime_settings_lock:
            follow_ctx["trailing_refresh_retry_keys"] = set(retry_keys)
            if full_trailing_refresh:
                follow_ctx["trailing_refresh_applied_revision"] = max(
                    int(
                        follow_ctx.get("trailing_refresh_applied_revision") or 0
                    ),
                    trailing_revision,
                )
        self._save_follow_state(follow_ctx)
        if not managed_positions:
            summary = "移动止盈参数已生效；当前没有受管仓位，无需重建条件单"
        else:
            summary = (
                f"移动止盈参数已生效：成功维护 {success_count} 个受管仓位"
                + (f"，失败 {failure_count} 个" if failure_count else "")
            )
        logging.info(summary)
        if not failure_count:
            self._events.put({"type": "status", "text": summary})

    @staticmethod
    def _should_wait_for_callback(
        operation: Operation, latest_price: Decimal, target_price: Decimal
    ) -> bool:
        """判断最新价是否仍在开仓信号的不利一侧，需等待回调。"""
        if operation.opening_direction not in {"LONG", "SHORT"}:
            return False
        latest_price = _decimal(latest_price)
        target_price = _decimal(target_price)
        if (
            not latest_price.is_finite()
            or latest_price <= 0
            or not target_price.is_finite()
            or target_price <= 0
        ):
            # 价格无效时宁可继续等待，不能把异常值当成“已满足回调”而下单。
            return True
        if operation.opening_direction == "LONG":
            return latest_price > target_price
        if operation.opening_direction == "SHORT":
            return latest_price < target_price
        return False

    @staticmethod
    def _price_deviation_percent(latest_price: Decimal, target_price: Decimal) -> Decimal:
        """返回最新价相对信号价格的绝对偏离百分比。"""
        latest_price = _decimal(latest_price)
        target_price = _decimal(target_price)
        if (
            not latest_price.is_finite()
            or not target_price.is_finite()
            or target_price <= 0
        ):
            return Decimal("0")
        return abs(latest_price - target_price) * Decimal("100") / target_price

    @staticmethod
    def _should_auto_wait_for_callback(
        operation: Operation,
        latest_price: Decimal,
        target_price: Decimal,
        threshold_pct: Decimal,
    ) -> bool:
        """自动模式只在不利方向且偏离达到阈值时转入等待回调。"""
        threshold_pct = _decimal(threshold_pct)
        latest_price = _decimal(latest_price)
        if not threshold_pct.is_finite() or threshold_pct <= 0:
            return False
        if not latest_price.is_finite() or latest_price <= 0:
            return True
        if not LatestOperationsApp._should_wait_for_callback(
            operation, latest_price, target_price
        ):
            return False
        return (
            LatestOperationsApp._price_deviation_percent(latest_price, target_price)
            >= threshold_pct
        )

    @staticmethod
    def _callback_wait_text(operation: Operation, latest_price: Decimal | None, target_price: Decimal) -> str:
        direction_text = "回落" if operation.opening_direction == "LONG" else "反弹"
        target = format_number(target_price)
        if latest_price is None:
            return f"等待回调：暂无法读取最新价，目标{direction_text}至 {target}"
        return (
            f"等待回调：最新价 {format_number(latest_price)}，"
            f"目标{direction_text}至 {target} 后市价下单"
        )

    @staticmethod
    def _auto_callback_wait_text(
        operation: Operation,
        latest_price: Decimal | None,
        target_price: Decimal,
        threshold_pct: Decimal,
    ) -> str:
        if latest_price is None:
            return (
                "等待自动判断：暂无法读取最新价，"
                f"阈值 {format_number(threshold_pct, 4)}%"
            )
        deviation = LatestOperationsApp._price_deviation_percent(latest_price, target_price)
        return (
            f"自动转等待回调：偏离 {format_number(deviation, 4)}%"
            f" ≥ 阈值 {format_number(threshold_pct, 4)}%；"
            + LatestOperationsApp._callback_wait_text(operation, latest_price, target_price)
        )

    def _defer_entry_for_callback(
        self,
        operation: Operation,
        action_label: str,
        follow_ctx: dict[str, Any],
    ) -> str | None:
        """回调/自动模式下决定立即执行，或登记一条尚未触发的开/补仓信号。"""
        target_price = _decimal(operation.avg_price)
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        with self._runtime_settings_lock:
            entry_mode = str(follow_ctx.get("entry_mode") or "immediate")
            threshold_pct = _decimal(
                follow_ctx.get("auto_callback_threshold_pct") or "0.5"
            )
            entry_revision = int(follow_ctx.get("entry_settings_revision") or 0)
            amount_mode = str(
                follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
            ).strip().lower()
        if not target_price.is_finite() or target_price <= 0:
            order_states[operation.fingerprint] = {"status": "skipped"}
            self._advance_session_leader_position(operation, action_label, follow_ctx)
            return "信号成交均价无效，无法设置回调目标，已跳过"

        latest_price: Decimal | None = None
        try:
            latest_price = self._client.fetch_last_price(operation.symbol)
        except Exception as exc:
            wait_for = "自动判断" if entry_mode == "auto" else "回调"
            logging.warning("读取 %s 最新价失败，将继续等待%s：%s", operation.symbol, wait_for, exc)

        if latest_price is not None:
            latest_price = _decimal(latest_price)
            if not latest_price.is_finite() or latest_price <= 0:
                latest_price = None
        if latest_price is not None:
            if entry_mode == "auto":
                should_wait = self._should_auto_wait_for_callback(
                    operation, latest_price, target_price, threshold_pct
                )
            else:
                should_wait = self._should_wait_for_callback(
                    operation, latest_price, target_price
                )
            if not should_wait:
                return None

        pending_entries: dict[str, PendingEntry] = follow_ctx["pending_entries"]
        pending_entries[operation.fingerprint] = PendingEntry(
            operation=operation,
            action_label=action_label,
            target_price=target_price,
        )
        # 等待中的信号尚未提交任何订单，不能提前占用固定金额模式的
        # “同币种+同方向+同一分钟一笔”名额。名额只在下单计划通过、即将
        # 提交市价单时登记；这样带单者随后减/平仓取消等待后，同一分钟的
        # 新开仓不会被一条从未成交的旧等待信号误拦截。
        fixed_minute_reserved = False
        order_states[operation.fingerprint] = {
            "status": "waiting_auto_decision"
            if entry_mode == "auto" and latest_price is None
            else "waiting_callback",
            "entry_mode": entry_mode,
            "entry_revision": str(entry_revision),
            "fixed_minute_reserved": "1" if fixed_minute_reserved else "0",
        }
        self._advance_session_leader_position(operation, action_label, follow_ctx)
        # 等待回调/自动判断的信号在真正下单前也要落盘；否则程序在
        # 两次轮询之间退出时，内存中的等待项会随进程一起丢失。
        self._save_follow_state(follow_ctx)
        if entry_mode == "auto":
            return self._auto_callback_wait_text(
                operation, latest_price, target_price, threshold_pct
            )
        return self._callback_wait_text(operation, latest_price, target_price)

    def _cancel_pending_entries_for_close(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> list[PendingEntry]:
        """带单者开始减/平仓时，取消该方向尚未触发的回调开仓。"""
        key = self._session_position_key(operation)
        if not key:
            return []
        pending_entries: dict[str, PendingEntry] = follow_ctx["pending_entries"]
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        cancelled: list[PendingEntry] = []
        for fingerprint, pending in list(pending_entries.items()):
            if self._session_position_key(pending.operation) != key:
                continue
            pending_entries.pop(fingerprint, None)
            order_states[fingerprint] = {"status": "cancelled"}
            cancelled.append(pending)
        return cancelled

    def _stop_reentry_for_leader_close(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> bool:
        """带单者确认全部平仓时，立即终止移动止盈后的自动重开等待。"""
        key = self._session_position_key(operation)
        if not key:
            return False
        position = follow_ctx.get("session_positions", {}).get(key)
        if not isinstance(position, SessionPosition) or not position.reentry_pending:
            return False
        self._clear_reentry(position, "leader_close_signal")
        logging.info("带单者已全部平仓，取消移动止盈后的自动重开：%s", key)
        return True

    def _process_pending_entries(
        self, follow_ctx: dict[str, Any]
    ) -> list[tuple[PendingEntry, str]]:
        """按最新热更新参数处理等待中的开/补仓信号。"""
        pending_entries: dict[str, PendingEntry] = follow_ctx["pending_entries"]
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        latest_prices: dict[str, Decimal] = {}
        results: list[tuple[PendingEntry, str]] = []
        with self._runtime_settings_lock:
            current_mode = str(follow_ctx.get("entry_mode") or "immediate")
            current_threshold = _decimal(
                follow_ctx.get("auto_callback_threshold_pct") or "0.5"
            )
            current_entry_revision = int(
                follow_ctx.get("entry_settings_revision") or 0
            )
            current_amount_mode = str(
                follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
            ).strip().lower()
        for fingerprint, pending in list(pending_entries.items()):
            if self._stop_event.is_set():
                break
            state = order_states.get(fingerprint)
            state_status = state.get("status") if state else ""
            if state_status not in {
                "waiting_callback",
                "waiting_auto_decision",
                "waiting_ratio",
                "waiting_margin",
            }:
                pending_entries.pop(fingerprint, None)
                continue
            if (
                pending.action_label in {"开仓", "补仓"}
                and current_amount_mode == "fixed"
                and self._margin_opening_block_reason(follow_ctx)
            ):
                # 已登记的回调开/补仓信号在保证金率超阈值期间只保持等待，
                # 不提交订单；余额率恢复到阈值以下后再继续原有回调判断。
                continue

            if (
                state_status == "waiting_ratio"
                and current_amount_mode == "ratio"
                and self._effective_follow_ratio(pending.operation, follow_ctx) <= 0
            ):
                # 比例模式下来源保证金尚未成功读取；保留信号，避免临时
                # 公开接口失败把本次启动后的开/补仓永久丢掉。
                continue

            should_execute = current_mode == "immediate"
            if not should_execute:
                try:
                    latest_price = latest_prices.get(pending.operation.symbol)
                    if latest_price is None:
                        latest_price = self._client.fetch_last_price(
                            pending.operation.symbol
                        )
                        latest_prices[pending.operation.symbol] = latest_price
                except Exception as exc:
                    logging.debug(
                        "等待回调时读取 %s 最新价失败：%s",
                        pending.operation.symbol,
                        exc,
                    )
                    continue
                latest_price = _decimal(latest_price)
                if not latest_price.is_finite() or latest_price <= 0:
                    logging.debug(
                        "等待回调时读取 %s 的最新价无效，继续等待",
                        pending.operation.symbol,
                    )
                    continue

                stored_revision = int(
                    _decimal((state or {}).get("entry_revision") or "-1")
                )
                stored_mode = str((state or {}).get("entry_mode") or "")
                settings_changed = (
                    stored_revision != current_entry_revision
                    or stored_mode != current_mode
                )
                if current_mode == "auto" and (
                    settings_changed
                    or state_status in {"waiting_auto_decision", "waiting_ratio"}
                ):
                    if self._should_auto_wait_for_callback(
                        pending.operation,
                        latest_price,
                        pending.target_price,
                        current_threshold,
                    ):
                        order_states[fingerprint] = {
                            **(state or {}),
                            "status": "waiting_callback",
                            "entry_mode": current_mode,
                            "entry_revision": str(current_entry_revision),
                        }
                        continue
                    should_execute = True
                elif self._should_wait_for_callback(
                    pending.operation, latest_price, pending.target_price
                ):
                    order_states[fingerprint] = {
                        **(state or {}),
                        "status": "waiting_callback",
                        "entry_mode": current_mode,
                        "entry_revision": str(current_entry_revision),
                    }
                    continue
                else:
                    should_execute = True

            if not should_execute:
                continue
            if (
                current_amount_mode == "fixed"
                and str((state or {}).get("fixed_minute_reserved") or "0") != "1"
                and self._fixed_entry_minute_used(pending.operation, follow_ctx)
            ):
                pending_entries.pop(fingerprint, None)
                order_states[fingerprint] = {"status": "skipped_fixed_minute"}
                results.append(
                    (
                        pending,
                        "忽略：切换到固定金额后，同一币种+方向同一分钟已有开仓/补仓",
                    )
                )
                continue
            text = self._execute_follow(
                pending.operation,
                pending.action_label,
                follow_ctx,
                advance_leader_position=False,
            )
            execution_status = str(
                (order_states.get(fingerprint) or {}).get("status") or ""
            ).strip().lower()
            if execution_status in {"waiting_margin", "waiting_ratio"}:
                # 比例模式的下单前余额/保证金率检查失败或仍未得到来源
                # 保证金时，保留等待项，下一轮重新读取并尝试；不能像
                # 已提交/已跳过的信号一样从持久状态中删除。
                continue
            # 只有本次执行函数返回后才移除等待项。若进程在下单/核单期间
            # 崩溃，磁盘中的 waiting 状态仍可在下次启动恢复；同一个
            # clientOrderId 会由下单结果核对逻辑避免重复市价单。
            pending_entries.pop(fingerprint, None)
            results.append((pending, text))
        return results

    def _effective_follow_ratio(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> Decimal:
        """返回当前来源可用的有效跟单比例；尚未计算时返回 0。"""
        return self._follow_ratio_snapshot(operation, follow_ctx)[2]

    def _follow_ratio_snapshot(
        self, operation: Operation, follow_ctx: dict[str, Any]
    ) -> tuple[Decimal | None, Decimal, Decimal, int]:
        """原子读取一笔比例订单所使用的比例参数。

        返回 ``(基础比例, 倍数, 有效比例, 设置修订号)``。有效比例按最近一次
        账户余额刷新得到的基础比例与倍数计算；实际比例开/补仓前会再强制刷新。
        有效比例按
        ``基础比例 × 倍数`` 计算；旧版只有 ``ratios`` 的状态文件则回退到
        已保存的有效比例，并尽可能反推出基础比例。把这四个值一起快照，
        便于下单审计，也避免 GUI 热更新恰好发生在订单计算中途时出现
        “界面显示值”和“本笔订单采用值”无法对应的问题。
        """
        with self._runtime_settings_lock:
            base_ratios = dict(follow_ctx.get("base_ratios") or {})
            ratios = dict(follow_ctx.get("ratios") or {})
            multiplier = _decimal(
                follow_ctx.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            )
            source_count = int(follow_ctx.get("source_count") or 1)
            legacy_ratio = follow_ctx.get("ratio")
            try:
                settings_revision = max(
                    0, int(_decimal(follow_ctx.get("settings_revision") or 0))
                )
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                settings_revision = 0
        base_ratio = _decimal(base_ratios.get(operation.source_id))
        if base_ratio.is_finite() and base_ratio > 0 and multiplier.is_finite() and multiplier > 0:
            ratio = base_ratio * multiplier
        else:
            ratio = _decimal(ratios.get(operation.source_id))
        if (not ratio.is_finite() or ratio <= 0) and source_count <= 1:
            # 兼容旧单来源测试/状态上下文；多来源缺失来源比例时必须安全等待。
            ratio = _decimal(legacy_ratio) if len(ratios) <= 1 else Decimal("0")
        if not ratio.is_finite() or ratio <= 0:
            ratio = Decimal("0")
        if (
            (not base_ratio.is_finite() or base_ratio <= 0)
            and ratio > 0
            and multiplier.is_finite()
            and multiplier > 0
        ):
            base_ratio = ratio / multiplier
        if not base_ratio.is_finite() or base_ratio <= 0:
            base_ratio = None
        return base_ratio, multiplier, ratio, settings_revision

    def _defer_entry_for_ratio(
        self,
        operation: Operation,
        action_label: str,
        follow_ctx: dict[str, Any],
    ) -> str:
        """比例尚未计算时保留新信号，待来源保证金读取成功后再处理。"""
        target_price = _decimal(operation.avg_price)
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        if not target_price.is_finite() or target_price <= 0:
            order_states[operation.fingerprint] = {"status": "skipped"}
            self._advance_session_leader_position(operation, action_label, follow_ctx)
            return "信号成交均价无效，无法等待跟单比例，已跳过"
        pending_entries: dict[str, PendingEntry] = follow_ctx["pending_entries"]
        with self._runtime_settings_lock:
            entry_mode = str(follow_ctx.get("entry_mode") or "immediate")
            entry_revision = int(follow_ctx.get("entry_settings_revision") or 0)
        pending_entries[operation.fingerprint] = PendingEntry(
            operation=operation,
            action_label=action_label,
            target_price=target_price,
        )
        order_states[operation.fingerprint] = {
            "status": "waiting_ratio",
            "entry_mode": entry_mode,
            "entry_revision": str(entry_revision),
            "fixed_minute_reserved": "0",
        }
        self._advance_session_leader_position(operation, action_label, follow_ctx)
        # 比例尚未计算的开/补仓同样属于等待项，必须和回调等待一样跨重启保留。
        self._save_follow_state(follow_ctx)
        return "等待带单者保证金读取完成，跟单比例计算后执行"

    def _try_follow(
        self,
        operation: Operation,
        action_label: str,
        follow_ctx: dict[str, Any],
    ) -> str:
        """处理一条新的会话信号；回调/自动模式仅延迟开仓和补仓。"""
        if action_label not in {"开仓", "补仓", "减仓", "全部平仓"}:
            return f"忽略：{action_label}"
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        if action_label in {"减仓", "全部平仓"}:
            # 直接调用 _try_follow 的路径也必须取消尚未触发的回调开仓；
            # 监控循环会提前做一次，这里重复调用是幂等的。
            self._cancel_pending_entries_for_close(operation, follow_ctx)
            if action_label == "全部平仓":
                self._stop_reentry_for_leader_close(operation, follow_ctx)
        previous = order_states.get(operation.fingerprint)
        if previous:
            return f"忽略：该信号已处理（{previous.get('status') or '未知'}）"
        if action_label in {"开仓", "补仓"}:
            if self._fixed_entry_minute_used(operation, follow_ctx):
                order_states[operation.fingerprint] = {
                    "status": "skipped_fixed_minute"
                }
                # 这条信号不下单，但仍记录带单端的真实仓位变化，保证
                # 随后的减仓/平仓比例和来源锁定状态保持连贯。
                self._advance_session_leader_position(
                    operation, action_label, follow_ctx
                )
                return "忽略：固定金额模式同一币种+方向同一分钟已开仓/补仓"
        if action_label in {"开仓", "补仓"}:
            with self._runtime_settings_lock:
                amount_mode = str(
                    follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
                ).strip().lower()
            # 固定金额模式沿用每分钟账户保证金率保护；比例模式会在真正
            # 提交前强制刷新，不能先被旧缓存误拦截，也不能使用旧余额下单。
            if amount_mode == "fixed":
                margin_block_reason = self._margin_opening_block_reason(follow_ctx)
                if margin_block_reason:
                    order_states[operation.fingerprint] = {"status": "blocked_margin"}
                    # 即使本笔没有跟到，也推进带单端会话仓位，保证后续减/平仓
                    # 的比例仍按实际观察到的带单变化计算；不会因此补发本笔订单。
                    self._advance_session_leader_position(operation, action_label, follow_ctx)
                    return f"跳过：{margin_block_reason}"
            if amount_mode == "ratio" and self._effective_follow_ratio(
                operation, follow_ctx
            ) <= 0:
                return self._defer_entry_for_ratio(
                    operation, action_label, follow_ctx
                )
        with self._runtime_settings_lock:
            entry_mode = str(follow_ctx.get("entry_mode") or "immediate")
        if action_label in {"开仓", "补仓"} and entry_mode in {
            "callback",
            "auto",
        }:
            deferred = self._defer_entry_for_callback(operation, action_label, follow_ctx)
            if deferred is not None:
                return deferred
        return self._execute_follow(
            operation, action_label, follow_ctx, advance_leader_position=True
        )

    def _execute_follow(
        self,
        operation: Operation,
        action_label: str,
        follow_ctx: dict[str, Any],
        advance_leader_position: bool,
    ) -> str:
        """提交一笔市价单；等待回调触发的信号不再重复推进带单仓位。"""
        order_states: dict[str, dict[str, str]] = follow_ctx["order_states"]
        trader = follow_ctx["trader"]
        planner = follow_ctx["planner"]
        # 从准备本笔订单开始固定使用同一份金额参数；之后的 GUI 调整从
        # 下一笔订单生效，不会在网络预检查中途改变这笔订单的计算方式。
        with self._runtime_settings_lock:
            amount_mode = str(
                follow_ctx.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
            ).strip().lower()
            fixed_open_notional = _decimal(
                follow_ctx.get("fixed_open_notional")
                or DEFAULT_FIXED_OPEN_NOTIONAL
            )
        if action_label in {"开仓", "补仓"}:
            # 比例模式在实际市价单前强制读取一次我的保证金；固定金额
            # 模式仍只使用原有的每分钟保证金率检查。
            ratio_refresh_reason: str | None = None
            if amount_mode == "ratio":
                ratio_refresh_reason = self._refresh_ratio_before_open(
                    operation, follow_ctx
                )
            margin_block_reason = ratio_refresh_reason or self._margin_opening_block_reason(
                follow_ctx
            )
            if margin_block_reason:
                waiting_execution = not advance_leader_position
                order_states[operation.fingerprint] = {
                    "status": "waiting_margin" if waiting_execution else "blocked_margin"
                }
                if advance_leader_position:
                    self._advance_session_leader_position(
                        operation, action_label, follow_ctx
                    )
                prefix = "等待" if waiting_execution else "跳过"
                return f"{prefix}：{margin_block_reason}"
        ratio_base, ratio_multiplier, ratio, ratio_revision = self._follow_ratio_snapshot(
            operation, follow_ctx
        )
        is_reentry = self._is_trailing_reentry_operation(operation)
        current_state = order_states.get(operation.fingerprint) or {}
        if (
            action_label in {"开仓", "补仓"}
            and amount_mode == "fixed"
            and not is_reentry
            and str(current_state.get("fixed_minute_reserved") or "0") != "1"
            and self._fixed_entry_minute_used(
                operation, follow_ctx, force_fixed_mode=True
            )
        ):
            order_states[operation.fingerprint] = {"status": "skipped_fixed_minute"}
            if advance_leader_position:
                self._advance_session_leader_position(
                    operation, action_label, follow_ctx
                )
            return "忽略：固定金额模式同一币种+方向同一分钟已开仓/补仓"
        symbol = operation.symbol
        client_order_id = f"lf-{operation.fingerprint[:30]}"
        submitted = False
        order: FollowOrder | None = None
        note = ""
        position = self._session_position(operation, follow_ctx)
        trailing_suspended = False

        def restore_suspended_trailing(text: str) -> str:
            if not trailing_suspended or position is None:
                return text
            key = self._session_position_key(operation)
            if not key:
                return text
            try:
                restored = self._sync_trailing_position(
                    key, position, follow_ctx, replace_existing=False
                )
                return text + f"；{restored}"
            except Exception as restore_exc:
                logging.error(
                    "%s 市价单未确认后恢复移动止盈失败：%s",
                    operation.symbol,
                    restore_exc,
                )
                return text + f"；原移动止盈恢复失败：{restore_exc}"

        try:
            try:
                if (
                    action_label in {"开仓", "补仓", "减仓", "全部平仓"}
                    and position is not None
                    and self._has_trailing_order(position)
                ):
                    self._reconcile_trailing_before_entry(
                        position,
                        trader,
                        symbol,
                        operation.position_direction or "",
                        follow_ctx,
                        self._session_position_key(operation) or "",
                    )
                if (
                    action_label in {"减仓", "全部平仓"}
                    and position is not None
                    and self._has_trailing_order(position)
                ):
                    # 先精确撤销本程序的条件单，再读取实际数量并市价减/平；
                    # 避免条件单与主动平仓同时触发，造成剩余仓位被过度关闭。
                    trailing_suspended = self._cancel_managed_trailing_order(
                        position, trader
                    )
                market_price = self._client.fetch_mark_price(symbol)
                filters = trader.symbol_filters(symbol)
                leader_qty = position.leader_qty if position else Decimal("0")
                follower_qty = position.follower_qty if position else Decimal("0")
                actual_qty = Decimal("0")
                if action_label in {"减仓", "全部平仓"}:
                    # 条件单撤销/触发后 positionRisk 可能短暂返回 0；用同一
                    # 个带传播延迟重试的快照读取，避免真实仓位尚未同步时把
                    # 本次减/平信号永久跳过。规划器仍会把数量限制在受管
                    # follower_qty 以内，不会触碰手动仓位。
                    close_snapshot = self._position_snapshot_for_trailing(
                        trader,
                        symbol,
                        operation.position_direction or "",
                        follower_qty,
                    )
                    actual_qty = max(
                        _decimal(close_snapshot.get("quantity")), Decimal("0")
                    )
                    if position:
                        # 这里只是给规划器限制本次最多可平数量；在订单
                        # 明确成交前不能把持久化 follower_qty 改小。否则
                        # positionRisk 短暂返回 0、随后下单失败/未知时，
                        # 状态会被提前清空，下一条同来源平仓也无法恢复。
                        follower_qty = min(position.follower_qty, actual_qty)
            except Exception as exc:
                order_states[operation.fingerprint] = {"status": "skipped"}
                return restore_suspended_trailing(
                    f"下单前检查失败，已跳过且不会重试：{exc}"
                )

            try:
                order, note = planner.plan(
                    operation,
                    action_label,
                    ratio,
                    market_price,
                    leader_qty,
                    follower_qty,
                    actual_qty,
                    filters["market_step_size"],
                    filters["market_min_qty"],
                    filters["market_max_qty"],
                    filters["min_notional"],
                    client_order_id,
                    open_amount_mode=amount_mode,
                    fixed_open_notional=fixed_open_notional,
                    fixed_baseline_leader_notional=(
                        _decimal(position.baseline_leader_notional)
                        if position is not None
                        else Decimal("0")
                    ),
                    ratio_baseline_leader_notional=(
                        _decimal(position.ratio_baseline_leader_notional)
                        if position is not None
                        else Decimal("0")
                    ),
                    ratio_baseline_follower_notional=(
                        _decimal(position.ratio_baseline_follower_notional)
                        if position is not None
                        else Decimal("0")
                    ),
                    use_ratio_baseline=is_reentry,
                )
                if order is None:
                    order_states[operation.fingerprint] = {"status": "skipped"}
                    return restore_suspended_trailing(f"跳过：{note}")
                if action_label in {"开仓", "补仓"} and amount_mode == "ratio":
                    # 记录并校验本笔比例订单的完整计算链。历史 V24 日志只
                    # 记录了启动时的倍数，无法解释运行中实际采用的值；V25
                    # 逐笔记录“带单名义 → 基础比例 → 倍数 → 目标名义 →
                    # 数量”，发生争议时可以直接从日志还原。规划器已经按
                    # 数量步长向下截断，因此允许的名义价值误差最多为一个
                    # 数量步长对应的价格价值。
                    leader_notional = _decimal(operation.leader_notional)
                    planned_notional = _decimal(order.quantity) * _decimal(market_price)
                    expected_notional = leader_notional * ratio
                    step_notional = abs(
                        _decimal(order.step_size) * _decimal(market_price)
                    )
                    sizing_tolerance = max(step_notional, Decimal("0.00000001"))
                    if (
                        not leader_notional.is_finite()
                        or leader_notional <= 0
                        or not expected_notional.is_finite()
                        or expected_notional <= 0
                        or not planned_notional.is_finite()
                        or planned_notional <= 0
                        or abs(expected_notional - planned_notional)
                        > sizing_tolerance
                    ):
                        raise BinanceApiError(
                            "比例订单计算一致性校验失败，已阻止提交市价单"
                        )
                    logging.info(
                        "比例下单计算（来源 %s，%s %s）：带单名义 %s USDT × "
                        "基础比例 %s × 倍数 %s = 目标名义 %s USDT；标记价 %s；"
                        "计划数量 %s（计划名义 %s USDT）；设置修订 %d",
                        operation.source_id,
                        operation.symbol,
                        action_label,
                        format_number(leader_notional, 8),
                        format_number(ratio_base, 12) if ratio_base is not None else "—",
                        format_number(ratio_multiplier, 8),
                        format_number(expected_notional, 8),
                        format_number(market_price, 12),
                        format_quantity(order.quantity, order.step_size),
                        format_number(planned_notional, 8),
                        ratio_revision,
                    )
                if action_label in {"开仓", "补仓"}:
                    source_margin_reason = self._source_margin_block_reason(
                        operation,
                        order,
                        market_price,
                        position,
                        follow_ctx,
                        trader,
                    )
                    if source_margin_reason:
                        order_states[operation.fingerprint] = {
                            "status": "blocked_source_margin"
                        }
                        # 与账户级保证金率拦截保持一致：即使本来源达到
                        # 自己的保证金上限，也要推进带单端会话仓位，
                        # 这样后续减仓/平仓信号仍按真实带单变化计算，
                        # 但不会因此补发本笔被拦截的订单。
                        return restore_suspended_trailing(
                            f"跳过：{source_margin_reason}"
                        )
                order_states[operation.fingerprint] = {
                    "status": "submitting",
                    "client_order_id": order.client_order_id,
                    # 记录规划本笔订单时的模式；GUI 可以在网络请求期间
                    # 调整设置，但成交归档仍须按本笔实际采用的模式处理。
                    "amount_mode": amount_mode,
                }
                if action_label in {"开仓", "补仓"} and not is_reentry:
                    # 计划已经通过数量/名义价值校验；从提交前开始占用
                    # 该信号分钟，超时核单或失败都不再重复尝试同分钟订单。
                    self._mark_fixed_entry_minute(
                        operation,
                        follow_ctx,
                        force_fixed_mode=amount_mode == "fixed",
                    )
                submitted = True
                result = trader.place_market_order(
                    order.symbol,
                    order.side,
                    order.position_side,
                    order.quantity,
                    order.step_size,
                    order.client_order_id,
                )
                text = self._record_filled_signal(
                    operation, action_label, order, result, follow_ctx, note
                )
                # 先保存已确认成交的受管数量，再维护移动止盈；即使后续条件单
                # 接口异常或程序在极短窗口崩溃，重启仍能接管这笔真实仓位。
                self._save_follow_state(follow_ctx)
                if order_states.get(operation.fingerprint, {}).get("status") == "filled":
                    return self._sync_trailing_after_order(
                        operation, follow_ctx, text, replace_existing=True
                    )
                return restore_suspended_trailing(text)
            except Exception as exc:
                if not submitted or order is None:
                    order_states[operation.fingerprint] = {"status": "skipped"}
                    return restore_suspended_trailing(
                        f"下单计划失败，已跳过且不会重试：{exc}"
                    )
                query_exc: Exception | None = None
                reconciled: dict[str, Any] | None = None
                # 刚提交的订单在撮合/数据库之间可能有几百毫秒传播延迟；
                # 按同一 clientOrderId 做极短退避查询，始终不会重新提交市价单。
                query_delays = (0.0, 0.5, 1.0, 2.0)
                for query_attempt, query_delay in enumerate(query_delays):
                    if query_delay and self._stop_event.wait(query_delay):
                        break
                    try:
                        candidate = trader.query_order_by_client_id(
                            symbol, client_order_id
                        )
                        if not isinstance(candidate, dict):
                            raise BinanceApiError("订单查询返回格式异常")
                        reconciled = candidate
                        break
                    except Exception as query_error:
                        query_exc = query_error
                        if (
                            query_attempt >= len(query_delays) - 1
                            or not _is_retryable_order_query_error(query_error)
                        ):
                            break
                        logging.warning(
                            "市价单提交结果待核对，第 %d 次按 clientOrderId 重试（%.1f 秒后）：%s",
                            query_attempt + 1,
                            query_delays[query_attempt + 1],
                            query_error,
                        )
                try:
                    if reconciled is None:
                        raise query_exc or BinanceApiError("订单查询未返回结果")
                    text = self._record_filled_signal(
                        operation,
                        action_label,
                        order,
                        reconciled,
                        follow_ctx,
                        note,
                        reconciled=True,
                    )
                    self._save_follow_state(follow_ctx)
                    if order_states.get(operation.fingerprint, {}).get("status") == "filled":
                        return self._sync_trailing_after_order(
                            operation, follow_ctx, text, replace_existing=True
                        )
                    return restore_suspended_trailing(text)
                except Exception as query_exc_final:
                    order_states[operation.fingerprint] = {
                        "status": "unknown",
                        "client_order_id": client_order_id,
                    }
                    return restore_suspended_trailing(
                        f"下单结果未知，不会自动重试；请用客户端订单号 {client_order_id} 核对"
                        f"（原始错误：{exc}；查询错误：{query_exc_final}）"
                    )
        finally:
            if advance_leader_position:
                state = order_states.get(operation.fingerprint) or {}
                status = str(state.get("status") or "").strip().lower()
                result_status = str(state.get("result_status") or "").strip().upper()
                partial = str(state.get("partial") or "0").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                }
                if action_label in {"减仓", "全部平仓"} and (
                    status != "filled"
                    or partial
                    or result_status not in {"FILLED", "CANCELED", "EXPIRED"}
                ):
                    # 平/减仓只有在订单结果明确且全部成交时，才推进带单端
                    # 会话仓位。下单前失败、提交结果未知或部分成交都保留
                    # 来源锁和 leader_qty，后续同来源信号仍可继续核对/平仓，
                    # 避免 follower 还在场时状态已经被清空。
                    logging.warning(
                        "%s %s 平/减仓结果未完全确认（状态=%s，部分成交=%s），保留带单会话状态",
                        operation.symbol,
                        action_label,
                        f"{status or '未知'}/{result_status or '未知'}",
                        "是" if partial else "否",
                    )
                else:
                    self._advance_session_leader_position(
                        operation, action_label, follow_ctx
                    )

    def _remember(self, fingerprint: str) -> None:
        if fingerprint in self._seen:
            return
        if len(self._seen_order) == self._seen_order.maxlen:
            self._seen.discard(self._seen_order.popleft())
        self._seen_order.append(fingerprint)
        self._seen.add(fingerprint)

    @staticmethod
    def _operation_identity(operation: Operation) -> tuple[str, ...] | None:
        """返回没有稳定 orderId 时仍可复用的订单身份键。

        带单公开接口的数量、均价、盈亏和 ``orderUpdateTime`` 可能随分批成交
        变化；来源、交易对、买卖方向、持仓方向和创建时间通常保持不变。
        若未来接口补充稳定 orderId 则优先使用；创建时间缺失时放弃身份去重，
        仍由完整原始指纹负责安全识别。
        """
        try:
            order_time = int(operation.order_time)
        except (TypeError, ValueError, OverflowError):
            return None
        source_id = str(operation.source_id or "").strip()
        symbol = str(operation.symbol or "").strip().upper()
        side = str(operation.side or "").strip().upper()
        position_side = str(operation.position_side or "").strip().upper()
        if (
            order_time <= 0
            or not source_id
            or not _is_valid_symbol(symbol)
            or side not in {"BUY", "SELL"}
            or position_side not in {"LONG", "SHORT", "BOTH"}
        ):
            return None
        raw = operation.raw if isinstance(operation.raw, dict) else {}
        # 若接口未来补充稳定 orderId，优先使用它；当前公开接口没有该字段时
        # 仍回退到创建时间，兼容已有日志与分批成交更新。
        stable_id = str(
            raw.get("orderId") or raw.get("orderID") or raw.get("id") or ""
        ).strip()
        return (
            source_id,
            symbol,
            side,
            position_side,
            stable_id or str(order_time),
        )

    def _remember_operation(self, operation: Operation) -> bool:
        """记录指纹和稳定订单身份，返回本次是否已见过同一订单。"""
        state = self.__dict__
        seen_keys = state.get("_seen_operation_keys")
        if not isinstance(seen_keys, set):
            seen_keys = set()
            self._seen_operation_keys = seen_keys
        key_order = state.get("_seen_operation_key_order")
        if not isinstance(key_order, deque):
            seen_order = state.get("_seen_order")
            seen_limit = len(seen_order) if isinstance(seen_order, deque) else 3000
            key_order = deque(maxlen=max(3000, seen_limit))
            self._seen_operation_key_order = key_order
        fingerprint_seen = operation.fingerprint in self._seen
        operation_key = self._operation_identity(operation)
        identity_seen = operation_key is not None and operation_key in seen_keys
        self._remember(operation.fingerprint)
        if operation_key is not None and not identity_seen:
            if key_order.maxlen and len(key_order) >= key_order.maxlen:
                seen_keys.discard(key_order.popleft())
            key_order.append(operation_key)
            seen_keys.add(operation_key)
        return fingerprint_seen or identity_seen

    def _load_follow_state(self) -> dict[str, Any]:
        """读取上次运行的受管仓位及移动止盈重开状态；旧格式安全兼容。"""
        empty: dict[str, Any] = {
            "present": False,
            "positions": [],
            "owners": {},
            # 旧版状态文件没有该字段；缺失时按空等待队列兼容。
            "pending_entries": [],
            "pnl_orders": [],
        }
        try:
            loaded = json.loads(FOLLOW_STATE_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            logging.warning("读取受管仓位状态失败，将尝试从信号日志恢复：%s", exc)
            return empty
        if not isinstance(loaded, dict):
            logging.warning("受管仓位状态格式异常，将尝试从信号日志恢复")
            return empty
        positions = loaded.get("positions")
        owners = loaded.get("owners")
        pending_entries = loaded.get("pending_entries")
        pnl_orders = loaded.get("pnl_orders")
        if not isinstance(positions, list):
            positions = []
        if not isinstance(owners, dict):
            owners = {}
        if not isinstance(pending_entries, list):
            pending_entries = []
        if not isinstance(pnl_orders, list):
            pnl_orders = []
        return {
            "present": True,
            "positions": positions,
            "owners": owners,
            "pending_entries": pending_entries,
            "pnl_orders": pnl_orders,
        }

    def _save_follow_state(self, follow_ctx: dict[str, Any] | None) -> None:
        """原子保存受管仓位及未触发等待项，供下一次启动继续接管。"""
        if not follow_ctx or not follow_ctx.get("follow_state_initialized", True):
            return
        positions_payload: list[dict[str, Any]] = []
        position_keys: set[str] = set()
        positions = follow_ctx.get("session_positions")
        if isinstance(positions, dict):
            source_labels = follow_ctx.get("source_labels")
            if not isinstance(source_labels, dict):
                source_labels = {}
            # 关闭窗口时 GUI 线程可能与监控线程同时保存；先复制条目，避免
            # 监控线程刚好新增/删除仓位导致 ``dictionary changed size`` 让
            # 最后的状态保存失败。字段值即使跨一个极短时刻，也比完全没有
            # 状态文件更安全，下一次启动还会再次核对账户实际持仓。
            try:
                position_items = list(positions.items())
            except RuntimeError as exc:
                logging.warning("保存受管仓位状态时仓位列表正在变化，将等待下一次保存：%s", exc)
                return
            for key, position in position_items:
                if not isinstance(position, SessionPosition):
                    continue
                try:
                    source_id, symbol, direction = str(key).split("|", 2)
                except ValueError:
                    continue
                source_id = source_id.strip()
                symbol = symbol.strip().upper()
                direction = direction.strip().upper()
                if (
                    not source_id
                    or not _is_valid_symbol(symbol)
                    or direction not in {"LONG", "SHORT"}
                ):
                    continue
                leader_qty = _decimal(position.leader_qty)
                follower_qty = _decimal(position.follower_qty)
                baseline_leader_notional = _decimal(
                    position.baseline_leader_notional
                )
                ratio_baseline_leader_notional = _decimal(
                    position.ratio_baseline_leader_notional
                )
                ratio_baseline_follower_notional = _decimal(
                    position.ratio_baseline_follower_notional
                )
                leader_entry_price = _decimal(position.leader_entry_price)
                managed_entry_price = _decimal(position.managed_entry_price)
                trailing_quantity = _decimal(position.trailing_quantity)
                trailing_activate_price = _decimal(position.trailing_activate_price)
                trailing_activation_pct = _decimal(position.trailing_activation_pct)
                trailing_callback_rate = _decimal(position.trailing_callback_rate)
                try:
                    trailing_created_at_ms = max(
                        0, int(position.trailing_created_at_ms or 0)
                    )
                except (TypeError, ValueError, OverflowError):
                    trailing_created_at_ms = 0
                reentry_target_price = _decimal(position.reentry_target_price)
                if (
                    not baseline_leader_notional.is_finite()
                    or baseline_leader_notional < 0
                ):
                    baseline_leader_notional = Decimal("0")
                if (
                    not ratio_baseline_leader_notional.is_finite()
                    or ratio_baseline_leader_notional < 0
                ):
                    ratio_baseline_leader_notional = Decimal("0")
                if (
                    not ratio_baseline_follower_notional.is_finite()
                    or ratio_baseline_follower_notional < 0
                ):
                    ratio_baseline_follower_notional = Decimal("0")
                if not managed_entry_price.is_finite() or managed_entry_price < 0:
                    managed_entry_price = Decimal("0")
                if not leader_entry_price.is_finite() or leader_entry_price < 0:
                    leader_entry_price = Decimal("0")
                if not trailing_quantity.is_finite() or trailing_quantity < 0:
                    trailing_quantity = Decimal("0")
                if (
                    not trailing_activate_price.is_finite()
                    or trailing_activate_price < 0
                ):
                    trailing_activate_price = Decimal("0")
                if (
                    not trailing_activation_pct.is_finite()
                    or trailing_activation_pct < 0
                ):
                    trailing_activation_pct = Decimal("0")
                if not trailing_callback_rate.is_finite() or trailing_callback_rate < 0:
                    trailing_callback_rate = Decimal("0")
                if not reentry_target_price.is_finite() or reentry_target_price < 0:
                    reentry_target_price = Decimal("0")
                if (
                    not leader_qty.is_finite()
                    or not follower_qty.is_finite()
                    or leader_qty < 0
                    or follower_qty < 0
                    or leader_qty <= 0 and follower_qty <= 0
                ):
                    continue
                try:
                    last_signal_time = max(0, int(position.last_signal_time))
                except (TypeError, ValueError, OverflowError):
                    last_signal_time = 0
                try:
                    reentry_generation = max(0, int(position.reentry_generation))
                except (TypeError, ValueError, OverflowError):
                    reentry_generation = 0
                positions_payload.append(
                    {
                        "source_id": source_id,
                        "source_label": str(source_labels.get(source_id) or ""),
                        "symbol": symbol,
                        "direction": direction,
                        "leader_qty": format(leader_qty, "f"),
                        "follower_qty": format(follower_qty, "f"),
                        "last_signal_time": last_signal_time,
                        "baseline_leader_notional": format(
                            baseline_leader_notional, "f"
                        ),
                        "ratio_baseline_leader_notional": format(
                            ratio_baseline_leader_notional, "f"
                        ),
                        "ratio_baseline_follower_notional": format(
                            ratio_baseline_follower_notional, "f"
                        ),
                        "leader_entry_price": format(leader_entry_price, "f"),
                        "managed_entry_price": format(managed_entry_price, "f"),
                        "trailing_client_algo_id": str(
                            position.trailing_client_algo_id or ""
                        ),
                        "trailing_algo_id": str(position.trailing_algo_id or ""),
                        "trailing_quantity": format(trailing_quantity, "f"),
                        "trailing_activate_price": format(
                            trailing_activate_price, "f"
                        ),
                        "trailing_activation_pct": format(
                            trailing_activation_pct, "f"
                        ),
                        "trailing_callback_rate": format(
                            trailing_callback_rate, "f"
                        ),
                        "trailing_created_at_ms": trailing_created_at_ms,
                        "reentry_pending": bool(position.reentry_pending),
                        "reentry_target_price": format(reentry_target_price, "f"),
                        "reentry_fingerprint": str(position.reentry_fingerprint or ""),
                        "reentry_status": str(position.reentry_status or ""),
                        "reentry_generation": reentry_generation,
                        "latest_signal_fingerprint": str(
                            position.latest_signal_fingerprint or ""
                        )[:160],
                    }
                )
                position_keys.add(f"{symbol}|{direction}")

        owners_payload: dict[str, str] = {}
        owners = follow_ctx.get("source_owners")
        if isinstance(owners, dict):
            try:
                owner_items = list(owners.items())
            except RuntimeError as exc:
                logging.warning("保存受管仓位状态时来源锁正在变化，将等待下一次保存：%s", exc)
                return
            for owner_key, source_id in owner_items:
                owner_key = str(owner_key or "").strip().upper()
                source_id = str(source_id or "").strip()
                if owner_key in position_keys and source_id:
                    owners_payload[owner_key] = source_id

        # 回调/自动判断/比例等待项没有对应的交易所订单，不能只依赖
        # signal_history.json 的展示记录；这里保存完整 Operation、目标价和
        # 等待状态，下一次启动后才能继续用同一个 clientOrderId 安全执行。
        pending_payload: list[dict[str, Any]] = []
        pending_entries = follow_ctx.get("pending_entries")
        if isinstance(pending_entries, dict):
            try:
                pending_items = list(pending_entries.items())
                order_state_items = dict(follow_ctx.get("order_states") or {})
            except (RuntimeError, TypeError, ValueError) as exc:
                logging.warning(
                    "保存受管仓位状态时等待项正在变化，将等待下一次保存：%s", exc
                )
                return
            allowed_statuses = {
                "waiting_callback",
                "waiting_auto_decision",
                "waiting_ratio",
                "waiting_margin",
            }
            for fingerprint_key, pending in pending_items:
                if not isinstance(pending, PendingEntry):
                    continue
                operation = pending.operation
                action_label = str(pending.action_label or "").strip()
                if action_label not in {"开仓", "补仓"} or not operation.is_opening:
                    continue
                target_price = _decimal(pending.target_price)
                if not target_price.is_finite() or target_price <= 0:
                    continue
                fingerprint = str(operation.fingerprint or fingerprint_key or "").strip()
                if not fingerprint:
                    continue
                state = order_state_items.get(fingerprint_key)
                if not isinstance(state, dict):
                    state = order_state_items.get(fingerprint)
                if not isinstance(state, dict):
                    state = {}
                status = str(state.get("status") or "").strip().lower()
                # _process_pending_entries 会在执行后才移除内存项；若在
                # 这段窗口内正好保存到“filled/unknown”，不要把已结束项
                # 写回磁盘，否则重启可能重复处理。
                if status and status not in allowed_statuses:
                    continue
                if not status:
                    status = "waiting_callback"
                entry_mode = str(
                    state.get("entry_mode")
                    or follow_ctx.get("entry_mode")
                    or "callback"
                ).strip().lower()
                if entry_mode not in {"callback", "auto"}:
                    entry_mode = "callback"
                try:
                    entry_revision = max(
                        0, int(_decimal(state.get("entry_revision") or "0"))
                    )
                except (TypeError, ValueError, InvalidOperation, OverflowError):
                    entry_revision = 0
                fixed_minute_reserved = (
                    "1"
                    if str(state.get("fixed_minute_reserved") or "0")
                    .strip()
                    .lower()
                    in {"1", "true", "yes"}
                    else "0"
                )
                pending_payload.append(
                    {
                        "fingerprint": fingerprint,
                        "target_price": format(target_price, "f"),
                        "action_label": action_label,
                        "status": status,
                        "entry_mode": entry_mode,
                        "entry_revision": entry_revision,
                        "fixed_minute_reserved": fixed_minute_reserved,
                        "operation": operation_history_record(
                            operation, "", action_label
                        ),
                    }
                )
        pnl_orders_payload: list[dict[str, Any]] = []
        pending_pnl_orders = follow_ctx.get("pending_pnl_orders")
        if isinstance(pending_pnl_orders, dict):
            try:
                pending_pnl_items = list(pending_pnl_orders.items())
            except RuntimeError as exc:
                logging.warning("保存跟单盈亏待同步队列时列表正在变化：%s", exc)
                pending_pnl_items = []
            for pending_key, raw_entry in pending_pnl_items[-5000:]:
                if not isinstance(raw_entry, dict):
                    continue
                symbol = str(raw_entry.get("symbol") or "").strip().upper()
                if not _is_valid_symbol(symbol):
                    continue
                entry = {
                    "pending_key": str(pending_key or "")[:200],
                    "symbol": symbol,
                    "source_id": str(raw_entry.get("source_id") or "")[:64],
                    "direction": str(raw_entry.get("direction") or "")[:16],
                    "target_fingerprint": str(
                        raw_entry.get("target_fingerprint") or ""
                    )[:160],
                    "position_key": str(raw_entry.get("position_key") or "")[:160],
                    "order_id": str(raw_entry.get("order_id") or "")[:32],
                    "client_order_id": str(
                        raw_entry.get("client_order_id") or ""
                    )[:64],
                    "client_algo_id": str(
                        raw_entry.get("client_algo_id") or ""
                    )[:64],
                    "algo_id": str(raw_entry.get("algo_id") or "")[:32],
                    "algo_created_at_ms": _nonnegative_int(
                        raw_entry.get("algo_created_at_ms")
                    ),
                    "order_status": str(raw_entry.get("order_status") or "")[:32].upper(),
                    "kind": (
                        "trailing"
                        if raw_entry.get("kind") == "trailing"
                        else "signal"
                    ),
                    "attempts": _nonnegative_int(raw_entry.get("attempts")),
                    # monotonic 时间不能跨重启；这里保存 Unix 毫秒退避点。
                    "next_retry_at_ms": _nonnegative_int(
                        raw_entry.get("next_retry_at_ms")
                    ),
                    "last_error": str(raw_entry.get("last_error") or "")[:500],
                }
                if entry["pending_key"]:
                    pnl_orders_payload.append(entry)

        payload = {
            "version": 6,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "positions": positions_payload,
            "owners": owners_payload,
            "pending_entries": pending_payload,
            "pnl_orders": pnl_orders_payload,
        }
        temporary_file = FOLLOW_STATE_FILE.with_name(
            FOLLOW_STATE_FILE.name + ".tmp"
        )
        try:
            with self._follow_state_lock:
                temporary_file.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
                temporary_file.replace(FOLLOW_STATE_FILE)
        except OSError as exc:
            logging.warning("保存受管仓位状态失败：%s", exc)

    @staticmethod
    def _signal_time(operation: Operation) -> int:
        try:
            return max(int(operation.order_time), int(operation.order_update_time))
        except (TypeError, ValueError, OverflowError):
            return 0

    def _ensure_signal_history_state(self) -> None:
        """为嵌入调用/离线测试补齐信号日志容器。"""
        state = self.__dict__
        if not isinstance(state.get("_signal_history"), dict):
            self._signal_history = {}
        if not isinstance(state.get("_signal_history_labels"), dict):
            self._signal_history_labels = {}
        if not isinstance(state.get("_follow_results"), dict):
            self._follow_results = {}
        if state.get("_signal_history_lock") is None:
            self._signal_history_lock = threading.RLock()

    @staticmethod
    def _carry_operation_local_metrics(
        incoming: Operation, previous: Operation | None
    ) -> Operation:
        """接口刷新同一信号时保留本地比例与我方盈亏审计字段。"""
        if previous is None:
            return incoming
        incoming_has_pnl_metrics = bool(
            incoming.follower_pnl_event_count > 0
            or incoming.follower_pnl_pending_count > 0
            or incoming.follower_pnl_order_keys
        )
        return replace(
            incoming,
            leader_ratio_pct=(
                incoming.leader_ratio_pct
                if incoming.leader_ratio_pct is not None
                else previous.leader_ratio_pct
            ),
            follower_realized_pnl=(
                incoming.follower_realized_pnl
                if incoming_has_pnl_metrics
                else previous.follower_realized_pnl
            ),
            follower_pnl_event_count=(
                incoming.follower_pnl_event_count
                if incoming_has_pnl_metrics
                else previous.follower_pnl_event_count
            ),
            follower_trailing_count=(
                incoming.follower_trailing_count
                if incoming_has_pnl_metrics
                else previous.follower_trailing_count
            ),
            follower_pnl_pending_count=(
                incoming.follower_pnl_pending_count
                if incoming_has_pnl_metrics
                else previous.follower_pnl_pending_count
            ),
            follower_pnl_order_keys=tuple(
                dict.fromkeys(
                    previous.follower_pnl_order_keys
                    + incoming.follower_pnl_order_keys
                )
            ),
        )

    @staticmethod
    def _follow_text_indicates_filled(text: str) -> bool:
        """判断旧版/当前版跟单结果文本是否明确表示已成交。"""
        text = str(text or "")
        return "FILLED" in text.upper() or "已成交" in text or "核对成交" in text

    def _derive_legacy_recovery_positions(
        self, sources: list[LeadSource], baseline_operations: list[Operation]
    ) -> dict[str, SessionPosition]:
        """从旧版信号日志推断仍在场的带单仓位。

        只采纳历史中明确记录过已成交跟单的开仓/补仓，并不会因为普通历史
        开仓记录而接管账户持仓；这样可兼容旧版没有 ``follow_state.json`` 的
        情况，同时尽量避免误认手动仓位。
        """
        self._ensure_signal_history_state()
        source_by_id = {source.portfolio_id: source for source in sources}
        single_source = sources[0] if len(sources) == 1 else None
        with self._signal_history_lock:
            all_operations: dict[str, Operation] = dict(self._signal_history)
            follow_results = dict(self._follow_results)
        for operation in baseline_operations:
            all_operations[operation.fingerprint] = operation
        ordered: list[Operation] = []
        for operation in all_operations.values():
            source_id = str(operation.source_id or "").strip()
            source = source_by_id.get(source_id) if source_id else None
            if not source_id:
                # 旧版单来源日志可能完全没有 source_id；只有当前确实
                # 只有一个来源时才能安全归属。多来源模式无法猜测来源，
                # 直接跳过该行，不能让启动恢复因 source 未定义而崩溃。
                if single_source is None:
                    continue
                source = single_source
                source_id = source.portfolio_id
            if operation.source_id != source_id or not operation.source_label:
                operation = replace(
                    operation,
                    source_id=source_id,
                    source_label=(source.label if source is not None else source_id),
                )
            ordered.append(operation)
        ordered.sort(
            key=lambda item: (
                item.order_time,
                item.order_update_time,
                item.fingerprint,
            )
        )

        states: dict[str, SessionPosition] = {}
        followed_open_keys: set[str] = set()
        for operation in ordered:
            direction = operation.position_direction
            quantity = _decimal(operation.executed_qty)
            if direction not in {"LONG", "SHORT"} or not quantity.is_finite() or quantity <= 0:
                continue
            key = f"{operation.source_id}|{operation.symbol}|{direction}"
            timestamp = self._signal_time(operation)
            position = states.get(key)
            if operation.is_opening:
                if position is None:
                    position = SessionPosition(recovered=True)
                    states[key] = position
                previous_qty = max(_decimal(position.leader_qty), Decimal("0"))
                previous_entry = _decimal(position.leader_entry_price)
                if position.baseline_leader_notional <= 0:
                    first_notional = _decimal(operation.leader_notional)
                    if first_notional.is_finite() and first_notional > 0:
                        position.baseline_leader_notional = first_notional
                operation_price = _decimal(operation.avg_price)
                if previous_qty <= quantity_tolerance(previous_qty):
                    if operation_price.is_finite() and operation_price > 0:
                        position.leader_entry_price = operation_price
                elif operation_price.is_finite() and operation_price > 0:
                    if previous_entry.is_finite() and previous_entry > 0:
                        position.leader_entry_price = (
                            previous_qty * previous_entry
                            + quantity * operation_price
                        ) / (previous_qty + quantity)
                    else:
                        position.leader_entry_price = operation_price
                position.leader_qty += quantity
                position.last_signal_time = max(position.last_signal_time, timestamp)
                follow_text = follow_results.get(operation.fingerprint, "")
                if self._follow_text_indicates_filled(follow_text):
                    followed_open_keys.add(key)
                    position.latest_signal_fingerprint = operation.fingerprint
            elif operation.is_closing and position is not None:
                position.leader_qty = max(position.leader_qty - quantity, Decimal("0"))
                if position.leader_qty <= quantity_tolerance(position.leader_qty):
                    position.leader_qty = Decimal("0")
                    position.leader_entry_price = Decimal("0")
                position.last_signal_time = max(position.last_signal_time, timestamp)

        return {
            key: replace(position, follower_qty=Decimal("0"), recovered=True)
            for key, position in states.items()
            if position.leader_qty > quantity_tolerance(position.leader_qty)
            and key in followed_open_keys
        }

    def _fetch_open_positions_for_recovery(
        self,
        follow_ctx: dict[str, Any],
        candidate_keys: set[str],
    ) -> dict[str, Decimal] | None:
        """读取当前账户方向仓位；兼容旧测试交易客户端的逐项查询接口。"""
        trader = follow_ctx.get("trader")
        fetch_all = getattr(trader, "fetch_open_positions", None)
        if callable(fetch_all):
            result = fetch_all()
            if not isinstance(result, dict):
                raise BinanceApiError("账户持仓快照格式异常")
            positions: dict[str, Decimal] = {}
            for key, value in result.items():
                amount = _decimal(value)
                if (
                    isinstance(key, str)
                    and _is_valid_position_key(key)
                    and amount.is_finite()
                    and amount > 0
                ):
                    positions[key] = amount
            return positions
        fetch_one = getattr(trader, "fetch_position_qty", None)
        if not callable(fetch_one):
            return None
        positions = {}
        for candidate in sorted(candidate_keys):
            try:
                symbol, direction = candidate.split("|", 1)
                amount = _decimal(fetch_one(symbol, direction))
            except (TypeError, ValueError, BinanceApiError):
                raise
            if amount.is_finite() and amount > 0:
                positions[candidate] = amount
        return positions

    def _restore_pending_entries(
        self,
        sources: list[LeadSource],
        follow_ctx: dict[str, Any],
        recovered_keys: set[str],
    ) -> int:
        """恢复上次运行尚未触发的开/补仓等待项。

        等待回调和等待比例的信号没有交易所订单，不能从 Binance 重新查询；
        它们只在 ``follow_state.json`` 中保存。恢复时必须同时验证来源、方向、
        会话仓位和等待状态，避免损坏/过期记录在新来源配置下误下单。
        """
        persisted = getattr(self, "_persisted_follow_state", {})
        records = persisted.get("pending_entries") if isinstance(persisted, dict) else []
        if not isinstance(records, list) or not records:
            return 0
        source_by_id = {source.portfolio_id: source for source in sources}
        single_source = sources[0] if len(sources) == 1 else None
        pending_entries = follow_ctx.setdefault("pending_entries", {})
        order_states = follow_ctx.setdefault("order_states", {})
        source_owners = follow_ctx.setdefault("source_owners", {})
        if not isinstance(pending_entries, dict) or not isinstance(order_states, dict):
            return 0
        if not isinstance(source_owners, dict):
            source_owners = {}
            follow_ctx["source_owners"] = source_owners

        allowed_statuses = {
            "waiting_callback",
            "waiting_auto_decision",
            "waiting_ratio",
            "waiting_margin",
        }
        restored = 0
        skipped = 0
        for record in records:
            if not isinstance(record, dict):
                skipped += 1
                continue
            operation_record = record.get("operation")
            if not isinstance(operation_record, dict):
                # 兼容早期试验版把 Operation 字段直接放在 pending 项顶层的格式。
                operation_record = record
            operation = operation_from_history_record(operation_record)
            if operation is None:
                skipped += 1
                continue

            source_id = str(operation.source_id or record.get("source_id") or "").strip()
            if not source_id and single_source is not None:
                source_id = single_source.portfolio_id
            source = source_by_id.get(source_id)
            if source is None:
                # 当前已删除/未启用的来源不能继续执行旧等待项。
                skipped += 1
                continue
            if operation.source_id != source_id or not operation.source_label:
                operation = replace(
                    operation,
                    source_id=source_id,
                    source_label=(operation.source_label or source.label),
                )

            action_label = str(
                record.get("action_label")
                or operation_record.get("action_label")
                or ""
            ).strip()
            if action_label not in {"开仓", "补仓"} or not operation.is_opening:
                skipped += 1
                continue
            saved_fingerprint = str(record.get("fingerprint") or "").strip()
            if saved_fingerprint and saved_fingerprint != operation.fingerprint:
                skipped += 1
                continue
            position_key = self._session_position_key(operation)
            position = (
                follow_ctx.get("session_positions", {}).get(position_key)
                if position_key
                and isinstance(follow_ctx.get("session_positions"), dict)
                else None
            )
            if (
                not position_key
                or position_key not in recovered_keys
                or not isinstance(position, SessionPosition)
                or position.leader_qty <= quantity_tolerance(position.leader_qty)
            ):
                # 等待项由对应的带单开/补仓信号创建；若其会话仓位已经在
                # 启动恢复/停机期间平掉，就不能再把它当成新开仓执行。
                skipped += 1
                continue
            owner_key = self._position_owner_key(operation)
            owner = source_owners.get(owner_key) if owner_key else None
            if owner and owner != source_id:
                skipped += 1
                continue
            if owner_key:
                source_owners.setdefault(owner_key, source_id)

            target_price = _decimal(record.get("target_price"))
            if not target_price.is_finite() or target_price <= 0:
                target_price = _decimal(operation.avg_price)
            if not target_price.is_finite() or target_price <= 0:
                skipped += 1
                continue
            status = str(record.get("status") or "").strip().lower()
            if status not in allowed_statuses:
                # 订单执行期间崩溃时，内部保存可能已经把状态写成
                # filled/unknown；这些项已结束，绝不能在重启后重复下单。
                skipped += 1
                continue
            entry_mode = str(
                record.get("entry_mode") or follow_ctx.get("entry_mode") or "callback"
            ).strip().lower()
            if entry_mode not in {"callback", "auto"}:
                entry_mode = "callback"
            try:
                entry_revision = max(
                    0, int(_decimal(record.get("entry_revision") or "0"))
                )
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                entry_revision = 0
            fixed_minute_reserved = (
                "1"
                if str(record.get("fixed_minute_reserved") or "0")
                .strip()
                .lower()
                in {"1", "true", "yes"}
                else "0"
            )
            fingerprint = operation.fingerprint
            pending_entries[fingerprint] = PendingEntry(
                operation=operation,
                action_label=action_label,
                target_price=target_price,
            )
            order_states[fingerprint] = {
                "status": status,
                "entry_mode": entry_mode,
                "entry_revision": str(entry_revision),
                "fixed_minute_reserved": fixed_minute_reserved,
            }
            restored += 1

        if restored or skipped:
            logging.info(
                "恢复等待中的开/补仓信号：%d 条%s",
                restored,
                f"（跳过 {skipped} 条无效/已结束记录）" if skipped else "",
            )
        return restored

    def _restore_follow_state(
        self,
        sources: list[LeadSource],
        follow_ctx: dict[str, Any],
        baseline_operations: list[Operation],
    ) -> None:
        """恢复上次受管仓位，并为旧版状态建立安全的减/平接管候选。"""
        source_by_id = {source.portfolio_id: source for source in sources}
        single_source = sources[0] if len(sources) == 1 else None
        session_positions: dict[str, SessionPosition] = follow_ctx["session_positions"]
        source_owners: dict[str, str] = follow_ctx["source_owners"]
        source_labels = {
            source.portfolio_id: source.label for source in sources
        }
        follow_ctx["source_labels"] = source_labels
        pending_pnl_orders: dict[str, dict[str, Any]] = {}
        persisted_pnl_orders = self._persisted_follow_state.get("pnl_orders", [])
        if isinstance(persisted_pnl_orders, list):
            for record in persisted_pnl_orders:
                if not isinstance(record, dict):
                    continue
                symbol = str(record.get("symbol") or "").strip().upper()
                if not _is_valid_symbol(symbol):
                    continue
                pending_key = str(record.get("pending_key") or "").strip()
                if not pending_key:
                    pending_key = self._pnl_order_key(
                        symbol,
                        order_id=record.get("order_id"),
                        client_order_id=record.get("client_order_id"),
                        client_algo_id=record.get("client_algo_id"),
                        algo_id=record.get("algo_id"),
                    )
                if not pending_key:
                    continue
                pending_pnl_orders[pending_key] = {
                    "symbol": symbol,
                    "source_id": str(record.get("source_id") or "").strip(),
                    "direction": str(record.get("direction") or "").strip().upper(),
                    "target_fingerprint": str(
                        record.get("target_fingerprint") or ""
                    ).strip(),
                    "position_key": str(record.get("position_key") or "").strip(),
                    "order_id": str(record.get("order_id") or "").strip(),
                    "client_order_id": str(
                        record.get("client_order_id") or ""
                    ).strip(),
                    "client_algo_id": str(
                        record.get("client_algo_id") or ""
                    ).strip(),
                    "algo_id": str(record.get("algo_id") or "").strip(),
                    "algo_created_at_ms": _nonnegative_int(
                        record.get("algo_created_at_ms")
                    ),
                    "order_status": str(record.get("order_status") or "")[:32].upper(),
                    "kind": (
                        "trailing"
                        if record.get("kind") == "trailing"
                        else "signal"
                    ),
                    "attempts": _nonnegative_int(record.get("attempts")),
                    # 启动后立即重试一次，不继承关机前剩余的退避等待。
                    "next_retry_at_ms": 0,
                    "last_error": str(record.get("last_error") or "")[:500],
                }
        follow_ctx["pending_pnl_orders"] = pending_pnl_orders
        pending_counts: dict[str, int] = {}
        for entry in pending_pnl_orders.values():
            target = str(entry.get("target_fingerprint") or "").strip()
            if target:
                pending_counts[target] = pending_counts.get(target, 0) + 1
        if pending_counts:
            with self._signal_history_lock:
                for target, count in pending_counts.items():
                    operation = self._signal_history.get(target)
                    if (
                        operation is not None
                        and operation.follower_pnl_pending_count < count
                    ):
                        self._signal_history[target] = replace(
                            operation, follower_pnl_pending_count=count
                        )
        recovered_keys: set[str] = set()
        persisted_positions = self._persisted_follow_state.get("positions", [])
        if not isinstance(persisted_positions, list):
            persisted_positions = []
        for record in persisted_positions:
            if not isinstance(record, dict):
                continue
            source_id = str(record.get("source_id") or "").strip()
            if not source_id and single_source is not None:
                source_id = single_source.portfolio_id
            source = source_by_id.get(source_id)
            if source is None:
                continue
            symbol = str(record.get("symbol") or "").strip().upper()
            direction = str(record.get("direction") or "").strip().upper()
            leader_qty = _decimal(record.get("leader_qty"))
            follower_qty = _decimal(record.get("follower_qty"))
            baseline_leader_notional = _decimal(
                record.get("baseline_leader_notional")
            )
            ratio_baseline_leader_notional = _decimal(
                record.get("ratio_baseline_leader_notional")
            )
            ratio_baseline_follower_notional = _decimal(
                record.get("ratio_baseline_follower_notional")
            )
            leader_entry_price = _decimal(record.get("leader_entry_price"))
            managed_entry_price = _decimal(record.get("managed_entry_price"))
            trailing_client_algo_id = str(
                record.get("trailing_client_algo_id") or ""
            ).strip()
            trailing_algo_id = str(record.get("trailing_algo_id") or "").strip()
            trailing_quantity = _decimal(record.get("trailing_quantity"))
            trailing_activate_price = _decimal(
                record.get("trailing_activate_price")
            )
            trailing_activation_pct = _decimal(
                record.get("trailing_activation_pct")
            )
            trailing_callback_rate = _decimal(
                record.get("trailing_callback_rate")
            )
            try:
                trailing_created_at_ms = max(
                    0, int(_decimal(record.get("trailing_created_at_ms")))
                )
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                trailing_created_at_ms = 0
            reentry_pending = _config_bool(record.get("reentry_pending"), False)
            reentry_target_price = _decimal(record.get("reentry_target_price"))
            reentry_fingerprint = str(record.get("reentry_fingerprint") or "").strip()
            reentry_status = str(record.get("reentry_status") or "").strip()
            latest_signal_fingerprint = str(
                record.get("latest_signal_fingerprint") or ""
            ).strip()
            try:
                reentry_generation = max(
                    0, int(_decimal(record.get("reentry_generation")))
                )
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                reentry_generation = 0
            try:
                last_signal_time = max(0, int(_decimal(record.get("last_signal_time"))))
            except (TypeError, ValueError, InvalidOperation, OverflowError):
                last_signal_time = 0
            if (
                not _is_valid_symbol(symbol)
                or direction not in {"LONG", "SHORT"}
                or not leader_qty.is_finite()
                or not follower_qty.is_finite()
                or not baseline_leader_notional.is_finite()
                or not ratio_baseline_leader_notional.is_finite()
                or not ratio_baseline_follower_notional.is_finite()
                or not leader_entry_price.is_finite()
                or not managed_entry_price.is_finite()
                or not trailing_quantity.is_finite()
                or not trailing_activate_price.is_finite()
                or not trailing_activation_pct.is_finite()
                or not trailing_callback_rate.is_finite()
                or not reentry_target_price.is_finite()
                or leader_qty < 0
                or follower_qty < 0
                or baseline_leader_notional < 0
                or ratio_baseline_leader_notional < 0
                or ratio_baseline_follower_notional < 0
                or leader_entry_price < 0
                or managed_entry_price < 0
                or trailing_quantity < 0
                or trailing_activate_price < 0
                or trailing_activation_pct < 0
                or trailing_callback_rate < 0
                or reentry_target_price < 0
                or leader_qty <= 0 and follower_qty <= 0
            ):
                continue
            key = f"{source_id}|{symbol}|{direction}"
            session_positions[key] = SessionPosition(
                leader_qty=leader_qty,
                follower_qty=follower_qty,
                last_signal_time=last_signal_time,
                recovered=True,
                baseline_leader_notional=baseline_leader_notional,
                ratio_baseline_leader_notional=ratio_baseline_leader_notional,
                ratio_baseline_follower_notional=ratio_baseline_follower_notional,
                leader_entry_price=leader_entry_price,
                managed_entry_price=managed_entry_price,
                trailing_client_algo_id=(
                    trailing_client_algo_id
                    if re.fullmatch(r"[.A-Z:/a-z0-9_-]{1,36}", trailing_client_algo_id)
                    else ""
                ),
                trailing_algo_id=(
                    trailing_algo_id if trailing_algo_id.isdigit() else ""
                ),
                trailing_quantity=trailing_quantity,
                trailing_activate_price=trailing_activate_price,
                trailing_activation_pct=trailing_activation_pct,
                trailing_callback_rate=trailing_callback_rate,
                trailing_created_at_ms=trailing_created_at_ms,
                reentry_pending=reentry_pending,
                reentry_target_price=reentry_target_price,
                reentry_fingerprint=(
                    reentry_fingerprint
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", reentry_fingerprint)
                    else ""
                ),
                reentry_status=reentry_status[:64],
                reentry_generation=reentry_generation,
                latest_signal_fingerprint=(
                    latest_signal_fingerprint[:160]
                    if re.fullmatch(
                        r"[A-Za-z0-9:_-]{1,160}", latest_signal_fingerprint
                    )
                    else ""
                ),
            )
            restored_position = session_positions[key]
            if restored_position.reentry_pending:
                if (
                    not restored_position.reentry_target_price.is_finite()
                    or restored_position.reentry_target_price <= 0
                ):
                    restored_position.reentry_target_price = leader_entry_price
                if (
                    restored_position.reentry_target_price.is_finite()
                    and restored_position.reentry_target_price > 0
                    and not restored_position.reentry_fingerprint
                ):
                    restored_position.reentry_fingerprint = self._reentry_fingerprint(
                        key, restored_position
                    )
                if (
                    not restored_position.reentry_target_price.is_finite()
                    or restored_position.reentry_target_price <= 0
                ):
                    self._clear_reentry(restored_position, "no_valid_leader_entry")
            recovered_keys.add(key)

        persisted_owners = self._persisted_follow_state.get("owners", {})
        if isinstance(persisted_owners, dict):
            for owner_key, source_id in persisted_owners.items():
                owner_key = str(owner_key or "").strip().upper()
                source_id = str(source_id or "").strip()
                if (
                    owner_key
                    and source_id in source_by_id
                    and any(
                        key.endswith("|" + owner_key)
                        for key in recovered_keys
                    )
                ):
                    source_owners[owner_key] = source_id

        legacy_keys: set[str] = set()
        legacy_positions = self._derive_legacy_recovery_positions(
            sources, baseline_operations
        )
        if not recovered_keys:
            for key, position in legacy_positions.items():
                session_positions[key] = position
                recovered_keys.add(key)
                legacy_keys.add(key)
        else:
            # 升级前生成的状态可能没有保存固定金额基准；从旧信号日志补齐，
            # 但不覆盖本次状态中已经存在的基准。
            for key in list(recovered_keys):
                position = session_positions.get(key)
                legacy_position = legacy_positions.get(key)
                if position is None or legacy_position is None:
                    continue
                if (
                    not position.baseline_leader_notional.is_finite()
                    or position.baseline_leader_notional <= 0
                ):
                    position.baseline_leader_notional = (
                        legacy_position.baseline_leader_notional
                    )
                if (
                    not position.leader_entry_price.is_finite()
                    or position.leader_entry_price <= 0
                ):
                    legacy_entry = _decimal(legacy_position.leader_entry_price)
                    if legacy_entry.is_finite() and legacy_entry > 0:
                        position.leader_entry_price = legacy_entry
                if position.reentry_pending:
                    if (
                        not position.reentry_target_price.is_finite()
                        or position.reentry_target_price <= 0
                    ):
                        position.reentry_target_price = _decimal(
                            position.leader_entry_price
                        )
                    if (
                        position.reentry_target_price.is_finite()
                        and position.reentry_target_price > 0
                        and not position.reentry_fingerprint
                    ):
                        position.reentry_fingerprint = self._reentry_fingerprint(
                            key, position
                        )

        for key in list(recovered_keys):
            position = session_positions.get(key)
            if (
                isinstance(position, SessionPosition)
                and not position.latest_signal_fingerprint
            ):
                position.latest_signal_fingerprint = (
                    self._latest_signal_fingerprint_for_position(key)
                )

        if recovered_keys:
            try:
                actual_positions = self._fetch_open_positions_for_recovery(
                    follow_ctx,
                    {
                        f"{key.split('|', 1)[1]}"
                        for key in recovered_keys
                    },
                )
            except Exception as exc:
                actual_positions = None
                logging.warning("读取当前账户持仓失败，保留已保存状态供平仓前复核：%s", exc)
            if actual_positions is not None:
                for key in list(recovered_keys):
                    try:
                        _source_id, symbol, direction = key.split("|", 2)
                    except ValueError:
                        continue
                    actual_qty = _decimal(actual_positions.get(f"{symbol}|{direction}"))
                    position = session_positions.get(key)
                    if position is None:
                        continue
                    if key in legacy_keys:
                        position.follower_qty = (
                            actual_qty if actual_qty.is_finite() and actual_qty > 0 else Decimal("0")
                        )
                        if position.follower_qty <= 0:
                            session_positions.pop(key, None)
                            recovered_keys.discard(key)
                    else:
                        # 已保存的 follower_qty 是程序曾经实际跟到的上限；
                        # 若账户当前更少，只能按更少的数量尝试平仓，绝不扩大到手动仓位。
                        if actual_qty.is_finite() and actual_qty >= 0:
                            position.follower_qty = min(position.follower_qty, actual_qty)

        # 等待回调/比例的开仓信号必须在恢复仓位之后再装回：这样可以确认
        # 它对应的来源锁和带单端会话仓位仍然存在；若停机期间已经收到平仓，
        # 后面的基线接管逻辑会先取消该等待项。
        restored_pending_count = self._restore_pending_entries(
            sources, follow_ctx, recovered_keys
        )

        for key in list(recovered_keys):
            position = session_positions.get(key)
            if position is None:
                recovered_keys.discard(key)
                continue
            try:
                _source_id, symbol, direction = key.split("|", 2)
            except ValueError:
                recovered_keys.discard(key)
                continue
            if position.leader_qty > quantity_tolerance(position.leader_qty):
                source_owners.setdefault(f"{symbol}|{direction}", _source_id)

        follow_ctx["recovered_position_keys"] = recovered_keys
        follow_ctx["follow_state_initialized"] = True
        if recovered_keys:
            logging.info(
                "已恢复 %d 个受管仓位；启动基线中的历史开仓/补仓不会回放，"
                "仅接管其后的减仓/平仓信号",
                len(recovered_keys),
            )
            self._events.put(
                {
                    "type": "status",
                "text": f"已恢复 {len(recovered_keys)} 个受管仓位，仅接管后续减仓/平仓。",
            }
        )
        if restored_pending_count:
            self._events.put(
                {
                    "type": "status",
                    "text": f"已恢复 {restored_pending_count} 条等待回调/比例信号，继续等待触发。",
                }
            )
        self._save_follow_state(follow_ctx)

    def _recover_baseline_closes(
        self,
        baseline_operations: list[Operation],
        follow_ctx: dict[str, Any],
    ) -> list[tuple[Operation, str]]:
        """执行停机期间已出现在启动首屏、且晚于保存状态的减/平信号。"""
        recovered_keys = follow_ctx.get("recovered_position_keys")
        if not isinstance(recovered_keys, set) or not recovered_keys:
            return []
        results: list[tuple[Operation, str]] = []
        cancelled_pending = False
        for operation in sorted(
            baseline_operations,
            key=lambda item: (item.order_time, item.order_update_time, item.fingerprint),
        ):
            key = self._session_position_key(operation)
            if key not in recovered_keys:
                continue
            position = follow_ctx["session_positions"].get(key)
            if position is None or not position.recovered:
                continue
            signal_time = self._signal_time(operation)
            if signal_time <= position.last_signal_time:
                continue
            # 停机期间出现的开仓/补仓只更新带单端累计数量，绝不回放 follower
            # 下单；这样后续停机期间的部分减仓仍能按正确比例计算。
            if operation.is_opening:
                if operation.executed_qty.is_finite() and operation.executed_qty > 0:
                    previous_qty = max(_decimal(position.leader_qty), Decimal("0"))
                    previous_entry = _decimal(position.leader_entry_price)
                    operation_price = _decimal(operation.avg_price)
                    if previous_qty <= quantity_tolerance(previous_qty):
                        if operation_price.is_finite() and operation_price > 0:
                            position.leader_entry_price = operation_price
                    elif operation_price.is_finite() and operation_price > 0:
                        if previous_entry.is_finite() and previous_entry > 0:
                            position.leader_entry_price = (
                                previous_qty * previous_entry
                                + operation.executed_qty * operation_price
                            ) / (previous_qty + operation.executed_qty)
                        else:
                            position.leader_entry_price = operation_price
                    position.leader_qty += operation.executed_qty
                    position.last_signal_time = signal_time
                continue
            if not operation.is_closing:
                continue
            if (
                not operation.executed_qty.is_finite()
                or operation.executed_qty <= 0
            ):
                continue
            if position.leader_qty <= 0:
                continue
            owner = follow_ctx["source_owners"].get(
                self._position_owner_key(operation) or ""
            )
            if owner and owner != operation.source_id:
                continue
            action_label = (
                "全部平仓"
                if operation.executed_qty
                >= position.leader_qty - quantity_tolerance(position.leader_qty)
                else "减仓"
            )
            # 停机期间若带单者已经减/平仓，恢复的回调开/补仓不能再于
            # 重启后触发；先取消并更新其持久化跟单结果，避免“已平仓后又开回去”。
            cancelled = self._cancel_pending_entries_for_close(operation, follow_ctx)
            if cancelled:
                cancelled_pending = True
                cancelled_text = f"已取消等待回调：带单者已{action_label}"
                with self._signal_history_lock:
                    for pending in cancelled:
                        self._follow_results[pending.operation.fingerprint] = (
                            cancelled_text
                        )
                logging.info(
                    "重启接管取消 %d 条等待回调（来源 %s，%s）：%s",
                    len(cancelled),
                    operation.source_id,
                    operation.symbol,
                    cancelled_text,
                )
            text = self._execute_follow(
                operation,
                action_label,
                follow_ctx,
                advance_leader_position=True,
            )
            logging.info(
                "重启接管（来源 %s）%s %s：%s",
                operation.source_id,
                operation.symbol,
                action_label,
                text,
            )
            results.append((operation, text))
        if cancelled_pending:
            self._save_signal_history()
        if results or cancelled_pending:
            self._save_follow_state(follow_ctx)
        return results

    def _load_signal_history(self) -> None:
        """加载跨次启动保留的信号日志；损坏或不兼容的行安全跳过。"""
        self._ensure_signal_history_state()
        try:
            loaded = json.loads(SIGNAL_HISTORY_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            logging.warning("读取信号日志失败，将从空列表开始：%s", exc)
            return

        if isinstance(loaded, list):
            records = loaded
        elif isinstance(loaded, dict):
            records = (
                loaded.get("signals")
                or loaded.get("operations")
                or loaded.get("history")
                or []
            )
        else:
            records = []
        if not isinstance(records, list):
            records = []

        skipped = 0
        with self._signal_history_lock:
            # 旧版本可能已经把同一公开订单的多次字段更新按不同完整指纹
            # 保存下来。启动加载时也按稳定身份去重，避免重复行占满每个来源
            # 的“最新一页”；保留排序键更新的一条，并继承旧的跟单状态。
            identity_to_fingerprint: dict[tuple[str, ...], str] = {}
            for record in records:
                operation = operation_from_history_record(record)
                if operation is None:
                    skipped += 1
                    continue
                operation_key = self._operation_identity(operation)
                carried_follow = ""
                carried_label = ""
                if operation_key is not None:
                    old_fingerprint = identity_to_fingerprint.get(operation_key)
                    if old_fingerprint and old_fingerprint != operation.fingerprint:
                        old_operation = self._signal_history.get(old_fingerprint)
                        if old_operation is not None:
                            if _operation_history_key(old_operation) >= _operation_history_key(
                                operation
                            ):
                                # 当前记录比已加载版本旧，忽略它；后续仍会
                                # 使用已保存的最新标签/跟单结果。
                                continue
                            operation = self._carry_operation_local_metrics(
                                operation, old_operation
                            )
                            carried_follow = self._follow_results.pop(
                                old_fingerprint, ""
                            )
                            carried_label = self._signal_history_labels.pop(
                                old_fingerprint, ""
                            )
                            self._signal_history.pop(old_fingerprint, None)
                    identity_to_fingerprint[operation_key] = operation.fingerprint
                existing = self._signal_history.get(operation.fingerprint)
                operation = self._carry_operation_local_metrics(operation, existing)
                if existing is None or _operation_history_key(operation) >= _operation_history_key(existing):
                    self._signal_history[operation.fingerprint] = operation
                action_label = str(record.get("action_label") or "").strip() if isinstance(record, dict) else ""
                if carried_label and not action_label:
                    action_label = carried_label
                if action_label and not self._signal_history_labels.get(operation.fingerprint):
                    self._signal_history_labels[operation.fingerprint] = action_label
                follow_text = str(record.get("follow") or "").strip() if isinstance(record, dict) else ""
                if carried_follow and not follow_text:
                    follow_text = carried_follow
                if follow_text and not self._follow_results.get(operation.fingerprint):
                    self._follow_results[operation.fingerprint] = follow_text

            # 兼容早期只保存了原始操作、没有业务标签的日志。
            computed_labels = classify_operations(list(self._signal_history.values()))
            for fingerprint, action_label in computed_labels.items():
                self._signal_history_labels.setdefault(fingerprint, action_label)
        if self._signal_history:
            logging.info(
                "已恢复 %d 条信号日志%s",
                len(self._signal_history),
                f"（跳过 {skipped} 条无效记录）" if skipped else "",
            )

    def _save_signal_history(self) -> None:
        """原子写入结构化信号日志，避免程序中断留下半个 JSON 文件。"""
        self._ensure_signal_history_state()
        with self._signal_history_lock:
            operations = sorted(
                list(self._signal_history.values()),
                key=_operation_history_key,
                reverse=True,
            )
            labels = dict(self._signal_history_labels)
            follow_results = dict(self._follow_results)
            records: list[dict[str, Any]] = []
            for operation in operations:
                records.append(
                    operation_history_record(
                        operation,
                        follow_results.get(operation.fingerprint, ""),
                        labels.get(operation.fingerprint, ""),
                    )
                )
            payload = {
                "version": 1,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "signals": records,
            }
            temporary_file = SIGNAL_HISTORY_FILE.with_name(
                SIGNAL_HISTORY_FILE.name + ".tmp"
            )
            try:
                temporary_file.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
                temporary_file.replace(SIGNAL_HISTORY_FILE)
            except OSError as exc:
                logging.warning("保存信号日志失败：%s", exc)

    def _history_operations(self) -> list[Operation]:
        self._ensure_signal_history_state()
        with self._signal_history_lock:
            operations = list(self._signal_history.values())
        return sorted(operations, key=_operation_history_key, reverse=True)

    def _display_history_operations(self) -> list[Operation]:
        """只显示每个带单来源最新一页，完整历史仍保存在日志和导出中。"""
        displayed: list[Operation] = []
        source_counts: dict[str, int] = {}
        for operation in self._history_operations():
            # 旧版记录可能没有 source_id；将其视为同一个来源，避免旧日志
            # 在界面上无限增长。当前多来源记录均带有各自的来源 ID。
            source_id = str(operation.source_id or "").strip() or "__legacy__"
            count = source_counts.get(source_id, 0)
            if count >= HISTORY_PAGE_SIZE:
                continue
            displayed.append(operation)
            source_counts[source_id] = count + 1
        return displayed

    def _merge_signal_history(
        self, operations: list[Operation], labels: dict[str, str]
    ) -> bool:
        """把最新接口窗口合并到持久日志，不因接口分页而丢失更早记录。"""
        self._ensure_signal_history_state()
        changed = False
        with self._signal_history_lock:
            for operation in operations:
                # 旧版本的默认来源记录可能没有备注；仅对默认 ID 做安全迁移。
                if operation.source_id == DEFAULT_LEAD_PORTFOLIO_ID and (
                    not operation.source_label
                    or operation.source_label == DEFAULT_LEAD_PORTFOLIO_ID
                ):
                    operation = replace(
                        operation,
                        source_label=(
                            f"{DEFAULT_LEAD_NOTE} ({DEFAULT_LEAD_PORTFOLIO_ID})"
                        ),
                    )
                operation_key = self._operation_identity(operation)
                duplicate_items = []
                if operation_key is not None:
                    duplicate_items = [
                        (fingerprint, previous_operation)
                        for fingerprint, previous_operation in self._signal_history.items()
                        if fingerprint != operation.fingerprint
                        and self._operation_identity(previous_operation) == operation_key
                    ]
                    if duplicate_items:
                        latest_existing = max(
                            (previous_operation for _fingerprint, previous_operation in duplicate_items),
                            key=_operation_history_key,
                        )
                        if _operation_history_key(latest_existing) > _operation_history_key(
                            operation
                        ):
                            # 接口本轮返回了同一订单较旧的版本；保留已保存的
                            # 最新数量/均价，不让历史行回退。
                            continue
                        operation = self._carry_operation_local_metrics(
                            operation, latest_existing
                        )
                        for old_fingerprint, _old_operation in duplicate_items:
                            old_follow = self._follow_results.pop(old_fingerprint, "")
                            old_label = self._signal_history_labels.pop(
                                old_fingerprint, ""
                            )
                            self._signal_history.pop(old_fingerprint, None)
                            if old_follow and not self._follow_results.get(
                                operation.fingerprint
                            ):
                                self._follow_results[operation.fingerprint] = old_follow
                            if old_label and not labels.get(operation.fingerprint):
                                labels[operation.fingerprint] = old_label
                            changed = True
                previous = self._signal_history.get(operation.fingerprint)
                operation = self._carry_operation_local_metrics(operation, previous)
                if previous != operation:
                    self._signal_history[operation.fingerprint] = operation
                    changed = True
                action_label = str(labels.get(operation.fingerprint) or "").strip()
                if action_label and not self._signal_history_labels.get(operation.fingerprint):
                    self._signal_history_labels[operation.fingerprint] = action_label
                    changed = True
        return changed

    def _export_xlsx(self) -> None:
        """将当前（含跨次启动恢复的）信号列表导出为 Excel 工作簿。"""
        self._ensure_signal_history_state()
        operations = self._history_operations()
        if not operations:
            messagebox.showinfo("暂无信号", "当前没有可导出的信号记录。", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出信号列表",
            defaultextension=".xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx"), ("所有文件", "*.*")],
            initialfile=f"signal_history_{datetime.now():%Y%m%d_%H%M%S}.xlsx",
        )
        if not path:
            return

        with self._signal_history_lock:
            labels = dict(self._signal_history_labels)
            follow_results = dict(self._follow_results)
        for fingerprint, action_label in classify_operations(operations).items():
            labels.setdefault(fingerprint, action_label)
        headers = [
            "操作时间",
            "信号来源/备注",
            "交易对",
            "操作",
            "订单类型",
            "成交数量",
            "成交均价",
            "带单比例",
            "资金变化（USDT名义）",
            "带单者盈亏",
            "跟单盈亏",
            "跟单状态",
        ]
        rows: list[list[Any]] = []
        for operation in operations:
            action_label = labels.get(operation.fingerprint) or operation.action
            values = operation.table_values(action_label)
            source = operation.source_label or operation.source_id or "—"
            capital = (
                operation.capital_change(action_label)
                if operation.is_opening or operation.is_closing
                else None
            )
            pnl = (
                None
                if action_label in REALIZED_PNL_HIDDEN_ACTIONS
                else operation.total_pnl
            )
            rows.append(
                [
                    values[0],
                    source,
                    values[1],
                    values[2],
                    values[3],
                    operation.executed_qty,
                    operation.avg_price,
                    operation.leader_ratio_pct,
                    capital,
                    pnl,
                    operation.follower_pnl_text(),
                    follow_results.get(operation.fingerprint, ""),
                ]
            )
        try:
            write_signal_history_xlsx(path, headers, rows)
        except OSError as exc:
            logging.warning("导出信号列表失败：%s", exc)
            messagebox.showerror("导出失败", f"无法写入 Excel 文件：{exc}", parent=self)
            return
        except Exception as exc:
            logging.exception("导出信号列表时发生异常")
            messagebox.showerror("导出失败", f"生成 Excel 文件失败：{exc}", parent=self)
            return
        logging.info("已导出 %d 条信号到 %s", len(rows), path)
        messagebox.showinfo("导出完成", f"已导出 {len(rows)} 条信号记录。", parent=self)

    def _fit_tree_columns(self) -> None:
        """按表头和当前可见字段的最长实际像素宽度收紧每一列。"""
        padding = 28
        rows = self.tree.get_children()
        for column, (label, anchor) in self._tree_column_specs.items():
            width = self._tree_heading_font.measure(label)
            for item in rows:
                width = max(width, self._tree_body_font.measure(str(self.tree.set(item, column))))
            self.tree.column(column, width=width + padding, anchor=anchor, stretch=False)

    def _render_operations(
        self, operations: list[Operation], new_ids: list[str], labels: dict[str, str] | None = None
    ) -> None:
        self._ensure_signal_history_state()
        incoming_labels = dict(labels or classify_operations(operations))
        if self._merge_signal_history(operations, incoming_labels):
            self._save_signal_history()
        self._new_ids.update(new_ids)
        display_operations = self._display_history_operations()
        with self._signal_history_lock:
            display_labels = dict(self._signal_history_labels)
            display_follow_results = dict(self._follow_results)
        # 理论上 _merge_signal_history 已覆盖这些新标签；这里保留兜底，
        # 以免第三方测试/旧事件只带 operations 而没有触发持久化标签。
        for fingerprint, action_label in classify_operations(display_operations).items():
            display_labels.setdefault(fingerprint, action_label)
        for item in self.tree.get_children():
            self.tree.delete(item)
        for operation in display_operations:
            action_label = display_labels.get(operation.fingerprint)
            table_values = operation.table_values(action_label)
            tags = ["new" if operation.fingerprint in self._new_ids else "history"]
            # Treeview 原生只能按行设置前景色，因此盈亏颜色作用于该行；
            # 盈亏 tag 放在最后，覆盖历史灰色，而新/历史仍由背景色区分。
            if action_label not in REALIZED_PNL_HIDDEN_ACTIONS:
                if operation.total_pnl > 0:
                    tags.append("pnl_profit")
                elif operation.total_pnl < 0:
                    tags.append("pnl_loss")
            self.tree.insert(
                "",
                "end",
                iid=operation.fingerprint,
                values=(
                    table_values[0],
                    operation.source_label or operation.source_id or "—",
                )
                + table_values[1:]
                + (display_follow_results.get(operation.fingerprint, ""),),
                tags=tuple(tags),
            )
        self._fit_tree_columns()

    def _load_log_view(self) -> None:
        """将已有 app.log 加载到日志页；后续记录由 logging handler 实时追加。"""
        # 控件创建前产生的启动日志已经写入文件。清掉队列中的同一批记录，
        # 避免首次打开日志页时把启动日志显示两遍。
        while True:
            try:
                self._log_queue.get_nowait()
            except queue.Empty:
                break
        log_chunks: list[str] = []
        # 轮转日志也一并加载，按 .3 → .1 → 当前文件的顺序拼接；这样
        # 日志页不会因为达到 1MB 轮转就看不到较早的操作记录。
        for path in [
            APP_DIR / "app.log.3",
            APP_DIR / "app.log.2",
            APP_DIR / "app.log.1",
            APP_DIR / "app.log",
        ]:
            try:
                chunk = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if chunk:
                log_chunks.append(chunk.rstrip("\n"))
        text = "\n".join(log_chunks)
        if text:
            text += "\n"
        if text:
            lines = text.splitlines()
            if len(lines) > LOG_VIEW_MAX_LINES:
                text = "\n".join(lines[-LOG_VIEW_MAX_LINES:]) + "\n"
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        if text:
            self.log_text.insert(tk.END, text)
        self.log_text.configure(state="disabled")
        self.log_text.see(tk.END)

    def _append_log_line(self, line: str) -> None:
        """在 Tk 主线程追加一条日志，并限制控件内存中的行数。"""
        try:
            if not self.log_text.winfo_exists():
                return
            self.log_text.configure(state="normal")
            self.log_text.insert(tk.END, str(line).rstrip("\n") + "\n")
            try:
                line_count = int(self.log_text.index("end-1c").split(".")[0])
                if line_count > LOG_VIEW_MAX_LINES:
                    first_keep = line_count - LOG_VIEW_MAX_LINES
                    self.log_text.delete("1.0", f"{first_keep}.0")
            except (tk.TclError, ValueError):
                pass
            self.log_text.configure(state="disabled")
            self.log_text.see(tk.END)
        except tk.TclError:
            # 窗口正在关闭时，日志线程不能影响监控线程。
            pass

    def _drain_log_queue(self) -> None:
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log_line(line)

    def _drain_events(self) -> None:
        self._ensure_signal_history_state()
        self._drain_log_queue()
        source_margin_display_dirty = False
        try:
            while True:
                event = self._events.get_nowait()
                kind = event.get("type")
                if kind == "operations":
                    source_margin_display_dirty = True
                    self._render_operations(
                        event["operations"], event.get("new_ids", []), event.get("labels")
                    )
                elif kind == "status":
                    source_margin_display_dirty = True
                    self._set_status(event["text"])
                    if event.get("new_count"):
                        self.bell()
                elif kind == "warning":
                    self._set_status(event["text"], error=True)
                elif kind == "error":
                    self._set_status(event["text"], error=True)
                elif kind == "follow_result":
                    source_margin_display_dirty = True
                    fingerprint = event["fingerprint"]
                    with self._signal_history_lock:
                        self._follow_results[fingerprint] = event["text"]
                        known_signal = fingerprint in self._signal_history
                    if known_signal:
                        self._save_signal_history()
                    if self.tree.exists(fingerprint):
                        self.tree.set(fingerprint, "follow", event["text"])
                        self._fit_tree_columns()
                elif kind == "margins":
                    source_margin_display_dirty = True
                    self._render_margins(event)
                elif kind == "stopped":
                    source_margin_display_dirty = True
                    self._running = False
                    if hasattr(self, "monitor_chip_var"):
                        self.monitor_chip_var.set(self._tr("idle"))
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    for widget in self._source_widgets + self._follow_widgets:
                        widget.configure(state="normal")
                    # 模式相关输入框需要恢复为各自应有状态，而不是全部强制可编辑。
                    self._update_open_amount_controls()
                    self._update_trailing_controls()
                    if self._stop_event.is_set():
                        self._set_status("监控已停止。")
        except queue.Empty:
            pass
        finally:
            if source_margin_display_dirty:
                try:
                    self._refresh_source_margin_display()
                except (AttributeError, tk.TclError):
                    pass
            if self.winfo_exists():
                self.after(100, self._drain_events)

    def _set_status(self, text: str, error: bool = False) -> None:
        self.status_var.set(text)
        self.status_label.configure(style="Danger.TLabel" if error else "Status.TLabel")

    def _schedule_runtime_settings_update(self, _event: tk.Event | None = None) -> None:
        """直接键入参数时防抖提交，避免每个字符都触发条件单重建。"""
        pending = self._runtime_settings_after_id
        if pending:
            try:
                self.after_cancel(pending)
            except tk.TclError:
                pass
        self._runtime_settings_after_id = self.after(
            450, self._apply_runtime_settings_from_gui
        )

    def _runtime_setting_focus_out(self, _event: tk.Event | None = None) -> None:
        """回车或离开输入框时立即提交参数。"""
        self._runtime_setting_control_changed()

    def _runtime_setting_control_changed(self) -> None:
        pending = self._runtime_settings_after_id
        if pending:
            try:
                self.after_cancel(pending)
            except tk.TclError:
                pass
            self._runtime_settings_after_id = None
        self._apply_runtime_settings_from_gui()

    def _open_amount_mode_changed(self) -> None:
        self._update_open_amount_controls()
        self._sync_segment_controls()
        self._runtime_setting_control_changed()

    def _trailing_setting_toggle_changed(self) -> None:
        self._update_trailing_controls()
        self._runtime_setting_control_changed()

    @staticmethod
    def _runtime_decimal(
        raw: Any,
        label: str,
        minimum: Decimal,
        maximum: Decimal | None = None,
        *,
        minimum_inclusive: bool = False,
        maximum_inclusive: bool = True,
    ) -> Decimal:
        text = str(raw or "").strip().replace("%", "").replace("USDT", "")
        text = text.replace("×", "").replace("x", "").strip()
        try:
            value = Decimal(text)
        except (InvalidOperation, ValueError):
            raise ValueError(f"{label}必须是有效数字") from None
        if not value.is_finite():
            raise ValueError(f"{label}必须是有限数字")
        below_minimum = value < minimum if minimum_inclusive else value <= minimum
        if below_minimum:
            relation = "大于或等于" if minimum_inclusive else "大于"
            raise ValueError(f"{label}必须{relation} {format_number(minimum)}")
        if maximum is not None:
            above_maximum = value > maximum if maximum_inclusive else value >= maximum
            if above_maximum:
                relation = "小于或等于" if maximum_inclusive else "小于"
                raise ValueError(f"{label}必须{relation} {format_number(maximum)}")
        return value

    def _runtime_settings_from_gui(self) -> dict[str, Any]:
        """在 Tk 主线程把所有可调交易参数解析为一个完整有效快照。"""
        entry_mode = str(self.follow_mode_var.get() or "").strip().lower()
        if entry_mode not in {"immediate", "callback", "auto"}:
            raise ValueError("开仓方式无效")
        amount_mode = str(self.open_amount_mode_var.get() or "").strip().lower()
        if amount_mode not in {"ratio", "fixed"}:
            raise ValueError("开仓金额方式无效")

        def inactive_decimal(
            variable: tk.StringVar, default_text: str
        ) -> Decimal:
            """读取当前未启用的输入；损坏时回填默认值，不阻断模式切换。"""
            raw = str(variable.get() or "").strip()
            value = _decimal(raw.replace("%", "").replace("USDT", "").replace("×", "").replace("x", ""))
            if not value.is_finite() or value <= 0:
                value = Decimal(default_text)
                variable.set(default_text)
            return value

        auto_threshold = (
            self._runtime_decimal(
                self.auto_callback_threshold_var.get(),
                "自动回调阈值",
                Decimal("0"),
                Decimal("100"),
            )
            if entry_mode == "auto"
            else inactive_decimal(
                self.auto_callback_threshold_var,
                DEFAULT_AUTO_CALLBACK_THRESHOLD,
            )
        )
        fixed_notional = (
            self._runtime_decimal(
                self.fixed_open_notional_var.get(),
                "固定开仓金额",
                Decimal("0"),
            )
            if amount_mode == "fixed"
            else inactive_decimal(
                self.fixed_open_notional_var,
                DEFAULT_FIXED_OPEN_NOTIONAL,
            )
        )
        ratio_multiplier = (
            self._runtime_decimal(
                self.ratio_multiplier_var.get(),
                "比例倍数",
                Decimal("0.1"),
                Decimal("100"),
                minimum_inclusive=True,
            )
            if amount_mode == "ratio"
            else inactive_decimal(
                self.ratio_multiplier_var,
                DEFAULT_RATIO_MULTIPLIER,
            )
        )
        if bool(self.trailing_tp_enabled_var.get()):
            trailing_activation = self._runtime_decimal(
                self.trailing_activation_pct_var.get(),
                "其他币种移动止盈激活幅度",
                Decimal("0"),
                Decimal("100"),
                maximum_inclusive=False,
            )
            trailing_callback = self._runtime_decimal(
                self.trailing_callback_rate_var.get(),
                "其他币种移动止盈回调比例",
                Decimal("0.1"),
                Decimal("10"),
                minimum_inclusive=True,
            )
            btc_eth_trailing_activation = self._runtime_decimal(
                self.btc_eth_trailing_activation_pct_var.get(),
                "BTC/ETH 移动止盈激活幅度",
                Decimal("0"),
                Decimal("100"),
                maximum_inclusive=False,
            )
            btc_eth_trailing_callback = self._runtime_decimal(
                self.btc_eth_trailing_callback_rate_var.get(),
                "BTC/ETH 移动止盈回调比例",
                Decimal("0.1"),
                Decimal("10"),
                minimum_inclusive=True,
            )
        else:
            trailing_activation = inactive_decimal(
                self.trailing_activation_pct_var,
                DEFAULT_TRAILING_ACTIVATION_PERCENT,
            )
            trailing_callback = inactive_decimal(
                self.trailing_callback_rate_var,
                DEFAULT_TRAILING_CALLBACK_RATE,
            )
            btc_eth_trailing_activation = inactive_decimal(
                self.btc_eth_trailing_activation_pct_var,
                DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT,
            )
            btc_eth_trailing_callback = inactive_decimal(
                self.btc_eth_trailing_callback_rate_var,
                DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE,
            )
        return {
            "entry_mode": entry_mode,
            "auto_callback_threshold_pct": auto_threshold,
            "open_amount_mode": amount_mode,
            "fixed_open_notional": fixed_notional,
            "ratio_multiplier": ratio_multiplier,
            "trailing_tp_enabled": bool(self.trailing_tp_enabled_var.get()),
            "trailing_activation_pct": trailing_activation,
            "trailing_callback_rate": trailing_callback,
            "btc_eth_trailing_activation_pct": btc_eth_trailing_activation,
            "btc_eth_trailing_callback_rate": btc_eth_trailing_callback,
            "margin_threshold_pct": self._runtime_decimal(
                self.margin_threshold_var.get(),
                "保证金率阈值",
                Decimal("0"),
                Decimal("100"),
            ),
        }

    @staticmethod
    def _runtime_setting_text(settings: dict[str, Any]) -> str:
        mode_labels = {
            "immediate": "立即跟单",
            "callback": "等待回调",
            "auto": "自动",
        }
        amount_text = (
            f"固定 {format_number(settings['fixed_open_notional'])} USDT"
            if settings["open_amount_mode"] == "fixed"
            else f"比例 × {format_number(settings['ratio_multiplier'], 8)}"
        )
        trailing_text = (
            "移动止盈 BTC/ETH ±"
            f"{format_number(settings['btc_eth_trailing_activation_pct'], 8)}% / "
            f"回调 {format_number(settings['btc_eth_trailing_callback_rate'], 8)}%；"
            "其他币种 ±"
            f"{format_number(settings['trailing_activation_pct'], 8)}% / "
            f"回调 {format_number(settings['trailing_callback_rate'], 8)}%"
            if settings["trailing_tp_enabled"]
            else "移动止盈关闭"
        )
        return (
            f"{mode_labels[settings['entry_mode']]}，{amount_text}，{trailing_text}，"
            f"保证金阈值 {format_number(settings['margin_threshold_pct'], 8)}%"
        )

    def _apply_runtime_settings_from_gui(self) -> None:
        """保存 GUI 参数；监控中则原子更新运行上下文并安排必要的维护动作。"""
        self._runtime_settings_after_id = None
        try:
            settings = self._runtime_settings_from_gui()
        except ValueError as exc:
            self._set_status(f"参数未生效：{exc}", error=True)
            if self._running:
                logging.warning("运行参数更新被拒绝：%s", exc)
            return

        # 只把已经完整通过校验的值保存到 config.json。
        self._save_config()
        self.margin_threshold_card_var.set(
            f"{format_number(settings['margin_threshold_pct'], 8)}%"
        )
        follow_ctx = self._active_follow_ctx if self._running else None
        if not isinstance(follow_ctx, dict):
            return

        setting_keys = tuple(settings)
        with self._runtime_settings_lock:
            previous = {key: follow_ctx.get(key) for key in setting_keys}
            changed = [key for key in setting_keys if previous.get(key) != settings[key]]
            if not changed:
                return

            revision = int(follow_ctx.get("settings_revision") or 0) + 1
            updates: dict[str, Any] = dict(settings)
            updates["settings_revision"] = revision

            entry_changed = bool(
                {"entry_mode", "auto_callback_threshold_pct"}.intersection(changed)
            )
            if entry_changed:
                updates["entry_settings_revision"] = int(
                    follow_ctx.get("entry_settings_revision") or 0
                ) + 1

            base_ratios = follow_ctx.get("base_ratios")
            current_ratios = follow_ctx.get("ratios")
            recalculated_ratios = (
                dict(current_ratios) if isinstance(current_ratios, dict) else {}
            )
            previous_multiplier = _decimal(
                previous.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            )
            if isinstance(base_ratios, dict) and base_ratios:
                for source_id, raw_base_ratio in base_ratios.items():
                    base_ratio = _decimal(raw_base_ratio)
                    if base_ratio.is_finite() and base_ratio > 0:
                        recalculated_ratios[str(source_id)] = (
                            base_ratio * settings["ratio_multiplier"]
                        )
            elif (
                previous_multiplier.is_finite()
                and previous_multiplier > 0
                and isinstance(current_ratios, dict)
            ):
                # 兼容极早期状态上下文只保存了有效比例、没有
                # base_ratios 的情况；从旧倍数还原基础比例后再应用新倍数，
                # 避免调整倍数时沿用旧值。
                for source_id, raw_ratio in current_ratios.items():
                    current_ratio = _decimal(raw_ratio)
                    if current_ratio.is_finite() and current_ratio > 0:
                        recalculated_ratios[str(source_id)] = (
                            current_ratio / previous_multiplier * settings["ratio_multiplier"]
                        )
            updates["ratios"] = recalculated_ratios
            if int(follow_ctx.get("source_count") or 1) == 1:
                updates["ratio"] = next(iter(recalculated_ratios.values()), None)

            margin_ratio = follow_ctx.get("margin_ratio_pct")
            if follow_ctx.get("margin_guard_ready") and margin_ratio is not None:
                ratio_pct = _decimal(margin_ratio)
                if ratio_pct.is_finite() and ratio_pct >= 0:
                    updates["margin_open_blocked"] = (
                        ratio_pct >= settings["margin_threshold_pct"]
                    )

            if {
                "open_amount_mode",
                "fixed_open_notional",
                "ratio_multiplier",
                "margin_threshold_pct",
            }.intersection(changed):
                updates["runtime_margin_refresh_requested"] = True
            if (
                "open_amount_mode" in changed
                and settings["open_amount_mode"] == "ratio"
            ):
                retry_at = follow_ctx.get("leader_margin_retry_at")
                if isinstance(retry_at, dict):
                    # 用户明确切回比例模式时，不让之前的失败退避延迟本次
                    # 立即补读；仍然只对本次缺失的来源发起请求。
                    retry_at.clear()
                updates["runtime_refresh_leader_margins"] = True

            trailing_changed = bool(
                {
                    "trailing_tp_enabled",
                    "trailing_activation_pct",
                    "trailing_callback_rate",
                    "btc_eth_trailing_activation_pct",
                    "btc_eth_trailing_callback_rate",
                }.intersection(changed)
            )
            if trailing_changed:
                updates["trailing_refresh_revision"] = revision
            follow_ctx.update(updates)

        text = self._runtime_setting_text(settings)
        logging.info("运行参数已热更新（修订 %d）：%s", revision, text)
        self._set_status(f"运行参数已生效：{text}")

    def _prompt_missing_credentials(self) -> bool:
        """仅当 config.json 缺少账户或 Telegram 凭证时，通过弹窗补全并保存。"""
        api_key = self.api_key_var.get().strip()
        secret = self.secret_var.get().strip()
        telegram_token = self.telegram_bot_token_var.get().strip()
        changed = False
        if not api_key:
            value = simpledialog.askstring(
                "填写 API Key",
                "config.json 中未找到 API Key。\n请输入仅用于合约交易、已禁用提现且限定 IP 的 API Key：",
                parent=self,
            )
            api_key = (value or "").strip()
            if not api_key:
                messagebox.showwarning(
                    "未填写 API Key",
                    "未填写 API Key，不能启动自动跟单。",
                    parent=self,
                )
                return False
            changed = True
        if not secret:
            value = simpledialog.askstring(
                "填写 API Secret",
                "config.json 中未找到 API Secret。\n请输入 API Secret：",
                parent=self,
                show="*",
            )
            secret = (value or "").strip()
            if not secret:
                messagebox.showwarning(
                    "未填写 API Secret",
                    "未填写 API Secret，不能启动自动跟单。",
                    parent=self,
                )
                return False
            changed = True
        self.api_key_var.set(api_key)
        self.secret_var.set(secret)
        if not telegram_token:
            value = simpledialog.askstring(
                "填写 Telegram Bot Token",
                "config.json 中未找到 Telegram Bot Token。\n"
                "请输入用于推送新信号的 Bot Token：",
                parent=self,
                show="*",
            )
            telegram_token = (value or "").strip()
            if not telegram_token:
                messagebox.showwarning(
                    "未填写 Telegram Bot Token",
                    "未填写 Telegram Bot Token，不能启动信号推送。",
                    parent=self,
                )
                return False
            changed = True
        self.telegram_bot_token_var.set(telegram_token)
        if changed:
            self._save_config()
        return True

    def _read_auto_callback_threshold(self) -> Decimal | None:
        """读取自动模式的百分比阈值，并拒绝空值、零值和非数字。"""
        raw = self.auto_callback_threshold_var.get().strip().replace("%", "")
        try:
            threshold = Decimal(raw)
        except (InvalidOperation, ValueError):
            threshold = Decimal("0")
        if not threshold.is_finite() or threshold <= 0 or threshold > 100:
            messagebox.showwarning(
                "自动阈值无效",
                "自动回调阈值必须大于 0 且不超过 100（单位：%）。",
                parent=self,
            )
            return None
        self.auto_callback_threshold_var.set(format_number(threshold, 8))
        return threshold

    def _update_open_amount_controls(self) -> None:
        """固定金额模式不使用比例倍数，避免用户误以为该值会参与下单。"""
        fixed_spinbox = getattr(self, "_fixed_open_notional_spinbox", None)
        ratio_spinbox = getattr(self, "_ratio_multiplier_spinbox", None)
        if fixed_spinbox is None or ratio_spinbox is None:
            return
        fixed_spinbox.configure(state="normal")
        ratio_spinbox.configure(
            state="disabled"
            if self.open_amount_mode_var.get() == "fixed"
            else "normal"
        )

    def _read_ratio_multiplier(self) -> Decimal | None:
        """读取按比例模式的基础比例倍数。"""
        raw = self.ratio_multiplier_var.get().strip().lower().replace("×", "").replace("x", "")
        try:
            multiplier = Decimal(raw)
        except (InvalidOperation, ValueError):
            multiplier = Decimal("0")
        if (
            not multiplier.is_finite()
            or multiplier < Decimal("0.1")
            or multiplier > Decimal("100")
        ):
            messagebox.showwarning(
                "比例倍数无效",
                "跟单比例倍数必须在 0.1× 到 100× 之间。",
                parent=self,
            )
            return None
        self.ratio_multiplier_var.set(format_number(multiplier, 8))
        return multiplier

    def _update_trailing_controls(self) -> None:
        """移动止盈开关及参数始终可调，运行中变化由监控线程撤单重建。"""
        activation = getattr(self, "_trailing_activation_spinbox", None)
        callback = getattr(self, "_trailing_callback_spinbox", None)
        btc_eth_activation = getattr(
            self, "_btc_eth_trailing_activation_spinbox", None
        )
        btc_eth_callback = getattr(
            self, "_btc_eth_trailing_callback_spinbox", None
        )
        if any(
            widget is None
            for widget in (
                activation,
                callback,
                btc_eth_activation,
                btc_eth_callback,
            )
        ):
            return
        activation.configure(state="normal")
        callback.configure(state="normal")
        btc_eth_activation.configure(state="normal")
        btc_eth_callback.configure(state="normal")

    def _read_trailing_settings(self) -> tuple[Decimal, Decimal] | None:
        """校验移动止盈激活百分比和 Binance callbackRate。"""
        try:
            activation = Decimal(
                self.trailing_activation_pct_var.get().strip().replace("%", "")
            )
        except (InvalidOperation, ValueError):
            activation = Decimal("0")
        try:
            callback = Decimal(
                self.trailing_callback_rate_var.get().strip().replace("%", "")
            )
        except (InvalidOperation, ValueError):
            callback = Decimal("0")
        if not activation.is_finite() or activation <= 0 or activation >= 100:
            messagebox.showwarning(
                "移动止盈激活参数无效",
                "激活幅度必须大于 0% 且小于 100%。",
                parent=self,
            )
            return None
        if (
            not callback.is_finite()
            or callback < Decimal("0.1")
            or callback > Decimal("10")
        ):
            messagebox.showwarning(
                "移动止盈回调参数无效",
                "Binance 移动止盈回调比例必须在 0.1% 到 10% 之间。",
                parent=self,
            )
            return None
        self.trailing_activation_pct_var.set(format_number(activation, 8))
        self.trailing_callback_rate_var.set(format_number(callback, 8))
        return activation, callback

    def _read_btc_eth_trailing_settings(self) -> tuple[Decimal, Decimal] | None:
        """校验 BTC/ETH 独立移动止盈参数。"""
        try:
            activation = Decimal(
                self.btc_eth_trailing_activation_pct_var.get()
                .strip()
                .replace("%", "")
            )
        except (InvalidOperation, ValueError):
            activation = Decimal("0")
        try:
            callback = Decimal(
                self.btc_eth_trailing_callback_rate_var.get()
                .strip()
                .replace("%", "")
            )
        except (InvalidOperation, ValueError):
            callback = Decimal("0")
        if not activation.is_finite() or activation <= 0 or activation >= 100:
            messagebox.showwarning(
                "BTC/ETH 移动止盈激活参数无效",
                "BTC/ETH 激活幅度必须大于 0% 且小于 100%。",
                parent=self,
            )
            return None
        if (
            not callback.is_finite()
            or callback < Decimal("0.1")
            or callback > Decimal("10")
        ):
            messagebox.showwarning(
                "BTC/ETH 移动止盈回调参数无效",
                "BTC/ETH 的 Binance 移动止盈回调比例必须在 0.1% 到 10% 之间。",
                parent=self,
            )
            return None
        self.btc_eth_trailing_activation_pct_var.set(
            format_number(activation, 8)
        )
        self.btc_eth_trailing_callback_rate_var.set(format_number(callback, 8))
        return activation, callback

    def _read_fixed_open_notional(self) -> Decimal | None:
        """读取固定开仓/补仓名义价值（USDT），拒绝空值、零值和非数字。"""
        raw = self.fixed_open_notional_var.get().strip().replace("USDT", "").strip()
        try:
            notional = Decimal(raw)
        except (InvalidOperation, ValueError):
            notional = Decimal("0")
        if not notional.is_finite() or notional <= 0:
            messagebox.showwarning(
                "固定开仓金额无效",
                "固定金额必须是大于 0 的 USDT 名义价值。",
                parent=self,
            )
            return None
        self.fixed_open_notional_var.set(format_number(notional, 8))
        return notional

    def _read_margin_threshold(self) -> Decimal | None:
        """读取账户保证金率阈值（百分比），拒绝空值、零值和非数字。"""
        raw = self.margin_threshold_var.get().strip().replace("%", "")
        try:
            threshold = Decimal(raw)
        except (InvalidOperation, ValueError):
            threshold = Decimal("0")
        if not threshold.is_finite() or threshold <= 0 or threshold > 100:
            messagebox.showwarning(
                "保证金阈值无效",
                "保证金率阈值必须大于 0 且不超过 100（单位：%）。",
                parent=self,
            )
            return None
        self.margin_threshold_var.set(format_number(threshold, 8))
        return threshold

    def _confirm_auto_follow(self, source_count: int = 1) -> bool:
        """每次启动真实自动跟单前都保留一次明确确认。"""
        entry_mode = self.follow_mode_var.get()
        if entry_mode == "callback":
            callback_text = "开仓/补仓会等待最新价回到信号成交均价后，再市价下单；"
        elif entry_mode == "auto":
            threshold = _decimal(self.auto_callback_threshold_var.get())
            callback_text = (
                "开仓/补仓在不利方向偏离信号成交均价达到 "
                f"{format_number(threshold, 4)}% 时等待回调，否则立即市价下单；"
            )
        else:
            callback_text = "开仓/补仓信号出现后会立即市价下单；"
        amount_mode = str(
            self.open_amount_mode_var.get() or DEFAULT_OPEN_AMOUNT_MODE
        ).strip().lower()
        if amount_mode == "fixed":
            fixed_notional = _decimal(
                self.fixed_open_notional_var.get() or DEFAULT_FIXED_OPEN_NOTIONAL
            )
            amount_text = (
                f"首笔开仓使用固定 {format_number(fixed_notional)} USDT 名义价值作为基准，"
                "后续补仓按带单信号相对首单名义价值缩放，"
                "同币种同方向同一分钟最多一笔；"
            )
        else:
            multiplier = _decimal(
                self.ratio_multiplier_var.get() or DEFAULT_RATIO_MULTIPLIER
            )
            amount_text = (
                "开仓/补仓按计算出的保证金比例 × "
                f"{format_number(multiplier, 8)} 计算名义价值；"
            )
        if self.trailing_tp_enabled_var.get():
            activation = _decimal(
                self.trailing_activation_pct_var.get()
                or DEFAULT_TRAILING_ACTIVATION_PERCENT
            )
            callback = _decimal(
                self.trailing_callback_rate_var.get()
                or DEFAULT_TRAILING_CALLBACK_RATE
            )
            btc_eth_activation = _decimal(
                self.btc_eth_trailing_activation_pct_var.get()
                or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
            )
            btc_eth_callback = _decimal(
                self.btc_eth_trailing_callback_rate_var.get()
                or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
            )
            trailing_text = (
                "成交后由 Binance 条件单维护服务器端移动止盈："
                "BTC/ETH 多仓/空仓按开仓价 ±"
                f"{format_number(btc_eth_activation, 8)}% 激活、回调 "
                f"{format_number(btc_eth_callback, 8)}%；其他币种按开仓价 ±"
                f"{format_number(activation, 8)}% 激活、回调 "
                f"{format_number(callback, 8)}%；若触发后带单者仍有仓位，"
                "价格回到带单者加权开仓价时自动市价重开；"
            )
        else:
            trailing_text = "移动止盈已关闭；"
        margin_threshold = _decimal(self.margin_threshold_var.get() or "18")
        message = (
            f"自动跟单将同时监控 {source_count} 个带单来源，并使用 config.json 中的 API Key "
            "在币安合约按市价真实下单。\n"
            "历史开仓/补仓不会回放；上次已成交且保存的受管仓位会恢复，"
            "并接管后续减仓/平仓。没有可恢复仓位的首次减仓/平仓信号仍会忽略；"
            "本次启动后的新开仓型信号会按设置执行。\n\n"
            f"{amount_text}{callback_text}{trailing_text}减仓和全部平仓始终立即市价执行。\n\n"
            f"每分钟检查账户保证金率；达到/超过 {format_number(margin_threshold, 8)}% 时暂停开仓和补仓，"
            "仅允许减仓和平仓。\n\n"
            "每条本次启动后的新信号会推送到 Telegram 指定群组话题（-1004446627093 / 1311）。\n\n"
            "请确认：API Key 已开通合约交易权限并禁用提现，且你已了解风险。\n\n"
            "是否开始监控并自动跟单？"
        )
        return messagebox.askyesno("确认启动自动跟单", message, parent=self)

    def _build_follow_context(self) -> dict[str, Any] | None:
        """校验账户配置；开启自动跟单时构造交易上下文，否则返回 None。

        每次启动都不会回放已有开仓/补仓记录；若存在本程序保存的受管仓位，
        会在确认当前账户方向持仓后恢复，用于接管后续减仓/平仓。按比例模式的
        跟单比例初始为 None，读取到账户余额后动态计算；固定金额
        模式则使用每笔固定的 USDT 名义价值。
        """
        if not self._prompt_missing_credentials():
            return None
        api_key = self.api_key_var.get().strip()
        secret = self.secret_var.get().strip()
        try:
            trader = BinanceFuturesTrader(api_key, secret)
        except ValueError as exc:
            messagebox.showwarning("自动跟单配置不完整", str(exc), parent=self)
            return None
        try:
            telegram = TelegramNotifier(self.telegram_bot_token_var.get())
        except ValueError as exc:
            messagebox.showwarning("Telegram 配置不完整", str(exc), parent=self)
            return None
        entry_mode = self.follow_mode_var.get()
        if entry_mode not in {"immediate", "callback", "auto"}:
            entry_mode = "auto"
        auto_threshold_pct = Decimal("0.5")
        if entry_mode == "auto":
            auto_threshold_pct = self._read_auto_callback_threshold()
            if auto_threshold_pct is None:
                return None
        open_amount_mode = str(
            self.open_amount_mode_var.get() or DEFAULT_OPEN_AMOUNT_MODE
        ).strip().lower()
        if open_amount_mode not in {"ratio", "fixed"}:
            open_amount_mode = DEFAULT_OPEN_AMOUNT_MODE
            self.open_amount_mode_var.set(open_amount_mode)
        fixed_open_notional = _decimal(
            self.fixed_open_notional_var.get() or DEFAULT_FIXED_OPEN_NOTIONAL
        )
        if open_amount_mode == "fixed":
            fixed_open_notional = self._read_fixed_open_notional()
            if fixed_open_notional is None:
                return None
        elif not fixed_open_notional.is_finite() or fixed_open_notional <= 0:
            fixed_open_notional = Decimal(DEFAULT_FIXED_OPEN_NOTIONAL)
            self.fixed_open_notional_var.set(DEFAULT_FIXED_OPEN_NOTIONAL)
        ratio_multiplier = Decimal(DEFAULT_RATIO_MULTIPLIER)
        if open_amount_mode == "ratio":
            ratio_multiplier = self._read_ratio_multiplier()
            if ratio_multiplier is None:
                return None
        else:
            configured_multiplier = _decimal(
                self.ratio_multiplier_var.get() or DEFAULT_RATIO_MULTIPLIER
            )
            if (
                configured_multiplier.is_finite()
                and Decimal("0.1") <= configured_multiplier <= Decimal("100")
            ):
                ratio_multiplier = configured_multiplier
            else:
                self.ratio_multiplier_var.set(DEFAULT_RATIO_MULTIPLIER)
        trailing_tp_enabled = bool(self.trailing_tp_enabled_var.get())
        trailing_activation_pct = Decimal(DEFAULT_TRAILING_ACTIVATION_PERCENT)
        trailing_callback_rate = Decimal(DEFAULT_TRAILING_CALLBACK_RATE)
        btc_eth_trailing_activation_pct = Decimal(
            DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
        )
        btc_eth_trailing_callback_rate = Decimal(
            DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
        )
        if trailing_tp_enabled:
            trailing_settings = self._read_trailing_settings()
            if trailing_settings is None:
                return None
            trailing_activation_pct, trailing_callback_rate = trailing_settings
            btc_eth_trailing_settings = self._read_btc_eth_trailing_settings()
            if btc_eth_trailing_settings is None:
                return None
            (
                btc_eth_trailing_activation_pct,
                btc_eth_trailing_callback_rate,
            ) = btc_eth_trailing_settings
        margin_threshold_pct = self._read_margin_threshold()
        if margin_threshold_pct is None:
            return None
        # 阈值和凭证一起保存，下一次启动沿用本次调整后的值。
        self._save_config()
        return {
            "trader": trader,
            "telegram": telegram,
            "planner": FollowOrderPlanner(),
            "ratio": None,
            "base_ratios": {},
            "ratios": {},
            "source_count": 1,
            # 每个来源的止盈覆盖与保证金占用上限；启动时由有效来源快照填充。
            "source_configs": {},
            "leverage_cache": {},
            "entry_mode": entry_mode,
            "auto_callback_threshold_pct": auto_threshold_pct,
            "open_amount_mode": open_amount_mode,
            "fixed_open_notional": fixed_open_notional,
            "ratio_multiplier": ratio_multiplier,
            "trailing_tp_enabled": trailing_tp_enabled,
            "trailing_activation_pct": trailing_activation_pct,
            "trailing_callback_rate": trailing_callback_rate,
            "btc_eth_trailing_activation_pct": btc_eth_trailing_activation_pct,
            "btc_eth_trailing_callback_rate": btc_eth_trailing_callback_rate,
            "margin_threshold_pct": margin_threshold_pct,
            # 首次成功读取 totalMaintMargin / totalMarginBalance 前安全禁止
            # 新开/补仓；比例和保证金率风控均需先完成一次有效检查。
            "margin_latest_total_margin_balance": None,
            "margin_latest_maint_margin": None,
            "margin_ratio_pct": None,
            "margin_open_blocked": True,
            "margin_guard_ready": False,
            "margin_check_error": "等待首次保证金率检测",
            "margin_last_checked_at": None,
            # 来源保证金读取失败时按来源退避，避免异常来源在每轮短轮询中
            # 重复请求公开接口；成功或切回比例模式时立即清除。
            "leader_margin_retry_at": {},
            # GUI 运行中热更新使用的修订号与延迟维护标志。条件单网络操作
            # 只在监控线程执行，GUI 线程仅写入配置和递增修订号。
            "settings_revision": 0,
            "entry_settings_revision": 0,
            "trailing_refresh_revision": 0,
            "trailing_refresh_applied_revision": 0,
            # 移动止盈参数热更新时，仅保留撤单/重建失败的仓位供下一轮重试；
            # 已成功更新的仓位不会被每 3 秒重复撤单重建。
            "trailing_refresh_retry_keys": set(),
            "runtime_margin_refresh_requested": False,
            "runtime_refresh_leader_margins": False,
            "session_positions": {},
            "source_owners": {},
            "order_states": {},
            "pending_entries": {},
            # 我方减仓/平仓及移动止盈成交后，按订单 ID 从 userTrades
            # 精确同步 realizedPnl；队列跨重启保存，接口传播延迟不会丢数。
            "pending_pnl_orders": {},
            # 首轮历史基线完成并恢复状态前，停止/关闭不能覆盖已有状态文件。
            "follow_state_initialized": False,
            # 固定金额模式下，同一币种+方向在同一信号分钟只允许一次
            # 开仓/补仓；比例模式不使用该节流表。
            "fixed_entry_minutes": {},
        }

    @staticmethod
    def _margin_guard_text(event: dict[str, Any]) -> str | None:
        """把账户保证金率风控状态转换成界面上的短文本。"""
        if "margin_threshold_pct" not in event:
            return None
        threshold = _decimal(event.get("margin_threshold_pct") or "18")
        ratio = event.get("margin_ratio_pct")
        if not event.get("margin_guard_ready", False):
            error = str(event.get("margin_check_error") or "检测中")
            state = "检测中" if "等待" in error else "检测失败"
            return f"保证金率风控：暂停开仓（{state}，阈值 {format_number(threshold, 8)}%）"
        if event.get("margin_open_blocked", False):
            ratio_text = format_number(ratio, 8) if ratio is not None else "—"
            return (
                f"保证金率：{ratio_text}% / 阈值 {format_number(threshold, 8)}%"
                "（已暂停开仓）"
            )
        ratio_text = format_number(ratio, 8) if ratio is not None else "—"
        return (
            f"保证金率：{ratio_text}% / 阈值 {format_number(threshold, 8)}%"
            "（允许开仓）"
        )

    def _refresh_margin_cards(self, event: dict[str, Any]) -> None:
        """将账户保证金风控事件同步到顶部的摘要卡，不影响原有明细文本。"""
        mine = event.get("mine")
        if mine is not None:
            mine_value = _decimal(mine)
            self.margin_balance_card_var.set(
                f"{format_number(mine_value)} USDT"
                if mine_value.is_finite()
                else "—"
            )

        threshold = _decimal(
            event.get("margin_threshold_pct")
            or self.margin_threshold_var.get()
            or "18"
        )
        if threshold.is_finite() and threshold > 0:
            self.margin_threshold_card_var.set(f"{format_number(threshold, 8)}%")

        ratio = event.get("margin_ratio_pct")
        ratio_value = _decimal(ratio) if ratio is not None else Decimal("NaN")
        self.margin_ratio_card_var.set(
            f"{format_number(ratio_value, 8)}%"
            if ratio_value.is_finite()
            else "—"
        )
        if not event.get("margin_guard_ready", False):
            state = self._tr("checking")
            state_style = "MetricMuted.TLabel"
        elif event.get("margin_open_blocked", False):
            state = self._tr("opening_blocked")
            state_style = "MetricDanger.TLabel"
        else:
            state = self._tr("opening_allowed")
            state_style = "MetricGood.TLabel"
        self.margin_state_card_var.set(state)
        if self._metric_state_widget is not None:
            self._metric_state_widget.configure(style=state_style)

    def _render_margins(self, event: dict[str, Any]) -> None:
        self._refresh_margin_cards(event)
        leader_margins = event.get("leader_margins")
        if str(event.get("open_amount_mode") or "").strip().lower() == "fixed":
            mine = event.get("mine")
            fixed_notional = event.get("fixed_open_notional")
            parts = [
                "带单保证金：固定金额模式（无需读取）",
                "我的保证金：" + (f"{format_number(mine)} USDT" if mine else "—"),
                "开仓/补仓名义价值："
                + (
                    f"{format_number(fixed_notional)} USDT/笔"
                    if fixed_notional
                    else "—"
                ),
            ]
            guard_text = self._margin_guard_text(event)
            if guard_text:
                parts.append(guard_text)
            self.margin_var.set("  |  ".join(parts))
            return
        if isinstance(leader_margins, dict):
            source_count = int(event.get("source_count") or len(leader_margins) or 1)
            readable_count = len(leader_margins)
            leader_text = (
                f"{readable_count}/{source_count} 个来源已读取"
                if readable_count < source_count
                else f"{source_count} 个来源已读取"
            )
            mine = event.get("mine")
            ratios = event.get("ratios")
            calculated_count = len(ratios) if isinstance(ratios, dict) else 0
            multiplier = _decimal(
                event.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            )
            parts = [
                "带单保证金：" + leader_text,
                "我的保证金：" + (f"{format_number(mine)} USDT" if mine else "—"),
                f"跟单比例（下单前动态计算 × 实时倍数 {format_number(multiplier, 8)}）："
                + (f"{calculated_count}/{source_count}" if calculated_count else "等待读取"),
            ]
            guard_text = self._margin_guard_text(event)
            if guard_text:
                parts.append(guard_text)
            self.margin_var.set("  |  ".join(parts))
            return
        leader = event.get("leader")
        mine = event.get("mine")
        ratio = event.get("ratio")
        multiplier = _decimal(event.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER)
        base_ratios = event.get("base_ratios")
        base_ratio = None
        if isinstance(base_ratios, dict) and base_ratios:
            base_ratio = next(iter(base_ratios.values()), None)
        if base_ratio is None and ratio is not None and multiplier > 0:
            base_ratio = _decimal(ratio) / multiplier
        parts = [
            "带单保证金：" + (f"{format_number(leader)} USDT" if leader else "读取失败"),
            "我的保证金：" + (f"{format_number(mine)} USDT" if mine else "—"),
            "跟单比例（下单前动态计算，倍数实时）："
            + (
                f"{format_number(_decimal(base_ratio) * 100, 4)}% × "
                f"{format_number(multiplier, 8)} = "
                f"{format_number(_decimal(ratio) * 100, 4)}%"
                if ratio is not None and base_ratio is not None
                else "等待读取"
            ),
        ]
        guard_text = self._margin_guard_text(event)
        if guard_text:
            parts.append(guard_text)
        self.margin_var.set("  |  ".join(parts))

    @staticmethod
    def _config_lead_entries(value: Any) -> list[LeadLink]:
        if isinstance(value, str):
            candidates = [value]
        elif isinstance(value, dict):
            candidates = [value]
        elif isinstance(value, (list, tuple)):
            candidates = value
        else:
            candidates = []
        entries: list[LeadLink] = []
        seen_ids: set[str] = set()
        for candidate in candidates:
            if isinstance(candidate, LeadLink):
                url = candidate.url.strip()
                note = candidate.note.strip()
                trailing_activation_pct = _optional_source_percent(
                    candidate.trailing_activation_pct,
                    minimum=Decimal("0"),
                    maximum=Decimal("100"),
                    maximum_inclusive=False,
                )
                trailing_callback_rate = _optional_source_percent(
                    candidate.trailing_callback_rate,
                    minimum=Decimal("0.1"),
                    maximum=Decimal("10"),
                    minimum_inclusive=True,
                )
                max_margin_pct = _optional_source_percent(
                    candidate.max_margin_pct,
                    minimum=Decimal("0"),
                    maximum=Decimal("100"),
                    minimum_inclusive=True,
                )
            elif isinstance(candidate, dict):
                url = str(
                    candidate.get("url")
                    or candidate.get("link")
                    or candidate.get("lead_url")
                    or ""
                ).strip()
                note = str(
                    candidate.get("note")
                    or candidate.get("remark")
                    or candidate.get("备注")
                    or ""
                ).strip()
                def source_value(*keys: str) -> Any:
                    for key in keys:
                        if key in candidate and candidate.get(key) is not None:
                            return candidate.get(key)
                    return None

                trailing_activation_pct = _optional_source_percent(
                    source_value(
                        "trailing_activation_pct", "trailing_activation", "止盈激活比例"
                    ),
                    minimum=Decimal("0"),
                    maximum=Decimal("100"),
                    maximum_inclusive=False,
                )
                trailing_callback_rate = _optional_source_percent(
                    source_value(
                        "trailing_callback_rate", "trailing_callback", "回撤比例"
                    ),
                    minimum=Decimal("0.1"),
                    maximum=Decimal("10"),
                    minimum_inclusive=True,
                )
                max_margin_pct = _optional_source_percent(
                    source_value(
                        "max_margin_pct",
                        "max_margin_ratio",
                        "max_amount_pct",
                        "最大保证金比例",
                        "最大金额比例",
                    ),
                    minimum=Decimal("0"),
                    maximum=Decimal("100"),
                    minimum_inclusive=True,
                )
            else:
                url = str(candidate or "").strip()
                note = ""
                trailing_activation_pct = None
                trailing_callback_rate = None
                max_margin_pct = None
            if not url:
                continue
            try:
                portfolio_id = extract_portfolio_id(url)
            except ValueError:
                continue
            if portfolio_id == DEFAULT_LEAD_PORTFOLIO_ID and not note:
                note = DEFAULT_LEAD_NOTE
            if portfolio_id in seen_ids:
                continue
            seen_ids.add(portfolio_id)
            entries.append(
                LeadLink(
                    url=url,
                    note=note,
                    trailing_activation_pct=trailing_activation_pct,
                    trailing_callback_rate=trailing_callback_rate,
                    max_margin_pct=max_margin_pct,
                )
            )
        return entries

    @staticmethod
    def _config_lead_urls(value: Any) -> list[str]:
        """兼容旧调用方：只返回配置中的链接，不带备注。"""
        return [entry.url for entry in LatestOperationsApp._config_lead_entries(value)]

    def _load_config(self) -> dict[str, Any]:
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            logging.warning("读取 config.json 失败，将使用默认配置：%s", exc)
            loaded = {}
        if not isinstance(loaded, dict):
            loaded = {}
        has_configured_urls = "lead_urls" in loaded
        configured_urls = loaded.get("lead_urls")
        if not has_configured_urls and "lead_url" in loaded:
            # 兼容未来/旧版本可能使用的单链接字段。
            configured_urls = loaded.get("lead_url")
            has_configured_urls = True
        return {
            "api_key": str(
                loaded.get("api_key") or loaded.get("apiKey") or ""
            ),
            # 兼容旧版配置曾使用的 api_secret/secret 字段；保存时统一为
            # secret_key，避免用户升级后再次被要求填写同一密钥。
            "secret_key": str(
                loaded.get("secret_key")
                or loaded.get("api_secret")
                or loaded.get("secret")
                or ""
            ),
            "telegram_bot_token": str(
                loaded.get("telegram_bot_token")
                or loaded.get("telegram_token")
                or loaded.get("bot_token")
                or ""
            ),
            "follow_mode": str(
                loaded.get("follow_mode") or DEFAULT_FOLLOW_MODE
            ),
            "auto_callback_threshold_pct": str(
                loaded.get("auto_callback_threshold_pct")
                or DEFAULT_AUTO_CALLBACK_THRESHOLD
            ),
            "open_amount_mode": str(
                loaded.get("open_amount_mode") or DEFAULT_OPEN_AMOUNT_MODE
            ),
            "fixed_open_notional": str(
                loaded.get("fixed_open_notional") or DEFAULT_FIXED_OPEN_NOTIONAL
            ),
            "ratio_multiplier": str(
                loaded.get("ratio_multiplier") or DEFAULT_RATIO_MULTIPLIER
            ),
            "trailing_tp_enabled": _config_bool(
                loaded.get("trailing_tp_enabled"), DEFAULT_TRAILING_TP_ENABLED
            ),
            "trailing_activation_pct": str(
                loaded.get("trailing_activation_pct")
                or DEFAULT_TRAILING_ACTIVATION_PERCENT
            ),
            "trailing_callback_rate": str(
                loaded.get("trailing_callback_rate")
                or DEFAULT_TRAILING_CALLBACK_RATE
            ),
            "btc_eth_trailing_activation_pct": str(
                loaded.get("btc_eth_trailing_activation_pct")
                or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
            ),
            "btc_eth_trailing_callback_rate": str(
                loaded.get("btc_eth_trailing_callback_rate")
                or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
            ),
            "margin_threshold_pct": str(
                loaded.get("margin_threshold_pct") or "18"
            ),
            "ui_theme": str(loaded.get("ui_theme") or DEFAULT_UI_THEME),
            "ui_language": str(loaded.get("ui_language") or DEFAULT_UI_LANGUAGE),
            "lead_urls": self._config_lead_entries(configured_urls)
            if has_configured_urls
            else None,
        }

    def _save_config(self) -> None:
        values = {
            "api_key": self.api_key_var.get().strip(),
            "secret_key": self.secret_var.get().strip(),
            "telegram_bot_token": self.telegram_bot_token_var.get().strip(),
            "follow_mode": self.follow_mode_var.get().strip() or DEFAULT_FOLLOW_MODE,
            "auto_callback_threshold_pct": (
                self.auto_callback_threshold_var.get().strip()
                or DEFAULT_AUTO_CALLBACK_THRESHOLD
            ),
            "open_amount_mode": self.open_amount_mode_var.get().strip()
            or DEFAULT_OPEN_AMOUNT_MODE,
            "fixed_open_notional": self.fixed_open_notional_var.get().strip()
            or DEFAULT_FIXED_OPEN_NOTIONAL,
            "ratio_multiplier": self.ratio_multiplier_var.get().strip()
            or DEFAULT_RATIO_MULTIPLIER,
            "trailing_tp_enabled": bool(self.trailing_tp_enabled_var.get()),
            "trailing_activation_pct": self.trailing_activation_pct_var.get().strip()
            or DEFAULT_TRAILING_ACTIVATION_PERCENT,
            "trailing_callback_rate": self.trailing_callback_rate_var.get().strip()
            or DEFAULT_TRAILING_CALLBACK_RATE,
            "btc_eth_trailing_activation_pct": (
                self.btc_eth_trailing_activation_pct_var.get().strip()
                or DEFAULT_BTC_ETH_TRAILING_ACTIVATION_PERCENT
            ),
            "btc_eth_trailing_callback_rate": (
                self.btc_eth_trailing_callback_rate_var.get().strip()
                or DEFAULT_BTC_ETH_TRAILING_CALLBACK_RATE
            ),
            "margin_threshold_pct": self.margin_threshold_var.get().strip(),
            "ui_theme": self.ui_theme_var.get().strip() or DEFAULT_UI_THEME,
            "ui_language": (
                self.ui_language_var.get().strip() or DEFAULT_UI_LANGUAGE
            ),
            "lead_urls": [
                {
                    "url": entry.url,
                    "note": entry.note,
                    "trailing_activation_pct": (
                        format_number(entry.trailing_activation_pct, 8)
                        if entry.trailing_activation_pct is not None
                        else None
                    ),
                    "trailing_callback_rate": (
                        format_number(entry.trailing_callback_rate, 8)
                        if entry.trailing_callback_rate is not None
                        else None
                    ),
                    "max_margin_pct": (
                        format_number(entry.max_margin_pct, 8)
                        if entry.max_margin_pct is not None
                        else None
                    ),
                }
                for entry in self.lead_entries
            ],
        }
        temporary_file = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
        try:
            temporary_file.write_text(
                json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary_file.replace(CONFIG_FILE)
        except OSError as exc:
            logging.warning("保存 config.json 失败：%s", exc)

    def _close(self) -> None:
        self._stop_event.set()
        self._save_follow_state(self._active_follow_ctx)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._save_follow_state(self._active_follow_ctx)
        self._save_signal_history()
        self._save_config()
        logging.info("程序退出")
        root = logging.getLogger()
        if self._gui_log_handler is not None:
            root.removeHandler(self._gui_log_handler)
            self._gui_log_handler.close()
            self._gui_log_handler = None
        if self._file_log_handler is not None:
            root.removeHandler(self._file_log_handler)
            self._file_log_handler.close()
            self._file_log_handler = None
        self._unregister_bundled_font()
        self.destroy()


def main() -> None:
    """启动唯一的嵌入式 Web 界面。

    Tk 控件类仍由 ``web_app.WebMonitorBackend`` 复用其已经验证的跟单
    引擎状态与方法，但发布版不再创建 Tk 备用窗口，也不接受 legacy
    UI 参数；WebView2/pywebview 不可用时直接记录错误并退出。
    """
    try:
        # 延迟导入，保持核心模块可被测试/工具导入；运行时唯一入口是 Web。
        import web_app

        web_app.run_web_app()
    except Exception as exc:
        # 发布版明确只支持 WebView2，避免悄悄打开外观不一致的 Tk 页面。
        logging.exception("嵌入式 Web 界面启动失败，程序退出：%s", exc)
        raise


if __name__ == "__main__":
    # app.py 作为 PyInstaller 脚本运行时模块名是 ``__main__``。为 Web
    # 适配器提供同一个模块别名，避免再次导入整份主程序并重复初始化常量。
    sys.modules.setdefault("app", sys.modules[__name__])
    main()
