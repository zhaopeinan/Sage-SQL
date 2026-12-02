from __future__ import annotations

import importlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DBQAPaths:
    dbqa_root: Path
    db_dir: Path
    ddl_dir: Path


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_dbqa_root() -> Path:
    return project_root() / "benchmark" / "DBQA"


def resolve_paths(dbqa_root: Path | None = None) -> DBQAPaths:
    root = (dbqa_root or default_dbqa_root()).resolve()
    return DBQAPaths(
        dbqa_root=root,
        db_dir=root / "db",
        ddl_dir=root / "DBQA_ddl",
    )


def find_db_path(db_dir: Path, db_id: str) -> Path | None:
    base = db_dir / db_id
    for pattern in ("*.sqlite", "*.splite"):
        matches = sorted(base.glob(pattern))
        if matches:
            return matches[0]
    return None


def ensure_db_symlinks(paths: DBQAPaths) -> None:
    for db_dir in paths.db_dir.iterdir():
        if not db_dir.is_dir():
            continue
        db_id = db_dir.name
        expected = db_dir / f"{db_id}.sqlite"
        if expected.exists():
            continue
        actual = find_db_path(paths.db_dir, db_id)
        if actual and actual.name != f"{db_id}.sqlite":
            expected.symlink_to(actual.name)


def patch_base_module(module, paths: DBQAPaths) -> None:
    if hasattr(module, "DDL_DIR"):
        module.DDL_DIR = str(paths.ddl_dir)
    if hasattr(module, "DB_DIR"):
        module.DB_DIR = str(paths.db_dir)


def run_base_step(module_name: str, paths: DBQAPaths, require_input_json: bool = True) -> None:
    paths.ddl_dir.mkdir(parents=True, exist_ok=True)

    if require_input_json:
        has_input = any(paths.ddl_dir.glob("*.json"))
        if not has_input:
            print(f"[SKIP] no input JSON in {paths.ddl_dir}")
            return

    ensure_db_symlinks(paths)

    module = importlib.import_module(module_name)
    module = importlib.reload(module)
    patch_base_module(module, paths)
    module.main()
