#!/usr/bin/env python3
"""Evaluate Sage-SQL on BIRD / Spider / DBQA with fixed prompt bundles.

Examples (from repo root):
  python scripts/evaluate.py --dataset bird_dev --prompts evolved --limit 50
  python scripts/evaluate.py --dataset spider_dev --prompts manual --limit 100
  python scripts/evaluate.py --dataset dbqa --prompts seed --limit 50
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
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
    parser = argparse.ArgumentParser(description="Sage-SQL evaluation runner")
    parser.add_argument("--dataset", default="bird_dev", choices=["bird_dev", "spider_dev", "spider_test", "dbqa"])
    parser.add_argument("--prompts", default="evolved", choices=sorted(PROMPT_BUNDLES))
    parser.add_argument("--prompts-dir", type=str, default=None, help="Override prompt directory")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--num-threads", type=int, default=int(os.getenv("SAGE_SQL_NUM_THREADS", "4")))
    parser.add_argument("--output-dir", type=str, default=None)
    parser.add_argument("--model", type=str, default=os.getenv("SAGE_SQL_LLM_MODEL", ""))
    args = parser.parse_args()

    if args.model:
        set_runtime_model(args.model)

    prompts_dir = Path(args.prompts_dir) if args.prompts_dir else PROMPT_BUNDLES[args.prompts]
    if not prompts_dir.exists():
        raise SystemExit(f"Prompt directory not found: {prompts_dir}")
    set_evolution_prompts_dir(prompts_dir)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.output_dir) if args.output_dir else (
        REPO / "outputs" / f"eval_{args.dataset}_{args.prompts}_{stamp}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = out_dir / "checkpoint.json"

    print(f"[eval] dataset={args.dataset} prompts={prompts_dir} threads={args.num_threads}")
    print(f"[eval] output={out_dir}")

    res = run_evaluation(
        dataset_key=args.dataset,
        limit=args.limit,
        offset=args.offset,
        num_threads=args.num_threads,
        checkpoint_path=checkpoint,
    )

    summary = {
        "dataset": args.dataset,
        "prompts": str(prompts_dir),
        "model": args.model or os.getenv("SAGE_SQL_LLM_MODEL", ""),
        "limit": args.limit,
        "offset": args.offset,
        "ex_accuracy": res.get("ex_accuracy"),
        "n_pass": res.get("n_pass"),
        "n_total": res.get("n_total"),
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"[eval] EX={summary['ex_accuracy']:.4f} "
        f"({summary['n_pass']}/{summary['n_total']})"
    )


if __name__ == "__main__":
    main()
