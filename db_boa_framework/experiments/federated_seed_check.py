"""
experiments/federated_seed_check.py
===================================
The federated ablation of run_baselines.py, repeated over training seeds.

results/baselines*.json hold one training run per condition.  This script repeats
all four arms (FedAvg, FedAvg+Krum, FedAvg+DP and the full pipeline) for several
training seeds.  Everything else stays as in run_baselines.py: the data split,
the three banks, the windows (entity-linked for the customer and bank
partitions), the detector configuration (read from the stored file), 30 epochs,
the aggregation rules, the noise mechanism and the whole test set.  Two values
are stored next to the metrics of run_baselines.py, which use a threshold of 0.5:
average precision (`AP`), which needs no threshold, and `MCC_tuned`, the test MCC
at the threshold that gives the same model its highest MCC on the validation set.

Seed 42 is the seed of the stored runs and doubles as a reproduction check.  The
default seeds are those of detector_multiseed.json.  The noise of the two privacy
arms is drawn from the same seed, one draw per arm as in run_baselines.py.

Trained banks are cached, so conditions and seeds can run in separate processes
and be collected afterwards:

    python experiments/federated_seed_check.py --dataset banksim --partition customer \
        --cache-dir D:/cache --seeds 43 44
    python experiments/federated_seed_check.py --dataset banksim --partition customer \
        --cache-dir D:/cache --save

Output: results/federated_seed_check_<condition>.json
"""

import argparse
import copy
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from experiments.rescored_sweeps import THREADS, Condition, LeanADTCN, _fast, logit_margin
import numpy as np
import torch
from sklearn.metrics import average_precision_score
from config import ENTITY_PARTITIONS, FEDERATION_CONFIG, RESULTS_DIR
from experiments._dataset import suffix
from models.adtcn import group_starts, make_temporal_model
from models.federation_manager import FederationManager
from utils.metrics import compute_all_metrics

SEEDS = (42, 43, 44, 45, 46)
ARMS  = ("FedAvg", "FedAvg+Krum", "FedAvg+DP", "DB-BOA-ADTCN")


def train(c, seed, bank, X, y, groups, params):
    """One bank's detector, trained with `seed` or reloaded from the cache."""
    m = LeanADTCN(cfg={**c.cfg, "random_state": seed})
    m.optimal_params = dict(params)
    path = os.path.join(c.cache, f"ablation_s{seed}_{bank}.npz")
    if os.path.exists(path):
        m._n_raw = int(m.cfg["n_raw_features"])
        m.model = _fast(make_temporal_model(
            n_features=m._n_raw, n_filters=params["hidden_neurons"],
            architecture=m.cfg.get("architecture", "cnn"),
            dropout=m.cfg.get("dropout_rate", 0.2)))
        with np.load(path) as z:
            m.load_weights([z[k] for k in sorted(z.files)])
        m.model.eval()
        return m
    t0 = time.time()
    m.fit(X, y, groups=groups)
    np.savez(path, **{f"w{i:02d}": w for i, w in enumerate(m.extract_weights())})
    c.log(f"seed {seed}: trained {bank} on {len(y):,} rows in {time.time() - t0:.0f}s")
    return m


def best_threshold(y, s):
    """The threshold with the highest MCC on these rows; rows above it are reported as fraud."""
    order = np.argsort(-s, kind="stable")
    ys, ss = y[order].astype(np.float64), s[order].astype(np.float64)
    cut = np.r_[ss[1:] != ss[:-1], True]                 # only between distinct scores
    tp, fp, ss = np.cumsum(ys)[cut], np.cumsum(1 - ys)[cut], ss[cut]
    fn, tn = ys.sum() - tp, (len(ys) - ys.sum()) - fp
    with np.errstate(divide="ignore", invalid="ignore"):
        mcc = (tp * tn - fp * fn) / np.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    i = int(np.argmax(np.nan_to_num(mcc, nan=0.0)))      # a model that predicts one class scores 0
    return (ss[i] + ss[i + 1]) / 2 if i + 1 < len(ss) else -np.inf


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dataset", default="ulb")
    ap.add_argument("--partition", default=None)
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--seeds", nargs="+", type=int, default=list(SEEDS))
    ap.add_argument("--save", action="store_true", help="write the result file")
    a = ap.parse_args()
    torch.set_num_threads(THREADS)

    cond = suffix(a.dataset, a.partition)
    with open(os.path.join(RESULTS_DIR, f"baselines{cond}.json"), encoding="utf-8") as f:
        stored = json.load(f)
    params, eps, delta = stored["optimal_params"], stored["dp_epsilon"], stored["dp_delta"]

    c = Condition(a.dataset, a.partition, a.cache_dir)
    banks  = c.loader.split_for_orgs(c.Xtr, c.ytr)
    groups = getattr(c.loader, "last_org_groups", {}) or {}
    test_groups = (getattr(c.loader, "groups_test", None)
                   if a.partition in ENTITY_PARTITIONS.get(a.dataset, ()) else None)
    first  = None if test_groups is None else group_starts(test_groups)
    first_val = None if test_groups is None else group_starts(c.loader.groups_val)
    linked = any(groups.get(nm) is not None for nm in banks)
    assert linked == (test_groups is not None), "train and test windows must be of one kind"
    names, sizes = list(banks), [len(y) for _, y in banks.values()]
    share = np.asarray(sizes) / sum(sizes)
    c.log(f"detector {params}  banks {dict(zip(names, sizes))}  "
          f"windows {'entity-linked' if linked else 'global'}")
    krum = FederationManager(n_orgs=len(names), cfg={**FEDERATION_CONFIG, "use_krum": True})

    def average(w):
        return [sum(s * wi[k] for s, wi in zip(share, w)) for k in range(len(w[0]))]

    rows = []
    for seed in a.seeds:
        models = [train(c, seed, nm, X, y, groups.get(nm), params) for nm, (X, y) in banks.items()]
        clean = [m.extract_weights() for m in models]
        np.random.seed(seed)
        noisy = {arm: [m.extract_weights_with_dp(epsilon=eps, delta=delta) for m in models]
                 for arm in ("FedAvg+DP", "DB-BOA-ADTCN")}
        chosen, idx, _ = krum._krum_aggregate(clean)
        chosen_dp, idx_dp, _ = krum._krum_aggregate(noisy["DB-BOA-ADTCN"])
        scratch = copy.deepcopy(models[0])

        def metrics(weights):
            scratch.load_weights(weights)
            s = logit_margin(scratch.model, c.Xte, first)
            m = compute_all_metrics(c.yte, (s > 0).astype(np.int64))
            t = best_threshold(c.yva, logit_margin(scratch.model, c.Xva, first_val))
            tuned = compute_all_metrics(c.yte, (s > t).astype(np.int64))
            return {**{k: round(float(v), 6) for k, v in m.items()},
                    "AP": round(float(average_precision_score(c.yte, s)), 6),
                    "MCC_tuned": round(float(tuned["MCC"]), 6),
                    "TP_tuned": int(tuned["TP"]), "FP_tuned": int(tuned["FP"])}

        row = {"seed": seed, "local": {nm: metrics(w) for nm, w in zip(names, clean)},
               "FedAvg": metrics(average(clean)), "FedAvg+Krum": metrics(chosen),
               "FedAvg+DP": metrics(average(noisy["FedAvg+DP"])),
               "DB-BOA-ADTCN": metrics(chosen_dp),
               "krum_selected": names[idx], "krum_selected_full_pipeline": names[idx_dp]}
        rows.append(row)
        c.log(f"seed {seed}: " + "  ".join(f"{arm} {row[arm]['MCC']:.3f}" for arm in ARMS)
              + f"  (Krum chose {names[idx]})  local "
              + "  ".join(f"{k} {v['MCC']:.3f}" for k, v in row["local"].items()))

    if a.save:
        def spread(x):
            x = np.asarray(x, dtype=float)
            return {"mean": float(x.mean()), "sd": float(x.std(ddof=1))}

        diff = {}
        for arm in ARMS[1:]:
            d = np.array([r[arm]["MCC"] - r["FedAvg"]["MCC"] for r in rows])
            diff[arm] = {**spread(d), "positive": int((d > 0).sum()), "n": len(d)}
        out = {"task": "the federated ablation over training seeds", **c.prov,
               "windows": "entity-linked" if linked else "global",
               "optimal_params": params, "dp_epsilon": eps, "dp_delta": delta,
               "bank_sizes": dict(zip(names, map(int, sizes))),
               "test_rows": int(len(c.yte)), "test_fraud": int(c.yte.sum()),
               "stored_run": {arm: stored["results"][arm]["MCC"] for arm in ARMS},
               "seeds": rows,
               "summary": {arm: {"MCC": spread([r[arm]["MCC"] for r in rows]),
                                 "AP": spread([r[arm]["AP"] for r in rows]),
                                 "MCC_tuned": spread([r[arm]["MCC_tuned"] for r in rows]),
                                 "Accuracy": spread([r[arm]["Accuracy"] for r in rows])}
                           for arm in ARMS},
               "difference_to_fedavg_mcc": diff}
        path = os.path.join(RESULTS_DIR, f"federated_seed_check{cond or '_ulb'}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
        c.log(f"saved {os.path.basename(path)}  " + "  ".join(
            f"{arm} {v['MCC']['mean']:.3f}+/-{v['MCC']['sd']:.3f}" for arm, v in out["summary"].items()))
    c.log("finished")


if __name__ == "__main__":
    main()
