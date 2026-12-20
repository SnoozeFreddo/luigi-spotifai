"""WAV files as pw-record writes them: the real length (after a crash the header claims there
is no audio), where there is digital silence in them, and joining parts."""

import os
import struct
from pathlib import Path
from typing import NamedTuple


class WavInfo(NamedTuple):
    header: int      # bytes before the audio
    audio: int       # bytes of audio, whole frames only
    per_second: int  # bytes per second
    frame: int       # bytes per frame: one sample for each channel

    @property
    def seconds(self) -> float:
        return self.audio / self.per_second

    def offset(self, seconds: float) -> int:
        """How many bytes into the audio that is: at the start of a frame, not past the end."""
        return min(max(round(seconds * self.per_second / self.frame), 0) * self.frame, self.audio)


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
            return WavInfo(pos, (path.stat().st_size - pos) // frame * frame, per_second, frame)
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


def first_silence(path: Path, info: WavInfo, *, shortest: float, within: float,
                  after: float = 0.0) -> tuple[float, float] | None:
    """The first digital silence (nothing but zeros) of at least `shortest` seconds that begins
    in the `within` seconds after `after`: when it begins and ends. Only some seconds of the file
    are read, so the end of a long one is cut short."""
    skip = info.offset(after)
    with path.open("rb") as f:
        f.seek(info.header + skip)
        head = f.read(info.offset(after + within + shortest + 2) - skip)
    need = max(round(shortest * info.per_second), info.frame)  # zero bytes in a row
    found = head.find(bytes(need))
    while found >= 0:
        begin = len(head[:found].rstrip(b"\0"))
        end = len(head) - len(head[found:].lstrip(b"\0"))
        begin, end = -(-begin // info.frame) * info.frame, end // info.frame * info.frame  # whole frames
        if begin > within * info.per_second:
            break
        if end - begin >= need:
            return (skip + begin) / info.per_second, (skip + end) / info.per_second
        found = head.find(bytes(need), max(end, found + 1))
    return None


def last_sound(path: Path, info: WavInfo, upto: float) -> float:
    """When the last sound in the first `upto` seconds ends: after it there is nothing but digital
    silence. 0 if there is no sound at all."""
    end = info.offset(min(upto, info.seconds))
    with path.open("rb") as f:
        while end:
            start = max(end - info.per_second, 0)  # a second at a time, from the end
            f.seek(info.header + start)
            if sound := f.read(end - start).rstrip(b"\0"):
                return -(-(start + len(sound)) // info.frame) * info.frame / info.per_second
            end = start
    return 0.0


def join(parts: dict[Path, WavInfo], out: Path, start: float, end: float) -> None:
    """Glue parts (all of the same format) into one WAV that holds what is between `start` and
    `end`, in seconds from the start of the first one."""
    with out.open("wb") as dst:
        for i, (part, info) in enumerate(parts.items()):
            with part.open("rb") as src:
                if i == 0:
                    dst.write(src.read(info.header))
                first, last = info.offset(start), info.offset(end)
                src.seek(info.header + first)
                while first < last and (data := src.read(min(1 << 20, last - first))):
                    dst.write(data)
                    first += len(data)
            start, end = start - info.seconds, end - info.seconds
    repair(out)
