"""Stream Binance spot 1s klines (BTCUSDT, ETHUSDT; 2020-01 .. 2026-11-04) from data.binance.vision and reduce each month to
per-minute 'intra-minute' features using ONLY seconds 0..CUTOFF-1 of each minute (10-second latency buffer before the
minute close that the label uses as entry). Raw zips are deleted after processing. Output: data/spot1s/<sym>-<period>.parquet"""
import io, os, sys, zipfile, subprocess, concurrent.futures as cf
from pathlib import Path
import numpy as np, pandas as pd

HERE = Path(__file__).resolve().parent
OUT = HERE / "data" / "spot1s"; OUT.mkdir(parents=True, exist_ok=True)
TMP = HERE / "data" / "tmp1s"; TMP.mkdir(parents=True, exist_ok=True)
B = "https://data.binance.vision/data/spot"
CUTOFF = 50
COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "count", "taker_buy_volume", "tbq", "ig"]


def reduce(df: pd.DataFrame) -> pd.DataFrame:
    t = df.open_time.values.astype("int64")
    if t.max() > 1e14: t = t // 1000  # microseconds -> ms
    sec = (t // 1000) % 60
    keep = sec < CUTOFF
    d = pd.DataFrame({"m": (t // 60000) * 60000, "s": sec, "c": df.close.values, "h": df.high.values, "l": df.low.values,
                      "v": df.volume.values, "tb": df.taker_buy_volume.values, "n": df["count"].values})[keep]
    d = d.sort_values(["m", "s"])
    d["lr"] = np.log(d.c)
    d["r1"] = d.groupby("m").lr.diff()
    g = d.groupby("m")
    out = pd.DataFrame(index=g.size().index)
    last = g.lr.last()
    def close_upto(smax):  # last close at second <= smax (ffill within minute)
        x = d[d.s <= smax].groupby("m").lr.last()
        return x.reindex(out.index)
    for k in [10, 20, 30]:
        out[f"s1_ret_l{k}"] = last - close_upto(CUTOFF - 1 - k)
    out["s1_ret_min"] = last - g.lr.first()
    out["s1_rv"] = g.r1.std()
    a = d.r1.abs(); d["ar"] = a
    idx = d.groupby("m").ar.idxmax().dropna()
    out["s1_maxjump"] = d.loc[idx.values, "r1"].set_axis(idx.index).reindex(out.index)
    hi, lo = np.log(g.h.max()), np.log(g.l.min())
    out["s1_pos"] = (last - lo) / (hi - lo).replace(0, np.nan)
    for k in [10, 30]:
        w = d[d.s >= CUTOFF - k].groupby("m")
        out[f"s1_tb_l{k}"] = (w.tb.sum() / w.v.sum().replace(0, np.nan)).reindex(out.index)
    vtot = g.v.sum().replace(0, np.nan)
    out["s1_vshare_l10"] = d[d.s >= CUTOFF - 10].groupby("m").v.sum().reindex(out.index) / vtot
    out["s1_nshare_l10"] = d[d.s >= CUTOFF - 10].groupby("m").n.sum().reindex(out.index) / g.n.sum().replace(0, np.nan)
    out["s1_active"] = g.n.apply(lambda x: (x > 0).sum()) if False else (d.n > 0).groupby(d.m).sum()
    out["s1_tb_all"] = g.tb.sum() / vtot
    out["s1_c49"] = last  # log spot close at second CUTOFF-1
    out.index.name = "open_time"
    return out.astype("float32")


def job(sym, period, daily=False):
    f = OUT / f"{sym}-{period}.parquet"
    if f.exists(): return f"skip {sym} {period}"
    kind = "daily" if daily else "monthly"
    url = f"{B}/{kind}/klines/{sym}/1s/{sym}-1s-{period}.zip"
    z = TMP / f"{sym}-{period}.zip"
    for i in range(5):
        r = subprocess.run(["curl", "-sS", "-f", "-m", "900", "-o", str(z), url], capture_output=True, text=True)
        if r.returncode == 0: break
    else:
        return f"MISS {sym} {period} {r.stderr.strip()[:80]}"
    with zipfile.ZipFile(z) as zz:
        raw = zz.read(zz.namelist()[0])
    z.unlink()
    df = pd.read_csv(io.BytesIO(raw), header=0 if raw[:9] == b"open_time" else None, names=COLS,
                     usecols=["open_time", "high", "low", "close", "volume", "count", "taker_buy_volume"])
    del raw
    reduce(df).to_parquet(f)
    return f"ok {sym} {period} {len(df)}"


if __name__ == "__main__":
    months = [p.strftime("%Y-%m") for p in pd.period_range("2020-01", "2026-10", freq="M")]
    jobs = [(s, m, False) for m in months for s in ["BTCUSDT", "ETHUSDT"]]
    jobs += [(s, f"2026-11-0{d}", True) for d in range(1, 5) for s in ["BTCUSDT", "ETHUSDT"]]
    with cf.ThreadPoolExecutor(int(sys.argv[1]) if len(sys.argv) > 1 else 3) as ex:
        for msg in ex.map(lambda j: job(*j), jobs):
            print(msg, flush=True)
    print("DONE", flush=True)
