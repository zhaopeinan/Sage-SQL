# Sage-SQL

<p align="center">
  <img src="assets/sage-sql-github-banner.png" alt="Sage-SQL — Dual Adaptation for Text-to-SQL" width="100%" />
</p>

**Dual Adaptation for Text-to-SQL: From Metadata to Self-Improving Instructions**

Official code for Sage-SQL — a *single-candidate* Text-to-SQL framework that replaces candidate scaling with input-side domain adaptation:

1. **Data-side adaptation** — a 9-step offline metadata enhancement pipeline that enriches schemas with value distributions, column semantics, and cross-table relationships.
2. **Instruction-side adaptation** — a failure-driven prompt evolution loop with regression-aware revert that aligns three pipeline prompts to the target domain’s error distribution.

Under the same model configuration (DeepSeek-V3.1, \(N=1\)), Sage-SQL reports **66.2%** on BIRD Dev, **83.95%** on Spider Dev, and **58.82%** on KaggleDBQA.

> Import as `sage_sql` (Python package); project / paper name is **Sage-SQL**.

## Repository Map ↔ Paper

| Paper section | Code |
|---|---|
| §3.2 Framework (8-node LangGraph DAG) | `sage_sql/graph.py`, `sage_sql/agents/` |
| §3.3 Metadata enhancement (9 steps) | `sage_sql/metadata_enhance*` |
| §3.4–3.5 Schema retriever + sliding window | `sage_sql/agents/schema_retriever.py` |
| §3.6 Column disambiguator | `sage_sql/agents/column_disambiguator.py` |
| §3.7 SQL generator | `sage_sql/agents/sql_generator.py` |
| §3.8 SQL postprocessor | `sage_sql/agents/sql_postprocessor.py` |
| §3.9 Self-repair | revision edge in `graph.py` + generator revision mode |
| §3.10 Prompt evolution | `sage_sql/evolution/run.py` |
| §3.11 Aux nodes | `column_order_checker`, `ex_evaluator`, `reflection` |
| Evolved / seed / manual prompts | `sage_sql/evolution/prompts_{evolved,seed,manual}/` |

Detailed node docs: [`docs/pipeline/`](docs/pipeline/).

## Quick Start

```bash
git clone https://github.com/zhaopeinan/Sage-SQL.git
cd Sage-SQL
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in API keys
# Optional (Spider EX tokenizer): python -c "import nltk; nltk.download('punkt'); nltk.download('punkt_tab')"
```

Prepare benchmarks per [`benchmark/README.md`](benchmark/README.md), then (optionally) run metadata enhancement:

```bash
bash scripts/run_metadata_enhance.sh bird
```

Evaluate with the paper’s evolved prompts:

```bash
python scripts/evaluate.py --dataset bird_dev --prompts evolved --limit 50 --num-threads 4
```

Prompt bundles:

| Bundle | Directory | Role in paper |
|---|---|---|
| `seed` | `prompts_seed/` | Minimal rule-free seed (§3.10 / Exp-4) |
| `manual` | `prompts_manual/` | Hand-engineered prompts (ablation baseline 63.56% on BIRD) |
| `evolved` | `prompts_evolved/` | Automatically evolved prompts (Table 1 main results) |

## Prompt Evolution

```bash
python -m sage_sql.evolution.run \
  --prompts-dir sage_sql/evolution/prompts_seed \
  --dataset bird_dev \
  --limit 200 \
  --max-iterations 10 \
  --num-threads 4
```

Requires a separate evolution LLM via `EVO_LLM_*` in `.env`. The pipeline topology and weights stay frozen; only the three prompt texts mutate under a ±1.5 pp noise-tolerance / revert rule.

## What Is (Not) Included

**Included:** runtime pipeline, metadata enhancement for BIRD / Spider / DBQA, prompt evolution, seed & evolved prompt artifacts, evaluation scripts.

**Not included:** benchmark databases (download separately), API keys, large evolution run logs / checkpoints, internal web UI, unrelated experimental branches.

## Citation

```bibtex
@article{zhao2026sagesql,
  title   = {Dual Adaptation for Text-to-SQL: From Metadata to Self-Improving Instructions},
  author  = {Zhao, Peinan and Zhao, Shuyuan and Lin, Youfang and Wan, Huaiyu},
  year    = {2026}
}
```

## License

MIT. `sage_sql/agents/spider_process_sql.py` is adapted from the Spider official evaluation suite; retain their attribution if you redistribute that file.
