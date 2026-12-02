"""Runtime dataset selection and path resolution utilities."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path


DATASET_BIRD_DEV = "bird_dev"
DATASET_SPIDER_DEV = "spider_dev"
DATASET_SPIDER_TEST = "spider_test"
DATASET_DBQA = "dbqa"
DATASET_SPIDER2_LITE = "spider2_lite"

VALID_DATASETS = (
    DATASET_BIRD_DEV,
    DATASET_SPIDER_DEV,
    DATASET_SPIDER_TEST,
    DATASET_DBQA,
    DATASET_SPIDER2_LITE,
)

DATASET_LABELS = {
    DATASET_BIRD_DEV: "BIRD dev",
    DATASET_SPIDER_DEV: "SPIDER dev",
    DATASET_SPIDER_TEST: "SPIDER test",
    DATASET_DBQA: "DBQA",
    DATASET_SPIDER2_LITE: "Spider2-lite",
}


@dataclass(frozen=True)
class DatasetPaths:
    key: str
    label: str
    dataset_json: Path
    ddl_dir: Path
    db_dir: Path
    gold_sql_dir: Path | None = None
    gold_result_dir: Path | None = None


def _project_root() -> Path:
    # .../sage_sql/config/dataset_config.py -> project root
    return Path(__file__).resolve().parents[2]


def _env(name: str, default: str | None = None) -> str | None:
    """Read SAGE_SQL_* with legacy SLIDESQL_* fallback."""
    val = os.getenv(name)
    if val is not None and val != "":
        return val
    if name.startswith("SAGE_SQL_"):
        legacy = "SLIDESQL_" + name[len("SAGE_SQL_"):]
        legacy_val = os.getenv(legacy)
        if legacy_val is not None and legacy_val != "":
            return legacy_val
    return default


def _bird_root() -> Path:
    raw = _env("SAGE_SQL_BENCHMARK_DIR")
    if raw:
        return Path(raw).resolve()
    return (_project_root() / "benchmark" / "dev").resolve()


def _spider_root() -> Path:
    raw = _env("SAGE_SQL_SPIDER_ROOT")
    if raw:
        return Path(raw).resolve()
    return (_project_root() / "benchmark" / "spider_data").resolve()


def _dbqa_root() -> Path:
    raw = _env("SAGE_SQL_DBQA_ROOT")
    if raw:
        return Path(raw).resolve()
    return (_project_root() / "benchmark" / "DBQA").resolve()


def _spider2_root() -> Path:
    raw = _env("SAGE_SQL_SPIDER2_ROOT")
    if raw:
        return Path(raw).resolve()
    return (_project_root() / "benchmark" / "spider2_data" / "Spider2" / "spider2-lite").resolve()


def normalize_dataset_key(dataset_key: str | None) -> str:
    key = (dataset_key or DATASET_BIRD_DEV).strip().lower()
    if key not in VALID_DATASETS:
        return DATASET_BIRD_DEV
    return key


def _paths_for_key(dataset_key: str) -> DatasetPaths:
    key = normalize_dataset_key(dataset_key)

    if key == DATASET_BIRD_DEV:
        root = _bird_root()
        return DatasetPaths(
            key=key,
            label=DATASET_LABELS[key],
            dataset_json=root / "dataset.json",
            ddl_dir=root / "dev_ddl",
            db_dir=root / "dev_databases",
        )

    spider_root = _spider_root()
    if key == DATASET_SPIDER_DEV:
        return DatasetPaths(
            key=key,
            label=DATASET_LABELS[key],
            dataset_json=spider_root / "dev.json",
            ddl_dir=spider_root / "dev_ddl",
            db_dir=spider_root / "database",
        )

    if key == DATASET_SPIDER_TEST:
        db_dir = spider_root / "test_database"
        if not db_dir.exists():
            db_dir = spider_root / "database"
        return DatasetPaths(
            key=key,
            label=DATASET_LABELS[key],
            dataset_json=spider_root / "test.json",
            ddl_dir=spider_root / "test_ddl",
            db_dir=db_dir,
        )

    if key == DATASET_DBQA:
        dbqa_root = _dbqa_root()
        return DatasetPaths(
            key=key,
            label=DATASET_LABELS[key],
            dataset_json=dbqa_root / "DBQA_dataset.json",
            ddl_dir=dbqa_root / "DBQA_ddl",
            db_dir=dbqa_root / "db",
        )

    if key == DATASET_SPIDER2_LITE:
        sp2_root = _spider2_root()
        sp2_ddl = (_project_root() / "benchmark" / "spider2_data" / "spider2_ddl").resolve()
        sp2_db = (_project_root() / "benchmark" / "spider2_data" / "Spider2" / "spider2-lite" / "resource" / "databases" / "sqlite-localdb").resolve()
        return DatasetPaths(
            key=key,
            label=DATASET_LABELS[key],
            dataset_json=sp2_root / "spider2-lite_dataset.json",
            ddl_dir=sp2_ddl,
            db_dir=sp2_db,
            gold_sql_dir=sp2_root / "evaluation_suite" / "gold" / "sql",
            gold_result_dir=sp2_root / "evaluation_suite" / "gold" / "exec_result",
        )

    raise ValueError(f"Unknown dataset key: {key}")


_runtime_dataset_key = normalize_dataset_key(_env("SAGE_SQL_DATASET", DATASET_BIRD_DEV))
_runtime_lock = threading.Lock()


def set_runtime_dataset(dataset_key: str | None) -> str:
    global _runtime_dataset_key
    with _runtime_lock:
        _runtime_dataset_key = normalize_dataset_key(dataset_key)
        return _runtime_dataset_key


def get_runtime_dataset() -> str:
    with _runtime_lock:
        return _runtime_dataset_key


def get_dataset_paths(dataset_key: str | None = None) -> DatasetPaths:
    key = normalize_dataset_key(dataset_key) if dataset_key is not None else get_runtime_dataset()
    return _paths_for_key(key)


def get_dataset_label(dataset_key: str | None = None) -> str:
    return get_dataset_paths(dataset_key).label


def get_dataset_json_path(dataset_key: str | None = None) -> Path:
    return get_dataset_paths(dataset_key).dataset_json


def get_ddl_json_path(db_id: str, dataset_key: str | None = None) -> Path:
    return get_dataset_paths(dataset_key).ddl_dir / f"{db_id}.json"


def get_db_sqlite_path(db_id: str, dataset_key: str | None = None) -> Path:
    paths = get_dataset_paths(dataset_key)
    p = paths.db_dir / db_id / f"{db_id}.sqlite"
    if p.exists():
        return p
    alt = paths.db_dir / db_id / "database.sqlite"
    if alt.exists():
        return alt
    flat = paths.db_dir / f"{db_id}.sqlite"
    if flat.exists():
        return flat
    db_ext = paths.db_dir / db_id / f"{db_id}.db"
    if db_ext.exists():
        return db_ext
    flat_db = paths.db_dir / f"{db_id}.db"
    if flat_db.exists():
        return flat_db
    return p


def get_spider2_db_type(instance_id: str) -> str:
    if instance_id.startswith("sf_bq") or instance_id.startswith("sf_"):
        return "snowflake"
    if instance_id.startswith("bq") or instance_id.startswith("ga"):
        return "bigquery"
    db_id = get_spider2_db_id(instance_id)
    if db_id:
        ddl_path = get_ddl_json_path(db_id, DATASET_SPIDER2_LITE)
        if ddl_path.exists():
            import json as _json
            with open(ddl_path, encoding="utf-8") as f:
                ddl_data = _json.load(f)
            return ddl_data.get("db_type", "sqlite")
        alt_path = ddl_path.parent / f"sf_{db_id}.json"
        if alt_path.exists():
            import json as _json
            with open(alt_path, encoding="utf-8") as f:
                ddl_data = _json.load(f)
            return ddl_data.get("db_type", "sqlite")
    return "sqlite"


def get_spider2_gold_sql(instance_id: str, dataset_key: str | None = None) -> str:
    paths = get_dataset_paths(dataset_key or DATASET_SPIDER2_LITE)
    sql_dir = paths.gold_sql_dir
    if not sql_dir:
        return ""
    sql_path = sql_dir / f"{instance_id}.sql"
    if sql_path.exists():
        return sql_path.read_text(encoding="utf-8").strip()
    return ""


def get_spider2_gold_results(instance_id: str, dataset_key: str | None = None) -> list[str]:
    import glob
    paths = get_dataset_paths(dataset_key or DATASET_SPIDER2_LITE)
    result_dir = paths.gold_result_dir
    if not result_dir:
        return []
    pattern = str(result_dir / f"{instance_id}_*.csv")
    return sorted(glob.glob(pattern))


_SPIDER2_INSTANCE_TO_DB: dict[str, str] | None = None
_SPIDER2_INSTANCE_TO_DB_LOCK = threading.Lock()


def _load_spider2_instance_map() -> dict[str, str]:
    global _SPIDER2_INSTANCE_TO_DB
    with _SPIDER2_INSTANCE_TO_DB_LOCK:
        if _SPIDER2_INSTANCE_TO_DB is not None:
            return _SPIDER2_INSTANCE_TO_DB
        import json as _json
        mapping: dict[str, str] = {}
        sp2_root = _spider2_root()
        jsonl_path = sp2_root / "spider2-lite.jsonl"
        if jsonl_path.exists():
            with open(jsonl_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = _json.loads(line)
                    mapping[item["instance_id"]] = item["db"]
        _SPIDER2_INSTANCE_TO_DB = mapping
        return mapping


def get_spider2_db_id(instance_id: str) -> str:
    mapping = _load_spider2_instance_map()
    return mapping.get(instance_id, "")


_SPIDER2_EXTERNAL_KNOWLEDGE_CACHE: dict[str, str] | None = None
_SPIDER2_EXTERNAL_KNOWLEDGE_LOCK = threading.Lock()


def _load_spider2_external_knowledge() -> dict[str, str]:
    global _SPIDER2_EXTERNAL_KNOWLEDGE_CACHE
    with _SPIDER2_EXTERNAL_KNOWLEDGE_LOCK:
        if _SPIDER2_EXTERNAL_KNOWLEDGE_CACHE is not None:
            return _SPIDER2_EXTERNAL_KNOWLEDGE_CACHE
        import json as _json
        mapping: dict[str, str] = {}
        sp2_root = _spider2_root()
        jsonl_path = sp2_root / "spider2-lite.jsonl"
        if jsonl_path.exists():
            with open(jsonl_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = _json.loads(line)
                    mapping[item["instance_id"]] = item.get("external_knowledge") or ""
        _SPIDER2_EXTERNAL_KNOWLEDGE_CACHE = mapping
        return mapping


def get_spider2_external_knowledge(instance_id: str) -> str:
    mapping = _load_spider2_external_knowledge()
    return mapping.get(instance_id, "")
