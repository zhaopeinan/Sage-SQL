from __future__ import annotations

import argparse
import importlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SpiderSplitPaths:
    split: str
    spider_root: Path
    tables_json: Path
    db_dir: Path
    ddl_dir: Path


def project_root() -> Path:
    # .../NL2SQL/sage_sql/metadata_enhance_spider1/common.py -> .../NL2SQL
    return Path(__file__).resolve().parents[2]


def default_spider_root() -> Path:
    return project_root() / "benchmark" / "spider_data"


def resolve_splits(split: str) -> list[str]:
    if split == "all":
        return ["dev", "test"]
    return [split]


def resolve_split_paths(spider_root: Path, split: str) -> SpiderSplitPaths:
    spider_root = spider_root.resolve()

    if split == "dev":
        tables_json = spider_root / "tables.json"
        db_dir = spider_root / "database"
        ddl_dir = spider_root / "dev_ddl"
    elif split == "test":
        tables_json = spider_root / "test_tables.json"
        if not tables_json.exists():
            # Fallback for datasets without dedicated test_tables.json
            tables_json = spider_root / "tables.json"
        db_dir = spider_root / "test_database"
        if not db_dir.exists():
            # Fallback for datasets that keep test DBs under database/
            db_dir = spider_root / "database"
        ddl_dir = spider_root / "test_ddl"
    else:
        raise ValueError(f"Unsupported split: {split}")

    return SpiderSplitPaths(
        split=split,
        spider_root=spider_root,
        tables_json=tables_json,
        db_dir=db_dir,
        ddl_dir=ddl_dir,
    )


def resolve_target_paths(spider_root: Path, split: str) -> list[SpiderSplitPaths]:
    return [resolve_split_paths(spider_root, s) for s in resolve_splits(split)]


def find_db_path(db_dir: Path, db_id: str) -> Path | None:
    base = db_dir / db_id
    candidates = [
        base / f"{db_id}.sqlite",
        base / f"{db_id}.splite",  # handle known typo in some spider dumps
    ]
    for cand in candidates:
        if cand.exists():
            return cand

    for pattern in ("*.sqlite", "*.splite"):
        matches = sorted(base.glob(pattern))
        if matches:
            return matches[0]

    return None


def patch_base_module(module, paths: SpiderSplitPaths) -> None:
    if hasattr(module, "DDL_DIR"):
        module.DDL_DIR = str(paths.ddl_dir)
    if hasattr(module, "DB_DIR"):
        module.DB_DIR = str(paths.db_dir)
    if hasattr(module, "SCHEMA_JSON"):
        module.SCHEMA_JSON = str(paths.tables_json)


def run_base_step(module_name: str, paths: SpiderSplitPaths, require_input_json: bool = True) -> None:
    paths.ddl_dir.mkdir(parents=True, exist_ok=True)

    if require_input_json:
        has_input = any(paths.ddl_dir.glob("*.json"))
        if not has_input:
            print(f"[SKIP] split={paths.split}: no input JSON in {paths.ddl_dir}")
            return

    module = importlib.import_module(module_name)
    module = importlib.reload(module)
    patch_base_module(module, paths)
    module.main()


def build_common_parser(step_name: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"Spider1 metadata enhance - {step_name}")
    parser.add_argument(
        "--spider-root",
        type=str,
        default=str(default_spider_root()),
        help="Spider dataset root, e.g. benchmark/spider_data",
    )
    parser.add_argument(
        "--split",
        type=str,
        choices=["dev", "test", "all"],
        default="all",
        help="Target split(s)",
    )
    return parser
