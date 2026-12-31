PYTHON ?= python3

.PHONY: check coverage install style

check: export PYTHONWARNINGS = error
check:
	ruff check src tests
	ruff format --check src tests
	mypy
	@status=0; grep -rnE --include='test_*.py' --exclude=test_xiaomi.py \
		'unittest\.skip|skipTest|SkipTest|from unittest import .*skip' tests || status=$$?; \
	if [ $$status -eq 0 ]; then \
		echo "Tests must not skip; use helpers.macos_only for macOS-only tools" >&2; exit 1; \
	elif [ $$status -gt 1 ]; then exit $$status; fi
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p 'test_*.py'
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m media --help >/dev/null

coverage:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src coverage run --branch --source=src/media \
		-m unittest discover -s tests -p 'test_*.py'
	coverage report --show-missing --skip-covered

install:
	brew install bento4
	uv tool install . --force

style:
	ruff check --fix src tests
	ruff format src tests
