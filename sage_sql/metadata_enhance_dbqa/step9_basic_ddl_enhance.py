"""Step 9 (DBQA wrapper): 复用原 step9_basic_ddl_enhance 逻辑。"""

from __future__ import annotations

from sage_sql.metadata_enhance_dbqa.common import resolve_paths, run_base_step

BASE_MODULE = "sage_sql.metadata_enhance.step9_basic_ddl_enhance"


def main() -> None:
    paths = resolve_paths()
    print(f"[RUN] {BASE_MODULE} ddl={paths.ddl_dir} db={paths.db_dir}")
    run_base_step(BASE_MODULE, paths, require_input_json=True)


if __name__ == "__main__":
    main()
