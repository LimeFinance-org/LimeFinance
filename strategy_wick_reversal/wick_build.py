"""逐币种生成：
- data/bars_{SYM}.parquet   回测用的 1m K 线（含 σ、候选标记）
- data/cand_{SYM}.parquet   候选点的特征 + 各 (TP, SL) 组合下的真实净收益标签 y_{combo}（做多 / 做空分别成行，side 列）
- artifacts/label_summary.json  候选点数量与不加模型时的自然结果
用法：python wick_build.py [SYM ...]（默认全部已下载的币种）
"""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

import wick_config as W
import wick_data as D

BAR_COLS = ["symbol", "time", "open_time", "open", "high", "low", "close", "sigma_pct", "contig", "valid_feat"]


def main():
    syms = sys.argv[1:] or [s for s in W.SYMBOLS if D.kline_path(s).exists()]
    W.DATA_DIR.mkdir(parents=True, exist_ok=True); W.ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    btc = D.build_symbol("BTCUSDT")
    sp = W.ARTIFACT_DIR / "label_summary.json"
    summ = json.loads(sp.read_text()) if sp.exists() else {}
    for sym in syms:
        df = btc.copy() if sym == "BTCUSDT" else D.build_symbol(sym)
        df = D.add_btc_context(df, btc)
        L, S = D.candidate_masks(df)
        df["cand_long"] = L; df["cand_short"] = S
        df[BAR_COLS + ["cand_long", "cand_short"]].to_parquet(W.DATA_DIR / f"bars_{sym}.parquet", index=False)
        feats = D.feature_columns(df)
        o, h, l, ct = df.open.to_numpy(), df.high.to_numpy(), df.low.to_numpy(), df.contig.to_numpy()
        parts, s = [], {}
        dev = (df.time <= pd.Timestamp(W.DEV_END)).to_numpy()
        for side, mask in ((1, L), (-1, S)):
            idx = np.flatnonzero(mask)
            c = df.iloc[idx][["symbol", "time", "open_time"] + feats].copy()
            c["side"] = np.int8(side); c["bar_idx"] = idx
            for tp, sl in D.COMBOS:
                ret, kind = D.tb_pct(o, h, l, ct, idx, side, tp, sl, D.HORIZON, W.TRADE_THROUGH)
                nm = D.combo_name(tp, sl)
                c[f"y_{nm}"] = D.net_label(ret, kind).astype(np.float32)
                c[f"y_kind_{nm}"] = kind
                d = dev[idx] & (kind >= 0)
                s.setdefault(nm, {})["long" if side == 1 else "short"] = {
                    "n": int(d.sum()), "tp_rate": round(float((kind[d] == 1).mean()), 3),
                    "sl_rate": round(float((kind[d] == 0).mean()), 3),
                    "timeout_rate": round(float((kind[d] == 2).mean()), 3),
                    "avg_net_pct": round(float(np.nanmean(D.net_label(ret, kind)[d]) * 100), 4)}
            parts.append(c)
        pd.concat(parts, ignore_index=True).to_parquet(W.DATA_DIR / f"cand_{sym}.parquet", index=False)
        s["candidates_per_day_dev"] = {"long": round(float(L[dev].sum() / 1090), 1), "short": round(float(S[dev].sum() / 1090), 1)}
        summ[sym] = s
        print(sym, s["candidates_per_day_dev"], {k: (v["long"]["avg_net_pct"], v["short"]["avg_net_pct"]) for k, v in s.items() if k.startswith("tp")}, flush=True)
        del df
    sp.write_text(json.dumps(summ, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
