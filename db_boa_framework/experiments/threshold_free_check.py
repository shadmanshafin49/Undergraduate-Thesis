"""
experiments/threshold_free_check.py
===================================
Two networks of the architecture grid, scored without a fixed decision threshold.

MCC judges a detector together with its decision threshold (score above 0.5).
The grid files store that decision only, so they cannot show whether a tree model
separates fraud better than a network or only reports fraud more sparingly.  This
script trains the CNN (the detector of the federated experiments) and the ADTCN
(`dilated_attn`) again under the grid's protocol (32 filters, 10 epochs, batch
2048, seeds 42 / 7 / 123) and keeps their scores:

  no_window      CNN on one transaction at a time, the input of the tree models
                 in tree_baseline.py
  global         CNN on ten consecutive transactions of unrelated customers
  linked         CNN on ten-transaction windows of one customer, receiver or
                 sender (ULB has no such identifier and uses its global windows,
                 so it has no separate `global` cell)
  linked_adtcn   ADTCN on the same windows

The score is the difference of the two logits, so 0 corresponds to a fraud
probability of 0.5; probabilities would tie where they round to 1.  Stored per
seed: MCC at that threshold, average precision, and the false alarms at every
recall level (`fp_at_recall_pct`, as in tree_baseline.py).

    python experiments/threshold_free_check.py amlsim --verify
    python experiments/threshold_free_check.py ulb banksim --cells no_window linked --cache-dir D:/cache
    # results/threshold_free_<dataset>.json; each call replaces only its own cells
"""

import argparse
import json
import os
import platform
import sys
import time

import numpy as np
import torch
import torch.nn as nn
from sklearn.metrics import average_precision_score, matthews_corrcoef

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from experiments._seqtrain import _batches, train_eval, window_index
from experiments.tree_baseline import SEEDS, false_alarms_at_recall, prepare
from models.adtcn import make_temporal_model

LINKED = {"ulb": "global", "banksim": "customer", "paysim": "receiver",
          "amlsim": "sender", "handbook": "customer"}
EPOCHS, FILTERS, BATCH = 10, 32, 2048
CELLS = {"no_window": "cnn", "global": "cnn", "linked": "cnn", "linked_adtcn": "dilated_attn"}


def scores(d, idx, seed, architecture):
    """Logit differences on the test rows; the training loop is that of _seqtrain.train_eval."""
    torch.manual_seed(seed)
    np.random.seed(seed)
    rng = np.random.default_rng(seed)
    X = torch.from_numpy(np.ascontiguousarray(d["X"], dtype=np.float32))
    y = d["y"][d["tr"]].astype(np.int64)
    yt, itr, ite = torch.from_numpy(y), idx[d["tr"]], idx[d["te"]]
    net = make_temporal_model(n_features=X.shape[1], n_filters=FILTERS,
                              architecture=architecture, dropout=0.1)
    crit = nn.CrossEntropyLoss(weight=torch.tensor(
        [1.0, (len(y) - int(y.sum())) / max(int(y.sum()), 1)], dtype=torch.float32))
    opt = torch.optim.Adam(net.parameters(), lr=1e-3)
    net.train()
    for _ in range(EPOCHS):
        for b in _batches(len(y), BATCH, rng):
            opt.zero_grad()
            loss = crit(net(X[torch.from_numpy(itr[b].astype(np.int64))]), yt[torch.from_numpy(b)])
            loss.backward()
            opt.step()
    net.eval()
    out = np.empty(len(ite), dtype=np.float32)
    with torch.no_grad():
        for s in range(0, len(ite), 4096):
            xb = X[torch.from_numpy(ite[s:s + 4096].astype(np.int64))]
            z = net(xb)
            out[s:s + 4096] = (z[:, 1] - z[:, 0]).numpy()
    return out


def summary(y, score):
    pred = (score >= 0).astype(int)
    return {"MCC": float(matthews_corrcoef(y, pred)),
            "TP": int(((pred == 1) & (y == 1)).sum()), "FP": int(((pred == 1) & (y == 0)).sum()),
            "average_precision": float(average_precision_score(y, score)),
            "fp_at_recall_pct": false_alarms_at_recall(y, score)}


def run(dataset, wanted, verify, cache):
    path = os.path.join(ROOT, "results", f"threshold_free_{dataset}.json")

    def stored():                                  # another process may have added its cells
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            return {k: v for k, v in json.load(fh).items() if k in CELLS}

    out = {"purpose": "networks of the grid scored without a fixed threshold", "dataset": dataset,
           "protocol": {"epochs": EPOCHS, "n_filters": FILTERS, "batch_size": BATCH, "seeds": list(SEEDS)},
           "environment": {"python": platform.python_version(), "torch": torch.__version__,
                           "numpy": np.__version__, "threads": torch.get_num_threads(),
                           "platform": platform.platform()}}
    for name in wanted:
        if name == "global" and dataset == "ulb":
            continue
        kind = "global" if name in ("no_window", "global") else LINKED[dataset]
        data = prepare(dataset, kind)
        idx = window_index(len(data["y"]), 1, groups=None) if name == "no_window" else data["idx"]
        yte, runs = data["y"][data["te"]], []
        for seed in SEEDS:
            t0 = time.time()
            sc = scores(data, idx, seed, CELLS[name])
            if cache:
                np.savez_compressed(os.path.join(cache, f"scores_{dataset}_{name}_{seed}.npz"), score=sc, y=yte)
            r = {"seed": seed, **summary(yte, sc)}
            if verify:
                m = train_eval(CELLS[name], data["X"], data["y"][data["tr"]], idx[data["tr"]], data["X"],
                               yte, idx[data["te"]], epochs=EPOCHS, n_filters=FILTERS, seed=seed,
                               batch_size=BATCH)
                assert (r["TP"], r["FP"]) == (int(m["TP"]), int(m["FP"])), (r["TP"], r["FP"], m)
                print("    equal to _seqtrain.train_eval", flush=True)
            runs.append(r)
            print(f"  {dataset} {name} seed {seed}: MCC {r['MCC']:.4f}  TP {r['TP']}  FP {r['FP']}  "
                  f"average precision {r['average_precision']:.4f}  ({time.time() - t0:.0f}s)", flush=True)
        ap = np.array([r["average_precision"] for r in runs])
        out[name] = {"architecture": CELLS[name], "windows": "none" if name == "no_window" else kind,
                     "test_positive": int(yte.sum()), "n_test": int(len(yte)),
                     "average_precision": float(ap.mean()), "average_precision_std": float(ap.std(ddof=1)),
                     "MCC": float(np.mean([r["MCC"] for r in runs])),
                     "MCC_std": float(np.std([r["MCC"] for r in runs], ddof=1)), "runs": runs}
        merged = {**out, **{k: v for k, v in stored().items() if k not in out}}   # read before writing
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(merged, fh, indent=2)
        os.replace(path + ".tmp", path)
        print(f"  {dataset} {name}: average precision {ap.mean():.4f} +/- {ap.std(ddof=1):.4f}  "
              f"MCC {out[name]['MCC']:.4f}  saved", flush=True)


if __name__ == "__main__":
    ap_ = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap_.add_argument("datasets", nargs="+", choices=list(LINKED))
    ap_.add_argument("--cells", nargs="+", default=list(CELLS), choices=list(CELLS))
    ap_.add_argument("--cache-dir", default=None, help="also keep the scores of every run here")
    ap_.add_argument("--threads", type=int, default=2)
    ap_.add_argument("--verify", action="store_true",
                     help="also run the original trainer and compare its decisions")
    a = ap_.parse_args()
    torch.set_num_threads(a.threads)
    for name in a.datasets:
        run(name, a.cells, a.verify, a.cache_dir)
