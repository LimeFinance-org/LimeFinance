"""V3 features = V1 features (features.build) + 1s-spot intra-minute features (fetch_spot1s.py, seconds 0..49 only).
Rows 2020-01-02 .. 2026-11-04. Saved as features_v3_dev (>= 2021-01-01) and features_v3_holdout (2020)."""
import gc, glob
import numpy as np, pandas as pd
from features import build, DATA, SYMS

ROLL = ["s1_ret_l10", "s1_tb_l10", "s1_maxjump", "s1_vshare_l10", "s1_gap_idx"]
XS1 = ["s1_ret_l10", "s1_tb_l10", "s1_gap_idx"]


def s1_frame(sym, i_close: pd.Series) -> pd.DataFrame:
    e = pd.concat([pd.read_parquet(f) for f in sorted(glob.glob(str(DATA / "spot1s" / f"{sym}-*.parquet")))])
    e = e[~e.index.duplicated()].sort_index().reindex(i_close.index)
    e["s1_gap_idx"] = (e.s1_c49 - np.log(i_close)).astype("float32")
    e = e.drop(columns="s1_c49")
    for c in ROLL:
        for w in [3, 5]:
            e[f"{c}_m{w}"] = e[c].rolling(w).mean().astype("float32")
    return e


def build_v3():
    raw = {s: pd.read_parquet(DATA / f"{s}_1m.parquet") for s in SYMS}
    s1 = {s: s1_frame(s, raw[s].i_close) for s in SYMS}
    df = build(raw, live=False); gc.collect()
    df = df[df.ts >= "2020-01-02"].reset_index(drop=True)
    parts = []
    for i, s in enumerate(SYMS):
        own = s1[s].copy(); own["ts"] = pd.to_datetime(own.index, unit="ms"); own["sym"] = np.float32(i)
        oth = s1[SYMS[1 - i]][XS1].add_prefix("x_").copy(); oth["ts"] = pd.to_datetime(oth.index, unit="ms")
        parts.append(own.merge(oth, on="ts", how="left"))
    ext = pd.concat(parts, ignore_index=True); del s1, parts; gc.collect()
    df["sym"] = df["sym"].astype("float32"); ext["ts"] = ext.ts.astype(df.ts.dtype)
    df = df.merge(ext, on=["ts", "sym"], how="left")
    num = df.select_dtypes("float32").columns
    df[num] = df[num].where(np.isfinite(df[num]))
    return df


if __name__ == "__main__":
    df = build_v3()
    df[df.ts >= "2021-01-01"].reset_index(drop=True).to_parquet(DATA / "features_v3_dev.parquet")
    df[df.ts < "2021-01-01"].reset_index(drop=True).to_parquet(DATA / "features_v3_holdout.parquet")
    print(df.shape, "s1 coverage:", round(df.s1_ret_l10.notna().mean(), 4), df.ts.min(), df.ts.max())
