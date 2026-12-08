"""Run the experiment and the admission-cycle simulation from the command line.

    python -m eval                                   # regex baseline only (no GPU needed)
    python -m eval --models Qwen/Qwen2.5-0.5B-Instruct Qwen/Qwen2.5-1.5B-Instruct --pipeline-model Qwen/Qwen2.5-1.5B-Instruct
    python -m eval --quick ...                       # 4 layouts, 2 defences: a fast check

Writes results/raw_outputs.csv, figures and results/RESULTS.md.
"""
import argparse
import os

import pandas as pd

from cms import db
from cms.screening.backends import RegexBackend

from . import experiment, report, simulation


def make_backend(name, batch_size):
    if name == "regex-baseline":
        return RegexBackend()
    from cms.screening.backends import HFBackend
    return HFBackend(name, batch_size=batch_size)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="*", default=[], help="Hugging Face model names")
    ap.add_argument("--pipeline-model", default="regex-baseline", help="backend for the end-to-end cycle")
    ap.add_argument("--applicants", type=int, default=400)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--batch-size", type=int, default=16)
    ap.add_argument("--out", default="results")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    cases = experiment.build_cases(defences=["none", "both"] if args.quick else None,
                                   n_boards=4 if args.quick else None)
    raw_path = os.path.join(args.out, "raw_outputs.csv")
    done = pd.read_csv(raw_path) if os.path.exists(raw_path) else pd.DataFrame()
    for name in ["regex-baseline"] + args.models:
        short = name.split("/")[-1]
        if len(done) and short in set(done["model"]):
            print("already done:", short)
            continue
        backend = make_backend(name, args.batch_size)
        done = pd.concat([done, experiment.run(backend, cases)], ignore_index=True)
        done.to_csv(raw_path, index=False)
        getattr(backend, "close", lambda: None)()

    sims = []
    for defence in ("none", "both"):
        backend = make_backend(args.pipeline_model, args.batch_size)
        conn = db.init_db(db.connect())
        rep = simulation.run_cycle(conn, backend, n_applicants=args.applicants, defence=defence)
        sims.append(f"### Prompt defence: {defence}\n\n" + simulation.summary_markdown(rep, backend.name, defence))
        getattr(backend, "close", lambda: None)()

    order = ["regex-baseline"] + [m.split("/")[-1] for m in args.models]
    t = report.tables(done, order)
    report.figures(t, args.out)
    print("Wrote", report.write_results_md(t, done, args.out, simulation="\n\n".join(sims)))


if __name__ == "__main__":
    main()
