PYTHON ?= python3

.PHONY: check install style

check:
	ruff check src tests
	ruff format --check src tests
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p 'test_*.py'
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m media --help >/dev/null

install:
	brew install exiftool bento4
	uv tool install . --force

style:
	ruff check --fix src tests
	ruff format src tests
