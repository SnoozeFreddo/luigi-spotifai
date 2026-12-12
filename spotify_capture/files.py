"""Safe file operations: numbered part files, finished files that survive a power cut, and
paths as the log shows them."""

import os
from pathlib import Path

from spotify_capture.config import PROJECT_DIR


def fsync_dir(folder: Path) -> None:
    """Make a rename in this folder survive a power cut."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def new_part(folder: Path, name: str) -> Path:
    """Create the next free '<name>.wav.part<N>'."""
    n = 1
    while True:
        part = folder / f"{name}.wav.part{n}"
        try:
            part.touch(exist_ok=False)
        except FileExistsError:
            n += 1
        else:
            return part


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
