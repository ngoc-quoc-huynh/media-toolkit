import functools
import os
import shutil
import struct
import sys
import unittest
from collections.abc import Callable
from pathlib import Path

STRICT_TOOLS_VARIABLE = "MEDIA_REQUIRE_TOOLS"


def box(kind: bytes, payload: bytes = b"", *, extended: bool = False) -> bytes:
    size = len(payload) + (16 if extended else 8)
    if extended:
        return struct.pack(">I4sQ", 1, kind, size) + payload
    return struct.pack(">I4s", size, kind) + payload


def pad_mp4(path: Path, total_size: int = 64 * 1024) -> None:
    with path.open("ab") as handle:
        handle.write(box(b"free", b"\0" * (total_size - 8)))


def strict_tools() -> bool:
    return os.environ.get(STRICT_TOOLS_VARIABLE) == "1"


def _failing(test_method: Callable, message: str) -> Callable:
    @functools.wraps(test_method)
    def test(self: unittest.TestCase, *args, **kwargs) -> None:
        self.fail(message)

    return test


def _fail_with(item, message: str):
    if not isinstance(item, type):
        return _failing(item, message)
    # Fail every test with the message; class and test fixtures may need the missing tool.
    for name in unittest.defaultTestLoader.getTestCaseNames(item):
        setattr(item, name, _failing(getattr(item, name), message))
    item.setUpClass = classmethod(lambda cls: None)
    item.tearDownClass = classmethod(lambda cls: None)
    item.setUp = lambda self: None
    item.tearDown = lambda self: None
    return item


def requires_tools(*names: str, platform: str | None = None) -> Callable:
    """Skip when tools are missing, or fail under MEDIA_REQUIRE_TOOLS=1.

    A test pinned to another platform is always skipped.
    """
    if platform is not None and sys.platform != platform:
        return unittest.skip(f"{', '.join(names)} requires {platform}")
    missing = [name for name in names if shutil.which(name) is None]
    if not missing:
        return lambda item: item
    unavailable = f"{', '.join(missing)} unavailable"
    if strict_tools():
        message = f"Required tools missing under {STRICT_TOOLS_VARIABLE}=1: {unavailable}"
        return lambda item: _fail_with(item, message)
    return unittest.skip(unavailable)


def make_symlink(test: unittest.TestCase, link: Path, target: Path) -> None:
    """Create a symlink; skip when unsupported, or fail under MEDIA_REQUIRE_TOOLS=1."""
    try:
        link.symlink_to(target)
    except OSError as error:
        message = f"symlinks are unavailable: {error}"
        if strict_tools():
            test.fail(message)
        test.skipTest(message)
