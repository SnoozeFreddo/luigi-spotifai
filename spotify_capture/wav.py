"""WAV files as pw-record writes them: the real length (after a crash the header claims there
is no audio), repairing the header, and joining parts."""

import os
import shutil
import struct
from pathlib import Path
from typing import NamedTuple


class WavInfo(NamedTuple):
    header: int      # bytes before the audio
    audio: int       # bytes of audio, whole frames only
    per_second: int  # bytes per second

    @property
    def seconds(self) -> float:
        return self.audio / self.per_second


def read_info(path: Path) -> WavInfo | None:
    """The layout of a WAV, going by its real size; None if it isn't a WAV."""
    with path.open("rb") as f:
        head = f.read(4096)
    pos, per_second, frame = 12, 0, 0
    while head[:4] == b"RIFF" and pos + 8 <= len(head):
        chunk, length = struct.unpack("<4sI", head[pos:pos + 8])
        if chunk == b"fmt " and pos + 22 <= len(head):
            per_second, frame = struct.unpack("<IH", head[pos + 16:pos + 22])
        elif chunk == b"data" and frame and per_second:
            pos += 8
            return WavInfo(pos, (path.stat().st_size - pos) // frame * frame, per_second)
        pos += 8 + length + length % 2
    return None


def repair(path: Path) -> None:
    """Write the real length into the header and force the file onto the disk."""
    info = read_info(path)
    if info is None:
        raise ValueError(f"{path.name} is not a WAV file")
    with path.open("r+b") as f:
        f.truncate(info.header + info.audio)
        f.seek(4)
        f.write(struct.pack("<I", min(info.header + info.audio - 8, 0xFFFFFFFF)))
        f.seek(info.header - 4)
        f.write(struct.pack("<I", min(info.audio, 0xFFFFFFFF)))
        f.flush()
        os.fsync(f.fileno())


def join(parts: dict[Path, WavInfo], out: Path) -> None:
    """Glue repaired parts (all of the same format) into one WAV: the first part as it is,
    the others without their header."""
    with out.open("wb") as dst:
        for i, (part, info) in enumerate(parts.items()):
            with part.open("rb") as src:
                src.seek(info.header if i else 0)
                shutil.copyfileobj(src, dst, 1 << 20)
    repair(out)
