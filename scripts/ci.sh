#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

uv sync --locked
uv run --locked --no-sync ruff format --check .
uv run --locked --no-sync ruff check .
uv run --locked --no-sync pytest -q
wheel_dir="$(mktemp -d)"
trap 'rm -rf "$wheel_dir"' EXIT
uv build --wheel --out-dir "$wheel_dir"
uv run --locked --no-sync python - "$wheel_dir"/*.whl <<'PYTHON'
import sys
from pathlib import Path
from zipfile import ZipFile

with ZipFile(sys.argv[1]) as wheel:
    for name in ("planner.md", "planner-v2.md"):
        path = f"ecommerce_store_qa_agent/{name}"
        if wheel.read(path) != (Path("src") / path).read_bytes():
            raise SystemExit(f"Packaged prompt differs from source: {name}")
PYTHON
