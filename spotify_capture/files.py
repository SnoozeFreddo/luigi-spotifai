"""Safe file operations: numbered part files, finished files that survive a power cut, and
paths as the log shows them."""

import os
import re
from pathlib import Path

from spotify_capture.config import PROJECT_DIR

_PART = re.compile(r"(.+)\.wav\.part(\d+)(?:-(\d+)ms)?", re.DOTALL)  # as new_part() names them


def fsync_dir(folder: Path) -> None:
    """Make a rename in this folder survive a power cut."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def new_part(folder: Path, name: str, length: float = 0.0) -> Path:
    """Create the next free '<name>.wav.part<N>' for a song. How long the song is goes into the
    name too, if it is known ('<name>.wav.part1-225900ms'): leftover_parts() tells it after a crash."""
    of = f"-{round(length * 1000)}ms" if length > 0 else ""
    n = 1
    while True:
        part = folder / f"{name}.wav.part{n}{of}"
        try:
            part.touch(exist_ok=False)
        except FileExistsError:
            n += 1
        else:
            return part


def leftover_parts(folder: Path) -> dict[tuple[str, float], list[Path]]:
    """The parts that a crash left in folder: for each song (its name and its length in seconds,
    0 if unknown) the files in their order."""
    songs: dict[tuple[str, float], list[tuple[int, Path]]] = {}
    for path in folder.glob("*.wav.part*"):
        if match := _PART.fullmatch(path.name):
            name, number, milliseconds = match.groups()
            songs.setdefault((name, int(milliseconds or 0) / 1000), []).append((int(number), path))
    return {song: [path for _, path in sorted(parts)] for song, parts in sorted(songs.items())}


def publish(path: Path, folder: Path, name: str, suffix: str) -> Path:
    """Move a finished file to '<name><suffix>' in folder, or '<name> (2)<suffix>' and so on
    if that is taken. Safe against power cuts."""
    out = folder / f"{name}{suffix}"
    n = 2
    while out.exists():
        out = folder / f"{name} ({n}){suffix}"
        n += 1
    path.rename(out)
    fsync_dir(folder)
    return out


def shown(path: Path) -> str:
    """A path for the log: relative to the project folder if it is in it, else with ~ for the
    home folder."""
    if path.is_relative_to(PROJECT_DIR):
        return str(path.relative_to(PROJECT_DIR))
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)
