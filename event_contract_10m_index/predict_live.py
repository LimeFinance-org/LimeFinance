"""Live signals for Binance 10-minute event contracts (BTCUSDT / ETHUSDT, index price).

Default mode (holdout-validated): fire when model confidence is in the top share of the trailing 7 days of
confidences, sized to --per-day signals per day (both symbols together). Start-up back-fills 7 days of predictions.

    python train_live.py                       # once: trains models_live/ on all data
    python predict_live.py --per-day 20 --loop # every minute: UP / DOWN / SKIP per symbol
    python predict_live.py --per-day 20 --anti-cluster --loop   # max one signal per symbol per 10 min (lower drawdown)
    python predict_live.py --fixed top0.2pct --models models   # old V1 fixed-threshold mode (models from train_final.py)

Needs network access to fapi.binance.com and api.binance.com.
"""
import argparse, collections, json, time
from pathlib import Path
import numpy as np, pandas as pd, requests, lightgbm as lgb
from features import build, SYMS

HERE = Path(__file__).resolve().parent
FAPI, SAPI = "https://fapi.binance.com", "https://api.binance.com"
WINDOW_DAYS = 7
N_MIN = 3000  # history needed for 1440-minute windows and EMA warm-up


def _pages(url, params, limit, n):
    end, rows = None, []
    while len(rows) < n:
        q = dict(params, interval="1m", limit=limit, **({"endTime": end} if end else {}))
        r = requests.get(url, params=q, timeout=15); r.raise_for_status(); batch = r.json()
        if not batch: break
        rows = batch + rows; end = batch[0][0] - 1
    df = pd.DataFrame([x[:11] for x in rows], columns=["open_time", "open", "high", "low", "close", "volume", "close_time",
                                                        "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume"])
    df = df.drop_duplicates("open_time").set_index("open_time").astype("float64")
    df.index = df.index.astype("int64")
    return df[df.close_time < time.time() * 1000]  # closed candles only


def fetch(sym, n=N_MIN):
    idx = _pages(f"{FAPI}/fapi/v1/indexPriceKlines", {"pair": sym}, 1500, n)[["open", "high", "low", "close"]].add_prefix("i_")
    prp = _pages(f"{FAPI}/fapi/v1/klines", {"symbol": sym}, 1500, n)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("p_")
    prem = _pages(f"{FAPI}/fapi/v1/premiumIndexKlines", {"symbol": sym}, 1500, n)[["open", "high", "low", "close"]].add_prefix("m_")
    spot = _pages(f"{SAPI}/api/v3/klines", {"symbol": sym}, 1000, n)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("s_")
    df = idx.join(prp, how="outer").join(prem, how="outer").join(spot, how="outer")
    return df.reindex(pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 60000, 60000))


def predict(models, feats, n):
    df = build({s: fetch(s, n) for s in SYMS}, live=True)
    p = np.mean([m.predict(df[feats].to_numpy("float64")) for m in models], axis=0)
    return df[["ts", "sym"]].assign(p=p)


LAST_FIRE = {}


def emit(r, th, anti_cluster=False):
    conf = abs(r.p - 0.5); side = "UP" if r.p > 0.5 else "DOWN"
    tag = side if conf >= th else "SKIP"
    if tag != "SKIP" and anti_cluster:
        last = LAST_FIRE.get(r.sym)
        if last is not None and r.ts - last < pd.Timedelta(minutes=10):
            tag = "SKIP(cluster)"
        else:
            LAST_FIRE[r.sym] = r.ts
    print(f"{r.ts + pd.Timedelta(minutes=1):%Y-%m-%d %H:%M} UTC {SYMS[int(r.sym)]} p_up={r.p:.4f} conf={conf:.4f} "
          f"th={th:.4f} -> {tag}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-day", type=float, default=10, help="target signals/day (rolling 7-day quantile threshold)")
    ap.add_argument("--fixed", default=None, help="use a fixed V1 threshold from frozen_config.json instead, e.g. top0.2pct")
    ap.add_argument("--models", default="models_live")
    ap.add_argument("--anti-cluster", action="store_true", help="at most one signal per symbol per 10 minutes")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args()
    mdir = HERE / a.models
    meta = json.load(open(mdir / "meta.json"))
    models = [lgb.Booster(model_file=str(f)) for f in sorted(mdir.glob("lgbm_*.txt"))]
    if a.fixed:
        fixed_th = json.load(open(HERE / "frozen_config.json"))["conf_thresholds"][a.fixed]
        seen, confs = set(), None
    else:
        print(f"back-filling {WINDOW_DAYS} days to initialise the rolling threshold ...", flush=True)
        hist = predict(models, meta["features"], WINDOW_DAYS * 1440 + N_MIN)
        maxlen = WINDOW_DAYS * 2 * 1440
        confs = collections.deque(np.abs(hist.p.values - 0.5)[-maxlen:], maxlen=maxlen)
        seen = set(zip(hist.ts, hist.sym))
        q = 1 - a.per_day / (2 * 1440)
    while True:
        try:
            cur = predict(models, meta["features"], N_MIN)
            th = fixed_th if a.fixed else float(np.quantile(np.fromiter(confs, float), q))
            new = cur[[(t, s) not in seen for t, s in zip(cur.ts, cur.sym)]]
            if a.fixed:
                new = cur[cur.ts == cur.ts.max()]
            for r in new.itertuples():
                emit(r, th, a.anti_cluster); seen.add((r.ts, r.sym))
                if confs is not None: confs.append(abs(r.p - 0.5))
        except Exception as e:  # network hiccup: skip this minute
            print("error:", e, flush=True)
        if not a.loop: break
        time.sleep(60 - time.time() % 60 + 2)


if __name__ == "__main__":
    main()
