import re, requests, time, sys, json
from datetime import datetime

LOG = r'c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log'
OUT = r'c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\test_debug.txt'
FAPI = "https://fapi.binance.com"

pat = re.compile(r'\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)')
sigs = []
with open(LOG, 'r', encoding='utf-8') as f:
    for l in f:
        m = pat.search(l)
        if m:
            dt = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S')
            sigs.append((m.group(3), m.group(2), float(m.group(4)), dt.timestamp()))

lines = [f'signals: {len(sigs)}']

# test first 5
for sym, d, px, t in sigs[:5]:
    ms = int(t * 1000)
    try:
        r = requests.get(f'{FAPI}/fapi/v1/klines', params={'symbol': sym, 'interval': '1m', 'startTime': ms, 'endTime': ms+30*60*1000, 'limit': 35}, timeout=10)
        k = r.json()
        n = len(k) if isinstance(k, list) else str(k)
        lines.append(f'{sym} {d} px={px} kl={n}')
    except Exception as e:
        lines.append(f'{sym} ERR: {e}')

with open(OUT, 'w', encoding='utf-8') as f:
    f.write('\n'.join(lines))
