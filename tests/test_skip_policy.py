"""Exercise the skip policy in isolated pytest runs."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("workers", "source"),
    [
        (0, "import pytest\npytest.skip('missing tool', allow_module_level=True)"),
        (2, "import unittest\ndef test_required(): raise unittest.SkipTest('missing tool')"),
    ],
)
def test_unexpected_skip_fails_pytest(tmp_path: Path, workers: int, source: str) -> None:
    shutil.copy(Path(__file__).with_name("conftest.py"), tmp_path)
    (tmp_path / "test_required.py").write_text(source, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", str(workers)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (pytest.ExitCode.TESTS_FAILED, pytest.ExitCode.INTERRUPTED)
    assert "Unexpected skip" in result.stdout
    assert "missing tool" in result.stdout
