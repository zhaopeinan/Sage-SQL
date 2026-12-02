#!/usr/bin/env python3
"""Compare seed / manual / evolved prompt bundles on a dataset prefix.

Usage (from repo root):
  python scripts/evaluate_prompts.py evolved 50
  python scripts/evaluate_prompts.py manual 100 --dataset bird_dev
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from sage_sql.config.settings import set_runtime_model  # noqa: E402
from sage_sql.evolution.run import run_evaluation  # noqa: E402
from sage_sql.prompts.loader import set_evolution_prompts_dir  # noqa: E402

PROMPT_BUNDLES = {
    "seed": REPO / "sage_sql" / "evolution" / "prompts_seed",
    "manual": REPO / "sage_sql" / "evolution" / "prompts_manual",
    "evolved": REPO / "sage_sql" / "evolution" / "prompts_evolved",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=sorted(PROMPT_BUNDLES), nargs="?", default="evolved")
    parser.add_argument("limit", type=int, nargs="?", default=50)
    parser.add_argument("--dataset", default="bird_dev")
    parser.add_argument("--num-threads", type=int, default=int(os.getenv("SAGE_SQL_NUM_THREADS", "4")))
    parser.add_argument("--model", default=os.getenv("SAGE_SQL_LLM_MODEL", ""))
    args = parser.parse_args()

    if args.model:
        set_runtime_model(args.model)

    prompts_dir = PROMPT_BUNDLES[args.mode]
    set_evolution_prompts_dir(prompts_dir)

    model_slug = (args.model or os.getenv("SAGE_SQL_LLM_MODEL", "default")).split("/")[-1]
    model_slug = model_slug.lower().replace(".", "").replace("-", "_")
    out_dir = REPO / "outputs" / f"e0_{model_slug}_{args.mode}"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[E0] mode={args.mode} dataset={args.dataset} limit={args.limit} out={out_dir}")
    res = run_evaluation(
        dataset_key=args.dataset,
        limit=args.limit,
        num_threads=args.num_threads,
        checkpoint_path=out_dir / "checkpoint.json",
    )

    summary = {
        "mode": args.mode,
        "dataset": args.dataset,
        "model": args.model or os.getenv("SAGE_SQL_LLM_MODEL", ""),
        "limit": args.limit,
        "ex_accuracy": res["ex_accuracy"],
        "n_pass": res["n_pass"],
        "n_total": res["n_total"],
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"[E0 {args.mode}] EX={res['ex_accuracy']:.4f} ({res['n_pass']}/{res['n_total']})")


if __name__ == "__main__":
    main()
