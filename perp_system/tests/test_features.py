import numpy as np

from perp.research.features import candidate_events, symbol_features


def synth(n=3000, seed=0):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, n) + (rng.random(n) < 0.01) * rng.normal(0, 0.02, n)))
    o = np.r_[100, c[:-1]]
    h = np.maximum(o, c) * 1.001
    l = np.minimum(o, c) * 0.999
    qv = rng.lognormal(10, 1, n)
    return o, h, l, c, qv, qv * rng.uniform(0.3, 0.7, n), rng.integers(10, 500, n).astype(float)


def test_features_and_events_are_causal():
    base = synth()
    cut = 2200
    poisoned = tuple(np.r_[x[:cut], x[cut:] * 5 + 3] for x in base)
    fa, fb = symbol_features(*base), symbol_features(*poisoned)
    for k in fa:
        np.testing.assert_array_equal(fa[k][:cut], fb[k][:cut], err_msg=k)
    ea, ta = candidate_events(fa)
    eb, tb = candidate_events(fb)
    m = ea < cut
    np.testing.assert_array_equal(ea[m], eb[eb < cut])
    np.testing.assert_array_equal(ta[m], tb[eb < cut])
    assert m.sum() > 5
