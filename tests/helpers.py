import struct
import subprocess
import tempfile
from pathlib import Path


def box(kind: bytes, payload: bytes = b"", *, extended: bool = False) -> bytes:
    size = len(payload) + (16 if extended else 8)
    if extended:
        return struct.pack(">I4sQ", 1, kind, size) + payload
    return struct.pack(">I4s", size, kind) + payload


def pad_mp4(path: Path, total_size: int = 64 * 1024) -> None:
    with path.open("ab") as handle:
        handle.write(box(b"free", b"\0" * (total_size - 8)))


def make_heic(path: Path, width: int, height: int) -> None:
    """Wrap one real HEVC frame in a HEIC container with a writable primary rotation."""
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        frame = Path(directory) / "frame.mp4"
        subprocess.run(
            [
                *("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}"),
                *("-frames:v", "1", "-c:v", "libx265", "-x265-params", "log-level=error"),
                "-tag:v",
                "hvc1",
                frame,
            ],
            check=True,
        )

        def payload(atom: str) -> bytes:
            output = frame.parent / atom.split("/")[-1]
            subprocess.run(["mp4extract", "--payload-only", atom, frame, output], check=True)
            return output.read_bytes()

        config = payload("moov/trak/mdia/minf/stbl/stsd/hvc1/hvcC")
        image = payload("mdat")

    # Put mdat first so the single item's offset is independent of the metadata size.
    ftyp = box(b"ftyp", b"heic\0\0\0\0mif1heic")
    flags = b"\0" * 4
    item = box(b"infe", b"\2\0\0\0" + struct.pack(">HH", 1, 0) + b"hvc1\0")
    location = struct.pack(">HHHHII", 1, 1, 0, 1, len(ftyp) + 8, len(image))
    properties = (
        box(b"hvcC", config)
        + box(b"ispe", flags + struct.pack(">II", width, height))
        + box(b"irot", b"\0")
    )
    # Associate item 1 with all three properties, marking the codec and rotation essential.
    associations = flags + struct.pack(">IHB3B", 1, 1, 3, 0x81, 2, 0x83)
    meta = box(
        b"meta",
        flags
        + box(b"hdlr", b"\0" * 8 + b"pict" + b"\0" * 13)
        + box(b"pitm", flags + struct.pack(">H", 1))
        + box(b"iloc", flags + b"\x44\0" + location)
        + box(b"iinf", flags + struct.pack(">H", 1) + item)
        + box(b"iprp", box(b"ipco", properties) + box(b"ipma", associations)),
    )
    path.write_bytes(ftyp + box(b"mdat", image) + meta)
    pixels = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-xerror", "-i", path, "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    )
    if len(pixels) != width * height * 3:
        raise ValueError("Expected one decodable HEIC image at the requested size")
