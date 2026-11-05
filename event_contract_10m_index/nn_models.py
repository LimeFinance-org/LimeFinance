"""V4 neural models (CPU PyTorch): tabular MLP and a sequence CNN over the last 64 minutes of raw channels + tabular features."""
import numpy as np, pandas as pd, torch, torch.nn as nn
from features import DATA, SYMS

torch.set_num_threads(4)
SEQ = 64
T0 = pd.Timestamp("2020-01-01")


def _channels(df, other_r):
    li = np.log(df.i_close)
    r = li.diff()
    v = r.rolling(240, min_periods=60).std()
    def z(x, w=1440):
        return (x - x.rolling(w, min_periods=w // 2).mean()) / x.rolling(w, min_periods=w // 2).std()
    ch = pd.DataFrame({
        "r": r / v, "rng": (np.log(df.i_high) - np.log(df.i_low)) / v,
        "basis": z(np.log(df.p_close) - li), "prem": z(df.m_close), "spot": z(np.log(df.s_close) - li),
        "taker": df.p_taker_buy_volume / df.p_volume.replace(0, np.nan) - 0.5, "lvol": z(np.log1p(df.p_quote_volume)),
        "other": other_r})
    return np.nan_to_num(ch.clip(-5, 5).to_numpy(np.float32), nan=0.0)


_SEQ_CACHE = {}


def seq_arrays():
    if not _SEQ_CACHE:
        raw = {s: pd.read_parquet(DATA / f"{s}_1m.parquet", columns=["i_close", "i_high", "i_low", "p_close", "m_close", "s_close",
                                                                       "p_taker_buy_volume", "p_volume", "p_quote_volume"]) for s in SYMS}
        rn = {}
        for s in SYMS:
            r = np.log(raw[s].i_close).diff()
            rn[s] = r / r.rolling(240, min_periods=60).std()
        for i, s in enumerate(SYMS):
            assert raw[s].index[0] == int(T0.value // 10**6)
            _SEQ_CACHE[i] = _channels(raw[s], rn[SYMS[1 - i]].values)
    return _SEQ_CACHE


def windows(meta_rows):
    """meta_rows: DataFrame with ts, sym -> (n, SEQ, C) float32 window ending at minute ts (inclusive)."""
    arr = seq_arrays()
    pos = ((meta_rows.ts.values - np.datetime64(T0)) // np.timedelta64(1, "m")).astype(np.int64)
    sym = meta_rows.sym.values.astype(int)
    out = np.empty((len(pos), SEQ, arr[0].shape[1]), np.float32)
    offs = np.arange(-SEQ + 1, 1)
    for s in (0, 1):
        m = sym == s
        if m.any():
            idx = np.clip(pos[m][:, None] + offs, 0, len(arr[s]) - 1)
            out[m] = arr[s][idx]
    return out


class MLP(nn.Module):
    def __init__(self, d):
        super().__init__()
        self.f = nn.Sequential(nn.Linear(d, 256), nn.GELU(), nn.Dropout(0.2), nn.Linear(256, 128), nn.GELU(), nn.Dropout(0.2), nn.Linear(128, 1))
    def forward(self, x):
        return self.f(x).squeeze(-1)


class CNN(nn.Module):
    def __init__(self, d, c=8):
        super().__init__()
        self.conv = nn.Sequential(nn.Conv1d(c, 32, 5, padding=2), nn.GELU(), nn.Conv1d(32, 32, 5, padding=4, dilation=2), nn.GELU(),
                                  nn.Conv1d(32, 32, 5, padding=8, dilation=4), nn.GELU())
        self.tab = nn.Sequential(nn.Linear(d, 128), nn.GELU(), nn.Dropout(0.1), nn.Linear(128, 64), nn.GELU())
        self.head = nn.Sequential(nn.Linear(128, 64), nn.GELU(), nn.Dropout(0.2), nn.Linear(64, 1))
    def forward(self, xt, xs):
        h = self.conv(xs.transpose(1, 2))
        h = torch.cat([h.mean(-1), h[..., -1]], 1)
        return self.head(torch.cat([h, self.tab(xt)], 1)).squeeze(-1)


def _train(model, n, get_batch, epochs, bs=2048, lr=1e-3, seed=0):
    g = np.random.default_rng(seed); torch.manual_seed(seed)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    steps = epochs * (n // bs); sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=lr, total_steps=steps)
    lossf = nn.BCEWithLogitsLoss(); model.train()
    for ep in range(epochs):
        perm = g.permutation(n)
        for k in range(n // bs):
            idx = np.sort(perm[k * bs:(k + 1) * bs])
            *xs, yb = get_batch(idx)
            opt.zero_grad(); loss = lossf(model(*xs), yb); loss.backward(); opt.step(); sched.step()
    model.eval(); return model


def _predict(model, n, get_x, bs=16384):
    out = np.empty(n, np.float32)
    with torch.no_grad():
        for k in range(0, n, bs):
            idx = np.arange(k, min(n, k + bs))
            out[idx] = torch.sigmoid(model(*get_x(idx))).numpy()
    return out


def train_mlp(Xtr, ytr, Xte, epochs=3):
    Xt, yt = torch.from_numpy(Xtr), torch.from_numpy(ytr.astype(np.float32))
    m = _train(MLP(Xtr.shape[1]), len(Xtr), lambda i: (Xt[i], yt[i]), epochs)
    Xe = torch.from_numpy(Xte)
    return _predict(m, len(Xte), lambda i: (Xe[i],))


def train_cnn(Xtr, ytr, tr_idx, Xte, te_idx, meta, epochs=2):
    mtr, mte = meta.iloc[tr_idx][["ts", "sym"]].reset_index(drop=True), meta.iloc[te_idx][["ts", "sym"]].reset_index(drop=True)
    Xt, yt = torch.from_numpy(Xtr), torch.from_numpy(ytr.astype(np.float32))
    m = _train(CNN(Xtr.shape[1]), len(Xtr), lambda i: (Xt[i], torch.from_numpy(windows(mtr.iloc[i])), yt[i]), epochs)
    Xe = torch.from_numpy(Xte)
    return _predict(m, len(Xte), lambda i: (Xe[i], torch.from_numpy(windows(mte.iloc[i]))))
