"""生成训练数据集：因果特征 + 大涨大跌标签。

输出
- data/dataset.pkl              所有币种合并后的逐 K 线特征与标签
- data/big_moves_{SYMBOL}.csv   每一段摆动行情（含是否为大涨/大跌）
- artifacts/label_summary.json  标注统计（dev/test 区间的大涨/大跌次数、幅度、标签占比）
"""
from __future__ import annotations

import json

import pandas as pd

import config as C
from features import add_btc_context, build_symbol
from labeling import label_symbol


def split_of(t: pd.Series) -> pd.Series:
    s = pd.Series("none", index=t.index)
    s[(t >= C.DEV_START) & (t <= C.DEV_END)] = "dev"
    s[(t >= C.TEST_START) & (t <= C.TEST_END)] = "test"
    return s


def main() -> None:
    C.ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    btc = build_symbol("BTCUSDT")
    frames, summary = [], {}
    for sym in C.SYMBOLS:
        df = btc.copy() if sym == "BTCUSDT" else build_symbol(sym)
        labels, legs = label_symbol(df)
        df = pd.concat([df, labels], axis=1).copy()
        df = add_btc_context(df, btc)
        df["split"] = split_of(df["time"])
        legs.to_csv(C.DATA_DIR / f"big_moves_{sym}.csv", index=False)
        frames.append(df)

        legs["split"] = split_of(legs["start_time"])
        s = {}
        for sp, g in legs.groupby("split"):
            big = g[g.big]
            s[sp] = {
                "swings": int(len(g)),
                "big_up": int((big.direction == "up").sum()),
                "big_down": int((big.direction == "down").sum()),
                "big_up_median_pct": round(float(big[big.direction == "up"].magnitude.median() * 100), 2)
                if (big.direction == "up").any() else None,
                "big_down_median_pct": round(float(big[big.direction == "down"].magnitude.median() * 100), 2)
                if (big.direction == "down").any() else None,
                "big_median_hours": float(big.bars.median()) if len(big) else None,
            }
        lab = df[df.entry.notna()]
        s["entry_label_share"] = {
            "long_zone": round(float((lab.entry == 1).mean()), 4),
            "short_zone": round(float((lab.entry == 2).mean()), 4),
            "none": round(float((lab.entry == 0).mean()), 4),
        }
        s["exit_long_share"] = round(float(lab.exit_long.mean()), 4)
        s["exit_short_share"] = round(float(lab.exit_short.mean()), 4)
        summary[sym] = s
        print(sym, json.dumps(s, ensure_ascii=False))

    data = pd.concat(frames, ignore_index=True)
    data.to_pickle(C.DATA_DIR / "dataset.pkl")
    (C.ARTIFACT_DIR / "label_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print("rows", len(data), "valid_feat", int(data.valid_feat.sum()))


if __name__ == "__main__":
    main()
