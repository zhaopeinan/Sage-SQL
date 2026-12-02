import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import json
import logging
import os
import time

from sage_sql.agents.schema_loader import load_raw_schema
from sage_sql.graph import build_graph

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BENCHMARK_DEV_DIR = os.getenv(
    "SAGE_SQL_BENCHMARK_DIR",
    str(REPO / "benchmark" / "dev"),
)
BENCHMARK_DEV_DIR = os.path.abspath(BENCHMARK_DEV_DIR)


def load_dataset(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def run_single(graph, item: dict, schema_cache: dict[str, dict]) -> dict:
    db_id = item["db_id"]

    if db_id not in schema_cache:
        logger.info("Loading schema for db_id=%s ...", db_id)
        schema_cache[db_id] = load_raw_schema(db_id)

    state = {
        "question": item["question"],
        "evidence": item.get("evidence", ""),
        "db_id": db_id,
        "raw_schema": schema_cache[db_id],
        "relevant_schema": "",
        "sql_query": "",
        "errors": [],
    }

    result = graph.invoke(state)
    return result


def main():
    parser = argparse.ArgumentParser(description="sage_sql - NL2SQL Schema Retrieval Runner")
    parser.add_argument(
        "--dataset",
        type=str,
        default=os.path.join(BENCHMARK_DEV_DIR, "dataset.json"),
        help="Path to BIRD dataset.json",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of instances to process",
    )
    parser.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Start offset in the dataset",
    )
    parser.add_argument(
        "--db-id",
        type=str,
        default=None,
        help="Only run instances for this db_id",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="output_schema_retrieval.json",
        help="Output file path for results",
    )
    args = parser.parse_args()

    dataset = load_dataset(args.dataset)
    logger.info("Loaded %d instances from %s", len(dataset), args.dataset)

    if args.db_id:
        dataset = [item for item in dataset if item["db_id"] == args.db_id]
        logger.info("Filtered to db_id=%s, %d instances", args.db_id, len(dataset))

    dataset = dataset[args.offset:]
    if args.limit:
        dataset = dataset[: args.limit]

    logger.info("Will process %d instances (offset=%d)", len(dataset), args.offset)

    graph = build_graph()
    schema_cache: dict[str, dict] = {}
    results = []

    for i, item in enumerate(dataset):
        instance_id = item["instance_id"]
        logger.info(
            "[%d/%d] instance_id=%d  db_id=%s  question=%s",
            i + 1,
            len(dataset),
            instance_id,
            item["db_id"],
            item["question"][:80],
        )

        t0 = time.time()
        try:
            result_state = run_single(graph, item, schema_cache)
            elapsed = time.time() - t0

            results.append({
                "instance_id": instance_id,
                "db_id": item["db_id"],
                "question": item["question"],
                "evidence": item.get("evidence", ""),
                "gold_query": item.get("query", ""),
                "difficulty": item.get("difficulty", ""),
                "relevant_schema": result_state.get("relevant_schema", ""),
                "elapsed_seconds": round(elapsed, 2),
                "status": "success",
            })

            logger.info(
                "  -> success in %.2fs, relevant_schema keys: %s",
                elapsed,
                list(result_state.get("relevant_schema", {}).keys()) if isinstance(result_state.get("relevant_schema"), dict) else "raw_string",
            )

        except Exception as e:
            elapsed = time.time() - t0
            logger.error("  -> FAILED in %.2fs: %s", elapsed, e)
            results.append({
                "instance_id": instance_id,
                "db_id": item["db_id"],
                "question": item["question"],
                "evidence": item.get("evidence", ""),
                "gold_query": item.get("query", ""),
                "difficulty": item.get("difficulty", ""),
                "relevant_schema": "",
                "elapsed_seconds": round(elapsed, 2),
                "status": "error",
                "error": str(e),
            })

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    logger.info("Results saved to %s (%d instances)", args.output, len(results))

    success_count = sum(1 for r in results if r["status"] == "success")
    total_time = sum(r["elapsed_seconds"] for r in results)
    logger.info(
        "Done: %d/%d success, total %.2fs, avg %.2fs/instance",
        success_count,
        len(results),
        total_time,
        total_time / max(len(results), 1),
    )


if __name__ == "__main__":
    main()
