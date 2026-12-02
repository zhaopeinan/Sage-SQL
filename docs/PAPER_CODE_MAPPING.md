# Paper ↔ Code Mapping

Paper: *Dual Adaptation for Text-to-SQL: From Metadata to Self-Improving Instructions* (Sage-SQL)

## Dual Adaptive Mechanism

```text
                    ┌─────────────────────────────────────┐
 Offline            │  Data side: E(S) → S+               │
                    │  metadata_enhance{,_spider1,_dbqa}/ │
                    └─────────────────┬───────────────────┘
                                      │ enriched DDL JSON
                    ┌─────────────────▼───────────────────┐
 Runtime            │  Schema Retriever → Disambiguator   │
 (single candidate) │  → Generator → Postprocessor → ...  │
                    │  graph.py + agents/                 │
                    └─────────────────┬───────────────────┘
                                      │ failure traces
                    ┌─────────────────▼───────────────────┐
 Offline            │  Instruction side: evolve π         │
                    │  evolution/run.py                   │
                    └─────────────────────────────────────┘
```

## 9-Step Metadata Pipeline (§3.3)

| Step | Deficit | Module |
|---|---|---|
| 1 DDL skeleton | value distributions | `step1_basic_ddl.py` |
| 2 Data ranges | value distributions | `step2_data_range.py` |
| 3 Distributions | value distributions | `step3_distribution.py` |
| 4 Sample values | value distributions | `step4_sample_values.py` |
| 5 Descriptions / heuristics | column semantics | `step5_bird_description.py` |
| 6 LLM format/semantics | column semantics | `step6_llm_format.py` |
| 7 Functional dependencies | cross-table | `step7_functional_dependency.py` |
| 8 Redundant columns / join keys | cross-table | `step8_redundant_columns.py` |
| 9 Table-level enhance | cross-table | `step9_basic_ddl_enhance.py` |

## Runtime DAG (§3.2)

Matches Figure 2: 3 LLM nodes + 5 rule nodes, exactly one SQL candidate.

| Node | LLM? | File |
|---|---|---|
| schema_retriever | yes | `agents/schema_retriever.py` |
| column_disambiguator | no | `agents/column_disambiguator.py` |
| sql_generator | yes | `agents/sql_generator.py` |
| sql_postprocessor | no | `agents/sql_postprocessor.py` |
| column_order_checker | no | `agents/column_order_checker.py` |
| sql_executor | no | `agents/sql_executor.py` |
| ex_evaluator | no | `agents/ex_evaluator.py` |
| reflection | yes (diagnostic) | `agents/reflection.py` |

Conditional edges: execution error → generator revision (≤3); EX=0 → reflection.

## Prompt Evolution (§3.10)

`SlideSQL/evolution/run.py` implements:

1. **Evaluate** — full pipeline on a nested prefix (`run_evaluation`)
2. **Analyze** — classify failures + batched evolution-LLM root-cause analysis
3. **Evolve** — mutate the three prompts under placeholder / anti-leak constraints
4. **Select** — ±1.5 pp tolerance band; regressive mutations revert
5. **Progressive scaling** — expand sample size ×1.5 and re-seed from window best

Evolved artifacts shipped under `evolution/prompts_evolved/` correspond to the Table 1 Sage-SQL configuration.

## Ablation Switches (Exp-2 / Exp-3)

Leave-one-out ablations are controlled via `ablation_config` passed into evaluation / agents (see `docs/pipeline/88_Ablation_Test.md`). Foundational vs defense-in-depth grouping matches Table 2.
