"""币安聪明钱（Smart Money）信号监控工具。

封装 Binance Skills Hub 的 trading-signal 与 query-token-audit 两个
Wallet Skill 的底层公开 API：

- :class:`smart_money.client.BinanceWeb3Client` — 聪明钱信号拉取 + 代币安全审计
- :mod:`smart_money.models` — 信号解析、价格比对、质量评分
- :mod:`smart_money.monitor` — 每分钟轮询并输出评分最高的信号
- :mod:`smart_money.cli` — 命令行入口

信号仅供参考，不构成投资建议，请自行做好研究（DYOR）。
"""

from .client import BinanceWeb3Client, Web3APIError
from .models import Signal, parse_signal, rank_signals, score_signal

__all__ = [
    "BinanceWeb3Client",
    "Web3APIError",
    "Signal",
    "parse_signal",
    "rank_signals",
    "score_signal",
]

__version__ = "0.1.0"
