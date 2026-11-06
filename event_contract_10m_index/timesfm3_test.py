"""V5 probe: Google TimesFM 3.0 (non-commercial licence; research use only) vs LightGBM OOF on the same minutes.
Mode 'price': context = last CTX index closes. Mode 'cov': plus past-only covariates (basis, premium index, spot gap,
perp taker-buy share, other asset's index return). Sample: random minutes in 2025-01-01..2026-11-04 (seed 0, same draw
as foundation_test.py)."""
import sys, time
import numpy as np, pandas as pd, torch
from timesfm import TimesFM3Forecaster
from cv_common import load, CACHE
from features import DATA, SYMS

MODE = sys.argv[1]; N = int(sys.argv[2]); CTX = int(sys.argv[3]) if len(sys.argv) > 3 else 512
H, BS = 10, 32
torch.set_num_threads(4)
_, meta = load()
oof = np.load(CACHE / "oof_lgbm.npy")
b4 = np.where((meta.ts >= "2025-01-01").values)[0]
idx = np.sort(np.random.default_rng(0).choice(b4, 30000, replace=False))[:N] if N <= 30000 else None
idx = np.sort(np.random.default_rng(0).choice(b4, 30000, replace=False))
idx = idx[np.random.default_rng(1).permutation(len(idx))[:N]]; idx.sort()
rows = meta.iloc[idx][["ts", "sym", "_ret_fwd"]].reset_index(drop=True); rows["p_lgbm"] = oof[idx]
T0 = pd.Timestamp("2020-01-01")
raw = {i: pd.read_parquet(DATA / f"{s}_1m.parquet", columns=["i_close", "p_close", "m_close", "s_close", "p_taker_buy_volume", "p_volume"])
       for i, s in enumerate(SYMS)}
ser = {}
for i in (0, 1):
    r = raw[i].ffill(); li = np.log(r.i_close)
    ser[i] = {"price": r.i_close.to_numpy(np.float32),
              "cov": np.stack([(np.log(r.p_close) - li).to_numpy(), r.m_close.to_numpy(), (np.log(r.s_close) - li).to_numpy(),
                               (r.p_taker_buy_volume / r.p_volume.replace(0, np.nan)).fillna(0.5).to_numpy()]).astype(np.float32)}
for i in (0, 1):
    other = np.log(raw[1 - i].i_close.ffill()).diff().fillna(0).to_numpy(np.float32)
    ser[i]["cov"] = np.vstack([ser[i]["cov"], other[None, :]])
pos = ((rows.ts.values - np.datetime64(T0)) // np.timedelta64(1, "m")).astype(np.int64)
fc = TimesFM3Forecaster.from_pretrained("google/timesfm-3.0-pytorch", device="cpu")
med, lo, hi = np.empty(N), np.empty(N), np.empty(N); t0 = time.time()
for k in range(0, N, BS):
    sl = range(k, min(N, k + BS))
    ctxs = [ser[int(rows.sym[j])]["price"][pos[j] - CTX + 1:pos[j] + 1] for j in sl]
    covs = [ser[int(rows.sym[j])]["cov"][:, pos[j] - CTX + 1:pos[j] + 1] for j in sl] if MODE == "cov" else None
    outs = list(fc.predict_batch(contexts=ctxs, horizon=H, past_only_covariates=covs, return_quantiles=True))
    for j, o in zip(sl, outs):
        q = np.asarray(o.quantiles); q = q.reshape(-1, q.shape[-1]) if q.ndim > 2 else q
        qh = q[H - 1] if q.shape[0] >= H else q[:, H - 1]
        lo[j], med[j], hi[j] = qh[0], qh[len(qh) // 2], qh[-1]
    if k % (BS * 10) == 0: print(k, f"{time.time() - t0:.0f}s", flush=True)
last = np.array([ser[int(s)]["price"][p] for s, p in zip(rows.sym.values, pos)])
rows["tf_up"] = med > last; rows["tf_conf"] = np.abs(med - last) / np.maximum(hi - lo, 1e-9)
rows.to_parquet(CACHE / f"timesfm3_{MODE}_{N}.parquet")
def acc_top(conf, up, frac):
    o = np.argsort(-conf)[:max(1, int(len(conf) * frac))]; r = rows._ret_fwd.values[o]
    return np.where(up[o], r > 0, r < 0).mean()
res = [{"model": n, **{f"top{int(f*100)}%": round(acc_top(c, u, f), 4) for f in [0.02, 0.05, 0.1, 0.25, 1.0]}}
       for n, c, u in [("LightGBM (OOF)", np.abs(rows.p_lgbm.values - .5), rows.p_lgbm.values > .5),
                       (f"TimesFM3 {MODE}", rows.tf_conf.values, rows.tf_up.values)]]
print(pd.DataFrame(res).to_string(index=False)); print("seconds per sample:", round((time.time() - t0) / N, 3))
