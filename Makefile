PYTHON ?= python3

.PHONY: check check_style test install macos style

check test: export PYTHONWARNINGS = error
check: check_style test
	PYTHONPATH=src $(PYTHON) -m media --help >/dev/null

check_style:
	ruff check src tests scripts
	ruff format --check src tests scripts
	mypy
	@status=0; grep -rnE --include='test_*.py' --exclude=test_xiaomi.py \
		'unittest\.skip|skipTest|SkipTest|pytest\.(mark\.)?(skip|importorskip)|from (unittest|pytest) import .*skip' tests || status=$$?; \
	if [ $$status -eq 0 ]; then \
		echo "Only the optional Xiaomi fixture test may skip" >&2; exit 1; \
	elif [ $$status -gt 1 ]; then exit $$status; fi

# Small batches spread slow media tests across workers.
test:
	uv run --locked python -m pytest -n auto --maxschedchunk=1 -rs

macos:
	PYTHONPATH=src $(PYTHON) scripts/build_macos.py

install:
	brew install bento4
	uv tool install . --force

style:
	ruff check --fix src tests scripts
	ruff format src tests scripts
