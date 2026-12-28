"""
experiments/rescored_sweeps.py
==============================
The privacy, attack and Krum sweeps, scored on rows that contain enough fraud.

What is unchanged
-----------------
Everything that defines the experiments: data loaders, partitions, label noise,
12 training epochs, seed 42, the 11-point epsilon grid, 100 noise draws per
level with the same seeds, the attack strategies, the reputation rule, the Krum
regimes and the poisoning functions.  They are imported from the original sweeps
rather than copied, so the two cannot drift apart.

What is changed
---------------
Only the rows on which a finished model is scored.

    sweep                      original rows        rows used here
    -------------------------  -------------------  ------------------------------
    privacy, attack (Shapley)  first 500 of the     every validation fraud (at most
                               validation set       1,000) + 4,000 legitimate rows
    Krum                       first 5,000 of the   the whole test set
                               test set

Fraud is rare, so the original slices held few positives: 0 of 500 on ULB,
PaySim and AMLSim, and 4 of 5,000 on the ULB test set.  Balanced accuracy is
(recall + specificity) / 2 and does not depend on the class ratio, so scoring on
a fraud-enriched sample estimates the same quantity as the full validation set.
Windows are built on the full validation stream *before* rows are sampled, so
every scored window is one the detector would really see.

Self-check
----------
Each run also scores the original slice and compares it with the stored JSON of
the original sweep.  Agreement shows the trained models are the same and that
the evaluation rows are the only difference.  See `reproduction` in the output.

Output (never overwrites an original result)
--------------------------------------------
    results/private_incentive_sweep<cond>_fulleval.json
    results/economic_byzantine_sweep<cond>_fulleval.json
    results/byzantine_robustness_sweep<cond>_fulleval.json

Usage
-----
    python experiments/rescored_sweeps.py --dataset ulb --cache-dir D:/cache
    python experiments/rescored_sweeps.py --dataset banksim --partition customer \
        --stages privacy attack --cache-dir D:/cache
"""

import os
os.environ.setdefault("KMP_BLOCKTIME", "0")   # idle threads sleep at once: same results, less waste

import argparse
import copy
import itertools
import json
import multiprocessing as mp
import sys
import time
from math import factorial, log, sqrt

import numpy as np
import torch
import torch.nn as nn
import torch.optim as optim
from sklearn.metrics import average_precision_score
from torch.utils.data import DataLoader, Dataset

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (ADTCN_CONFIG, FEDERATION_CONFIG, INCENTIVE_CONFIG,
                    RESULTS_DIR, make_org_splits)
from experiments._dataset import (apply_to_model_cfg, provenance, resolve, suffix)
from experiments import byzantine_robustness_sweep as KR
from experiments import economic_byzantine_sweep as EC
from experiments import private_incentive_sweep as PI
from models.adtcn import SEQ_LEN, _Conv1dClassifier, group_starts, make_temporal_model
from models.federated_adtcn import FederatedADTCN
from models.federation_manager import FederationManager
from utils.metrics import compute_all_metrics, coalition_score

TAG         = "fulleval"
EPOCHS      = 12          # as in all three original sweeps
N_ORIG_VAL  = 500         # original Shapley slice
N_ORIG_TEST = 5000        # original Krum slice
MAX_FRAUD   = 1000
N_LEGIT     = 4000
SAMPLE_SEED = 0
THREADS     = 4           # the thread count every stored run used
CHUNK       = 1024        # windows per forward pass
WORKERS     = 4           # noise levels scored at the same time, one thread each


# ─── the same detector, assembled batch by batch ──────────────────────────────

class _LazyWindows(Dataset):
    """
    Windows built per batch, so a large bank needs its rows in memory once.

    `first` holds, for each row, the first row of its entity (`group_starts`).
    Windows then stay inside one entity, as in models.adtcn.build_sequences.
    """

    def __init__(self, X, y, first=None):
        self.X     = X
        self.y     = torch.tensor(np.asarray(y), dtype=torch.long)
        self.first = first

    def __len__(self):
        return len(self.X)

    def __getitem__(self, i):                                # pragma: no cover
        return self.__getitems__([i])

    def __getitems__(self, ids):
        i = np.asarray(ids)
        return torch.from_numpy(windows_at(self.X, i, self.first)), self.y[torch.from_numpy(i)]


def windows_at(X, rows, first=None):
    """The causal windows that end at `rows`, taken from the full stream X."""
    rows = np.asarray(rows)
    off  = np.arange(SEQ_LEN - 1, -1, -1)[None, :]
    return X[np.maximum(rows[:, None] - off, 0 if first is None else first[rows][:, None])]


class _FastConv1d(_Conv1dClassifier):
    """
    The plain CNN with an equal but faster global maximum over time.

    `amax` over the short last axis is slow, and moving time to the front first
    takes a tenth of the time.  A maximum involves no rounding, so outputs,
    gradients and trained weights stay bit-identical.
    """

    def forward(self, x):
        h = self.conv(x.permute(0, 2, 1))
        return self.head(h.permute(2, 0, 1).contiguous().amax(dim=0))


def _fast(model):
    if type(model) is _Conv1dClassifier:
        model.__class__ = _FastConv1d
    return model


class LeanADTCN(FederatedADTCN):
    """
    FederatedADTCN with the same training arithmetic and a smaller footprint.

    `fit` keeps the initial seed, the shuffling sampler, the batch size, the loss
    and the optimiser of ADTCN.fit; only the assembly of each batch is lazy.
    `predict` runs in chunks and accepts ready-made windows (3-D input).
    The three sweeps below train on ungrouped windows; federated_seed_check.py
    passes `groups` where run_baselines.py does.
    """

    def fit(self, X_train, y_train, verbose=False, groups=None):
        p = self.optimal_params
        batch = max(32, len(X_train) // p["steps_per_epoch"])
        self._n_raw = int(self.cfg["n_raw_features"])
        X = np.ascontiguousarray(X_train[:, :self._n_raw], dtype=np.float32)

        n_fraud = int(y_train.sum())
        w_fraud = (len(y_train) - n_fraud) / max(n_fraud, 1)
        torch.manual_seed(self.cfg["random_state"])
        self.model = _fast(make_temporal_model(
            n_features=self._n_raw, n_filters=p["hidden_neurons"],
            architecture=self.cfg.get("architecture", "cnn"),
            dropout=self.cfg.get("dropout_rate", 0.2)))
        loss_fn = nn.CrossEntropyLoss(
            weight=torch.tensor([1.0, w_fraud], dtype=torch.float32))
        opt = optim.Adam(self.model.parameters(), lr=self.cfg["learning_rate"])
        first = None if groups is None else group_starts(groups)
        loader = DataLoader(_LazyWindows(X, y_train, first), batch_size=batch,
                            shuffle=True, collate_fn=lambda b: b)
        self.model.train()
        for _ in range(p["epoch_count"]):
            for xb, yb in loader:
                opt.zero_grad()
                loss = loss_fn(self.model(xb), yb)
                loss.backward()
                opt.step()
        self.model.eval()
        self._cache = {}
        return self

    def load_weights(self, weights):
        self._cache = {}
        super().load_weights(weights)

    def predict(self, X, groups=None):
        cache = self.__dict__.setdefault("_cache", {})
        key = (id(X), len(X), None if groups is None else id(groups))
        if key not in cache:
            first = None if groups is None else group_starts(groups)
            out = np.empty(len(X), dtype=np.int64)
            with torch.no_grad():
                for a in range(0, len(X), CHUNK):
                    b = min(a + CHUNK, len(X))
                    w = X[a:b] if X.ndim == 3 else windows_at(X, np.arange(a, b), first)
                    out[a:b] = self.model(torch.from_numpy(w)).argmax(dim=1).numpy()
            cache[key] = out
        return cache[key]


def logit_margin(model, X, first=None):
    """Fraud logit minus legitimate logit for every row; positive means fraud."""
    out = np.empty(len(X), dtype=np.float32)
    with torch.no_grad():
        for a in range(0, len(X), CHUNK):
            b = min(a + CHUNK, len(X))
            z = model(torch.from_numpy(windows_at(X, np.arange(a, b), first)))
            out[a:b] = (z[:, 1] - z[:, 0]).numpy()
    return out


# ─── shared pieces ────────────────────────────────────────────────────────────

def score(y, pred):
    return coalition_score(compute_all_metrics(y, pred))


def confusion(y, pred):
    m = compute_all_metrics(y, pred)
    return {"bal_acc": 100.0 * coalition_score(m), "recall": m["Sensitivity"],
            "specificity": m["Specificity"], "mcc": m["MCC"],
            **{k: int(m[k]) for k in ("TP", "FP", "TN", "FN")}}


def shapley(v, n):
    """Exact Shapley values from a {coalition tuple: value} table, v(empty)=0."""
    phi = np.zeros(n)
    for i in range(n):
        others = [j for j in range(n) if j != i]
        for size in range(n):
            for S in itertools.combinations(others, size):
                c = factorial(size) * factorial(n - size - 1) / factorial(n)
                phi[i] += c * (v[tuple(sorted(S + (i,)))] - v[S])
    return phi


class Condition:
    """One dataset/partition: data, banks, and a cache of trained weights."""

    def __init__(self, dataset, partition, cache_dir):
        self.dataset, self.partition = dataset, partition
        self.name = f"{dataset}_{partition or 'stratified'}"
        self.cache = os.path.join(cache_dir, self.name)
        os.makedirs(self.cache, exist_ok=True)
        t0 = time.time()
        loader = resolve(dataset, partition, verbose=False)
        Xtr, Xva, Xte, ytr, yva, yte = loader.load(verbose=False)
        n_raw = int(loader.raw_feature_count)
        lean = lambda X: np.ascontiguousarray(X[:, :n_raw], dtype=np.float32)
        self.Xtr, self.Xva, self.Xte = lean(Xtr), lean(Xva), lean(Xte)
        del Xtr, Xva, Xte
        self.ytr, self.yva, self.yte = ytr, yva, yte
        self.loader = loader
        self.cfg = dict(ADTCN_CONFIG)
        self.cfg["epoch_count"] = EPOCHS
        apply_to_model_cfg(self.cfg, loader)
        self.prov = provenance(dataset, partition, loader)

        rng = np.random.default_rng(SAMPLE_SEED)
        fraud = np.where(yva == 1)[0]
        legit = np.where(yva == 0)[0]
        if len(fraud) > MAX_FRAUD:
            fraud = rng.choice(fraud, MAX_FRAUD, replace=False)
        legit = rng.choice(legit, min(N_LEGIT, len(legit)), replace=False)
        self.rows = np.sort(np.concatenate([fraud, legit]))
        self.Wv, self.yv = windows_at(self.Xva, self.rows), yva[self.rows]
        self.Wo, self.yo = (windows_at(self.Xva, np.arange(N_ORIG_VAL)),
                            yva[:N_ORIG_VAL])
        self.sample = {
            "shapley_rule": f"all validation frauds (max {MAX_FRAUD}) + "
                            f"{N_LEGIT} random legitimate rows, seed {SAMPLE_SEED}; "
                            f"windows built on the full validation stream",
            "shapley_rows": int(len(self.rows)), "shapley_fraud": int(self.yv.sum()),
            "original_shapley_rows": N_ORIG_VAL,
            "original_shapley_fraud": int(self.yo.sum()),
            "test_rows": int(len(yte)), "test_fraud": int(yte.sum()),
            "original_test_rows": N_ORIG_TEST,
            "original_test_fraud": int(yte[:N_ORIG_TEST].sum()),
        }
        self.log(f"loaded in {time.time() - t0:.0f}s  train={len(ytr):,} "
                 f"val={len(yva):,} test={len(yte):,}  sample={self.sample}")

    def log(self, msg):
        print(f"[{time.strftime('%H:%M:%S')}] {self.name}: {msg}", flush=True)

    def new_model(self):
        m = LeanADTCN(cfg=self.cfg)
        m.optimal_params = {"hidden_neurons": self.cfg["hidden_neurons"],
                            "epoch_count": EPOCHS,
                            "steps_per_epoch": self.cfg["steps_per_epoch"]}
        return m

    def train(self, key, X, y):
        """Train, or reload the weights a previous call saved under `key`."""
        path = os.path.join(self.cache, key + ".npz")
        m = self.new_model()
        if os.path.exists(path):
            m._n_raw = int(self.cfg["n_raw_features"])
            m.model = _fast(make_temporal_model(
                n_features=m._n_raw, n_filters=m.optimal_params["hidden_neurons"],
                architecture=self.cfg.get("architecture", "cnn"),
                dropout=self.cfg.get("dropout_rate", 0.2)))
            with np.load(path) as z:
                m.load_weights([z[k] for k in sorted(z.files)])
            m.model.eval()
            return m
        t0 = time.time()
        m.fit(X, y)
        np.savez(path, **{f"w{i:02d}": w for i, w in enumerate(m.extract_weights())})
        self.log(f"trained {key} on {len(y):,} rows in {time.time() - t0:.0f}s")
        return m

    def save(self, base, summary):
        p = os.path.join(RESULTS_DIR,
                         f"{base}{suffix(self.dataset, self.partition, TAG)}.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
        self.log(f"saved {os.path.relpath(p)}")

    def stored(self, base):
        p = os.path.join(RESULTS_DIR,
                         f"{base}{suffix(self.dataset, self.partition)}.json")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)


# ─── 1. privacy: noise on the weights versus noise on the contributions ───────

class CoalitionScorer:
    """Shapley values of a set of bank weights, on the original slice and the sample."""

    def __init__(self, model, both, cut, yo, yv, n):
        self.scratch, self.both, self.cut = model, both, cut
        self.yo, self.yv, self.n = yo, yv, n
        self.keys = [k for s in range(1, n + 1)
                     for k in itertools.combinations(range(n), s)]

    def __call__(self, weights):
        vo, vs = {(): 0.0}, {(): 0.0}
        for k in self.keys:
            self.scratch.load_weights([np.mean([weights[i][a] for i in k], axis=0)
                                       for a in range(len(weights[0]))])
            pred = self.scratch.predict(self.both)
            vo[k] = score(self.yo, pred[:self.cut])
            vs[k] = score(self.yv, pred[self.cut:])
        return shapley(vo, self.n), shapley(vs, self.n), vs


def _noisy_scores(phi, eps, delta):
    """The noisy contribution scores of _privatise_incentive before negative values are clipped."""
    c = float(np.linalg.norm(phi)) + 1e-12
    return phi + np.random.normal(0, c * sqrt(2 * log(1.25 / delta)) / eps, size=phi.shape)


def order_stats(chan, scores, phi):
    """
    How often the order of the noisy scores differs from the order of `phi`.

    The original sweep compares the clipped shares and breaks ties by bank index.
    Two banks clipped to zero then count as correctly ordered whenever the lower
    index should be paid more, which flatters strong noise on the published
    scores.  Here the order is read from the scores themselves, and equal scores
    count as a wrong order.
    """
    ref = np.argsort(-phi)
    r = np.round(np.asarray(scores), 9)
    tied = np.array([len(set(x)) < len(x) for x in r])
    same = np.array([(np.argsort(-x) == ref).all() for x in r]) & ~tied
    rho = [0.0 if len(set(x)) == 1 else PI._spearman(x, phi) for x in r]
    return {f"{chan}_order_wrong": int((~same).sum()),
            f"{chan}_tied_draws": int(tied.sum()),
            f"{chan}_rank_corr": float(np.mean(rho))}


def _privacy_level(job):
    """
    Every noise draw of one privacy level, on a single thread.

    The draws are seeded by their own index, so levels do not depend on each
    other and may run in any order or at the same time.  A forward pass gives
    the same predictions on one thread as on four (checked on 27 Dec 2026).
    """
    eps, repeats, models, attribute, phi_o, phi_s, true = job
    torch.set_num_threads(1)
    # Tensors reach a worker through shared memory.  Without a private copy, all
    # workers would load their noisy weights into one and the same model.
    attribute.scratch = copy.deepcopy(attribute.scratch)
    assert not any(t.is_shared() for t in attribute.scratch.model.state_dict().values())
    norm = FederationManager._normalise_shapley
    n = len(models)
    fm = FederationManager(n_orgs=n, cfg=dict(FEDERATION_CONFIG))
    pool, delta = INCENTIVE_CONFIG["federation_pool"], FEDERATION_CONFIG["dp_delta"]
    acc = {k: {"inv": 0, "top": 0, "err": [], "rho": []}
           for k in ("w_orig", "w_new", "o_orig", "o_new")}
    utility, scores = [], {"weight": [], "output": []}
    for rep in range(repeats):
        np.random.seed(3000 + rep)
        noisy = [m.extract_weights_with_dp(epsilon=eps, delta=delta,
                                           adaptive_sensitivity=True)
                 for m in models]
        po, ps, v = attribute(noisy)
        utility.append(100.0 * v[tuple(range(n))])
        scores["weight"].append(ps)
        draws = {"w_orig": norm(po), "w_new": norm(ps)}
        for tag, phi in (("o_orig", phi_o), ("o_new", phi_s)):
            np.random.seed(3000 + rep)
            draws[tag] = fm._privatise_incentive(phi, eps, delta, None)
        np.random.seed(3000 + rep)
        scores["output"].append(_noisy_scores(phi_s, eps, delta))
        assert np.allclose(norm(scores["output"][-1]), draws["o_new"])
        for tag, w in draws.items():
            t = true[tag[2:]]
            a = acc[tag]
            a["inv"] += int(PI._rank_inverted(w, t))
            a["top"] += int(np.argmax(w) != np.argmax(t))
            a["err"].append(float(np.abs(pool * (w - t)).sum()))
            a["rho"].append(PI._spearman(w, t))
    row = {"epsilon": eps, "n_repeats": repeats,
           "global_bal_acc_weight_noise": float(np.mean(utility)),
           "global_bal_acc_weight_noise_sd": float(np.std(utility, ddof=1))}
    for chan, tag in (("weight", "w_new"), ("output", "o_new")):
        a = acc[tag]
        row.update({f"{chan}_inversions": a["inv"],
                    f"{chan}_inversion_rate": a["inv"] / repeats,
                    f"{chan}_top1_changed": a["top"],
                    f"{chan}_token_err": float(np.mean(a["err"])),
                    f"{chan}_spearman": float(np.nanmean(a["rho"]))})
    row["original_slice"] = {"weight_inversions": acc["w_orig"]["inv"],
                             "output_inversions": acc["o_orig"]["inv"]}
    for chan in scores:
        row.update(order_stats(chan, scores[chan], phi_s))
    row["weight_scores"] = "; ".join(" ".join(f"{x:.9f}" for x in s) for s in scores["weight"])
    row["scoring_model"] = "private to the worker"
    return row


def run_privacy(c, repeats=100, grid=None):
    t0 = time.time()
    grid = [float(e) for e in (grid or PI.DEFAULT_EPS_GRID)]
    splits = c.loader.split_for_orgs(c.Xtr, c.ytr)
    names = list(splits)
    n = len(names)
    models = {}
    for nm, (X, y) in splits.items():
        noise = PI.ORG_LABEL_NOISE.get(nm, 0.0)
        key = f"org_{nm}" + (f"_noise{int(100 * noise)}" if noise else "")
        models[nm] = c.train(key, X, PI._corrupt_labels(y, noise))
    del splits

    attribute = CoalitionScorer(copy.deepcopy(models[names[0]]),
                                np.concatenate([c.Wo, c.Wv]), len(c.Wo),
                                c.yo, c.yv, n)
    norm = FederationManager._normalise_shapley
    clean = [m.extract_weights() for m in models.values()]
    phi_o, phi_s, v_s = attribute(clean)
    true = {"orig": norm(phi_o), "new": norm(phi_s)}
    c.log(f"clean shares  original slice {np.round(true['orig'], 3)}  "
          f"sample {np.round(true['new'], 3)}")
    pool = INCENTIVE_CONFIG["federation_pool"]

    jobs = [(eps, repeats, list(models.values()), attribute, phi_o, phi_s, true)
            for eps in grid]
    rows = []
    with mp.get_context("spawn").Pool(WORKERS) as workers:
        for row in workers.imap(_privacy_level, jobs):
            rows.append(row)
            c.log(f"eps={row['epsilon']:>7g}  wrong order: "
                  f"weights {row['weight_inversions']:>3}  "
                  f"published {row['output_inversions']:>3}   | original slice "
                  f"{row['original_slice']['weight_inversions']:>3} "
                  f"{row['original_slice']['output_inversions']:>3}  "
                  f"| noisy global {row['global_bal_acc_weight_noise']:.1f}%")

    old = c.stored("private_incentive_sweep")
    check = None
    if old:
        by = {r["epsilon"]: r for r in old["sweep"]}
        cells = [(r["original_slice"][f"{ch}_inversions"],
                  by[r["epsilon"]][f"{ch}_inversions"])
                 for r in rows if r["epsilon"] in by for ch in ("weight", "output")]
        check = {"stored_clean_shares": old["ground_truth"]["weights"],
                 "rerun_clean_shares": true["orig"].tolist(),
                 "cells_compared": len(cells),
                 "cells_identical": sum(int(a == b) for a, b in cells),
                 "largest_count_difference": max(abs(a - b) for a, b in cells)}
        c.log(f"reproduction of stored run: {check}")

    c.save("private_incentive_sweep", {
        "task": "privacy sweep (weight channel vs published contributions), rescored",
        **c.prov, "tag": TAG, "evaluation": c.sample, "org_names": names,
        "n_orgs": n, "org_label_noise": PI.ORG_LABEL_NOISE,
        "d_weights": int(sum(w.size for w in clean[0])),
        "n_repeats": repeats, "epoch_count": EPOCHS, "eps_grid": grid,
        "federation_pool": pool,
        "ground_truth": {"weights": true["new"].tolist(),
                         "shapley": phi_s.tolist(),
                         "tokens": (pool * true["new"]).tolist(),
                         "coalitions": {"+".join(names[i] for i in k): float(x)
                                        for k, x in v_s.items() if k}},
        "sweep": rows, "reproduction": check,
        "elapsed_sec": round(time.time() - t0, 1)})


# ─── 2. attacks on the incentive ──────────────────────────────────────────────

def vote(models, excluded, X, y):
    """Counts of the majority vote without the excluded banks (rule of EC._consensus_bal_acc)."""
    voters = [m for nm, m in models.items() if nm not in excluded]
    fraud_votes = sum(np.asarray(m.predict(X)) for m in voters)
    return confusion(y, (fraud_votes * 2 > len(voters)).astype(int))


def run_attack(c, n_rounds=12):
    t0 = time.time()
    splits = c.loader.split_for_orgs(c.Xtr, c.ytr)
    honest = {nm: c.train(f"org_{nm}", X, y) for nm, (X, y) in splits.items()}
    del splits
    names = list(honest)
    primary, secondary = names[-1], names[-2]
    out = {"orig": [], "new": []}
    for strat in EC.STRATEGIES:
        atk = {nm: EC.make_attacker(strat, honest[nm]) for nm in (primary, secondary)}
        for who in ([primary], [secondary, primary]):
            for tag, (W, y) in (("orig", (c.Wo, c.yo)), ("new", (c.Wv, c.yv))):
                sc = EC.run_scenario(strat, who, honest, atk, W, y,
                                     c.Xte, c.yte, n_rounds)
                out[tag].append(sc)
            s = out["new"][-1]
            present = {nm: atk[nm] if nm in who else honest[nm] for nm in names}
            for field, excluded in (("without", ()), ("with", s["isolated_orgs"])):
                v = s[f"vote_{field}_isolation"] = vote(present, excluded, c.Xte, c.yte)
                assert abs(v["bal_acc"] - s[f"acc_{field}_incentive"]) < 1e-6
            c.log(f"{strat:<12} x{len(who)}  shares "
                  f"{ {k: round(v, 3) for k, v in s['shapley_weights'].items()} }  "
                  f"reputation { {k: round(v, 2) for k, v in s['final_reputation'].items()} }  "
                  f"isolated {s['isolated_orgs']}  gap {s['acc_gap']:+.2f}")

    old = c.stored("economic_byzantine_sweep")
    check = None
    if old:
        diffs, iso = [], 0
        for a, b in zip(out["orig"], old["scenarios"]):
            assert (a["strategy"], a["attackers"]) == (b["strategy"], b["attackers"])
            diffs += [abs(a["shapley_weights"][k] - b["shapley_weights"][k]) for k in names]
            iso += int(a["isolated_orgs"] == b["isolated_orgs"])
        check = {"scenarios": len(old["scenarios"]), "same_isolation": iso,
                 "largest_share_difference": max(diffs),
                 "largest_accuracy_difference": max(
                     abs(a[k] - b[k]) for a, b in zip(out["orig"], old["scenarios"])
                     for k in ("acc_without_incentive",))}
        c.log(f"reproduction of stored run: {check}")

    c.save("economic_byzantine_sweep", {
        "task": "attacks on the incentive, rescored", **c.prov, "tag": TAG,
        "evaluation": c.sample, "org_names": names, "n_rounds": n_rounds,
        "epoch_count": EPOCHS, "rep_bounds": [EC.REP_FLOOR, EC.REP_CEIL],
        "rep_gain": EC.REP_GAIN, "metric": "balanced accuracy (Sens+Spec)/2",
        "honest_models": {nm: confusion(c.yte, m.predict(c.Xte))
                          for nm, m in honest.items()},
        "scenarios": out["new"], "reproduction": check,
        "elapsed_sec": round(time.time() - t0, 1)})


# ─── 3. Krum against poisoned updates ─────────────────────────────────────────

def run_krum(c, seed=42):
    t0 = time.time()
    regimes = []
    for n, f, n_atk in KR.REGIMES:
        rng = np.random.default_rng(seed)
        splits = c.loader.split_for_orgs(c.Xtr, c.ytr, org_splits=make_org_splits(n))
        names = list(splits)
        models, flipped = {}, {}
        for nm, (X, y) in splits.items():
            models[nm] = c.train(f"n{n}_{nm}", X, y)
        for nm in names[-n_atk:]:
            X, y = splits[nm]
            flipped[nm] = c.train(f"n{n}_{nm}_flipped", X,
                                  (1 - y).astype(y.dtype)).extract_weights()
        del splits
        W = {nm: m.extract_weights() for nm, m in models.items()}
        scratch = copy.deepcopy(models[names[0]])
        fm = FederationManager(n_orgs=n, cfg={**FEDERATION_CONFIG, "byzantine_f": f})

        def judge(model):
            s = logit_margin(model, c.Xte)
            assert np.isfinite(s).all()
            pred = (s > 0).astype(np.int64)
            return pred, {**confusion(c.yte, pred),
                          "ap": float(average_precision_score(c.yte, s))}

        def evaluate(weights):
            scratch.load_weights(weights)
            pred, m = judge(scratch.model)
            return m, 100.0 * score(c.yte[:N_ORIG_TEST], pred[:N_ORIG_TEST])

        honest = [W[nm] for nm in names]
        ref_avg, ref_avg_o = evaluate(KR.fedavg(honest))
        _, ref_idx, _ = fm._krum_aggregate(honest)
        ref_kr, ref_kr_o = evaluate(honest[ref_idx])
        bad = set(range(n - n_atk, n))
        attacks = []
        for attack in KR.ATTACKS:
            wl = []
            for i, nm in enumerate(names):
                if i not in bad:
                    wl.append(W[nm])
                elif attack == "label-flip":
                    wl.append(flipped[nm])
                else:
                    wl.append(KR.poison_weights(attack, W[nm], rng))
            kw, ki, ks = fm._krum_aggregate(wl)
            kr, kr_o = evaluate(kw)
            av, av_o = evaluate(KR.fedavg(wl))
            attacks.append({
                "attack": attack, "krum_selected_idx": int(ki),
                "krum_selected_org": names[ki], "attacker_selected": bool(ki in bad),
                "krum_acc": kr["bal_acc"], "fedavg_acc": av["bal_acc"],
                "krum_advantage": kr["bal_acc"] - av["bal_acc"],
                "krum": kr, "fedavg": av,
                "krum_scores": {names[i]: float(ks[i]) for i in range(n)},
                "original_slice": {"krum_acc": kr_o, "fedavg_acc": av_o}})
            c.log(f"n={n} f={f} {attack:<10} selected {names[ki]} "
                  f"{'(ATTACKER)' if ki in bad else '(honest)':<11} "
                  f"krum {kr['bal_acc']:.2f}  fedavg {av['bal_acc']:.2f}")
        regimes.append({
            "n_orgs": n, "byzantine_f": f, "n_attackers": n_atk,
            "theorem_ok": n >= 2 * f + 3, "org_names": names,
            "attacker_orgs": names[-n_atk:],
            "ref_krum_acc": ref_kr["bal_acc"], "ref_fedavg_acc": ref_avg["bal_acc"],
            "ref_krum": ref_kr, "ref_fedavg": ref_avg,
            "original_slice": {"ref_krum_acc": ref_kr_o, "ref_fedavg_acc": ref_avg_o},
            "honest_models": {nm: judge(m.model)[1] for nm, m in models.items()},
            "attacks": attacks})

    old = c.stored("byzantine_robustness_sweep")
    check = None
    if old:
        d, same = [], 0
        for a, b in zip(regimes, old["regimes"]):
            d += [abs(a["original_slice"][k] - b[k])
                  for k in ("ref_krum_acc", "ref_fedavg_acc")]
            for x, y in zip(a["attacks"], b["attacks"]):
                same += int(x["krum_selected_idx"] == y["krum_selected_idx"])
                d += [abs(x["original_slice"][k] - y[k])
                      for k in ("krum_acc", "fedavg_acc")]
        check = {"cells": sum(len(r["attacks"]) for r in old["regimes"]),
                 "same_selection": same, "largest_accuracy_difference": max(d)}
        c.log(f"reproduction of stored run: {check}")

    c.save("byzantine_robustness_sweep", {
        "task": "Krum against poisoned updates, rescored on the full test set",
        **c.prov, "tag": TAG, "evaluation": c.sample,
        "metric": "balanced accuracy (Sens+Spec)/2 of the global model on test",
        "attacks": KR.ATTACKS, "scale_lambda": KR.SCALE_LAMBDA,
        "epoch_count": EPOCHS, "regimes": regimes, "reproduction": check,
        "elapsed_sec": round(time.time() - t0, 1)})


STAGES = {"privacy": run_privacy, "attack": run_attack, "krum": run_krum}

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--partition", default=None)
    ap.add_argument("--stages", nargs="+", choices=list(STAGES), default=list(STAGES))
    ap.add_argument("--cache-dir", required=True,
                    help="where trained weights are kept between calls")
    a = ap.parse_args()
    torch.set_num_threads(THREADS)
    cond = Condition(a.dataset, a.partition, a.cache_dir)
    for s in a.stages:
        STAGES[s](cond)
    cond.log("finished")
