"""临时调查：公开持仓接口的返回字段（能否作为直接 API 价格源）。"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from smart_money.s2_client import S2Client

client = S2Client()
# 查自己钱包地址的持仓快照接口（公开 GET，含价格吗？）
items = client.get_address_positions("Gvi4ekBjJjWFdvnva9QDWLDkGvXv6XzrW5FswuZB9iAr", "CT_501")
print(f"持仓条数: {len(items)}")
if items:
    print(json.dumps(items[0], ensure_ascii=False, indent=2)[:2000])
