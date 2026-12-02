"""Step 6 (DBQA wrapper): 复用原 step6_llm_format 逻辑。"""

from __future__ import annotations

from SlideSQL.metadata_enhance_dbqa.common import resolve_paths, run_base_step

BASE_MODULE = "SlideSQL.metadata_enhance.step6_llm_format"


def main() -> None:
    paths = resolve_paths()
    print(f"[RUN] {BASE_MODULE} ddl={paths.ddl_dir} db={paths.db_dir}")
    run_base_step(BASE_MODULE, paths, require_input_json=True)


if __name__ == "__main__":
    main()
