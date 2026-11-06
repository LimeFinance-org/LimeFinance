"""V5 probe: zero-shot pretrained time-series foundation model (Amazon Chronos-Bolt) vs LightGBM OOF on the same minutes.
Sample: random minutes in block B4 (2025-01-01..2026-11-04), BTC+ETH. Context: last 512 index closes up to minute t."""
import sys, time
import numpy as np, pandas as pd, torch
from chronos import BaseChronosPipeline
from cv_common import load, CACHE
from features import DATA, SYMS

MODEL = sys.argv[1] if len(sys.argv) > 1 else "amazon/chronos-bolt-small"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 30000
CTX, H = 512, 10
torch.set_num_threads(4)
_, meta = load()
oof = np.load(CACHE / "oof_lgbm.npy")
b4 = np.where((meta.ts >= "2025-01-01").values)[0]
rng = np.random.default_rng(0)
idx = np.sort(rng.choice(b4, N, replace=False))
rows = meta.iloc[idx][["ts", "sym", "_ret_fwd"]].reset_index(drop=True)
rows["p_lgbm"] = oof[idx]
T0 = pd.Timestamp("2020-01-01")
price = {i: pd.read_parquet(DATA / f"{s}_1m.parquet", columns=["i_close"]).i_close.ffill().to_numpy(np.float32) for i, s in enumerate(SYMS)}
pos = ((rows.ts.values - np.datetime64(T0)) // np.timedelta64(1, "m")).astype(np.int64)
pipe = BaseChronosPipeline.from_pretrained(MODEL, device_map="cpu", torch_dtype=torch.float32)
med, lo, hi = np.empty(N), np.empty(N), np.empty(N)
t0 = time.time(); bs = 256
for k in range(0, N, bs):
    sl = slice(k, min(N, k + bs))
    ctx = torch.tensor(np.stack([price[int(s)][p - CTX + 1:p + 1] for s, p in zip(rows.sym.values[sl], pos[sl])]))
    q, m = pipe.predict_quantiles(ctx, prediction_length=H, quantile_levels=[0.1, 0.5, 0.9])
    lo[sl], med[sl], hi[sl] = q[:, -1, 0].numpy(), q[:, -1, 1].numpy(), q[:, -1, 2].numpy()
    if k % (bs * 20) == 0: print(k, f"{time.time() - t0:.0f}s", flush=True)
last = np.array([price[int(s)][p] for s, p in zip(rows.sym.values, pos)])
rows["cf_dir_up"] = med > last
rows["cf_conf"] = np.abs(med - last) / np.maximum(hi - lo, 1e-9)
rows.to_parquet(CACHE / f"foundation_{MODEL.split('/')[-1]}.parquet")

def acc_top(conf, up, frac):
    k = max(1, int(len(conf) * frac)); o = np.argsort(-conf)[:k]
    r = rows._ret_fwd.values[o]
    return np.where(up[o], r > 0, r < 0).mean()

out = []
for name, conf, up in [("LightGBM (OOF)", np.abs(rows.p_lgbm.values - .5), rows.p_lgbm.values > .5),
                       (MODEL, rows.cf_conf.values, rows.cf_dir_up.values)]:
    out.append({"model": name, **{f"top{int(f*100)}%": round(acc_top(conf, up, f), 4) for f in [0.02, 0.05, 0.1, 0.25, 1.0]}})
print(pd.DataFrame(out).to_string(index=False))
print("direction agreement with LightGBM:", round(float((rows.cf_dir_up == (rows.p_lgbm > .5)).mean()), 4))
