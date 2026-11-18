import struct
import sys
import unittest
from pathlib import Path


def box(kind: bytes, payload: bytes = b"", *, extended: bool = False) -> bytes:
    size = len(payload) + (16 if extended else 8)
    if extended:
        return struct.pack(">I4sQ", 1, kind, size) + payload
    return struct.pack(">I4s", size, kind) + payload


def pad_mp4(path: Path, total_size: int = 64 * 1024) -> None:
    with path.open("ab") as handle:
        handle.write(box(b"free", b"\0" * (total_size - 8)))


macos_only = unittest.skipUnless(sys.platform == "darwin", "sips requires macOS")
