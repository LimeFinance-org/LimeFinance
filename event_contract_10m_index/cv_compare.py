"""V4: compare all saved OOF models and probability-average ensembles against the LightGBM baseline per protocol."""
import itertools, sys
import numpy as np, pandas as pd
from cv_common import load, evaluate, CACHE

_, meta = load()
algos = [a for a in ["lgbm", "xgb", "cat", "logreg", "mlp", "cnn"] if (CACHE / f"oof_{a}.npy").exists()]
P = {a: np.load(CACHE / f"oof_{a}.npy") for a in algos}
cands = {a: P[a] for a in algos}
others = [a for a in algos if a != "lgbm"]
for r in range(2, len(algos) + 1):
    for combo in itertools.combinations(algos, r):
        cands["+".join(combo)] = np.mean([P[a] for a in combo], axis=0)
base = evaluate(meta, P["lgbm"], "lgbm").set_index(["block", "target"]).acc
rows = []
for name, p in cands.items():
    r = evaluate(meta, p, name).set_index(["block", "target"]).acc
    d = r - base
    rows.append({"model": name, **{f"{b[:2]}@{t}": round(r[(b, t)], 4) for b, t in r.index},
                 "mean_acc": round(r.mean(), 4), "mean_diff": round(d.mean(), 4),
                 "wins@20": int((d.xs(20, level="target") > 0).sum()), "min_diff@20": round(d.xs(20, level="target").min(), 4)})
res = pd.DataFrame(rows).sort_values("mean_diff", ascending=False)
res.to_csv(CACHE / "cv_compare.csv", index=False)
pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30)
print(res.to_string(index=False))
ok = res[(res["wins@20"] == 4) & (res.mean_diff >= 0.005)]
print("\nPASS per protocol (wins all 4 blocks @20 and mean diff >= 0.5pt):", ok.model.tolist() or "none")
