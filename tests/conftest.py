"""Only the real Xiaomi video test may skip when its fixture is unavailable."""

import os
from collections.abc import Generator

import pytest

XIAOMI_TEST = "tests/test_xiaomi.py::XiaomiIntegrationTests::test_xiaomi_atoms_survive_stream_copy"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_logreport(report: pytest.TestReport | pytest.CollectReport) -> Generator[None]:
    # Update the result before pytest counts failures or xdist forwards it.
    optional = report.nodeid == XIAOMI_TEST and not os.getenv("MEDIA_XIAOMI_FIXTURE")
    if report.skipped and not optional:
        report.outcome = "failed"
        report.longrepr = f"Unexpected skip in {report.nodeid}: {report.longrepr}"
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    yield


pytest_collectreport = pytest_runtest_logreport
