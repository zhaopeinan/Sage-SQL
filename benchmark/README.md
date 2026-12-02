# Benchmark Data Layout

Sage-SQL does **not** redistribute BIRD / Spider / KaggleDBQA databases.
Download them from the official sources, then place files as below (or set the
corresponding environment variables).

## BIRD Dev

```text
benchmark/dev/
  dataset.json
  schema.json                 # used by metadata enhancement step 1
  dev_databases/<db_id>/<db_id>.sqlite
  dev_ddl/<db_id>.json        # written by metadata enhancement
```

Env override: `SAGE_SQL_BENCHMARK_DIR`

Official site: https://bird-bench.github.io/

## Spider Dev / Test

```text
benchmark/spider_data/
  dev.json / test.json
  database/<db_id>/<db_id>.sqlite
  dev_ddl/<db_id>.json        # written by metadata enhancement
```

Env override: `SAGE_SQL_SPIDER_ROOT`

Official site: https://yale-lily.github.io/spider

## KaggleDBQA (DBQA)

```text
benchmark/DBQA/
  DBQA_dataset.json
  db/<db_id>/<db_id>.sqlite   # or <db_id>.db
  DBQA_ddl/<db_id>.json       # written by metadata enhancement
```

Env override: `SAGE_SQL_DBQA_ROOT`

## Metadata enhancement

After placing raw SQLite databases, run:

```bash
bash scripts/run_metadata_enhance.sh bird
bash scripts/run_metadata_enhance.sh spider
bash scripts/run_metadata_enhance.sh dbqa
```

Steps 2/6/8/9 call an LLM; the rest are rule-based SQL profiling.
