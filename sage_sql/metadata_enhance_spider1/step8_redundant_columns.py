"""Step 8 (Spider wrapper): 复用原 step8_redundant_columns 逻辑，重定向到 Spider dev/test 目录。"""

from __future__ import annotations

from pathlib import Path

from sage_sql.metadata_enhance_spider1.common import (
    build_common_parser,
    resolve_target_paths,
    run_base_step,
)

BASE_MODULE = "sage_sql.metadata_enhance.step8_redundant_columns"


def process_split(spider_root: Path, split: str) -> None:
    paths = resolve_target_paths(spider_root, split)[0]
    print(f"[RUN] {BASE_MODULE} split={paths.split} ddl={paths.ddl_dir} db={paths.db_dir}")
    run_base_step(BASE_MODULE, paths, require_input_json=True)


def main() -> None:
    parser = build_common_parser("step8_redundant_columns")
    args = parser.parse_args()

    spider_root = Path(args.spider_root)
    if args.split == "all":
        for split in ("dev", "test"):
            process_split(spider_root, split)
    else:
        process_split(spider_root, args.split)


if __name__ == "__main__":
    main()
