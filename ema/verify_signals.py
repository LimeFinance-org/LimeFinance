#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
验证 signal_log.csv 中的信号，按24h交易额区间统计盈利状况
同方向信号去重：持仓中不再开同方向仓
出场条件：EMA排列破坏（做多：不满足34>60>80>200；做空：不满足34<60<80<200）
"""
import requests, numpy as np, pandas as pd, os, warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

warnings.filterwarnings('ignore', category=RuntimeWarning)

SAVE_DIR = r"c:\Users\baby\Desktop\LimeFinance\ema"
LOG_FILE = os.path.join(SAVE_DIR, "signal_log.csv")
OUTPUT_FILE = os.path.join(SAVE_DIR, "signal_verify_result.xlsx")

SESSION = requests.Session()
ADAPTER = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
SESSION.mount('https://', ADAPTER)


def fetch_klines(symbol, limit=1000):
    """拉取最近N根1m K线"""
    url = "https://fapi.binance.com/fapi/v1/klines"
    try:
        resp = SESSION.get(url, params={"symbol": symbol, "interval": "1m",
                                         "limit": limit}, timeout=15)
        data = resp.json()
        if not data:
            return None
        df = pd.DataFrame(data, columns=["open_time","open","high","low","close","volume",
            "close_time","qav","trades","tbb","tbq","ignore"])
        for c in ["open","high","low","close","volume"]:
            df[c] = df[c].astype(float)
        df["open_time"] = df["open_time"].astype(np.int64)
        return df
    except:
        return None


def get_24h_volumes(symbols):
    """获取24h交易额"""
    url = "https://fapi.binance.com/fapi/v1/ticker/24hr"
    try:
        resp = SESSION.get(url, timeout=15)
        tickers = resp.json()
        vol_map = {}
        for t in tickers:
            sym = t["symbol"]
            if sym in symbols:
                try:
                    vol_map[sym] = float(t.get("quoteVolume", 0))
                except:
                    pass
        return vol_map
    except:
        return {}


def calc_emas(close_series):
    """计算EMA34/60/80/200"""
    e1 = close_series.ewm(span=34, adjust=False).mean()
    e2 = close_series.ewm(span=60, adjust=False).mean()
    e3 = close_series.ewm(span=80, adjust=False).mean()
    e4 = close_series.ewm(span=200, adjust=False).mean()
    return e1.values, e2.values, e3.values, e4.values


def find_bar_by_price(df, target_price, tolerance=0.0001):
    """通过价格匹配找到信号对应的K线索引"""
    closes = df["close"].values
    # 找到最接近目标价格的K线
    diff = np.abs(closes - target_price) / target_price
    idx = np.argmin(diff)
    if diff[idx] < tolerance:
        return idx
    return None


def simulate_trades(df_klines, signals_for_coin):
    """
    模拟交易：同方向去重，EMA排列破坏平仓
    """
    if df_klines is None or len(df_klines) < 250:
        return []

    close = df_klines["close"]
    e1, e2, e3, e4 = calc_emas(close)

    bull_align = (e1 > e2) & (e2 > e3) & (e3 > e4)
    bear_align = (e1 < e2) & (e2 < e3) & (e3 < e4)

    open_times = df_klines["open_time"].values
    closes = close.values

    trades = []
    current_pos = None

    # 按时间排序信号
    signals_sorted = sorted(signals_for_coin, key=lambda x: x["time"])

    for sig in signals_sorted:
        sig_dir = sig["direction"]
        entry_price = sig["price"]

        # 通过价格匹配找到K线索引
        idx = find_bar_by_price(df_klines, entry_price)
        if idx is None:
            continue

        # 同方向去重
        if current_pos is not None and current_pos["direction"] == sig_dir:
            continue

        # 反方向信号先平仓
        if current_pos is not None and current_pos["direction"] != sig_dir:
            exit_price = closes[idx]
            pnl = (exit_price - current_pos["entry_price"]) / current_pos["entry_price"] * 100
            if current_pos["direction"] == "做空":
                pnl = -pnl
            trades.append({
                "direction": current_pos["direction"],
                "entry_time": current_pos["entry_time"],
                "entry_price": current_pos["entry_price"],
                "exit_time": str(pd.Timestamp(open_times[idx], unit='ms', tz='UTC')),
                "exit_price": exit_price,
                "pnl_pct": pnl,
                "bars_held": idx - current_pos["entry_idx"],
                "still_open": False,
                "exit_reason": "反向信号"
            })
            current_pos = None

        # 开新仓
        current_pos = {
            "direction": sig_dir,
            "entry_idx": idx,
            "entry_price": entry_price,
            "entry_time": sig["time"]
        }

        # 从信号bar之后检查平仓
        for j in range(idx + 1, len(df_klines)):
            if sig_dir == "做多" and not bull_align[j]:
                exit_price = closes[j]
                pnl = (exit_price - entry_price) / entry_price * 100
                trades.append({
                    "direction": sig_dir,
                    "entry_time": current_pos["entry_time"],
                    "entry_price": entry_price,
                    "exit_time": str(pd.Timestamp(open_times[j], unit='ms', tz='UTC')),
                    "exit_price": exit_price,
                    "pnl_pct": pnl,
                    "bars_held": j - idx,
                    "still_open": False,
                    "exit_reason": "EMA多头排列破坏"
                })
                current_pos = None
                break
            elif sig_dir == "做空" and not bear_align[j]:
                exit_price = closes[j]
                pnl = (exit_price - entry_price) / entry_price * 100
                if sig_dir == "做空":
                    pnl = -pnl
                trades.append({
                    "direction": sig_dir,
                    "entry_time": current_pos["entry_time"],
                    "entry_price": entry_price,
                    "exit_time": str(pd.Timestamp(open_times[j], unit='ms', tz='UTC')),
                    "exit_price": exit_price,
                    "pnl_pct": pnl,
                    "bars_held": j - idx,
                    "still_open": False,
                    "exit_reason": "EMA空头排列破坏"
                })
                current_pos = None
                break

    # 未平仓仓位
    if current_pos is not None:
        last_idx = len(df_klines) - 1
        exit_price = closes[last_idx]
        pnl = (exit_price - current_pos["entry_price"]) / current_pos["entry_price"] * 100
        if current_pos["direction"] == "做空":
            pnl = -pnl
        trades.append({
            "direction": current_pos["direction"],
            "entry_time": current_pos["entry_time"],
            "entry_price": current_pos["entry_price"],
            "exit_time": "持仓中",
            "exit_price": exit_price,
            "pnl_pct": pnl,
            "bars_held": last_idx - current_pos["entry_idx"],
            "still_open": True,
            "exit_reason": "未平仓"
        })

    return trades


def main():
    df_signals = pd.read_csv(LOG_FILE, encoding="utf-8-sig")
    df_signals["时间"] = df_signals["时间"].astype(str)
    print(f"总信号数: {len(df_signals)}")

    symbols = df_signals["币种"].unique().tolist()
    print(f"涉及币种数: {len(symbols)}")

    print("获取24h交易额...")
    vol_map = get_24h_volumes(set(symbols))
    print(f"获取到 {len(vol_map)} 个币种的交易额")

    df_signals["交易额"] = df_signals["币种"].map(vol_map).fillna(0)

    print("\n拉取K线并模拟交易...")
    all_trades = []

    def process_coin(sym):
        sym_signals = df_signals[df_signals["币种"] == sym].sort_values("时间")
        if len(sym_signals) == 0:
            return sym, vol_map.get(sym, 0), []

        df_k = fetch_klines(sym, limit=1000)
        if df_k is None or len(df_k) < 250:
            return sym, vol_map.get(sym, 0), []

        sig_list = []
        for _, row in sym_signals.iterrows():
            sig_list.append({
                "time": row["时间"],
                "direction": row["方向"],
                "price": row["价格"],
                "tss": row["TSS分数"]
            })

        trades = simulate_trades(df_k, sig_list)
        return sym, vol_map.get(sym, 0), trades

    with ThreadPoolExecutor(max_workers=15) as executor:
        futures = {executor.submit(process_coin, sym): sym for sym in symbols}
        for future in as_completed(futures):
            sym, vol, trades = future.result()
            for t in trades:
                t["币种"] = sym
                t["交易额"] = vol
                all_trades.append(t)

    if not all_trades:
        print("没有可验证的交易! 检查价格匹配...")
        # 调试：检查几个信号的价格匹配
        for sym in symbols[:5]:
            df_k = fetch_klines(sym, limit=1000)
            if df_k is None:
                print(f"  {sym}: 无法获取K线")
                continue
            sym_sigs = df_signals[df_signals["币种"] == sym]
            for _, row in sym_sigs.head(2).iterrows():
                idx = find_bar_by_price(df_k, row["价格"])
                print(f"  {sym} 信号价格={row['价格']} 匹配idx={idx} " +
                      f"(K线价格范围: {df_k['close'].min():.6f} ~ {df_k['close'].max():.6f})")
        return

    df_trades = pd.DataFrame(all_trades)
    print(f"\n去重后交易笔数: {len(df_trades)}")
    print(f"  做多: {len(df_trades[df_trades['direction']=='做多'])}笔")
    print(f"  做空: {len(df_trades[df_trades['direction']=='做空'])}笔")

    # 按交易额区间统计
    volume_tiers = [
        ("全部", 0),
        (">2000万", 20_000_000),
        (">3000万", 30_000_000),
        (">4000万", 40_000_000),
        (">5000万", 50_000_000),
    ]

    print("\n" + "=" * 90)
    print(f"{'区间':<10} {'笔数':>6} {'做多':>6} {'做空':>6} {'胜率':>8} {'做多胜率':>10} {'做空胜率':>10} {'总收益%':>10} {'做多收益':>10} {'做空收益':>10} {'盈亏比':>8}")
    print("=" * 90)

    summary_rows = []
    for label, threshold in volume_tiers:
        if threshold == 0:
            subset = df_trades
        else:
            subset = df_trades[df_trades["交易额"] >= threshold]

        n = len(subset)
        if n == 0:
            print(f"{label:<10} {'0':>6}")
            summary_rows.append({"区间": label, "笔数": 0})
            continue

        longs = subset[subset["direction"] == "做多"]
        shorts = subset[subset["direction"] == "做空"]

        wins = (subset["pnl_pct"] > 0).sum()
        win_rate = wins / n * 100 if n > 0 else 0
        long_wins = (longs["pnl_pct"] > 0).sum() if len(longs) > 0 else 0
        long_wr = long_wins / len(longs) * 100 if len(longs) > 0 else 0
        short_wins = (shorts["pnl_pct"] > 0).sum() if len(shorts) > 0 else 0
        short_wr = short_wins / len(shorts) * 100 if len(shorts) > 0 else 0

        total_pnl = subset["pnl_pct"].sum()
        long_pnl = longs["pnl_pct"].sum() if len(longs) > 0 else 0
        short_pnl = shorts["pnl_pct"].sum() if len(shorts) > 0 else 0

        avg_win = subset[subset["pnl_pct"] > 0]["pnl_pct"].mean() if wins > 0 else 0
        avg_loss = subset[subset["pnl_pct"] <= 0]["pnl_pct"].mean() if (n - wins) > 0 else 0
        pf = abs(avg_win / avg_loss) if avg_loss != 0 else float('inf')

        print(f"{label:<10} {n:>6} {len(longs):>6} {len(shorts):>6} {win_rate:>7.1f}% {long_wr:>9.1f}% {short_wr:>9.1f}% {total_pnl:>10.2f} {long_pnl:>10.2f} {short_pnl:>10.2f} {pf:>8.2f}")

        summary_rows.append({
            "区间": label, "笔数": n,
            "做多笔数": len(longs), "做空笔数": len(shorts),
            "胜率%": round(win_rate, 1),
            "做多胜率%": round(long_wr, 1), "做空胜率%": round(short_wr, 1),
            "总收益%": round(total_pnl, 2),
            "做多收益%": round(long_pnl, 2), "做空收益%": round(short_pnl, 2),
            "盈亏比": round(pf, 2),
            "仍持仓": int(subset["still_open"].sum())
        })

    # 按方向统计
    print("\n" + "=" * 60)
    print("按方向统计（全部）:")
    for direction in ["做多", "做空"]:
        sub = df_trades[df_trades["direction"] == direction]
        n = len(sub)
        if n == 0: continue
        wins = (sub["pnl_pct"] > 0).sum()
        print(f"  {direction}: {n}笔, 胜率{wins/n*100:.1f}%, 总收益{sub['pnl_pct'].sum():.2f}%")
        print(f"    平均{sub['pnl_pct'].mean():.2f}%, 最大{sub['pnl_pct'].max():.2f}%, 最小{sub['pnl_pct'].min():.2f}%")
        still_open = sub["still_open"].sum()
        if still_open > 0:
            print(f"    仍持仓: {still_open}笔")

    # 按币种统计
    print("\n" + "=" * 60)
    print("按币种统计:")
    coin_stats = df_trades.groupby("币种").agg(
        笔数=("pnl_pct", "count"),
        胜率=("pnl_pct", lambda x: round((x > 0).sum() / len(x) * 100, 1)),
        总收益=("pnl_pct", "sum"),
        交易额=("交易额", "first")
    ).sort_values("总收益", ascending=False)
    print(coin_stats.to_string())

    # 保存Excel
    with pd.ExcelWriter(OUTPUT_FILE, engine="openpyxl") as writer:
        pd.DataFrame(summary_rows).to_excel(writer, sheet_name="区间统计", index=False)
        coin_stats.to_excel(writer, sheet_name="币种统计")
        df_trades.sort_values(["entry_time"]).to_excel(writer, sheet_name="交易明细", index=False)

    print(f"\n结果已保存: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
