"""
experiments/ulb_no_window.py
============================
The no-window baseline for ULB: the plain CNN trained on one transaction at a
time (seq_len = 1), under the protocol of `basepaper_comparison.py --dataset ulb`
(chronological 80/20 split, 32 filters, 10 epochs, seeds 42 / 7 / 123, batch
2048).  The other four datasets already have this baseline in their temporal
grid files; ULB has no linked windows, so its comparison was run without it.

The same CNN on the 10-row global windows is trained again next to it.  Its
stored MCC is 0.4974 +/- 0.0099 (`results/basepaper_comparison_ulb.json`), so the
second number shows whether this machine reproduces the stored protocol.

    python experiments/ulb_no_window.py            # writes results/ulb_no_window.json
"""

import argparse
import json
import os
import platform
import sys
import time

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from experiments import basepaper_comparison as bc
from experiments._seqtrain import aggregate, train_eval, window_index

OUT = os.path.join(ROOT, "results", "ulb_no_window.json")
LOCAL_CSV = os.path.join(os.path.dirname(ROOT), "datasets", "creditcard.csv")


def main(threads=2, epochs=10, n_filters=32, seeds=(42, 7, 123), batch_size=2048):
    torch.set_num_threads(threads)
    if not os.path.exists(bc.ULB_CSV) and os.path.exists(LOCAL_CSV):
        bc.ULB_CSV = LOCAL_CSV
    d = bc.prepare_ulb("time")
    n = len(d["y"])
    stored = json.load(open(os.path.join(ROOT, "results", "basepaper_comparison_ulb.json"),
                            encoding="utf-8"))
    proto = stored["protocol"]
    assert (proto["epochs"], proto["n_filters"], tuple(proto["seeds"]), proto["batch_size"]) == \
           (epochs, n_filters, tuple(seeds), batch_size), "protocol differs from the stored comparison"
    assert (proto["n_train"], proto["n_test"], proto["train_fraud"], proto["test_fraud"]) == \
           (int(d["tr"].sum()), int(d["te"].sum()), int(d["y"][d["tr"]].sum()), int(d["y"][d["te"]].sum()))

    out = {"purpose": "no-window (seq_len = 1) CNN baseline for ULB",
           "split_note": d["split_note"], "protocol": proto,
           "environment": {"python": platform.python_version(), "torch": torch.__version__,
                           "numpy": np.__version__, "threads": threads,
                           "platform": platform.platform()}}
    for name, idx in (("reference_per_transaction_no_window", window_index(n, 1, groups=None)),
                      ("cnn_global_window_repeat", d["idx"])):
        runs = []
        for sd in seeds:
            t0 = time.time()
            r = train_eval("cnn", d["X"], d["y"][d["tr"]], idx[d["tr"]],
                           d["X"], d["y"][d["te"]], idx[d["te"]],
                           epochs=epochs, n_filters=n_filters, seed=sd, batch_size=batch_size)
            runs.append(r)
            print(f"  {name} seed {sd}: MCC {r['MCC']:.4f}  TP {r['TP']}  FP {r['FP']}  "
                  f"FN {r['FN']}  ({time.time() - t0:.0f}s)", flush=True)
        out[name] = aggregate(runs)
        print(f"  {name}: MCC {out[name]['MCC']:.4f} +/- {out[name]['MCC_std']:.4f}", flush=True)
    s = stored["classifiers"]["cnn"]
    out["stored_cnn_global_window"] = {"MCC": s["MCC"], "MCC_std": s["MCC_std"], "MCC_runs": s["MCC_runs"]}
    print(f"  stored global-window CNN: {s['MCC']:.4f} +/- {s['MCC_std']:.4f}  runs {s['MCC_runs']}", flush=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    print(f"  saved {OUT}", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--threads", type=int, default=2)
    main(**vars(ap.parse_args()))
