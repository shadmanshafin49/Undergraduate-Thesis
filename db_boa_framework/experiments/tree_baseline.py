"""
experiments/tree_baseline.py
============================
Tree baselines for the architecture grid.

Two inputs are used, both with the rows, features and chronological split of the
grid (`basepaper_comparison.py`, `banksim_temporal_grid.py`,
`entity_temporal_grid.py`, `handbook_temporal_grid.py`), loaded through the same
prepare functions:

  single    one transaction at a time, as for the no-window CNN
            (a random forest and histogram gradient boosting)
  windows   the ten-transaction windows of the seven architectures, flattened to
            one row, for every window type of the dataset (random forest)

Seeds 42 / 7 / 123, as in the grid.  Fraud is weighted by class frequency; no
parameter was tuned.  MCC and the counts use each model's own decision (score
above 0.5).  `fp_at_recall_pct` holds the false alarms the same model raises when
its threshold is lowered until 1 %, 2 %, ..., 100 % of the frauds are found, so
that it can be compared with another detector at equal recall.

    python experiments/tree_baseline.py ulb banksim              # single transactions
    python experiments/tree_baseline.py paysim --windows --jobs 6
    # results/tree_baseline_<dataset>.json; each call replaces only its own part
"""

import argparse
import json
import os
import platform
import sys
import time

import numpy as np
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.metrics import average_precision_score, confusion_matrix, matthews_corrcoef

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

ORDERINGS = {"ulb": ("global",), "banksim": ("global", "customer"),
             "paysim": ("global", "receiver"), "amlsim": ("global", "sender", "receiver"),
             "handbook": ("global", "customer", "terminal")}
SEEDS = (42, 7, 123)
LOCAL_ULB = os.path.join(os.path.dirname(ROOT), "datasets", "creditcard.csv")


def prepare(dataset, ordering="global"):
    """The grid's own rows, features, windows and split for one window type."""
    if dataset == "ulb":
        from experiments import basepaper_comparison as bc
        if not os.path.exists(bc.ULB_CSV) and os.path.exists(LOCAL_ULB):
            bc.ULB_CSV = LOCAL_ULB
        return bc.prepare_ulb("time", verbose=False)
    if dataset == "banksim":
        from experiments.basepaper_comparison import prepare_banksim
        return prepare_banksim(ordering, verbose=False)
    if dataset == "handbook":
        from config import HANDBOOK_CONFIG as cfg
        from data.handbook_loader import load_handbook_frame
        from experiments import handbook_temporal_grid as grid
        frame = load_handbook_frame(cfg["dataset_path"], cfg["raw_dir"], verbose=False)
        return grid.prepare(ordering, cfg, frame, verbose=False)
    from experiments import entity_temporal_grid as grid
    adapter, module, cfg = grid._adapter(dataset)
    return grid.prepare(ordering, cfg, module.load_frame(cfg, verbose=False), module,
                        adapter["cuts"], verbose=False)


def forest(jobs):
    return lambda seed: RandomForestClassifier(
        n_estimators=100, min_samples_leaf=2, class_weight="balanced_subsample",
        n_jobs=jobs, random_state=seed)


def boosting(seed):
    return HistGradientBoostingClassifier(class_weight="balanced", random_state=seed)


def false_alarms_at_recall(y, score):
    """False alarms at the highest threshold that finds 1 %, 2 %, ..., 100 % of the frauds.

    Rows with equal scores are flagged together, as any threshold would."""
    fraud = np.sort(score[y == 1])[::-1]
    legit = np.sort(score[y == 0])
    need = np.ceil(np.arange(1, 101) / 100 * len(fraud) - 1e-9).astype(int)
    return [int(len(legit) - np.searchsorted(legit, fraud[n - 1], side="left")) for n in need]


def evaluate(name, make, Xtr, ytr, Xte, yte):
    runs = []
    for seed in SEEDS:
        t0 = time.time()
        model = make(seed).fit(Xtr, ytr)
        pred, score = model.predict(Xte), model.predict_proba(Xte)[:, 1]
        tn, fp, fn, tp = (int(v) for v in confusion_matrix(yte, pred, labels=[0, 1]).ravel())
        runs.append({"seed": seed, "MCC": float(matthews_corrcoef(yte, pred)),
                     "TP": tp, "FP": fp, "FN": fn, "TN": tn,
                     "average_precision": float(average_precision_score(yte, score)),
                     "fp_at_recall_pct": false_alarms_at_recall(yte, score)})
        del model
        print(f"  {name} seed {seed}: MCC {runs[-1]['MCC']:.4f}  TP {tp}  FP {fp}  FN {fn}  "
              f"({time.time() - t0:.0f}s)", flush=True)
    mcc = np.array([r["MCC"] for r in runs])
    out = {"MCC": float(mcc.mean()), "MCC_std": float(mcc.std(ddof=1)), "runs": runs}
    print(f"  {name}: MCC {out['MCC']:.4f} +/- {out['MCC_std']:.4f}", flush=True)
    return out


def environment(jobs):
    return {"python": platform.python_version(), "sklearn": sklearn.__version__,
            "numpy": np.__version__, "jobs": jobs, "platform": platform.platform()}


def protocol(d, n_features):
    y, tr, te = d["y"], d["tr"], d["te"]
    return {"seeds": list(SEEDS), "n_features": int(n_features),
            "n_train": int(tr.sum()), "train_positive": int(y[tr].sum()),
            "n_test": int(te.sum()), "test_positive": int(y[te].sum()), "tuning": "none"}


def run(dataset, jobs, windows, orderings=None):
    path = os.path.join(ROOT, "results", f"tree_baseline_{dataset}.json")
    out = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            out = json.load(fh)

    def save():
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2)
        print(f"  saved {os.path.basename(path)}", flush=True)

    if not windows:
        d = prepare(dataset)
        X, y, tr, te = d["X"], d["y"], d["tr"], d["te"]
        out.update({"purpose": "tree baselines on single transactions, same rows, features and "
                               "split as the architecture grid",
                    "dataset": dataset, "protocol": protocol(d, X.shape[1]),
                    "environment": environment(jobs)})
        print(f"{dataset}: {out['protocol']}", flush=True)
        for name, make in (("random_forest", forest(jobs)), ("hist_gradient_boosting", boosting)):
            out[name] = evaluate(name, make, X[tr], y[tr], X[te], y[te])
        save()
    else:
        for ordering in orderings or ORDERINGS[dataset]:
            d = prepare(dataset, ordering)
            X, y, idx, tr, te = d["X"], d["y"], d["idx"], d["tr"], d["te"]
            Xtr, Xte = (X[idx[m]].reshape(int(m.sum()), -1) for m in (tr, te))
            info = protocol(d, Xtr.shape[1])
            ytr, yte = y[tr], y[te]
            del d, X, idx
            print(f"{dataset}, {ordering} windows: {info}", flush=True)
            cell = evaluate(f"random_forest|{ordering}", forest(jobs), Xtr, ytr, Xte, yte)
            out.setdefault("random_forest_windows", {})[ordering] = {
                **cell, "input": "ten transactions, flattened", "protocol": info,
                "environment": environment(jobs)}
            save()
            del Xtr, Xte


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("datasets", nargs="+", choices=list(ORDERINGS))
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--windows", action="store_true",
                    help="train the forest on ten-transaction windows instead of single rows")
    ap.add_argument("--orderings", nargs="+", default=None, help="only these window types")
    args = ap.parse_args()
    for name in args.datasets:
        run(name, args.jobs, args.windows, args.orderings)
