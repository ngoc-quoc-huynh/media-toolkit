PYTHON ?= python3

.PHONY: check

check:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p 'test_*.py'
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m media --help >/dev/null
	git diff --check
