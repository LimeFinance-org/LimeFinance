"""Live signal for Binance 10-minute event contracts (BTCUSDT / ETHUSDT, index price).

Run right after each minute closes (e.g. via cron at :00 seconds + 2s). Prints a signal only when model
confidence clears the frozen threshold; otherwise prints SKIP. Needs network access to fapi/api.binance.com.

    python predict_live.py                # primary rule from frozen_config.json
    python predict_live.py --rule top0.5pct
    python predict_live.py --loop         # run every minute forever
"""
import argparse, json, time
from pathlib import Path
import numpy as np, pandas as pd, requests, lightgbm as lgb
from features import build, SYMS

HERE = Path(__file__).resolve().parent
FAPI, SAPI = "https://fapi.binance.com", "https://api.binance.com"
N_MIN = 3000  # history needed for 1440-minute windows and EMA warm-up


def _pages(url, params, limit, n=N_MIN):
    end, rows = None, []
    while len(rows) < n:
        q = dict(params, interval="1m", limit=limit)
        if end:
            q["endTime"] = end
        r = requests.get(url, params=q, timeout=10); r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        rows = batch + rows
        end = batch[0][0] - 1
    df = pd.DataFrame([x[:11] for x in rows], columns=["open_time", "open", "high", "low", "close", "volume", "close_time",
                                                        "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume"])
    df = df.drop_duplicates("open_time").set_index("open_time").astype("float64")
    df.index = df.index.astype("int64")
    now_ms = time.time() * 1000
    return df[df.close_time < now_ms]  # closed candles only


def fetch(sym):
    idx = _pages(f"{FAPI}/fapi/v1/indexPriceKlines", {"pair": sym}, 1500)[["open", "high", "low", "close"]].add_prefix("i_")
    prp = _pages(f"{FAPI}/fapi/v1/klines", {"symbol": sym}, 1500)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("p_")
    prem = _pages(f"{FAPI}/fapi/v1/premiumIndexKlines", {"symbol": sym}, 1500)[["open", "high", "low", "close"]].add_prefix("m_")
    spot = _pages(f"{SAPI}/api/v3/klines", {"symbol": sym}, 1000)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("s_")
    df = idx.join(prp, how="outer").join(prem, how="outer").join(spot, how="outer")
    full = pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 60000, 60000)
    return df.reindex(full)


def once(models, feats, th):
    raw = {s: fetch(s) for s in SYMS}
    last_open = min(int(r.index.max()) for r in raw.values())
    df = build(raw, live=True)
    df = df[df.ts == pd.to_datetime(last_open, unit="ms")]
    decided_at = pd.to_datetime(last_open, unit="ms") + pd.Timedelta(minutes=1)
    for _, row in df.iterrows():
        x = row[feats].to_numpy(dtype="float64")[None, :]
        p = float(np.mean([m.predict(x)[0] for m in models]))
        conf = abs(p - 0.5)
        sym = SYMS[int(row.sym)]
        side = "UP" if p > 0.5 else "DOWN"
        tag = side if conf >= th else "SKIP"
        print(f"{decided_at:%Y-%m-%d %H:%M} UTC {sym} p_up={p:.4f} conf={conf:.4f} th={th:.4f} -> {tag}", flush=True)
    if len(df) < len(SYMS):
        print(f"{decided_at:%Y-%m-%d %H:%M} UTC: missing data for some symbol (gap) -> SKIP", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rule", default=None)
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args()
    cfg = json.load(open(HERE / "frozen_config.json"))
    rule = a.rule or cfg["primary_rule"]
    th = cfg["conf_thresholds"][rule]
    meta = json.load(open(HERE / "models" / "meta.json"))
    models = [lgb.Booster(model_file=str(f)) for f in sorted((HERE / "models").glob("lgbm_seed*.txt"))]
    while True:
        try:
            once(models, meta["features"], th)
        except Exception as e:  # network hiccup: skip this minute
            print("error:", e, flush=True)
        if not a.loop:
            break
        time.sleep(60 - time.time() % 60 + 2)


if __name__ == "__main__":
    main()
