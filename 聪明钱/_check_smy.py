import sys

sys.path.insert(0, ".")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from smart_money.client import BinanceWeb3Client
from smart_money.models import parse_signal, score_signal

client = BinanceWeb3Client()
raw = client.get_smart_money_signals("CT_501", page_size=30)
print("当前聪明钱信号流前 30 条评分:")
for item in raw:
    signal = parse_signal(item)
    score, reasons = score_signal(signal)
    flag = " ✅达标" if (score >= 7.5 and signal.smart_money_count >= 3) else ""
    print(
        f"  {signal.ticker:<12} 评分={score:<4} 聪明钱x{signal.smart_money_count} "
        f"退出率={signal.exit_rate:.0f}% 状态={signal.status} 方向={signal.direction}{flag}"
    )
