"""统计信号爆发力：开仓后峰值收益（最高盈利）分析（只读 state）。

数据来源：state/s2_state.json 的 closed_positions（平仓历史存档）
与 positions 的 peak_price（当前持仓峰值）。
"""
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

state_path = Path(__file__).resolve().parent / "state" / "s2_state.json"
data = json.loads(state_path.read_text(encoding="utf-8"))
closed = data.get("closed_positions") or []
positions = data.get("positions") or {}

rows = []
for item in closed:
    if not isinstance(item, dict):
        continue
    peak = item.get("peak_gain_pct")
    if peak is None:
        continue
    rows.append({
        "ticker": item.get("ticker"),
        "source": item.get("source"),
        "peak_gain": peak,
        "pnl": item.get("pnl_pct"),
        "reason": item.get("reason"),
    })

# 当前持仓的峰值（实时）
for key, pos in positions.items():
    if not isinstance(pos, dict):
        continue
    peak_price = pos.get("peak_price")
    entry = (pos.get("trade") or {}).get("entryPrice") or pos.get("entry_price")
    if not peak_price or not entry:
        continue
    peak_gain = (peak_price - entry) / entry * 100
    rows.append({
        "ticker": pos.get("ticker"),
        "source": pos.get("source"),
        "peak_gain": peak_gain,
        "pnl": None,
        "reason": "持仓中",
    })

if not rows:
    print("暂无峰值数据（需引擎运行一段时间后记录）")
    raise SystemExit(0)

rows.sort(key=lambda r: r["peak_gain"] or 0, reverse=True)
gains = [r["peak_gain"] for r in rows if r["peak_gain"] is not None]
avg = sum(gains) / len(gains) if gains else 0.0
above30 = sum(1 for g in gains if g >= 30)
above50 = sum(1 for g in gains if g >= 50)
above100 = sum(1 for g in gains if g >= 100)

print(f"样本数: {len(gains)}（含已平仓 {sum(1 for r in rows if r['reason'] != '持仓中')} 笔 / 持仓中 {sum(1 for r in rows if r['reason'] == '持仓中')} 笔）")
print(f"平均峰值收益: {avg:+.1f}%")
print(f"峰值 ≥ +30%: {above30} 笔 ({above30 / len(gains) * 100:.0f}%)")
print(f"峰值 ≥ +50%: {above50} 笔 ({above50 / len(gains) * 100:.0f}%)")
print(f"峰值 ≥ +100%: {above100} 笔 ({above100 / len(gains) * 100:.0f}%)")
print()
print(f"{'代币':<12} {'来源':<6} {'峰值收益':>8} {'实际盈亏':>10}  状态")
for r in rows:
    pnl = "-" if r["pnl"] is None else f"{r['pnl']:+.1f}%"
    status = r["reason"] or ""
    print(f"{str(r['ticker'])[:10]:<12} {str(r['source'] or '-'):<6} {r['peak_gain']:+8.1f}% {pnl:>10}  {status[:30]}")
