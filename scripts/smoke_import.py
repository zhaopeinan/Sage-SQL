#!/usr/bin/env python3
"""Offline import smoke test — no API key or benchmark data required."""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def main() -> None:
    from sage_sql.graph import build_graph
    from sage_sql.prompts.loader import get_prompt, set_evolution_prompts_dir

    graph = build_graph()
    set_evolution_prompts_dir(REPO / "sage_sql" / "evolution" / "prompts_evolved")
    for name in ("schema_retrieval", "sql_generation", "sql_revision"):
        text = get_prompt(name, "bird_dev")
        if not text.strip():
            raise SystemExit(f"empty prompt: {name}")
    print(f"OK graph={type(graph).__name__} prompts=evolved")


if __name__ == "__main__":
    main()
