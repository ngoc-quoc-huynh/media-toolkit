.PHONY: check check_style fix_style test install macos

check test: export PYTHONWARNINGS = error
check: check_style test
	uv run --locked media --help >/dev/null

check_style:
	ruff check src tests scripts
	ruff format --check src tests scripts
	mypy

fix_style:
	ruff check --fix src tests scripts
	ruff format src tests scripts

# Small batches spread slow media tests across workers.
test:
	uv run --locked pytest -n auto --maxschedchunk=1 -rs

macos:
	PYTHONPATH=src python3 scripts/build_macos.py

install:
	brew install bento4
	uv tool install . --force
