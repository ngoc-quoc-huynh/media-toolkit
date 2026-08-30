PYTHON ?= python3

.PHONY: check style

check:
	ruff check src tests
	ruff format --check src tests
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p 'test_*.py'
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m media --help >/dev/null

style:
	ruff check --fix src tests
	ruff format src tests
